import ipaddress
from collections.abc import Iterator
from typing import Any

from annet.generators import PartialGenerator

from generators import naming

from generators.fabric import MissingFabricSettings, fabric_settings, fabric_value, ip_with_mask, ipv4_regex, has_overlay, loopback, mlag_peer_name, pip_layout, pip_loopback, related
from generators.ospf_auth import eos_link_lines


def _bypass(device: Any) -> tuple[int, ipaddress.IPv4Interface] | None:
    vlan = fabric_settings(device).mlag_bypass_vlan
    if vlan is None:
        return None
    address = loopback(device, naming.svi(naming.vendor_of(device), vlan))  # any interface with one address
    return (vlan, address) if address is not None else None


def peering_vlans(device: Any) -> dict[str, int]:
    """Arista: each VRF this switch and its MLAG peer both have, with its peering VLAN over the
    peer-link (the orchestrator's `mlag_vrfs`; none without a bypass)."""
    if bypass_vlan(device) is None:
        return {}
    data = (device.config_context or {}).get("mlag_vrfs") or {}
    pair = "+".join(sorted((device.name, mlag_peer_name(device))))
    return {vrf: data["vlans"][vrf] for vrf in data.get("pairs", {}).get(pair, ()) if vrf in data.get("vlans", {})}


def reserved_vlans(device: Any) -> str:
    """A regex lookahead keeping the bypass and peering VLANs out of the by-kind VLAN owners."""
    found = sorted({bypass_vlan(device), *peering_vlans(device).values()} - {None})
    return f"(?!({'|'.join(map(str, found))})$)" if found else ""


def bypass_vlan(device: Any) -> int | None:
    """The bypass VLAN if this leaf has a bypass (an M-LAG peer and a bypass address)."""
    if not has_overlay(device) or mlag_peer_name(device) is None or (bypass := _bypass(device)) is None:
        return None
    return bypass[0]


# EOS: the bypass VLAN is the MLAG pair's peer VLAN (its own address, the peer's address and the
# pair's OSPF link), kept to the peer-link by a trunk group and out of spanning tree.
PEER_TRUNK_GROUP = "mlag-peer"


def peer_address(own: ipaddress.IPv4Interface) -> ipaddress.IPv4Address:
    """The other host of a /30."""
    (peer,) = [h for h in own.network.hosts() if h != own.ip]
    return peer


class MlagBypass(PartialGenerator):
    """VXLAN bypass between M-LAG peers, as on ref-leaf1: a reserved Vlanif over the
    peer-link with a /30 from NetBox, and a static route to the peer's LoopBack0
    (its PIP; LoopBack1 in the PIP layout) through it. If the peer-link fails the route goes and OSPF via the
    spines takes over.
    """

    TAGS = ["mlag", "bypass"]

    def acl_huawei(self, device: Any) -> str:
        if not has_overlay(device) or mlag_peer_name(device) is None or _bypass(device) is None:
            return ""
        vlan, _ = _bypass(device)
        # Only host routes to fabric loopbacks (the peer's LoopBack0, or its PIP): other static
        # routes are routing objects, never removed when hand-made. With PIPs both pools, so a
        # pair moved to the PIP layout loses its route to the peer's LoopBack0.
        settings = fabric_settings(device)
        if settings.loopback_prefix is None:
            raise MissingFabricSettings(f"{device.hostname}: the fabric config context has no loopback_prefix; "
                                        "run the seed for its fabric")
        pools = [settings.loopback_prefix] + ([settings.pip_prefix] if pip_layout(device) else [])
        return "\n".join(
            [
                f"vlan {vlan}",
                "    description ~",
                "    name ~",
                f"interface Vlanif{vlan}  %cant_delete=0",
                "    ip address ~",
                "    reserved ~",
            ] + [f"ip route-static */{ipv4_regex(pool)}/ 255.255.255.255 ~" for pool in pools]
        )

    def run_huawei(self, device: Any) -> Iterator[str | tuple[str, ...]]:
        peer_name = mlag_peer_name(device)
        bypass = _bypass(device)
        if not has_overlay(device) or peer_name is None or bypass is None:
            return
        vlan, own = bypass
        peer_loopback = loopback(related(self.storage, [peer_name], device)[peer_name], pip_loopback(device))

        with self.block("vlan", vlan):
            if (name := fabric_value(device, "bypass_vlan_name", None)) is not None:
                yield "name", name   # imported fabrics
            else:
                yield "description vxlan-bypass"
        with self.block("interface", f"Vlanif{vlan}"):
            yield "ip address", ip_with_mask(own)
            yield "reserved for vxlan bypass"
        yield "ip route-static", str(peer_loopback.ip), "255.255.255.255", str(peer_address(own)), "preference 1"

    # EOS (forms seen in a vEOS-lab 4.33 config session, stored as typed).

    def acl_arista(self, device: Any) -> str:
        if (vlan := bypass_vlan(device)) is None:
            return ""
        return "\n".join([
            f"no spanning-tree vlan-id {vlan}",
            f"vlan {vlan}",
            "    name ~",
            "    trunk group ~",
            f"interface Vlan{vlan}  %cant_delete=0",
            "    description ~",
            "    mtu *",
            "    no autostate",
            "    ip address ~",
            "    ip ospf ~",
        ])

    def run_arista(self, device: Any) -> Iterator[str | tuple[str, ...]]:
        if (vlan := bypass_vlan(device)) is None:
            return
        _, own = _bypass(device)
        yield "no spanning-tree vlan-id", vlan
        with self.block("vlan", vlan):
            yield "name", PEER_TRUNK_GROUP
            yield "trunk group", PEER_TRUNK_GROUP
        with self.block("interface", naming.svi(naming.ARISTA, vlan)):
            yield "description", f"mlag peer {mlag_peer_name(device)}"
            yield "mtu 9216"
            yield "no autostate"
            yield "ip address", own.with_prefixlen
            yield "ip ospf network point-to-point"
            yield "ip ospf area 0.0.0.0"
            yield from eos_link_lines(device)   # OSPF runs over the peer SVI too


