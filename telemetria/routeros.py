"""Cliente da API REST do RouterOS v7 (o mesmo código fala com o simulador e com hardware real)."""

import re
from dataclasses import dataclass

import httpx

_UPTIME_PART = re.compile(r"(\d+)([wdhms])")
_UNIT_SECONDS = {"w": 604800, "d": 86400, "h": 3600, "m": 60, "s": 1}
_NUMBER = re.compile(r"-?\d+(?:\.\d+)?")


@dataclass(frozen=True)
class Router:
    name: str
    base_url: str  # ex.: https://192.0.2.10 (real) ou http://simulator:8081/r/rtr-01
    user: str = "admin"
    password: str = ""
    wan: str = "lte1"  # interface usada para vazão e sinal


@dataclass(frozen=True)
class Reading:
    uptime_s: int
    cpu: int
    rx_bytes: int
    tx_bytes: int
    rsrp: float | None = None
    sinr: float | None = None


def parse_uptime(text: str) -> int:
    """'1w2d3h4m5s' (formato do RouterOS v7) -> segundos."""
    parts = _UPTIME_PART.findall(text)
    if not parts:
        raise ValueError(f"uptime inválido: {text!r}")
    return sum(int(n) * _UNIT_SECONDS[u] for n, u in parts)


def parse_number(value: str | None) -> float | None:
    """O REST devolve tudo como string, às vezes com unidade ('-95dBm')."""
    m = _NUMBER.search(value or "")
    return float(m.group()) if m else None


class RouterOSClient:
    """Lê recursos, contadores da interface WAN e sinal LTE de um roteador."""

    def __init__(self, http: httpx.AsyncClient):
        self.http = http

    async def fetch(self, r: Router) -> Reading:
        auth = (r.user, r.password)
        res = await self.http.get(f"{r.base_url}/rest/system/resource", auth=auth)
        res.raise_for_status()
        resource = res.json()

        res = await self.http.get(f"{r.base_url}/rest/interface", params={"name": r.wan}, auth=auth)
        res.raise_for_status()
        iface = next((i for i in res.json() if i.get("name") == r.wan), None)
        if iface is None:
            raise LookupError(f"{r.name}: interface {r.wan} não encontrada")

        rsrp = sinr = None
        if r.wan.startswith("lte"):
            res = await self.http.post(
                f"{r.base_url}/rest/interface/lte/monitor",
                json={"numbers": r.wan, "once": ""},
                auth=auth,
            )
            if res.is_success and res.json():
                lte = res.json()[0]
                rsrp, sinr = parse_number(lte.get("rsrp")), parse_number(lte.get("sinr"))

        return Reading(
            uptime_s=parse_uptime(resource["uptime"]),
            cpu=int(resource["cpu-load"]),
            rx_bytes=int(iface["rx-byte"]),
            tx_bytes=int(iface["tx-byte"]),
            rsrp=rsrp,
            sinr=sinr,
        )
