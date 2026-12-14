import asyncio
import re
from pathlib import Path

from prometheus_client import CollectorRegistry, generate_latest

import collector.__main__ as main
from orchestrator import hostkeys
from orchestrator.hostkeys import md5_fingerprint
from collector.metrics import FabricCollector
from collector.state import Neighbor, parse
from tests.seed.fake_netbox import FakeNetBox
from tests.helpers import seed

FIXTURE = (Path(__file__).parent / "fixtures" / "leaf1-ifm.xml").read_text()


def test_parse_interface_state():
    state = parse(FIXTURE)

    assert state.oper_up == {
        "100GE1/0/1": False,
        "100GE1/0/2": True,
        "MEth0/0/0": True,
        "Eth-Trunk1.500": False,
    }


def test_parse_lldp_neighbors():
    assert parse(FIXTURE).neighbors == [
        Neighbor(
            interface="100GE1/0/2",
            system_name="spine1",
            port_id="100GE1/0/9",
            chassis_id="0200-0000-00f1",
            port_description="to leaf1",
        )
    ]


def test_parse_counters():
    state = parse(FIXTURE)

    assert state.counters["MEth0/0/0"] == {"in_octets": 46349930, "out_octets": 54195782, "in_errors": 0,
                                           "out_errors": 0, "in_discards": 0, "out_discards": 0}
    assert state.counters["100GE1/0/2"]["in_errors"] == 3 and state.counters["100GE1/0/2"]["out_discards"] == 7
    assert "100GE1/0/1" not in state.counters   # no statistics in the reply: no counters


def test_counters_are_exported_as_prometheus_counters():
    metrics = FabricCollector()
    metrics.record_success("leaf1", parse(FIXTURE))

    text = exposition(metrics)

    # The TYPE line names the family with or without _total, depending on prometheus_client.
    assert re.search(r"^# TYPE fabric_interface_in_octets(_total)? counter$", text, re.M)
    assert 'fabric_interface_in_octets_total{device="leaf1",interface="MEth0/0/0"} 4.634993e+07' in text
    assert 'fabric_interface_out_discards_total{device="leaf1",interface="100GE1/0/2"} 7.0' in text


def test_bandwidth_of_ports_and_trunks_is_exported():
    """the speed each port runs at, from the state poll; sub-interfaces left out."""
    metrics = FabricCollector()
    state = parse(FIXTURE)
    assert state.bandwidth == {"100GE1/0/1": 100_000_000_000, "MEth0/0/0": 100_000_000}
    metrics.record_success("leaf1", state, "state")
    metrics.record_success("leaf1", parse(FIXTURE.replace("<bandwidth>", "<x>").replace("</bandwidth>", "</x>")), "counters")
    text = exposition(metrics)
    assert 'fabric_interface_bandwidth_bps{device="leaf1",interface="MEth0/0/0"} 1e+08' in text   # kept between state polls
    assert "Eth-Trunk1.500" not in text.split("fabric_interface_bandwidth_bps")[-1].split("# HELP")[0]
    assert state.ifindex == {"100GE1/0/1": 5, "MEth0/0/0": 4}   # as the example's own (yang-ifm probe)
    assert 'fabric_interface_ifindex{device="leaf1",interface="100GE1/0/1"} 5.0' in text


def test_parse_empty_reply():
    state = parse('<data xmlns="urn:ietf:params:xml:ns:netconf:base:1.0"/>')

    assert state.oper_up == {} and state.neighbors == []


def exposition(metrics: FabricCollector) -> str:
    registry = CollectorRegistry()
    registry.register(metrics)
    return generate_latest(registry).decode()


