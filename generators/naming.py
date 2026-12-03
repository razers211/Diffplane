"""Interface names per switch vendor.

NetBox keeps each switch's own names, so code that creates a name asks for the vendor's form,
and code that reads one recognises every vendor's (the forms never collide). Vendors are
Annet's names (`device.hw.vendor`): "huawei" or "arista".

Huawei VRP: verified on the lab switch. Arista EOS: from Arista's documentation, unverified
until the EVE-NG lab (ROADMAP.md, Second vendor).
"""

import re

HUAWEI, ARISTA = "huawei", "arista"
VENDORS = (HUAWEI, ARISTA)

_LOOPBACK = {HUAWEI: "LoopBack", ARISTA: "Loopback"}
_SVI = {HUAWEI: "Vlanif", ARISTA: "Vlan"}   # a routed VLAN interface (the M-LAG bypass, services)
_TRUNK = {HUAWEI: "Eth-Trunk", ARISTA: "Port-Channel"}
_TRUNK_RE = re.compile(r"(?:Eth-Trunk|Port-Channel)(\d+)")
_MANAGEMENT_RE = re.compile(r"MEth\d+/\d+/\d+|Management\d+(?:/\d+)?")
# VRP 10GE1/0/4, 100GE1/0/1; EOS Ethernet1, Ethernet49/1. Never a sub-interface (.N).
_FRONT_PANEL_RE = re.compile(r"\d{0,3}GE\d+/\d+/\d+|Ethernet\d+(?:/\d+){0,2}")
# Interfaces that exist only in software: loopbacks, routed VLANs, VTEPs (VRP Nve, VBDIF; EOS Vxlan).
_VIRTUAL_RE = re.compile(r"(?:LoopBack|Loopback|Vlanif|Vlan|Vbdif|Nve|Vxlan)\d+")


ARISTA_MANAGEMENT_VRF = "MGMT"   # a fabric's default; set per fabric (fabric.management_vrf)
# A routed segment's VRF is <name>-<bd_id> (generators.tenant_vrfs.SEGMENT_VRF owns that shape).
SEGMENT_VRF_RE = re.compile(r"[A-Za-z][A-Za-z0-9_-]*-\d+")


def management_vrf_error(name: str) -> str | None:
    """Why a name cannot be an Arista fabric's management VRF, or None."""
    if not re.fullmatch(r"[A-Za-z][A-Za-z0-9_-]{0,99}", name):
        return "a VRF name starts with a letter and holds letters, digits, '_' and '-'"
    if SEGMENT_VRF_RE.fullmatch(name):
        return f"{name} has a segment VRF's shape (<name>-<digits>), which the platform owns"
    return None


def gateway_mac_error(vendor: str, mac: str) -> str | None:
    """Why a vendor's switches refuse this gateway MAC (hhhh-hhhh-hhhh), or None.

    EOS refuses a virtual router MAC in the VRRP range 00:00:5e:00:01/02:xx ("Virtual router MAC
    address assigned as a VRRP MAC address not supported on this platform", vEOS-lab 4.33).
    """
    if vendor == ARISTA and mac.lower().startswith(("0000-5e00-01", "0000-5e00-02")):
        return f"{mac} is a VRRP MAC (0000-5e00-01xx/02xx), which Arista switches refuse as a gateway MAC"
    return None


def vendor_of(device) -> str:
    """The switch's vendor, as Annet names it ("huawei" when it cannot tell)."""
    hw = getattr(device, "hw", None)
    vendor = getattr(hw, "vendor", None) if hw is not None else None
    return vendor if vendor in VENDORS else HUAWEI


def _check(vendor: str) -> str:
    if vendor not in VENDORS:
        raise ValueError(f"unknown switch vendor {vendor!r}")
    return vendor


def loopback(vendor: str, number: int) -> str:
    return f"{_LOOPBACK[_check(vendor)]}{number}"


def trunk(vendor: str, number: int) -> str:
    return f"{_TRUNK[_check(vendor)]}{number}"


def svi(vendor: str, vlan: int) -> str:
    return f"{_SVI[_check(vendor)]}{vlan}"


def svi_vlan(name: str) -> int | None:
    """Vlanif4093 / Vlan4093 -> 4093; anything else None."""
    match = re.fullmatch(r"(?:Vlanif|Vlan)(\d+)", name)
    return int(match.group(1)) if match else None


def trunk_number(name: str) -> int | None:
    """Eth-Trunk7 / Port-Channel7 -> 7; anything else None."""
    match = _TRUNK_RE.fullmatch(name)
    return int(match.group(1)) if match else None


def is_trunk(name: str) -> bool:
    return trunk_number(name) is not None


def is_management(name: str) -> bool:
    return _MANAGEMENT_RE.fullmatch(name) is not None


def is_front_panel(name: str) -> bool:
    return _FRONT_PANEL_RE.fullmatch(name) is not None


def is_virtual(name: str) -> bool:
    return _VIRTUAL_RE.fullmatch(name) is not None
