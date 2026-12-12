import asyncio

import pytest

from telemetria.collector import Collector, backoff, counter_delta
from telemetria.routeros import Reading, Router

R1 = Router("rtr-01", "http://sim/r/rtr-01")


def reading(uptime=100, rx=0, tx=0):
    return Reading(uptime_s=uptime, cpu=10, rx_bytes=rx, tx_bytes=tx, rsrp=-90.0, sinr=12.0)


class FakeClock:
    def __init__(self):
        self.t = 1000.0

    def __call__(self):
        return self.t


def make(fetch, **kw):
    out = []

    async def sink(sample):
        out.append(sample)

    return Collector([R1], fetch, sink, **kw), out


# --- contadores e taxa -------------------------------------------------------------


def test_counter_delta_normal():
    assert counter_delta(1000, 1500) == 500


def test_counter_delta_wraps_32_bits():
    assert counter_delta(2**32 - 100, 50) == 150


def test_counter_delta_wraps_64_bits():
    assert counter_delta(2**64 - 10, 5) == 15


def test_rate_from_two_readings_with_wrap():
    clock = FakeClock()
    seq = iter([reading(100, rx=2**32 - 1_000), reading(110, rx=124_000)])

    async def fetch(r):
        return next(seq)

    c, out = make(fetch, clock=clock)
    asyncio.run(c.poll_once(R1))
    clock.t += 10
    asyncio.run(c.poll_once(R1))
    assert out[0]["rx_bps"] is None  # primeira leitura não tem taxa
    assert out[1]["rx_bps"] == pytest.approx(125_000 * 8 / 10)


def test_reboot_does_not_produce_bogus_rate():
    clock = FakeClock()
    seq = iter([reading(5000, rx=10**9), reading(3, rx=1000)])

    async def fetch(r):
        return next(seq)

    c, out = make(fetch, clock=clock)
    asyncio.run(c.poll_once(R1))
    clock.t += 5
    asyncio.run(c.poll_once(R1))
    assert out[1]["online"] and out[1]["rx_bps"] is None


# --- backoff -----------------------------------------------------------------------


def test_backoff_grows_exponentially_and_caps():
    no_jitter = lambda: 1.0  # noqa: E731 - fator máximo, (0.5 + 1/2) = 1
    assert [backoff(n, rand=no_jitter) for n in (1, 2, 3, 4)] == [1, 2, 4, 8]
    assert backoff(20, cap=30, rand=no_jitter) == 30


def test_backoff_jitter_stays_within_half_and_full():
    assert backoff(3, rand=lambda: 0.0) == 2.0
    assert 2.0 <= backoff(3) <= 4.0


# --- timeout e status offline -------------------------------------------------------


def test_timeout_marks_offline_after_threshold():
    async def hangs(r):
        await asyncio.sleep(10)

    async def scenario():
        c, out = make(hangs, timeout=0.01, offline_after=2)
        d1 = await c.poll_once(R1)
        assert out == []  # uma falha só não derruba o status
        d2 = await c.poll_once(R1)
        return c, out, d1, d2

    c, out, d1, d2 = asyncio.run(scenario())
    assert len(out) == 1 and out[0]["online"] is False
    assert "TimeoutError" in out[0]["error"]
    assert 0.5 <= d1 <= 1.0 and 1.0 <= d2 <= 2.0  # espera cresce com as falhas


def test_success_resets_failures_and_uses_interval():
    calls = iter([ConnectionError("recusado"), reading()])

    async def fetch(r):
        item = next(calls)
        if isinstance(item, Exception):
            raise item
        return item

    c, out = make(fetch, interval=7)
    asyncio.run(c.poll_once(R1))
    assert c.state["rtr-01"].failures == 1
    assert asyncio.run(c.poll_once(R1)) == 7
    assert c.state["rtr-01"].failures == 0 and out[-1]["online"]


def test_routers_are_polled_concurrently():
    routers = [Router(f"rtr-{i:02d}", "x") for i in range(20)]

    async def slow(r):
        await asyncio.sleep(0.2)
        return reading()

    async def scenario():
        out = []

        async def sink(s):
            out.append(s)

        c = Collector(routers, slow, sink, timeout=1)
        loop = asyncio.get_running_loop()
        t0 = loop.time()
        await asyncio.gather(*(c.poll_once(r) for r in routers))
        return loop.time() - t0, out

    elapsed, out = asyncio.run(scenario())
    assert len(out) == 20 and elapsed < 1.0  # sequencial levaria 4 s


# --- watchdog ----------------------------------------------------------------------


def test_watchdog_restarts_stuck_task():
    clock = FakeClock()

    async def ok(r):
        return reading()

    async def scenario():
        c, _ = make(ok, interval=3600, clock=clock, stuck_after=60)
        c.start("rtr-01")
        await asyncio.sleep(0.01)
        first = c.tasks["rtr-01"]
        assert c.check() == []  # dentro do prazo
        clock.t += 61  # task dormindo há "61 s" sem bater
        assert c.check() == ["rtr-01"]
        await asyncio.sleep(0.01)
        new = c.tasks["rtr-01"]
        new.cancel()
        return c, first, new

    c, first, new = asyncio.run(scenario())
    assert first.cancelled() and new is not first
    assert c.state["rtr-01"].restarts == 1


def test_watchdog_restarts_crashed_task():
    async def ok(r):
        return reading()

    async def broken_sink(sample):
        raise RuntimeError("bug fora do try")

    async def scenario():
        c = Collector([R1], ok, broken_sink, interval=3600)
        c.start("rtr-01")
        await asyncio.sleep(0.01)
        assert c.tasks["rtr-01"].done()
        restarted = c.check()
        c.tasks["rtr-01"].cancel()
        return restarted

    assert asyncio.run(scenario()) == ["rtr-01"]