def test_metrics_for_successful_poll():
    metrics = FabricCollector()
    metrics.record_success("leaf1", parse(FIXTURE))

    text = exposition(metrics)

    assert 'fabric_collector_device_up{device="leaf1"} 1.0' in text
    assert 'fabric_interface_oper_up{device="leaf1",interface="100GE1/0/2"} 1.0' in text
    assert 'fabric_interface_oper_up{device="leaf1",interface="100GE1/0/1"} 0.0' in text
    assert (
        'fabric_lldp_neighbor_info{device="leaf1",interface="100GE1/0/2",'
        'neighbor_chassis_id="0200-0000-00f1",neighbor_port_id="100GE1/0/9",'
        'neighbor_system_name="spine1"} 1.0'
    ) in text
    assert 'fabric_collector_last_success_timestamp_seconds{device="leaf1"}' in text


def test_failure_drops_state_but_keeps_last_success():
    metrics = FabricCollector()
    metrics.record_success("leaf1", parse(FIXTURE))
    metrics.record_failure("leaf1", "timeout")

    text = exposition(metrics)

    assert 'fabric_collector_device_up{device="leaf1"} 0.0' in text
    assert 'fabric_collector_last_success_timestamp_seconds{device="leaf1"}' in text
    assert "fabric_interface_oper_up{" not in text
    assert "fabric_lldp_neighbor_info{" not in text


def test_devices_no_longer_active_are_forgotten():
    metrics = FabricCollector()
    metrics.record_success("leaf1", parse(FIXTURE))
    metrics.record_success("old", parse(FIXTURE))

    metrics.forget_others({"leaf1"})

    assert set(metrics.snapshots) == {"leaf1"}


def example_netbox() -> FakeNetBox:
    from seed.model import load

    nb = FakeNetBox()
    asyncio.run(seed(nb, load(Path(__file__).resolve().parents[2] / "tests" / "fixtures" / "example-small.yaml")))
    return nb


# A NETCONF host key pinned on leaf1 (orchestrator/hostkeys.py); any valid-looking key will do.
PINNED = "ecdsa-sha2-nistp256 AAAAE2VjZHNhLXNoYTItbmlzdHAyNTYAAAAIbmlzdHAyNTYAAABBBExample"


def pinned_lab_netbox() -> FakeNetBox:
    nb = example_netbox()
    leaf = asyncio.run(nb.find_one("dcim/devices", name="leaf1"))
    asyncio.run(nb.update("dcim/devices", leaf["id"], {"custom_fields": {"ssh_host_keys": {"22": [PINNED],
                                                                                          "830": [PINNED]}}}))
    return nb


class FakeSession:
    """Answers polls from a script: a DeviceState or an exception per call."""

    def __init__(self, replies=()):
        self.replies = list(replies)
        self.filters, self.dropped, self.opened = [], 0, 0

    def get(self, filter_xml):
        self.filters.append(filter_xml)
        if self.opened == 0 or self.dropped >= self.opened:
            self.opened += 1
        reply = self.replies.pop(0) if self.replies else parse(FIXTURE)
        if isinstance(reply, Exception):
            raise reply
        return reply

    def drop(self):
        self.dropped += 1


def run_polls(session, attempts, metrics=None, state_every=5):
    metrics = metrics or FabricCollector()
    asyncio.run(main.poll_device("leaf1", session, metrics, 0, state_every, 0, attempts))
    return metrics


def test_active_devices_with_a_pin_become_targets():
    devices = asyncio.run(main.active_devices(pinned_lab_netbox()))

    assert set(devices) == {"leaf1"}   # planned devices have no management address
    target = devices["leaf1"]
    assert target.address == "172.24.0.11" and target.pins == (PINNED,)
    assert target.check("172.24.0.11", md5_fingerprint(PINNED)) is True
    assert asyncio.run(main.active_devices(example_netbox())) == {"leaf1": None}


def test_state_first_then_counters_in_one_session():
    """a state/LLDP poll every 5th tick, counters of main interfaces in between."""
    from collector.state import COUNTERS_FILTER, STATE_FILTER

    session = FakeSession()
    run_polls(session, 6)

    assert session.filters == [STATE_FILTER] + [COUNTERS_FILTER] * 4 + [STATE_FILTER]
    assert session.opened == 1 and session.dropped == 0


