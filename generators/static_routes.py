import ipaddress
from collections.abc import Iterator
from typing import Any

from annet.generators import PartialGenerator

from generators.fabric import address, check_vpn, device_routing, owned, v6


def _words(route: dict) -> list:
    net = ipaddress.ip_network(route["prefix"])
    vpn = ["vpn-instance", route["vpn"]] if route.get("vpn") else []
    if net.version == 6:   # `ipv6 route-static [vpn-instance <v>] <net> <len> <nh>`
        return ["ipv6 route-static", *vpn, v6(net.network_address), str(net.prefixlen), address(route["next_hop"])]
    return ["ip route-static", *vpn, str(net.network_address), str(net.netmask), route["next_hop"]]



def _eos(route: dict) -> list:
    vrf = ["vrf", route["vpn"]] if route.get("vpn") else []
    hop = "Null0" if str(route["next_hop"]).upper() == "NULL0" else str(route["next_hop"])
    net = ipaddress.ip_network(route["prefix"])
    return ["ipv6 route" if net.version == 6 else "ip route", *vrf, str(net), hop]

def global_ipv6(device: Any) -> bool:
    """Global (no VRF) IPv6 static routes, peers or aggregates in this switch's routing intent."""
    routing = device_routing(device)
    return any(":" in str(o.get(key)) and not o.get("vpn") for kind, key in
               (("static_routes", "prefix"), ("bgp_peers", "address"), ("aggregates", "prefix"))
               for o in routing.get(kind) or [])


class StaticRoutes(PartialGenerator):
    """Static routes from the routing intent, global or in a platform VPN instance.

    Owns exactly the routes in intent or retired, by (VPN instance, prefix, next hop): hand-made
    routes are never removed. Verified on a test switch: NULL0 next hops, global
    and in a VPN instance; `preference` as on the M-LAG bypass route.
    """

    TAGS = ["routing", "static"]

    def acl_huawei(self, device: Any) -> str:
        rows = []
        for route in owned(device, "static_routes"):
            line = " ".join(str(w) for w in _words(route))
            rows += [line, f"{line} preference *"]
        return "\n".join(rows)

    def run_huawei(self, device: Any) -> Iterator[str | tuple[str, ...]]:
        for route in device_routing(device).get("static_routes") or []:
            check_vpn(device, route.get("vpn"), f"static route {route['prefix']}")
            words = _words(route)
            if route.get("preference") is not None:
                words += ["preference", route["preference"]]
            yield tuple(words)

    # EOS: `ip route [vrf <v>] <net>/<len> <next hop | Null0> [<distance>]`, `ipv6 route` the same
    # (vEOS-lab 4.33, stored as typed). Global IPv6 routing in intent needs `ipv6 unicast-routing`
    # (a VRF's comes with its segment's IPv6): written while intent has some, never removed, since
    # it may be hand-made and is harmless (shortcut: not owned, so it stays after the last one goes).
    def acl_arista(self, device: Any) -> str:
        rows = ["ipv6 unicast-routing"] if global_ipv6(device) else []
        for route in owned(device, "static_routes"):
            line = " ".join(_eos(route))
            rows += [line, f"{line} *"]   # with its preference (the administrative distance)
        return "\n".join(rows)

    def run_arista(self, device: Any) -> Iterator[str | tuple[str, ...]]:
        if global_ipv6(device):
            yield "ipv6 unicast-routing"
        for route in device_routing(device).get("static_routes") or []:
            check_vpn(device, route.get("vpn"), f"static route {route['prefix']}")
            words = _eos(route)
            if route.get("preference") is not None:
                words.append(route["preference"])
            yield tuple(words)
