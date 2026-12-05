"""Arista switches over gNMI: interface state, counters, speed and LLDP neighbours (OpenConfig), and
the control plane and hardware the Huawei switches give over NETCONF (control.py, hardware.py).

Read-only by design: only gNMI Get. The switch's gNMI certificate is pinned by its public key
(orchestrator/hostkeys.py): at each connection the certificate it presents must carry a pinned key,
and the TLS connection then trusts exactly that certificate, so a switch presenting any other key is
refused before the login is sent, and one whose certificate was renewed on the same key is not. One channel per switch, kept open; the login of the moment is sent with
each request (the GUI's settings may change it).
"""

import json
import re
import time

from collector import control, hardware, protection
from collector.state import DeviceState, Neighbor, has_bandwidth
from orchestrator import hostkeys

# Counter name (Prometheus, without _total) -> openconfig-interfaces state/counters leaf.
COUNTERS = {
    "in_octets": "in-octets",
    "out_octets": "out-octets",
    "in_errors": "in-errors",
    "out_errors": "out-errors",
    "in_discards": "in-discards",
    "out_discards": "out-discards",
}
STATE = ("interfaces", "interface", "state")                            # status, counters, ifindex: 0.24 s on vEOS
SPEED = ("interfaces", "interface", "ethernet", "state", "port-speed")  # 0.2 s
LLDP = ("lldp", "interfaces", "interface", "neighbors")                 # 0.1 s
UNITS = {"MB": 10**6, "GB": 10**9}

# Control plane (vEOS-lab 4.33, each read 0.04-0.8 s). BGP is OpenConfig; OSPF neighbours (no
# OpenConfig path on EOS), MLAG, VTEPs, route and MAC counts are show commands through gNMI's `cli`
# origin, which returns the command's JSON (read-only: Get, never Set).
BGP_STATE = ("network-instances", "network-instance", "protocols", "protocol", "bgp", "neighbors", "neighbor", "state")
BGP_FAMILIES = (*BGP_STATE[:-1], "afi-safis", "afi-safi", "state")
FAMILIES = {"IPV4_UNICAST": "ipv4uni", "IPV6_UNICAST": "ipv6uni", "L2VPN_EVPN": "evpn"}   # Huawei's names
CONTROL_COMMANDS = {"ospf": "show ip ospf neighbor vrf all", "mlag": "show mlag detail",
                    "mlag-ports": "show mlag interfaces", "vxlan": "show interfaces Vxlan1", "vteps": "show vxlan vtep",
                    "macs": "show mac address-table count", "vrfs": "show vrf",
                    "errdisabled": "show interfaces status errdisabled"}
# Ports protection shut (Huawei's cause names). `bpduguard` seen on vEOS-lab 4.33 (a Port-Channel,
# its members then read `port-channel-shutdown`); `loopprotectguard` is EOS's errdisable cause for
# loop protection (its recovery list), a loop not provoked. EOS shows no time left before reopening.
ERRDISABLE_CAUSES = {"bpduguard": "bpdu-protection", "loopprotectguard": "loopback-detect"}
ROUTE_PROTOCOLS = {"connected": "connected", "static": "static", "ospf": "ospfCounts.ospfTotal",
                   "bgp": "bgpCounts.bgpTotal", "aggregate": "aggregate"}
VRF_NAME = re.compile(r"[A-Za-z0-9._-]{1,100}")   # a VRF name read from the switch goes into a command: nothing else
GLOBAL = "_public_"   # the global table, by its Huawei name (the GUI and checks use it)


def _strip(key: str) -> str:
    """JSON_IETF names a leaf with its module ("openconfig-interfaces:oper-status")."""
    return key.split(":", 1)[-1]


def _plain(value):
    if isinstance(value, dict):
        return {_strip(k): _plain(v) for k, v in value.items()}
    if isinstance(value, list):
        return [_plain(v) for v in value]
    return value


def speed_bps(value: str) -> int | None:
    """"openconfig-if-ethernet:SPEED_10GB" -> 10_000_000_000; SPEED_UNKNOWN -> None."""
    found = re.fullmatch(r"SPEED_(\d+)(MB|GB)(_\d+LANE)?", _strip(value))
    return int(found[1]) * UNITS[found[2]] if found else None


