"""Import an existing Arista fabric: configs as our EOS generators make them import to a fabric
that reproduces them exactly (the preview's patches are empty)."""

from pathlib import Path

import pytest

from orchestrator import import_eos, ssh_read
from orchestrator.import_preview import preview

VERSION = "Arista vEOS-lab\nHardware version: \n\nSoftware image version: 4.33.1.1F\nArchitecture: x86_64\n"
BORDERS = {"eos-border1": "border-leaf", "eos-border2": "border-leaf"}


def generated(prepare=None, change=None) -> dict:
    from tests.generators.harness import devices_from_fabric, render

    root = Path(__file__).resolve().parents[2]
    devices = sorted(devices_from_fabric(root / "seed" / "fabrics" / "example-eos.yaml", prepare=prepare),
                     key=lambda d: d.hostname)
    switches = {}
    for i, device in enumerate(devices):
        config = render(device)
        switches[f"192.0.2.{10 + i}/24"] = {"config": change(device.hostname, config) if change else config,
                                            "version": VERSION, "lldp": ""}
    return switches


def round_trip(switches: dict, **choices) -> dict:
    result = preview({"name": "example-eos", "switches": switches, "roles": BORDERS,
                      "pools": {"gateways": "10.160.0.0/16"}, **choices})
    assert "error" not in result, result.get("error")
    assert result["plan"]["misfits"] == {}
    assert {n: p for n, p in result["patches"].items() if p} == {}
    return result["plan"]


def test_eos_small_forms():
    assert import_eos.vlan_list("500-501,600") == (500, 501, 600)
    assert import_eos.model_of(VERSION) == "vEOS-lab" and import_eos.software_of(VERSION) == "4.33.1.1F"
    lldp = ("Last table change time   : 0:01:02 ago\n\n"
            "Port          Neighbor Device ID       Neighbor Port ID    TTL\n"
            "---------- ------------------------ ---------------------- ---\n"
            "Et5           spine2                   Ethernet1           120\n"
            "Ma1           oob-switch.example.com   Gi0/7               120\n")
    assert import_eos.parse_lldp(lldp) == [("Ethernet5", "Ethernet1", "spine2"),
                                           ("Management1", "Gi0/7", "oob-switch.example.com")]


def test_the_example_fabric_round_trip():
    # nothing routed: no switch shows the gateway MAC, so the operator gives it
    plan = round_trip(generated(), gateway_mac="0200-0000-0160")
    assert plan["vendor"] == "arista" and plan["asn"] == 65020 and plan["bypass_vlan"] == 4093
    assert plan["gateway_mac"] is None and plan["overrides"] == {}
    assert [p["devices"] for p in plan["pairs"]] == [["eos-border1", "eos-border2"], ["eos-leaf1", "eos-leaf2"],
                                                     ["eos-leaf3", "eos-leaf4"]]
    assert plan["pairs"][1]["peer_link"] == "Port-Channel10"
    assert len(plan["links"]) == 12 and {l["found_by"] for l in plan["links"]} == {"subnet"}


def test_routed_and_peered_segments_round_trip():
    from tests.generators.test_golden import eos_routing

    plan = round_trip(generated(eos_routing))
    assert [(s["vni"], s["bd_id"], s["name"], s["gateway"], s["peers"]) for s in plan["segments"]] == [
        (10500, 500, "web", "10.160.0.1/24", [10501]), (10501, 501, "db", "10.160.1.1/24", [10500]),
        (10600, 600, "app", None, [])]
    assert sorted((a["device"], a["port"], a["vni"], a["vid"]) for a in plan["attachments"]) == [
        ("eos-leaf1", "Ethernet2", 10600, None), ("eos-leaf1", "Port-Channel1", 10500, 500),
        ("eos-leaf1", "Port-Channel1", 10501, 501), ("eos-leaf2", "Port-Channel1", 10500, 500),
        ("eos-leaf2", "Port-Channel1", 10501, 501), ("eos-leaf3", "Ethernet2", 10500, 500)]


def test_services_round_trip_with_the_pairs_peering_vlans_as_found():
    """A firewall on one border's port, an ISP on the border pair's MLAG trunk; the per-VRF peering
    VLANs are kept as the switches number them, not renumbered."""
    from tests.generators.test_golden import eos_services

    def swapped(name, config):   # the pairs number their VRF peerings the other way round
        return config.replace("4091", "40XX").replace("4090", "4091").replace("40XX", "4090")

    for change in (None, swapped):
        plan = round_trip(generated(eos_services, change))
    assert plan["services"] == [
        {"name": "FW", "devices": ["eos-border1"], "port": "Ethernet1", "vlan": 3000, "address": "10.255.0.1/29",
         "next_hop": "10.255.0.6", "asn": 65100, "kind": "firewall"},
        {"name": "ISP", "devices": ["eos-border1", "eos-border2"], "port": "Port-Channel2", "vlan": 3001,
         "address": "10.255.1.3/29", "next_hop": "10.255.1.6", "asn": None, "kind": "isp"}]
    web = next(s for s in plan["segments"] if s["name"] == "web")
    assert web["firewall"] == "FW" and web["peers"] == [10501]


