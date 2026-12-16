"""What the demo switches report at a moment: traffic, state, control plane, hardware, flows, logs, hosts.

Everything is a function of the model and the wall-clock time, so a restart carries on where it
left off (only the counters start again from zero, which Prometheus' rate() takes as a reset), and
the back-filled history matches the live traffic. Three scripted problems:

- a flapping server port (FLAP: the last single edge port of a leaf), bouncing in the first 20
  minutes of every hour;
- a traffic spike on the busiest server trunk (SPIKE) from minute 30 to 50 of every hour, which the
  anomaly check flags against the back-filled usual traffic;
- a weak optic (WEAK) on a leaf's last uplink, its received power under the module's warning level.

The server trunk also grows about 1 % a day, so Capacity forecasts when it fills.
"""

import hashlib
import math
from dataclasses import dataclass

from collector.control import BgpPeer, ControlState, OspfNeighbor, Tunnel
from collector.hardware import HardwareState, Optic, Sensor
from collector.state import DeviceState, Neighbor

from demo.model import Model, Switch

DAY, HOUR = 86400, 3600
EPOCH = 1_767_225_600          # 2026-01-01: the server trunk's growth cycles start here
# shortcut: growth is a 180-day sawtooth (20 % to 40 % of the trunk's speed) so it never passes line
# rate; for the 4 weeks after each restart of the cycle Capacity shows no rising trend.
CYCLE_DAYS, BASE_FROM, BASE_TO = 180, 0.20, 0.40
RELEASE, PATCH = "V300R025C00SPC500", "V300R025SPH120"
FLAP_MINUTES, FLAP_EVERY, FLAP_DOWN = 20, 360, 25   # bounces in the first 20 min of each hour, 25 s down every 6 min
SPIKE_FROM, SPIKE_TO, SPIKE_FACTOR = 30 * 60, 50 * 60, 1.6


def _unit(*parts) -> float:
    """A stable number in [0, 1) for the parts (a port's own character)."""
    digest = hashlib.sha256("/".join(map(str, parts)).encode()).digest()
    return int.from_bytes(digest[:6], "big") / 2 ** 48


def speed(port: str) -> int:
    """Bits per second of a port from its name (100GE1/0/1, 10GE1/0/1, GE..., MEth: 1G)."""
    head = port.split("GE", 1)[0] if "GE" in port else ""
    return int(head) * 1_000_000_000 if head.isdigit() else 1_000_000_000


