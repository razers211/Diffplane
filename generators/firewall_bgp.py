import ipaddress
from collections.abc import Iterator
from typing import Any

from annet.generators import PartialGenerator

from generators.bgp_evpn import fabric_asn
from generators.bgp_peers import _eos_family
from generators.fabric import (address, device_routing, firewall_hops, has_overlay, in_segment, is_segment_vpn,
                               local_services, owned,
                               retired_firewalls, scheme_vpns, service_scheme, service_vpn, v6)

FILTERS = (("import_policy", "route-policy", "import"), ("export_policy", "route-policy", "export"),
           ("import_prefix_list", "ip-prefix", "import"), ("export_prefix_list", "ip-prefix", "export"))


def _filtered(device: Any) -> set[str]:
    """Firewall next hops whose session has filters in routing intent, or had (retired), or was a
    routing-intent peer before a firewall service took its address: only their filter lines are the
    platform's; filters typed by hand on another session stay."""
    hops = firewall_hops(device)
    return ({address(s["address"]) for s in owned(device, "service_sessions")}
            | {address(p["address"]) for p in owned(device, "bgp_peers") if (p.get("vpn"), address(p["address"])) in hops})


def _filters(device: Any) -> dict[tuple[str, str], dict]:
    """(VPN instance, next hop as displayed) -> that firewall session's filters in routing intent."""
    return {(s["vpn"], address(s["address"])): s for s in device_routing(device).get("service_sessions") or []}


def _filter_lines(session: dict | None, hop: str) -> Iterator[tuple]:
    for key, word, direction in FILTERS if session else ():
        if session.get(key):
            yield "peer", hop, word.replace("ip-", "ipv6-") if ":" in hop else word, session[key], direction
    if session and session.get("allow_as_loop"):
        yield "peer", hop, "allow-as-loop"   # V300 stores allow-as-loop 1 bare


