import ipaddress
from collections.abc import Iterator
from typing import Any

from annet.generators import PartialGenerator

from generators.bgp_evpn import fabric_asn
from generators.fabric import (FRONT_PANEL_PORT, _interface, device_value, fabric_links, imported_vpns, ip_with_mask, is_leaf,
                               loopback, management_vrf, netstream_vpn, port_segments, services)

RECORD = "FLOWS-VXLAN"
RATE = 1024
MANAGEMENT_VPN = "_management_vpn_"
SOURCE_LOOPBACK = "LoopBack1023"   # the in-band source; the DhcpRelay generator stops at LoopBack1022
MATCH = ("source-address", "destination-address", "protocol", "source-port", "destination-port")
COLLECT = ("counter bytes", "counter packets", "interface input")


def netstream(device: Any) -> dict | None:
    """The fabric's NetStream setting (Fabric page): {"host", "port"} while it is on."""
    setting = ((device.config_context or {}).get("fabric") or {}).get("netstream") or {}
    return setting if setting.get("enabled") else None


def management_address(device: Any) -> str | None:
    meth = _interface(device, "MEth0/0/0")
    if meth is None or not meth.ip_addresses:
        return None
    return meth.ip_addresses[0].address.split("/")[0]


def inband_source(device: Any) -> tuple[str, str] | None:
    """(VPN instance, this switch's /32) when it exports in-band: records sent over
    MEth may be counted by a switch but never arrive, so a chosen switch exports from its own
    loopback in a VPN instance that reaches the collector."""
    inband = (netstream(device) or {}).get("inband") or {}
    address = (inband.get("sources") or {}).get(device.name)
    return (inband["vpn"], address) if address and inband.get("vpn") else None


def advertised_vpns(device: Any) -> list[str]:
    """Instances this switch already had whose static routes it announces over EVPN to the switches the
    platform created them on (the instance's default route towards them), while it does."""
    setting = netstream(device) or {}
    inband = setting.get("inband") or {}
    vpn = inband.get("vpn")
    return [vpn] if inband.get("created") and vpn in imported_vpns(device) else []


def owned_bgp_vpns(device: Any) -> list[str]:
    """The BGP sections this generator owns here: the instance it creates, and those it ever announced
    from where they already existed (`owned_vpns`, never shrinks: removed when in-band stops)."""
    owned = (((device.config_context or {}).get("fabric") or {}).get("netstream") or {}).get("owned_vpns") or []
    created = netstream_vpn(device)
    return sorted({*([created] if created else []), *(v for v in owned if v in imported_vpns(device))})


def edge_ports(device: Any) -> list[str]:
    """Where traffic enters the fabric: ports and trunks carrying segments, service ports, and the VLAN
    trunks an import kept (imported fabrics: its services have no port of their own, service_port null)."""
    ports = {s.port for s in port_segments(device)}
    ports |= {s.port for s in services(device).values() if s.on(device.name)}
    ports |= set(device_value(device, "vlan_trunks", {}) or {})
    return sorted(p for p in ports if p is not None and not p.startswith("MEth"))


def uplinks(device: Any) -> list[str]:
    """A leaf's fabric links: overlay traffic arriving from other VTEPs, seen as VXLAN inner flows."""
    # shortcut: a record on an Eth-Trunk link (an imported switch) is unverified on V300, so such links are
    # not sampled; try it on the console before adding them.
    return [link.interface for link in fabric_links(device)
            if not link.interface.startswith("Eth-Trunk")] if is_leaf(device) else []


