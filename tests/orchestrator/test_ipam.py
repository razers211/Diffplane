"""IPAM: hosts from the switches' tables, per segment, with conflicts and pools."""

import asyncio
from datetime import datetime, timezone

from flows.store import replicated
from orchestrator import ipam, trace

NOW = 1_800_000_000
WEB = {"vni": 10500, "name": "web", "fabric": "lab",
       "routing": {"gateway": "10.100.0.1/24", "ipv6": {"gateway": "fd00:1::1/64"}}}
DB = {"vni": 10600, "name": "db", "fabric": "lab", "routing": {"gateway": "10.100.1.1/24"}}


def row(ip, mac, last, first=None, switch="leaf1", interface="10GE1/0/3"):
    return {"ip": ip, "mac": mac, "vpn": "web-500", "switch": switch, "interface": interface,
            "first": first if first is not None else last, "last": last}


def test_a_host_takes_its_port_from_the_mac_table_it_is_local_to():
    """Centralized fabric: the ARP entry is on the gateway spine, the port on the leaf."""
    tables = trace.Tables()
    tables.arp["spine1"] = [
        {"vpn": "web-500", "ip": "10.100.0.10", "mac": "00E0-FC00-0001", "type": "dynamic-arp", "interface": "Vbdif500"},
        {"vpn": "web-500", "ip": "10.100.0.1", "mac": "00e0-fc00-0fff", "type": "interface-arp", "interface": "Vbdif500"},
        {"vpn": "_management_vpn_", "ip": "192.0.2.1", "mac": "00e0-fc00-0002", "type": "dynamic-arp", "interface": "MEth0/0/0"},
        {"vpn": "web-500", "ip": "fe80::1", "mac": "00e0-fc00-0001", "type": "nd", "interface": "Vbdif500"},
        {"vpn": "web-500", "ip": "fd00:1::10", "mac": "00e0-fc00-0001", "type": "nd", "interface": "Vbdif500"},
    ]
    tables.arp["spine2"] = [{"vpn": "web-500", "ip": "10.100.0.10", "mac": "00e0-fc00-0001", "type": "dynamic-arp"}]
    tables.macs["spine1"] = [{"bd": 500, "mac": "00e0-fc00-0001", "interface": None, "peer": "10.11.0.1"}]
    tables.macs["leaf1"] = [{"bd": 500, "mac": "00e0-fc00-0001", "interface": "Eth-Trunk1", "peer": None}]
    rows = ipam.sightings("lab", tables, datetime.fromtimestamp(NOW, timezone.utc))
    assert sorted((r["ip"], r["mac"], r["switch"], r["interface"]) for r in rows) == [
        ("10.100.0.10", "00e0-fc00-0001", "leaf1", "Eth-Trunk1"), ("fd00:1::10", "00e0-fc00-0001", "leaf1", "Eth-Trunk1")]
    assert rows[0]["first"] == rows[0]["last"] == "2027-01-15 08:00:00" and rows[0]["day"] == "2027-01-15"


def test_segments_count_addresses_in_use_and_stale_and_flag_two_macs():
    rows = [row("10.100.0.10", "aa", NOW - 60, first=NOW - 86400),            # in use, new this week
            row("10.100.0.11", "bb", NOW - 8 * 86400, first=NOW - 90 * 86400),  # stale
            row("10.100.0.12", "cc", NOW - 600, first=NOW - 90 * 86400),       # conflict with dd
            row("10.100.0.12", "dd", NOW - 300, first=NOW - 90 * 86400),
            row("10.100.0.13", "ee", NOW - 2 * 3600), row("10.100.0.13", "ff", NOW - 60),   # old MAC: no conflict
            row("10.100.1.5", "11", NOW - 60, first=NOW - 90 * 86400),
            row("fd00:1::10", "aa", NOW - 60), row("192.0.2.9", "22", NOW)]   # outside every segment
    s = ipam.summarize([WEB, DB], rows, NOW)
    web, db = s["segments"]
    assert web == {"vni": 10500, "in_use": 3, "stale": 1, "conflicts": 1, "in_use6": 1, "size": 253}
    assert db["in_use"] == 1 and db["stale"] == 0
    assert s["conflicts"] == [{"ip": "10.100.0.12", "macs": ["cc", "dd"]}]
    assert (s["in_use"], s["size"], s["new_this_week"]) == (4, 506, 2)   # .10 and .13 first seen this week
    hosts = ipam.detail(WEB, rows, NOW)
    assert [(h["ip"], h["state"]) for h in hosts][:5] == [
        ("10.100.0.10", "in use"), ("10.100.0.11", "stale"), ("10.100.0.12", "conflict"), ("10.100.0.12", "conflict"),
        ("10.100.0.13", "in use")]
    assert hosts[-1]["ip"] == "fd00:1::10" and "10.100.1.5" not in {h["ip"] for h in hosts}


