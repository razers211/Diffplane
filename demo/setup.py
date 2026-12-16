"""`python -m demo.setup [fabric]`: make the example fabric look lived in, for the demo.

Its switches become active with documentation addresses (198.51.100.11 onwards: nothing answers
there) and it gets three segments on the leaves' ports, two of them routed and peered. Run once
after the seed; a second run changes nothing. Host keys are never pinned, so nothing ever
connects to those addresses: the demo collector (`python -m demo`) makes up what they would report.
"""

import asyncio
import ipaddress
import sys

FIRST_ADDRESS = ipaddress.IPv4Interface("198.51.100.11/24")
SEGMENTS = (("web", 10500, 500), ("db", 10501, 501), ("backup", 10600, 600))
ATTACH = (("leaf1", "Eth-Trunk1", 10500, 500), ("leaf1", "Eth-Trunk1", 10501, 501),   # the pair's server trunk
          ("leaf3", "10GE1/0/3", 10500, None), ("leaf4", "10GE1/0/3", 10501, None),
          ("leaf4", "10GE1/0/4", 10600, None))


async def setup(fabric: str) -> list[str]:
    from orchestrator import db
    from orchestrator.config import Settings
    from orchestrator.intent_store import IntentStore
    from orchestrator.lifecycle import Lifecycle
    from orchestrator.netbox import NetBoxClient
    from orchestrator.routing import Routing
    from orchestrator.segments import SegmentError, Segments

    settings = Settings.from_env()
    nb = NetBoxClient(settings.netbox_url, settings.netbox_token, settings.netbox_timeout)
    engine = db.make_engine(settings.database_url, pooled=False)
    done = []
    try:
        await IntentStore(db.make_sessionmaker(engine)).start(nb)   # intent written here survives a restart
        devices = sorted(await nb.find("dcim/devices", site=fabric), key=lambda d: d["name"])
        for k, d in enumerate(devices):
            if (d.get("status") or {}).get("value") != "active":
                address = ipaddress.IPv4Interface(f"{FIRST_ADDRESS.ip + k}/{FIRST_ADDRESS.network.prefixlen}")
                await Lifecycle(nb).activate(d["name"], str(address))
                done.append(f"{d['name']} active at {address.ip}")
        segments, routing = Segments(nb), Routing(nb)
        known = {s["vni"] for s in await segments.all(fabric)}
        for name, vni, bd in SEGMENTS:
            if vni not in known:
                await segments.create(fabric, name, vni, bd)
                done.append(f"segment {name}")
        for device, port, vni, vid in ATTACH:
            try:
                await segments.attach(fabric, device, port, vni, vid)
                done.append(f"{port} of {device} carries {vni}")
            except SegmentError:   # attached by an earlier run
                pass
        current = {s["vni"]: s for s in await segments.all(fabric)}
        if not current[10500].get("routing"):
            await routing.set_routing(fabric, 10500, True)
            done.append("web routed")
        if not current[10501].get("routing"):
            await routing.set_routing(fabric, 10501, True, peers=[10500])
            done.append("db routed, peered with web")
    finally:
        await nb.aclose()
        await engine.dispose()
    return done


def main() -> int:
    fabric = sys.argv[1] if len(sys.argv) > 1 else "example"
    for line in asyncio.run(setup(fabric)):
        print(line)
    return 0


if __name__ == "__main__":
    sys.exit(main())
