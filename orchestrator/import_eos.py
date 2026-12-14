"""Import an existing Arista EOS fabric: from `show running-config` to the platform's model.

The importer's other half for Arista switches (orchestrator/fabric_import.py is Huawei's): the
same plan, built by the same builder (orchestrator/import_build.py), from the platform's own EOS
design (OSPF underlay, iBGP EVPN with the spines as route reflectors, MLAG pairs with a peer VLAN,
VLAN-based segments, a VRF `<name>-<VLAN>` per routed segment with an anycast `ip address virtual`,
services in their own VRF). EOS generators adopt no imported values except descriptions, so a
description that differs is kept as found and any other difference is a misfit: the preview's
patch shows what the platform would change.

Every vendor-neutral step (the plan, its dataclasses, the pools it proposes, the architecture the
operator chooses) is fabric_import's own.
"""

import ipaddress
import re
from dataclasses import dataclass, field

from generators import naming
from orchestrator.fabric_import import (Device, ImportError_, ImportPlan, LINK_DESCRIPTION, Link, Pair,
                                        PEER_LINK_DESCRIPTION, Segment, Service, _placeholder, _pools, choose,
                                        other_host)
from orchestrator.import_parse import ImportParseError, Node, tree

L3_VNI_OFFSET = 1_000_000
PEER_GROUP = "mlag-peer"   # generators/mlag_bypass.py PEER_TRUNK_GROUP
SHORT = {"Et": "Ethernet", "Ma": "Management", "Po": "Port-Channel"}


@dataclass
class EosPlan(ImportPlan):
    vendor: str = naming.ARISTA
    management_vrf: str | None = None
    mlag_vlans: dict[str, int] = field(default_factory=dict)   # VRF -> its MLAG peering VLAN, as the pairs use


# -- one switch -----------------------------------------------------------------------------------

@dataclass
class Port:
    name: str
    description: str | None = None
    address: ipaddress.IPv4Interface | None = None
    virtual: ipaddress.IPv4Interface | None = None        # `ip address virtual` (an anycast gateway)
    shared: str | None = None                             # `ip virtual-router address` (a pair service's)
    vrf: str | None = None
    mtu: int | None = None
    routed: bool = False                                  # `no switchport`
    channel: int | None = None                            # `channel-group <n> mode active`
    mlag: int | None = None
    trunk: bool = False                                   # `switchport mode trunk`
    allowed: tuple[int, ...] = ()
    native: int | None = None
    groups: tuple[str, ...] = ()                          # `switchport trunk group`
    other: list[str] = field(default_factory=list)


@dataclass
class Neighbor:
    asn: int | None = None
    rows: list[str] = field(default_factory=list)         # what follows `neighbor <address>`


@dataclass
class Vrf:
    rd: str | None = None
    imports: tuple[str, ...] = ()
    exports: tuple[str, ...] = ()
    neighbors: dict[str, Neighbor] = field(default_factory=dict)
    redistribute: tuple[str, ...] = ()


@dataclass
class Switch:
    name: str
    model: str | None
    version: str | None
    ports: dict[str, Port]
    vlans: dict[int, dict]                                # {"name", "groups"}
    vlan_vnis: dict[int, int]
    vrf_vnis: dict[str, int]
    vxlan_source: str | None
    gateway_mac: str | None
    mlag: dict | None                                     # local-interface, peer-address, peer-link
    asn: int | None
    neighbors: dict[str, Neighbor]
    bgp_vlans: dict[int, list[str]]
    vrfs: dict[str, Vrf]                                  # BGP's `vrf` blocks
    instances: tuple[str, ...]                            # `vrf instance`
    statics: list[tuple[str | None, str, str | None, str]]   # (VRF, prefix, egress VRF, next hop)
    ntp: tuple[tuple[str, ...], str | None]
    snmp: dict
    lldp: list[tuple[str, str, str]]
    config: str = field(repr=False, default="")

    def address(self, name: str) -> ipaddress.IPv4Interface | None:
        port = self.ports.get(name)
        return port.address if port else None

    @property
    def management_vrf(self) -> str | None:
        return next((p.vrf for p in self.ports.values() if naming.is_management(p.name)), None)


