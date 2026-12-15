import ipaddress
from collections.abc import Iterator
from typing import Any

from annet.generators import PartialGenerator

from generators.bgp_evpn import fabric_asn
from generators.fabric import (SEGMENT_VPN, SERVICE_VPN, address, check_vpn, device_routing, firewall_hops, is_segment_vpn,
                               owned)

# Parent rows written exactly as their owners write them (BgpEvpn, TenantBgp, FirewallBgp):
# Annet merges identical rows, so the containers stay deletable by their owner. A more
# specific row here would win the match and make them undeletable.
SEG = SEGMENT_VPN


def is_v6(peer: dict) -> bool:
    return ":" in str(peer["address"])


def _family_lines(peer: dict) -> list[tuple]:
    peer_address = address(peer["address"])
    prefix = "ipv6-prefix" if is_v6(peer) else "ip-prefix"
    lines = [("peer", peer_address, "enable")]
    for key, word, direction in (("import_policy", "route-policy", "import"), ("export_policy", "route-policy", "export"),
                                 ("import_prefix_list", prefix, "import"),
                                 ("export_prefix_list", prefix, "export")):
        if peer.get(key):
            lines.append(("peer", peer_address, word, peer[key], direction))
    return lines


def family(peer_or_aggregate: dict, key: str = "address") -> str:
    """The BGP address family word: ipv4-family or ipv6-family."""
    return "ipv6-family" if ":" in str(peer_or_aggregate[key]) else "ipv4-family"


def eos_address(value: str) -> str:
    """An intent address as EOS stores it: IPv6 lower-case and compressed (vEOS-lab 4.33)."""
    return str(ipaddress.ip_address(value))


