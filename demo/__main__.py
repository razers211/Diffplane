"""`python -m demo`: the demo collector. Serves on port 9108 the same metrics the collector would for
the fabrics in DEMO_FABRICS (default "example"), from made-up traffic (demo/sim.py), and writes
flows, switch logs and seen hosts into ClickHouse as the flows and syslog services and the
address reader would. On start it fills in four weeks of hourly traffic (Capacity, anomalies),
a week of flows and a month of seen hosts, once. Nothing talks to a network device.
"""

import asyncio
import logging
import os
import time
from datetime import datetime, timedelta, timezone

from prometheus_client import start_http_server
from prometheus_client.core import REGISTRY

from collector.metrics import FAST, FULL, FabricCollector
from demo import sim
from demo.model import load

log = logging.getLogger("demo")
TICK = 5            # counters, as the collector's 5 s poll
STATE_EVERY = 25    # state, control plane and hardware
MODEL_EVERY = 60    # the fabric read again from NetBox
HISTORY_DAYS, FLOW_DAYS, HOST_DAYS = 28, 7, 30


def _stamp(t: float, millis: bool = False) -> str:
    text = datetime.fromtimestamp(t, timezone.utc).strftime("%Y-%m-%d %H:%M:%S.%f")
    return text[:-3] if millis else text[:19]


async def backfill(sessions, clickhouse, models, now: float) -> None:
    """History the live loop cannot make up for: hourly traffic, flows and seen hosts. Skipped where
    a demo fabric already has it (a restart)."""
    from sqlalchemy import func, select
    from sqlalchemy.dialects.postgresql import insert

    from orchestrator import ipam
    from orchestrator.db import TrafficHour

    last_hour = now - now % sim.HOUR
    for model in models:
        inc, names = sim.incidents(model), sorted(model.switches)
        async with sessions() as session:
            have = (await session.execute(select(func.count()).select_from(TrafficHour)
                                          .where(TrafficHour.device.in_(names)))).scalar()
        if not have:
            rows = []
            for k in range(HISTORY_DAYS * 24, 0, -1):
                start = last_hour - k * sim.HOUR
                hour = datetime.fromtimestamp(start, timezone.utc)
                for (device, interface), (avg_in, p95_in, avg_out, p95_out) in sim.hourly(model, inc, start).items():
                    rows += [{"device": device, "interface": interface, "direction": "in", "hour": hour,
                              "avg_bps": avg_in, "p95_bps": p95_in},
                             {"device": device, "interface": interface, "direction": "out", "hour": hour,
                              "avg_bps": avg_out, "p95_bps": p95_out}]
            async with sessions() as session:
                for i in range(0, len(rows), 2000):
                    await session.execute(insert(TrafficHour).values(rows[i:i + 2000]).on_conflict_do_nothing())
                await session.commit()
            log.info("%s: %d hourly traffic rows filled in", model.fabric, len(rows))
        found = await clickhouse.rows("SELECT count() AS n FROM flows_raw WHERE site = {site:String}", site=model.fabric)
        if not int(found[0]["n"]):
            rows = []
            for k in range(FLOW_DAYS * 24 * 4, 0, -1):   # a quarter hour at a time
                t = now - k * 900
                rows += sim.flow_rows(model, inc, t, 900, _stamp(t))
            for i in range(0, len(rows), 20000):
                await clickhouse.insert(rows[i:i + 20000])
            log.info("%s: %d flow rows filled in", model.fabric, len(rows))
        found = await clickhouse.rows("SELECT count() AS n FROM ipam_hosts WHERE site = {site:String}", site=model.fabric)
        if not int(found[0]["n"]):
            rows = []
            for k in range(HOST_DAYS, 0, -1):
                day = datetime.fromtimestamp(now, timezone.utc) - timedelta(days=k)
                rows += sim.host_rows(model, day.strftime("%Y-%m-%d %H:%M:%S"), day.strftime("%Y-%m-%d"))
            await ipam.insert(clickhouse, rows)


def _shape(models) -> tuple:
    """What the history is made from: each fabric's segments and its switches' ports in use."""
    return tuple((m.fabric, tuple((g.name, str(g.gateway), tuple(g.ports)) for g in m.segments),
                  tuple((n, tuple(sorted(w.in_use))) for n, w in sorted(m.switches.items()))) for m in models)


