"""Coletor concorrente: uma task asyncio por roteador, timeout, backoff e watchdog.

Executar: python -m telemetria.collector  (configuração por variáveis de ambiente, ver README)
"""

import asyncio
import json
import logging
import os
import random
import time
from collections.abc import Awaitable, Callable
from dataclasses import dataclass

import httpx

from telemetria import db
from telemetria.routeros import Reading, Router, RouterOSClient

log = logging.getLogger("collector")

Fetch = Callable[[Router], Awaitable[Reading]]
Sink = Callable[[dict], Awaitable[None]]


def backoff(failures: int, base: float = 1.0, cap: float = 30.0, rand=random.random) -> float:
    """Espera exponencial com jitter: 1s, 2s, 4s... até `cap`, multiplicada por [0.5, 1)."""
    return min(cap, base * 2 ** (failures - 1)) * (0.5 + rand() / 2)


def counter_delta(prev: int, cur: int) -> int:
    """Diferença entre leituras de um contador que pode dar a volta (wrap-around).

    Contadores de 32 bits voltam a zero após 2**32 (≈4 GiB, minutos num link de 100 Mbps);
    se o valor anterior cabia em 32 bits, assume-se esse módulo, senão 64 bits.
    Reinício do equipamento (contador zerado) é detectado antes, pelo uptime.
    """
    if cur >= prev:
        return cur - prev
    modulus = 2**32 if prev < 2**32 else 2**64
    return cur + modulus - prev


@dataclass
class RouterState:
    prev: Reading | None = None
    prev_mono: float = 0.0
    failures: int = 0
    last_beat: float = 0.0
    restarts: int = 0


class Collector:
    def __init__(
        self,
        routers: list[Router],
        fetch: Fetch,
        sink: Sink,
        interval: float = 5.0,
        timeout: float = 3.0,
        offline_after: int = 2,
        backoff_cap: float = 30.0,
        stuck_after: float | None = None,
        clock: Callable[[], float] = time.monotonic,
    ):
        self.routers = {r.name: r for r in routers}
        self.fetch, self.sink = fetch, sink
        self.interval, self.timeout = interval, timeout
        self.offline_after, self.backoff_cap = offline_after, backoff_cap
        # Maior pausa legítima entre batimentos é timeout + maior espera; dobra-se por folga.
        self.stuck_after = stuck_after or 2 * (timeout + max(interval, backoff_cap))
        self.clock = clock
        self.state = {name: RouterState() for name in self.routers}
        self.tasks: dict[str, asyncio.Task] = {}

    async def poll_once(self, r: Router) -> float:
        """Uma tentativa de coleta. Devolve quanto esperar até a próxima."""
        st = self.state[r.name]
        try:
            async with asyncio.timeout(self.timeout):
                reading = await self.fetch(r)
        except Exception as e:  # noqa: BLE001 - qualquer falha de rede/parse conta como falha
            st.failures += 1
            error = (f"{type(e).__name__}: {e}" if str(e) else type(e).__name__)[:200]
            log.warning("%s falhou (%d seguidas): %s", r.name, st.failures, error)
            if st.failures >= self.offline_after:
                st.prev = None  # depois de um buraco, a próxima taxa recomeça do zero
                await self.sink(
                    {"router": r.name, "ts": time.time(), "online": False, "error": error}
                )
            return backoff(st.failures, cap=self.backoff_cap)

        now = self.clock()
        rx_bps = tx_bps = None
        # uptime menor que o anterior = equipamento reiniciou e os contadores zeraram
        if st.prev and reading.uptime_s >= st.prev.uptime_s and now > st.prev_mono:
            dt = now - st.prev_mono
            rx_bps = counter_delta(st.prev.rx_bytes, reading.rx_bytes) * 8 / dt
            tx_bps = counter_delta(st.prev.tx_bytes, reading.tx_bytes) * 8 / dt
        st.prev, st.prev_mono, st.failures = reading, now, 0
        await self.sink(
            {
                "router": r.name,
                "ts": time.time(),
                "online": True,
                "cpu": reading.cpu,
                "uptime_s": reading.uptime_s,
                "rx_bps": rx_bps,
                "tx_bps": tx_bps,
                "rsrp": reading.rsrp,
                "sinr": reading.sinr,
            }
        )
        return self.interval

    async def run_router(self, r: Router) -> None:
        st = self.state[r.name]
        while True:
            st.last_beat = self.clock()
            delay = await self.poll_once(r)
            st.last_beat = self.clock()
            await asyncio.sleep(delay)

    def start(self, name: str) -> None:
        self.state[name].last_beat = self.clock()
        self.tasks[name] = asyncio.create_task(self.run_router(self.routers[name]), name=name)

    def check(self) -> list[str]:
        """Reinicia tasks que morreram ou pararam de bater. Devolve os nomes reiniciados."""
        restarted = []
        for name, task in self.tasks.items():
            silent = self.clock() - self.state[name].last_beat
            if not task.done() and silent <= self.stuck_after:
                continue
            if task.done() and not task.cancelled() and task.exception():
                log.error("%s: task morreu: %r", name, task.exception())
            else:
                log.error("%s: task travada há %.0fs, reiniciando", name, silent)
            task.cancel()
            self.state[name].restarts += 1
            restarted.append(name)
        for name in restarted:
            self.start(name)
        return restarted

    async def run(self, watchdog_period: float = 5.0) -> None:
        for name in self.routers:
            self.start(name)
        try:
            while True:
                await asyncio.sleep(watchdog_period)
                self.check()
        finally:
            for task in self.tasks.values():
                task.cancel()


