"""Golden-file tests: generated config for every device of the example fabric.

Regenerate after an intended change with:  UPDATE_GOLDEN=1 pytest tests/generators
and review the diff of tests/golden/ before committing.
"""

import os
from pathlib import Path

import pytest

from tests.generators.harness import devices_from_fabric, render
from tests.helpers import pip_dc, seed

ROOT = Path(__file__).resolve().parents[2]
FABRICS = ["example", "example-central", "example-central-spines", "example-pip", "example-eos"]


async def example_segments(nb):
    """Segments created and attached through the orchestrator's segment service."""
    from orchestrator.segments import Segments

    segments = Segments(nb)
    await segments.create("example", "web", 10500, 500)
    await segments.create("example", "db", 10600, 600)
    await segments.attach("example", "leaf1", "Eth-Trunk1", 10500, 500)   # M-LAG trunk: both leaves
    await segments.attach("example", "leaf1", "10GE1/0/3", 10600, None)    # untagged, leaf1 only


async def example_routing(nb):
    """Routed segments behind a firewall service on leaf1, plus an explicit peering."""
    from orchestrator.routing import Routing

    await example_segments(nb)
    await nb_segments_extra(nb)
    routing = Routing(nb)
    await routing.create_service("example", "FW", "leaf1", "10GE1/0/4", 3000, "10.255.0.1/30", "10.255.0.2", 65100)
    await routing.set_routing("example", 10500, True)                              # web: default firewall
    await routing.set_routing("example", 10600, True, firewall=None, peers=[10500])  # db: peered with web only
    await routing.set_routing("example", 10700, True)                              # app: firewalled, not attached


async def nb_segments_extra(nb):
    from orchestrator.segments import Segments

    await Segments(nb).create("example", "app", 10700, 700)


async def eos_segments(nb):
    """Segments on the Arista example: web and db tagged on eos-leaf1/2's MLAG Port-Channel1 (each
    with its own VLAN), app untagged on eos-leaf1's Ethernet2, web on eos-leaf3's Ethernet2 too."""
    from orchestrator.segments import Segments

    segments = Segments(nb)
    for name, vni, bd in (("web", 10500, 500), ("db", 10501, 501), ("app", 10600, 600)):
        await segments.create("example-eos", name, vni, bd)
    await segments.attach("example-eos", "eos-leaf1", "Port-Channel1", 10500, 500)
    await segments.attach("example-eos", "eos-leaf1", "Port-Channel1", 10501, 501)
    await segments.attach("example-eos", "eos-leaf1", "Ethernet2", 10600, None)
    await segments.attach("example-eos", "eos-leaf3", "Ethernet2", 10500, 500)


async def eos_routing(nb):
    """The Arista segments with web and db routed and peered (each its VRF and anycast gateway)."""
    from orchestrator.routing import Routing

    await eos_segments(nb)
    routing = Routing(nb)
    await routing.set_routing("example-eos", 10500, True)
    await routing.set_routing("example-eos", 10501, True, peers=[10500])




async def eos_ipv6(nb):
    """The Arista routed segments dual-stack: web on SLAAC, db on DHCPv6 (flags only), nothing on
    app (not routed)."""
    from orchestrator import ipv6

    await eos_routing(nb)
    await ipv6.set_pool(nb, "example-eos", "fd12:3456:789b::/48")
    await ipv6.set_ipv6(nb, "example-eos", 10500, True)
    await ipv6.set_ipv6(nb, "example-eos", 10501, True, "dhcpv6")

async def eos_services(nb):
    """The Arista border pair with a firewall on one switch's port (web's default route, eBGP with
    the firewall) and an ISP service on an MLAG trunk of the pair (each switch's own address, the
    shared one as virtual router); db routed with no firewall, peered with web."""
    from orchestrator.routing import Routing
    from orchestrator.trunks import Trunks

    await eos_segments(nb)
    routing = Routing(nb)
    await routing.create_service("example-eos", "FW", "eos-border1", "Ethernet1", 3000, "10.255.0.1/29",
                                 "10.255.0.6", 65100)
    await Trunks(nb).create("eos-border1", 2, ["Ethernet2"], True)
    await routing.create_service("example-eos", "ISP", "eos-border1", "Port-Channel2", 3001, "10.255.1.0/29",
                                 "10.255.1.6", kind="isp")
    await routing.set_routing("example-eos", 10500, True, firewall="FW")
    await routing.set_routing("example-eos", 10501, True, firewall=None, peers=[10500])



async def eos_services_ipv6(nb):
    """The Arista services dual-stack: web on IPv6 behind the firewall FW (its IPv6 eBGP session and
    the inter-VRF IPv6 routes), the ISP service on the MLAG pair with each switch's own IPv6 address
    and the shared one as virtual router."""
    from orchestrator import ipv6
    from orchestrator.routing import Routing

    await eos_services(nb)
    await ipv6.set_pool(nb, "example-eos", "fd12:3456:789b::/48")
    await ipv6.set_ipv6(nb, "example-eos", 10500, True)
    routing = Routing(nb)
    await routing.set_service_ipv6("example-eos", "FW", {"address": "2001:db8:3000::1/64", "next_hop": "2001:db8:3000::6"})
    await routing.set_service_ipv6("example-eos", "ISP", {"address": "2001:db8:3001::/64", "next_hop": "2001:db8:3001::6"})


