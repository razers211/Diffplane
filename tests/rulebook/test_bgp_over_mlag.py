"""A pair service follows Huawei's BGP over M-LAG layout: the shared address is the main one with a MAC from
Huawei's reserved range (0000-5e00-0101 to 01fe, 0201 to 02fe), each switch's own address the M-LAG one, and
the firewall session sourced from it. This is the move from the layout before (own address main, shared M-LAG,
MAC 0201-...). V300 checks IPv6 addresses when typed: an IPv6 address may not repeat the M-LAG one, and a second
address of the same /64 is refused, so the M-LAG addresses go first."""

from pathlib import Path

import pytest

from tests.rulebook.patch import patch, use_our_rulebook

GOLDEN = Path(__file__).parents[1] / "golden" / "example-central-ipv6" / "c-gw1.cfg"
AFTER = GOLDEN.read_text()


@pytest.fixture(autouse=True)
def our_rulebook(monkeypatch):
    use_our_rulebook(monkeypatch)


NEW = """\
  ipv6 address FD00:255::3/64
  ipv6 nd proxy route enable
  ip address 10.255.0.3 255.255.255.248
  arp proxy enable
  mac-address 0000-5e00-02cf
  m-lag ip address 10.255.0.1 255.255.255.248
  m-lag ipv6 address FD00:255::1
"""
OLD = """\
  ipv6 address FD00:255::1/64
  ipv6 nd proxy route enable
  ip address 10.255.0.1 255.255.255.248
  arp proxy enable
  mac-address 0201-0aff-0003
  m-lag ip address 10.255.0.3 255.255.255.248
  m-lag ipv6 address FD00:255::3
"""
SOURCES = ("    peer 10.255.0.6 connect-interface Vlanif3000 10.255.0.1\n",
           "    peer FD00:255::6 connect-interface Vlanif3000 FD00:255::1\n")
BEFORE = AFTER.replace(NEW, OLD)
for source in SOURCES:
    BEFORE = BEFORE.replace(source, "")


def lines(text: str) -> list[str]:
    return [line.strip() for line in text.splitlines() if line.strip()]


def test_to_huaweis_layout():
    assert NEW in AFTER and all(s in AFTER for s in SOURCES) and BEFORE != AFTER
    on = lines(patch(BEFORE, AFTER))
    print("\n".join(on))
    assert on.index("undo m-lag ip address 10.255.0.3 255.255.255.248") < on.index("ip address 10.255.0.3 255.255.255.248")
    assert (on.index("undo m-lag ipv6 address FD00:255::3") < on.index("undo ipv6 address FD00:255::1/64")
            < on.index("ipv6 address FD00:255::3/64") < on.index("m-lag ipv6 address FD00:255::1"))
    assert "mac-address 0000-5e00-02cf" in on
    assert {s.strip() for s in SOURCES} <= set(on)
    assert "undo arp proxy enable" not in on and "undo ipv6 nd proxy route enable" not in on

VRRP = """\
  ipv6 address FD00:255::1/64
  ip address 10.255.0.1 255.255.255.248
  vrrp6 vrid 1 virtual-ip FE80::3000 link-local
  vrrp6 vrid 1 virtual-ip FD00:255::3
  vrrp vrid 1 virtual-ip 10.255.0.3
"""   # the VRRP layout


def test_from_vrrp():
    before = AFTER.replace(NEW, VRRP)
    for source in SOURCES:
        before = before.replace(source, "")
    assert before != AFTER
    on = lines(patch(before, AFTER))
    print("\n".join(on))
    # VRRP lets go of the shared addresses before they become the main ones
    assert on.index("undo vrrp vrid 1 virtual-ip 10.255.0.3") < on.index("ip address 10.255.0.3 255.255.255.248")
    assert on.index("undo vrrp6 vrid 1 virtual-ip FD00:255::3") < on.index("ipv6 address FD00:255::3/64")
    # V300: "The link-local address must be last deleted."
    assert on.index("undo vrrp6 vrid 1 virtual-ip FD00:255::3") < on.index("undo vrrp6 vrid 1 virtual-ip FE80::3000 link-local")
    assert on.index("undo ip address 10.255.0.1 255.255.255.248") < on.index("m-lag ip address 10.255.0.1 255.255.255.248")
    assert {s.strip() for s in SOURCES} <= set(on)
