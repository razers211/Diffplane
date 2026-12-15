import ipaddress
from collections.abc import Iterator
from typing import Any

from annet.generators import PartialGenerator

from generators import naming
from generators.fabric import (centralized, gateway_segments, ip_with_mask, has_overlay, local_services, not_management, routed_segments,
                               services, v6, v6_interface)


class MissingGatewayMac(Exception):
    pass


class Gateways(PartialGenerator):
    """Anycast gateway: a VBDIF per routed segment attached on the leaf (symmetric), or per
    routed segment of the fabric on the gateway pair (centralized).

    Bound to the segment's VPN instance, same address and fabric-wide MAC on every leaf.
    Verified on the lab switch (V300R023).

    DHCP relay lives here too, because this generator owns every line under a VBDIF: the
    servers, the per-leaf relay loopback as giaddr, Option 82 link-selection and server-id-override
    (forms from console tests). Only where this switch's relay loopback
    exists in NetBox: a VBDIF never relays from the shared gateway address.
    """

    TAGS = ["tenants", "gateways"]

    def acl_huawei(self, device: Any) -> str:
        if not has_overlay(device):
            return ""
        return f"interface */Vbdif{not_management(device, 'bridge_domains')}\\d+/  %cant_delete=0\n    ~ %global"

    def run_huawei(self, device: Any) -> Iterator[str | tuple[str, ...]]:
        if not has_overlay(device):
            return
        segments = gateway_segments(device)
        if not segments:
            return
        mac = (device.config_context or {}).get("fabric", {}).get("gateway_mac")
        if not mac:
            raise MissingGatewayMac(f"{device.name}: fabric.gateway_mac is not set in the fabric YAML")
        for segment in segments:
            scheme = segment.scheme   # an imported fabric's own gateway forms
            with self.block("interface", f"Vbdif{segment.bd_id}"):
                yield "ip binding vpn-instance", segment.vrf
                yield "ip address", ip_with_mask(segment.gateway)
                if scheme.get("arp_broadcast_detect"):
                    yield "arp broadcast-detect enable"
                yield "mac-address", scheme.get("gateway_mac") or mac
                if scheme.get("anycast", True):
                    yield "vxlan anycast-gateway enable"
                if not centralized(device) or scheme.get("arp_collect_host"):
                    # Host routes over EVPN serve distributed gateways only.
                    yield "arp collect host enable"
                yield from _ipv6(device, segment)
                yield from _relay(device, segment)


    # Arista EOS: an anycast SVI per routed segment attached here, in the segment's VRF, with the
    # fabric's gateway MAC as the virtual router MAC (stored as 02:00:00:00:01:60). Owns every
    # VLAN interface but the MLAG peer VLAN's (MlagBypass's).
    def acl_arista(self, device: Any) -> str:
        from generators.mlag_bypass import reserved_vlans

        if not has_overlay(device):
            return ""
        keep = reserved_vlans(device)
        return "\n".join(["ip virtual-router mac-address ~",
                          f"interface */Vlan{keep}\\d+/  %cant_delete=0", "    ~ %global"])

    def run_arista(self, device: Any) -> Iterator[str | tuple[str, ...]]:
        if not has_overlay(device):
            return
        segments, services = gateway_segments(device), local_services(device)
        paired = [s for s in services if s.main_address(device.name) is not None]
        if segments or paired:
            mac = (device.config_context or {}).get("fabric", {}).get("gateway_mac")
            if not mac:
                raise MissingGatewayMac(f"{device.name}: fabric.gateway_mac is not set in the fabric YAML")
            digits = mac.replace("-", "").lower()
            yield "ip virtual-router mac-address", ":".join(digits[i:i + 2] for i in range(0, 12, 2))
        for segment in segments:
            with self.block("interface", f"Vlan{segment.bd_id}"):
                yield "vrf", segment.vrf
                yield "ip address virtual", segment.gateway.with_prefixlen
                if (six := segment.ipv6) is not None:
                    # vEOS-lab 4.33: stored as typed; EOS sends router advertisements unless disabled.
                    yield "ipv6 enable"
                    yield "ipv6 address virtual", six.gateway.with_prefixlen
                    if six.hosts == "none":
                        yield "ipv6 nd ra disabled"
                    elif six.hosts == "dhcpv6":
                        yield "ipv6 nd managed-config-flag"
                        yield "ipv6 nd other-config-flag"
                yield from _relay_arista(device, segment)
        # A service's VLAN interface in its VRF. On an MLAG pair each switch's own address, and the
        # shared one as the pair's virtual router (VARP, the fabric's virtual MAC): the firewall routes
        # to the shared address and keeps a BGP session with each switch's own.
        for service in services:
            with self.block("interface", f"Vlan{service.vlan}"):
                yield "vrf", service.vrf
                if (own := service.main_address(device.name)) is None:
                    yield "ip address", service.address.with_prefixlen
                else:
                    yield "ip address", own.with_prefixlen
                    yield "ip virtual-router address", str(service.address.ip)
                if (six := service.ipv6) is not None:   # the same in IPv6 (vEOS-lab 4.33, stored as typed)
                    yield "ipv6 enable"
                    if (own6 := dict(six.leaf_addresses).get(device.name)) is None:
                        yield "ipv6 address", six.address.with_prefixlen
                    else:
                        yield "ipv6 address", ipaddress.IPv6Interface(own6).with_prefixlen
                        yield "ipv6 virtual-router address", str(six.address.ip)