async def eos_relay(nb):
    """DHCP relay on the Arista services example: web to a server in its own VRF and one behind its
    firewall FW, db (peered with web, dual-stack on DHCPv6) to servers in web."""
    from orchestrator import dhcp_relay, ipv6

    await eos_services(nb)
    await dhcp_relay.set_pool(nb, "example-eos", "10.60.8.0/24")
    await ipv6.set_pool(nb, "example-eos", "fd12:3456:789b::/48")
    await ipv6.set_ipv6(nb, "example-eos", 10500, True)
    await dhcp_relay.set_relay(nb, "example-eos", 10500,
                               [{"address": "10.160.0.50"}, {"address": "10.200.0.5", "service": "FW"}])
    await dhcp_relay.set_relay(nb, "example-eos", 10501, [{"address": "10.160.0.50", "segment": 10500}])
    await ipv6.set_ipv6(nb, "example-eos", 10501, True, "dhcpv6",
                        [{"address": "fd12:3456:789b:1::53", "segment": 10500}])


async def eos_snmp(nb):
    """SNMPv3 on the Arista example: reader nms (the default algorithms) with a trap target, and
    v2c still on."""
    from orchestrator import snmp_access

    await snmp_access.set_reader(nb, "example-eos", "nms")
    await snmp_access.set_trap(nb, "example-eos", "nms-1", "192.0.2.10", "nms")

async def eos_microseg(nb):
    """Microsegmentation on the Arista example in Enforce: web and db routed and peered, a group
    `admins` inside web (inside deny), a contract web -> db for TCP 5432 and ICMP."""
    import ipaddress

    from orchestrator import microseg

    await eos_routing(nb)
    await microseg.set_mode(nb, "example-eos", "enforce")
    doc = await microseg.get(nb, "example-eos")
    ids = {e["segment"]: e["id"] for e in doc["epgs"] if not e["group"]}
    web = next(e for e in doc["epgs"] if e["segment"] == 10500)
    subnet = ipaddress.ip_network(web["prefixes"][0])
    admins = await microseg.set_group(nb, "example-eos", 10500, "admins", [str(next(subnet.subnets(new_prefix=28)))], [],
                                      inside="deny")
    await microseg.set_contract(nb, "example-eos", ids[10500], ids[10501],
                                [{"protocol": "tcp", "ports": [5432, 5432]}, {"protocol": "icmp"}])
    assert admins["id"] not in ids.values()


async def eos_protection(nb):
    """Port protection on the Arista example: MLAG Port-Channel1 (web, db) with Server on both leaves,
    eos-leaf1's Ethernet2 (app) with Hypervisor; Ethernet3/4 stay unprotected."""
    from orchestrator import protection

    await eos_segments(nb)
    await protection.set_mode(nb, "example-eos", "on")
    await protection.set_port(nb, "eos-leaf1", "Port-Channel1", "server")
    await protection.set_port(nb, "eos-leaf1", "Ethernet2", "hypervisor")


async def eos_sflow(nb):
    """Flow export on the Arista example (sFlow): the segments' ports sampled, sent to a collector."""
    from orchestrator import fabric_ntp

    await eos_segments(nb)
    await fabric_ntp.set_netstream(nb, "example-eos", True, "192.0.2.50", 2055)


async def eos_sflow_inband(nb):
    """sFlow in-band on the Arista example: eos-leaf1 sends through web's VRF from Loopback1023."""
    from orchestrator import fabric_ntp

    await eos_routing(nb)
    leaf1 = await nb.find_one("dcim/devices", name="eos-leaf1")
    await nb.update("dcim/devices", leaf1["id"], {"status": "active"})
    await fabric_ntp.set_netstream(nb, "example-eos", True, "192.0.2.50", 2055, "web-500", ["eos-leaf1"],
                                   "10.250.198.0/24")


async def eos_qos(nb):
    """QoS on the Arista example: web marked storage (on Port-Channel1 of eos-leaf1/2 and eos-leaf3's
    Ethernet2), eos-leaf1's Ethernet2 (app) marked scavenger."""
    from orchestrator import qos

    await eos_segments(nb)
    await qos.set_enabled(nb, "example-eos", True)
    await qos.set_segment(nb, "example-eos", 10500, "storage")
    await qos.set_port(nb, "example-eos", "eos-leaf1", "Ethernet2", "scavenger")


EOS_OSPF_KEYS = '{"example-eos": {"1": "DocOspfKey1", "2": "DocOspfKey2"}}'   # given to that case alone


async def eos_ospf_auth(nb):
    """OSPF authentication on the Arista example mid-roll: keys 1 and 2, documentation values."""
    from orchestrator import documents

    context = await documents.find(nb, "fabric-example-eos")
    data = context["data"]
    auth = {"site": "example-eos", "enabled": True, "keys": [1, 2], "send": 2}
    await documents.save(nb, context, {**data, "fabric": {**data["fabric"], "ospf_auth": auth}})

