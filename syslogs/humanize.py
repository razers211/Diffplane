"""A VRP syslog message in plain words, for the Logs tab and the NOC.

Done when read, not when stored, so the 90 days already kept read the same way. Every VRP message
has one shape: `CID=0x...;<sentence>. (Key=Value, Key=Value, ...)`, so any message gets its sentence
and its values split apart; the common types also get a sentence of their own
(SUMMARIES). The raw message stays in the answer for whoever wants it.
"""

import re

from syslogs.parse import VRP_TAG

# VRP's module names (the first word of the tag) that have a plain name; others are shown as they come.
MODULES = {
    "IFNET": "Interfaces", "DEVM": "Hardware", "MSTP": "Spanning tree", "LACP": "Link aggregation",
    "RM": "Routing table", "INFO": "Logging", "SSHS": "SSH", "BGP": "BGP", "OSPF": "OSPF", "BFD": "BFD",
    "ARP": "ARP", "VRRP": "VRRP", "NTP": "NTP", "SNMP": "SNMP", "AAA": "Login", "SHELL": "Login",
    "CFG": "Configuration", "MLAG": "M-LAG", "DFS": "M-LAG", "EVPN": "EVPN", "NVO3": "VXLAN", "VXLAN": "VXLAN",
    "TRUNK": "Link aggregation", "L3VPN": "VPN instances", "CONFIGURATION": "Configuration", "LLDP": "Neighbours (LLDP)",
}
# Leading identifiers before the sentence: CID=0x...-alarmID=...-clearType=...; or Service=...;
PREFIX = re.compile(r"^(?:(?:CID|OID|alarmID|clearType|Service)=[^;]*;)+\s*")
PARAMS = re.compile(r"^(?P<sentence>.*?)\s*\((?P<params>[^()]*(?:\([^()]*\)[^()]*)*)\)\s*$", re.S)
KEY = re.compile(r",\s*(?=[A-Za-z][A-Za-z0-9 ]*=)")
# Values nobody reading the log needs: internal indexes and placeholders.
NOISE = {"IfIndex", "EntPhysicalIndex", "EntityTrapFaultID", "IndirectID", "PortID", "PwName", "RootPwName", "Tag", "EventID"}


def _params(text: str) -> dict[str, str]:
    values = {}
    for part in KEY.split(text):
        key, sep, value = part.partition("=")
        if sep:
            values[key.strip()] = value.strip().strip("[]")
    return values


def _summary(brief: str, v: dict[str, str], text: str) -> str | None:
    """A sentence for the common message types; None for the rest (VRP's own sentence then)."""
    name, _, state = brief.rpartition("_") if brief.endswith(("_active", "_clear")) else (brief, "", "")
    port = v.get("ifName") or v.get("IfName") or v.get("PortName") or v.get("EntPhysicalName") or "a port"
    if name == "linkDown":
        return f"{port} is up again" if state == "clear" else f"{port} went down" + (f": {v['Reason']}" if v.get("Reason") else "")
    if name == "hwLocalFaultAlarm":
        return f"Local fault alarm on {port} cleared" if state == "clear" else f"Local fault alarm on {port}"
    if name == "hwOpticalRemove":
        return f"Optical module back in {port}" if state == "clear" else f"Optical module removed from {port}"
    if name in ("hwICLogFileAging", "IM_LOGFILE_AGING_DELETE", "IM_SECURITY_LOGFILE_AGING_DELETE"):
        return f"Routine: an old log file was deleted to free flash ({v.get('LogFileName', '').rsplit('/', 1)[-1]})"
    if name in ("RM_ADD_DEFAULTRT", "RM_DELETE_DEFAULTRT"):
        where = v.get("InstanceID") or "the global table"
        how = " ".join(x for x in ((v.get("SubProtocolID") or v.get("ProtocolID") or "").lower(), "via", v.get("Nexthop")) if x)
        return f"Default route {how} " + ("added to " if "ADD" in name else "removed from ") + where
    if name.startswith("MSTPLOG_PROPORT_STATE_"):
        return f"Spanning tree set {port} to {name.rsplit('_', 1)[1].lower()}"
    if name == "MSTPLOG_PROROOT_CHANGED":
        return f"Spanning tree root bridge changed from {v.get('PreviousRootBridgeID', '?')} to {v.get('NewRootBridgeID', '?')}"
    if name == "MSTPLOG_NEW_ROOT":
        return "This switch became the spanning tree root bridge"
    if name == "RECEIVE_MSTITC":
        found = re.search(r"port name is (\S+?),", text)
        return f"Spanning tree topology change received on {found.group(1) if found else 'a port'}"
    if name == "LACP_STATE_DOWN":
        return f"{port} stopped working in {v.get('TrunkName', 'its Eth-Trunk')} (LACP down)"
    return None


def humanize(tag: str, message: str) -> dict:
    """{"tag", "module", "summary", "details" [[key, value], ...], "state" "raised" | "cleared" | ""}."""
    if not tag:   # rows stored before the tag pattern took alarm names (lowercase, e.g. linkDown_clear)
        found = VRP_TAG.match(message)
        if found:
            tag, message = found.group("tag"), found.group("msg")
    module, _, brief = tag.partition("/")
    brief = brief.partition("/")[2]
    text = PREFIX.sub("", message).strip()
    found = PARAMS.match(text)
    sentence, values = (found.group("sentence"), _params(found.group("params"))) if found else (text, {})
    details = [[k, v] for k, v in values.items() if k not in NOISE and v not in ("", "-")]
    state = "cleared" if brief.endswith("_clear") else "raised" if brief.endswith("_active") else ""
    return {"tag": tag, "module": MODULES.get(module, module), "summary": _summary(brief, values, text) or sentence.rstrip(". "),
            "details": details, "state": state}