def _relay_arista(device: Any, segment) -> Iterator[str | tuple[str, ...]]:
    """EOS relays from the segment's own VRF, sourced from its relay loopback: a peered segment's
    server is reached through the imported routes, one behind the firewall through the default
    route (FirewallServices routes the loopbacks back). Whether EOS then adds Option 82's
    link-selection and server-id-override sub-options is unverified (no DHCP client in the lab)."""
    relay = segment.relay
    if relay is None:
        return
    loopback = naming.loopback(naming.ARISTA, relay.loopback)
    if relay.servers and relay.address(device.name) is not None:
        for server in relay.servers:
            yield "ip helper-address", str(ipaddress.ip_address(server.address)), "source-interface", loopback
    six = segment.ipv6
    if six is not None and six.hosts == "dhcpv6" and six.servers and relay.address6(device.name) is not None:
        for server in six.servers:
            yield "ipv6 dhcp relay destination", str(ipaddress.ip_address(server.address)), "local-interface", loopback

def _ipv6(device: Any, segment) -> Iterator[str | tuple[str, ...]]:
    """The IPv6 anycast gateway (::1 of the segment's /64) next to the IPv4 one, and how its
    hosts get addresses: router advertisements (halted by default on V300) for SLAAC and DHCPv6,
    the managed and other flags and the relay for DHCPv6."""
    six = segment.ipv6
    if six is None:
        return
    yield "ipv6 enable"
    yield "ipv6 address", v6_interface(six.gateway)
    if not centralized(device):
        yield "ipv6 nd collect host enable"
    if six.hosts == "none":
        return
    yield "ipv6 nd ra halt disable"
    if six.hosts == "dhcpv6":
        yield "ipv6 nd autoconfig managed-address-flag"
        yield "ipv6 nd autoconfig other-flag"
        relay = segment.relay
        if six.servers and relay is not None and relay.address6(device.name) is not None:
            routed = routed_segments(device)
            for server in six.servers:
                if server.service:
                    yield "dhcpv6 relay destination", v6(server.address), "vpn-instance", _vrf(device, server.service)
                elif server.segment is not None and server.segment in routed:
                    yield "dhcpv6 relay destination", v6(server.address), "vpn-instance", routed[server.segment].vrf
                else:
                    yield "dhcpv6 relay destination", v6(server.address)
            yield "dhcpv6 relay source-interface", relay.interface


def _relay(device: Any, segment) -> Iterator[str | tuple[str, ...]]:
    relay = segment.relay
    if relay is None or not relay.servers or relay.address(device.name) is None:
        return
    routed = routed_segments(device)
    yield "dhcp select relay"
    for server in relay.servers:
        if server.service:
            yield "dhcp relay server-ip", server.address, "vpn-instance", _vrf(device, server.service)
        elif server.segment is not None and server.segment in routed:
            yield "dhcp relay server-ip", server.address, "vpn-instance", routed[server.segment].vrf
        else:   # the segment's own VPN instance: the VBDIF's
            yield "dhcp relay server-ip", server.address
    yield "dhcp relay giaddr source-interface", relay.interface
    yield "dhcp option82 link-selection insert enable"
    yield "dhcp option82 server-id-override insert enable"
    yield "dhcp relay information enable"


def _vrf(device: Any, service: str) -> str:
    """The VPN instance a relay server behind a service is reached in (services share them)."""
    found = services(device).get(service)
    return found.vrf if found else service