async def eos_routing_intent(nb):
    """Routing intent on eos-border1, next to the services: lists and filters, a route-map, static
    routes global and in the ISP VRF, the ISP's peer with a route-map in and a prefix list out, a
    global peer, aggregates, an OSPF process in the ISP VRF, and the firewall session's filters; and
    their IPv6 forms: a list, a route-map matching it, a global static route, peer and aggregate."""
    from orchestrator.routing_intent import DeviceRouting, RoutingStore

    await eos_services(nb)
    await RoutingStore(nb).set_device("example-eos", "eos-border1", DeviceRouting.model_validate({
        "prefix_lists": {"OWN": [{"index": 10, "action": "permit", "prefix": "198.51.100.0/24", "le": 25},
                                 {"index": 20, "action": "deny", "prefix": "0.0.0.0/0"}],
                         "OWN6": [{"index": 10, "action": "permit", "prefix": "2001:db8:100::/48", "le": 56}]},
        "as_path_filters": {"ISP-PATHS": [{"index": 10, "action": "permit", "regex": "^64600_"}]},
        "community_filters": {"KEEP": [{"index": 10, "action": "permit", "community": "65020:100"}]},
        "route_policies": {"ISP-IN": [{"node": 10, "action": "permit", "apply_local_preference": 200}],
                           "OUT": [{"node": 10, "action": "permit", "match_ip_prefix": "OWN"},
                                   {"node": 20, "action": "deny"}],
                           "OUT6": [{"node": 10, "action": "permit", "match_ip_prefix": "OWN6"}]},
        "static_routes": [{"prefix": "198.51.100.0/24", "next_hop": "NULL0"},
                          {"prefix": "2001:db8:100::/48", "next_hop": "NULL0"},
                          {"vpn": "ISP", "prefix": "198.51.100.0/24", "next_hop": "NULL0", "preference": 250}],
        "bgp_peers": [{"vpn": "ISP", "address": "10.255.1.6", "asn": 64600, "import_policy": "ISP-IN",
                       "export_prefix_list": "OWN"},
                      {"address": "203.0.113.1", "asn": 65300, "export_policy": "OUT"},
                      {"address": "2001:db8:ffff::1", "asn": 65300, "export_policy": "OUT6"}],
        "aggregates": [{"prefix": "198.51.100.0/23", "detail_suppressed": True},
                       {"prefix": "2001:db8:100::/47", "detail_suppressed": True},
                       {"vpn": "ISP", "prefix": "198.51.100.0/24"}],
        "ospf": [{"process": 2, "router_id": "10.60.0.7", "vpn": "ISP"}],
        "service_sessions": [{"vpn": "FW", "address": "10.255.0.6", "import_policy": "ISP-IN",
                              "export_prefix_list": "OWN", "allow_as_loop": True}],
    }))

async def central_routing(nb):
    """A centralized fabric: web on a leaf trunk behind the firewall on the gateway pair,
    db on another leaf pair peered with web, no firewall."""
    from orchestrator.routing import Routing
    from orchestrator.segments import Segments

    segments, routing = Segments(nb), Routing(nb)
    await segments.create("example-central", "web", 10500, 500)
    await segments.create("example-central", "db", 10600, 600)
    await segments.attach("example-central", "c-leaf1", "Eth-Trunk1", 10500, 500)
    await segments.attach("example-central", "c-leaf3", "10GE1/0/3", 10600, None)
    await routing.create_service("example-central", "FW", "c-gw1", "Eth-Trunk1", 3000, "10.255.0.0/29",
                                 "10.255.0.6", 65100)
    await routing.set_routing("example-central", 10500, True)
    await routing.set_routing("example-central", 10600, True, firewall=None, peers=[10500])


async def spine_routing(nb):
    """A centralized fabric whose gateway pair is the spines: web on a leaf trunk behind
    the firewall on the spines' server trunk."""
    from orchestrator.routing import Routing
    from orchestrator.segments import Segments

    site = "example-central-spines"
    await Segments(nb).create(site, "web", 10500, 500)
    await Segments(nb).attach(site, "s-leaf1", "Eth-Trunk1", 10500, 500)
    await Routing(nb).create_service(site, "FW", "s-spine1", "Eth-Trunk1", 3000, "10.255.0.0/29", "10.255.0.6", 65100)
    await Routing(nb).set_routing(site, 10500, True)


async def example_netstream(nb):
    """NetStream on in the example fabric, leaf1 active with its MEth address; edge ports
    (segments, the FW service) and the uplink to spine1."""
    from orchestrator.fabric_ntp import set_netstream
    from orchestrator.lifecycle import Lifecycle

    await example_routing(nb)
    await Lifecycle(nb).activate("leaf1", "172.24.0.11/24")
    await set_netstream(nb, "example", True, "198.51.100.2", 2055)


async def example_netstream_inband(nb):
    """In-band NetStream: leaf1 sends from LoopBack1023 in FW's instance."""
    from orchestrator.fabric_ntp import set_netstream

    await example_netstream(nb)
    await set_netstream(nb, "example", True, None, None, "FW", ["leaf1"], "10.250.198.0/24")


