"""Arista EOS patches with our rulebook (rulebook/texts/arista.rul on Annet's), add and remove.

Every undo form asserted here was typed in an EOS config session on vEOS-lab 4.33 and read back
with `show session-config diffs` (then aborted): each one removes exactly its line. Two of Annet's
did not: `no ip ospf neighbor bfd` and `no logging trap <level>` are stored as settings of their
own (BFD forced off, syslog to hosts off), so our rules send `default ...` instead.
"""

from pathlib import Path

import pytest

from tests.rulebook.patch import patch, use_our_rulebook

GOLDEN = Path(__file__).resolve().parents[1] / "golden"
HW = "Arista vEOS-lab"


def golden(path: str) -> str:
    return (GOLDEN / path).read_text()


def lines(old: str, new: str) -> list[str]:
    return [line.strip() for line in patch(old, new, HW).splitlines()]


@pytest.fixture(autouse=True)
def our_rulebook(monkeypatch):
    use_our_rulebook(monkeypatch)


def test_a_leaf_built_from_nothing_comes_in_eos_order():
    """VLANs before the interfaces using them, interfaces before routing, BGP and MLAG."""
    got = lines("", golden("example-eos-routed/eos-leaf1.cfg"))   # every concern of a leaf
    first = {key: next(i for i, line in enumerate(got) if line.startswith(key))
             for key in ("vlan 4093", "vrf instance web-500", "interface Port-Channel1", "interface Vlan500",
                         "interface Vxlan1", "ip routing", "router bgp", "mlag configuration")}
    assert first["vlan 4093"] < first["vrf instance web-500"] < first["interface Port-Channel1"]
    assert first["interface Vlan500"] < first["ip routing"] < first["router bgp"] < first["mlag configuration"]
    # Nothing undone: every `no` line is one the generators write (`no switchport`, `no autostate`, ...).
    generated = {line.strip() for line in golden("example-eos-routed/eos-leaf1.cfg").splitlines()}
    assert {line for line in got if line.startswith(("no ", "default "))} <= generated


def test_a_fabric_link_removed_leaves_nothing_behind():
    """The undo of BFD is `default` (`no` would store BFD off); the port goes back to layer 2."""
    spine = golden("example-eos/eos-spine1.cfg")
    link = spine[spine.index("interface Ethernet1\n"):spine.index("interface Ethernet2\n")]
    got = lines(spine, spine.replace(link, ""))
    assert got == ["interface Ethernet1", "no description to", "default ip ospf neighbor bfd", "switchport",
                   "no mtu 9216", "no ip address 10.61.0.1/30", "no ip ospf network point-to-point",
                   "no ip ospf area 0.0.0.0", "exit"]


def test_a_routed_segment_unrouted_removes_its_vrf_everywhere():
    got = lines(golden("example-eos-routed/eos-leaf1.cfg"), golden("example-eos-segments/eos-leaf1.cfg"))
    for line in ("no ip virtual-router mac-address 02:00:00:00:01:60", "no ip routing vrf web-500",
                 "no interface Vlan500", "no vrf instance web-500", "no vxlan vrf web-500 vni 1010500",
                 "no vxlan virtual-router encapsulation mac-address mlag-system-id", "no vrf web-500"):
        assert line in got, line


def test_segments_removed_and_their_ports_back_to_default():
    got = lines(golden("example-eos-segments/eos-leaf1.cfg"), golden("example-eos/eos-leaf1.cfg"))
    for line in ("no vlan 500-501,600", "no switchport trunk allowed vlan 500-501", "no switchport mode trunk",
                 "no switchport trunk native vlan 600", "no vxlan vlan 600 vni 10600", "no vlan 600"):
        assert line in got, line


