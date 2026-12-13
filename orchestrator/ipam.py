"""IPAM: each segment's addresses in use, read from the switches' ARP, ND and MAC
tables every 5 minutes (IPAM_INTERVAL_SECONDS) with the Reachability reader (trace.TableReader),
kept 13 months in ClickHouse as one row per address, MAC and day (first and last seen); an address
not seen for 7 days is stale (never shown as free); an IPv4 address answered by two MACs within an
hour is a conflict, put on the timeline. The fabric's pools are read from NetBox."""

import asyncio
import ipaddress
import json
import logging
from datetime import datetime, timezone

from flows.store import replicated

TABLE = """CREATE TABLE IF NOT EXISTS ipam_hosts (
    site LowCardinality(String), day Date, ip String, mac String,
    vpn SimpleAggregateFunction(anyLast, String), switch SimpleAggregateFunction(anyLast, String),
    interface SimpleAggregateFunction(anyLast, String),
    first SimpleAggregateFunction(min, DateTime), last SimpleAggregateFunction(max, DateTime)
) ENGINE = AggregatingMergeTree ORDER BY (site, ip, mac, day) TTL day + INTERVAL 13 MONTH"""

STALE_DAYS = 7
CONFLICT_SECONDS = 3600
SKIP_VPNS = ("_management_vpn_", "_public_")   # the management plane and the global table: no segment there
POOL_NAMES = {   # a pool prefix's description is "<site name> <name>" (seed/loader.py POOLS and the others)
    "segment gateway subnets": "Segment gateways", "loopbacks": "Loopbacks", "VTEP anycast loopbacks": "VTEPs",
    "spine-leaf point-to-point links": "Point-to-point links", "M-LAG bypass links over the peer-link": "M-LAG bypass",
    "VXLAN PIP loopbacks": "PIP", "relay loopbacks": "DHCP relay loopbacks", "netstream sources": "NetStream sources",
    "IPv6 gateways": "IPv6 segments",
}


async def create(clickhouse) -> None:
    await clickhouse.execute(replicated(TABLE, clickhouse.cluster) if clickhouse.cluster else TABLE)


def sightings(site: str, tables, at: datetime) -> list[dict]:
    """One row per address and MAC from one read of the fabric's tables: the switch and port come from
    the MAC table entry the host is local to (in a centralized fabric the ARP entry is on the gateway
    pair, the port on a leaf), else the switch whose ARP table has it."""
    local: dict[str, tuple[str, str]] = {}
    for switch, entries in sorted(tables.macs.items()):
        for e in entries:
            if e.get("mac") and not e.get("peer") and e.get("interface"):
                local.setdefault(e["mac"].lower(), (switch, e["interface"]))
    stamp, day = at.strftime("%Y-%m-%d %H:%M:%S"), at.strftime("%Y-%m-%d")
    rows: dict[tuple[str, str], dict] = {}
    for switch, entries in sorted(tables.arp.items()):
        for e in entries:
            if e.get("type") not in ("dynamic-arp", "nd") or not e.get("ip") or not e.get("mac") or e.get("vpn") in SKIP_VPNS:
                continue
            try:
                ip = ipaddress.ip_address(e["ip"])
            except ValueError:
                continue
            if ip.is_link_local:
                continue
            mac = e["mac"].lower()
            where = local.get(mac, (switch, e.get("interface") or ""))
            rows.setdefault((str(ip), mac), {"site": site, "day": day, "ip": str(ip), "mac": mac, "vpn": e.get("vpn") or "",
                                             "switch": where[0], "interface": where[1], "first": stamp, "last": stamp})
    return list(rows.values())


async def insert(clickhouse, rows: list[dict]) -> None:
    if rows:
        await clickhouse.execute("INSERT INTO ipam_hosts FORMAT JSONEachRow", "\n".join(json.dumps(r) for r in rows).encode())


def _in(networks: list[str]) -> tuple[str, dict]:
    """A WHERE clause: the address in one of the networks."""
    return (" AND (" + " OR ".join(f"isIPAddressInRange(ip, {{n{i}:String}})" for i in range(len(networks))) + ")",
            {f"n{i}": n for i, n in enumerate(networks)})


async def hosts(clickhouse, site: str, networks: list[str] | None = None) -> list[dict]:
    """Every address and MAC the fabric's switches answered for (in `networks`, if given), with when."""
    where, params = _in(networks) if networks else ("", {})
    rows = await clickhouse.rows(   # aliases unlike the columns: ClickHouse would read max(last) inside argMax
        "SELECT ip, mac, anyLast(vpn) AS at_vpn, argMax(switch, last) AS at_switch, argMax(interface, last) AS at_interface,"
        " toUnixTimestamp(min(first)) AS seen_first, toUnixTimestamp(max(last)) AS seen_last"
        " FROM ipam_hosts WHERE site = {site:String}" + where + " GROUP BY ip, mac", site=site, **params)
    return [{"ip": r["ip"], "mac": r["mac"], "vpn": r["at_vpn"], "switch": r["at_switch"], "interface": r["at_interface"],
             "first": int(r["seen_first"]), "last": int(r["seen_last"])} for r in rows]