async def central_netstream_created(nb):
    """In-band NetStream on leaves without the instance: s-spine1 has MGMT from an import
    (management), s-leaf1 gets it from the platform with its VNI and route target, and s-spine1
    announces MGMT's static routes (its default route included) over EVPN."""
    from orchestrator.fabric_ntp import set_netstream
    from orchestrator.lifecycle import Lifecycle

    site = "example-central-spines"
    fabric = await nb.find_one("dcim/sites", slug=site)
    await nb.create("extras/config-contexts", {"name": f"overrides-{site}", "sites": [fabric["id"]], "data": {"overrides": {
        "devices": {"s-spine1": {"management": {"vpn_instances": ["MGMT"]}}}}}})
    await Lifecycle(nb).activate("s-spine1", "172.24.3.1/24")
    await Lifecycle(nb).activate("s-leaf1", "172.24.3.3/24")
    await set_netstream(nb, site, True, "198.51.100.2", 2055, "MGMT", ["s-spine1", "s-leaf1"], "10.250.198.0/24",
                        20900, "65003:20900")


async def example_syslog(nb):
    """syslog on in the example fabric to the southbound VIP on a non-default port, leaf1 active
    with its MEth address; an earlier receiver address stays owned (its line would be removed)."""
    from orchestrator.fabric_ntp import set_syslog
    from orchestrator.lifecycle import Lifecycle

    await Lifecycle(nb).activate("leaf1", "172.24.0.11/24")
    await set_syslog(nb, "example", True, "172.24.10.60", None)
    await set_syslog(nb, "example", True, "172.24.10.52", 5514)

async def example_relay(nb):
    """DHCP relay on the example's routed segments: web to a server in its own VPN instance and to
    one behind its firewall FW, db (peered with web) to a server in web."""
    from orchestrator import dhcp_relay

    await example_routing(nb)
    await dhcp_relay.set_pool(nb, "example", "10.10.8.0/24")
    await dhcp_relay.set_relay(nb, "example", 10500, [{"address": "10.100.0.50"}, {"address": "10.200.0.5", "service": "FW"}])
    await dhcp_relay.set_relay(nb, "example", 10600, [{"address": "10.100.0.50", "segment": 10500}])


async def example_microseg(nb):
    """microsegmentation in Learn on the example's dual-stack segments (web firewalled by FW, db
    peered with web, app firewalled): a group of admins inside web (a prefix and a host MAC, inside
    deny), contracts web -> db on TCP 5432-5433 and ICMP, admins -> app for everything."""
    from orchestrator import microseg

    await example_ipv6(nb)
    await microseg.set_mode(nb, "example", "learn")
    epgs = {e["name"]: e for e in (await microseg.get(nb, "example"))["epgs"]}
    web = epgs["web"]
    admins = await microseg.set_group(nb, "example", 10500, "admins", [web["prefixes"][0].rsplit(".", 1)[0] + ".16/28"],
                                      ["02:00:fc:00:00:01"], inside="deny")
    await microseg.set_contract(nb, "example", web["id"], epgs["db"]["id"],
                                [{"protocol": "tcp", "ports": [5432, 5433]}, {"protocol": "icmp"}])
    await microseg.set_contract(nb, "example", admins["id"], epgs["app"]["id"], [{"protocol": "any"}])


async def example_qos(nb):
    """QoS on in the example fabric: segment web (on the M-LAG Eth-Trunk1) marked storage, leaf1's
    10GE1/0/3 (db untagged) marked scavenger; every port of leaf1 and spine1 gets the plan."""
    from orchestrator import qos

    await example_segments(nb)
    await qos.set_enabled(nb, "example", True)
    await qos.set_segment(nb, "example", 10500, "storage")
    await qos.set_port(nb, "example", "leaf1", "10GE1/0/3", "scavenger")


async def example_ports(nb):
    """port settings managed in the example fabric: leaf1's 10GE1/0/3 (db untagged) named and off,
    the M-LAG Eth-Trunk1 (web) named with 9000-byte frames on both leaves, a free port only named, and
    (members taken over) Eth-Trunk1's member 10GE1/0/2 named and off on leaf1 only."""
    from orchestrator import port_settings
    from orchestrator.fabric_ntp import _update_fabric

    await example_segments(nb)
    await _update_fabric(nb, "example", {"port_profiles": {"enabled": True, "members": True}})   # turned on (adoption: tests/orchestrator)
    await port_settings.set_port(nb, "leaf1", "10GE1/0/3", description="db-01 (rack A3, NIC 1)", enabled=False)
    await port_settings.set_port(nb, "leaf1", "Eth-Trunk1", description="esxi-01 bond", frame=9000)
    await port_settings.set_port(nb, "leaf1", "10GE1/0/10", description="spare")
    await port_settings.set_port(nb, "leaf1", "10GE1/0/2", description="esxi-01 NIC 2", enabled=False)


