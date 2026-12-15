"""A fabric's NTP servers: set from the GUI once the fabric exists.

They live in the fabric's config context (`fabric-<site>`, keys `ntp_servers` and
`ntp_vpn_instance`), read by the Ntp generator. The seed writes them only for a new fabric
and keeps them on every later run. No servers: the platform manages no NTP lines.
"""

import asyncio
import ipaddress
import re

from generators import naming
from orchestrator import documents
from orchestrator.netbox import NetBoxClient
from orchestrator.segments import SegmentError, _vendor

VPN_NAME = re.compile(r"[A-Za-z0-9_.-]{1,31}")


async def _context(nb: NetBoxClient, site: str) -> dict:
    context = await documents.find(nb, f"fabric-{site}")
    if context is None:
        raise SegmentError(f"no fabric {site!r} (seed it first)")
    return context


async def get_ntp(nb: NetBoxClient, site: str) -> dict:
    fabric = ((await _context(nb, site)).get("data") or {}).get("fabric") or {}
    return {"servers": list(fabric.get("ntp_servers") or []), "vpn_instance": fabric.get("ntp_vpn_instance")}


async def set_ntp(nb: NetBoxClient, site: str, servers: list[str], vpn_instance: str | None) -> dict:
    cleaned = []
    for server in servers:
        try:
            address = str(ipaddress.ip_address(server.strip()))
        except ValueError as exc:
            raise SegmentError(f"NTP server: {exc}") from exc
        if address in cleaned:
            raise SegmentError(f"NTP server {address} is listed twice")
        cleaned.append(address)
    vpn_instance = (vpn_instance or "").strip() or None
    if vpn_instance is not None and not VPN_NAME.fullmatch(vpn_instance):
        raise SegmentError(f"{vpn_instance!r} is not a VPN instance name")
    context = await _context(nb, site)
    data = dict(context.get("data") or {})
    fabric = {k: v for k, v in (data.get("fabric") or {}).items() if k not in ("ntp_servers", "ntp_vpn_instance")}
    fabric["ntp_servers"] = cleaned
    if vpn_instance:
        fabric["ntp_vpn_instance"] = vpn_instance
    await documents.save(nb, context, {**data, "fabric": fabric})
    return {"servers": cleaned, "vpn_instance": vpn_instance}


MAC = re.compile(r"[0-9a-f]{4}-[0-9a-f]{4}-[0-9a-f]{4}")


async def _update_fabric(nb: NetBoxClient, site: str, change: dict, drop: tuple[str, ...] = ()) -> None:
    context = await _context(nb, site)
    data = dict(context.get("data") or {})
    fabric = {k: v for k, v in (data.get("fabric") or {}).items() if k not in drop}
    await documents.save(nb, context, {**data, "fabric": {**fabric, **change}})


async def set_snmp(nb: NetBoxClient, site: str, location: str, contact: str) -> dict:
    """SNMP location and contact: set in the GUI; empty removes one. The
    readers, trap targets and v2c switch next to them are kept."""
    current = (((await _context(nb, site)).get("data") or {}).get("fabric") or {}).get("snmp") or {}
    snmp = {k: v for k, v in current.items() if k not in ("location", "contact")}
    for key, value in (("location", location), ("contact", contact)):
        value = value.strip()
        if len(value) > 255 or any(not 32 <= ord(c) < 127 or c in '"?' for c in value):
            raise SegmentError(f"SNMP {key}: up to 255 plain ASCII characters on one line, no quotes or '?'")
        if value:
            snmp[key] = value
    await _update_fabric(nb, site, {"snmp": snmp}, drop=("snmp",))
    return {k: snmp[k] for k in ("location", "contact") if k in snmp}