@pytest.mark.parametrize("before, after, expected", [
    # A trunk's VLANs are replaced by the new list (EOS replaces it; the `no` first is harmless).
    ("switchport trunk allowed vlan 500-501", "switchport trunk allowed vlan 500-501,600",
     ["interface Port-Channel1", "no switchport trunk allowed vlan 500-501", "switchport trunk allowed vlan 500-501,600", "exit"]),
    ("ip address virtual 10.160.0.1/24", "ip address virtual 10.170.0.1/24",
     ["interface Vlan500", "no ip address virtual 10.160.0.1/24", "ip address virtual 10.170.0.1/24", "exit"]),
    ("vxlan vlan 600 vni 10600", "vxlan vlan 600 vni 10700",
     ["interface Vxlan1", "no vxlan vlan 600 vni 10600", "vxlan vlan 600 vni 10700", "exit"]),
    ("description to eos-spine2 Ethernet1", "description to eos-spine2 Ethernet3",
     ["interface Ethernet5", "description to eos-spine2 Ethernet3", "exit"]),
    ("peer-address 10.62.0.2", "peer-address 10.62.0.6",
     ["mlag configuration", "no peer-address 10.62.0.2", "peer-address 10.62.0.6", "exit"]),
])
def test_everyday_changes(before, after, expected):
    leaf = golden("example-eos-routed/eos-leaf1.cfg")
    assert lines(leaf, leaf.replace(before, after, 1)) == expected


def test_syslog_off_puts_back_eos_default_trap_level():
    """`no logging trap warnings` would turn syslog off for every loghost, hand-made ones too."""
    syslog = "logging trap warnings\nlogging vrf MGMT host 192.0.2.50\n"
    assert lines(syslog, "") == ["default logging trap warnings", "no logging vrf MGMT host 192.0.2.50"]
    assert lines(syslog, syslog.replace("warnings", "errors")) == ["default logging trap warnings", "logging trap errors"]


def test_snmp_and_ntp_removed():
    old = "snmp-server community example ro\nsnmp-server vrf MGMT\nntp server vrf MGMT 192.0.2.1\n"
    assert sorted(lines(old, "")) == ["no ntp server vrf MGMT 192.0.2.1", "no snmp-server community example ro",
                                      "no snmp-server vrf MGMT"]


def test_an_mlag_pair_dissolved_puts_its_peer_vlan_back_in_spanning_tree():
    leaf = golden("example-eos/eos-leaf1.cfg")
    got = lines(leaf, leaf.replace("no spanning-tree vlan-id 4093\n", ""))
    assert got == ["spanning-tree vlan-id 4093"]


def test_services_come_after_their_vrfs_and_go_whole():
    """A service's VRF and VLAN exist before the interface and routes using them; deleting the
    services removes their VRFs, VLANs, routes and sessions, and never the management VRF."""
    routed, services = golden("example-eos-routed/eos-border1.cfg"), golden("example-eos-services/eos-border1.cfg")
    got = lines(routed, services)
    at = {line: got.index(line) for line in got}
    assert at["vlan 3000"] < at["interface Vlan3000"] and at["vrf instance FW"] < at["interface Vlan3000"]
    # a route may only name VRFs that exist (an EOS session checks each line as it is typed)
    assert at["vrf instance FW"] < at["ip route vrf FW 10.160.0.0/24 egress-vrf web-500 10.160.0.1"]
    gone = lines(services, routed)
    for line in ("no vrf instance FW", "no vrf instance ISP", "no ip routing vrf FW", "no interface Vlan3000",
                 "no ip route vrf FW 10.160.0.0/24 egress-vrf web-500 10.160.0.1",
                 "no ip route vrf web-500 0.0.0.0/0 egress-vrf FW 10.255.0.6", "no vrf FW", "no vrf ISP"):
        assert line in gone, line
    # the services' VLANs go; a removed MLAG peering VLAN leaves the peer-link's trunk group first
    # (the two goldens are separate fabrics, so their peering VLANs are numbered differently)
    (removal,) = [line for line in gone if line.startswith("no vlan 3000-3001")]
    assert gone.index("no trunk group mlag-peer") < gone.index(removal)
    assert not [line for line in got + gone if "MGMT" in line or "Management" in line]


def test_routing_intent_removed_leaves_the_rest():
    """Every routing object goes with its own line; the services, VRFs and fabric BGP stay."""
    services, routing = golden("example-eos-services/eos-border1.cfg"), golden("example-eos-routing/eos-border1.cfg")
    gone = lines(routing, services)
    assert not [line for line in gone if line.startswith(("no vrf", "no interface", "no vlan", "no router bgp"))]
    # EOS stores `no neighbor <ip> activate|allowas-in` as negations: removed with `default`.
    assert "default neighbor 10.255.0.6 allowas-in 1" in gone
    assert not [line for line in gone if line.startswith("no neighbor 10.255.0.6 allowas")]
    old = "router bgp 1\n  address-family ipv4\n    neighbor 192.0.2.1 activate\n    neighbor 192.0.2.2 activate\n"
    assert lines(old, old.replace("    neighbor 192.0.2.2 activate\n", "")) == [
        "router bgp 1", "address-family ipv4", "default neighbor 192.0.2.2 activate", "exit", "exit"]