async def pip_ports(nb):
    """Copper speed: example-pip (its leaf pair the copper CE6881H-48T6CQ-K) with port settings managed,
    p-leaf1's 10GE1/0/5 fixed at 1 Gbit/s and named, 10GE1/0/6 only named (negotiated)."""
    from orchestrator import port_settings
    from orchestrator.fabric_ntp import _update_fabric
    from seed.model import load

    await seed(nb, pip_dc(copper=True))
    await _update_fabric(nb, "example-pip", {"port_profiles": {"enabled": True}})
    await port_settings.set_port(nb, "p-leaf1", "10GE1/0/5", description="old-nas (1G)", speed=1000)
    await port_settings.set_port(nb, "p-leaf1", "10GE1/0/6", description="esxi-02")


def pip_port_devices():
    import asyncio

    from tests.generators.harness import devices_from_netbox
    from tests.seed.fake_netbox import FakeNetBox

    nb = FakeNetBox()
    asyncio.run(pip_ports(nb))
    return devices_from_netbox(nb, "example-pip")


async def example_protection(nb, mode="on"):
    """protection in the example fabric: the M-LAG Eth-Trunk1 (web) with the Server template on both
    leaves (storm control on its members), leaf1's 10GE1/0/3 (db) with Hypervisor (no edge port)."""
    from orchestrator import protection

    await example_segments(nb)
    await protection.set_mode(nb, "example", mode)
    await protection.set_port(nb, "leaf1", "Eth-Trunk1", "server")
    await protection.set_port(nb, "leaf1", "10GE1/0/3", "hypervisor")


async def example_protection_watch(nb):
    await example_protection(nb, "watch")


DCI_SIDES = [
    {"fabric": "example", "pair": ["leaf1", "leaf2"],
     "uplinks": {"leaf1": [{"port": "100GE1/0/3", "address": "10.255.10.1/30", "neighbour": "10.255.10.2", "asn": 65004}],
                 "leaf2": [{"port": "100GE1/0/3", "address": "10.255.10.5/30", "neighbour": "10.255.10.6", "asn": 65004}]}},
    {"fabric": "example-pip", "pair": ["p-leaf1", "p-leaf2"],
     "uplinks": {"p-leaf1": [{"port": "100GE1/0/3", "address": "10.255.10.2/30", "neighbour": "10.255.10.1", "asn": 65001}],
                 "p-leaf2": [{"port": "100GE1/0/3", "address": "10.255.10.6/30", "neighbour": "10.255.10.5", "asn": 65001}]}},
]


async def example_dci(nb):
    """the example fabric linked to example-pip over dark fibre (one /30 per border switch), segment
    web stretched (VNI 10500 on both sides, the DCI VNI picked: 60000)."""
    from orchestrator import dci
    from orchestrator.segments import Segments
    from seed.model import load

    await seed(nb, pip_dc())
    await example_segments(nb)
    await Segments(nb).create("example-pip", "web", 10500, 500)
    await Segments(nb).attach("example-pip", "p-leaf1", "10GE1/0/3", 10500, None)
    await dci.set_link(nb, "example-pip", DCI_SIDES)
    await dci.verified(nb, "leaf1")   # its deploy of the link, verified: only then a segment stretches
    await dci.set_segment(nb, "example-pip", "web", {"example": 10500, "example-pip": 10500})


EOS_DCI_SIDES = [
    {"fabric": "example-eos", "pair": ["eos-border1", "eos-border2"],
     "uplinks": {"eos-border1": [{"port": "Ethernet4", "address": "10.255.20.1/30", "neighbour": "10.255.20.2", "asn": 65001}],
                 "eos-border2": [{"port": "Ethernet4", "address": "10.255.20.5/30", "neighbour": "10.255.20.6", "asn": 65001}]}},
    {"fabric": "example", "pair": ["leaf1", "leaf2"],
     "uplinks": {"leaf1": [{"port": "100GE1/0/3", "address": "10.255.20.2/30", "neighbour": "10.255.20.1", "asn": 65020}],
                 "leaf2": [{"port": "100GE1/0/3", "address": "10.255.20.6/30", "neighbour": "10.255.20.5", "asn": 65020}]}},
]


async def eos_dci(nb):
    """the Arista example's border pair linked to the (Huawei) example's leaf1/leaf2, segment db
    stretched: VNI 10501 in example-eos, 10600 in example, so the DCI VNI is EOS's 10501."""
    from orchestrator import dci
    from orchestrator.fabric_ntp import set_gateway_mac
    from seed.model import load

    await seed(nb, load(ROOT / "tests" / "fixtures" / "example-small.yaml"))
    await eos_segments(nb)
    await example_segments(nb)
    await set_gateway_mac(nb, "example", "0200-0000-0160")   # linked fabrics share it; EOS refuses example's
    await dci.set_link(nb, "example-eos", EOS_DCI_SIDES)
    for switch in ("eos-border1", "eos-border2", "leaf1", "leaf2"):
        await dci.verified(nb, switch)
    await dci.set_segment(nb, "example-eos", "db", {"example-eos": 10501, "example": 10600})


