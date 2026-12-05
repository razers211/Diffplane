"""Routing between the two switches of an Arista MLAG pair, per VRF.

The two switches share one VTEP, so a route only one of them has (a firewall service on one switch,
each switch's DHCP relay loopback) is lost when traffic for it lands on the other. Each VRF that
both switches of a pair have gets a peering VLAN over the peer-link and an iBGP session between
them (Arista's own MLAG design). A VRF's VLAN is chosen once, fabric-wide, counting down from 4092,
and kept while a pair has the VRF; a segment or service may not take it. The addresses are the
pair's bypass /30, the same in every VRF (VRFs keep them apart), so nothing is allocated.
"""

from orchestrator import documents
from orchestrator.segments import _cf, _ref_id, _vendor, context_name

KEY = "mlag_vrfs"
TOP = 4092


async def compute(nb, fabric: str, data: dict, previous: dict | None) -> dict | None:
    """{"vlans": {vrf: vlan}, "pairs": {"<a>+<b>": [vrf, ...]}} for an Arista fabric's segments
    context `data` (its segments and services), keeping `previous` VLANs; None elsewhere."""
    from orchestrator.routing_intent import RoutingStore, vpns_on

    context = await documents.find(nb, f"fabric-{fabric}")
    if _vendor(context) != "arista":
        return None
    devices = await nb.find("dcim/devices", site=fabric)
    names = {d["id"]: d["name"] for d in devices}
    pairs = sorted({"+".join(sorted((d["name"], names[peer])))
                    for d in devices if (peer := _ref_id(_cf(d, "mlag_peer"))) in names})
    store = RoutingStore(nb)
    services, segments = await store.fabric_state(fabric)
    gateways = await store.gateways(fabric)
    borders = await store.borders(fabric)
    found = {}
    for pair in pairs:
        a, b = pair.split("+")
        if vrfs := sorted(vpns_on(a, services, segments, gateways, borders)
                          & vpns_on(b, services, segments, gateways, borders)):
            found[pair] = vrfs
    wanted = sorted({v for vrfs in found.values() for v in vrfs})
    old = (previous or {}).get("vlans") or {}
    vlans = {v: old[v] for v in wanted if v in old}
    settings = ((context or {}).get("data") or {}).get("fabric") or {}
    used = (set(vlans.values()) | {(settings.get("mlag") or {}).get("bypass_vlan")}
            | {s["bd_id"] for s in data["segments"].values()}
            | {s.get(k) for s in data["services"].values() for k in ("vlan", "rd_vlan")})
    for vrf in wanted:
        if vrf not in vlans:
            free = next((n for n in range(TOP, 1, -1) if n not in used), None)
            if free is None:
                raise ValueError(f"{fabric}: no free VLAN left for VRF {vrf}'s MLAG peering")
            vlans[vrf] = free
            used.add(free)
    return {"vlans": vlans, "pairs": found} if vlans else None


async def taken(nb, fabric: str) -> set[int]:
    """The VLANs the fabric's MLAG VRF peerings use: no segment or service may take one."""
    context = await documents.find(nb, context_name(fabric))
    return set((((context or {}).get("data") or {}).get(KEY) or {}).get("vlans", {}).values())
