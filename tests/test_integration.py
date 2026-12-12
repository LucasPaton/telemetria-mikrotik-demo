"""Ponta a ponta sem rede: simulador (ASGI) -> cliente REST -> coletor -> SQLite -> API."""

import asyncio

import httpx
import pytest
from fastapi.testclient import TestClient

from telemetria import db
from telemetria.api import create_app
from telemetria.collector import Collector
from telemetria.routeros import Router, RouterOSClient, parse_number, parse_uptime
from telemetria.simulator import app as sim_app


def test_parse_uptime():
    assert parse_uptime("1w2d3h4m5s") == 604800 + 2 * 86400 + 3 * 3600 + 4 * 60 + 5
    assert parse_uptime("45s") == 45
    with pytest.raises(ValueError):
        parse_uptime("")


def test_parse_number():
    assert parse_number("-95dBm") == -95
    assert parse_number("12.5") == 12.5
    assert parse_number(None) is None


def test_simulator_rejects_wrong_password():
    with TestClient(sim_app) as c:
        assert c.get("/r/rtr-01/rest/system/resource", auth=("admin", "x")).status_code == 401


def test_end_to_end(tmp_path):
    url = f"sqlite:///{tmp_path / 't.db'}"
    engine = db.connect(url)
    # rtr-01 normal, rtr-09 perfil "down" (nunca responde)
    routers = [Router(n, f"http://sim/r/{n}", "admin", "demo") for n in ("rtr-01", "rtr-09")]

    async def collect():
        rows = []

        async def sink(s):
            rows.append(s)

        transport = httpx.ASGITransport(app=sim_app)
        async with httpx.AsyncClient(transport=transport, base_url="http://sim") as http:
            c = Collector(routers, RouterOSClient(http).fetch, sink, timeout=0.2, offline_after=1)
            for _ in range(2):
                await asyncio.gather(*(c.poll_once(r) for r in routers))
                await asyncio.sleep(0.05)
        db.insert(engine, rows)

    asyncio.run(collect())

    with TestClient(create_app(url)) as api:
        fleet = {r["router"]: r for r in api.get("/api/routers").json()}
        assert fleet["rtr-01"]["status"] == "online"
        assert fleet["rtr-01"]["rx_bps"] > 0 and fleet["rtr-01"]["rsrp"] < 0
        assert fleet["rtr-09"]["status"] == "offline"
        assert "TimeoutError" in fleet["rtr-09"]["error"]
        assert len(api.get("/api/routers/rtr-01/history").json()) == 2
        assert "EventSource" in api.get("/").text