def parse(state: list[tuple[str, object]], speeds: list[tuple[str, object]] = (),
          lldp: list[tuple[str, object]] = ()) -> DeviceState:
    """Each list: (interface name, the update's value: decoded JSON_IETF or a plain string)."""
    result = DeviceState()
    for name, value in state:
        value = _plain(value)
        if status := value.get("oper-status"):
            result.oper_up[name] = status == "UP"
        index = value.get("ifindex")
        if isinstance(index, int) and has_bandwidth(name):
            result.ifindex[name] = index
        counters = {counter: int(v) for counter, leaf in COUNTERS.items()
                    if str(v := (value.get("counters") or {}).get(leaf, "")).isdigit()}
        if counters:
            result.counters[name] = counters
    for name, value in speeds:
        if isinstance(value, str) and (bps := speed_bps(value)) is not None and has_bandwidth(name):
            result.bandwidth[name] = bps
    for name, value in lldp:
        for neighbor in _plain(value).get("neighbor", []):
            st = neighbor.get("state", {})
            result.neighbors.append(Neighbor(interface=name, system_name=st.get("system-name", ""),
                                             port_id=st.get("port-id", ""), chassis_id=st.get("chassis-id", ""),
                                             port_description=st.get("port-description", "")))
    return result



def _instance(name: str) -> str:
    return GLOBAL if name == "default" else name


def parse_control(bgp: list[tuple[dict, object]], families: list[tuple[dict, object]], cli: dict[str, dict | None],
                  routes: dict[str, dict], now: float | None = None) -> control.ControlState:
    """`bgp`/`families`: (path keys, JSON_IETF value) of the two BGP reads; `cli`: command name -> its JSON
    (None: refused); `routes`: VRF -> `show ip route vrf <v> summary`."""
    now = time.time() if now is None else now
    state = control.ControlState(missing={name for name, reply in cli.items() if reply is None})
    for name, port in ((cli.get("errdisabled") or {}).get("interfaceStatuses") or {}).items():
        trips = [protection.Trip(ERRDISABLE_CAUSES[c], "error-down") for c in port.get("causes") or []
                 if c in ERRDISABLE_CAUSES]
        if trips:
            state.protection[name] = trips
    peers = {}
    for keys, value in bgp:
        value = _plain(value)
        established = value.get("session-state") == "ESTABLISHED"
        since = int(value.get("last-established") or 0) / 1e9
        peers[(keys.get("name"), keys.get("neighbor-address"))] = (
            value.get("session-state", "").lower(), str(value.get("peer-as", "")),
            int(now - since) if established and since else None)
    for keys, value in families:
        value = _plain(value)
        family = _strip(value.get("afi-safi-name", ""))
        peer = peers.get((keys.get("name"), keys.get("neighbor-address")))
        if not value.get("enabled") or peer is None:   # a family the peer does not carry
            continue
        prefixes = value.get("prefixes") or {}
        state.bgp.append(control.BgpPeer(
            instance=_instance(keys.get("name", "")), address=keys.get("neighbor-address", ""),
            family=FAMILIES.get(family, family.lower()), state=peer[0], remote_as=peer[1], seconds=peer[2],
            received=prefixes.get("received"), active=prefixes.get("installed"), advertised=prefixes.get("sent")))
    for vrf, data in ((cli.get("ospf") or {}).get("vrfs") or {}).items():
        for instance in (data.get("instList") or {}).values():
            for n in instance.get("ospfNeighborEntries") or []:
                state.ospf.append(control.OspfNeighbor(
                    instance=_instance(vrf), area=(n.get("details") or {}).get("areaId", ""),
                    interface=n.get("interfaceName", ""), router_id=n.get("routerId", ""),
                    address=n.get("interfaceAddress", ""), state=n.get("adjacencyState", "").lower()))
    for vrf, summary in routes.items():
        for protocol, key in ROUTE_PROTOCOLS.items():
            value = summary
            for part in key.split("."):
                value = (value or {}).get(part) if isinstance(value, dict) else None
            if isinstance(value, int):
                state.routes[(_instance(vrf), protocol)] = (value, value)   # EOS counts the routes in use
    mlag = cli.get("mlag") or {}
    if mlag.get("state") not in (None, "disabled"):
        connected = mlag.get("negStatus") == "connected"
        state.dfs = {"role": (mlag.get("detail") or {}).get("mlagState", ""), "state": mlag.get("state", ""),
                     "heartbeat": control.HEARTBEAT_OK if connected else "lost", "causation": mlag.get("negStatus", "")}
        if mlag.get("peerLink"):
            state.peer_links[mlag["peerLink"]] = mlag.get("peerLinkStatus") == "up"
        for port in ((cli.get("mlag-ports") or {}).get("interfaces") or {}).values():
            state.mlag_ports[port.get("localInterface", "")] = port.get("localInterfaceStatus") == "up"
    if cli.get("vteps") is not None and not ((cli["vteps"].get("interfaces") or {}).get("Vxlan1")):
        state.missing.discard("vxlan")   # no VTEP here (a spine): EOS refuses to show an interface it lacks
    source = (((cli.get("vxlan") or {}).get("interfaces") or {}).get("Vxlan1") or {}).get("srcIpAddr", "")
    for vtep in (((cli.get("vteps") or {}).get("interfaces") or {}).get("Vxlan1") or {}).get("vteps") or []:
        state.tunnels.append(control.Tunnel(source, vtep, "up"))   # EOS lists the VTEPs it has a tunnel to
    counts = ((cli.get("macs") or {}).get("vlanCounts") or {}).values()
    if cli.get("macs") is not None:
        total = sum(c.get("unicast", 0) + c.get("multicast", 0) for c in counts)
        dynamic = sum(c.get("dynamic", 0) for c in counts)
        state.macs = {"total": total, "dynamic": dynamic, "static": total - dynamic}
    return state


