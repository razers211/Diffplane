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


def _manages_management(lines: list[str]) -> list[str]:
    """Patch lines that would change the management VRF or port (NTP, SNMP and syslog only name
    the VRF as their path)."""
    return [line for line in lines if line.removeprefix("no ").startswith(
        ("vrf instance MGMT", "ip routing vrf MGMT", "ip route vrf MGMT", "interface Management", "management "))]


def test_the_underlay_patch_never_touches_the_management_vrf():
    patch = patch_to(RUNNING, leaf1())
    lines = [line.strip() for line in patch.splitlines()]
    assert "ip routing" in lines and "router ospf 1" in lines
    assert not _manages_management(lines) and not [line for line in lines if "username" in line]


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
    assert not _manages_management(lines)


def test_a_service_ipv6_is_accepted_on_arista():
    import asyncio

    import pytest

    from orchestrator.routing import Routing
    from orchestrator.segments import SegmentError, Segments

    nb = _seeded_eos()
    asyncio.run(Segments(nb).create("example-eos", "web", 10500, 500))
    routing = Routing(nb)
    assert asyncio.run(routing.set_routing("example-eos", 10500, True))["routed"]
    six = asyncio.run(routing._ipv6("example-eos", {"address": "fd00:1::1/64", "next_hop": "fd00:1::2"}, None))
    assert six["next_hop"]   # a service's IPv6 is built for Arista



def test_features_with_no_arista_generator_cannot_be_turned_on():
    """Intent no Arista switch would get is refused; turning a feature off, or emptying intent, is not."""
    import asyncio

    import pytest

    from orchestrator import fabric_ntp, qos
    from orchestrator.routing_intent import DeviceRouting, RoutingStore
    from orchestrator.segments import SegmentError
    nb = _seeded_eos()
    site = "example-eos"
    six = DeviceRouting.model_validate({"prefix_lists": {"P": [{"index": 10, "action": "permit", "prefix": "fd00::/8"}]}})
    suppress = DeviceRouting.model_validate({"route_policies": {"S": [{"node": 10, "action": "permit"}]},
                                             "aggregates": [{"prefix": "10.0.0.0/8", "suppress_policy": "S"}]})
    area = DeviceRouting.model_validate({"ospf": [{"process": 2, "router_id": "10.0.0.1", "vpn": "web-500",
                                                   "areas": ["0.0.0.0"]}]})
    refused = {
        "EOS has no suppress-policy": RoutingStore(nb).set_device(site, "eos-leaf1", suppress),
        "EOS has no OSPF area": RoutingStore(nb).set_device(site, "eos-leaf1", area),
    }
    for why, call in refused.items():
        with pytest.raises(SegmentError, match=why):
            asyncio.run(call)
    asyncio.run(RoutingStore(nb).set_device(site, "eos-leaf1", six))   # IPv6 routing is built

    assert asyncio.run(qos.set_enabled(nb, site, False)) == {"enabled": False}
    asyncio.run(RoutingStore(nb).set_device(site, "eos-leaf1", DeviceRouting()))