def test_a_failed_poll_drops_the_session_and_starts_over_with_state():
    from collector.state import STATE_FILTER

    session = FakeSession([parse(FIXTURE), TimeoutError("no answer"), parse(FIXTURE)])
    metrics = run_polls(session, 3)

    assert session.dropped == 1
    assert session.filters[2] == STATE_FILTER   # after the failure: state again
    assert metrics.snapshots["leaf1"].ok and metrics.snapshots["leaf1"].failures == 1
    text = exposition(metrics)
    assert 'fabric_collector_poll_failures_total{device="leaf1"} 1.0' in text
    assert 'fabric_collector_poll_duration_seconds{device="leaf1",poll="state"}' in text
    # Successful polls are counted, by kind: the failure is not one of them.
    assert 'fabric_collector_polls_total{device="leaf1",poll="state"} 2.0' in text


def test_refused_counters_keep_the_session_and_wait_for_the_state_slot():
    """An rpc-error on counters is the switch's answer, not a lost session."""
    from ncclient.operations.rpc import RPCError
    from lxml import etree

    from collector.state import COUNTERS_FILTER, STATE_FILTER

    refused = RPCError(etree.fromstring(
        '<rpc-error xmlns="urn:ietf:params:xml:ns:netconf:base:1.0"><error-type>application</error-type>'
        '<error-tag>operation-failed</error-tag><error-severity>error</error-severity>'
        '<error-message>Query response process error</error-message></rpc-error>'))
    session = FakeSession([parse(FIXTURE), parse(FIXTURE), refused])
    metrics = run_polls(session, 5)

    # state, counters, counters refused, then straight to the next state slot and on with counters
    assert session.filters == [STATE_FILTER, COUNTERS_FILTER, COUNTERS_FILTER, STATE_FILTER, COUNTERS_FILTER]
    assert session.dropped == 0
    snapshot = metrics.snapshots["leaf1"]
    assert snapshot.ok and snapshot.failures == 1
    assert 'fabric_collector_device_up{device="leaf1"} 1.0' in exposition(metrics)


def test_only_physical_ports_keep_counters():
    from collector.state import DeviceState

    metrics = FabricCollector()
    state = parse(FIXTURE)
    metrics.record_success("leaf1", state, "state")
    counters = DeviceState(oper_up={"Eth-Trunk1": True, "10GE1/0/3": True},
                           counters={"Eth-Trunk1": {"in_octets": 9}, "10GE1/0/3": {"in_octets": 5},
                                     "Eth-Trunk1.500": {"in_octets": 1}})
    metrics.record_success("leaf1", counters, "counters")

    merged = metrics.snapshots["leaf1"].state
    assert merged.counters == {"10GE1/0/3": {"in_octets": 5}}
    assert merged.neighbors == state.neighbors   # LLDP kept from the state poll
    assert merged.oper_up["Eth-Trunk1"] is True and merged.oper_up["MEth0/0/0"] is True


def test_collector_follows_netbox_and_restarts_on_a_new_pin():
    sessions = []

    def factory(target, login, password):
        sessions.append(target)
        return FakeSession()

    async def scenario():
        metrics = FabricCollector()
        collector = main.Collector(metrics, "u", "p", 3600, 3600, session_factory=factory)
        first = main.Target("172.24.0.11", ("ssh-rsa AAAA",))
        await collector.refresh({"leaf1": first, "leaf2": None})
        await asyncio.sleep(0)
        await collector.refresh({"leaf1": main.Target("172.24.0.11", ("ssh-rsa AAAA",))})   # same pin
        await collector.refresh({"leaf1": main.Target("172.24.0.11", ("ssh-rsa BBBB",))})   # re-pinned
        running = set(collector.tasks)
        await collector.stop()
        return metrics, running, collector.tasks

    metrics, running, left = asyncio.run(scenario())

    assert [t.pins for t in sessions] == [("ssh-rsa AAAA",), ("ssh-rsa BBBB",)]
    assert running == {"leaf1"} and left == {}
    assert "leaf2" not in metrics.snapshots   # forgotten once NetBox no longer lists it