class NetStream(PartialGenerator):
    """Sampled NetStream v9, per fabric from the Fabric page.

    Exported over MEth in `_management_vpn_` (only named as the path, never changed), source the
    switch's MEth address, or in-band from LoopBack1023 in a chosen VPN instance on chosen switches
    (its /32 from the fabric's NetStream source pool), DSCP 0 (mandatory on V300). Edge ports (segments, services) sample
    IPv4 flows 1:1024 inbound; a leaf's fabric links sample VXLAN inner flows 1:1024 through the
    flexible record FLOWS-VXLAN (V300 refuses a record without match keys on a port). Never MEth.
    Forms from no-commit console tests.

    Owns every `netstream` line, so turning NetStream off, or a port leaving the edge, removes
    them; hand-made NetStream configuration shows as a removal. Owns LoopBack1023 on every switch,
    so in-band turned off removes it; a hand-made LoopBack1023 shows as a removal.

    A chosen switch without the instance (`created`) gets
    it here with the existing instance's L3 VNI and route target, and BGP announcing its source over
    EVPN; switches that already had it (the spines) announce its static routes (the default) back.
    When in-band stops, the by-kind owners remove a created instance; the other switches' sections are this
    generator's (`owned_vpns`).
    """

    TAGS = ["netstream"]

    def acl_huawei(self, device: Any) -> str:
        return "\n".join([
            "netstream export ~",
            "netstream record ~ %cant_delete=0",
            "    ~ %global",
            f"interface {SOURCE_LOOPBACK} %cant_delete=0",
            "    ~ %global",
            f"interface {FRONT_PANEL_PORT} %cant_delete=1",
            "    netstream ~",
            "interface */Eth-Trunk\\d+/ %cant_delete=1",
            "    netstream ~",
            *([f"ip vpn-instance {created} %cant_delete=0", "    ~ %global"] if (created := netstream_vpn(device)) else []),
            *(["bgp */\\d+/ %cant_delete=1"] if (vpns := owned_bgp_vpns(device)) else []),
            *(line for vpn in vpns for line in (f"    vpn-instance {vpn}", f"    ipv4-family vpn-instance {vpn}",
                                                "        import-route direct", "        import-route static",
                                                "        default-route imported", "        advertise l2vpn evpn")),
        ])

    # EOS (vEOS-lab 4.33) has sFlow, not NetStream: sampled 1:1024 on the edge ports and their
    # Port-Channels only (`sflow interface disable default`, then `sflow enable` per port), sent over
    # the management VRF (only referenced) from Management1. The same collector decodes both
    # (GoFlow2's flow:// listener). Uplinks are not sampled: an sFlow sample of a VXLAN packet is
    # its outer header, and every flow is already seen at its edge port.
    # In-band (a chosen switch): sent through an existing VRF from Loopback1023, its /32 from the
    # fabric's source pool, instead of the management VRF.
    def acl_arista(self, device: Any) -> str:
        return "\n".join([
            "sflow ~",
            "interface Loopback1023 %cant_delete=0",
            "    ~ %global",
            "interface */(Ethernet|Port-Channel)\\d+(/\\d+)*/ %cant_delete=1",
            "    sflow ~",
        ])

    def run_arista(self, device: Any) -> Iterator[str | tuple[str, ...]]:
        setting = netstream(device)
        if setting is None:
            return
        vrf, source = management_vrf(device), "Management1"
        if (inband := inband_source(device)) is not None:
            vrf, address, source = inband[0], inband[1], "Loopback1023"
            with self.block("interface", source):
                yield "vrf", vrf
                yield "ip address", address
        yield "sflow sample", RATE
        yield "sflow vrf", vrf, "destination", setting["host"], setting["port"]
        yield "sflow vrf", vrf, "source-interface", source
        yield "sflow interface disable default"
        yield "sflow run"
        for port in edge_ports(device):
            with self.block("interface", port):
                yield "sflow enable"

    def run_huawei(self, device: Any) -> Iterator[str | tuple[str, ...]]:
        setting, source, vpn = netstream(device), management_address(device), MANAGEMENT_VPN
        if setting is None:
            return
        created, inband_setting = netstream_vpn(device), setting.get("inband") or {}
        if created:
            # As the existing instance: its VNI and route target, an RD of this switch's own.
            with self.block("ip vpn-instance", created):
                with self.block("ipv4-family"):
                    yield "route-distinguisher", f"{loopback(device, 'LoopBack0').ip}:{inband_setting['vni']}"
                    yield "vpn-target", inband_setting["route_target"], "export-extcommunity evpn"
                    yield "vpn-target", inband_setting["route_target"], "import-extcommunity evpn"
                yield "vxlan vni", inband_setting["vni"]
        announced = [(created, ("import-route direct",))] if created else []   # its source /32
        # The way to the collector: import-route alone never takes the default route (huawei-bgp
        # default-route-import: without it the created switches get no default route).
        announced += [(vpn, ("default-route imported", "import-route static")) for vpn in advertised_vpns(device)]
        if announced:
            with self.block("bgp", fabric_asn(device)):
                for vpn, _ in announced:
                    yield "vpn-instance", vpn   # before its family (bgp yang-mode)
                for vpn, lines in announced:
                    with self.block("ipv4-family vpn-instance", vpn):
                        yield from lines
                        yield "advertise l2vpn evpn"
        if (inband := inband_source(device)) is not None:
            vpn, address = inband
            source = address.split("/")[0]
            with self.block("interface", SOURCE_LOOPBACK):
                yield "ip binding vpn-instance", vpn
                yield "ip address", ip_with_mask(ipaddress.IPv4Interface(address))
        if source is None:
            return
        target = (setting["host"], setting["port"], "vpn-instance", vpn, "dscp 0")
        yield "netstream export ip source", source
        yield ("netstream export ip host", *target)
        links = uplinks(device)
        if links:
            yield "netstream export vxlan inner-ip source", source
            yield ("netstream export vxlan inner-ip host", *target)
            with self.block("netstream record", RECORD, "vxlan inner-ip"):
                for field in MATCH:
                    yield "match inner-ip", field
                for item in COLLECT:
                    yield "collect", item
        for port in edge_ports(device):
            with self.block("interface", port):
                yield "netstream sampler random-packets", RATE, "inbound"
                yield "netstream inbound ip"
        for port in links:
            with self.block("interface", port):
                yield "netstream sampler random-packets", RATE, "inbound"
                yield "netstream record", RECORD, "vxlan inner-ip"