def test_an_arista_single_trunk_is_a_port_channel_of_its_switch_alone():
    """A single trunk (no MLAG) on a leaf of a pair: its members join with LACP; removing it leaves
    nothing behind (`no interface Port-Channel<n>` also takes the members' channel-group: vEOS-lab)."""
    from orchestrator.segments import Segments
    from orchestrator.trunks import Trunks
    from tests.generators.harness import render

    async def with_trunk(nb):
        await Trunks(nb).create("eos-leaf1", 20, ["Ethernet3"], False)
        await Segments(nb).create("example-eos", "web", 10500, 500)
        await Segments(nb).attach("example-eos", "eos-leaf1", "Port-Channel20", 10500, 500)

    found = {d.hostname: d for d in devices_from_fabric(ROOT / "seed" / "fabrics" / "example-eos.yaml", with_trunk)}
    config = render(found["eos-leaf1"])
    def block(name):   # the block's own lines: up to the next top-level line
        lines = config.splitlines()
        end = start = lines.index(name)
        while end + 1 < len(lines) and lines[end + 1].startswith(" "):
            end += 1
        return "\n".join(lines[start:end + 1])

    member = block("interface Ethernet3")
    assert "channel-group 20 mode active" in member and "mlag" not in member
    trunk = block("interface Port-Channel20")
    assert "switchport trunk allowed vlan 500" in trunk and "mlag" not in trunk
    assert "Port-Channel20" not in render(found["eos-leaf2"])

    async def deleted(nb):   # the GUI's way: detach, then delete (the trunk is retired until a verified deploy)
        await with_trunk(nb)
        leaf = await nb.find_one("dcim/devices", name="eos-leaf1")
        await nb.update("dcim/devices", leaf["id"], {"status": "active"})   # only a deployed switch has it to remove
        await Segments(nb).detach("example-eos", "eos-leaf1", "Port-Channel20", 10500)
        await Trunks(nb).delete("eos-leaf1", "Port-Channel20")

    after = next(d for d in devices_from_fabric(ROOT / "seed" / "fabrics" / "example-eos.yaml", deleted)
                 if d.hostname == "eos-leaf1")
    lines = [line.strip() for line in patch_to(config, after).splitlines()]
    assert "no interface Port-Channel20" in lines


def test_arista_port_settings_are_adopted_and_written_as_eos_stores_them():
    """vEOS-lab 4.33 stores a fixed speed as `10full`, `100full`, `forced 1000full` or `forced
    10000full` whatever is typed; a hand-made `speed auto ...` is neither adopted nor owned."""
    import asyncio

    import pytest

    from orchestrator import port_settings
    from orchestrator.segments import SegmentError
    from tests.generators.harness import render

    running = """interface Ethernet3
   description srv-web-01 (rack A3, NIC 1)
   shutdown
   speed forced 1000full
!
interface Ethernet4
   speed auto 1g
!
interface Port-Channel1
   shutdown
!
"""
    assert port_settings.running_settings(running) == {
        "Ethernet3": {"description": "srv-web-01 (rack A3, NIC 1)", "enabled": False, "frame": None, "speed": 1000},
        "Port-Channel1": {"description": "", "enabled": False, "frame": None, "speed": None}}

    async def managed(nb):
        context = await nb.find_one("extras/config-contexts", name="fabric-example-eos")
        data = context["data"]
        data["fabric"]["port_profiles"] = {"enabled": True}
        await nb.update("extras/config-contexts", context["id"], {"data": data})
        for name, change in (("Ethernet3", {"description": "srv-web-01", "enabled": False, "speed": 1000000,
                                            "type": "1000base-t"}),
                             ("Ethernet4", {"speed": 100000, "type": "1000base-t"})):
            leaf = await nb.find_one("dcim/devices", name="eos-leaf1")
            iface = await nb.find_one("dcim/interfaces", device_id=leaf["id"], name=name)
            await nb.update("dcim/interfaces", iface["id"], change)
        with pytest.raises(SegmentError, match="frame size is not built for Arista"):
            await port_settings.set_port(nb, "eos-leaf1", "Ethernet3", frame=9000)

    leaf = next(d for d in devices_from_fabric(ROOT / "seed" / "fabrics" / "example-eos.yaml", managed)
                if d.hostname == "eos-leaf1")
    config = render(leaf)
    assert "interface Ethernet3\n  description srv-web-01\n  shutdown\n  speed forced 1000full" in config
    assert "interface Ethernet4\n  speed 100full" in config
    lines = [line.strip() for line in patch_to(running, leaf).splitlines()]
    assert "no speed auto 1g" not in lines   # hand-made: left alone
    assert "description srv-web-01" in lines and "no shutdown" in lines   # Port-Channel1 is on in NetBox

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


async def _syslog_on(nb):
    from orchestrator.fabric_ntp import set_syslog

    await set_syslog(nb, "example-eos", True, "192.0.2.50", 5514)