def test_unpinned_devices_are_not_polled():
    nb = example_netbox()   # its seeding runs its own event loop: build it first

    async def scenario():
        metrics = FabricCollector()
        collector = main.Collector(metrics, "u", "p", 5, 25,
                                   session_factory=lambda *_: (_ for _ in ()).throw(AssertionError("polled")))
        await collector.refresh(await main.active_devices(nb))
        return metrics

    metrics = asyncio.run(scenario())
    assert metrics.snapshots["leaf1"].ok is False
    assert "no pinned NETCONF host key" in metrics.snapshots["leaf1"].error


def test_connect_verifies_the_pinned_key_before_login(monkeypatch):
    seen = {}
    monkeypatch.setattr(main.manager, "connect", lambda **kwargs: seen.update(kwargs) or "session")
    target = asyncio.run(main.active_devices(pinned_lab_netbox()))["leaf1"]

    assert main.connect(target, "u", "p") == "session"
    # No hostkey_b64: it would negotiate only "ssh-rsa", which V300 refuses (rsa-sha2-* only).
    assert seen["hostkey_verify"] is True and "hostkey_b64" not in seen and seen["port"] == 830
    assert seen["unknown_host_cb"]("172.24.0.11", md5_fingerprint(PINNED)) is True
    assert seen["unknown_host_cb"]("172.24.0.11", "aa:bb") is False


def test_filters_split_counters_from_state_and_lldp():
    from collector.state import COUNTERS_FILTER, FILTER, STATE_FILTER

    assert "<mib-statistics>" in COUNTERS_FILTER and "lldp" not in COUNTERS_FILTER and "bandwidth" not in COUNTERS_FILTER
    assert "<bandwidth/>" in STATE_FILTER and "<index/>" in STATE_FILTER and "<index/>" not in COUNTERS_FILTER
    assert "<class>main-interface</class>" in COUNTERS_FILTER
    assert "<neighbors/>" in STATE_FILTER and "mib-statistics" not in STATE_FILTER and "<class/>" in STATE_FILTER
    assert "<mib-statistics>" in FILTER and "<neighbors/>" in FILTER


def test_counters_filter_can_leave_out_sub_interfaces():
    from collector.state import subtree

    assert "<class>main-interface</class>" in subtree(lldp=False, main_only=True)
    assert "<class/>" in subtree(lldp=False)


def test_measure_reads_board_core_and_memory_usage():
    """Shape of leaf1's huawei-cpu-memory reply."""
    from collector.measure import cpu_sample

    ns = "urn:huawei:yang:huawei-cpu-memory"
    cores = "".join(f"<board-cpu-core-info><slot-id>1</slot-id><cpu-id>0</cpu-id><core-id>{n}</core-id>"
                    f"<cpu-core-usage>{u}</cpu-core-usage></board-cpu-core-info>" for n, u in ((0, 43), (1, 0)))
    xml = (
        f'<data xmlns="urn:ietf:params:xml:ns:netconf:base:1.0"><cpu-memory xmlns="{ns}">'
        "<board-cpu-infos><board-cpu-info><slot-id>1</slot-id><system-cpu-usage>32</system-cpu-usage>"
        "</board-cpu-info></board-cpu-infos>"
        f"<board-cpu-core-infos>{cores}</board-cpu-core-infos>"
        "<board-memory-infos><board-memory-info><slot-id>1</slot-id><os-memory-usage>44</os-memory-usage>"
        "</board-memory-info></board-memory-infos></cpu-memory></data>"
    )
    assert cpu_sample(xml) == {"system (slot 1)": 32.0, "core 0": 43.0, "core 1": 0.0, "memory (slot 1)": 44.0}