def diurnal(t: float, weekends: bool = True) -> float:
    """Busy by day, quiet at night (UTC), quieter at weekends (unless `weekends` is false): 0.25 to 1."""
    hour = (t % DAY) / HOUR
    day = 0.5 - 0.5 * math.cos(2 * math.pi * (hour - 3) / 24)   # lowest at 03:00, highest at 15:00
    weekend = 0.6 if weekends and int(t // DAY + 3) % 7 >= 5 else 1.0   # 1970-01-01 was a Thursday
    return (0.25 + 0.75 * day) * weekend


def wobble(key: str, t: float) -> float:
    """A few percent of smooth variation, different per port."""
    phase = _unit(key) * 2 * math.pi
    return 1 + 0.06 * math.sin(t / 97 + phase) + 0.04 * math.sin(t / 23 + 2 * phase)


@dataclass(frozen=True)
class Incidents:
    flap: tuple[str, str] | None     # (switch, port)
    spike: tuple[str, str] | None    # (switch, trunk or port)
    weak: tuple[str, str] | None     # (switch, uplink)


def incidents(model: Model) -> Incidents:
    flap = spike = weak = None
    for sw in model.leaves():
        singles = [p for p in sw.edge if p not in sw.trunks and not any(p in m for m in sw.trunks.values())]
        if singles:
            flap = (sw.name, sorted(singles)[-1])
    trunks = sorted((sw.name, p) for sw in model.leaves() for p in sw.edge if p in sw.trunks)
    if trunks:
        spike = trunks[0]
    uplinks = [(sw.name, p) for sw in model.leaves() for p in sorted(sw.links) if model.switches[sw.links[p][0]].role == "spine"]
    if len(uplinks) > 1:
        weak = uplinks[-1]
    return Incidents(flap, spike, weak)


def flapping_down(t: float) -> bool:
    second = t % HOUR
    return second < FLAP_MINUTES * 60 and second % FLAP_EVERY < FLAP_DOWN


def spiking(t: float) -> bool:
    return SPIKE_FROM <= t % HOUR < SPIKE_TO


def _edge_rate(model: Model, inc: Incidents, sw: Switch, port: str, t: float) -> float:
    """Bits per second into the fabric on one edge port or trunk (a trunk: all its members)."""
    capacity = sum(speed(m) for m in sw.members(port))
    if inc.spike is not None and port == inc.spike[1] and (sw.name == inc.spike[0] or sw.peer == inc.spike[0]):
        cycle = ((t - EPOCH) / DAY % CYCLE_DAYS) / CYCLE_DAYS
        base = BASE_FROM + (BASE_TO - BASE_FROM) * cycle   # grows: Capacity has a forecast
        # as busy at weekends: a weekend dip would hide the slow growth from Capacity's trend
        rate = base * capacity * diurnal(t, weekends=False) * wobble(sw.name + port, t)
        return min(rate * (SPIKE_FACTOR if spiking(t) else 1), 0.95 * capacity)
    if inc.flap is not None and (sw.name, port) == inc.flap and flapping_down(t):
        return 0.0
    return (0.02 + 0.10 * _unit(sw.name, port)) * capacity * diurnal(t) * wobble(sw.name + port, t)


def rates(model: Model, inc: Incidents, t: float) -> dict[tuple[str, str], tuple[float, float]]:
    """(switch, physical port) -> (in, out) bits per second, for every port in use."""
    found: dict[tuple[str, str], tuple[float, float]] = {}
    edge_total: dict[str, float] = {}
    for sw in model.switches.values():
        for port in sw.edge:
            members = sw.members(port)
            rate = _edge_rate(model, inc, sw, port, t)
            edge_total[sw.name] = edge_total.get(sw.name, 0.0) + rate
            for m in members:
                share = rate / len(members)
                found[(sw.name, m)] = (share, share * (0.45 + 0.3 * _unit(sw.name, m, "out")))
    for sw in model.leaves():
        total = edge_total.get(sw.name, 0.0)
        uplinks = [p for p in sw.links if model.switches[sw.links[p][0]].role == "spine"]
        for p in uplinks:
            far, far_port = sw.links[p]
            out_rate = 0.65 * total / len(uplinks) * wobble(sw.name + p, t)
            in_rate = 0.5 * total / len(uplinks) * wobble(p + sw.name, t)
            found[(sw.name, p)] = (in_rate, out_rate)
            found[(far, far_port)] = (out_rate, in_rate)
        peer_ports = [p for p in sw.links if sw.links[p][0] == sw.peer]
        for p in peer_ports:
            found.setdefault((sw.name, p), (0.04 * total / len(peer_ports), 0.04 * total / len(peer_ports)))
    for sw in model.switches.values():
        found[(sw.name, "MEth0/0/0")] = (40_000 * wobble(sw.name, t), 90_000 * wobble(sw.name + "m", t))
    return found


def oper_up(model: Model, inc: Incidents, sw: Switch, port: str, t: float) -> bool:
    if inc.flap is not None and (sw.name, port) == inc.flap and flapping_down(t):
        return False
    return port in sw.in_use or port in sw.links or any(port in m for m in sw.trunks.values())


def ifindex(sw: Switch, port: str) -> int:
    return 10 + sw.ports.index(port) if port in sw.ports else 1


def device_state(model: Model, inc: Incidents, sw: Switch, t: float, counters: dict) -> DeviceState:
    """The state and counters poll: every front-panel port, its trunks, MEth, LLDP over the cables."""
    state = DeviceState()
    for port in sw.ports + ["MEth0/0/0"]:
        up = oper_up(model, inc, sw, port, t) if port != "MEth0/0/0" else True
        state.oper_up[port] = up
        state.bandwidth[port] = speed(port)
        state.ifindex[port] = ifindex(sw, port)
        state.counters[port] = counters.get((sw.name, port), {})
    for trunk, members in sw.trunks.items():
        ups = [state.oper_up.get(m, False) for m in members]
        state.oper_up[trunk] = any(ups)
        state.bandwidth[trunk] = sum(speed(m) for m, up in zip(members, ups) if up)
        state.ifindex[trunk] = 1000 + int("".join(c for c in trunk if c.isdigit()) or 0)
    for port, (far, far_port) in sorted(sw.links.items()):
        if state.oper_up.get(port):
            state.neighbors.append(Neighbor(port, far, far_port, mac(far, "chassis"), f"to {sw.name} {port}"))
    return state


def mac(*parts) -> str:
    """A stable, locally administered MAC in VRP's form (hhhh-hhhh-hhhh)."""
    raw = hashlib.sha256("/".join(map(str, parts)).encode()).hexdigest()[:12]
    raw = f"{(int(raw[:2], 16) | 0x02) & 0xFE:02x}{raw[2:]}"
    return "-".join(raw[i:i + 4] for i in (0, 4, 8))


def control(model: Model, sw: Switch, started: float, t: float) -> ControlState:
    """BGP EVPN to the route reflectors (or from them), OSPF over the fabric links, M-LAG, tunnels, MACs."""
    plane = ControlState()
    up_for = int(t - started) + 86400 * 12 + int(_unit(sw.name) * 50000)
    asn = str(model.asn)
    hosts = sum(len(hosts_of(model, s.name)) for s in model.segments)
    if sw.role == "spine":
        peers = [s for s in model.leaves() if s.loopback]
    else:
        peers = [s for s in model.spines() if s.loopback]
    for p in peers:
        plane.bgp.append(BgpPeer("_public_", p.loopback, "evpn", "established", asn, up_for,
                                 received=hosts + 6, active=hosts + 6, advertised=hosts + 4))
    for port, (far, far_port) in sorted(sw.links.items()):
        other = model.switches[far]
        if far == sw.peer or not other.loopback:
            continue
        plane.ospf.append(OspfNeighbor("_public_", "0.0.0.0", port, other.loopback,
                                       other.addresses.get(far_port, ""), "full"))
    plane.routes[("_public_", "ospf")] = (len(model.switches) * 2, len(model.switches) * 2)
    plane.routes[("_public_", "direct")] = (len(sw.links) * 2 + 4, len(sw.links) * 2 + 4)
    if sw.role != "spine":
        for s in model.segments:
            if s.gateway is not None:
                plane.routes[(s.vrf, "direct")] = (2, 2)
                plane.routes[(s.vrf, "bgp")] = (len(hosts_of(model, s.name)) + 1, len(hosts_of(model, s.name)) + 1)
        if sw.peer:
            first = min(sw.name, sw.peer) == sw.name
            plane.dfs = {"role": "master" if first else "backup", "state": "active",
                         "heartbeat": "ok", "causation": ""}
            for trunk, members in sw.trunks.items():
                if any(sw.links.get(m, ("",))[0] == sw.peer for m in members):
                    plane.peer_links[trunk] = True
                elif trunk in sw.in_use:
                    plane.mlag_ports[trunk] = True
        if sw.vtep:   # a pair shares one VTEP: one tunnel to each other pair
            for vtep in sorted({o.vtep for o in model.leaves() if o.vtep and o.vtep != sw.vtep}):
                plane.tunnels.append(Tunnel(sw.vtep, vtep, "up"))
        local = sum(len(hosts_of(model, s.name, sw.name)) for s in model.segments)
        plane.macs = {"total": hosts + 4, "dynamic": hosts, "dynamic-local": local, "dynamic-remote": hosts - local,
                      "static": 0, "black-hole": 0, "capacity": 288000}
    return plane


def hardware(model: Model, inc: Incidents, sw: Switch, t: float) -> HardwareState:
    """Fans, power, CPU, memory, temperatures and an optic in every port in use."""
    h = HardwareState(system=(sw.model, RELEASE, PATCH))
    for n in range(1, 5):
        h.fans[f"FAN:1/{n}"] = (True, 38 + int(6 * _unit(sw.name, n)), 7200 + int(900 * _unit(sw.name, n, "rpm")))
    for n in (1, 2):
        watts = 150 + 40 * diurnal(t)
        h.power[f"PWR:1/{n}"] = ("normal", round(watts / 2 + 8, 1), round(watts / 2, 1))
    load = 14 + 18 * diurnal(t) * wobble(sw.name + "cpu", t)
    h.cpu["1"] = (round(load, 1), 90.0)
    h.memory["1"] = (round(42 + 6 * _unit(sw.name, "mem"), 1), 95.0)
    for name, base in (("TEMP_A", 36), ("TEMP_B", 39), ("CPU", 52), ("NP0", 58), ("NP1", 57)):
        h.sensors.append(Sensor("1", name, "Normal", round(base + 4 * diurnal(t) + 2 * _unit(sw.name, name), 1),
                                {"minor": 75.0, "major": 85.0, "fatal": 95.0}))
    for port in sw.ports:
        if not (port in sw.links or any(port in m for m in sw.trunks.values()) or port in sw.edge):
            continue
        fast = port.startswith("100GE")
        rx = -1.8 - 1.5 * _unit(sw.name, port, "rx")
        if inc.weak is not None and (sw.name, port) == inc.weak:
            rx = -10.4 + 0.2 * math.sin(t / 300)
        h.optics[port] = Optic(
            "Example Optics", "100GBASE-SR4" if fast else "10GBASE-SR", "OPT-100G-SR4" if fast else "OPT-10G-SR",
            f"EX{int(_unit(sw.name, port, 'sn') * 10**10):010d}", round(38 + 6 * _unit(sw.name, port, "t"), 1), 3.29,
            (("1", round(-1.2 - _unit(sw.name, port, "tx"), 2), round(rx, 2), 6.8),),
            {("rx_power", "low_warn"): -9.9, ("rx_power", "low_alarm"): -13.9, ("rx_power", "high_warn"): 2.4,
             ("rx_power", "high_alarm"): 3.4, ("tx_power", "low_warn"): -7.3, ("tx_power", "low_alarm"): -11.3,
             ("tx_power", "high_warn"): 2.4, ("tx_power", "high_alarm"): 3.4,
             ("temperature", "high_alarm"): 75.0, ("temperature", "low_alarm"): -5.0})
    return h


# -- hosts, flows, logs ---------------------------------------------------------------------------

def hosts_of(model: Model, segment: str, switch: str | None = None) -> list[tuple[str, str, str, str]]:
    """(address, MAC, switch, port) of the made-up hosts of a routed segment: three behind each of its ports."""
    found = []
    for s in model.segments:
        if s.name != segment or s.gateway is None:
            continue
        network = s.gateway.network
        n = 10
        for sw_name, port in sorted(s.ports):
            sw = model.switches[sw_name]
            physical = sw.members(port)[0]
            for k in range(3):
                address = str(network.network_address + n)
                n += 1
                if switch is None or switch == sw_name:
                    found.append((address, mac(segment, address), sw_name, physical))
    return found


OUTSIDE = ("203.0.113.10", "203.0.113.25", "198.51.100.77")
TALKS = ((6, 443, 0.35), (6, 5432, 0.25), (17, 53, 0.02), (6, 22, 0.03), (6, 873, 0.15), (1, 0, 0.001))


def flow_rows(model: Model, inc: Incidents, t: float, seconds: float, stamp: str) -> list[dict]:
    """Rows for `flows_raw` covering `seconds` of edge traffic: who talks to whom, on which port."""
    routed = [s for s in model.segments if s.gateway is not None]
    everyone = [(s.name, h) for s in routed for h in hosts_of(model, s.name)]
    if not everyone:
        return []
    by_address = {h[0]: name for name, h in everyone}
    port_rates = rates(model, inc, t)
    rows = []
    for name, (address, _, switch, port) in everyone:
        in_bps = port_rates.get((switch, port), (0.0, 0.0))[0] / 3   # three hosts share a port
        if in_bps <= 0:
            continue
        for k, (proto, dport, share) in enumerate(TALKS):
            pick = int(_unit(address, k) * (len(everyone) + len(OUTSIDE)))
            dst = everyone[pick][1][0] if pick < len(everyone) else OUTSIDE[pick - len(everyone)]
            if dst == address:
                continue
            octets = int(in_bps * share * seconds / 8)
            if octets <= 0:
                continue
            rows.append(_flow(model, stamp, switch, port, address, dst, proto, dport, octets, by_address, k))
    if inc.spike is not None and spiking(t):   # the spike: one backup stream on the server trunk
        sw = model.switches[inc.spike[0]]
        local = [h for name, h in everyone if h[2] == sw.name and h[3] in sw.members(inc.spike[1])]
        remote = [h for name, h in everyone if h[2] != sw.name and h[2] != sw.peer]
        if local and remote:
            octets = int(_edge_rate(model, inc, sw, inc.spike[1], t) * 0.8 * seconds / 8)
            rows.append(_flow(model, stamp, sw.name, local[0][3], local[0][0], remote[0][0], 6, 873, octets,
                              by_address, 99))
    return rows


def _flow(model, stamp, switch, port, src, dst, proto, dport, octets, by_address, k) -> dict:
    return {"time": stamp, "site": model.fabric, "exporter": switch, "interface": port, "kind": "edge",
            "src": src, "dst": dst, "proto": proto, "src_port": 32768 + int(_unit(src, dst, k) * 28000) if proto != 1 else 0,
            "dst_port": dport, "bytes": octets, "packets": max(1, octets // 900),
            "src_segment": by_address.get(src, ""), "dst_segment": by_address.get(dst, "")}


def log_rows(model: Model, inc: Incidents, before: float, now: float, stamp) -> list[dict]:
    """Syslog rows for what changed between two moments: the flapping port's downs and ups, and the weak
    optic's warning once an hour. `stamp(t)`: the row's time text."""
    rows = []
    if inc.flap is not None:
        sw = model.switches[inc.flap[0]]
        port = inc.flap[1]
        for t in range(int(before) + 1, int(now) + 1):
            was, is_ = flapping_down(t - 1), flapping_down(t)
            if was != is_:
                state = "active" if is_ else "clear"
                rows.append(_log(model, sw, stamp(t), 2 if is_ else 5, f"IFNET/{2 if is_ else 5}/linkDown_{state}",
                                 f"CID=0x807a0405-alarmID=0x08520003;The interface status changes. (ifName={port}, "
                                 f"AdminStatus=UP, OperStatus={'DOWN' if is_ else 'UP'}, "
                                 f"Reason={'The physical link is down' if is_ else 'The physical link is up'}, "
                                 f"mainIfname={port})"))
    if inc.weak is not None and int(before // HOUR) != int(now // HOUR):
        sw = model.switches[inc.weak[0]]
        rows.append(_log(model, sw, stamp(now), 4, "DEVM/4/hwOpticalInvalid_active",
                         f"CID=0x80fa0040-alarmID=0x08130053;The optical module is abnormal. "
                         f"(EntPhysicalName={inc.weak[1]}, EntityTrapFaultID=136196, "
                         f"Reason=The input power is too low)"))
    return rows


def _log(model, sw, time_text, severity, tag, message) -> dict:
    return {"time": time_text, "site": model.fabric, "device": sw.name, "address": sw.address or "0.0.0.0",
            "severity": severity, "facility": 23, "tag": tag, "message": message}


def host_rows(model: Model, stamp: str, day: str) -> list[dict]:
    """`ipam_hosts` rows: every made-up host seen now on its switch and port."""
    rows = []
    for s in model.segments:
        for address, hmac, switch, port in hosts_of(model, s.name):
            rows.append({"site": model.fabric, "day": day, "ip": address, "mac": hmac.lower(), "vpn": s.vrf,
                         "switch": switch, "interface": port, "first": stamp, "last": stamp})
    return rows


def hourly(model: Model, inc: Incidents, hour_start: float) -> dict[tuple[str, str], tuple[float, float, float, float]]:
    """One hour's traffic per port in use and per trunk: (avg in, p95 in, avg out, p95 out) bits/s, from
    a sample every 5 minutes (the spike counted where it falls)."""
    samples: dict[tuple[str, str], list[tuple[float, float]]] = {}
    for k in range(12):
        t = hour_start + k * 300 + 150
        found = rates(model, inc, t)
        for sw in model.switches.values():
            for trunk, members in sw.trunks.items():
                found[(sw.name, trunk)] = (sum(found.get((sw.name, m), (0, 0))[0] for m in members),
                                           sum(found.get((sw.name, m), (0, 0))[1] for m in members))
        for key, value in found.items():
            samples.setdefault(key, []).append(value)
    out = {}
    for key, values in samples.items():
        ins, outs = sorted(v[0] for v in values), sorted(v[1] for v in values)
        out[key] = (sum(ins) / len(ins), ins[-1], sum(outs) / len(outs), outs[-1])
    return out