def vlan_list(text: str) -> tuple[int, ...]:
    """EOS's `500-501,600` -> (500, 501, 600)."""
    found = []
    for part in text.split(","):
        a, _, b = part.partition("-")
        found += range(int(a), int(b or a) + 1)
    return tuple(sorted(set(found)))


def _port(node: Node) -> Port:
    port = Port(node.words[1])
    for child in node.children:
        w, row = child.words, child.row
        if w[0] == "description":
            port.description = row.split(" ", 1)[1]
        elif w[:3] == ["ip", "address", "virtual"]:
            port.virtual = ipaddress.IPv4Interface(w[3])
        elif w[:2] == ["ip", "address"] and len(w) == 3:
            port.address = ipaddress.IPv4Interface(w[2])
        elif w[:3] == ["ip", "virtual-router", "address"]:
            port.shared = w[3]
        elif w[0] == "vrf" and len(w) == 2:
            port.vrf = w[1]
        elif w[0] == "mtu":
            port.mtu = int(w[1])
        elif row == "no switchport":
            port.routed = True
        elif w[0] == "channel-group":
            port.channel = int(w[1])
        elif w[0] == "mlag":
            port.mlag = int(w[1])
        elif row == "switchport mode trunk":
            port.trunk = True
        elif w[:4] == ["switchport", "trunk", "allowed", "vlan"]:
            port.allowed = vlan_list(w[4])
        elif w[:4] == ["switchport", "trunk", "native", "vlan"]:
            port.native = int(w[4])
        elif w[:3] == ["switchport", "trunk", "group"]:
            port.groups += (w[3],)
        elif row not in ("no autostate", "ip ospf neighbor bfd", "ip ospf network point-to-point") \
                and not row.startswith("ip ospf area "):
            port.other.append(row)
    return port


def _neighbor(neighbors: dict[str, Neighbor], w: list[str]) -> None:
    neighbor = neighbors.setdefault(w[1], Neighbor())
    if w[2] == "remote-as":
        neighbor.asn = int(w[3])
    neighbor.rows.append(" ".join(w[2:]))


def _bgp(node: Node, switch: dict) -> None:
    switch["asn"] = int(node.words[2])
    for child in node.children:
        w = child.words
        if w[0] == "neighbor" and len(w) >= 3:
            _neighbor(switch["neighbors"], w)
        elif w[0] == "vlan":
            switch["bgp_vlans"][int(w[1])] = child.rows()
        elif w[0] == "vrf":
            vrf = switch["vrfs"].setdefault(w[1], Vrf())
            for row in child.children:
                r = row.words
                if r[0] == "rd":
                    vrf.rd = r[1]
                elif r[:3] == ["route-target", "import", "evpn"]:
                    vrf.imports += (r[3],)
                elif r[:3] == ["route-target", "export", "evpn"]:
                    vrf.exports += (r[3],)
                elif r[0] == "neighbor" and len(r) >= 3:
                    _neighbor(vrf.neighbors, r)
                elif r[0] == "redistribute":
                    vrf.redistribute += (r[1],)


def model_of(version: str) -> str | None:
    """`show version`'s first line: "Arista vEOS-lab", "Arista DCS-7050SX3-48YC8-R"."""
    first = version.strip().splitlines()[0] if version.strip() else ""
    return first.split(None, 1)[1].strip() if first.startswith("Arista ") and " " in first.strip() else None


def software_of(version: str) -> str | None:
    match = re.search(r"^Software image version:\s*(\S+)", version, re.MULTILINE)
    return match.group(1) if match else None


def parse_lldp(text: str) -> list[tuple[str, str, str]]:
    """`show lldp neighbors` rows: (local port, neighbour's port, neighbour's name), names in full."""
    found = []
    for line in text.splitlines():
        w = line.split()
        if len(w) == 4 and w[3].isdigit() and re.fullmatch(r"[A-Z][a-z]\d[\d/]*", w[0]):
            local = SHORT.get(w[0][:2], w[0][:2]) + w[0][2:]
            found.append((local, w[2], w[1]))
    return found