class BgpPeers(PartialGenerator):
    """BGP peers from the routing intent: in the global table or a platform VPN instance,
    with route-policies and prefix lists per direction.

    Owns exactly the peers in intent or retired, by address: hand-made peers
    are never removed (auto-import adopts them first). Verified on a test switch: peer declared in
    the BGP view or BGP-VPN instance view, enabled and filtered in the address family.
    """

    TAGS = ["routing", "bgp"]

    def acl_huawei(self, device: Any) -> str:
        # A peer at a firewall's address is that service's session (FirewallBgp): a retired peer
        # whose address a firewall service took since is handed over, not owned twice.
        firewalls = firewall_hops(device)
        peers = [p for p in owned(device, "bgp_peers") if (p.get("vpn"), address(p["address"])) not in firewalls]
        if not peers:
            return ""
        rows = ["bgp */\\d+/ %cant_delete=1"]
        global_ = sorted({address(p["address"]) for p in peers if not p.get("vpn")})
        rows += [f"    peer {a} ~" for a in global_]
        for af in ("ipv4-family", "ipv6-family"):
            here = sorted({address(p["address"]) for p in peers if not p.get("vpn") and family(p) == af})
            if here:
                rows += [f"    {af} unicast %cant_delete=1", *(f"        peer {a} ~" for a in here)]
        for parent, selected in ((f"vpn-instance {SEG}", [p for p in peers if is_segment_vpn(p.get("vpn"))]),
                                 (f"vpn-instance {SERVICE_VPN}",
                                  [p for p in peers if p.get("vpn") and not is_segment_vpn(p["vpn"])])):
            if not selected:
                continue
            rows += [f"    {parent} %cant_delete=1", *(f"        peer {a} ~" for a in sorted({address(p["address"]) for p in selected}))]
            for af in ("ipv4-family", "ipv6-family"):
                here = sorted({address(p["address"]) for p in selected if family(p) == af})
                if here:
                    rows += [f"    {af} {parent} %cant_delete=1", *(f"        peer {a} ~" for a in here)]
        return "\n".join(rows)

    def run_huawei(self, device: Any) -> Iterator[str | tuple[str, ...]]:
        peers = device_routing(device).get("bgp_peers") or []
        if not peers:
            return
        for peer in peers:
            check_vpn(device, peer.get("vpn"), f"BGP peer {peer['address']}")
        global_ = [p for p in peers if not p.get("vpn")]
        vpns = sorted({p["vpn"] for p in peers if p.get("vpn")})
        with self.block("bgp", fabric_asn(device)):
            for peer in global_:
                yield "peer", address(peer["address"]), "as-number", peer["asn"]
            for af in ("ipv4-family", "ipv6-family"):
                if here := [p for p in global_ if family(p) == af]:
                    with self.block(af, "unicast"):
                        for peer in here:
                            yield from _family_lines(peer)
            for vpn in vpns:
                with self.block("vpn-instance", vpn):
                    for peer in (p for p in peers if p.get("vpn") == vpn):
                        yield "peer", address(peer["address"]), "as-number", peer["asn"]
            for af in ("ipv4-family", "ipv6-family"):
                for vpn in vpns:
                    if here := [p for p in peers if p.get("vpn") == vpn and family(p) == af]:
                        with self.block(af, "vpn-instance", vpn):
                            for peer in here:
                                yield from _family_lines(peer)

    # EOS (vEOS-lab 4.33 config session): the peer under `router bgp` or its VRF block, enabled and
    # filtered in that level's `address-family ipv4` (the fabric has `no bgp default ipv4-unicast`).
    # VRF rows are written as TenantVrfs writes them, so a VRF stays deletable by its owner.
    def acl_arista(self, device: Any) -> str:
        from generators.tenant_vrfs import SEGMENT_VRF

        firewalls = firewall_hops(device)
        peers = [p for p in owned(device, "bgp_peers") if (p.get("vpn"), address(p["address"])) not in firewalls]
        if not peers:
            return ""

        def level(indent: str, selected: list) -> list[str]:
            found = sorted({eos_address(p["address"]) for p in selected})
            rows = [f"{indent}neighbor {a} ~" for a in found]
            for family, six in (("ipv4", False), ("ipv6", True)):
                if mine := [a for a in found if (":" in a) == six]:
                    rows += [f"{indent}address-family {family} %cant_delete=1", *(f"{indent}    neighbor {a} ~" for a in mine)]
            return rows

        rows = ["router bgp */\\d+/ %cant_delete=1"]
        if global_ := [p for p in peers if not p.get("vpn")]:
            rows += level("    ", global_)
        if segment := [p for p in peers if is_segment_vpn(p.get("vpn"))]:
            rows += [f"    vrf */{SEGMENT_VRF}/ %cant_delete=1", *level("        ", segment)]
        for vrf in sorted({p["vpn"] for p in peers if p.get("vpn") and not is_segment_vpn(p["vpn"])}):
            rows += [f"    vrf {vrf} %cant_delete=1", *level("        ", [p for p in peers if p.get("vpn") == vrf])]
        return "\n".join(rows)

    def run_arista(self, device: Any) -> Iterator[str | tuple[str, ...]]:
        peers = device_routing(device).get("bgp_peers") or []
        if not peers:
            return
        for peer in peers:
            check_vpn(device, peer.get("vpn"), f"BGP peer {peer['address']}")

        def level(selected: list) -> Iterator:
            for peer in selected:
                yield "neighbor", eos_address(peer["address"]), "remote-as", peer["asn"]
            for family, six in (("ipv4", False), ("ipv6", True)):   # each peer in its own family
                if mine := [p for p in selected if (":" in str(p["address"])) == six]:
                    with self.block("address-family", family):
                        for peer in mine:
                            yield from _eos_family(peer)

        with self.block("router bgp", fabric_asn(device)):
            if global_ := [p for p in peers if not p.get("vpn")]:
                yield from level(global_)
            for vrf in sorted({p["vpn"] for p in peers if p.get("vpn")}):
                with self.block("vrf", vrf):
                    yield from level([p for p in peers if p.get("vpn") == vrf])


def _eos_family(peer: dict) -> list[tuple]:
    """A peer's lines in EOS's `address-family ipv4`: activated, then its filters per direction."""
    hop = eos_address(peer["address"])
    lines = [("neighbor", hop, "activate")]
    for key, word, direction in (("import_policy", "route-map", "in"), ("export_policy", "route-map", "out"),
                                 ("import_prefix_list", "prefix-list", "in"), ("export_prefix_list", "prefix-list", "out")):
        if peer.get(key):
            lines.append(("neighbor", hop, word, peer[key], direction))
    return lines
