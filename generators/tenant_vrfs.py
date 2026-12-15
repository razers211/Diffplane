from collections.abc import Iterator
from typing import Any

from annet.generators import PartialGenerator

from generators import naming
from generators.bgp_evpn import fabric_asn
from generators.fabric import (own_loopback, MANAGED_VPN, centralized, firewalled_here, in_segment, service_scheme, managed_vpn,
                               has_overlay, local_services, mlag_peer_name, routed_segments, service_vrfs, tenant_vrfs)

# A segment's VRF is <name>-<bd_id>, a shape no other VRF has (service names may not end in
# -<digits>, an Arista fabric's management VRF may not have it). Arista switches own VRFs of
# that shape and services' VRFs by exact name (service_vrfs) only: the management VRF is never touched.
SEGMENT_VRF = naming.SEGMENT_VRF_RE.pattern


class TenantVrfs(PartialGenerator):
    """VPN instances: one per routed segment (<name>-<bd_id>), plus the firewall
    service instances on the leaf that hosts them.

    Segment instance: RD <LoopBack0>:<bd_id>, L3 VNI = L2 VNI + 1,000,000, L3 route target
    <ASN>:<L3 VNI> imported and exported for EVPN, plus the L3 route targets of explicitly
    peered segments imported; in a centralized fabric the RD only, on the gateway pair.
    Service instance: RD <LoopBack0>:<VLAN>, plain routing, no
    L3 VNI. Verified on the lab switch (V300R023).
    """

    TAGS = ["tenants", "vrfs"]

    def acl_huawei(self, device: Any) -> str:
        if not has_overlay(device):
            return ""
        # Every VPN instance but the system ones: a deleted service's instance is removed too.
        return f"ip vpn-instance {managed_vpn(device, MANAGED_VPN)}\n    ~ %global"

    def run_huawei(self, device: Any) -> Iterator[str | tuple[str, ...]]:
        if not has_overlay(device):
            return
        segments, services = tenant_vrfs(device), local_services(device)
        if not segments and not services:
            return
        router_id = own_loopback(device).ip
        asn = fabric_asn(device)
        routed = routed_segments(device)
        for segment in segments:
            l3 = segment.has_l3(device)   # centralized: all routing on the gateway pair, no L3 VNI
            rd = segment.scheme.get("rd") or f"{router_id}:{segment.bd_id}"
            targets = [segment.l3_rt(asn)]
            # centralized peering is static routes (SegmentPeering), not route targets
            imports = [] if centralized(device) else [routed[p].l3_rt(asn) for p in segment.peers if p in routed]
            with self.block("ip vpn-instance", segment.vrf):
                with self.block("ipv4-family"):
                    yield "route-distinguisher", rd
                    if l3:
                        yield "vpn-target", targets[0], "export-extcommunity evpn"
                        yield "vpn-target", targets[0], "import-extcommunity evpn"
                        for rt in imports:
                            yield "vpn-target", rt, "import-extcommunity evpn"
                if segment.ipv6 is not None:
                    # its own RD and the same L3 route targets; the instance's L3 VNI serves both
                    # families (`ipv6-family` offers no vxlan).
                    with self.block("ipv6-family"):
                        yield "route-distinguisher", rd
                        if l3:
                            yield "vpn-target", targets[0], "export-extcommunity evpn"
                            yield "vpn-target", targets[0], "import-extcommunity evpn"
                            for rt in imports:
                                yield "vpn-target", rt, "import-extcommunity evpn"
                if l3:
                    yield "vxlan vni", segment.l3_vni
        # One instance per VPN name: services may share one, which keeps the RD of
        # the service that made it; a service in a segment's instance has none of its own.
        instances: dict[str, tuple[int, bool]] = {}
        six_vrfs = {s.vrf for s in services if s.ipv6 is not None}
        for service in services:
            if in_segment(device, service):
                continue
            rd_vlan, six = instances.get(service.vrf, (service.rd_vlan or service.vlan, False))
            instances[service.vrf] = (rd_vlan, six or service.ipv6 is not None)
        for vrf, (rd_vlan, six) in sorted(instances.items()):
            rd = service_scheme(device, vrf).get("rd") or f"{router_id}:{rd_vlan}"
            with self.block("ip vpn-instance", vrf):
                with self.block("ipv4-family"):
                    yield "route-distinguisher", rd
                if six:   # as a segment's
                    with self.block("ipv6-family"):
                        yield "route-distinguisher", rd

    # Arista EOS: a VRF per routed segment with its L3 VNI on Vxlan1 and its EVPN routes in BGP
    # (RD <Loopback0>:<bd_id>, the L3 route target both ways, peered segments' imported, connected
    # routes redistributed; a dual-stack segment's IPv6 routing and IPv6 family too, and a service's
    # VRF the same once the service has IPv6). Symmetric fabrics only.
    # An MLAG pair's shared VTEP advertises the pair's system MAC as router MAC, so routed traffic
    # sent to the VTEP is accepted by either switch.
    def acl_arista(self, device: Any) -> str:
        if not has_overlay(device):
            return ""
        lines = [f"vrf instance */{SEGMENT_VRF}/", "    ~ %global", f"ip routing vrf */{SEGMENT_VRF}/",
                 f"ipv6 unicast-routing vrf */{SEGMENT_VRF}/", "interface Vxlan1", "    vxlan vrf ~", "    vxlan virtual-router ~",
                 "router bgp */\\d+/ %cant_delete=1", f"    vrf */{SEGMENT_VRF}/",
                 # inside a VRF only these: its peers are routing objects (FirewallBgp, routing intent)
                 "        rd ~", "        router-id ~", "        route-target ~", "        redistribute ~",
                 "        address-family ipv6", "            redistribute ~"]
        for name in service_vrfs(device):   # by exact name: a VRF the platform never made is left alone
            lines[7:7] = [f"vrf instance {name}", "    ~ %global", f"ip routing vrf {name}", f"ipv6 unicast-routing vrf {name}"]
            lines += [f"    vrf {name}", "        rd ~", "        router-id ~", "        redistribute ~",
                      "        address-family ipv6", "            redistribute ~"]
        return "\n".join(lines)

    def run_arista(self, device: Any) -> Iterator[str | tuple[str, ...]]:
        if not has_overlay(device):
            return
        segments, services = tenant_vrfs(device), local_services(device)
        if not segments and not services:
            return
        router_id = own_loopback(device).ip
        asn = fabric_asn(device)
        routed = routed_segments(device)
        stitched = {s.vni for s in firewalled_here(device)}   # their default route via the firewall, to every leaf
        firewalls6 = {s.name for s in services if s.ipv6 is not None}
        stitched6 = {s.vni for s in firewalled_here(device) if s.firewall in firewalls6}
        # one VRF per service name; services sharing one keep the RD of the service that made it
        instances: dict[str, tuple[int, bool]] = {}
        six_vrfs = {s.vrf for s in services if s.ipv6 is not None}
        for service in services:
            if not in_segment(device, service):
                rd_vlan, bgp = instances.get(service.vrf, (service.rd_vlan or service.vlan, False))
                instances[service.vrf] = (rd_vlan, bgp or (service.kind == "firewall" and service.asn is not None))
        for vrf in [s.vrf for s in segments] + sorted(instances):
            yield "vrf instance", vrf
        for vrf in [s.vrf for s in segments] + sorted(instances):
            yield "ip routing vrf", vrf
        for segment in segments:
            if segment.ipv6 is not None:
                yield "ipv6 unicast-routing vrf", segment.vrf
        for vrf in sorted(set(instances) & six_vrfs):
            yield "ipv6 unicast-routing vrf", vrf
        if segments:
            with self.block("interface", "Vxlan1"):
                if mlag_peer_name(device) is not None:
                    yield "vxlan virtual-router encapsulation mac-address mlag-system-id"
                for segment in segments:
                    yield "vxlan vrf", segment.vrf, "vni", segment.l3_vni
        with self.block("router bgp", asn):
            for segment in segments:
                imports = {segment.l3_vni} | {routed[p].l3_vni for p in segment.peers if p in routed}
                with self.block("vrf", segment.vrf):
                    yield "rd", f"{router_id}:{segment.bd_id}"
                    # EOS keeps BGP off in a VRF with no address of the switch's own ("Missing Router
                    # ID": a border leaf's segment VRFs, vEOS-lab 4.33), whatever the global router-id.
                    yield "router-id", str(router_id)
                    for vni in sorted(imports):
                        yield "route-target import evpn", f"{asn}:{vni}"
                    yield "route-target export evpn", segment.l3_rt(asn)
                    yield "redistribute connected"
                    if segment.vni in stitched:
                        yield "redistribute static"
                    if segment.ipv6 is not None:   # the same EVPN route targets carry both families
                        with self.block("address-family ipv6"):
                            yield "redistribute connected"
                            if segment.vni in stitched6:   # its IPv6 default via the firewall
                                yield "redistribute static"
            for vrf, (rd_vlan, bgp) in sorted(instances.items()):
                with self.block("vrf", vrf):
                    yield "rd", f"{router_id}:{rd_vlan}"
                    yield "router-id", str(router_id)
                    if bgp:   # the segment subnets leaked in, sent to the firewall
                        yield "redistribute static"
                        if vrf in six_vrfs:
                            with self.block("address-family ipv6"):
                                yield "redistribute static"