def parse_switch(config: str, version: str = "", lldp: str = "") -> Switch:
    top = tree(config)
    found: dict = {"asn": None, "neighbors": {}, "bgp_vlans": {}, "vrfs": {}}
    hostname, ports, vlans, vlan_vnis, vrf_vnis, instances = None, {}, {}, {}, {}, []
    source = gateway_mac = mlag = None
    statics, ntp, ntp_vrf, snmp = [], [], None, {"location": None, "contact": None}
    for node in top.children:
        w = node.words
        if w[0] == "hostname":
            hostname = w[1]
        elif w[0] == "interface" and len(w) == 2:
            ports[w[1]] = _port(node)
            if w[1] == "Vxlan1":
                for row in node.children:
                    r = row.words
                    if r[:2] == ["vxlan", "source-interface"]:
                        source = r[2]
                    elif r[:2] == ["vxlan", "vlan"] and r[3] == "vni":
                        vlan_vnis[int(r[2])] = int(r[4])
                    elif r[:2] == ["vxlan", "vrf"] and r[3] == "vni":
                        vrf_vnis[r[2]] = int(r[4])
        elif w[0] == "vlan" and len(w) == 2 and w[1].isdigit():
            vlans[int(w[1])] = {"name": next((r.split(" ", 1)[1] for r in node.rows() if r.startswith("name ")), None),
                                "groups": tuple(r.split()[2] for r in node.rows() if r.startswith("trunk group "))}
        elif w[:2] == ["vrf", "instance"]:
            instances.append(w[2])
        elif w[:3] == ["ip", "virtual-router", "mac-address"]:
            gateway_mac = w[3]
        elif w[:2] == ["mlag", "configuration"]:
            mlag = {r.split()[0]: r.split()[1] for r in node.rows() if len(r.split()) == 2}
        elif w[:2] == ["router", "bgp"]:
            _bgp(node, found)
        elif w[:2] == ["ip", "route"]:
            vrf = w[3] if w[2] == "vrf" else None
            rest = w[4:] if vrf else w[2:]
            egress = rest[2] if len(rest) > 2 and rest[1] == "egress-vrf" else None
            statics.append((vrf, rest[0], egress, rest[3] if egress and len(rest) > 3 else rest[1]))
        elif w[:2] == ["ntp", "server"]:
            if w[2] == "vrf":
                ntp_vrf = w[3]
            ntp.append(w[4] if w[2] == "vrf" else w[2])
        elif w[0] == "snmp-server" and w[1] in ("location", "contact"):
            snmp[w[1]] = node.row.split(" ", 2)[2]
    if hostname is None:
        raise ImportParseError("no `hostname` in the running config: not an EOS configuration")
    return Switch(hostname, model_of(version), software_of(version), ports, vlans, vlan_vnis, vrf_vnis, source,
                  gateway_mac, mlag, found["asn"], found["neighbors"], found["bgp_vlans"], found["vrfs"], tuple(instances),
                  statics,
                  (tuple(ntp), ntp_vrf), snmp, parse_lldp(lldp), config)


# -- the fabric -----------------------------------------------------------------------------------

def _mac(eos: str | None) -> str | None:
    """02:00:00:00:01:60 -> 0200-0000-0160."""
    if eos is None:
        return None
    digits = eos.replace(":", "").replace(".", "").lower()
    return "-".join(digits[i:i + 4] for i in range(0, 12, 4))


def _role(switch: Switch) -> str | None:
    if any("route-reflector-client" in n.rows for n in switch.neighbors.values()):
        return "spine"
    return "leaf" if "Vxlan1" in switch.ports else None


def _members(switch: Switch, number: int) -> tuple[str, ...]:
    return tuple(sorted((p.name for p in switch.ports.values() if p.channel == number),
                        key=lambda n: [int(x) for x in re.findall(r"\d+", n)]))


def _trunk_number(name: str | None) -> int | None:
    return naming.trunk_number(name or "")


