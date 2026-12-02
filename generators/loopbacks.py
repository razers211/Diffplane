from collections.abc import Iterator
from typing import Any

from annet.generators import PartialGenerator

from generators import naming
from generators.fabric import ip_with_mask, has_overlay, loopback, pip_layout


def owned_loopbacks(device: Any) -> list[str]:
    """Loopback 0 on every device; 1 (shared VTEP address) on leaves and on a gateway pair of
    spines; in the PIP layout 1 is the PIP and 2 the VTEP. Named in the switch's vendor's form."""
    count = 1 if not has_overlay(device) else 3 if pip_layout(device) else 2
    return [naming.loopback(naming.vendor_of(device), n) for n in range(count)]


class Loopbacks(PartialGenerator):
    """Loopback addresses from NetBox. Owns only their `ip address` lines."""

    TAGS = ["underlay", "loopbacks"]

    def acl_huawei(self, device: Any) -> str:
        return "\n".join(f"interface {name}\n    ip address ~" for name in owned_loopbacks(device))

    def run_huawei(self, device: Any) -> Iterator[str | tuple[str, ...]]:
        for name in owned_loopbacks(device):
            address = loopback(device, name)
            if address is None:
                continue
            with self.block("interface", name):
                yield "ip address", ip_with_mask(address)

    # EOS (unverified until the lab deploy; forms seen in a vEOS-lab 4.33 config session):
    # `ip address <ip>/32`.
    def acl_arista(self, device: Any) -> str:
        return self.acl_huawei(device)

    def run_arista(self, device: Any) -> Iterator[str | tuple[str, ...]]:
        for name in owned_loopbacks(device):
            if (address := loopback(device, name)) is not None:
                with self.block("interface", name):
                    yield "ip address", address.with_prefixlen
