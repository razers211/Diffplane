"""A pair service moves back from Huawei's BGP over M-LAG layout (the firewall's traffic for one switch's own
address landed on the other switch, and only one session per firewall came up): each switch's own address is the
main one again (the firewall peers with it, no source address), the shared one the M-LAG one; ARP/ND proxy
stay. V300 checks IPv6 addresses when typed: an IPv6 address may not repeat the M-LAG one, and a second
address of the same /64 is refused."""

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
  ipv6 address FD00:255::1/64
  ipv6 nd proxy route enable
  ip address 10.255.0.1 255.255.255.248
  arp proxy enable
  mac-address 0201-0aff-0003
  m-lag ip address 10.255.0.3 255.255.255.248
  m-lag ipv6 address FD00:255::3
"""
OLD = """\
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
PEERS = ("    peer 10.255.0.6 as-number 65100\n", "    peer FD00:255::6 as-number 65100\n")
SOURCES = ("    peer 10.255.0.6 connect-interface Vlanif3000 10.255.0.1\n",
           "    peer FD00:255::6 connect-interface Vlanif3000 FD00:255::1\n")
BEFORE = AFTER.replace(NEW, OLD)
for peer, source in zip(PEERS, SOURCES):
    BEFORE = BEFORE.replace(peer, peer + source)


def lines(text: str) -> list[str]:
    return [line.strip() for line in text.splitlines() if line.strip()]


def test_the_swap_back():
    assert NEW in AFTER and BEFORE != AFTER and all(s in BEFORE for s in SOURCES)
    on = lines(patch(BEFORE, AFTER))
    assert on.index("undo m-lag ip address 10.255.0.1 255.255.255.248") < on.index("ip address 10.255.0.1 255.255.255.248")
    assert (on.index("undo m-lag ipv6 address FD00:255::1") < on.index("undo ipv6 address FD00:255::3/64")
            < on.index("ipv6 address FD00:255::1/64") < on.index("m-lag ipv6 address FD00:255::3"))
    assert {"undo peer 10.255.0.6 connect-interface", "undo peer FD00:255::6 connect-interface"} <= set(on)
    assert "undo arp proxy enable" not in on and "undo ipv6 nd proxy route enable" not in on