def assemble(switches: dict[str, tuple[Switch, str]], roles: dict[str, str] | None = None,
             architecture: str | None = None, gateway_pair: list[str] | None = None,
             drop: list[int] | None = None) -> EosPlan:
    """As fabric_import.assemble, for Arista switches (`drop`: VLANs left out)."""
    roles = roles or {}
    plan = EosPlan(asn=None, architecture="symmetric", gateway_pair=None, bypass_vlan=None, gateway_mac=None,
                   ntp_servers=(), ntp_vpn=None, snmp_location=None, snmp_contact=None, devices={}, pairs=[],
                   links=[], pools={}, overrides={}, misfits={})
    for name, (switch, management) in sorted(switches.items()):
        role = roles.get(name) or _role(switch)
        if role is None:
            plan.misfit(name, "neither a route reflector (spine) nor a VTEP (leaf): give its role")
        vtep = switch.address(naming.loopback(naming.ARISTA, 1)) if "Vxlan1" in switch.ports else None
        plan.devices[name] = Device(name, switch.model, role, management,
                                    switch.address(naming.loopback(naming.ARISTA, 0)), vtep)
        if plan.devices[name].loopback is None:
            plan.misfit(name, "no Loopback0 address")
        if switch.model is None:
            plan.misfit(name, "model not found in `show version`")
    _settings(plan, switches)
    _pairs(plan, switches)
    _links(plan, switches)
    _values(plan, switches)
    if architecture is not None:
        choose(plan, architecture, tuple(gateway_pair or ()))
    _tenants(plan, switches, set(drop or ()))
    _pools(plan)
    return plan


def _same(plan: EosPlan, switches, what: str, value_of) -> object:
    """A fabric-wide value: the one most switches have, a misfit on those that differ."""
    values = {n: value_of(s) for n, (s, _) in switches.items()}
    counts = list(values.values())
    common = max(counts, key=counts.count) if counts else None
    for name, value in sorted(values.items()):
        if value != common:
            plan.misfit(name, f"{what}: {value} here, {common} on the other switches")
    return common


def _settings(plan: EosPlan, switches) -> None:
    asns = {s.asn for s, _ in switches.values() if s.asn is not None}
    if len(asns) > 1:
        raise ImportError_(f"the switches run BGP in different ASes ({', '.join(map(str, sorted(asns)))}): the "
                           "platform models one fabric ASN (iBGP EVPN)")
    plan.asn = next(iter(asns), None)
    plan.management_vrf = _same(plan, switches, "management VRF",
                                lambda s: s.management_vrf or naming.ARISTA_MANAGEMENT_VRF)
    servers, vrf = _same(plan, switches, "NTP", lambda s: s.ntp)
    plan.ntp_servers = servers
    if servers and vrf != plan.management_vrf:
        plan.misfit("fabric", f"NTP servers in VRF {vrf}: the platform sends NTP through the management VRF")
    plan.snmp_location = _same(plan, switches, "SNMP location", lambda s: s.snmp["location"])
    plan.snmp_contact = _same(plan, switches, "SNMP contact", lambda s: s.snmp["contact"])
    shown = {n: v for n, v in switches.items() if v[0].gateway_mac}   # only switches with a gateway show it
    plan.gateway_mac = _mac(_same(plan, shown, "virtual router MAC", lambda s: s.gateway_mac))
    paired = {n: v for n, v in switches.items() if v[0].mlag}
    plan.bypass_vlan = naming.svi_vlan(_same(plan, paired, "MLAG peer VLAN interface",
                                             lambda s: s.mlag.get("local-interface")) or "")