class NetBox:
    async def find_one(self, path, **q):
        return {"dcim/sites": {"name": "Lab"}, "ipam/vrfs": {"id": 7}}[path]

    async def find(self, path, **q):
        if path == "ipam/prefixes":
            return [{"prefix": "10.100.0.0/17", "description": "Lab segment gateway subnets"},
                    {"prefix": "10.100.0.0/24", "description": "web"}, {"prefix": "10.100.1.0/24", "description": "db"},
                    {"prefix": "10.100.1.0/25", "description": "a child of a child: not counted"},
                    {"prefix": "10.10.0.0/24", "description": "Lab loopbacks"},
                    {"prefix": "10.12.0.0/24", "description": "Lab spine-leaf point-to-point links"},
                    {"prefix": "10.12.0.0/30", "description": ""},
                    {"prefix": "10.99.0.0/24", "description": "Other loopbacks"}]   # another fabric's name: not a pool
        return [{"address": "10.10.0.1/32"}, {"address": "10.10.0.2/32"}, {"address": "10.12.0.1/30"}]


def test_pools_count_child_prefixes_or_addresses():
    found = asyncio.run(ipam.pools(NetBox(), "lab"))
    assert found == [
        {"name": "Segment gateways", "prefix": "10.100.0.0/17", "allocated": 2, "unit": "/24s", "share": 1.56},
        {"name": "Loopbacks", "prefix": "10.10.0.0/24", "allocated": 2, "unit": "addresses", "share": 0.78},
        {"name": "Point-to-point links", "prefix": "10.12.0.0/24", "allocated": 1, "unit": "/30s", "share": 1.56}]


def test_the_table_is_replicated_on_the_ha_servers():
    sql = replicated(ipam.TABLE, "fabric")
    assert "ipam_hosts ON CLUSTER fabric" in sql and "ENGINE = ReplicatedAggregatingMergeTree" in sql


class ClickHouse:
    cluster = None

    def __init__(self, rows):
        self.data, self.inserted = rows, []

    async def execute(self, sql, body=None):
        if body:
            self.inserted.append(body.decode())

    async def rows(self, sql, **params):
        if "AS on_day" in sql:
            return []
        return [{"ip": r["ip"], "mac": r["mac"], "at_vpn": r["vpn"], "at_switch": r["switch"], "at_interface": r["interface"],
                 "seen_first": r["first"], "seen_last": r["last"]} for r in self.data]


class Events:
    def __init__(self):
        self.recorded = []

    async def record(self, events):
        self.recorded += events


def test_a_conflict_goes_on_the_timeline_once():
    events = Events()
    sweep = ipam.Sweep(None, ClickHouse([row("10.100.0.12", "cc", NOW - 60), row("10.100.0.12", "dd", NOW - 30)]), events)
    asyncio.run(sweep._conflicts("lab", NOW))
    asyncio.run(sweep._conflicts("lab", NOW + 60))
    assert [(e["kind"], e["subject"], e["detail"]) for e in events.recorded] == [("ipam", "10.100.0.12", "answered by cc and dd")]
    sweep.clickhouse.data = []
    asyncio.run(sweep._conflicts("lab", NOW + 120))
    assert sweep._reported == {}


def test_the_api(monkeypatch):
    from fastapi.testclient import TestClient

    from orchestrator.app import app
    from orchestrator.deps import get_clickhouse, get_netbox

    async def segments(nb, site):
        return [WEB]

    async def pools(nb, site):
        return []
    monkeypatch.setattr(ipam, "fabric_segments", segments)
    monkeypatch.setattr(ipam, "pools", pools)
    client = TestClient(app, base_url="https://testserver")
    app.dependency_overrides[get_netbox] = lambda: None
    try:
        assert client.get("/fabrics/lab/ipam").status_code == 503          # no flows store configured
        store = ClickHouse([row("10.100.0.10", "aa", int(__import__("time").time()) - 60)])
        app.dependency_overrides[get_clickhouse] = lambda: store
        found = client.get("/fabrics/lab/ipam").json()
        assert found["segments"][0]["in_use"] == 1 and found["pools"] == []
        detail = client.get("/fabrics/lab/ipam/10500").json()
        assert [h["ip"] for h in detail["hosts"]] == ["10.100.0.10"] and detail["history"] == []
        assert client.get("/fabrics/lab/ipam/999").status_code == 404
    finally:
        app.dependency_overrides.pop(get_clickhouse, None)
        app.dependency_overrides.pop(get_netbox, None)