def test_ipv6_off_leaves_the_ipv4_segment():
    """A segment's IPv6 goes line by line; its VRF, gateway and BGP VRF stay."""
    routed, ipv6 = golden("example-eos-routed/eos-leaf1.cfg"), golden("example-eos-ipv6/eos-leaf1.cfg")
    gone = lines(ipv6, routed)
    assert not [line for line in gone if line.startswith(("no vrf", "no interface", "no ip routing", "no router bgp"))]
    assert "no ipv6 unicast-routing vrf web-500" in gone and "no address-family ipv6" in gone


def test_relay_off_removes_its_loopbacks_and_lines():
    """Relay off: helper lines, relay loopbacks, Option 82 and the firewall's return routes go; the
    gateways and services stay."""
    relay = golden("example-eos-relay/eos-leaf1.cfg")
    plain = "\n".join(line for line in relay.splitlines()
                      if "helper-address" not in line and "dhcp relay" not in line)
    gone = lines(relay, plain)
    assert "no ip dhcp relay information option" in gone
    assert "no ip helper-address 10.160.0.50 source-interface Loopback2" in gone
    assert "no ipv6 dhcp relay destination fd12:3456:789b:1::53 local-interface Loopback3" in gone
    border = golden("example-eos-relay/eos-border1.cfg")
    gone = lines(border, golden("example-eos-services/eos-border1.cfg"))
    assert [line for line in gone if "10.60.8." in line] == [
        f"no ip route vrf FW 10.60.8.{n}/32 egress-vrf web-500 10.160.0.1" for n in (1, 2, 3)]


def test_a_peering_vlan_leaves_the_peer_link_trunk_group_before_it_goes():
    """EOS refuses `no vlan <n>` while the VLAN is in the peer-link's trunk group."""
    before = golden("example-eos-services/eos-border1.cfg")
    after = before.replace("vlan 4090\n  name db-501\n  trunk group mlag-peer\n", "")
    gone = lines(before, after)
    assert gone.index("no trunk group mlag-peer") < gone.index("no vlan 4090")
    assert "vlan 4090" in gone[:gone.index("no trunk group mlag-peer")]
    # a segment VLAN (no trunk group) is removed as before, in one line
    assert lines(before, before.replace("vlan 3000\n  name FW\n", "")) == ["no vlan 3000"]


def test_snmpv3_users_compare_by_name_and_group():
    """EOS stores a user with its localized key: the same user, no diff; removed with the short form."""
    wanted = golden("example-eos-snmp/eos-leaf1.cfg")
    stored = wanted.replace("snmp-server user nms FABRIC-RO v3\n", "snmp-server user nms FABRIC-RO v3 localized "
                            "f5717f0000000000000000 auth sha256 0123abcd priv aes256 4567ef01\n")
    assert lines(stored, wanted) == []
    plain = "\n".join(line for line in stored.splitlines()
                      if not line.startswith(("snmp-server group", "snmp-server user", "snmp-server host")))
    assert sorted(lines(stored, plain)) == ["no snmp-server group FABRIC-RO v3 priv",
                                            "no snmp-server host 192.0.2.10 vrf MGMT version 3 priv nms",
                                            "no snmp-server user nms FABRIC-RO v3"]
    # another group: the user is retyped there (without passwords: the password job types them again)
    moved = lines(stored, wanted.replace("nms FABRIC-RO v3", "nms OTHER v3"))
    assert "snmp-server user nms OTHER v3" in moved and "no snmp-server user nms FABRIC-RO v3" in moved


def test_ospf_keys_compare_by_id():
    """EOS stores a key encrypted: the same key, no diff; a retired key and turning it off go with the
    short forms (vEOS-lab 4.33)."""
    import re

    wanted = golden("example-eos-ospf-auth/eos-leaf1.cfg")
    stored = re.sub(r"sha256 0 DocOspfKey(\d)", r"sha256 7 0123abcd456\1ef==", wanted)
    assert lines(stored, wanted) == []
    retired = lines(stored, "\n".join(line for line in wanted.splitlines() if "message-digest-key 1 " not in line))
    assert [line for line in retired if not line.startswith(("interface", "exit"))] == ["no ip ospf message-digest-key 1"] * 3
    off = lines(stored, golden("example-eos/eos-leaf1.cfg"))
    assert sorted(set(line for line in off if not line.startswith(("interface", "exit")))) == [
        "no ip ospf authentication message-digest", "no ip ospf message-digest-key 1", "no ip ospf message-digest-key 2"]


