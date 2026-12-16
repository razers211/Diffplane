"""The demo collector's made-up fabric: consistent traffic, the three scripted problems, and rows the
platform's own readers accept."""

from demo import sim
from demo.model import Model, Segment, Switch
from collector.metrics import FabricCollector

import ipaddress


def fabric() -> Model:
    m = Model("example", 65001)
    for name in ("spine1", "spine2"):
        m.switches[name] = Switch(name, "spine", "CE6881H-48S6CQ", "198.51.100.1", f"10.0.0.{len(m.switches) + 1}",
                                  ports=["100GE1/0/1", "100GE1/0/2"])
    for k, (name, peer) in enumerate((("leaf1", "leaf2"), ("leaf2", "leaf1"))):
        m.switches[name] = Switch(name, "leaf", "CE6881H-48S6CQ", f"198.51.100.{11 + k}", f"10.0.0.{3 + k}",
                                  vtep="10.0.1.1", peer=peer,
                                  ports=["10GE1/0/1", "10GE1/0/3", "100GE1/0/1", "100GE1/0/2", "100GE1/0/5"])
        sw = m.switches[name]
        sw.trunks = {"Eth-Trunk0": ["100GE1/0/5"], "Eth-Trunk1": ["10GE1/0/1"]}
        sw.links = {"100GE1/0/1": ("spine1", f"100GE1/0/{k + 1}"), "100GE1/0/2": ("spine2", f"100GE1/0/{k + 1}"),
                    "100GE1/0/5": (peer, "100GE1/0/5")}
        sw.in_use = {"Eth-Trunk0", "Eth-Trunk1", "10GE1/0/3", "100GE1/0/1", "100GE1/0/2", "100GE1/0/5", "10GE1/0/1"}
        sw.edge = {"Eth-Trunk1": ["web"], "10GE1/0/3": ["web"]}
    for k, name in enumerate(("spine1", "spine2")):
        m.switches[name].links = {"100GE1/0/1": ("leaf1", f"100GE1/0/{k + 1}"), "100GE1/0/2": ("leaf2", f"100GE1/0/{k + 1}")}
    m.segments = [Segment("web", 10500, "web-500", ipaddress.IPv4Interface("10.100.0.1/24"),
                          [("leaf1", "Eth-Trunk1"), ("leaf1", "10GE1/0/3"), ("leaf2", "10GE1/0/3")])]
    return m


NOON = 1_767_268_800 + 3 * 86400   # a weekday, 12:00 UTC


def test_the_scripted_problems_are_on_real_ports():
    inc = sim.incidents(fabric())
    assert inc.flap == ("leaf2", "10GE1/0/3")
    assert inc.spike == ("leaf1", "Eth-Trunk1")
    assert inc.weak == ("leaf2", "100GE1/0/2")


def test_traffic_follows_the_day_and_the_spike():
    m = fabric()
    inc = sim.incidents(m)
    night = sim.rates(m, inc, NOON - 9 * sim.HOUR + 10 * 60)[("leaf1", "10GE1/0/3")][0]
    day = sim.rates(m, inc, NOON + 10 * 60)[("leaf1", "10GE1/0/3")][0]
    assert day > 2 * night > 0
    calm = sim.rates(m, inc, NOON + 10 * 60)[("leaf1", "10GE1/0/1")][0]
    spike = sim.rates(m, inc, NOON + 40 * 60)[("leaf1", "10GE1/0/1")][0]
    assert spike > 1.4 * calm
    # what a leaf sends up comes down on the spine's port
    up = sim.rates(m, inc, NOON)[("leaf1", "100GE1/0/1")]
    down = sim.rates(m, inc, NOON)[("spine1", "100GE1/0/1")]
    assert up == (down[1], down[0])


def test_no_port_runs_past_its_speed():
    """A year of samples, an hour and a quarter apart (every hour of the day, every growth phase)."""
    m = fabric()
    inc = sim.incidents(m)
    for k in range(0, 365 * 24, 5):
        t = NOON + k * sim.HOUR + (k % 4) * 15 * 60
        for (device, port), (in_bps, out_bps) in sim.rates(m, inc, t).items():
            assert max(in_bps, out_bps) <= sim.speed(port), (device, port, t)


def test_the_flapping_port_goes_down_and_logs_it():
    m = fabric()
    inc = sim.incidents(m)
    sw = m.switches["leaf2"]
    assert not sim.oper_up(m, inc, sw, "10GE1/0/3", NOON + 5)
    assert sim.oper_up(m, inc, sw, "10GE1/0/3", NOON + 30 * 60)
    rows = sim.log_rows(m, inc, NOON - 1, NOON + sim.FLAP_DOWN + 1, lambda t: str(t))
    assert [r["tag"] for r in rows] == ["IFNET/2/linkDown_active", "IFNET/5/linkDown_clear",
                                        "DEVM/4/hwOpticalInvalid_active"]   # the weak optic, once an hour
    from syslogs.humanize import humanize
    assert humanize(rows[0]["tag"], rows[0]["message"])["summary"] == "10GE1/0/3 went down: The physical link is down"


def test_metrics_render_without_duplicates():
    """What Prometheus scrapes: one sample per series (a duplicate fails the whole scrape)."""
    m = fabric()
    inc = sim.incidents(m)
    collector = FabricCollector()
    for sw in m.switches.values():
        collector.record_success(sw.name, sim.device_state(m, inc, sw, NOON, {}), "state")
        collector.record_control(sw.name, sim.control(m, sw, NOON - 60, NOON))
        collector.record_hardware(sw.name, "environment", sim.hardware(m, inc, sw, NOON))
    seen = set()
    for family in collector.collect():
        for sample in family.samples:
            key = (sample.name, tuple(sorted(sample.labels.items())))
            assert key not in seen, key
            seen.add(key)
    weak = [s for f in collector.collect() if f.name == "fabric_optic_rx_power_dbm" for s in f.samples
            if s.labels["device"] == "leaf2" and s.labels["interface"] == "100GE1/0/2"]
    assert weak and weak[0].value < -9.9   # under the module's warning level


def test_flows_hosts_and_history_rows():
    m = fabric()
    inc = sim.incidents(m)
    rows = sim.flow_rows(m, inc, NOON + 40 * 60, 5, "2026-01-04 12:40:00")
    assert rows and all(r["src_segment"] == "web" and r["bytes"] > 0 for r in rows)
    assert any(r["dst_port"] == 873 and r["exporter"] == "leaf1" for r in rows)   # the spike's stream
    hosts = sim.host_rows(m, "2026-01-04 12:00:00", "2026-01-04")
    assert len(hosts) == 9 and {h["vpn"] for h in hosts} == {"web-500"}
    hour = sim.hourly(m, inc, NOON)
    avg_in, p95_in, _, _ = hour[("leaf1", "Eth-Trunk1")]
    assert p95_in > avg_in > 0
