"""The demo fabric as the simulator needs it, read from NetBox (and the platform's segments)."""

import asyncio
import ipaddress
import re
from dataclasses import dataclass, field

from collector.state import is_physical

FRONT_PANEL = re.compile(r"\d*GE\d+/\d+/\d+|Ethernet\d+(/\d+)*")


@dataclass
class Switch:
    name: str
    role: str                     # spine, leaf, border-leaf
    model: str
    address: str                  # management address (syslog rows name their sender)
    loopback: str
    vtep: str | None = None
    peer: str | None = None       # M-LAG peer
    ports: list[str] = field(default_factory=list)                   # front-panel ports, NetBox's order
    in_use: set[str] = field(default_factory=set)                    # ports and trunks in use
    trunks: dict[str, list[str]] = field(default_factory=dict)       # Eth-Trunk -> its member ports
    links: dict[str, tuple[str, str]] = field(default_factory=dict)  # port -> (far switch, far port)
    addresses: dict[str, str] = field(default_factory=dict)          # port -> its own address (fabric links)
    edge: dict[str, list[str]] = field(default_factory=dict)         # port or trunk -> segment names

    def members(self, port: str) -> list[str]:
        """The physical ports behind a port or a trunk."""
        return self.trunks.get(port, [port])


@dataclass
class Segment:
    name: str
    vni: int
    vrf: str
    gateway: ipaddress.IPv4Interface | None
    ports: list[tuple[str, str]] = field(default_factory=list)   # (switch, port or trunk)


@dataclass
class Model:
    fabric: str
    asn: int
    switches: dict[str, Switch] = field(default_factory=dict)
    segments: list[Segment] = field(default_factory=list)

    def leaves(self) -> list[Switch]:
        return [s for name, s in sorted(self.switches.items()) if s.role != "spine"]

    def spines(self) -> list[Switch]:
        return [s for name, s in sorted(self.switches.items()) if s.role == "spine"]


def _name(ref) -> str | None:
    return ref.get("name") if isinstance(ref, dict) else None


def _slug(ref) -> str | None:
    return (ref.get("value") or ref.get("slug")) if isinstance(ref, dict) else ref


async def load(nb, fabric: str) -> Model:
    """The fabric's active switches with their ports, cables, trunks and addresses, and its segments."""
    from orchestrator import documents
    from orchestrator.faceplate import ports_in_use
    from orchestrator.routing_intent import RoutingStore

    devices, interfaces, context, (_, segments) = await asyncio.gather(
        nb.find("dcim/devices", site=fabric), nb.find("dcim/interfaces", site=fabric),
        documents.find(nb, f"fabric-{fabric}"), RoutingStore(nb).fabric_state(fabric))
    settings = ((context or {}).get("data") or {}).get("fabric") or {}
    model = Model(fabric, int(settings.get("asn") or 0))
    active = [d for d in devices if _slug(d.get("status")) == "active"]
    by_id = {d["id"]: d for d in devices}
    for d in active:
        role = _slug(d.get("role")) or (d.get("device_role") or {}).get("slug") or "leaf"
        peer = (d.get("custom_fields") or {}).get("mlag_peer")
        address = ((d.get("primary_ip4") or {}).get("address") or "").split("/")[0]
        model.switches[d["name"]] = Switch(
            d["name"], role, (d.get("device_type") or {}).get("model") or "", address, "",
            peer=by_id.get(peer.get("id") if isinstance(peer, dict) else peer, {}).get("name") if peer else None)
    for i in interfaces:
        sw = model.switches.get(_name(i.get("device")) or "")
        if sw is None:
            continue
        if FRONT_PANEL.fullmatch(i["name"]):
            sw.ports.append(i["name"])
        lag = _name(i.get("lag"))
        if lag:
            sw.trunks.setdefault(lag, []).append(i["name"])
        for far in i.get("link_peers") or []:
            if i.get("link_peers_type") == "dcim.interface" and _name(far.get("device")) in model.switches:
                sw.links[i["name"]] = (_name(far.get("device")), far["name"])
    for d in active:   # loopbacks and fabric link addresses (the fabric's own namespace)
        sw = model.switches[d["name"]]
        for ip in await nb.find("ipam/ip-addresses", device_id=d["id"]):
            where = (ip.get("assigned_object") or {}).get("name") or ""
            host = ip["address"].split("/")[0]
            if where == "LoopBack0":
                sw.loopback = host
            elif where in ("LoopBack1", "LoopBack2") and ip.get("role") and _slug(ip["role"]) == "anycast":
                sw.vtep = host
            elif is_physical(where) and not where.startswith("MEth"):
                sw.addresses[where] = host
    for name, ports in (await ports_in_use(nb, sorted(model.switches))).items():
        model.switches[name].in_use |= set(ports)
    for s in segments:
        gateway = (s.get("routing") or {}).get("gateway")
        segment = Segment(s["name"], int(s["vni"]), (s.get("routing") or {}).get("vrf") or f"{s['name']}-{s.get('bd_id')}",
                          ipaddress.IPv4Interface(gateway) if gateway else None)
        for a in s.get("attachments") or []:
            if a["device"] in model.switches:
                segment.ports.append((a["device"], a["interface"]))
                model.switches[a["device"]].edge.setdefault(a["interface"], []).append(s["name"])
        model.segments.append(segment)
    for sw in model.switches.values():
        sw.ports.sort(key=_port_key)
    return model


def _port_key(name: str) -> tuple:
    return tuple(int(n) if n.isdigit() else n for n in re.split(r"(\d+)", name))