def parse_hardware(group: str, version: dict | None, memory: dict | None, cpus: list[tuple[dict, object]]) -> hardware.HardwareState:
    """The environment group: model and release (`show version`), CPU and memory (OpenConfig system)."""
    # shortcut: no fans, power, temperatures or optics from Arista (vEOS has none to read the forms from);
    # reported as refused queries until a hardware Arista switch is read.
    if group != "environment":
        return hardware.HardwareState(missing=set(hardware.GROUPS[group]))
    state = hardware.HardwareState(missing={"fans-power", "temperature"})
    if version:
        state.system = (version.get("modelName", ""), version.get("version", ""), "")
    for keys, value in cpus:
        if keys.get("index") == "ALL" and isinstance(idle := (_plain(value).get("idle") or {}).get("instant"), int):
            state.cpu["1"] = (float(100 - idle), None)
    memory = _plain(memory or {})
    if (physical := int(memory.get("physical") or 0)) and memory.get("used") is not None:
        state.memory["1"] = (round(100 * int(memory["used"]) / physical, 1), None)
    if version is None:
        state.missing.add("system")
    return state

class GnmiSession:
    """One switch's gNMI channel, opened on first use and after a failure: the collector's Session for Arista."""

    def __init__(self, target, login: str, password: str, timeout: float = 20, logins=lambda: None,
                 on_certificate=lambda not_after: None, fetch=None):
        """`logins`: the GUI's login of the moment, or None (collector.__main__.shared_login);
        `on_certificate(not_after)`: told the presented certificate's expiry at each connection."""
        self.target, self.login, self.password, self.timeout, self.logins = target, login, password, timeout, logins
        self.on_certificate, self.fetch = on_certificate, fetch or hostkeys.fetch_certificate
        self.stub = self.channel = None
        self.opened = 0

    def _stub(self):
        import grpc
        from pygnmi.spec.v080 import gnmi_pb2_grpc

        if self.stub is None:
            (live,) = self.fetch(self.target.address, hostkeys.GNMI_PORT).keys
            if hostkeys.identity(live) not in {hostkeys.identity(p) for p in self.target.pins}:
                raise hostkeys.HostKeyError("the gNMI certificate's key is not the pinned one")
            cert = hostkeys.certificate(live)
            self.on_certificate(cert.not_valid_after_utc.timestamp())
            names = [a.value for a in cert.subject if a.oid.dotted_string == "2.5.4.3"]   # common name
            credentials = grpc.ssl_channel_credentials(root_certificates=hostkeys.certificate_pem(live))
            # That certificate is the only root trusted (another one in the handshake is refused);
            # its own name is the one it must carry.
            options = [("grpc.ssl_target_name_override", names[0])] if names else []
            self.channel = grpc.secure_channel(f"{self.target.address}:{hostkeys.GNMI_PORT}", credentials, options=options)
            self.stub = gnmi_pb2_grpc.gNMIStub(self.channel)
            self.opened += 1
        return self.stub

    def _updates(self, elems: tuple[str, ...], origin: str = "") -> list[tuple[dict, object]]:
        """(the update path's keys, the outermost one winning a shared name: a network instance's `name` over
        its protocol's; its decoded value) of one Get."""
        from pygnmi.spec.v080 import gnmi_pb2

        self.login, self.password = self.logins() or (self.login, self.password)
        path = gnmi_pb2.Path(origin=origin, elem=[gnmi_pb2.PathElem(name=e) for e in elems])
        reply = self._stub().Get(gnmi_pb2.GetRequest(path=[path], encoding=gnmi_pb2.JSON if origin else gnmi_pb2.JSON_IETF),
                                 metadata=[("username", self.login), ("password", self.password)], timeout=self.timeout)
        found = []
        for notification in reply.notification:
            for update in notification.update:
                keys: dict[str, str] = {}
                for e in update.path.elem:
                    for k, v in e.key.items():
                        keys.setdefault(k, v)
                kind = update.val.WhichOneof("value")
                value = getattr(update.val, kind) if kind else None
                found.append((keys, json.loads(value) if kind in ("json_ietf_val", "json_val") else value))
        return found

    def _get(self, elems: tuple[str, ...]) -> list[tuple[str, object]]:
        """(interface name, value) of the updates of one interface Get."""
        return [(keys["name"], value) for keys, value in self._updates(elems) if "name" in keys]

    def _cli(self, command: str) -> dict | None:
        """A show command's JSON, or None when the switch refuses it."""
        import grpc

        try:
            updates = self._updates((command,), origin="cli")
        except grpc.RpcError as exc:
            if exc.code() != grpc.StatusCode.INVALID_ARGUMENT:   # only "this switch has no such command"
                raise
            return None
        return updates[0][1] if updates and isinstance(updates[0][1], dict) else {}

    def get_control(self) -> control.ControlState:
        cli = {name: self._cli(command) for name, command in CONTROL_COMMANDS.items()}
        vrfs = ["default", *sorted(name for name, vrf in ((cli.get("vrfs") or {}).get("vrfs") or {}).items()
                                   if name != "default" and VRF_NAME.fullmatch(name)
                                   and ((vrf.get("protocols") or {}).get("ipv4") or {}).get("routingState") == "up")]
        routes = {vrf: summary for vrf in vrfs if (summary := self._cli(f"show ip route vrf {vrf} summary")) is not None}
        return parse_control(self._updates(BGP_STATE), self._updates(BGP_FAMILIES), cli, routes)

    def get_hardware(self, group: str) -> hardware.HardwareState:
        if group != "environment":
            return parse_hardware(group, None, None, [])
        memory = self._updates(("system", "memory", "state"))
        return parse_hardware(group, self._cli("show version"), memory[0][1] if memory else None,
                              self._updates(("system", "cpus", "cpu", "state")))

    def get(self, filter_xml: str) -> DeviceState:
        """A full poll (the state filter) adds speed and LLDP to the interfaces' state and counters."""
        from collector.state import STATE_FILTER

        if filter_xml != STATE_FILTER:
            return parse(self._get(STATE))
        return parse(self._get(STATE), self._get(SPEED), self._get(LLDP))

    def drop(self) -> None:
        channel, self.channel, self.stub = self.channel, None, None
        if channel is not None:
            channel.close()