def _pairs(plan: EosPlan, switches) -> None:
    done: set[str] = set()
    for name, (switch, _) in sorted(switches.items()):
        if switch.mlag is None or name in done:
            continue
        local = switch.ports.get(switch.mlag.get("local-interface", ""))
        number = _trunk_number(switch.mlag.get("peer-link"))
        if local is None or local.address is None or number is None:
            plan.misfit(name, "MLAG without a peer VLAN address or a Port-Channel peer-link")
            continue
        peer = next((n for n, (s, _) in switches.items() if n != name and s.mlag
                     and (a := s.address(s.mlag.get("local-interface", ""))) is not None
                     and str(a.ip) == switch.mlag.get("peer-address")), None)
        if peer is None:
            link = switch.ports.get(switch.mlag["peer-link"])
            described = PEER_LINK_DESCRIPTION.match((link.description if link else None) or "")
            peer = described.group(1) if described else f"{name}-peer"
            if peer in switches:
                plan.misfit(name, f"MLAG peer-address {switch.mlag.get('peer-address')} is not {peer}'s")
                continue
            device = _placeholder(plan, peer, switch.model, plan.devices[name].role)
            device.vtep = plan.devices[name].vtep
        members = _members(switch, number)
        mlag = {}
        for port in switch.ports.values():
            if port.mlag is not None:
                if _trunk_number(port.name) != port.mlag:
                    plan.misfit(name, f"{port.name} has MLAG ID {port.mlag}: the platform uses the Port-Channel number")
                elif not _members(switch, port.mlag):
                    plan.misfit(name, f"MLAG {port.mlag} has no member ports: left out")
                else:
                    mlag[port.mlag] = _members(switch, port.mlag)
        pair = Pair(tuple(sorted((name, peer))), number, members, mlag)
        pair.bypass[name] = local.address
        if peer in switches:
            other = switches[peer][0]
            if _trunk_number(other.mlag.get("peer-link")) != number or _members(other, number) != members:
                plan.misfit(peer, f"peer-link differs from {name}'s ({switch.mlag['peer-link']}: {', '.join(members)})")
            other_mlag = {p.mlag: _members(other, p.mlag) for p in other.ports.values()
                          if p.mlag is not None and _members(other, p.mlag)}
            if other_mlag != mlag:
                plan.misfit(peer, f"MLAG trunks differ from {name}'s")
            if plan.devices[peer].vtep != plan.devices[name].vtep:
                plan.misfit(peer, f"VTEP address differs from {name}'s: an MLAG pair shares one")
            own = other.address(other.mlag.get("local-interface", ""))
            if own is not None:
                pair.bypass[peer] = own
        if len({a.network for a in pair.bypass.values()}) > 1:
            for device, address in sorted(pair.bypass.items()):
                plan.misfit(device, f"MLAG peer VLAN address {address} is not in its peer's subnet: new addresses "
                                    "proposed")
            pair.bypass.clear()
        elif len(pair.bypass) == 1:
            pair.bypass[peer] = other_host(local.address)
        plan.pairs.append(pair)
        done.update(pair.devices)


def _routed(switch: Switch):
    for port in switch.ports.values():
        if naming.is_front_panel(port.name) and port.routed and port.vrf is None:
            yield port


def _links(plan: EosPlan, switches) -> None:
    seen: set[tuple[str, str]] = set()
    for name, (switch, _) in sorted(switches.items()):
        lldp = {local: (port, device.split(".")[0] if device.split(".")[0] in switches else device)
                for local, port, device in switch.lldp}
        for port in _routed(switch):
            if (name, port.name) in seen:
                continue
            if port.address is None:
                plan.misfit(name, f"{port.name}: a routed port with no address (the platform numbers fabric links)")
                continue
            far, found_by = None, None
            neighbour = lldp.get(port.name)
            if neighbour and neighbour[1] in switches:
                far, found_by = (neighbour[1], neighbour[0]), "lldp"
            else:
                for other, (candidate, _) in switches.items():
                    for p in _routed(candidate) if other != name else ():
                        if p.address is not None and p.address.network == port.address.network:
                            far, found_by = (other, p.name), "subnet"
            if far is None:
                described = LINK_DESCRIPTION.match(port.description or "")
                if described and described.group(1) not in switches:
                    me = plan.devices[name].role
                    _placeholder(plan, described.group(1), switch.model, "spine" if me != "spine" else "leaf")
                    far, found_by = (described.group(1), described.group(2)), "description"
            if far is None:
                plan.misfit(name, f"{port.name}: routed port with no fabric neighbour found (LLDP, subnet, description)")
                continue
            other, other_port = far
            seen.update({(name, port.name), (other, other_port)})
            far_port = switches[other][0].ports.get(other_port) if other in switches else None
            far_address = far_port.address if far_port is not None else other_host(port.address)
            roles = (plan.devices[name].role, plan.devices[other].role)
            if roles[0] == "spine" and roles[1] != "spine":
                plan.links.append(Link(name, port.name, other, other_port, port.address, far_address, False, found_by))
            elif roles[1] == "spine" and roles[0] != "spine":
                plan.links.append(Link(other, other_port, name, port.name, far_address, port.address, False, found_by))
            else:
                plan.misfit(name, f"{port.name}: link to {other} {other_port} is not between a spine and a leaf")
    plan.links.sort(key=lambda l: (l.spine, l.spine_port))


