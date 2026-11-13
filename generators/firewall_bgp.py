from collections.abc import Iterator
from typing import Any

from annet.generators import PartialGenerator

from generators.bgp_evpn import fabric_asn
from generators.fabric import has_overlay, local_services, service_scheme, service_vpn


class FirewallBgp(PartialGenerator):
    """eBGP with each firewall that has an ASN, inside its service VPN instance.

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
        firewalls = [s for s in local_services(device) if s.kind == "firewall"]
        vpn = service_vpn(device)
        rows = ["bgp */\\d+/ %cant_delete=1", f"    vpn-instance {vpn}"]
        sixes = [s.ipv6.next_hop for s in firewalls if s.ipv6 is not None]
        rows += [f"        peer {hop} ~" for hop in [s.next_hop for s in firewalls] + sixes]
        rows += [f"    ipv4-family vpn-instance {vpn}", "        import-route static"]
        rows += [f"        peer {s.next_hop} enable" for s in firewalls]
        # the IPv6 session and family.
        rows += [f"    ipv6-family vpn-instance {vpn}", "        import-route static"]
        rows += [f"        peer {hop} enable" for hop in sixes]
        return "\n".join(rows)

    def run_huawei(self, device: Any) -> Iterator[str | tuple[str, ...]]:
        if not has_overlay(device):
            return
        services = [s for s in local_services(device) if s.kind == "firewall" and s.asn is not None]
        if not services:
            return
        with self.block("bgp", fabric_asn(device)):
            for service in services:
                scheme = service_scheme(device, service.name)   # an imported fabric's iBGP to its firewall contexts
                with self.block("vpn-instance", service.name):
                    yield "peer", service.next_hop, "as-number", service.asn
                    if scheme.get("connect_interface"):
                        yield "peer", service.next_hop, "connect-interface", f"Vlanif{service.vlan}"
                    if scheme.get("bfd", True):
                        yield "peer", service.next_hop, "bfd enable"
                    if service.ipv6 is not None:
                        yield "peer", service.ipv6.next_hop, "as-number", service.asn
                        yield "peer", service.ipv6.next_hop, "bfd enable"
            for service in services:
                with self.block("ipv4-family vpn-instance", service.name):
                    yield "import-route static"
                    yield "peer", service.next_hop, "enable"
            for service in services:
                if service.ipv6 is not None:
                    with self.block("ipv6-family vpn-instance", service.name):
                        yield "import-route static"
                        yield "peer", service.ipv6.next_hop, "enable"