def _net(gateway: str | None):
    return ipaddress.ip_interface(gateway).network if gateway else None


def segment_networks(segment: dict) -> tuple:
    routing = segment.get("routing") or {}
    return _net(routing.get("gateway")), _net((routing.get("ipv6") or {}).get("gateway"))


def _state(host: dict, now: float, conflicts: set[str]) -> str:
    if host["ip"] in conflicts:
        return "conflict"
    return "in use" if now - int(host["last"]) < STALE_DAYS * 86400 else "stale"


def conflicts(rows: list[dict], now: float) -> dict[str, list[str]]:
    """IPv4 addresses answered by two MACs or more, each seen within the last hour."""
    recent: dict[str, set[str]] = {}
    for h in rows:
        if ":" not in h["ip"] and now - int(h["last"]) < CONFLICT_SECONDS:
            recent.setdefault(h["ip"], set()).add(h["mac"])
    return {ip: sorted(macs) for ip, macs in recent.items() if len(macs) > 1}


def usable(network) -> int:
    """Addresses a host may take: a subnet's network, broadcast and gateway left out (IPv4)."""
    return max(network.num_addresses - 3, 0) if network.version == 4 else network.num_addresses - 1


def summarize(segments: list[dict], rows: list[dict], now: float) -> dict:
    """Per routed segment: addresses in use and stale (an address counts once, whatever its MACs)."""
    clash = conflicts(rows, now)
    bad = set(clash)
    by_ip: dict[str, dict] = {}
    for h in rows:   # an address's freshest MAC decides its state
        if h["ip"] not in by_ip or int(h["last"]) > int(by_ip[h["ip"]]["last"]):
            by_ip[h["ip"]] = h
    out, total_used, total_size, new = [], 0, 0, 0
    first_seen: dict[str, int] = {}
    for h in rows:
        first_seen[h["ip"]] = min(first_seen.get(h["ip"], int(h["first"])), int(h["first"]))
    for s in segments:
        v4, v6 = segment_networks(s)
        counts = {"vni": s["vni"], "in_use": 0, "stale": 0, "conflicts": 0, "in_use6": 0, "size": usable(v4) if v4 else 0}
        for ip, h in by_ip.items():
            address = ipaddress.ip_address(ip)
            if v4 and address in v4 and address != ipaddress.ip_interface(s["routing"]["gateway"]).ip:
                state = _state(h, now, bad)
                counts["in_use" if state != "stale" else "stale"] += 1
                counts["conflicts"] += state == "conflict"
                new += state != "stale" and now - first_seen[ip] < STALE_DAYS * 86400
            elif v6 and address in v6 and now - int(h["last"]) < STALE_DAYS * 86400:
                counts["in_use6"] += 1
        if v4:
            total_used += counts["in_use"]
            total_size += counts["size"]
        out.append(counts)
    return {"segments": out, "in_use": total_used, "size": total_size, "new_this_week": new,
            "conflicts": [{"ip": ip, "macs": macs} for ip, macs in sorted(clash.items())],
            "read_at": max((int(h["last"]) for h in rows), default=None)}


def detail(segment: dict, rows: list[dict], now: float) -> list[dict]:
    """The segment's hosts, an address with several MACs once per MAC, by address."""
    v4, v6 = segment_networks(segment)
    bad = set(conflicts(rows, now))
    out = []
    for h in rows:
        address = ipaddress.ip_address(h["ip"])
        if (v4 and address in v4) or (v6 and address in v6):
            out.append({"ip": h["ip"], "mac": h["mac"], "switch": h["switch"], "interface": h["interface"],
                        "first": int(h["first"]), "last": int(h["last"]), "state": _state(h, now, bad)})
    return sorted(out, key=lambda h: (ipaddress.ip_address(h["ip"]).version, ipaddress.ip_address(h["ip"]), h["mac"]))


async def history(clickhouse, site: str, networks: list[str], days: int = 30) -> list[dict]:
    """Addresses seen per day in the segment's subnets, the last `days` days."""
    if not networks:
        return []
    where, params = _in(networks)
    rows = await clickhouse.rows(
        "SELECT toString(day) AS on_day, uniqExact(ip) AS hosts FROM ipam_hosts WHERE site = {site:String}"
        " AND day >= today() - {days:UInt16}" + where + " GROUP BY day ORDER BY day", site=site, days=days, **params)
    return [{"day": r["on_day"], "hosts": int(r["hosts"])} for r in rows]