def test_the_collector_takes_the_login_set_in_the_gui(tmp_path):
    """the orchestrator writes the GUI's collector login into the shared volume."""
    from collector.__main__ import shared_login

    assert shared_login(str(tmp_path)) is None                    # none set: the .env login is used
    (tmp_path / "collector.json").write_text('{"login": "reader", "password": "s3cret-pw"}')
    assert shared_login(str(tmp_path)) == ("reader", "s3cret-pw")
    (tmp_path / "collector.json").write_text('{"login": null, "password": null}')
    assert shared_login(str(tmp_path)) is None


def test_an_arista_switch_is_polled_over_gnmi_once_its_certificate_is_pinned():
    """Arista: no NETCONF; the pinned gNMI certificate makes it a gNMI target, none leaves it unpolled."""
    from tests.orchestrator.test_hostkeys import arista_netbox, rsa_key, self_signed

    nb = arista_netbox()
    found = asyncio.run(nb.find_one("dcim/devices", name="eos-leaf1"))
    asyncio.run(nb.update("dcim/devices", found["id"], {"custom_fields": {hostkeys.FIELD: {"22": [rsa_key()]}}}))
    assert asyncio.run(main.active_devices(nb))["eos-leaf1"] is None
    cert, _ = self_signed()
    asyncio.run(nb.update("dcim/devices", found["id"], {"custom_fields": {hostkeys.FIELD: {"22": [rsa_key()], "6030": [cert]}}}))
    target = asyncio.run(main.active_devices(nb))["eos-leaf1"]
    assert target.gnmi and target.pins == (cert,) and target.address == "172.24.5.11"


def test_gnmi_replies_fill_the_same_state_as_netconf():
    """vEOS's JSON_IETF replies: status, ifindex and counters of ports and port-channels, speeds, LLDP."""
    from collector import gnmi

    up = {"openconfig-interfaces:oper-status": "UP", "openconfig-interfaces:ifindex": 6,
          "openconfig-interfaces:counters": {"in-octets": "23784015", "out-octets": "19686550", "in-errors": "0",
                                             "out-errors": "0", "in-discards": "0", "out-discards": "2",
                                             "in-pkts": "307379"}}
    state = [("Ethernet6", up), ("Ethernet7", {"openconfig-interfaces:oper-status": "DOWN"}),
             ("Port-Channel1", {"openconfig-interfaces:oper-status": "UP", "openconfig-interfaces:ifindex": 1000001}),
             ("Loopback0", {"openconfig-interfaces:oper-status": "UP", "openconfig-interfaces:ifindex": 5000000})]
    speeds = [("Ethernet6", "openconfig-if-ethernet:SPEED_10GB"), ("Ethernet7", "openconfig-if-ethernet:SPEED_UNKNOWN"),
              ("Management1", "openconfig-if-ethernet:SPEED_1GB"), ("Ethernet8", "openconfig-if-ethernet:SPEED_100GB_2LANE")]
    lldp = [("Ethernet6", {"openconfig-lldp:neighbor": [{"id": "2", "state": {
        "chassis-id": "50:00:00:00:00:01", "port-description": "to eos-leaf1 Ethernet6", "port-id": "Ethernet1",
        "system-name": "eos-spine1"}}]})]
    got = gnmi.parse(state, speeds, lldp)
    assert got.oper_up == {"Ethernet6": True, "Ethernet7": False, "Port-Channel1": True, "Loopback0": True}
    assert got.ifindex == {"Ethernet6": 6, "Port-Channel1": 1000001}
    assert got.counters == {"Ethernet6": {"in_octets": 23784015, "out_octets": 19686550, "in_errors": 0,
                                          "out_errors": 0, "in_discards": 0, "out_discards": 2}}
    assert got.bandwidth == {"Ethernet6": 10**10, "Management1": 10**9, "Ethernet8": 10**11}
    assert got.neighbors == [Neighbor("Ethernet6", "eos-spine1", "Ethernet1", "50:00:00:00:00:01", "to eos-leaf1 Ethernet6")]