async def set_gateway_mac(nb: NetBoxClient, site: str, mac: str) -> str:
    """The anycast gateway MAC of every VBDIF of the fabric."""
    mac = mac.strip().lower().replace(":", "").replace("-", "").replace(".", "")
    mac = "-".join(mac[i:i + 4] for i in range(0, len(mac), 4))
    if not MAC.fullmatch(mac):
        raise SegmentError("gateway MAC: 12 hex digits, e.g. 0000-5e00-0101")
    if int(mac[:2], 16) & 1:
        raise SegmentError("gateway MAC: a multicast MAC cannot be a gateway (first byte must be even)")
    context = await documents.find(nb, f"fabric-{site}")
    vendor = (((context or {}).get("data") or {}).get("fabric") or {}).get("vendor") or naming.HUAWEI
    if (error := naming.gateway_mac_error(vendor, mac)) is not None:
        raise SegmentError(f"gateway MAC: {error}")
    await _update_fabric(nb, site, {"gateway_mac": mac}, drop=("gateway_mac",))
    return mac


async def get_settings(nb: NetBoxClient, site: str) -> dict:
    """The fabric's settings for the Fabric page, read only: ASN, address pools, M-LAG
    bypass VLAN, gateway MAC and SNMP, as the seed or New fabric wrote them."""
    from seed.loader import POOLS

    context, sites, vrf = await asyncio.gather(_context(nb, site), nb.find("dcim/sites", slug=site),
                                               nb.find_one("ipam/vrfs", name=f"fabric-{site}"))
    fabric = (context.get("data") or {}).get("fabric") or {}
    name = sites[0]["name"] if sites else site
    prefixes = await nb.find("ipam/prefixes", vrf_id=vrf["id"]) if vrf else []
    pools = {}
    for key, (_, purpose) in POOLS.items():
        found = next((p for p in prefixes if p.get("description") == f"{name} {purpose}"), None)
        if found is not None:
            pools[key] = found["prefix"]
    snmp = fabric.get("snmp") or {}
    return {
        "asn": fabric.get("asn"), "vendor": fabric.get("vendor") or "huawei", "pools": pools, "bypass_vlan": (fabric.get("mlag") or {}).get("bypass_vlan"),
        "gateway_mac": fabric.get("gateway_mac"), "snmp_location": snmp.get("location"), "snmp_contact": snmp.get("contact"),
    }



SOURCES = "netstream sources"        # the pool prefix's description: "<fabric name> netstream sources"
SOURCE_MARK = "netstream source"     # the description of a platform LoopBack1023
SOURCE_LOOPBACK = "LoopBack1023"     # generators.netstream.SOURCE_LOOPBACK
KEEP = object()


async def get_netstream(nb: NetBoxClient, site: str) -> dict:
    """NetStream of the fabric: off unless turned on from the Fabric page."""
    setting = (((await _context(nb, site)).get("data") or {}).get("fabric") or {}).get("netstream") or {}
    found = await _source_pool(nb, site)
    return {"enabled": bool(setting.get("enabled")), "host": setting.get("host"), "port": setting.get("port"),
            "inband": setting.get("inband"), "pool": found["prefix"] if found else None}


async def _source_pool(nb: NetBoxClient, site: str) -> dict | None:
    fabric, vrf = await asyncio.gather(nb.find_one("dcim/sites", slug=site), nb.find_one("ipam/vrfs", name=f"fabric-{site}"))
    if fabric is None or vrf is None:
        return None
    return next((p for p in await nb.find("ipam/prefixes", vrf_id=vrf["id"])
                 if p.get("description") == f"{fabric['name']} {SOURCES}"), None)