async def writer(queue: asyncio.Queue, engine, batch: int = 500) -> None:
    """Único escritor no banco: agrupa amostras em lotes e só descarta após gravar."""
    while True:
        rows = [await queue.get()]
        while len(rows) < batch and not queue.empty():
            rows.append(queue.get_nowait())
        while True:
            try:
                await asyncio.to_thread(db.insert, engine, rows)
                break
            except Exception as e:  # noqa: BLE001 - banco fora: segura o lote e tenta de novo
                log.error("falha ao gravar %d amostras: %s", len(rows), e)
                await asyncio.sleep(2)


def load_routers() -> list[Router]:
    user = os.environ.get("ROUTEROS_USER", "admin")
    password = os.environ.get("ROUTEROS_PASSWORD", "demo")
    if path := os.environ.get("ROUTERS_FILE"):
        with open(path, encoding="utf-8") as f:
            return [Router(**{"user": user, "password": password, **item}) for item in json.load(f)]
    sim = os.environ.get("SIMULATOR_URL", "http://127.0.0.1:8081").rstrip("/")
    count = int(os.environ.get("SIM_ROUTERS", "10"))
    return [
        Router(f"rtr-{i:02d}", f"{sim}/r/rtr-{i:02d}", user, password) for i in range(1, count + 1)
    ]


async def main() -> None:
    logging.basicConfig(level=logging.INFO, format="%(asctime)s %(levelname)s %(message)s")
    logging.getLogger("httpx").setLevel(logging.WARNING)  # uma linha por requisição é ruído
    engine = db.connect(os.environ.get("DATABASE_URL", "sqlite:///telemetria.db"))
    routers = load_routers()
    queue: asyncio.Queue = asyncio.Queue(maxsize=10_000)

    async def sink(sample: dict) -> None:
        # ponytail: descarta amostra com fila cheia (banco fora por muito tempo);
        # buffer em disco se perder amostras virar problema.
        try:
            queue.put_nowait(sample)
        except asyncio.QueueFull:
            log.warning("fila cheia, descartando amostra de %s", sample["router"])

    verify = os.environ.get("ROUTEROS_VERIFY_TLS", "1") != "0"
    limits = httpx.Limits(max_connections=200)
    async with httpx.AsyncClient(verify=verify, limits=limits) as http:
        collector = Collector(
            routers,
            RouterOSClient(http).fetch,
            sink,
            interval=float(os.environ.get("POLL_INTERVAL", "5")),
            timeout=float(os.environ.get("POLL_TIMEOUT", "3")),
        )
        log.info("coletando %d roteadores", len(routers))
        async with asyncio.TaskGroup() as tg:
            tg.create_task(writer(queue, engine))
            tg.create_task(collector.run())


if __name__ == "__main__":
    try:
        asyncio.run(main())
    except KeyboardInterrupt:
        pass