def _values(plan: EosPlan, switches) -> None:
    """Descriptions that differ from the platform's are kept (the EOS generators read them); a
    placeholder spine's Loopback0 is the leaf's one fabric BGP peer no read switch has."""
    by_loopback = {str(d.loopback.ip): n for n, d in plan.devices.items() if d.loopback is not None}
    for name, (switch, _) in sorted(switches.items()):
        own = {}
        for link in plan.links:
            for me, port, other, other_port in ((link.spine, link.spine_port, link.leaf, link.leaf_port),
                                                (link.leaf, link.leaf_port, link.spine, link.spine_port)):
                if me == name and switch.ports[port].description != f"to {other} {other_port}":
                    own[port] = switch.ports[port].description
        links = {p for l in plan.links for p in (l.spine_port, l.leaf_port)}
        pair = next((p for p in plan.pairs if name in p.devices), None)
        peer_link = naming.trunk(naming.ARISTA, pair.peer_link_trunk) if pair else None
        for port in switch.ports.values():
            if port.name == peer_link:
                peer = next(d for d in pair.devices if d != name)
                if port.description != f"peer-link to {peer}":
                    own[port.name] = port.description
            elif naming.is_trunk(port.name) and port.name not in links and port.description:
                own[port.name] = port.description   # a server trunk has none of the platform's own
        if own:
            plan.overrides.setdefault("devices", {}).setdefault(name, {})["descriptions"] = own
        unknown = sorted(a for a, n in switch.neighbors.items() if a not in by_loopback and n.asn == plan.asn)
        spines = sorted({l.spine for l in plan.links if l.leaf == name and plan.devices[l.spine].planned
                         and plan.devices[l.spine].loopback is None})
        if len(unknown) == 1 and len(spines) == 1:
            plan.devices[spines[0]].loopback = ipaddress.IPv4Interface(f"{unknown[0]}/32")
            by_loopback[unknown[0]] = spines[0]
        elif spines:
            plan.misfit(name, f"cannot tell which BGP peer is {', '.join(spines)}")


def _segment_vrf(vrf: str) -> tuple[str, int] | None:
    """web-500 -> ("web", 500)."""
    if not naming.SEGMENT_VRF_RE.fullmatch(vrf):
        return None
    name, bd = vrf.rsplit("-", 1)
    return name, int(bd)