async def _set_source_pool(nb: NetBoxClient, site: str, prefix: str, in_use: bool) -> dict:
    """The fabric's pool of in-band NetStream sources, in its namespace (as the relay pool)."""
    try:
        network = ipaddress.IPv4Network(prefix.strip(), strict=True)
    except ValueError as exc:
        raise SegmentError(f"NetStream source pool: {exc}") from exc
    if not 16 <= network.prefixlen <= 30:
        raise SegmentError("NetStream source pool: a /16 to a /30")
    fabric, vrf = await asyncio.gather(nb.find_one("dcim/sites", slug=site), nb.find_one("ipam/vrfs", name=f"fabric-{site}"))
    if fabric is None or vrf is None:
        raise SegmentError(f"no fabric {site!r}")
    current = await _source_pool(nb, site)
    if current is not None and ipaddress.ip_network(current["prefix"]) == network:
        return current
    if current is not None and in_use:
        raise SegmentError("in-band sources use the current pool: send through MEth first")
    from orchestrator.routing import GATEWAY_POOL

    for other in await nb.find("ipam/prefixes", vrf_id=vrf["id"]):
        net = ipaddress.ip_network(other["prefix"])
        # Inside the gateway pool, as a segment's own network may be: a child prefix there is never
        # handed to a segment.
        if (other.get("description") or "").endswith(GATEWAY_POOL) and network.subnet_of(net):
            continue
        if other is not current and net.overlaps(network):
            raise SegmentError(f"NetStream source pool {network} overlaps {other['prefix']} ({other.get('description') or 'a prefix'})")
    fields = {"prefix": str(network), "vrf": vrf["id"], "status": "active", "description": f"{fabric['name']} {SOURCES}",
              "scope_type": "dcim.site", "scope_id": fabric["id"]}
    if current is None:
        return await nb.create("ipam/prefixes", fields)
    return await nb.update("ipam/prefixes", current["id"], fields)


async def _vpns_on(nb: NetBoxClient, site: str, switch: str) -> set[str]:
    """VPN instances a switch has: the platform's there, and those an import left alone on it
    (its management or kept VPN instances)."""
    from orchestrator.routing_intent import RoutingStore

    context = await nb.find_one("extras/config-contexts", name=f"overrides-{site}")
    mine = (((((context or {}).get("data") or {}).get("overrides") or {}).get("devices") or {}).get(switch) or {})
    found = set((mine.get("management") or {}).get("vpn_instances") or ()) | set(mine.get("kept_vpns") or ())
    return found | set(await RoutingStore(nb).vpns(site, switch))


RT = re.compile(r"\d+(\.\d+){0,3}:\d+")


async def _vnis_used(nb: NetBoxClient, site: str, switches: list[str]) -> set[int]:
    """The fabric's segment VNIs with their L3 VNIs and bridge-domain IDs (a segment instance's RD is
    <LoopBack0>:<bd_id>), and the VNIs an import kept on these switches."""
    segments = await nb.find_one("extras/config-contexts", name=f"segments-{site}")
    known = (((segments or {}).get("data") or {}).get("segments") or {})
    used = {int(v) for v in known} | {int(v) + 1_000_000 for v in known} | {int(e["bd_id"]) for e in known.values() if e.get("bd_id")}
    context = await nb.find_one("extras/config-contexts", name=f"overrides-{site}")
    devices = ((((context or {}).get("data") or {}).get("overrides") or {}).get("devices") or {})
    for name in switches:
        used |= {int(v) for v in (devices.get(name) or {}).get("kept_vnis") or ()}
    return used


