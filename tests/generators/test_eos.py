"""Arista EOS underlay (ROADMAP.md, Second vendor, step 3): what the generators own on a switch.

RUNNING is a vEOS-lab 4.33 switch as it boots (shortened), with its management interface moved
into its own VRF by hand, as the lab's switches are reached."""

from pathlib import Path

from tests.generators.harness import devices_from_fabric, patch_to

ROOT = Path(__file__).resolve().parents[2]

RUNNING = """\
! device: eos-leaf1 (vEOS-lab, EOS-4.33.1.1F)
!
no aaa root
!
username admin privilege 15 role network-admin nopassword
!
hostname eos-leaf1
!
spanning-tree mode mstp
!
vrf instance MGMT
!
management ssh
   vrf MGMT
      no shutdown
!
interface Ethernet5
!
interface Ethernet6
!
interface Management1
   vrf MGMT
   ip address 192.0.2.23/24
!
no ip routing
no ip routing vrf MGMT
!
ip route vrf MGMT 0.0.0.0/0 192.0.2.254
!
end
"""


def leaf1():
    return next(d for d in devices_from_fabric(ROOT / "seed" / "fabrics" / "example-eos.yaml")
                if d.hostname == "eos-leaf1")


def test_the_underlay_patch_never_touches_the_management_vrf():
    patch = patch_to(RUNNING, leaf1())
    lines = [line.strip() for line in patch.splitlines()]
    assert "ip routing" in lines and "router ospf 1" in lines
    assert not [line for line in lines if "MGMT" in line or "Management1" in line or "username" in line]


def test_eos_own_ospf_defaults_are_left_alone():
    # EOS adds `max-lsa 12000` to the process by itself (vEOS-lab 4.33): only the router ID is owned.
    device = leaf1()
    applied = RUNNING.replace("no ip routing\n", "ip routing\n").replace(
        "end\n", "router ospf 1\n   router-id 10.60.0.3\n   max-lsa 12000\n!\nend\n")
    assert "max-lsa" not in patch_to(applied, device)


def test_an_arista_segment_is_its_vlan_on_every_port():
    """EOS is VLAN-based: the bridge-domain ID is the segment's VLAN (1-4094), and a port carries it
    with that tag or untagged, never another."""
    import asyncio

    import pytest

    from orchestrator.segments import SegmentError, Segments
    from seed.model import load
    from tests.seed.fake_netbox import FakeNetBox
    from tests.helpers import seed

    nb = FakeNetBox()
    asyncio.run(seed(nb, load(ROOT / "seed" / "fabrics" / "example-eos.yaml")))
    segments = Segments(nb)
    with pytest.raises(SegmentError, match="its VLAN, 1-4094"):
        asyncio.run(segments.create("example-eos", "big", 10900, 5000))
    asyncio.run(segments.create("example-eos", "web", 10500, 500))
    with pytest.raises(SegmentError, match="its own VLAN"):
        asyncio.run(segments.attach("example-eos", "eos-leaf1", "Ethernet2", 10500, 42))
    assert asyncio.run(segments.attach("example-eos", "eos-leaf1", "Ethernet2", 10500, 500))
    assert asyncio.run(segments.set_vid("example-eos", "eos-leaf1", "Ethernet2", 10500, None))


def test_eos_vlan_lists_are_written_as_the_switch_stores_them():
    from generators.l2_subinterfaces import eos_vlans

    assert eos_vlans([502, 500, 501, 600, 700, 701]) == "500-502,600,700-701"
    assert eos_vlans([5]) == "5"


def _seeded_eos():
    import asyncio

    from seed.model import load
    from tests.helpers import seed
    from tests.seed.fake_netbox import FakeNetBox

    nb = FakeNetBox()
    asyncio.run(seed(nb, load(ROOT / "seed" / "fabrics" / "example-eos.yaml")))
    return nb


def test_routed_segments_never_touch_the_management_vrf():
    """Arista switches own VRFs shaped <name>-<bd_id> only: MGMT stays out of every patch."""
    from tests.generators.test_golden import eos_routing

    device = next(d for d in devices_from_fabric(ROOT / "seed" / "fabrics" / "example-eos.yaml", prepare=eos_routing)
                  if d.hostname == "eos-leaf1")
    lines = [line.strip() for line in patch_to(RUNNING, device).splitlines()]
    assert "vrf instance web-500" in lines and "ip address virtual 10.160.0.1/24" in lines
    assert not [line for line in lines if "MGMT" in line or "Management1" in line]


def test_what_arista_does_not_build_yet_is_refused():
    import asyncio

    import pytest

    from orchestrator import dhcp_relay, ipv6
    from orchestrator.routing import Routing
    from orchestrator.segments import SegmentError, Segments

    nb = _seeded_eos()
    asyncio.run(Segments(nb).create("example-eos", "web", 10500, 500))
    routing = Routing(nb)
    with pytest.raises(SegmentError, match="a firewall service is not built for Arista"):
        asyncio.run(routing.set_routing("example-eos", 10500, True, firewall="FW"))
    assert asyncio.run(routing.set_routing("example-eos", 10500, True))["routed"]
    with pytest.raises(SegmentError, match="IPv6 on a segment is not built for Arista"):
        asyncio.run(ipv6.set_ipv6(nb, "example-eos", 10500, True))
    with pytest.raises(SegmentError, match="DHCP relay is not built for Arista"):
        asyncio.run(dhcp_relay.set_relay(nb, "example-eos", 10500, [{"address": "192.0.2.10"}]))


def test_an_arista_gateway_mac_is_never_a_vrrp_mac():
    """EOS refuses a virtual router MAC in 00:00:5e:00:01/02:xx (vEOS-lab 4.33)."""
    import asyncio

    import pytest

    from generators import naming
    from orchestrator.fabric_ntp import set_gateway_mac
    from orchestrator.segments import SegmentError

    assert naming.gateway_mac_error(naming.ARISTA, "0000-5e00-0160")
    assert naming.gateway_mac_error(naming.ARISTA, "0000-5e00-0260")
    assert naming.gateway_mac_error(naming.ARISTA, "0200-0000-0160") is None
    assert naming.gateway_mac_error(naming.HUAWEI, "0000-5e00-0160") is None
    nb = _seeded_eos()
    with pytest.raises(SegmentError, match="VRRP MAC"):
        asyncio.run(set_gateway_mac(nb, "example-eos", "00:00:5e:00:01:60"))
    assert asyncio.run(set_gateway_mac(nb, "example-eos", "02:00:00:00:01:61")) == "0200-0000-0161"