def _tenants(plan: EosPlan, switches, drop: set[int]) -> None:
    peering = set()   # (switch, VLAN) of the MLAG pairs' peer VLANs
    for name, (switch, _) in sorted(switches.items()):
        for vlan, data in switch.vlans.items():
            if PEER_GROUP in data["groups"]:
                peering.add((name, vlan))
                port = switch.ports.get(naming.svi(naming.ARISTA, vlan))
                if vlan != plan.bypass_vlan and port is not None and port.vrf:
                    if plan.mlag_vlans.get(port.vrf, vlan) != vlan:
                        plan.misfit(name, f"VRF {port.vrf} peers over VLAN {vlan}, another pair over "
                                          f"{plan.mlag_vlans[port.vrf]}: the platform uses one per VRF")
                    plan.mlag_vlans.setdefault(port.vrf, vlan)

    # -- segments: a VLAN with a VNI on a leaf, or a routed segment's VRF (a border leaf has only that)
    for name, (switch, _) in sorted(switches.items()):
        for vlan, vni in sorted(switch.vlan_vnis.items()):
            if vlan in drop:
                continue
            label = (switch.vlans.get(vlan) or {}).get("name") or f"segment-{vlan}"
            known = plan.segments.get(vni)
            if known is None:
                plan.segments[vni] = Segment(vni, vlan, label)
            elif (known.bd, known.name) != (vlan, label):
                plan.misfit(name, f"VNI {vni} is VLAN {vlan} ({label}) here, VLAN {known.bd} ({known.name}) elsewhere")
            rows = switch.bgp_vlans.get(vlan)
            if rows is not None and sorted(rows) != sorted(["rd auto", f"route-target both {plan.asn}:{vni}",
                                                            "redistribute learned"]):
                plan.misfit(name, f"VLAN {vlan}'s EVPN settings differ from the platform's (rd auto, route-target "
                                  f"both {plan.asn}:{vni}, redistribute learned)")
    by_bd = {s.bd: s for s in plan.segments.values()}
    services = set()
    for name, (switch, _) in sorted(switches.items()):
        for vrf, l3 in sorted(switch.vrf_vnis.items()):
            parsed = _segment_vrf(vrf)
            if parsed is None:
                plan.misfit(name, f"VRF {vrf} has an L3 VNI but not a segment VRF's name (<name>-<VLAN>)")
                continue
            label, bd = parsed
            if bd in drop:
                continue
            segment = by_bd.get(bd) or plan.segments.setdefault(l3 - L3_VNI_OFFSET, Segment(l3 - L3_VNI_OFFSET, bd, label))
            by_bd[bd] = segment
            if (segment.name, segment.vni + L3_VNI_OFFSET) != (label, l3):
                plan.misfit(name, f"VRF {vrf} (L3 VNI {l3}) is not segment {segment.name}'s VRF "
                                  f"{segment.name}-{bd} (L3 VNI {segment.vni + L3_VNI_OFFSET})")
                continue
            segment.vrf = vrf
        for vrf in set(switch.instances) | set(switch.vrfs):
            if _segment_vrf(vrf) is None and vrf != plan.management_vrf:
                services.add((name, vrf))

    # -- gateways, peering and the firewall's default route
    for name, (switch, _) in sorted(switches.items()):
        for segment in plan.segments.values():
            if segment.vrf is None or segment.vrf not in switch.vrf_vnis:
                continue
            port = switch.ports.get(naming.svi(naming.ARISTA, segment.bd))
            if port is not None and port.virtual is not None:
                if segment.gateway not in (None, port.virtual):
                    plan.misfit(name, f"{segment.name}'s gateway is {port.virtual} here, {segment.gateway} elsewhere")
                segment.gateway = segment.gateway or port.virtual
            vrf = switch.vrfs.get(segment.vrf) or Vrf()
            l3 = f"{plan.asn}:{segment.vni + L3_VNI_OFFSET}"
            if vrf.exports != (l3,) or l3 not in vrf.imports:
                plan.misfit(name, f"VRF {segment.vrf}'s route targets differ from the platform's ({l3})")
            for target in vrf.imports:
                other = next((s for s in plan.segments.values()
                              if target == f"{plan.asn}:{s.vni + L3_VNI_OFFSET}" and s is not segment), None)
                if other is not None:
                    segment.peers.add(other.vni)
            for vrf_name, prefix, egress, hop in switch.statics:
                if vrf_name == segment.vrf and prefix == "0.0.0.0/0" and egress:
                    segment.firewall = egress
    for name, (switch, _) in sorted(switches.items()):   # a segment routed nowhere attached: its firewall's return route
        for vrf_name, prefix, egress, hop in switch.statics:
            segment = next((s for s in plan.segments.values() if s.vrf == egress and s.vrf), None)
            if segment is not None and segment.gateway is None:
                segment.gateway = ipaddress.IPv4Interface(f"{hop}/{ipaddress.IPv4Network(prefix).prefixlen}")
    for segment in plan.segments.values():
        if segment.vrf is not None and segment.gateway is None:
            plan.misfit("fabric", f"segment {segment.name} is routed but no switch shows its gateway: left not routed")
            segment.vrf = None
        segment.peers = {p for p in segment.peers if plan.segments.get(p) and plan.segments[p].vrf}
        if segment.vrf is None:
            segment.firewall, segment.peers = None, set()

    # -- services: a VRF of their own with a VLAN interface
    _services(plan, switches, services, peering)
    for segment in plan.segments.values():
        if segment.firewall is not None and segment.firewall not in plan.services:
            plan.misfit("fabric", f"segment {segment.name}'s default route is via {segment.firewall}, not a service")
            segment.firewall = None

    # -- attachments and single trunks
    vlans = {s.bd: s for s in plan.segments.values()}
    service_vlans = {s.vlan for s in plan.services.values()}
    for name, (switch, _) in sorted(switches.items()):
        pair = next((p for p in plan.pairs if name in p.devices), None)
        peer_link = naming.trunk(naming.ARISTA, pair.peer_link_trunk) if pair else None
        for port in switch.ports.values():
            if port.name == peer_link or not port.trunk or not (naming.is_front_panel(port.name)
                                                                or naming.is_trunk(port.name)):
                continue
            carried = set(port.allowed) - drop
            if carried & service_vlans:
                if carried - service_vlans:
                    plan.misfit(name, f"{port.name} carries services and other VLANs: the platform dedicates a "
                                      "service's port")
                continue
            for vlan in sorted(carried):
                if vlan not in vlans:
                    plan.misfit(name, f"{port.name} carries VLAN {vlan}, which is no segment")
                    continue
                plan.attachments.append((name, port.name, vlans[vlan].vni, None if vlan == port.native else vlan))
            if port.native is not None and port.native not in carried:
                plan.misfit(name, f"{port.name}: native VLAN {port.native} is not allowed on the port")
        for port in switch.ports.values():
            number = _trunk_number(port.name)
            if number is not None and port.mlag is None and port.name != peer_link and _members(switch, number):
                plan.trunks.append((name, number, _members(switch, number)))