def test_ntp_snmp_and_syslog_go_through_the_management_vrf(monkeypatch):
    """Only referenced: the VRF is the fabric's management_vrf (MGMT by default), never managed."""
    monkeypatch.setenv("SNMP_COMMUNITY", "example-ro")
    device = next(d for d in devices_from_fabric(ROOT / "seed" / "fabrics" / "example-eos.yaml", prepare=_syslog_on)
                  if d.hostname == "eos-leaf1")
    lines = [line.strip() for line in patch_to(RUNNING, device).splitlines()]
    for line in ("ntp server vrf MGMT 192.0.2.1", "snmp-server location example-eos-dc",
                 "snmp-server community example-ro ro", "snmp-server vrf MGMT",
                 "logging trap warnings", "logging vrf MGMT host 192.0.2.50 5514"):
        assert line in lines, line
    assert not [line for line in lines if line.startswith(("vrf instance MGMT", "no vrf", "interface Management"))]


async def _login_on(nb):
    from orchestrator import switch_login

    switch_login.remember("example-eos", "DocRadiusKey1")
    await switch_login.set_login(nb, None, "example-eos", True, "radius", ["192.0.2.20", "192.0.2.21"], None, "test")


def test_switch_login_is_local_accounts_first_then_radius_through_the_management_vrf(monkeypatch):
    """`group radius local` would lock the platform's own accounts out once a server answers (a reject
    is final; local is used only when no server answers: vEOS-lab 4.33), so local comes first."""
    from orchestrator import switch_login

    monkeypatch.setenv("SNMP_COMMUNITY", "example-ro")
    try:
        device = next(d for d in devices_from_fabric(ROOT / "seed" / "fabrics" / "example-eos.yaml", prepare=_login_on)
                      if d.hostname == "eos-leaf1")
        lines = [line.strip() for line in patch_to(RUNNING, device).splitlines()]
    finally:
        switch_login.remember("example-eos", None)
    for line in ("radius-server host 192.0.2.20 vrf MGMT key DocRadiusKey1",
                 "radius-server host 192.0.2.21 vrf MGMT key DocRadiusKey1",
                 "ip radius vrf MGMT source-interface Management1",
                 "aaa authentication login default local group radius",
                 "aaa authorization exec default local group radius",
                 "aaa authorization commands all default local",
                 "aaa accounting exec default start-stop group radius"):
        assert line in lines, line
    assert not [line for line in lines if "group radius local" in line or line.startswith("username")]


def test_local_accounts_on_arista_with_their_rights():
    """Level 3 may change config (privilege 15, network-admin); level 1 only looks (network-operator,
    privilege 1 left out as EOS stores it). Hand-made accounts stay out of the patch."""
    from orchestrator import switch_login

    class Annet:
        async def current(self, device):
            return "username admin role network-admin nopassword\n"

    async def accounts(nb):
        await switch_login.add_account(nb, None, Annet(), "example-eos", "alice.ops", 3, "Doc-Pass-1", "test")
        await switch_login.add_account(nb, None, Annet(), "example-eos", "bob.noc", 1, "Doc-Pass-2", "test")

    async def store(*args):
        return None

    old = switch_login._store
    switch_login._store = store
    try:
        device = next(d for d in devices_from_fabric(ROOT / "seed" / "fabrics" / "example-eos.yaml", prepare=accounts)
                      if d.hostname == "eos-leaf1")
        lines = [line.strip() for line in patch_to(RUNNING, device).splitlines()]
    finally:
        switch_login._store = old
        switch_login.remember_passwords("example-eos", {})
    assert "username alice.ops privilege 15 role network-admin secret 0 Doc-Pass-1" in lines
    assert "username bob.noc role network-operator secret 0 Doc-Pass-2" in lines
    # roles are enforced: with no enable password, `enable` would otherwise give anyone config
    assert "aaa authorization exec default local" in lines and "aaa authorization commands all default local" in lines
    assert not [line for line in lines if "admin" in line and "alice" not in line]


