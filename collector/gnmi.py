"""Arista switches over gNMI (OpenConfig): interface state, counters, speed and LLDP neighbours.

Read-only by design: only gNMI Get. The switch's gNMI certificate is pinned by its public key
(orchestrator/hostkeys.py): at each connection the certificate it presents must carry a pinned key,
and the TLS connection then trusts exactly that certificate, so a switch presenting any other key is
refused before the login is sent, and one whose certificate was renewed on the same key is not. One channel per switch, kept open; the login of the moment is sent with
each request (the GUI's settings may change it).
"""

import json
import re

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

    def _get(self, elems: tuple[str, ...]) -> list[tuple[str, object]]:
        from pygnmi.spec.v080 import gnmi_pb2

        self.login, self.password = self.logins() or (self.login, self.password)
        path = gnmi_pb2.Path(elem=[gnmi_pb2.PathElem(name=e) for e in elems])
        reply = self._stub().Get(gnmi_pb2.GetRequest(path=[path], encoding=gnmi_pb2.JSON_IETF),
                                 metadata=[("username", self.login), ("password", self.password)], timeout=self.timeout)
        found = []
        for notification in reply.notification:
            for update in notification.update:
                name = next((e.key["name"] for e in update.path.elem if e.name == "interface" and "name" in e.key), None)
                if name is None:
                    continue
                kind = update.val.WhichOneof("value")
                value = getattr(update.val, kind) if kind else None
                found.append((name, json.loads(value) if kind in ("json_ietf_val", "json_val") else value))
        return found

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
