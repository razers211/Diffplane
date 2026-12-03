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
