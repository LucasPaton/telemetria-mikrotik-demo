"""Simulador de uma frota RouterOS: imita o subconjunto da API REST v7 que o coletor usa.

Cada roteador fica em /r/<nome>/rest/... e tem um "perfil" que reproduz problemas reais:
  ok       comportamento normal
  flaky    ~10% das requisições ficam penduradas (timeout no coletor)
  down     nunca responde (equipamento fora do ar)
  reboots  reinicia a cada ~3 min (uptime e contadores voltam a zero)
  wrap32   contadores de 32 bits que dão a volta em 2**32

Executar: uvicorn telemetria.simulator:app --port 8081
Credenciais de demo: admin / demo (ROUTEROS_USER / ROUTEROS_PASSWORD).
"""

import asyncio
import math
import os
import random
import secrets
import time
from dataclasses import dataclass, field
from typing import Annotated

from fastapi import Depends, FastAPI, HTTPException
from fastapi.security import HTTPBasic, HTTPBasicCredentials

PROFILES = ["ok", "ok", "flaky", "ok", "reboots", "ok", "wrap32", "ok", "down", "ok"]
BOARDS = ["RB4011iGS+", "hAP ax3", "Chateau LTE12", "LtAP LTE6", "RB5009UG+S+"]
REBOOT_EVERY = 180
USER = os.environ.get("ROUTEROS_USER", "admin")
PASSWORD = os.environ.get("ROUTEROS_PASSWORD", "demo")


@dataclass
class FakeRouter:
    name: str
    ip: str
    profile: str
    board: str
    base_bps: float  # vazão média de download
    rng: random.Random
    boot: float = field(default_factory=time.time)
    last: float = field(default_factory=time.time)
    rx: float = 0.0
    tx: float = 0.0

    def __post_init__(self):
        self.boot -= self.rng.randint(3600, 40 * 86400)  # já estava ligado havia um tempo
        if self.profile == "wrap32":
            self.rx = 2**32 - 50e6  # perto do limite para a volta acontecer logo

    def tick(self) -> None:
        now = time.time()
        if self.profile == "reboots" and now - self.boot > REBOOT_EVERY:
            self.boot, self.rx, self.tx = now, 0.0, 0.0
        dt, self.last = now - self.last, now
        wave = 1 + 0.6 * math.sin(now / 45 + int(self.name[-2:]))
        rate = self.base_bps * wave * self.rng.uniform(0.8, 1.2) / 8  # bytes/s
        self.rx += rate * dt
        self.tx += rate * dt * 0.25
        if self.profile == "wrap32":
            self.rx %= 2**32
            self.tx %= 2**32

    def uptime(self) -> str:
        s = int(time.time() - self.boot)
        w, s = divmod(s, 604800)
        d, s = divmod(s, 86400)
        h, s = divmod(s, 3600)
        m, s = divmod(s, 60)
        parts = zip((w, d, h, m, s), "wdhms", strict=True)
        return "".join(f"{v}{u}" for v, u in parts if v) or "0s"


def build_fleet(count: int, seed: int = 42) -> dict[str, FakeRouter]:
    fleet = {}
    for i in range(1, count + 1):
        rng = random.Random(seed + i)
        name = f"rtr-{i:02d}"
        fleet[name] = FakeRouter(
            name=name,
            ip=f"198.51.100.{10 + i}",  # RFC 5737, faixa de documentação
            profile=PROFILES[(i - 1) % len(PROFILES)],
            board=BOARDS[i % len(BOARDS)],
            base_bps=rng.uniform(5e6, 80e6),
            rng=rng,
        )
    return fleet


app = FastAPI(title="Simulador RouterOS")
app.state.fleet = build_fleet(int(os.environ.get("SIM_ROUTERS", "10")))
basic = HTTPBasic()


async def router(name: str, cred: Annotated[HTTPBasicCredentials, Depends(basic)]) -> FakeRouter:
    ok_user = secrets.compare_digest(cred.username, USER)
    ok_pass = secrets.compare_digest(cred.password, PASSWORD)
    if not (ok_user and ok_pass):
        raise HTTPException(401, "invalid user name or password")
    r = app.state.fleet.get(name)
    if r is None:
        raise HTTPException(404, "no such router")
    if r.profile == "down" or (r.profile == "flaky" and r.rng.random() < 0.1):
        await asyncio.sleep(3600)  # o cliente desiste antes por timeout
    r.tick()
    return r


Device = Annotated[FakeRouter, Depends(router)]


@app.get("/r/{name}/rest/system/resource")
async def resource(r: Device):
    return {
        "uptime": r.uptime(),
        "cpu-load": str(r.rng.randint(2, 35) + (40 if r.profile == "flaky" else 0)),
        "board-name": r.board,
        "version": "7.16.2 (stable)",
        "free-memory": str(r.rng.randint(100, 400) * 2**20),
        "total-memory": str(1024 * 2**20),
    }


@app.get("/r/{name}/rest/interface")
async def interfaces(r: Device):
    rows = [
        {
            ".id": "*1",
            "name": "ether1",
            "type": "ether",
            "running": "true",
            "rx-byte": "0",
            "tx-byte": "0",
        },
        {
            ".id": "*2",
            "name": "lte1",
            "type": "lte",
            "running": "true",
            "rx-byte": str(int(r.rx)),
            "tx-byte": str(int(r.tx)),
        },
    ]
    return rows


@app.post("/r/{name}/rest/interface/lte/monitor")
async def lte_monitor(r: Device):
    t = time.time() / 60
    rsrp = -95 + 12 * math.sin(t + len(r.name)) + r.rng.uniform(-3, 3)
    return [
        {
            "status": "connected",
            "rsrp": f"{rsrp:.0f}dBm",
            "rsrq": f"{r.rng.uniform(-14, -6):.0f}dB",
            "sinr": f"{r.rng.uniform(0, 22):.0f}dB",
            "primary-band": "B3@20Mhz",
        }
    ]