def test_gnmi_control_plane_and_hardware_fill_the_same_state_as_netconf():
    """vEOS-lab 4.33's replies (trimmed): BGP from OpenConfig, the rest from show commands' JSON, named as
    the Huawei side names them (the global table `_public_`, families, states in lower case)."""
    from collector import control, gnmi, protection

    peer = {"name": "default", "neighbor-address": "10.60.0.1"}
    bgp = [(peer, {"openconfig-network-instance:session-state": "ESTABLISHED", "openconfig-network-instance:peer-as": 65020,
                   "openconfig-network-instance:last-established": str(1000 * 10**9)}),
           ({**peer, "neighbor-address": "10.60.0.9"}, {"openconfig-network-instance:session-state": "ACTIVE",
                                                       "openconfig-network-instance:peer-as": 65020})]
    families = [(peer, {"openconfig-network-instance:active": False,
                        "openconfig-network-instance:afi-safi-name": "openconfig-bgp-types:IPV4_UNICAST",
                        "openconfig-network-instance:prefixes": {"installed": 0, "received": 0, "sent": 0}}),
                (peer, {"openconfig-network-instance:active": True, "openconfig-network-instance:enabled": True,
                        "openconfig-network-instance:afi-safi-name": "openconfig-bgp-types:L2VPN_EVPN",
                        "openconfig-network-instance:prefixes": {"installed": 8, "received": 8, "sent": 5}}),
                ({**peer, "neighbor-address": "10.60.0.9"}, {"openconfig-network-instance:enabled": True,
                 "openconfig-network-instance:afi-safi-name": "openconfig-bgp-types:L2VPN_EVPN"})]
    cli = {
        "ospf": {"vrfs": {"default": {"instList": {"1": {"ospfNeighborEntries": [
            {"adjacencyState": "full", "details": {"areaId": "0.0.0.0"}, "interfaceAddress": "10.61.0.25",
             "interfaceName": "Ethernet5", "routerId": "10.60.0.2"}]}}}}},
        "mlag": {"detail": {"mlagState": "primary"}, "negStatus": "connected", "peerLink": "Port-Channel10",
                 "peerLinkStatus": "up", "state": "active"},
        "mlag-ports": {"interfaces": {"1": {"localInterface": "Port-Channel1", "localInterfaceStatus": "up"}}},
        "vxlan": {"interfaces": {"Vxlan1": {"srcIpAddr": "10.60.1.1"}}},
        "vteps": {"interfaces": {"Vxlan1": {"vteps": ["10.60.1.2"]}}},
        "macs": {"vlanCounts": {"500": {"dynamic": 1, "multicast": 0, "unicast": 3}, "1": {"dynamic": 0, "multicast": 0, "unicast": 1}}},
        "vrfs": None,   # refused
    }
    routes = {"default": {"connected": 3, "static": 0, "aggregate": 0, "ospfCounts": {"ospfTotal": 21},
                          "bgpCounts": {"bgpTotal": 0}}, "web-500": {"connected": 1, "bgpCounts": {"bgpTotal": 1}}}
    got = gnmi.parse_control(bgp, families, cli, routes, now=1060)
    assert got.bgp == [control.BgpPeer("_public_", "10.60.0.1", "evpn", control.BGP_UP, "65020", 60, 8, 8, 5),
                       control.BgpPeer("_public_", "10.60.0.9", "evpn", "active", "65020", None, None, None, None)]
    assert got.ospf == [control.OspfNeighbor("_public_", "0.0.0.0", "Ethernet5", "10.60.0.2", "10.61.0.25", control.OSPF_UP)]
    assert got.routes[("_public_", "ospf")] == (21, 21) and got.routes[("web-500", "bgp")] == (1, 1)
    assert ("web-500", "ospf") not in got.routes
    assert got.dfs == {"role": "primary", "state": "active", "heartbeat": control.HEARTBEAT_OK, "causation": "connected"}
    assert got.peer_links == {"Port-Channel10": True} and got.mlag_ports == {"Port-Channel1": True}
    assert got.tunnels == [control.Tunnel("10.60.1.1", "10.60.1.2", "up")]
    assert got.macs == {"total": 4, "dynamic": 1, "static": 3}
    assert got.missing == {"vrfs"}

    lost = gnmi.parse_control([], [], {"mlag": {"negStatus": "disconnected", "state": "inactive"}}, {})
    assert lost.dfs["heartbeat"] != control.HEARTBEAT_OK
    assert gnmi.parse_control([], [], {"mlag": {"state": "disabled"}}, {}).dfs == {}   # no MLAG configured
    spine = gnmi.parse_control([], [], {"vxlan": None, "vteps": {"interfaces": {}}, "mlag": {"state": "disabled"}}, {})
    assert spine.tunnels == [] and spine.missing == set()   # a spine has no Vxlan1: nothing refused
    # BPDU guard shut an MLAG Port-Channel (vEOS-lab 4.33 reply); its member's own cause is not protection's
    shut = {"interfaceStatuses": {"Ethernet1": {"status": "errdisabled", "causes": ["port-channel-shutdown"]},
                                  "Port-Channel1": {"status": "errdisabled", "causes": ["bpduguard"]}}}
    assert gnmi.parse_control([], [], {"errdisabled": shut}, {}).protection == {
        "Port-Channel1": [protection.Trip("bpdu-protection", "error-down")]}
    assert gnmi.parse_control([], [], {"errdisabled": {"interfaceStatuses": {}}}, {}).protection == {}

    hw = gnmi.parse_hardware("environment", {"modelName": "vEOS-lab", "version": "4.33.1.1F"},
                             {"openconfig-system:physical": "6149222400", "openconfig-system:used": "1853779968"},
                             [({"index": "0"}, {"openconfig-system:idle": {"instant": 91}}),
                              ({"index": "ALL"}, {"openconfig-system:idle": {"instant": 93}})])
    assert hw.system == ("vEOS-lab", "4.33.1.1F", "") and hw.cpu == {"1": (7.0, None)}
    assert hw.memory == {"1": (30.1, None)} and hw.missing == {"fans-power", "temperature"}
    assert gnmi.parse_hardware("optics", None, None, []).missing == {"optics"}