def dci_devices(slug: str):
    import asyncio

    from seed.model import load
    from tests.generators.harness import devices_from_netbox
    from tests.seed.fake_netbox import FakeNetBox

    nb = FakeNetBox()
    asyncio.run(seed(nb, load(ROOT / "tests" / "fixtures" / "example-small.yaml")))
    asyncio.run(example_dci(nb))
    return devices_from_netbox(nb, slug)


async def example_ipv6(nb):
    """the example's relaying segments dual-stack: web on SLAAC, db on DHCPv6 with its
    server in web (peered)."""
    from orchestrator import ipv6

    await example_relay(nb)
    await ipv6.set_pool(nb, "example", "fd12:3456:789a::/48")
    await ipv6.set_ipv6(nb, "example", 10500, True)
    await ipv6.set_ipv6(nb, "example", 10600, True, "dhcpv6", [{"address": "fd12:3456:789a:1::53", "segment": 10500}])


async def example_ipv6_services(nb):
    """the example's firewall FW dual-stack (its Vlanif, the IPv6 inter-VPN routes of web,
    eBGP over IPv6), web on DHCPv6 with its server behind FW."""
    from orchestrator import ipv6
    from orchestrator.routing import Routing

    await example_ipv6(nb)
    await Routing(nb).set_service_ipv6("example", "FW", {"address": "fd00:255::/64", "next_hop": "fd00:255::2"})
    await ipv6.set_ipv6(nb, "example", 10500, True, "dhcpv6", [{"address": "fd00:200::5", "service": "FW"}])


async def example_routing6(nb):
    """IPv6 routing intent on the example pair, next to the dual-stack services: an IPv6
    prefix list (less-equal only) and a route-policy matching it, global and VPN static routes,
    global and VPN peers with policies and an IPv6 prefix list, aggregates in both."""
    from orchestrator.routing_intent import DeviceRouting, RoutingStore

    await example_ipv6_services(nb)
    await RoutingStore(nb).set_device("example", "leaf1+leaf2", DeviceRouting.model_validate({
        "prefix_lists": {"OWN6": [{"index": 10, "action": "permit", "prefix": "fd00:100::/48", "le": 64}]},
        "route_policies": {"IN6": [{"node": 10, "action": "permit", "match_ip_prefix": "OWN6",
                                    "apply_local_preference": 200}]},
        "static_routes": [{"prefix": "fd00:300::/48", "next_hop": "NULL0"},
                          {"vpn": "web-500", "prefix": "fd00:301::/48", "next_hop": "fd12:3456:789a:1::9"}],
        "bgp_peers": [{"address": "fd00:99::2", "asn": 65300, "import_policy": "IN6", "export_prefix_list": "OWN6"},
                      {"vpn": "FW", "address": "fd00:255::9", "asn": 65301, "import_policy": "IN6"}],
        "aggregates": [{"prefix": "fd00:100::/48", "detail_suppressed": True},
                       {"vpn": "FW", "prefix": "fd00:400::/48", "detail_suppressed": True}],
    }))


async def example_fw_filters(nb):
    """The dual-stack firewall FW in iBGP (the fabric's ASN), its session filtered from routing
    intent: a route-policy in, a prefix list out, each family its own; the IPv6 session accepts
    routes carrying the fabric's ASN once (allow-as-loop)."""
    from orchestrator.routing import Routing
    from orchestrator.routing_intent import DeviceRouting, RoutingStore

    await example_ipv6_services(nb)
    await Routing(nb).set_service_asn("example", "FW", 65001)
    await RoutingStore(nb).set_device("example", "leaf1+leaf2", DeviceRouting.model_validate({
        "prefix_lists": {"FW-NETS": [{"index": 10, "action": "permit", "prefix": "10.100.0.0/16", "le": 24}],
                         "FW-NETS6": [{"index": 10, "action": "permit", "prefix": "fd00:200::/48", "le": 64}]},
        "route_policies": {"FW-IN": [{"node": 10, "action": "permit", "apply_local_preference": 200}]},
        "service_sessions": [{"vpn": "FW", "address": "10.255.0.2", "import_policy": "FW-IN",
                              "export_prefix_list": "FW-NETS"},
                             {"vpn": "FW", "address": "fd00:255::2", "export_prefix_list": "FW-NETS6",
                              "allow_as_loop": True}],
    }))


async def central_ipv6(nb):
    """the centralized fabric dual-stack: IPv6 only on the gateway pair (no L3 VNI or IPv6
    route target), web on DHCPv6 with its server in its own instance, db on SLAAC, the peering
    as IPv6 inter-VPN routes too."""
    from orchestrator import ipv6
    from orchestrator.routing import Routing

    await central_routing(nb)
    await ipv6.set_pool(nb, "example-central", "fd12:3456:789b::/48")
    await ipv6.set_ipv6(nb, "example-central", 10500, True, "dhcpv6", [{"address": "fd12:3456:789b:1::53"}])
    await ipv6.set_ipv6(nb, "example-central", 10600, True)
    # FW is the gateway pair's (M-LAG trunk): ::1/::2 per leaf, ::3 the shared M-LAG address.
    await Routing(nb).set_service_ipv6("example-central", "FW", {"address": "fd00:255::/64", "next_hop": "fd00:255::6"})