class MlagVrfPeering(PartialGenerator):
    """Arista: iBGP between the two switches of an MLAG pair in every VRF they both have, over a
    peering VLAN on the peer-link, so a route only one of them has (a service on one switch, its
    relay loopback) reaches traffic that lands on the other (they share one VTEP). The addresses are
    the pair's bypass /30, the same in every VRF. The VLANs and SVIs go back to the by-kind owners
    (BridgeDomains, Gateways) once unused here, which removes them; the session goes with its VRF,
    or by its peer address in any VRF."""

    TAGS = ["mlag", "bgp"]

    def acl_arista(self, device: Any) -> str:
        if (vlan := bypass_vlan(device)) is None:
            return ""
        peer = peer_address(_bypass(device)[1])
        rows = []
        for n in sorted(peering_vlans(device).values()):
            rows += [f"vlan {n}", "    name ~", "    trunk group ~", f"interface Vlan{n}  %cant_delete=0",
                     "    no autostate", "    vrf ~", "    ip address ~"]
        return "\n".join(rows + ["router bgp */\\d+/ %cant_delete=1", "    vrf * %cant_delete=1",
                                  f"        neighbor {peer} ~", "        address-family ipv4 %cant_delete=1",
                                  f"            neighbor {peer} ~"])

    def run_arista(self, device: Any) -> Iterator[str | tuple[str, ...]]:
        from generators.bgp_evpn import fabric_asn

        vlans = peering_vlans(device)
        if not vlans:
            return
        own = _bypass(device)[1]
        peer = str(peer_address(own))
        for vrf, n in sorted(vlans.items(), key=lambda v: v[1], reverse=True):
            with self.block("vlan", n):
                yield "name", vrf   # a name of its own: EOS merges VLANs configured alike into one range line
                yield "trunk group", PEER_TRUNK_GROUP
        for vrf, n in sorted(vlans.items(), key=lambda v: v[1], reverse=True):
            with self.block("interface", naming.svi(naming.ARISTA, n)):
                yield "no autostate"
                yield "vrf", vrf
                yield "ip address", own.with_prefixlen
        with self.block("router bgp", fabric_asn(device)):
            for vrf in sorted(vlans):
                with self.block("vrf", vrf):
                    yield "neighbor", peer, "remote-as", fabric_asn(device)
                    yield "neighbor", peer, "next-hop-self"
                    with self.block("address-family ipv4"):
                        yield "neighbor", peer, "activate"