async def _sources(nb: NetBoxClient, site: str, vpn: str | None, switches: list[str], pool: str | None,
                   current: dict | None, vni: int | None = None, route_target: str | None = None,
                   vendor: str = "huawei") -> dict | None:
    """Make each chosen switch's LoopBack1023 in NetBox (its /32 from the pool, NetBox picking it),
    delete the platform's on the others; the `inband` document, or None (MEth). A chosen switch
    without the instance gets it from the platform (`created`) when its L3 VNI and route target are
    given: the same as where it exists."""
    vpn = (vpn or "").strip() or None
    route_target = (route_target or "").strip() or None
    if vpn is not None:
        if vpn in ("_management_vpn_", "_public_"):
            raise SegmentError(f"{vpn} is not for in-band sources: MEth is the management path")
        if not re.fullmatch(r"[A-Za-z0-9_.-]{1,31}", vpn):
            raise SegmentError(f"{vpn!r} is not a VPN instance name")
        if not switches:
            raise SegmentError("choose the switches that send through the VPN instance")
    devices = {d["name"]: d for d in await nb.find("dcim/devices", site=site)}
    for name in switches if vpn else ():
        if name not in devices:
            raise SegmentError(f"no switch {name!r} in {site}")
        if (devices[name].get("status") or {}).get("value") != "active":
            raise SegmentError(f"{name} is planned: only an active switch sends NetStream")
    created = [name for name in (switches if vpn else ()) if vpn not in await _vpns_on(nb, site, name)]
    created.sort()
    if created and vendor == "arista":   # the platform creates a VRF for it only on Huawei
        raise SegmentError(f"{', '.join(created)} {'has' if len(created) == 1 else 'have'} no VRF {vpn}: on Arista "
                           "the VRF must already be there (a routed segment's or a service's)")
    if created:
        if vni is None or route_target is None:
            raise SegmentError(f"{', '.join(created)} {'has' if len(created) == 1 else 'have'} no VPN instance {vpn}: "
                               "give its L3 VNI and route target so the platform creates it there")
        if not 1 <= vni <= 65535:   # its RD is <LoopBack0>:<VNI>
            raise SegmentError("L3 VNI: 1 to 65535")
        if not RT.fullmatch(route_target):
            raise SegmentError(f"{route_target!r} is not a route target (<ASN>:<n> or <IP>:<n>)")
        if vni in await _vnis_used(nb, site, created):
            raise SegmentError(f"VNI {vni} is already used in {site}")
    wanted = set(switches) if vpn else set()
    source_loopback = naming.loopback(vendor, 1023)   # LoopBack1023, or Arista's Loopback1023
    loopbacks = {i["device"]["name"]: i for i in await nb.find("dcim/interfaces", site=site, name=source_loopback)}
    for name in wanted:
        if name in loopbacks and loopbacks[name].get("description") != SOURCE_MARK:
            raise SegmentError(f"{name} already has a {source_loopback} the platform did not make")
    for name, iface in loopbacks.items():
        if name not in wanted and iface.get("description") == SOURCE_MARK:
            for ip in await nb.find("ipam/ip-addresses", interface_id=iface["id"]):
                await nb.delete("ipam/ip-addresses", ip["id"])
            await nb.delete("dcim/interfaces", iface["id"])
    if not wanted:
        return None
    in_use = bool(set(loopbacks) - wanted) or bool((current or {}).get("sources"))
    found = await _set_source_pool(nb, site, pool, in_use) if pool else await _source_pool(nb, site)
    if found is None:
        raise SegmentError("give the pool of NetStream source addresses (a /32 per switch)")
    sources = {}
    for name in sorted(wanted):
        iface = loopbacks.get(name) or await nb.create("dcim/interfaces", {
            "device": devices[name]["id"], "name": source_loopback, "type": "virtual", "description": SOURCE_MARK})
        ips = await nb.find("ipam/ip-addresses", interface_id=iface["id"])
        if ips and ipaddress.ip_interface(ips[0]["address"]) in ipaddress.ip_network(found["prefix"]):
            sources[name] = ips[0]["address"]
            continue
        for ip in ips:   # from another pool
            await nb.delete("ipam/ip-addresses", ip["id"])
        ip = await nb.allocate_ip(found["id"], {"assigned_object_type": "dcim.interface", "assigned_object_id": iface["id"],
                                                "status": "active", "description": f"{name} {SOURCE_MARK}"})
        host = f"{ipaddress.ip_interface(ip['address']).ip}/32"
        if ip["address"] != host:
            await nb.update("ipam/ip-addresses", ip["id"], {"address": host})
        sources[name] = host
    inband = {"vpn": vpn, "sources": sources}
    if created:
        inband |= {"created": created, "vni": vni, "route_target": route_target}
    return inband