def test_a_pairs_routing_intent_round_trip():
    """Routing objects both switches of a pair have alike become the pair's intent."""
    from orchestrator.routing_intent import DeviceRouting, RoutingStore
    from tests.generators.test_golden import eos_services

    async def pair_routing(nb):
        await eos_services(nb)
        await RoutingStore(nb).set_device("example-eos", "eos-border1+eos-border2", DeviceRouting.model_validate({
            "prefix_lists": {"OWN": [{"index": 10, "action": "permit", "prefix": "198.51.100.0/24", "le": 25}]},
            "route_policies": {"OUT": [{"node": 10, "action": "permit", "match_ip_prefix": "OWN"},
                                       {"node": 20, "action": "deny"}]},
            "static_routes": [{"vpn": "ISP", "prefix": "198.51.100.0/24", "next_hop": "NULL0"}],
            "bgp_peers": [{"vpn": "ISP", "address": "10.255.1.6", "asn": 64600, "export_policy": "OUT"}]}))

    round_trip(generated(pair_routing))


def test_a_description_that_differs_is_kept():
    def described(name, config):
        return config.replace("description to eos-spine1 Ethernet1", "description uplink A", 1) \
            if name == "eos-leaf1" else config

    plan = round_trip(generated(change=described), gateway_mac="0200-0000-0160")
    assert plan["overrides"] == {"devices": {"eos-leaf1": {"descriptions": {"Ethernet6": "uplink A"}}}}


def test_a_switch_of_another_vendor_is_refused():
    switches = generated()
    first = next(iter(switches))
    switches[first] = {**switches[first], "version": "HUAWEI CE6881H-48S6CQ uptime is 1 day\n"}
    assert "different vendors" in preview({"name": "x", "switches": switches})["error"]


class EosChannel:
    """An EOS shell: `name>` prompt, the command echoed."""

    def __init__(self):
        self.pending = ["Last login: today\r\nleaf9>"]
        self.sent = []

    def recv_ready(self):
        return bool(self.pending)

    def recv(self, size):
        return self.pending.pop(0).encode()

    def exit_status_ready(self):
        return False

    def send(self, text):
        self.sent.append(text)
        command = text.rstrip("\n")
        self.pending.append(f"{command}\r\nout of {command}\r\nleaf9>")


def _fake_ssh(monkeypatch, channel):
    import paramiko

    class Transport:
        def __init__(self, sock):
            pass

        def start_client(self, timeout):
            pass

        def get_remote_server_key(self):
            return type("K", (), {"get_name": lambda s: "ssh-rsa", "get_base64": lambda s: "QUFB"})()

        def auth_password(self, *_):
            pass

        def open_session(self, timeout):
            return type("C", (), {"get_pty": lambda s, **k: None, "invoke_shell": lambda s: None})()

        def close(self):
            pass

    monkeypatch.setattr(ssh_read.socket, "create_connection", lambda *a, **k: None)
    monkeypatch.setattr(paramiko, "Transport", Transport)
    shell = ssh_read.Shell(channel, 5)
    monkeypatch.setattr(ssh_read, "Shell", lambda *_: shell)


def test_detection_sends_nothing_to_a_huawei_switch(monkeypatch):
    from orchestrator import switch_inventory as si

    channel = EosChannel()
    channel.pending = ["Info: welcome\r\n<leaf9>"]
    _fake_ssh(monkeypatch, channel)
    with pytest.raises(si.SegmentError, match="NETCONF"):
        si.read_ssh_at("192.0.2.1", ["ssh-rsa QUFB"], "x", "y")
    assert channel.sent == []   # the VRP prompt seen: not even screen-length


def test_an_eos_switch_is_sent_eos_commands(monkeypatch):
    import paramiko

    channel = EosChannel()

    class Transport:
        def __init__(self, sock):
            pass

        def start_client(self, timeout):
            pass

        def get_remote_server_key(self):
            return type("K", (), {"get_name": lambda s: "ssh-rsa", "get_base64": lambda s: "QUFB"})()

        def auth_password(self, *_):
            pass

        def open_session(self, timeout):
            return type("C", (), {"get_pty": lambda s, **k: None, "invoke_shell": lambda s: None})()

        def close(self):
            pass

    monkeypatch.setattr(ssh_read.socket, "create_connection", lambda *a, **k: None)
    monkeypatch.setattr(paramiko, "Transport", Transport)
    shell = ssh_read.Shell(channel, 5)
    monkeypatch.setattr(ssh_read, "Shell", lambda *_: shell)
    sysname, outputs = ssh_read.read("192.0.2.1", ["ssh-rsa QUFB"], "x", "y",
                                     ["display version", "display current-configuration"])
    assert sysname == "leaf9" and outputs == ["out of show version\n", "out of show running-config\n"]
    assert channel.sent == ["enable\n", "terminal length 0\n", "show version\n", "show running-config\n"]
    with pytest.raises(ValueError):
        shell.run("configure")
