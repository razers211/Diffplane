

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