def _services(plan: EosPlan, switches, services: set[tuple[str, str]], peering: set) -> None:
    segment_routes = {(egress, hop) for _, (s, _) in switches.items() for vrf, p, egress, hop in s.statics
                      if p == "0.0.0.0/0" and egress}
    for name, vrf in sorted(services):
        switch = switches[name][0]
        svis = [p for p in switch.ports.values() if p.vrf == vrf and naming.svi_vlan(p.name)
                and (name, naming.svi_vlan(p.name)) not in peering and p.address is not None]
        if len(svis) != 1:
            plan.misfit(name, f"VRF {vrf}: not a service (one VLAN interface of its own)")
            continue
        svi, vlan = svis[0], naming.svi_vlan(svis[0].name)
        carriers = [p for p in switch.ports.values() if p.trunk and vlan in p.allowed
                    and (naming.is_front_panel(p.name) or naming.is_trunk(p.name)) and PEER_GROUP not in p.groups]
        if len(carriers) != 1:
            plan.misfit(name, f"service {vrf}: VLAN {vlan} is on {len(carriers)} ports, the platform uses one")
            continue
        port = carriers[0].name
        pair = next((p for p in plan.pairs if name in p.devices), None)
        bgp = switch.vrfs.get(vrf) or Vrf()
        if bgp.rd is not None and not bgp.rd.endswith(f":{vlan}"):
            plan.misfit(name, f"service {vrf}: RD {bgp.rd} is not <Loopback0>:{vlan} (a VRF shared by services)")
        bypass = pair.bypass.get(name) if pair else None
        sessions = {a: n for a, n in bgp.neighbors.items()
                    if bypass is None or ipaddress.IPv4Address(a) not in bypass.network}
        firewall = "static" in bgp.redistribute or any(e == vrf for e, _ in segment_routes)
        kind = "firewall" if firewall else "isp"
        on_pair = pair is not None and carriers[0].mlag is not None
        existing = plan.services.get(vrf)
        if on_pair:
            if svi.shared is None:
                plan.misfit(name, f"service {vrf} on MLAG {port}: no `ip virtual-router address`")
                continue
            address = ipaddress.IPv4Interface(f"{svi.shared}/{svi.address.network.prefixlen}")
            service = existing or Service(vrf, pair.devices, port, vlan, address, None, None, kind)
            service.addresses[name] = str(svi.address)
        else:
            if existing is not None:
                plan.misfit(name, f"service {vrf} is on {', '.join(existing.devices)} too: a service is one "
                                  "switch's or an MLAG pair's")
                continue
            service = Service(vrf, (name,), port, vlan, svi.address, None, None, kind)
        plan.services[vrf] = service
        if kind == "firewall":
            bfd = [a for a, n in sessions.items() if "bfd" in n.rows]
            hops = [hop for e, hop in segment_routes if e == vrf]
            service.next_hop = (bfd or hops or [None])[0]
            service.asn = sessions[bfd[0]].asn if bfd else None
        elif len(sessions) == 1:
            service.next_hop = next(iter(sessions))
    for service in plan.services.values():
        if service.next_hop is None:
            # An ISP's next hop is on no switch (its session is routing intent): the subnet's last free host.
            net = service.address.network
            taken = {service.address.ip} | {ipaddress.IPv4Interface(a).ip for a in service.addresses.values()}
            service.next_hop = next((str(h) for h in reversed(list(net.hosts())) if h not in taken), None)
        if service.next_hop is None:
            plan.misfit("fabric", f"service {service.name}: no next hop found")