class FirewallBgp(PartialGenerator):
    """BGP with each firewall that has an ASN, inside its service VPN instance: eBGP, or iBGP when
    the ASN is the fabric's. Its filters come from routing intent.

    The leaf advertises the segment subnets it stitches to the firewall (import-route
    static: the inter-VPN routes into the segments) and learns the firewall's routes.
    BFD at default timers. Format seen on a test switch (V300, `display configuration
    candidate changes`): the peer is declared in the BGP-VPN instance view, enabled in
    the address family; peers cannot be declared in the family with `bgp yang-mode enable`.
    """

    TAGS = ["tenants", "firewall", "bgp"]

    def acl_huawei(self, device: Any) -> str:
        if not has_overlay(device):
            return ""
        # BgpEvpn owns (and alone may delete) the bgp line; TenantBgp owns segment instances. Every other
        # BGP-VPN instance and family is a service's container, owned by kind (listed in NetBox
        # or not). Inside them only the firewall's own peer lines (by its next hop: they go when
        # the ASN is cleared) and import-route static; other peers are routing objects.
        # ISP services have no session here: theirs is a routing-intent peer (BgpPeers).
        segment_names = set(scheme_vpns(device))
        segment = lambda vrf: is_segment_vpn(vrf) or vrf in segment_names   # noqa: E731
        everyone = [s for s in local_services(device) if s.kind == "firewall"]
        # Services sharing an instance: a deleted firewall's session goes by its
        # next hops while the instance stays (retired until a verified deploy).
        retired = [r for r in retired_firewalls(device) if len(r) > 1]
        hops4 = [s.next_hop for s in everyone if not in_segment(device, s)]
        hops6 = [s.ipv6.next_hop for s in everyone if s.ipv6 is not None and not in_segment(device, s)]
        for r in retired:
            if not segment(r[0]):
                hops4 += [h for h in r[1:] if ":" not in h]
                hops6 += [h for h in r[1:] if ":" in h]
        filtered = _filtered(device)
        owned_filters = lambda hop: ([f"        peer {hop} route-policy ~", f"        peer {hop} ip-prefix ~",   # noqa: E731
                                      f"        peer {hop} ipv6-prefix ~", f"        peer {hop} allow-as-loop ~",
                                      f"        peer {hop} allow-as-loop"] if hop in filtered else [])
        vpn = service_vpn(device)
        rows = ["bgp */\\d+/ %cant_delete=1", f"    vpn-instance {vpn}"]
        rows += [f"        peer {hop} ~" for hop in hops4 + hops6]
        rows += [f"    ipv4-family vpn-instance {vpn}", "        import-route static"]
        rows += [line for hop in hops4 for line in (f"        peer {hop} enable", *owned_filters(hop))]
        # the IPv6 session and family.
        rows += [f"    ipv6-family vpn-instance {vpn}", "        import-route static"]
        rows += [line for hop in hops6 for line in (f"        peer {hop} enable", *owned_filters(hop))]
        # A firewall in a segment's instance: TenantBgp owns those blocks and `import-route static`;
        # only the firewall's own peer lines here.
        inside: dict[str, list[str]] = {}
        for s in everyone:
            if in_segment(device, s):
                inside.setdefault(s.vrf, []).extend([s.next_hop] + ([s.ipv6.next_hop] if s.ipv6 else []))
        for r in retired:
            if segment(r[0]):
                inside.setdefault(r[0], []).extend(r[1:])
        for vrf, hops in sorted(inside.items()):
            hops = sorted(set(hops))
            rows += [f"    vpn-instance {vrf} %cant_delete=1", *(f"        peer {h} ~" for h in hops)]
            rows += [f"    ipv4-family vpn-instance {vrf} %cant_delete=1",
                     *(line for h in hops if ":" not in h for line in (f"        peer {h} enable", *owned_filters(h)))]
            rows += [f"    ipv6-family vpn-instance {vrf} %cant_delete=1",
                     *(line for h in hops if ":" in h for line in (f"        peer {h} enable", *owned_filters(h)))]
        return "\n".join(rows)

    def run_huawei(self, device: Any) -> Iterator[str | tuple[str, ...]]:
        if not has_overlay(device):
            return
        services = [s for s in local_services(device) if s.kind == "firewall" and s.asn is not None]
        if not services:
            return
        filters = _filters(device)
        by_vrf: dict[str, list] = {}   # services sharing a VPN instance: one block each
        for service in services:
            by_vrf.setdefault(service.vrf, []).append(service)
        with self.block("bgp", fabric_asn(device)):
            for vrf, group in sorted(by_vrf.items()):
                with self.block("vpn-instance", vrf):
                    for service in group:
                        scheme = service_scheme(device, service.name)   # an imported fabric's iBGP to its firewall contexts
                        vlanif = f"Vlanif{service.vlan}"
                        own = service.main_address(device.name)
                        yield "peer", service.next_hop, "as-number", service.asn
                        if own is not None:   # BGP over M-LAG: sourced from this switch's own address
                            yield "peer", service.next_hop, "connect-interface", vlanif, str(own.ip)
                        elif scheme.get("connect_interface"):
                            yield "peer", service.next_hop, "connect-interface", vlanif
                        if scheme.get("bfd", True):
                            yield "peer", service.next_hop, "bfd enable"
                        if service.ipv6 is not None:
                            own6 = dict(service.ipv6.leaf_addresses).get(device.name)
                            yield "peer", service.ipv6.next_hop, "as-number", service.asn
                            if own6 is not None:
                                yield ("peer", service.ipv6.next_hop, "connect-interface", vlanif,
                                       v6(ipaddress.IPv6Interface(own6).ip))
                            yield "peer", service.ipv6.next_hop, "bfd enable"
            for vrf, group in sorted(by_vrf.items()):
                with self.block("ipv4-family vpn-instance", vrf):
                    if not in_segment(device, group[0]):   # in a segment's family it is TenantBgp's
                        yield "import-route static"
                    for service in group:
                        yield "peer", service.next_hop, "enable"
                        yield from _filter_lines(filters.get((vrf, service.next_hop)), service.next_hop)
            for vrf, group in sorted(by_vrf.items()):
                sixes = [s for s in group if s.ipv6 is not None]
                if sixes:
                    with self.block("ipv6-family vpn-instance", vrf):
                        if not in_segment(device, group[0]):
                            yield "import-route static"
                        for service in sixes:
                            yield "peer", service.ipv6.next_hop, "enable"
                            yield from _filter_lines(filters.get((vrf, service.ipv6.next_hop)), service.ipv6.next_hop)

    # EOS (vEOS-lab 4.33 config session): the session in the service's VRF block, enabled in its
    # `address-family ipv4` (the fabric has `no bgp default ipv4-unicast`). The VRF block itself and
    # its `redistribute static` are TenantVrfs'; only the firewall's own neighbor lines are owned here.
    def acl_arista(self, device: Any) -> str:
        if not has_overlay(device):
            return ""
        hops: dict[str, set[str]] = {}
        for s in local_services(device):
            if s.kind == "firewall":
                hops.setdefault(s.vrf, set()).add(s.next_hop)
        for r in retired_firewalls(device):
            hops.setdefault(r[0], set()).update(h for h in r[1:] if ":" not in h)
        rows = ["router bgp */\\d+/ %cant_delete=1"]
        for vrf, found in sorted(hops.items()):
            rows += [f"    vrf {vrf} %cant_delete=1", *(f"        neighbor {h} ~" for h in sorted(found)),
                     "        address-family ipv4 %cant_delete=1", *(f"            neighbor {h} ~" for h in sorted(found))]
        return "\n".join(rows)

    def run_arista(self, device: Any) -> Iterator[str | tuple[str, ...]]:
        if not has_overlay(device):
            return
        services = [s for s in local_services(device) if s.kind == "firewall" and s.asn is not None]
        if not services:
            return
        by_vrf: dict[str, list] = {}
        for service in services:
            by_vrf.setdefault(service.vrf, []).append(service)
        filters = _filters(device)   # the session's route-maps and prefix lists from routing intent
        with self.block("router bgp", fabric_asn(device)):
            for vrf, group in sorted(by_vrf.items()):
                with self.block("vrf", vrf):
                    for service in group:
                        yield "neighbor", service.next_hop, "remote-as", service.asn
                        yield "neighbor", service.next_hop, "bfd"
                        if (filters.get((vrf, service.next_hop)) or {}).get("allow_as_loop"):
                            yield "neighbor", service.next_hop, "allowas-in 1"
                    with self.block("address-family ipv4"):
                        for service in group:
                            yield from _eos_family({**(filters.get((vrf, service.next_hop)) or {}),
                                                    "address": service.next_hop})