async def pools(nb, site: str) -> list[dict]:
    """The fabric's pools (prefixes of its namespace described "<site name> <pool>") and how much of
    each is allocated: child prefixes for a container, addresses for the others."""
    found, vrf = await asyncio.gather(nb.find_one("dcim/sites", slug=site), nb.find_one("ipam/vrfs", name=f"fabric-{site}"))
    if found is None or vrf is None:
        return []
    prefixes, addresses = await asyncio.gather(nb.find("ipam/prefixes", vrf_id=vrf["id"]),
                                               nb.find("ipam/ip-addresses", vrf_id=vrf["id"]))
    nets = [(p, ipaddress.ip_network(p["prefix"])) for p in prefixes]
    ips = [ipaddress.ip_interface(a["address"]).ip for a in addresses]
    out = []
    for p, net in nets:
        name = (p.get("description") or "").removeprefix(f"{found['name']} ")
        if name not in POOL_NAMES or p.get("description") == name:
            continue
        children = [n for _, n in nets if n != net and n.version == net.version and n.subnet_of(net)]
        children = [n for n in children if not any(n != m and n.subnet_of(m) for m in children)]   # direct children
        status = p.get("status")
        if children or (status.get("value") if isinstance(status, dict) else status) == "container":
            used, count = sum(n.num_addresses for n in children), len(children)
            unit = f"/{max(n.prefixlen for n in children)}s" if children else "subnets"
        else:
            count = sum(ip in net for ip in ips)
            used, unit = count, "addresses"
        out.append({"name": POOL_NAMES[name], "prefix": str(net), "allocated": count, "unit": unit,
                    "share": round(100 * used / net.num_addresses, 2)})
    return sorted(out, key=lambda p: list(POOL_NAMES.values()).index(p["name"]))


async def fabric_segments(nb, site: str) -> list[dict]:
    from orchestrator.segments import Segments

    return [s for s in await Segments(nb).all(site) if s.get("fabric") == site and s.get("routing")]


class Sweep:
    """Reads every fabric's tables every IPAM_INTERVAL_SECONDS (default 300; 0: off)."""

    def __init__(self, netbox, clickhouse, events=None, interval: float | None = None):
        import os

        self.nb, self.clickhouse, self.events = netbox, clickhouse, events
        self.interval = float(os.environ.get("IPAM_INTERVAL_SECONDS", "300")) if interval is None else interval
        self._task = None
        self._locks: dict[str, asyncio.Lock] = {}
        # shortcut: conflicts already put on the timeline are remembered in memory, so a restart or
        # a failover puts a standing one there once more; keep them in the database if that annoys.
        self._reported: dict[tuple[str, str], list[str]] = {}

    def start(self) -> None:
        if self.interval > 0 and self.clickhouse is not None:
            self._task = asyncio.create_task(self._loop())

    async def stop(self) -> None:
        if self._task:
            self._task.cancel()
            await asyncio.gather(self._task, return_exceptions=True)

    async def _loop(self) -> None:
        try:
            await create(self.clickhouse)
        except Exception:
            logging.getLogger(__name__).exception("ipam: cannot create the table")
        await asyncio.sleep(90)   # after start-up
        while True:
            try:
                await self.run_once()
            except Exception:   # NetBox or ClickHouse away: next time
                logging.getLogger(__name__).exception("ipam: sweep failed")
            await asyncio.sleep(self.interval)

    async def run_once(self) -> None:
        from orchestrator import hostkeys

        sites: dict[str, list[str]] = {}
        for device in await self.nb.find("dcim/devices", status="active"):
            site = (device.get("site") or {}).get("slug")
            if site and site != "inventory" and any(hostkeys.pins(device).values()) and hostkeys.address(device):
                sites.setdefault(site, []).append(device["name"])
        for site, switches in sorted(sites.items()):
            await self.read(site, sorted(switches))

    async def read(self, site: str, switches: list[str] | None = None) -> list[str]:
        """One read of the fabric's tables, stored; the switches that could not be read."""
        from orchestrator import hostkeys, trace
        from orchestrator.routes import RouteReader

        lock = self._locks.setdefault(site, asyncio.Lock())
        if lock.locked():
            async with lock:   # a read is running: its result is the answer
                return []
        async with lock:
            if switches is None:
                switches = sorted(d["name"] for d in await self.nb.find("dcim/devices", site=site, status="active")
                                  if any(hostkeys.pins(d).values()) and hostkeys.address(d))
            at = datetime.now(timezone.utc)
            tables, unread = await trace.TableReader(RouteReader(self.nb)).read(switches)
            await create(self.clickhouse)
            await insert(self.clickhouse, sightings(site, tables, at))
            await self._conflicts(site, at.timestamp())
            return unread

    async def _conflicts(self, site: str, now: float) -> None:
        clash = conflicts(await hosts(self.clickhouse, site), now)
        events = []
        for ip, macs in clash.items():
            if self._reported.get((site, ip)) != macs:
                self._reported[(site, ip)] = macs
                events.append({"site": site, "device": None, "kind": "ipam", "subject": ip, "state": "conflict",
                               "previous": None, "severity": "problem", "detail": "answered by " + " and ".join(macs)})
        for (s, ip) in [k for k in self._reported if k[0] == site and k[1] not in clash]:
            del self._reported[(s, ip)]
        if events and self.events is not None:
            await self.events.record(events)