def test_arista_accounts_refused_while_a_hand_made_account_has_no_role(monkeypatch):
    """Command authorization would leave a role-less account at network-operator (look only)."""
    import asyncio

    import pytest

    from orchestrator import switch_login
    from orchestrator.segments import SegmentError

    async def configs(nb, annet, site):
        return {"eos-leaf1": "username admin role network-admin nopassword\nusername admin ssh-key ssh-ed25519 AAAA\n"
                             "username oldops privilege 15 secret sha512 $6$x$y\n"}

    monkeypatch.setattr(switch_login, "_configs", configs)
    nb = _seeded_eos()
    with pytest.raises(SegmentError, match="these accounts have none .*: oldops on eos-leaf1"):
        asyncio.run(switch_login.add_account(nb, None, object(), "example-eos", "alice.ops", 3, "Doc-Pass-1", "test"))
    with pytest.raises(SegmentError, match="oldops on eos-leaf1"):
        switch_login.remember("example-eos", "DocRadiusKey1")
        try:
            asyncio.run(switch_login.set_login(nb, None, "example-eos", True, "radius", ["192.0.2.20"], None, "test",
                                               object()))
        finally:
            switch_login.remember("example-eos", None)


def test_an_arista_management_vrf_is_never_a_segment_vrf():
    import pytest
    import yaml

    from seed.model import FabricError, parse

    data = yaml.safe_load((ROOT / "seed" / "fabrics" / "example-eos.yaml").read_text())
    assert parse(data).services.config_context()["fabric"]["management_vrf"] == "MGMT"
    data["fabric"]["management_vrf"] = "oob"
    assert parse(data).services.config_context()["fabric"]["management_vrf"] == "oob"
    data["fabric"]["management_vrf"] = "oob-7"
    with pytest.raises(FabricError, match="segment VRF's shape"):
        parse(data)
    huawei = yaml.safe_load((ROOT / "seed" / "fabrics" / "example.yaml").read_text())
    huawei["fabric"]["management_vrf"] = "MGMT"
    with pytest.raises(FabricError, match="for Arista fabrics"):
        parse(huawei)


def test_an_arista_firewall_beside_its_segments_gateway_is_not_generated():
    """EOS cannot leak a subnet into the service VRF via the switch's own gateway address: refused
    with the reason before any patch (the firewall belongs on a switch without the gateway)."""
    import pytest
    from annet.generators.exceptions import GeneratorError

    from orchestrator.routing import Routing
    from tests.generators.harness import render

    async def beside(nb):
        from tests.generators.test_golden import eos_segments

        from orchestrator.switch_role import change_role

        await eos_segments(nb)
        await change_role(nb, "eos-border1", "leaf")   # no border leaves: a service may sit on any leaf
        routing = Routing(nb)
        await routing.create_service("example-eos", "FW", "eos-leaf1", "Ethernet3", 3000, "10.255.0.1/29",
                                     "10.255.0.6", 65100)
        await routing.set_routing("example-eos", 10500, True, firewall="FW")

    leaf = next(d for d in devices_from_fabric(ROOT / "seed" / "fabrics" / "example-eos.yaml", beside)
                if d.hostname == "eos-leaf1")
    with pytest.raises(GeneratorError) as found:
        render(leaf)
    assert "on Arista put it on a switch without it" in str(found.value.__cause__)


def test_mlag_vrf_peering_vlans_are_kept_and_count_down():
    """Each VRF both border switches have gets a peering VLAN once, from 4092 down; a VRF keeps
    its VLAN while it exists, and no segment may take one."""
    import asyncio

    import pytest

    from orchestrator import documents
    from orchestrator.routing import Routing
    from orchestrator.segments import SegmentError, Segments

    nb = _seeded_eos()

    def vlans():
        context = asyncio.run(documents.find(nb, "segments-example-eos"))
        return (context["data"].get("mlag_vrfs") or {}).get("vlans", {})

    segments, routing = Segments(nb), Routing(nb)
    asyncio.run(segments.create("example-eos", "web", 10500, 500))
    asyncio.run(routing.set_routing("example-eos", 10500, True, firewall=None))
    assert vlans() == {"web-500": 4092}
    asyncio.run(segments.create("example-eos", "db", 10501, 501))
    asyncio.run(routing.set_routing("example-eos", 10501, True, firewall=None))
    assert vlans() == {"web-500": 4092, "db-501": 4091}
    asyncio.run(routing.set_routing("example-eos", 10500, False))
    assert vlans() == {"db-501": 4091}
    with pytest.raises(SegmentError, match="MLAG pair"):
        asyncio.run(segments.create("example-eos", "app", 10600, 4091))