def test_gnmi_trusts_a_certificate_only_on_a_pinned_key_and_reports_its_expiry():
    """The switch's live certificate is checked before any connection; renewed on the same key it
    is trusted, with its expiry exported (FabricGnmiCertificateExpiring), forgotten with the switch."""
    import pytest
    from cryptography.hazmat.primitives.asymmetric import rsa

    from collector import gnmi
    from tests.orchestrator.test_hostkeys import self_signed

    key = rsa.generate_private_key(public_exponent=65537, key_size=2048)
    pinned, _ = self_signed(key=key, days=30)
    renewed, cert = self_signed(key=key, days=3650)
    other, _ = self_signed()
    target = main.Target("172.24.5.11", (pinned,), gnmi=True)
    seen = []
    fetch = lambda live: (lambda host, port: hostkeys.Offer([live]))
    with pytest.raises(hostkeys.HostKeyError, match="not the pinned one"):
        gnmi.GnmiSession(target, "u", "p", fetch=fetch(other))._stub()
    session = gnmi.GnmiSession(target, "u", "p", fetch=fetch(renewed), on_certificate=seen.append)
    session._stub()   # the channel opens lazily: nothing is sent here
    session.drop()
    assert seen == [cert.not_valid_after_utc.timestamp()]

    metrics = FabricCollector()
    metrics.record_certificate("eos-leaf1", 2e9)
    assert 'fabric_gnmi_certificate_expiry_timestamp_seconds{device="eos-leaf1"} 2e+09' in exposition(metrics)
    metrics.forget_others(set())
    assert "eos-leaf1" not in exposition(metrics)