async def central_microseg(nb):
    """Microsegmentation in a centralized fabric: the gateway pair gets every member, the
    layer-2 leaves the contracts and the MAC members of their bridge domains."""
    from orchestrator import microseg

    site = "example-central"
    await central_routing(nb)
    await microseg.set_mode(nb, site, "enforce")
    epgs = {e["name"]: e for e in (await microseg.get(nb, site))["epgs"]}
    admins = await microseg.set_group(nb, site, 10500, "admins", [epgs["web"]["prefixes"][0].rsplit(".", 1)[0] + ".16/28"],
                                      ["0200-fc00-0001"], inside="deny")
    await microseg.set_contract(nb, site, epgs["web"]["id"], epgs["db"]["id"], [{"protocol": "tcp", "ports": [5432]}])
    await microseg.set_contract(nb, site, admins["id"], epgs["web"]["id"], [{"protocol": "tcp", "ports": [22]}])

CASES = [
    (fabric, device)
    for fabric in FABRICS
    for device in devices_from_fabric(ROOT / "seed" / "fabrics" / f"{fabric}.yaml")
] + [
    ("example-segments", device)
    for device in devices_from_fabric(ROOT / "tests" / "fixtures" / "example-small.yaml", prepare=example_segments)
    if device.hostname in ("leaf1", "leaf2")
] + [
    ("example-eos-segments", device)
    for device in devices_from_fabric(ROOT / "seed" / "fabrics" / "example-eos.yaml", prepare=eos_segments)
    if device.hostname in ("eos-leaf1", "eos-leaf2", "eos-leaf3", "eos-spine1")
] + [
    ("example-eos-routed", device)
    for device in devices_from_fabric(ROOT / "seed" / "fabrics" / "example-eos.yaml", prepare=eos_routing)
    if device.hostname in ("eos-leaf1", "eos-leaf3", "eos-border1", "eos-spine1")
] + [
    ("example-eos-ipv6", device)
    for device in devices_from_fabric(ROOT / "seed" / "fabrics" / "example-eos.yaml", prepare=eos_ipv6)
    if device.hostname in ("eos-leaf1", "eos-leaf3")
] + [
    ("example-eos-snmp", device)
    for device in devices_from_fabric(ROOT / "seed" / "fabrics" / "example-eos.yaml", prepare=eos_snmp)
    if device.hostname == "eos-leaf1"
] + [
    ("example-eos-protection", device)
    for device in devices_from_fabric(ROOT / "seed" / "fabrics" / "example-eos.yaml", prepare=eos_protection)
    if device.hostname in ("eos-leaf1", "eos-leaf2")
] + [
    ("example-eos-microseg", device)
    for device in devices_from_fabric(ROOT / "seed" / "fabrics" / "example-eos.yaml", prepare=eos_microseg)
    if device.hostname in ("eos-leaf1", "eos-leaf3", "eos-spine1")
] + [
    ("example-eos-qos", device)
    for device in devices_from_fabric(ROOT / "seed" / "fabrics" / "example-eos.yaml", prepare=eos_qos)
    if device.hostname in ("eos-leaf1", "eos-spine1")
] + [
    ("example-eos-sflow", device)
    for device in devices_from_fabric(ROOT / "seed" / "fabrics" / "example-eos.yaml", prepare=eos_sflow)
    if device.hostname in ("eos-leaf1", "eos-spine1")
] + [
    ("example-eos-sflow-inband", device)
    for device in devices_from_fabric(ROOT / "seed" / "fabrics" / "example-eos.yaml", prepare=eos_sflow_inband)
    if device.hostname in ("eos-leaf1", "eos-leaf3")
] + [
    ("example-eos-ospf-auth", device)
    for device in devices_from_fabric(ROOT / "seed" / "fabrics" / "example-eos.yaml", prepare=eos_ospf_auth)
    if device.hostname == "eos-leaf1"
] + [
    ("example-eos-relay", device)
    for device in devices_from_fabric(ROOT / "seed" / "fabrics" / "example-eos.yaml", prepare=eos_relay)
    if device.hostname in ("eos-leaf1", "eos-border1")
] + [
    ("example-eos-routing", device)
    for device in devices_from_fabric(ROOT / "seed" / "fabrics" / "example-eos.yaml", prepare=eos_routing_intent)
    if device.hostname == "eos-border1"
] + [
    ("example-eos-services", device)
    for device in devices_from_fabric(ROOT / "seed" / "fabrics" / "example-eos.yaml", prepare=eos_services)
    if device.hostname in ("eos-leaf1", "eos-border1", "eos-border2")
] + [
    ("example-eos-services-ipv6", device)
    for device in devices_from_fabric(ROOT / "seed" / "fabrics" / "example-eos.yaml", prepare=eos_services_ipv6)
    if device.hostname in ("eos-leaf1", "eos-border1", "eos-border2")
] + [
    ("example-central-routed", device)
    for device in devices_from_fabric(ROOT / "seed" / "fabrics" / "example-central.yaml", prepare=central_routing)
    if device.hostname not in ("c-spine1", "c-spine2", "c-leaf4")
] + [
    ("example-ipv6-services", device)
    for device in devices_from_fabric(ROOT / "tests" / "fixtures" / "example-small.yaml", prepare=example_ipv6_services)
    if device.hostname == "leaf1"
] + [
    ("example-routing6", device)
    for device in devices_from_fabric(ROOT / "tests" / "fixtures" / "example-small.yaml", prepare=example_routing6)
    if device.hostname == "leaf1"
] + [
    ("example-central-ipv6", device)
    for device in devices_from_fabric(ROOT / "seed" / "fabrics" / "example-central.yaml", prepare=central_ipv6)
    if device.hostname in ("c-gw1", "c-leaf1")
] + [
    ("example-central-spines-routed", device)
    for device in devices_from_fabric(ROOT / "seed" / "fabrics" / "example-central-spines.yaml", prepare=spine_routing)
    if device.hostname in ("s-spine1", "s-leaf1")
] + [
    ("example-netstream", device)
    for device in devices_from_fabric(ROOT / "tests" / "fixtures" / "example-small.yaml", prepare=example_netstream)
    if device.hostname == "leaf1"
] + [
    ("example-netstream-inband", device)
    for device in devices_from_fabric(ROOT / "tests" / "fixtures" / "example-small.yaml", prepare=example_netstream_inband)
    if device.hostname == "leaf1"
] + [
    ("example-central-spines-netstream", device)
    for device in devices_from_fabric(ROOT / "seed" / "fabrics" / "example-central-spines.yaml", prepare=central_netstream_created)
    if device.hostname in ("s-spine1", "s-leaf1")
] + [
    ("example-syslog", device)
    for device in devices_from_fabric(ROOT / "tests" / "fixtures" / "example-small.yaml", prepare=example_syslog)
    if device.hostname == "leaf1"
] + [
    ("example-relay", device)
    for device in devices_from_fabric(ROOT / "tests" / "fixtures" / "example-small.yaml", prepare=example_relay)
    if device.hostname in ("leaf1", "leaf2")
] + [
    ("example-ipv6", device)
    for device in devices_from_fabric(ROOT / "tests" / "fixtures" / "example-small.yaml", prepare=example_ipv6)
    if device.hostname in ("leaf1", "leaf2")
] + [
    ("example-central-microseg", device)
    for device in devices_from_fabric(ROOT / "seed" / "fabrics" / "example-central.yaml", prepare=central_microseg)
    if device.hostname in ("c-gw1", "c-leaf1", "c-leaf3", "c-spine1")
] + [
    ("example-microseg", device)
    for device in devices_from_fabric(ROOT / "tests" / "fixtures" / "example-small.yaml", prepare=example_microseg)
    if device.hostname == "leaf1"
] + [
    ("example-qos", device)
    for device in devices_from_fabric(ROOT / "tests" / "fixtures" / "example-small.yaml", prepare=example_qos)
    if device.hostname in ("leaf1", "spine1")
] + [
    ("example-ports", device)
    for device in devices_from_fabric(ROOT / "tests" / "fixtures" / "example-small.yaml", prepare=example_ports)
    if device.hostname in ("leaf1", "leaf2", "spine1")
] + [
    ("example-pip-ports", device) for device in pip_port_devices() if device.hostname == "p-leaf1"
] + [
    ("example-protection", device)
    for device in devices_from_fabric(ROOT / "tests" / "fixtures" / "example-small.yaml", prepare=example_protection)
    if device.hostname in ("leaf1", "leaf2")
] + [
    ("example-protection-watch", device)
    for device in devices_from_fabric(ROOT / "tests" / "fixtures" / "example-small.yaml", prepare=example_protection_watch)
    if device.hostname == "leaf1"
] + [
    ("example-dci", device) for device in dci_devices("example") if device.hostname in ("leaf1", "spine1")
] + [
    ("example-eos-dci", device)
    for device in devices_from_fabric(ROOT / "seed" / "fabrics" / "example-eos.yaml", prepare=eos_dci)
    if device.hostname in ("eos-border1", "eos-border2")
] + [
    ("example-pip-dci", device) for device in dci_devices("example-pip") if device.hostname == "p-leaf1"
] + [
    ("example-fw-filters", device)
    for device in devices_from_fabric(ROOT / "tests" / "fixtures" / "example-small.yaml", prepare=example_fw_filters)
    if device.hostname == "leaf1"
] + [
    ("example-routing", device)
    for device in devices_from_fabric(ROOT / "tests" / "fixtures" / "example-small.yaml", prepare=example_routing)
    if device.hostname in ("leaf1", "leaf2")
]


@pytest.mark.parametrize("fabric, device", CASES, ids=lambda c: getattr(c, "hostname", c))
def test_golden(fabric, device, monkeypatch):
    if fabric == "example-eos-ospf-auth":
        monkeypatch.setenv("OSPF_KEYS", EOS_OSPF_KEYS)
    path = ROOT / "tests" / "golden" / fabric / f"{device.hostname}.cfg"
    config = render(device)
    if os.environ.get("UPDATE_GOLDEN"):
        path.parent.mkdir(parents=True, exist_ok=True)
        path.write_text(config)
    assert config == path.read_text()
