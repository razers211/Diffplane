"""A pair service moved to Huawei's BGP over M-LAG layout: the shared address becomes the main one and
each switch's own the M-LAG one. V300 checks IPv6 addresses when typed: one may not repeat the M-LAG one, and
a second address of the same /64 is refused, so the old M-LAG and main IPv6 addresses go before the new main one."""

from pathlib import Path

import pytest

from tests.rulebook.patch import patch, use_our_rulebook

GOLDEN = Path(__file__).parents[1] / "golden" / "example-central-ipv6" / "c-gw1.cfg"
AFTER = GOLDEN.read_text()


@pytest.fixture(autouse=True)
def our_rulebook(monkeypatch):
    use_our_rulebook(monkeypatch)


NEW = """\
interface Vlanif3000
  ip binding vpn-instance FW
  ipv6 enable
  ipv6 address FD00:255::3/64
  ipv6 nd proxy route enable
  ip address 10.255.0.3 255.255.255.248
  arp proxy enable
  mac-address 0201-0aff-0003
  m-lag ip address 10.255.0.1 255.255.255.248
  m-lag ipv6 address FD00:255::1
"""
OLD = """\
interface Vlanif3000
  ip binding vpn-instance FW
  ipv6 enable
  ipv6 address FD00:255::1/64
  ip address 10.255.0.1 255.255.255.248
  mac-address 0201-0aff-0003
  m-lag ip address 10.255.0.3 255.255.255.248
  m-lag ipv6 address FD00:255::3
"""
SOURCES = ("    peer 10.255.0.6 connect-interface Vlanif3000 10.255.0.1\n",
           "    peer FD00:255::6 connect-interface Vlanif3000 FD00:255::1\n")
BEFORE = AFTER.replace(NEW, OLD)
for line in SOURCES:
    BEFORE = BEFORE.replace(line, "")


def lines(text: str) -> list[str]:
    return [line.strip() for line in text.splitlines() if line.strip()]


def test_the_swap_undoes_the_old_m_lag_addresses_first():
    """The order accepted on a switch under commit trial, and stored as generated."""
    assert NEW in AFTER and all(line in AFTER for line in SOURCES)
    on = lines(patch(BEFORE, AFTER))
    assert on.index("undo m-lag ip address 10.255.0.3 255.255.255.248") < on.index("ip address 10.255.0.3 255.255.255.248")
    assert (on.index("undo m-lag ipv6 address FD00:255::3") < on.index("undo ipv6 address FD00:255::1/64")
            < on.index("ipv6 address FD00:255::3/64") < on.index("m-lag ipv6 address FD00:255::1"))
    assert on.index("m-lag ip address 10.255.0.1 255.255.255.248") < on.index("peer 10.255.0.6 connect-interface Vlanif3000 10.255.0.1")
    assert {"arp proxy enable", "ipv6 nd proxy route enable"} <= set(on)


def test_back_to_the_old_layout():
    off = lines(patch(AFTER, BEFORE))
    assert off.index("undo m-lag ip address 10.255.0.1 255.255.255.248") < off.index("ip address 10.255.0.1 255.255.255.248")
    assert off.index("undo ipv6 address FD00:255::3/64") < off.index("ipv6 address FD00:255::1/64")
    assert {"undo peer 10.255.0.6 connect-interface", "undo peer FD00:255::6 connect-interface",
            "undo arp proxy enable", "undo ipv6 nd proxy route enable"} <= set(off)
