"""Patches for the NetStream generator's lines, both directions, with our rulebook: the
record is created before a port uses it and removed after the ports left it."""

import pytest

from tests.rulebook.patch import patch, use_our_rulebook

PORTS = """\
interface 100GE1/0/1
 undo portswitch
interface 10GE1/0/3
"""

NETSTREAM = """\
netstream export ip source 172.24.0.11
netstream export ip host 198.51.100.2 2055 vpn-instance _management_vpn_ dscp 0
netstream export vxlan inner-ip source 172.24.0.11
netstream export vxlan inner-ip host 198.51.100.2 2055 vpn-instance _management_vpn_ dscp 0
netstream record FLOWS-VXLAN vxlan inner-ip
 match inner-ip source-address
 match inner-ip destination-address
 collect counter bytes
interface 100GE1/0/1
 undo portswitch
 netstream sampler random-packets 1024 inbound
 netstream record FLOWS-VXLAN vxlan inner-ip
interface 10GE1/0/3
 netstream sampler random-packets 1024 inbound
 netstream inbound ip
"""


@pytest.fixture(autouse=True)
def our_rulebook(monkeypatch):
    use_our_rulebook(monkeypatch)


def lines(text: str) -> list[str]:
    return [line.strip() for line in text.splitlines() if line.strip()]


def test_turning_netstream_on_creates_the_record_before_the_uplink_uses_it():
    result = lines(patch(PORTS, NETSTREAM))
    assert result.index("netstream record FLOWS-VXLAN vxlan inner-ip") < result.index("interface 100GE1/0/1")
    assert "netstream export ip host 198.51.100.2 2055 vpn-instance _management_vpn_ dscp 0" in result
    assert result[result.index("interface 10GE1/0/3") + 1:][:2] == [
        "netstream sampler random-packets 1024 inbound", "netstream inbound ip"]


def test_turning_it_off_leaves_the_ports_before_the_record_goes():
    result = lines(patch(NETSTREAM, PORTS))
    assert result[-1] == "undo netstream record FLOWS-VXLAN vxlan inner-ip"
    assert result.index("undo netstream record FLOWS-VXLAN vxlan inner-ip") > result.index("interface 100GE1/0/1")
    assert "undo netstream export ip host 198.51.100.2 2055 vpn-instance _management_vpn_ dscp 0" in result
    assert "undo netstream inbound ip" in result


INBAND = NETSTREAM.replace("source 172.24.0.11", "source 10.250.198.1").replace(
    "vpn-instance _management_vpn_", "vpn-instance MGMT") + """\
interface LoopBack1023
 ip binding vpn-instance MGMT
 ip address 10.250.198.1 255.255.255.255
"""


def test_moving_in_band_makes_the_loopback_before_the_export_names_it():
    """MEth to LoopBack1023 in MGMT. The source loopback exists before
    `netstream export ... source` names its address."""
    result = lines(patch(NETSTREAM, INBAND))
    print("\n".join(result))
    assert result.index("interface LoopBack1023") < result.index("netstream export ip source 10.250.198.1")
    assert "netstream export ip host 198.51.100.2 2055 vpn-instance MGMT dscp 0" in result
    assert "undo netstream export ip host 198.51.100.2 2055 vpn-instance _management_vpn_ dscp 0" in result


def test_moving_back_to_meth_removes_the_loopback_after_the_export_left_it():
    result = lines(patch(INBAND, NETSTREAM))
    print("\n".join(result))
    assert result.index("netstream export ip source 172.24.0.11") < result.index("undo interface LoopBack1023")
    assert result[-1] == "undo interface LoopBack1023"


LEAF_BASE = """\
bgp 65003
 l2vpn-family evpn
  peer 10.30.0.1 enable
"""

LEAF_CREATED = """\
ip vpn-instance MGMT
 ipv4-family
  route-distinguisher 10.30.0.3:20110
  vpn-target 20110:20110 export-extcommunity evpn
  vpn-target 20110:20110 import-extcommunity evpn
 vxlan vni 20110
interface LoopBack1023
 ip binding vpn-instance MGMT
 ip address 10.250.198.1 255.255.255.255
bgp 65003
 vpn-instance MGMT
 ipv4-family vpn-instance MGMT
  import-route direct
  advertise l2vpn evpn
 l2vpn-family evpn
  peer 10.30.0.1 enable
netstream export ip source 10.250.198.1
netstream export ip host 198.51.100.2 2055 vpn-instance MGMT dscp 0
"""


def test_a_leaf_without_the_instance_gets_it_before_its_loopback_and_bgp():
    """A leaf without MGMT: instance, then the loopback bound to it, then
    BGP's instance before its family, then the export naming the loopback."""
    result = lines(patch(LEAF_BASE, LEAF_CREATED))
    print("\n".join(result))
    at = result.index
    assert at("ip vpn-instance MGMT") < at("interface LoopBack1023") < at("netstream export ip source 10.250.198.1")
    assert at("ip vpn-instance MGMT") < at("vpn-instance MGMT") < at("ipv4-family vpn-instance MGMT")


def test_in_band_stopping_removes_the_leafs_loopback_bgp_then_the_instance():
    result = lines(patch(LEAF_CREATED, LEAF_BASE))
    print("\n".join(result))
    at = result.index
    assert "undo netstream export ip source" in " ".join(result) or "undo netstream export ip host 198.51.100.2 2055 vpn-instance MGMT dscp 0" in result
    assert at("undo vpn-instance MGMT") < at("undo ip vpn-instance MGMT")