def test_port_protection_on_and_off():
    """Off removes every line with the forms seen on vEOS-lab 4.33: `default monitor loop-protection`
    (`no` leaves the mode's header), and `loop-protection` back on an unprotected port (its default)."""
    protected = golden("example-eos-protection/eos-leaf1.cfg")
    plain = golden("example-eos-segments/eos-leaf1.cfg")
    off = [line for line in lines(protected, plain) if not line.startswith(("interface", "exit"))]
    assert sorted(off) == sorted(["default monitor loop-protection", "no errdisable recovery cause bpduguard",
                                  "no errdisable recovery interval 45", "no spanning-tree portfast",
                                  "no spanning-tree bpduguard enable", "loop-protection", "loop-protection"])
    on = lines(plain, protected)
    assert "monitor loop-protection" in on and "no shutdown" in on and "protect vlan 500-501,600" in on


def test_qos_on_and_off_in_order():
    """On: the profile, class-maps and policy-maps before the interfaces that use them; off: the
    interfaces let go of them first, then they go."""
    marked = golden("example-eos-qos/eos-leaf1.cfg")
    plain = golden("example-eos-segments/eos-leaf1.cfg")
    on = lines(plain, marked)
    first_interface = next(i for i, line in enumerate(on) if line.startswith("interface"))
    for block in ("qos profile QOS-FABRIC", "class-map type qos match-any QOS-VLAN-500",
                  "policy-map type quality-of-service QOS-SEGMENTS", "policy-map type quality-of-service QOS-SCAVENGER"):
        assert on.index(block) < first_interface
    assert "match vlan 500 0xfff" in on and "set dscp af31" in on and "bandwidth percent 35" in on
    off = lines(marked, plain)
    last_interface_line = max(i for i, line in enumerate(off) if line.startswith("no service-policy"))
    for gone in ("no qos profile QOS-FABRIC", "no class-map type qos match-any QOS-VLAN-500",
                 "no policy-map type quality-of-service QOS-SEGMENTS"):
        assert off.index(gone) > last_interface_line
    assert off.count("no qos trust dscp") == 5   # Port-Channel1 and 10, Ethernet2-4 and "no service-profile QOS-FABRIC" in off


def test_sflow_on_and_off():
    """Off leaves nothing: `default sflow enable` on a port (`no` is stored as sampling forced off)."""
    sampled = golden("example-eos-sflow/eos-leaf1.cfg")
    plain = golden("example-eos-segments/eos-leaf1.cfg")
    on = lines(plain, sampled)
    assert "sflow vrf MGMT destination 192.0.2.50 2055" in on and "sflow run" in on and on.count("sflow enable") == 2
    off = [line for line in lines(sampled, plain) if not line.startswith(("interface", "exit"))]
    assert sorted(off) == sorted(["no sflow sample 1024", "no sflow vrf MGMT destination 192.0.2.50 2055",
                                  "no sflow vrf MGMT source-interface Management1", "no sflow interface disable default",
                                  "no sflow run", "default sflow enable", "default sflow enable"])


LOGIN = """\
radius-server host 192.0.2.20 vrf MGMT key DocRadiusKey1
ip radius vrf MGMT source-interface Management1
aaa authentication login default local group radius
aaa authorization exec default local group radius
aaa accounting exec default start-stop group radius
"""


def test_radius_servers_compare_by_address_and_vrf():
    """EOS stores the key as `key 7 <cipher>`, a new cipher at every write: the same server, no diff.
    Each line is removed with its full form (vEOS-lab 4.33)."""
    stored = LOGIN.replace("key DocRadiusKey1", "key 7 0815445C060E04001312412F2F326979")
    assert lines(stored, LOGIN) == []
    moved = lines(stored, LOGIN.replace("192.0.2.20", "192.0.2.21"))
    assert sorted(moved) == ["no radius-server host 192.0.2.20 vrf MGMT key 7 0815445C060E04001312412F2F326979",
                             "radius-server host 192.0.2.21 vrf MGMT key DocRadiusKey1"]
    assert sorted(lines(stored, "")) == sorted("no " + line for line in stored.splitlines())