def test_attaching_a_routed_segment_gives_the_pair_its_vrf_peering():
    """A routed segment's first port on a pair brings its VRF there, so the pair peers in it at once;
    its last port leaving takes the peering away."""
    import asyncio

    from orchestrator import documents
    from orchestrator.routing import Routing
    from orchestrator.segments import Segments

    nb = _seeded_eos()

    def pairs():
        context = asyncio.run(documents.find(nb, "segments-example-eos"))
        return (context["data"].get("mlag_vrfs") or {}).get("pairs", {})

    segments = Segments(nb)
    asyncio.run(segments.create("example-eos", "web", 10500, 500))
    asyncio.run(Routing(nb).set_routing("example-eos", 10500, True, firewall=None))
    assert "eos-leaf1+eos-leaf2" not in pairs()
    asyncio.run(segments.attach("example-eos", "eos-leaf1", "Port-Channel1", 10500, 500))
    assert pairs()["eos-leaf1+eos-leaf2"] == ["web-500"]
    asyncio.run(segments.detach("example-eos", "eos-leaf1", "Port-Channel1", 10500))
    assert "eos-leaf1+eos-leaf2" not in pairs()


def test_arista_port_protection_has_no_watch():
    """EOS has no log-only BPDU guard or loop protection: Off and On only."""
    import asyncio

    import pytest

    from orchestrator import protection
    from orchestrator.segments import SegmentError
    nb = _seeded_eos()
    with pytest.raises(SegmentError, match="Watch is not built for Arista"):
        asyncio.run(protection.set_mode(nb, "example-eos", "watch"))
    assert asyncio.run(protection.set_mode(nb, "example-eos", "on")) == {"mode": "on"}


def test_arista_microsegmentation_is_prefixes_only_with_no_software_check():
    """Groups of host MACs are refused on Arista (a traffic policy matches addresses); turning it on
    reads nothing from the switches (every EOS release has traffic policies)."""
    import asyncio

    import pytest

    from orchestrator import microseg
    from orchestrator.routing import Routing
    from orchestrator.segments import SegmentError, Segments
    nb = _seeded_eos()
    asyncio.run(Segments(nb).create("example-eos", "web", 10500, 500))
    asyncio.run(Routing(nb).set_routing("example-eos", 10500, True))

    async def never(name):
        raise AssertionError("an Arista switch is not asked for a software module")
    asyncio.run(microseg.check_software(nb, "example-eos", never))
    assert asyncio.run(microseg.set_mode(nb, "example-eos", "learn")) == {"mode": "learn"}
    view = asyncio.run(microseg.get(nb, "example-eos"))
    assert view["vendor"] == "arista"
    subnet = view["epgs"][0]["prefixes"][0]
    with pytest.raises(SegmentError, match="prefixes only"):
        asyncio.run(microseg.set_group(nb, "example-eos", 10500, "admins", [], ["0200-0000-0001"]))
    group = asyncio.run(microseg.set_group(nb, "example-eos", 10500, "admins", [subnet.replace("/24", "/28")], []))
    assert group["macs"] == []


def test_sflow_in_band_needs_the_vrf_on_each_arista_switch():
    """The platform creates an in-band VRF only on Huawei: on Arista every chosen switch must have it."""
    import asyncio

    import pytest

    from orchestrator import fabric_ntp
    from orchestrator.segments import SegmentError

    nb = _seeded_eos()
    spine = asyncio.run(nb.find_one("dcim/devices", name="eos-spine1"))
    asyncio.run(nb.update("dcim/devices", spine["id"], {"status": "active"}))
    with pytest.raises(SegmentError, match="has no VRF web-500: on Arista"):
        asyncio.run(fabric_ntp.set_netstream(nb, "example-eos", True, "192.0.2.50", 2055, "web-500", ["eos-spine1"],
                                             "10.250.198.0/24"))