async def set_netstream(nb: NetBoxClient, site: str, enabled: bool, host: str | None, port: int | None,
                        vpn=KEEP, switches: list[str] | None = None, pool: str | None = None,
                        vni: int | None = None, route_target: str | None = None) -> dict:
    """Turn NetStream on (the collector's IPv4 address and UDP port, reached over MEth in
    `_management_vpn_`) or off; turning it off keeps the address for next time. `vpn` (with
    `switches`, and `pool` the first time) sends those switches' records in-band from their own
    LoopBack1023 in that VPN instance; an empty `vpn` puts them back on MEth."""
    context = await _context(nb, site)
    current = ((context.get("data") or {}).get("fabric") or {}).get("netstream") or {}
    host = (host or "").strip() or current.get("host")
    port = port or current.get("port") or 2055
    if host is not None:
        try:
            address = ipaddress.IPv4Address(host)
        except ValueError as exc:
            raise SegmentError(f"collector address: {exc}") from exc
        if address.is_multicast or address.is_loopback or address.is_unspecified:
            raise SegmentError(f"collector address {host}: a host's unicast address is needed")
        host = str(address)
    if not 1 <= int(port) <= 65535:
        raise SegmentError("collector port: 1 to 65535")
    if enabled and host is None:
        raise SegmentError("give the collector's address to turn NetStream on")
    inband = current.get("inband")
    if vpn is not KEEP:   # after every other check: this writes NetBox
        inband = await _sources(nb, site, vpn, list(dict.fromkeys(switches or ())), pool, inband, vni, route_target,
                                _vendor(context))
    setting = {"enabled": enabled, "host": host, "port": int(port)}
    if inband:
        setting["inband"] = inband
    # Instances whose BGP sections the platform wrote where they already existed (the spines'):
    # grows only, so those sections go when in-band stops (as syslog's `owned`).
    owned = sorted(set(current.get("owned_vpns") or ()) | ({inband["vpn"]} if (inband or {}).get("created") else set()))
    if owned:
        setting["owned_vpns"] = owned
    await _update_fabric(nb, site, {"netstream": setting}, drop=("netstream",))
    return setting


async def get_syslog(nb: NetBoxClient, site: str) -> dict:
    """Syslog of the fabric: off unless turned on from the Fabric page."""
    setting = (((await _context(nb, site)).get("data") or {}).get("fabric") or {}).get("syslog") or {}
    return {"enabled": bool(setting.get("enabled")), "host": setting.get("host"), "port": setting.get("port"),
            "owned": list(setting.get("owned") or [])}


async def set_syslog(nb: NetBoxClient, site: str, enabled: bool, host: str | None, port: int | None) -> dict:
    """Turn syslog on (the receiver's IPv4 address, the southbound VIP in HA, and its UDP port,
    reached over MEth in `_management_vpn_`) or off; off keeps the address for next time. Every
    address the platform ever wrote stays in `owned`, so its loghost line is removed when syslog
    goes off or moves, while hand-made loghosts are never touched."""
    current = await get_syslog(nb, site)
    host = (host or "").strip() or current["host"]
    port = port or current["port"] or 514
    if host is not None:
        try:
            address = ipaddress.IPv4Address(host)
        except ValueError as exc:
            raise SegmentError(f"receiver address: {exc}") from exc
        if address.is_multicast or address.is_loopback or address.is_unspecified:
            raise SegmentError(f"receiver address {host}: a host's unicast address is needed")
        host = str(address)
    if not 1 <= int(port) <= 65535:
        raise SegmentError("receiver port: 1 to 65535")
    if enabled and host is None:
        raise SegmentError("give the receiver's address to turn syslog on")
    owned = sorted(set(current["owned"]) | ({host} if enabled else set()), key=ipaddress.IPv4Address)
    setting = {"enabled": enabled, "host": host, "port": int(port), "owned": owned}
    await _update_fabric(nb, site, {"syslog": setting}, drop=("syslog",))
    return setting

