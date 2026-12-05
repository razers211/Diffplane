from collections.abc import Iterator
from typing import Any

from annet.generators import PartialGenerator

import re

from generators.fabric import (all_trunks, fabric_links, has_overlay, local_services, not_management, peer_link,
                               port_segments, subif_number)


class L2Subinterfaces(PartialGenerator):
    """`mode l2` sub-interfaces that put a port (tagged or untagged) into a bridge domain.

    Numbering: tagged -> <port>.<bd_id>, untagged -> <port>.1. Owns every
    sub-interface on the leaf, so one no longer in NetBox is deleted.
    """

    TAGS = ["segments", "subinterfaces"]

    def acl_huawei(self, device: Any) -> str:
        if not has_overlay(device):
            return ""
        sub = f"*/{not_management(device, 'interfaces')}\\S+[.]\\d+/"
        return "\n".join([f"interface {sub} ~  %cant_delete=0", "    ~ %global", f"interface {sub}  %cant_delete=0", "    ~ %global"])

    def run_huawei(self, device: Any) -> Iterator[str | tuple[str, ...]]:
        if not has_overlay(device):
            return
        for segment in port_segments(device):
            with self.block("interface", f"{segment.port}.{subif_number(segment, device)}", "mode l2"):
                if segment.vid is None:
                    yield "encapsulation untag"
                else:
                    yield "encapsulation dot1q vid", segment.vid
                yield "bridge-domain", segment.bd_id

    # EOS (forms seen in a vEOS-lab 4.33 config session, stored as typed): no sub-interfaces; a
    # port carrying segments is a trunk allowing their VLANs (each its bridge-domain ID), the
    # untagged one as native VLAN. Owns the switchport lines of every server port: Ethernet ports
    # that are no fabric link or trunk member, and the Port-Channels NetBox knows but the peer-link.
    def acl_arista(self, device: Any) -> str:
        if not has_overlay(device):
            return ""
        return "\n".join(line for port in _eos_server_ports(device)
                         for line in (f"interface {port}", "    switchport mode ~", "    switchport trunk ~",
                                      "    switchport access ~"))

    def run_arista(self, device: Any) -> Iterator[str | tuple[str, ...]]:
        if not has_overlay(device):
            return
        by_port: dict[str, list] = {}
        for segment in port_segments(device):
            by_port.setdefault(segment.port, []).append(segment)
        carried: dict[str, list[int]] = {}   # service ports: dedicated (no segments), tagged
        for service in local_services(device):
            if service.port is not None:
                carried.setdefault(service.port, []).append(service.vlan)
        for port in sorted(by_port.keys() | carried.keys()):
            segments = by_port.get(port, [])
            with self.block("interface", port):
                native = [s.bd_id for s in segments if s.vid is None]
                if native:
                    yield "switchport trunk native vlan", native[0]
                yield "switchport trunk allowed vlan", eos_vlans([s.bd_id for s in segments] + carried.get(port, []))
                yield "switchport mode trunk"


def _eos_server_ports(device: Any) -> list[str]:
    taken = {link.interface for link in fabric_links(device)}
    if (link := peer_link(device)) is not None:
        taken.add(link.name)
    taken |= {member for trunk in all_trunks(device) for member in trunk.members}
    return sorted((i.name for i in device.interfaces
                   if (re.fullmatch(r"Ethernet\d+", i.name) or i.type.value == "lag") and i.name not in taken),
                  key=lambda n: (n.rstrip("0123456789"), int(re.search(r"\d+$", n).group())))


def eos_vlans(vlans) -> str:
    """A VLAN list as EOS writes it: ascending, runs as a-b (500-502), joined by commas."""
    numbers, runs = sorted(set(vlans)), []
    for n in numbers:
        if runs and n == runs[-1][1] + 1:
            runs[-1][1] = n
        else:
            runs.append([n, n])
    return ",".join(str(a) if a == b else f"{a}-{b}" for a, b in runs)