def test_a_service_ipv6_removed_leaves_its_ipv4():
    """Turning a service's IPv6 off removes its interface addresses, inter-VRF IPv6 routes, the IPv6
    session and the VRF's IPv6 routing; the IPv4 service is untouched."""
    removed = lines(golden("example-eos-services-ipv6/eos-border1.cfg"), golden("example-eos-services/eos-border1.cfg"))
    assert not [line for line in removed if not line.startswith(("no ", "default ", "interface", "router bgp", "vrf",
                                                                 "address-family", "exit"))]


def test_local_accounts_compare_by_name_and_rights():
    """EOS stores the password as `secret sha512 <hash>`, a new hash at every write: the same account,
    no diff; another level retypes it; a removed one goes with `no username <n>` (vEOS-lab 4.33)."""
    wanted = "username alice.ops privilege 15 role network-admin secret 0 Doc-Pass-1\n"
    stored = wanted.replace("secret 0 Doc-Pass-1", "secret sha512 $6$abc$def")
    assert lines(stored, wanted) == []
    assert lines(stored, "") == ["no username alice.ops"]
    looks = lines(stored, "username alice.ops role network-operator secret 0 Doc-Pass-1\n")
    assert looks == ["username alice.ops privilege 1", "username alice.ops role network-operator",
                     "username alice.ops secret 0 Doc-Pass-1"]


def _owned_patch(old: str, new: str, acl_text: str) -> list[str]:
    """Annet's patch as a deploy builds it: both configs seen through the generator's ACL."""
    from types import SimpleNamespace

    from annet.annlib.netdev.views.hardware import HardwareView
    from annet.annlib.rbparser.acl import compile_acl_text
    from annet.api import _diff_and_patch, _format_patch_blocks
    from annet.vendors import registry_connector, tabparser

    hw = HardwareView(HW, "")
    split = registry_connector.get().match(hw).make_formatter().split
    acl = compile_acl_text(acl_text, hw.vendor)
    _, tree = _diff_and_patch(SimpleNamespace(hostname="eos-leaf1", hw=hw), tabparser.parse_to_tree(old, split),
                              tabparser.parse_to_tree(new, split), acl, None, False)
    return [line.strip() for line in _format_patch_blocks(tree, hw, " ").splitlines()]


def test_microsegmentation_policy_on_changed_and_off():
    """On: field sets and the policy before the ports use it. A change is a new policy (named by its
    content): the ports move to it, then the old one goes. Off: only the platform's MSEG-* field sets
    and policy go, a hand-made traffic policy stays. Each was deployed on eos-lab and verified
    (Learn, Enforce, a contract, Off)."""
    from generators.microsegmentation import Microsegmentation

    acl = Microsegmentation.acl_arista(None, None)
    on = golden("example-eos-microseg/eos-leaf1.cfg")
    plain = golden("example-eos-routed/eos-leaf1.cfg")
    old = next(line.split()[-1] for line in on.splitlines() if line.strip().startswith("traffic-policy input"))
    added = lines(plain, on)
    assert added.index("traffic-policies") < added.index("interface Port-Channel1")
    assert added.index(f"traffic-policy {old}") < added.index(f"traffic-policy input {old}")
    changed = lines(on, on.replace("port 5432", "port 5433").replace(old, "MSEG-0000ffff"))
    assert changed.index("traffic-policy MSEG-0000ffff") < changed.index("traffic-policy input MSEG-0000ffff")
    assert "no traffic-policy input " + old in changed and "no traffic-policy " + old in changed
    assert not any(line.startswith("no field-set") for line in changed)   # field sets change in place
    hand = "traffic-policies\n  field-set ipv4 prefix FOO\n    10.9.9.0/24\n  traffic-policy BAR\n    match ipv4-all-default ipv4\n"
    running = on.replace("traffic-policies\n", hand, 1)
    removed = _owned_patch(running, plain, acl)
    assert "no traffic-policies" not in removed and not any("FOO" in line or "BAR" in line for line in removed)
    assert {line for line in removed if line.startswith("no ")} == {
        "no field-set ipv4 prefix MSEG-1", "no field-set ipv4 prefix MSEG-2", "no field-set ipv4 prefix MSEG-3",
        "no field-set ipv4 prefix MSEG-ALL", "no field-set ipv4 prefix MSEG-GATEWAYS", f"no traffic-policy {old}",
        f"no traffic-policy input {old}"}