async def run() -> None:
    from flows.store import ClickHouse
    from orchestrator import db, ipam
    from orchestrator.config import Settings
    from orchestrator.netbox import NetBoxClient
    from syslogs import store as syslog_store

    settings = Settings.from_env()
    fabrics = [f for f in os.environ.get("DEMO_FABRICS", "example").split(",") if f]
    nb = NetBoxClient(settings.netbox_url, settings.netbox_token, settings.netbox_timeout)
    sessions = db.make_sessionmaker(db.make_engine(settings.database_url, pooled=False))
    clickhouse = ClickHouse(os.environ.get("CLICKHOUSE_URL", "http://clickhouse:8123"),
                            os.environ.get("CLICKHOUSE_USER", "flows"), os.environ["CLICKHOUSE_PASSWORD"])
    collector = FabricCollector()
    REGISTRY.register(collector)
    start_http_server(int(os.environ.get("COLLECTOR_METRICS_PORT", 9108)))
    log.info("demo collector for %s on port 9108", ", ".join(fabrics))

    started, models, loaded, filled, shape, settled = time.time(), [], 0.0, False, None, False
    counters: dict[tuple[str, str], dict[str, int]] = {}
    last, last_state, last_hosts = time.time(), 0.0, 0.0
    while True:
        now = time.time()
        if now - loaded > MODEL_EVERY:
            try:
                # a fabric counts once demo.setup has routed a segment: the history is filled in once,
                # so a half-set-up fabric (switches active, nothing routed yet) would leave it empty
                models = [m for m in [await load(nb, f) for f in fabrics]
                          if m.switches and any(s.gateway for s in m.segments)]
                loaded = now
                collector.forget_others({name for m in models for name in m.switches})
                settled = shape == (shape := _shape(models))   # unchanged for a minute: setup is over
            except Exception:
                log.exception("reading the demo fabric failed; again in a minute")
                loaded = now
        if models and not filled and settled:
            try:
                for table in (ClickHouse.create(clickhouse), syslog_store.create(clickhouse), ipam.create(clickhouse)):
                    await table
                await backfill(sessions, clickhouse, models, now)
                filled = True
            except Exception:
                log.exception("filling in the history failed; trying again")
        state_due = now - last_state >= STATE_EVERY
        flows, logs = [], []
        for model in models:
            inc = sim.incidents(model)
            for (device, port), (in_bps, out_bps) in sim.rates(model, inc, now).items():
                c = counters.setdefault((device, port), {name: 0 for name in
                                                         ("in_octets", "out_octets", "in_errors", "out_errors",
                                                          "in_discards", "out_discards")})
                c["in_octets"] += int(in_bps * (now - last) / 8)
                c["out_octets"] += int(out_bps * (now - last) / 8)
                if inc.flap == (device, port) and sim.flapping_down(now):
                    c["in_errors"] += 3
                if inc.spike is not None and device in (inc.spike[0], model.switches[inc.spike[0]].peer) and sim.spiking(now):
                    c["out_discards"] += 40
            for sw in model.switches.values():
                kind = FULL if state_due else FAST
                collector.record_success(sw.name, sim.device_state(model, inc, sw, now, counters), kind, 0.4)
                if state_due:
                    collector.record_control(sw.name, sim.control(model, sw, started, now), 0.2)
                    # one group: the collector's two would each repeat every series
                    collector.record_hardware(sw.name, "environment", sim.hardware(model, inc, sw, now), 0.3)
            flows += sim.flow_rows(model, inc, now, now - last, _stamp(now))
            logs += sim.log_rows(model, inc, last, now, lambda t: _stamp(t, millis=True))
            if filled and now - last_hosts >= 300:
                await ipam.insert(clickhouse, sim.host_rows(model, _stamp(now), _stamp(now)[:10]))
        if filled and now - last_hosts >= 300:   # today's hosts right after the fill
            last_hosts = now
        if state_due:
            last_state = now
        try:   # nothing written before the fill: it only fills tables that are still empty
            if filled:
                await clickhouse.insert(flows)
                await syslog_store.insert(clickhouse, logs)
        except Exception:
            log.warning("ClickHouse not ready; this tick's flows and logs dropped")
        last = now
        await asyncio.sleep(TICK)


def main() -> None:
    logging.basicConfig(level=logging.INFO, format="%(asctime)s %(levelname)s %(name)s: %(message)s")
    asyncio.run(run())


if __name__ == "__main__":
    main()
