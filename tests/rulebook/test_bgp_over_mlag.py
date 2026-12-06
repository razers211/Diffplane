"""A pair service moves from Huawei's BGP over M-LAG layout to Huawei's VRRP dual-active gateway. With one
virtual MAC on both switches (shared address main, own address `m-lag ip address`) a dual-homed firewall's
frames, hashed to one switch, never reached the other switch's own address: each switch resolved it to its own
MAC and had no route to it over the peer-link. Now each switch's own address keeps the switch's own MAC, so such
a frame crosses the peer-link at Layer 2, and the shared address is VRRP's. V300 checks IPv6 addresses when
typed: an IPv6 address may not repeat the M-LAG one, and a second address of the same /64 is refused."""

from pathlib import Path

import pytest

from tests.rulebook.patch import patch, use_our_rulebook

GOLDEN = Path(__file__).parents[1] / "golden" / "example-central-ipv6" / "c-gw1.cfg"
AFTER = GOLDEN.read_text()


@pytest.fixture(autouse=True)
def our_rulebook(monkeypatch):
    use_our_rulebook(monkeypatch)


NEW = """\
  ipv6 address FD00:255::1/64
  ip address 10.255.0.1 255.255.255.248
  vrrp6 vrid 1 virtual-ip FE80::3000 link-local
  vrrp6 vrid 1 virtual-ip FD00:255::3
  vrrp vrid 1 virtual-ip 10.255.0.3
"""
OLD = """\
  ipv6 address FD00:255::3/64
  ipv6 nd proxy route enable
  ip address 10.255.0.3 255.255.255.248
  arp proxy enable
  mac-address 0000-5e00-02cf
  m-lag ip address 10.255.0.1 255.255.255.248
  m-lag ipv6 address FD00:255::1
"""   # Huawei's BGP over M-LAG layout
PEERS = ("    peer 10.255.0.6 as-number 65100\n", "    peer FD00:255::6 as-number 65100\n")
SOURCES = ("    peer 10.255.0.6 connect-interface Vlanif3000 10.255.0.1\n",
           "    peer FD00:255::6 connect-interface Vlanif3000 FD00:255::1\n")
BEFORE = AFTER.replace(NEW, OLD)
for peer, source in zip(PEERS, SOURCES):
    BEFORE = BEFORE.replace(peer, peer + source)


def lines(text: str) -> list[str]:
    return [line.strip() for line in text.splitlines() if line.strip()]


def test_to_vrrp():
    assert NEW in AFTER and BEFORE != AFTER and all(s in BEFORE for s in SOURCES)
    on = lines(patch(BEFORE, AFTER))
    print("\n".join(on))
    # the addresses swap first (M-LAG ones out, then the main ones), VRRP takes the shared ones last
    assert (on.index("undo m-lag ip address 10.255.0.1 255.255.255.248") < on.index("undo ip address 10.255.0.3 255.255.255.248")
            < on.index("ip address 10.255.0.1 255.255.255.248") < on.index("vrrp vrid 1 virtual-ip 10.255.0.3"))
    assert (on.index("undo m-lag ipv6 address FD00:255::1") < on.index("undo ipv6 address FD00:255::3/64")
            < on.index("ipv6 address FD00:255::1/64") < on.index("vrrp6 vrid 1 virtual-ip FD00:255::3"))
    assert on.index("vrrp6 vrid 1 virtual-ip FE80::3000 link-local") < on.index("vrrp6 vrid 1 virtual-ip FD00:255::3")
    assert {"undo arp proxy enable", "undo ipv6 nd proxy route enable", "undo mac-address",
            "undo peer 10.255.0.6 connect-interface", "undo peer FD00:255::6 connect-interface"} <= set(on)

def test_from_vrrp():
    """Back from VRRP to Huawei's layout."""
    on = lines(patch(AFTER, BEFORE))
    print("\n".join(on))
    # VRRP lets go of the shared addresses before they become the main ones
    assert on.index("undo vrrp vrid 1 virtual-ip 10.255.0.3") < on.index("ip address 10.255.0.3 255.255.255.248")
    assert on.index("undo vrrp6 vrid 1 virtual-ip FD00:255::3") < on.index("ipv6 address FD00:255::3/64")
    assert on.index("undo ip address 10.255.0.1 255.255.255.248") < on.index("m-lag ip address 10.255.0.1 255.255.255.248")
    # V300: "The link-local address must be last deleted."
    assert on.index("undo vrrp6 vrid 1 virtual-ip FD00:255::3") < on.index("undo vrrp6 vrid 1 virtual-ip FE80::3000 link-local")
    assert {s.strip() for s in SOURCES} <= set(on)
