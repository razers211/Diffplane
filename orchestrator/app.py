import hmac
import json
import logging
import os
import re
import sys
import time
from contextlib import asynccontextmanager
from datetime import datetime
from pathlib import Path
from urllib.parse import urlsplit

import asyncio

import httpx
from fastapi import Body, Cookie, Depends, FastAPI, Header, HTTPException, Query, Request, Response
from fastapi.responses import JSONResponse, RedirectResponse
from fastapi.staticfiles import StaticFiles
from pydantic import BaseModel, Field

from orchestrator.annet import AnnetError, AnnetRunner
from orchestrator import db, deploys, drift, hostkeys, jobs as diff_jobs, routing as rt, segments as segs
from orchestrator import faceplate as fp, imports as imp, overrides, routes as rv
from orchestrator import (alerting, backups, dci, drafts, images, intent_snapshots, microseg, port_settings, protection,
                          ospf_auth, qos, snmp_access, snmp_passwords, switch_login, upgrades)
from orchestrator.access import Access
from orchestrator.directory import Directory
from orchestrator.first_setup import FirstSetup
from orchestrator.platform_settings import PlatformSettings
from orchestrator import fabric_build, fabric_delete, fabric_new, fabric_ntp, inventory as inv, ztp as zt, lifecycle as life, locations as loc, routing_import, routing_intent, trunks as trk
from orchestrator.auth import audit, role_allows
from orchestrator.auth import COOKIE, Accounts, Throttle, session_ttl
from orchestrator.config import Settings
from orchestrator.migrate import upgrade
from orchestrator.redact import redact
from orchestrator.netbox import ANNET_SUPPORTED_MINOR_VERSIONS, NetBoxClient, NetBoxError
from orchestrator.prometheus import PrometheusClient, PrometheusError
from orchestrator import switch_inventory, timing, topology
from seed import ports as seed_ports

# A device counts as collected if its last successful poll is at most this old (seconds).
COLLECTED_MAX_AGE = 120



@asynccontextmanager
async def lifespan(app: FastAPI):
    settings = Settings.from_env()
    app.state.netbox = NetBoxClient(
        settings.netbox_url, settings.netbox_token, settings.netbox_timeout
    )
    guard = hostkeys.Guard(app.state.netbox)
    app.state.annet = AnnetRunner(before_connect=guard)
    if guard.path:   # for manual `annet` runs in the container too; refreshed before every run
        try:
            await hostkeys.write_known_hosts(app.state.netbox, Path(guard.path))
        except NetBoxError as exc:
            print(f"cannot write {guard.path} yet: {exc}", file=sys.stderr)
    app.state.prometheus = PrometheusClient(settings.prometheus_url) if settings.prometheus_url else None
    from flows.store import ClickHouse   # the flows pages read what the flows service writes
    app.state.clickhouse = ClickHouse(os.environ.get("CLICKHOUSE_URL", "http://clickhouse:8123"),
                                      os.environ.get("CLICKHOUSE_USER", "flows"), os.environ["CLICKHOUSE_PASSWORD"]) \
        if os.environ.get("CLICKHOUSE_PASSWORD") else None
    app.state.imports = imp.Imports()   # import sessions: in memory only, they hold running configs
    app.state.jobs = app.state.accounts = app.state.deploys = app.state.drift = app.state.importer = None
    app.state.backups = app.state.backup_scheduler = app.state.snapshots = None
    app.state.settings = app.state.images = app.state.upgrades = app.state.drafts = app.state.snmp_passwords = None
    app.state.events = app.state.event_watcher = app.state.rollups = app.state.anomalies = None
    engine = None
    if settings.database_url:
        await asyncio.to_thread(upgrade, settings.database_url)
        engine = db.make_engine(settings.database_url)
        sessions = db.make_sessionmaker(engine)
        app.state.jobs = diff_jobs.DiffJobs(sessions, app.state.annet, app.state.netbox)
        app.state.accounts = Accounts(sessions, directory=Directory())   # AD and RADIUS sign-in
        # GUI settings over the .env defaults, before anything below reads them.
        app.state.settings = PlatformSettings(sessions)
        app.state.images = images.ImageStore(sessions)   # switch software
        await app.state.settings.load()
        if problem := await alerting.apply(app.state.settings.env):   # Alertmanager's receiver from the settings
            print(f"alerts: {problem}", file=sys.stderr, flush=True)
        verifier = deploys.Verifier(app.state.annet, app.state.prometheus, app.state.netbox)
        app.state.deploys = deploys.DeployJobs(sessions, app.state.annet, app.state.netbox, verifier)
        app.state.importer = routing_import.RoutingImporter(app.state.netbox, app.state.annet, sessions)
        app.state.jobs.importer = app.state.deploys.importer = app.state.importer
        app.state.backups = backups.Backups(sessions, app.state.annet, app.state.netbox)
        app.state.deploys.backups = app.state.backups
        app.state.snapshots = intent_snapshots.IntentSnapshots(sessions, app.state.netbox)
        app.state.deploys.snapshots = app.state.snapshots
        app.state.drafts = drafts.Drafts(sessions, app.state.netbox, app)   # staged changes
        app.state.deploys.drafts, app.state.deploys.draft_patches = app.state.drafts, drafts.subprocess_patches
        from orchestrator import checks as fabric_checks
        app.state.deploys.checker = lambda site, nb=None: fabric_checks.check_fabric(
            nb or app.state.netbox, app.state.prometheus, site)
        if problem := app.state.backups.problem():
            print(f"backups: {problem}", file=sys.stderr, flush=True)
        app.state.backup_scheduler = backups.BackupScheduler(app.state.backups)
        app.state.backup_scheduler.start()
        await app.state.jobs.recover()
        await app.state.deploys.recover()
        app.state.upgrades = upgrades.UpgradeJobs(app.state.deploys, app.state.images)
        await app.state.upgrades.recover()
        app.state.snmp_passwords = snmp_passwords.PasswordJobs(app.state.deploys, rv.RouteReader(app.state.netbox))
        await app.state.snmp_passwords.recover()
        await snmp_passwords.load(sessions)
        await ospf_auth.load(sessions)
        await switch_login.load(sessions)
        app.state.deploys.reader = app.state.snmp_passwords.reader
        app.state.windows = deploys.WindowScheduler(app.state.deploys, app.state.upgrades)
        app.state.windows.start()
        app.state.drift = drift.DriftScheduler(app.state.jobs)
        app.state.drift.start()
        from orchestrator import events as timeline
        app.state.events = timeline.EventStore(sessions)
        app.state.deploys.events = app.state.upgrades.events = app.state.events   # change windows on the timeline
        if app.state.prometheus is not None:
            app.state.event_watcher = timeline.EventWatcher(app.state.events, app.state.netbox, app.state.prometheus,
                                                            lambda: _drift_report(app.state.jobs, app.state.netbox),
                                                            COLLECTED_MAX_AGE)
            app.state.event_watcher.start()
            from orchestrator import capacity
            app.state.rollups = capacity.Rollups(sessions, app.state.netbox, app.state.prometheus)
            app.state.rollups.start()
            from orchestrator import anomaly
            app.state.anomalies = anomaly.Anomalies(sessions, app.state.netbox, app.state.prometheus)
            app.state.anomalies.start()
        app.state.inventory_sweep = switch_inventory.Sweep(sessions, app.state.netbox)
        app.state.inventory_sweep.start()
    app.state.setup = FirstSetup()
    app.state.throttle = Throttle()   # failed sign-ins per client address
    await app.state.setup.start(app.state.accounts)   # no account yet: a setup code in the log
    # ZTP: keeps dnsmasq's files in step with NetBox and reports switches that came up.
    app.state.ztp = zt.ZtpWatcher(app.state.netbox) if os.environ.get("ZTP_DIR") else None
    if app.state.ztp is not None:
        app.state.ztp.start()
    yield
    if app.state.ztp is not None:
        await app.state.ztp.stop()
        await app.state.inventory_sweep.stop()
    if app.state.drift is not None:
        await app.state.drift.stop()
    if getattr(app.state, "windows", None) is not None:
        await app.state.windows.stop()
    if app.state.event_watcher is not None:
        await app.state.event_watcher.stop()
    if app.state.rollups is not None:
        await app.state.rollups.stop()
    if app.state.anomalies is not None:
        await app.state.anomalies.stop()
    if app.state.backup_scheduler is not None:
        await app.state.backup_scheduler.stop()
    if engine is not None:
        await engine.dispose()
    await app.state.netbox.aclose()
    if app.state.prometheus:
        await app.state.prometheus.aclose()
    if app.state.clickhouse is not None:
        await app.state.clickhouse.aclose()


# Requests that act on the live platform even in draft mode: sign-in, jobs and change sets.
LIVE_IN_DRAFT_MODE = ("/auth", "/deploy-jobs", "/upgrade-jobs", "/snmp-password-jobs", "/diff-jobs", "/fabrics/{site}/change-sets")


async def _draft_scope(request: Request) -> None:
    """In draft mode the GUI sends `X-Change-Set` with every request: reads come from the change
    set's copy (get_netbox) and intent writes are saved in it (_intent_unfrozen). Any other write would
    change the live platform behind the draft's back, so it is refused."""
    if request.method in ("GET", "HEAD") or drafts.HEADER not in request.headers or drafts.REPLAY.get() is not None:
        return
    route = request.scope.get("route")
    path = getattr(route, "path", "")
    if path.startswith(LIVE_IN_DRAFT_MODE) or any(d.dependency is _intent_unfrozen for d in getattr(route, "dependencies", [])):
        return
    raise HTTPException(status_code=400, detail="this cannot be saved in a draft for a window: go back to live to do it")


app = FastAPI(title="Diffplane orchestrator", lifespan=lifespan, dependencies=[Depends(_draft_scope)])


@app.exception_handler(drafts.Staged)
async def staged(_: Request, exc: drafts.Staged) -> JSONResponse:
    """An intent write saved in a change set: accepted, not applied."""
    return JSONResponse(status_code=202, content={"change_set": exc.change_set, "step": exc.step, "result": exc.result})

UNTIMED = ("/health", "/metrics", "/ui")


@app.middleware("http")
async def request_timing(request: Request, call_next):
    """One log line per API request: total time and its NetBox, Annet and Prometheus parts
    (orchestrator/timing.py), also sent as a Server-Timing header; and the request's NetBox
    read cache."""
    if request.url.path.startswith(UNTIMED):
        return await call_next(request)
    tally = timing.Tally()
    token = timing.current.set(tally)
    shared = timing.shared.set(request.method == "GET")
    start = time.perf_counter()
    try:
        response = await call_next(request)
    finally:
        tally.open = False   # tasks this request started keep the variable, not the cache
        timing.current.reset(token)
        timing.shared.reset(shared)
    total = time.perf_counter() - start
    response.headers["Server-Timing"] = tally.header(total)
    query = f"?{request.url.query}" if request.url.query else ""
    print(f"timing: {request.method} {request.url.path}{query} {response.status_code} {total * 1000:.0f}ms "
          f"{tally.summary()}".rstrip(), file=sys.stderr, flush=True)
    return response


SECURITY_HEADERS = {
    "Content-Security-Policy": "default-src 'self'; script-src 'self'; style-src 'self' 'unsafe-inline'; "
                               "img-src 'self' data: blob:; font-src 'self' data:; connect-src 'self'; "
                               "object-src 'none'; base-uri 'self'; form-action 'self'; frame-ancestors 'none'",
    "Strict-Transport-Security": "max-age=31536000",
    "X-Content-Type-Options": "nosniff",
    "X-Frame-Options": "DENY",
    "Referrer-Policy": "no-referrer",
    "Cross-Origin-Opener-Policy": "same-origin",
}
UNSAFE_METHODS = ("POST", "PUT", "PATCH", "DELETE")


@app.middleware("http")
async def same_origin_and_headers(request: Request, call_next):
    """A state-changing request whose browser says it comes from another site is refused (CSRF;
    on top of the SameSite=Strict cookie); every answer carries the security headers."""
    origin = request.headers.get("origin")
    if request.method in UNSAFE_METHODS and origin is not None \
            and urlsplit(origin).netloc != request.headers.get("host"):
        response = JSONResponse(status_code=403, content={"detail": "cross-site request refused"})
    else:
        response = await call_next(request)
    for name, value in SECURITY_HEADERS.items():
        response.headers.setdefault(name, value)
    return response


async def get_netbox(request: Request) -> NetBoxClient:
    if (replay := drafts.REPLAY.get()) is not None and replay.netbox is not None:
        return replay.netbox   # a change set's step tried on its copy
    header = request.headers.get(drafts.HEADER)
    if header is not None and request.method in ("GET", "HEAD") and getattr(request.app.state, "drafts", True):
        try:   # draft mode: the fabric as the change set would make it
            return await _resolved(request, get_drafts).copy(_change_set_number(header))
        except drafts.DraftError as exc:
            raise HTTPException(status_code=404, detail=str(exc))
    return request.app.state.netbox


def _change_set_number(header: str) -> int:
    if not header.isdigit():
        raise HTTPException(status_code=400, detail=f"{drafts.HEADER} must be a change set number")
    return int(header)


async def _netbox(request: Request) -> NetBoxClient:
    """get_netbox outside FastAPI's solver."""
    value = _resolved(request, get_netbox)
    return await value if asyncio.iscoroutine(value) else value


def get_annet(request: Request) -> AnnetRunner:
    return request.app.state.annet


def get_prometheus(request: Request) -> PrometheusClient | None:
    return request.app.state.prometheus


def _needs_database(value):
    if value is None:
        raise HTTPException(status_code=503, detail="platform database is not configured (DATABASE_URL)")
    return value


def get_jobs(request: Request) -> diff_jobs.DiffJobs:
    return _needs_database(request.app.state.jobs)


def get_accounts(request: Request) -> Accounts:
    return _needs_database(request.app.state.accounts)


def get_drift(request: Request) -> drift.DriftScheduler | None:
    return getattr(request.app.state, "drift", None)   # None: no database, no scheduler


def get_deploys(request: Request) -> deploys.DeployJobs:
    return _needs_database(request.app.state.deploys)


def get_upgrades(request: Request) -> upgrades.UpgradeJobs:
    return _needs_database(request.app.state.upgrades)


def get_password_jobs(request: Request) -> snmp_passwords.PasswordJobs:
    return _needs_database(request.app.state.snmp_passwords)


def get_segments(netbox: NetBoxClient = Depends(get_netbox)) -> segs.Segments:
    return segs.Segments(netbox)


def get_routing(netbox: NetBoxClient = Depends(get_netbox)) -> rt.Routing:
    return rt.Routing(netbox)


async def current_account(
    session: str | None = Cookie(default=None, alias=COOKIE),
    accounts: Accounts = Depends(get_accounts),
) -> db.User:
    """The logged-in user; every endpoint except /health, /auth/login and /setup needs one
    (/metrics takes Prometheus' token instead)."""
    if (replay := drafts.REPLAY.get()) is not None:
        return replay.account   # a change set's step, replayed as its author
    user = await accounts.user_for(session)
    if user is None:
        raise HTTPException(status_code=401, detail="login required")
    return user


async def current_user(account: db.User = Depends(current_account)) -> str:
    return account.username


def require(role: str):
    """A route dependency: the logged-in user's role is at least `role` (viewer < operator < approver < admin)."""
    async def check(account: db.User = Depends(current_account)) -> None:
        if not role_allows(account.role, role):
            raise HTTPException(status_code=403, detail=f"needs the {role} role (you are {account.role})")
    return Depends(check)


def _resolved(request: Request, getter):
    """A dependency's value outside FastAPI's solver (tests override the getters)."""
    override = request.app.dependency_overrides.get(getter)
    return override() if override else getter(request)


def get_access(account: db.User = Depends(current_account)) -> Access:
    return Access.of(account)


# Requests that cannot name a fabric of their own: creating, importing, the inventory.
_NO_FABRIC = ("/imports", "/fabrics", "/fabrics/address-plan", "/inventory")
# Fabric-wide reads and job requests that a limited account must aim at one of its fabrics.
_ONE_FABRIC = {("GET", "/topology"), ("GET", "/overview"), ("GET", "/traffic"),
               ("POST", "/diff-jobs"), ("POST", "/deploy-jobs")}


async def _named(request: Request, route: str) -> tuple[set[str], list[str]]:
    """The fabrics and switches a request names (path, query, body)."""
    try:   # JSON bodies only: an image upload is a stream of hundreds of megabytes
        body = await request.json() if request.method in ("POST", "PUT", "PATCH") and \
            request.headers.get("content-type", "").startswith("application/json") and await request.body() else None
    except ValueError:
        body = None
    body = body if isinstance(body, dict) else {}
    sites = {s for s in (request.path_params.get("site"), request.query_params.get("site"), body.get("site"))
             if isinstance(s, str) and s}
    devices = [d for d in [body.get("device")] + list(body.get("devices") or []) if isinstance(d, str)]
    if route.startswith("/devices/{name}"):
        devices.append(request.path_params["name"])
    return sites, devices


async def _fabric_guard(request: Request, access: Access = Depends(get_access)) -> None:
    """A limited account reaches only its fabrics: every fabric a request names (path,
    query, body, a device's or a job's) must be one of them. Lists are filtered by their endpoints."""
    if not access.limited:
        return
    route = getattr(request.scope.get("route"), "path", request.url.path)
    method = request.method
    if route.startswith("/imports") or (method != "GET" and (route in _NO_FABRIC or route.startswith("/inventory"))):
        raise HTTPException(status_code=403, detail="your account is limited to some fabrics: creating or importing "
                                                    "fabrics and changing the inventory is for approvers and admins")
    sites, devices = await _named(request, route)
    if (method, route) in _ONE_FABRIC and not sites and not devices:
        raise HTTPException(status_code=400, detail="choose one of your fabrics")
    netbox = await _netbox(request)
    for name in devices:
        try:
            device = await netbox.find_one("dcim/devices", name=name)
        except NetBoxError as exc:
            raise HTTPException(status_code=503, detail=str(exc))
        if device is None or not access.sees(_slug(device.get("site"))):
            raise HTTPException(status_code=404, detail=f"no switch {name!r} in your fabrics")
    if "job_id" in request.path_params:
        jobs = _resolved(request, get_deploys if route.startswith("/deploy-jobs") else get_jobs)
        async with jobs.sessions() as session:
            job = await session.get(db.Job, int(request.path_params["job_id"]))
        # A drift run spans every fabric: its diff is shown with only this account's switches.
        if job is not None and not (job.site is None and job.kind != "deploy") and not access.sees(job.site):
            raise HTTPException(status_code=404, detail=f"job {job.id} not found")
    for site in sites:
        if not access.sees(site):
            raise HTTPException(status_code=403, detail=f"{site} is not one of your fabrics")


async def _logged_in(user: str = Depends(current_user), _: None = Depends(_fabric_guard)) -> str:
    return user


async def _visible_devices(netbox: NetBoxClient, access: Access) -> set[str] | None:
    """The switches of a limited account's fabrics; None: every switch."""
    if not access.limited:
        return None
    found = await asyncio.gather(*(netbox.find("dcim/devices", site=site) for site in access.fabrics))
    return {d["name"] for devices in found for d in devices}


# On route decorators, so the login and role are checked before any other dependency; also the
# fabrics of a limited account.
LOGIN = Depends(_logged_in)          # any role: read only
OPERATE = require("operator")        # intent changes, diff jobs, deploy requests
APPROVE = require("approver")        # approving deploys
ADMIN = require("admin")             # accounts, settings, fabric deletion


def _slug(value) -> str | None:
    if isinstance(value, dict):
        return value.get("value") or value.get("slug") or value.get("name")
    return value


@app.get("/health")
async def health(response: Response, netbox: NetBoxClient = Depends(get_netbox)) -> dict:
    try:
        status = await netbox.status()
    except NetBoxError as exc:
        response.status_code = 503
        return {"status": "error", "netbox": {"ok": False, "error": str(exc)}}

    if status.minor_version not in ANNET_SUPPORTED_MINOR_VERSIONS:
        response.status_code = 503
        return {
            "status": "error",
            "netbox": {
                "ok": False,
                "version": status.version,
                "error": f"NetBox {status.version} is not supported by Annet's NetBox adapter",
            },
        }

    return {
        "status": "ok",
        "netbox": {
            "ok": True,
            "version": status.version,
            "rq_workers_running": status.rq_workers_running,
        },
    }


@app.get("/devices/{name}/config", dependencies=[LOGIN])
async def device_config(
    name: str,
    netbox: NetBoxClient = Depends(get_netbox),
    annet: AnnetRunner = Depends(get_annet),
) -> dict:
    """Generated config for one device (`annet gen`). Read-only: nothing is fetched or deployed."""
    try:
        device = await netbox.find_one("dcim/devices", name=name)
    except NetBoxError as exc:
        raise HTTPException(status_code=503, detail=str(exc))
    if device is None:
        raise HTTPException(status_code=404, detail=f"device {name!r} not found in NetBox")
    try:
        config = await annet.gen(name)
    except AnnetError as exc:
        raise HTTPException(status_code=500, detail=str(exc))
    return {"device": name, "config": redact(config)}


@app.get("/devices", dependencies=[LOGIN])
async def devices(site: str | None = None, netbox: NetBoxClient = Depends(get_netbox),
                  access: Access = Depends(get_access)) -> list[dict]:
    """Devices from NetBox, optionally for one fabric (site slug)."""
    try:
        found = await netbox.find("dcim/devices", **({"site": site} if site else {}))
    except NetBoxError as exc:
        raise HTTPException(status_code=503, detail=str(exc))
    names = {d["id"]: d["name"] for d in found}
    return sorted(
        (
            {
                "name": d["name"],
                "site": _slug(d.get("site")),
                "role": _slug(d.get("role")),
                "status": _slug(d.get("status")),
                "primary_ip": (d.get("primary_ip4") or {}).get("address"),
                **loc.placement(d),
                # Host keys pinned: nothing connects to an active device until they are.
                "pinned": bool((d.get("custom_fields") or {}).get(hostkeys.FIELD)),
                "meth_mac": (d.get("custom_fields") or {}).get(inv.MAC_FIELD),
                # M-LAG peer (the Ports page asks for both switches at once)
                "peer": names.get(((d.get("custom_fields") or {}).get("mlag_peer") or {}).get("id")),
            }
            for d in found if _slug(d.get("site")) != inv.SITE   # not in a fabric
            and access.sees(_slug(d.get("site")))
        ),
        key=lambda d: d["name"],
    )


@app.get("/topology", dependencies=[LOGIN])
async def get_topology(
    site: str | None = None,
    netbox: NetBoxClient = Depends(get_netbox),
    prometheus: PrometheusClient | None = Depends(get_prometheus),
) -> dict:
    """NetBox cabling checked against LLDP (see orchestrator/topology.py)."""
    scope = {"site": site} if site else {}
    try:
        # One fabric: its whole interface list, the read health and the event watcher already share
        #, cut to the cabled ones here.
        found, interfaces = await asyncio.gather(
            netbox.find("dcim/devices", **scope),
            netbox.find("dcim/interfaces", **scope) if site else netbox.find("dcim/interfaces", cabled="true"))
        interfaces = [i for i in interfaces if i.get("cable")]
    except NetBoxError as exc:
        raise HTTPException(status_code=503, detail=str(exc))

    devices = [
        topology.Device(
            name=d["name"], site=_slug(d.get("site")), role=_slug(d.get("role")), status=_slug(d.get("status"))
        )
        for d in found if _slug(d.get("site")) != inv.SITE
    ]
    cables = [
        ((i["device"]["name"], i["name"]), (peer["device"]["name"], peer["name"]))
        for i in interfaces
        if i.get("link_peers_type") == "dcim.interface"
        for peer in i.get("link_peers") or []
    ]

    telemetry_status = {"ok": False, "error": "Prometheus is not configured"}
    telemetry = topology.Telemetry()
    if prometheus is not None:
        try:
            telemetry = await prometheus.telemetry(COLLECTED_MAX_AGE)
            telemetry_status = {"ok": True, "error": None}
        except PrometheusError as exc:
            telemetry_status = {"ok": False, "error": str(exc)}

    return {**topology.build(devices, cables, telemetry), "telemetry": telemetry_status}


@app.get("/devices/{name}/interfaces", dependencies=[LOGIN])
async def device_interfaces(name: str, prometheus: PrometheusClient | None = Depends(get_prometheus)) -> dict:
    """Per interface: oper status, traffic in bits/s (last two samples, physical ports), errors and
    discards (last 5 minutes), from the collector's counters in Prometheus."""
    if prometheus is None:
        raise HTTPException(status_code=503, detail="Prometheus is not configured")
    try:
        _, _, oper = await prometheus.device_state(name)
        traffic = await prometheus.interface_traffic(name)
    except PrometheusError as exc:
        raise HTTPException(status_code=503, detail=str(exc))
    names = sorted(set(oper) | set(traffic), key=topology.port_key)
    return {
        "device": name,
        "interfaces": [{"interface": n, "oper_up": oper.get(n), **traffic.get(n, {})} for n in names],
    }


@app.get("/overview", dependencies=[LOGIN])
async def overview(site: str | None = None, netbox: NetBoxClient = Depends(get_netbox),
                   prometheus: PrometheusClient | None = Depends(get_prometheus)) -> dict:
    """What only Prometheus knows, for the overview page: alerts firing now and the busiest
    physical ports of the fabric's active devices, with 15 minutes of history. Devices, drift and
    deploys come from their own endpoints."""
    try:
        found = await netbox.find("dcim/devices", **({"site": site} if site else {}))
    except NetBoxError as exc:
        raise HTTPException(status_code=503, detail=str(exc))
    names = {d["name"] for d in found}
    active = sorted(d["name"] for d in found if _slug(d.get("status")) == "active")
    if prometheus is None:
        return {"alerts": [], "ports": [], "control": [], "telemetry": {"ok": False, "error": "Prometheus is not configured"}}
    from orchestrator import controlplane

    try:
        alerts = [a for a in await prometheus.firing_alerts() if a["device"] is None or a["device"] in names]
        ports = await prometheus.busiest_ports(active)
        # Control-plane problems: peers down, heartbeat lost, planned partners aside.
        control = [p for p in await controlplane.fabric_problems(netbox, prometheus, site) if p["device"] in names]
    except PrometheusError as exc:
        return {"alerts": [], "ports": [], "control": [], "telemetry": {"ok": False, "error": str(exc)}}
    return {"alerts": alerts, "ports": ports, "control": control, "telemetry": {"ok": True, "error": None}}


@app.get("/traffic", dependencies=[LOGIN])
async def fabric_traffic(site: str | None = None, netbox: NetBoxClient = Depends(get_netbox),
                         prometheus: PrometheusClient | None = Depends(get_prometheus)) -> dict:
    """In/out bits per second now on every physical port of the fabric's active devices, for the
    topology map's traffic view."""
    try:
        found = await netbox.find("dcim/devices", **({"site": site} if site else {}))
    except NetBoxError as exc:
        raise HTTPException(status_code=503, detail=str(exc))
    active = sorted(d["name"] for d in found if _slug(d.get("status")) == "active")
    if prometheus is None:
        return {"interfaces": {}, "telemetry": {"ok": False, "error": "Prometheus is not configured"}}
    try:
        return {"interfaces": await prometheus.fabric_traffic(active), "telemetry": {"ok": True, "error": None}}
    except PrometheusError as exc:
        return {"interfaces": {}, "telemetry": {"ok": False, "error": str(exc)}}


@app.get("/devices/{name}/control-plane", dependencies=[LOGIN])
async def device_control_plane(name: str, netbox: NetBoxClient = Depends(get_netbox),
                               prometheus: PrometheusClient | None = Depends(get_prometheus)) -> dict:
    """BGP and EVPN peers, OSPF neighbours, M-LAG, VXLAN tunnels, route and MAC counts of one switch,
    as the collector last read them (every 30 s)."""
    from orchestrator import controlplane

    if prometheus is None:
        raise HTTPException(status_code=503, detail="Prometheus is not configured")
    try:
        return await controlplane.control_plane(netbox, prometheus, name)
    except PrometheusError as exc:
        raise HTTPException(status_code=503, detail=str(exc))
    except NetBoxError as exc:
        raise HTTPException(status_code=503, detail=str(exc))


@app.get("/devices/{name}/hardware", dependencies=[LOGIN])
async def device_hardware(name: str, netbox: NetBoxClient = Depends(get_netbox),
                          prometheus: PrometheusClient | None = Depends(get_prometheus)) -> dict:
    """Optics, fans, power, CPU, memory and temperatures of one switch, as the collector last read them
    (each group every 50 s), with problems; an optic's level counts only on a port in use."""
    from orchestrator import hardware

    if prometheus is None:
        raise HTTPException(status_code=503, detail="Prometheus is not configured")
    try:
        return await hardware.device_hardware(netbox, prometheus, name)
    except PrometheusError as exc:
        raise HTTPException(status_code=503, detail=str(exc))
    except NetBoxError as exc:
        raise HTTPException(status_code=503, detail=str(exc))
    except segs.SegmentError as exc:
        raise HTTPException(status_code=404, detail=str(exc))


@app.get("/devices/{name}/history", dependencies=[LOGIN])
async def interface_history(name: str, interface: str, minutes: int = 60,
                            prometheus: PrometheusClient | None = Depends(get_prometheus)) -> dict:
    """One physical port's traffic over the last `minutes` (15 to 1440), for the device page's chart."""
    if prometheus is None:
        raise HTTPException(status_code=503, detail="Prometheus is not configured")
    if not 15 <= minutes <= 1440:
        raise HTTPException(status_code=400, detail="minutes is 15 to 1440")
    try:
        return {"device": name, "interface": interface, "minutes": minutes,
                **await prometheus.interface_history(name, interface, minutes)}
    except PrometheusError as exc:
        status = 400 if "invalid" in str(exc) else 503
        raise HTTPException(status_code=status, detail=str(exc))


@app.post("/diff-jobs", status_code=202, dependencies=[LOGIN, OPERATE])
async def start_diff_job(
    site: str | None = Body(default=None),
    devices: list[str] | None = Body(default=None),
    jobs: diff_jobs.DiffJobs = Depends(get_jobs), user: str = Depends(current_user),
) -> dict:
    """Run `annet diff` on active devices (of a fabric, or listed). Read-only on devices."""
    try:
        job_id = await jobs.start(site=site, devices=devices, requested_by=user)
    except diff_jobs.JobError as exc:
        raise HTTPException(status_code=400, detail=str(exc))
    except NetBoxError as exc:
        raise HTTPException(status_code=503, detail=str(exc))
    return {"id": job_id}


@app.get("/diff-jobs", dependencies=[LOGIN])
async def list_diff_jobs(limit: int = 20, jobs: diff_jobs.DiffJobs = Depends(get_jobs),
                         access: Access = Depends(get_access), user: str = Depends(current_user)) -> list[dict]:
    found = await diff_jobs.list_jobs(jobs.sessions, min(max(limit, 1), 200))
    # A limited account: its fabrics' jobs, and the switch checks it started itself.
    return [j for j in found if access.sees(j["site"]) or (j["site"] is None and j.get("requested_by") == user)] \
        if access.limited else found


@app.get("/diff-jobs/{job_id}", dependencies=[LOGIN])
async def get_diff_job(job_id: int, jobs: diff_jobs.DiffJobs = Depends(get_jobs),
                       access: Access = Depends(get_access), netbox: NetBoxClient = Depends(get_netbox)) -> dict:
    job = await diff_jobs.get_job(jobs.sessions, job_id)
    if job is None:
        raise HTTPException(status_code=404, detail=f"job {job_id} not found")
    if access.limited and job["site"] is None:   # a drift run or a switch list: only this account's switches
        mine = await _visible_devices(netbox, access)
        job["snapshots"] = [s for s in job["snapshots"] if s["device"] in mine]
        job.update(devices=len(job["snapshots"]), changed=sum(1 for s in job["snapshots"] if s["has_changes"]),
                   errors=sum(1 for s in job["snapshots"] if s["status"] == "error"))
    return job


@app.get("/devices/{name}/diff", dependencies=[LOGIN])
async def device_latest_diff(name: str, jobs: diff_jobs.DiffJobs = Depends(get_jobs),
) -> dict:
    """The device's most recent finished diff snapshot."""
    snap = await diff_jobs.latest_snapshot(jobs.sessions, name)
    if snap is None:
        raise HTTPException(status_code=404, detail=f"no diff for {name!r} yet")
    return snap


# -- drift ------------------------------------------------------------------------

async def _drift_report(jobs: diff_jobs.DiffJobs, netbox: NetBoxClient) -> list[dict]:
    try:
        devices = await netbox.find("dcim/devices", status="active", has_primary_ip="true")
    except NetBoxError as exc:
        raise HTTPException(status_code=503, detail=str(exc))
    return await drift.drift_report(jobs, devices)


@app.get("/drift", dependencies=[LOGIN])
async def drift_status(
    jobs: diff_jobs.DiffJobs = Depends(get_jobs), netbox: NetBoxClient = Depends(get_netbox),
    scheduler: drift.DriftScheduler | None = Depends(get_drift), access: Access = Depends(get_access),
) -> dict:
    """Each active device's latest diff (in sync, out of sync, error, unknown) and the schedule."""
    state = scheduler.state if scheduler else None
    return {
        "scheduler": None if state is None else {
            "interval_seconds": state.interval,
            "last_started": state.last_started,
            "last_job_id": state.last_job_id,
            "last_skip": state.last_skip,
            "next_run": state.next_run,
        },
        "devices": [d for d in await _drift_report(jobs, netbox) if access.sees(d["site"])],
    }


async def _metrics_token(authorization: str | None = Header(default=None)) -> None:
    """Prometheus' scrape: `Authorization: Bearer <METRICS_TOKEN>`. No token set: refused."""
    expected = os.environ.get("METRICS_TOKEN", "")
    if not expected or not hmac.compare_digest((authorization or "").encode(), f"Bearer {expected}".encode()):
        raise HTTPException(status_code=401, detail="metrics token required", headers={"WWW-Authenticate": "Bearer"})


@app.get("/metrics", include_in_schema=False, dependencies=[Depends(_metrics_token)])
async def metrics(
    request: Request, jobs: diff_jobs.DiffJobs = Depends(get_jobs), netbox: NetBoxClient = Depends(get_netbox),
    scheduler: drift.DriftScheduler | None = Depends(get_drift),
) -> Response:
    """Drift, ports in use, what is planned and traffic anomalies and flapping links
    for Prometheus, which sends the metrics token; no diffs in it."""
    from orchestrator import controlplane

    timing.shared.set(True)   # scraped every 30 s by each server's Prometheus
    report = await _drift_report(jobs, netbox)
    body = drift.metrics(report, scheduler.state if scheduler else None)
    try:
        body += fp.in_use_metrics(await fp.ports_in_use(netbox, sorted(r["device"] for r in report)))
    except (NetBoxError, segs.SegmentError):   # drift still exported; optic alerts wait for the next scrape
        pass
    try:
        body += await controlplane.planned_metrics(netbox)   # planned partners never alarm
    except NetBoxError:
        pass
    if (anomalies := getattr(request.app.state, "anomalies", None)) is not None:
        body += anomalies.metrics()
    return Response(body, media_type="text/plain; version=0.0.4")


# -- login ------------------------------------------------------------------------------

def _set_session_cookie(response: Response, token: str) -> None:
    # Secure unless COOKIE_SECURE=false (only plain-HTTP test clients need that).
    response.set_cookie(
        COOKIE, token, max_age=int(session_ttl().total_seconds()), httponly=True, samesite="strict",
        secure=os.environ.get("COOKIE_SECURE", "true").lower() != "false",
    )


@app.post("/auth/login")
async def login(
    request: Request,
    response: Response,
    username: str = Body(),
    password: str = Body(),
    accounts: Accounts = Depends(get_accounts),
) -> dict:
    throttle: Throttle | None = getattr(request.app.state, "throttle", None)
    client = request.client.host if request.client else "?"
    if throttle is not None and (wait := throttle.wait(client, time.monotonic())):
        raise HTTPException(status_code=429, detail="too many failed sign-ins: try again later",
                            headers={"Retry-After": str(int(wait) + 1)})
    token = await accounts.login(username, password)
    if token is None:
        if throttle is not None:
            throttle.failed(client, time.monotonic())
        raise HTTPException(status_code=401, detail="wrong username or password")
    _set_session_cookie(response, token)
    user = await accounts.user_for(token)
    return {"username": user.username if user else username, "role": user.role if user else None,
            "fabrics": Access.of(user).fabrics if user else None}


def get_setup(request: Request) -> FirstSetup:
    return request.app.state.setup


@app.get("/setup")
async def setup_needed(setup: FirstSetup = Depends(get_setup), accounts: Accounts = Depends(get_accounts)) -> dict:
    """Whether the platform has no account yet (no login needed: the login page asks)."""
    return {"needed": await setup.needed(accounts)}


@app.post("/setup")
async def first_admin(
    response: Response, code: str = Body(), username: str = Body(), password: str = Body(),
    setup: FirstSetup = Depends(get_setup), accounts: Accounts = Depends(get_accounts),
) -> dict:
    """The first admin, with the setup code from the orchestrator's log; signs them in."""
    try:
        await setup.claim(accounts, code, username, password)
    except PermissionError as exc:
        raise HTTPException(status_code=409, detail=str(exc))
    except ValueError as exc:
        raise HTTPException(status_code=400, detail=str(exc))
    token = await accounts.login(username.strip(), password)
    _set_session_cookie(response, token)
    return {"username": username.strip(), "role": "admin"}


@app.post("/auth/logout")
async def logout(
    response: Response,
    session: str | None = Cookie(default=None, alias=COOKIE),
    accounts: Accounts = Depends(get_accounts),
) -> dict:
    await accounts.logout(session)
    response.delete_cookie(COOKIE)
    return {}


@app.get("/auth/me", dependencies=[LOGIN])
async def me(account: db.User = Depends(current_account)) -> dict:
    # fabrics: None reaches every fabric; else {site: may approve deploys there}.
    return {"username": account.username, "role": account.role, "fabrics": Access.of(account).fabrics,
            "source": getattr(account, "source", "local")}


@app.post("/auth/password", dependencies=[LOGIN])
async def change_my_password(current: str = Body(), new: str = Body(), user: str = Depends(current_user),
                             accounts: Accounts = Depends(get_accounts)) -> dict:
    """Any user changes their own password (the current one is asked again). Signs them out everywhere."""
    try:
        await accounts.change_own_password(user, current, new)
    except ValueError as exc:
        raise HTTPException(status_code=400, detail=str(exc))
    return {}


# -- settings (admins) -------------------------------------------------------------------

def get_settings(request: Request) -> PlatformSettings:
    return _needs_database(request.app.state.settings)


async def _settings_applied(request: Request, key: str, env) -> str | None:
    """Settings a running component keeps: hand it the new value. What went wrong, if anything."""
    if key == "DRIFT_INTERVAL_SECONDS" and request.app.state.drift is not None:
        request.app.state.drift.state.interval = drift.interval_from_env()
    if key.startswith("ALERT_"):
        return await alerting.apply(env)
    return None


@app.get("/settings", dependencies=[LOGIN, ADMIN])
async def list_settings(settings: PlatformSettings = Depends(get_settings)) -> dict:
    """Every setting and where its value comes from; secrets never shown."""
    return settings.view()


@app.put("/settings/{key}", dependencies=[LOGIN, ADMIN])
async def set_setting(key: str, request: Request, value: str = Body(embed=True), user: str = Depends(current_user),
                      settings: PlatformSettings = Depends(get_settings)) -> dict:
    try:
        await settings.set(key, value, user)
    except ValueError as exc:
        raise HTTPException(status_code=400, detail=str(exc))
    return {**settings.view(), "applied": await _settings_applied(request, key, settings.env)}


@app.delete("/settings/{key}", dependencies=[LOGIN, ADMIN])
async def reset_setting(key: str, request: Request, user: str = Depends(current_user),
                        settings: PlatformSettings = Depends(get_settings)) -> dict:
    """Back to the value in deploy/.env."""
    try:
        await settings.reset(key, user)
    except ValueError as exc:
        raise HTTPException(status_code=400, detail=str(exc))
    return {**settings.view(), "applied": await _settings_applied(request, key, settings.env)}


# -- switch software images -------------------------------------------------------------------

def get_images(request: Request) -> images.ImageStore:
    return _needs_database(request.app.state.images)


@app.get("/images", dependencies=[LOGIN])
async def list_images(store: images.ImageStore = Depends(get_images)) -> list[dict]:
    return await store.list()


@app.post("/images", dependencies=[LOGIN, ADMIN], status_code=201)
async def upload_image(request: Request, name: str, sha256: str | None = None, user: str = Depends(current_user),
                       store: images.ImageStore = Depends(get_images)) -> dict:
    """The file is the raw request body (no form encoding), streamed to the store while hashed."""
    try:
        return await store.add(name, request.stream(), sha256, user)
    except images.ImageError as exc:
        raise HTTPException(status_code=400, detail=str(exc))
    except OSError as exc:   # the store's disk is full, most likely
        raise HTTPException(status_code=507, detail=f"the image store could not keep it: {exc.strerror}")


@app.delete("/images/{image_id}", dependencies=[LOGIN, ADMIN], status_code=204)
async def delete_image(image_id: int, user: str = Depends(current_user),
                       store: images.ImageStore = Depends(get_images)) -> None:
    try:
        await store.delete(image_id, user)
    except LookupError as exc:
        raise HTTPException(status_code=404, detail=str(exc))


# -- directory sign-in -----------------------------------------------------------------------

@app.get("/directory", dependencies=[LOGIN, ADMIN])
async def directory_view(settings: PlatformSettings = Depends(get_settings)) -> dict:
    """The directory settings (secrets only as set or not) and which providers are complete."""
    from orchestrator import directory as dirs

    return {"settings": settings.rows("Directory"), "providers": Directory(settings.env).providers(),
            "defaults": {"DIRECTORY_LDAP_USER_FILTER": dirs.DEFAULT_USER_FILTER,
                         "DIRECTORY_LDAP_GROUP_FILTER": dirs.DEFAULT_GROUP_FILTER,
                         "DIRECTORY_RADIUS_ATTRIBUTE": dirs.DEFAULT_RADIUS_ATTRIBUTE}}


class DirectoryTest(BaseModel):
    username: str
    password: str


@app.post("/directory/test", dependencies=[LOGIN, ADMIN])
async def directory_test(body: DirectoryTest, user: str = Depends(current_user),
                         settings: PlatformSettings = Depends(get_settings), accounts: Accounts = Depends(get_accounts)) -> dict:
    """Ask the directory as a sign-in would, without signing in or keeping an account."""
    result = await Directory(settings.env).authenticate(body.username.lower(), body.password)
    await audit(accounts.sessions, user, "directory.test", detail=f"{body.username}: {result.outcome}")
    return {"outcome": result.outcome, "source": result.source, "role": result.role, "fabrics": result.fabrics,
            "detail": result.detail, "groups": result.groups}


@app.get("/alerts/receiver", dependencies=[LOGIN, ADMIN])
async def alert_receiver(settings: PlatformSettings = Depends(get_settings)) -> dict:
    """Where alerts go now, and what is missing for the chosen receiver."""
    data, problem = alerting.config(settings.env)
    return {"receiver": data["route"]["receiver"], "chosen": settings.env.get("ALERT_RECEIVER") or "none", "problem": problem}


@app.post("/alerts/test", dependencies=[LOGIN, ADMIN])
async def test_alert(user: str = Depends(current_user), settings: PlatformSettings = Depends(get_settings)) -> dict:
    """Send a test alert through Alertmanager to the receiver."""
    try:
        await alerting.send_test(user, settings.env)
    except Exception as exc:   # Alertmanager down or unset: say so, never a 500
        raise HTTPException(status_code=503, detail=f"Alertmanager did not take the test alert: {exc or type(exc).__name__}")
    return {"sent": True, "receiver": alerting.config(settings.env)[0]["route"]["receiver"]}


# -- accounts (admins) ------------------------------------------------------------------

class NewUser(BaseModel):
    username: str
    password: str
    role: str = "viewer"


class UserChange(BaseModel):
    role: str | None = None
    password: str | None = None
    fabrics: dict[str, bool] | None = None   # given as null: every fabric again


@app.get("/users", dependencies=[LOGIN, ADMIN])
async def list_users(accounts: Accounts = Depends(get_accounts)) -> list[dict]:
    return await accounts.list_users()


@app.post("/users", status_code=201, dependencies=[LOGIN, ADMIN])
async def create_user(body: NewUser, user: str = Depends(current_user), accounts: Accounts = Depends(get_accounts)) -> dict:
    try:
        await accounts.create_user(body.username, body.password, body.role, actor=user)
    except ValueError as exc:
        raise HTTPException(status_code=400, detail=str(exc))
    return {"username": body.username.strip(), "role": body.role}


@app.patch("/users/{name}", dependencies=[LOGIN, ADMIN])
async def change_user(name: str, body: UserChange, request: Request, user: str = Depends(current_user),
                      accounts: Accounts = Depends(get_accounts)) -> dict:
    """An admin changes a user's role, the fabrics they are limited to, or sets a new
    password (which signs that user out)."""
    try:
        if body.role is not None:
            await accounts.set_role(name, body.role, actor=user)
        if "fabrics" in body.model_fields_set:
            if body.fabrics:
                known = {f["site"] for f in await list_fabrics(await _netbox(request), Access("admin"))}
                if unknown := sorted(set(body.fabrics) - known):
                    raise ValueError(f"no fabric {', '.join(unknown)}")
            await accounts.set_fabrics(name, body.fabrics, actor=user)
        if body.password is not None:
            await accounts.set_password(name, body.password, actor=user)
    except ValueError as exc:
        raise HTTPException(status_code=400, detail=str(exc))
    return {"username": name}


@app.delete("/users/{name}", dependencies=[LOGIN, ADMIN])
async def delete_user(name: str, user: str = Depends(current_user), accounts: Accounts = Depends(get_accounts)) -> dict:
    if name == user:
        raise HTTPException(status_code=400, detail="you cannot delete your own account")
    try:
        await accounts.delete_user(name, actor=user)
    except ValueError as exc:
        raise HTTPException(status_code=400, detail=str(exc))
    return {}


# -- deploys ----------------------------------------------------------------------------

@app.post("/deploy-jobs", status_code=202, dependencies=[LOGIN, OPERATE])
async def request_deploy(
    user: str = Depends(current_user),
    site: str | None = Body(default=None),
    devices: list[str] | None = Body(default=None),
    generators: list[str] | None = Body(default=None),
    jobs: deploys.DeployJobs = Depends(get_deploys),
) -> dict:
    """Compute patches for approval. Nothing is sent to devices until approved."""
    try:
        return {"id": await jobs.request(user, site=site, devices=devices, generators=generators)}
    except deploys.DeployError as exc:
        raise HTTPException(status_code=400, detail=str(exc))
    except NetBoxError as exc:
        raise HTTPException(status_code=503, detail=str(exc))


async def _deploy_approval(job_id: int, request: Request, access: Access = Depends(get_access)) -> None:
    """Approvers, or an operator an admin lets approve this fabric's deploys."""
    if access.may_approve(None):        # approvers and admins: every fabric
        return
    site = None
    if access.limited:
        async with _resolved(request, get_deploys).sessions() as session:
            job = await session.get(db.Job, job_id)
        site = job.site if job else None
    if not access.may_approve(site):
        raise HTTPException(status_code=403, detail="approving this deploy needs the approver role"
                                                    + (f" or approval rights on {site}" if site else "")
                                                    + f" (you are {access.role})")


def _window(window_start: datetime | None, window_end: datetime | None) -> tuple[datetime, datetime] | None:
    if (window_start is None) != (window_end is None):
        raise HTTPException(status_code=400, detail="a window needs both its start and its end")
    return (window_start, window_end) if window_start else None


@app.post("/deploy-jobs/{job_id}/approve", dependencies=[LOGIN, OPERATE, Depends(_deploy_approval)])
async def approve_deploy(
    job_id: int, user: str = Depends(current_user), jobs: deploys.DeployJobs = Depends(get_deploys),
    window_start: datetime | None = Body(default=None), window_end: datetime | None = Body(default=None),
) -> dict:
    """Approve the shown patches and start the rollout now, or in a change window."""
    try:
        await jobs.approve(job_id, user, _window(window_start, window_end))
    except deploys.DeployError as exc:
        raise HTTPException(status_code=409, detail=str(exc))
    return {"id": job_id}


async def _cancel_right(job_id: int, request: Request, user: str = Depends(current_user),
                        access: Access = Depends(get_access)) -> None:
    """The requester, approvers and admins may cancel a job."""
    async with _resolved(request, get_deploys).sessions() as session:
        job = await session.get(db.Job, job_id)
    if job is not None and (job.requested_by == user or access.may_approve(job.site)):
        return
    if job is not None:
        raise HTTPException(status_code=403, detail="only who requested it or an approver may cancel this job")


@app.post("/deploy-jobs/{job_id}/cancel", dependencies=[LOGIN, OPERATE, Depends(_cancel_right)])
async def cancel_deploy(
    job_id: int, user: str = Depends(current_user), jobs: deploys.DeployJobs = Depends(get_deploys)
) -> dict:
    """Cancel a scheduled deploy, or stop a running one after its wave."""
    try:
        await jobs.cancel(job_id, user)
    except deploys.DeployError as exc:
        raise HTTPException(status_code=409, detail=str(exc))
    return {"id": job_id}


@app.get("/deploy-jobs", dependencies=[LOGIN])
async def list_deploy_jobs(
    limit: int = 20, jobs: deploys.DeployJobs = Depends(get_deploys), access: Access = Depends(get_access)
) -> list[dict]:
    return [j for j in await deploys.list_deploys(jobs.sessions, min(max(limit, 1), 200)) if access.sees(j["site"])]


@app.get("/deploy-jobs/{job_id}", dependencies=[LOGIN])
async def get_deploy_job(
    job_id: int, jobs: deploys.DeployJobs = Depends(get_deploys)
) -> dict:
    job = await deploys.get_deploy(jobs.sessions, job_id)
    if job is None:
        raise HTTPException(status_code=404, detail=f"deploy job {job_id} not found")
    return job


# -- switch software upgrades: jobs like deploys, a plan per switch instead of a patch ------

@app.post("/upgrade-jobs", status_code=202, dependencies=[LOGIN, OPERATE])
async def request_upgrade(
    user: str = Depends(current_user), devices: list[str] = Body(), system: int | None = Body(default=None),
    patch: int | None = Body(default=None), jobs: upgrades.UpgradeJobs = Depends(get_upgrades),
) -> dict:
    """Read each switch (display only) and plan its upgrade for approval. Nothing changes until approved."""
    try:
        return {"id": await jobs.request(user, devices, system=system, patch=patch)}
    except deploys.DeployError as exc:
        raise HTTPException(status_code=400, detail=str(exc))
    except NetBoxError as exc:
        raise HTTPException(status_code=503, detail=str(exc))


@app.post("/upgrade-jobs/{job_id}/approve", dependencies=[LOGIN, OPERATE, Depends(_deploy_approval)])
async def approve_upgrade(
    job_id: int, user: str = Depends(current_user), jobs: upgrades.UpgradeJobs = Depends(get_upgrades),
    window_start: datetime | None = Body(default=None), window_end: datetime | None = Body(default=None),
) -> dict:
    """Approve the shown plans (deploy rights) and upgrade one switch at a time, now or in a window."""
    try:
        await jobs.approve(job_id, user, _window(window_start, window_end))
    except deploys.DeployError as exc:
        raise HTTPException(status_code=409, detail=str(exc))
    return {"id": job_id}


@app.post("/upgrade-jobs/{job_id}/cancel", dependencies=[LOGIN, OPERATE, Depends(_cancel_right)])
async def cancel_upgrade(
    job_id: int, user: str = Depends(current_user), jobs: upgrades.UpgradeJobs = Depends(get_upgrades)
) -> dict:
    """Cancel a scheduled upgrade, or stop a running one after its current switch."""
    try:
        await jobs.cancel(job_id, user)
    except deploys.DeployError as exc:
        raise HTTPException(status_code=409, detail=str(exc))
    return {"id": job_id}


@app.get("/upgrade-jobs", dependencies=[LOGIN])
async def list_upgrade_jobs(
    limit: int = 20, jobs: upgrades.UpgradeJobs = Depends(get_upgrades), access: Access = Depends(get_access)
) -> list[dict]:
    return [j for j in await deploys.list_deploys(jobs.sessions, min(max(limit, 1), 200), "upgrade")
            if access.sees(j["site"])]


@app.get("/upgrade-jobs/{job_id}", dependencies=[LOGIN])
async def get_upgrade_job(job_id: int, jobs: upgrades.UpgradeJobs = Depends(get_upgrades)) -> dict:
    job = await deploys.get_deploy(jobs.sessions, job_id, "upgrade")
    if job is None:
        raise HTTPException(status_code=404, detail=f"upgrade job {job_id} not found")
    return job | {"progress": jobs.progress(job_id)}


@app.get("/audit", dependencies=[LOGIN])
async def audit_trail(
    limit: int = 100, accounts: Accounts = Depends(get_accounts), access: Access = Depends(get_access),
    netbox: NetBoxClient = Depends(get_netbox),
) -> list[dict]:
    """Who did what, newest first. A limited account sees the events of its fabrics: a job
    of one of them, or a detail naming one of them or one of their switches."""
    from sqlalchemy import select

    async with accounts.sessions() as session:
        rows = (await session.scalars(
            select(db.AuditEvent).order_by(db.AuditEvent.id.desc()).limit(min(max(limit, 1), 1000))
        )).all()
        sites = dict((await session.execute(select(db.Job.id, db.Job.site).where(
            db.Job.id.in_({r.job_id for r in rows if r.job_id})))).all()) if access.limited else {}
    if access.limited:
        names = set(access.fabrics) | await _visible_devices(netbox, access)
        words = lambda text: set(re.split(r"[\s:=,+/]+", text or ""))   # noqa: E731
        rows = [r for r in rows if (access.sees(sites.get(r.job_id)) if r.job_id else words(r.detail) & names)]
    return [
        {"at": r.at.isoformat(), "user": r.username, "action": r.action, "job_id": r.job_id, "detail": r.detail}
        for r in rows
    ]


# -- segments (intent written to NetBox) -------------------------------------------------

def get_drafts(request: Request) -> drafts.Drafts:
    return _needs_database(request.app.state.drafts)


async def _intent_unfrozen(request: Request, account: db.User = Depends(current_account),
                           jobs: deploys.DeployJobs = Depends(get_deploys)) -> None:
    """Refuse intent changes during a rollout (see deploys.ROLLING_OUT). A write sent with
    `X-Change-Set` is saved for a window instead (orchestrator/drafts.py)."""
    route = getattr(request.scope.get("route"), "path", request.url.path)
    if (replay := drafts.REPLAY.get()) is not None:
        if replay.netbox is not None:   # tried on a copy: it must stay within the change set's fabric
            sites, devices = await _named(request, route)
            for name in devices:
                device = await replay.netbox.find_one("dcim/devices", name=name)
                sites.add(_slug(device.get("site")) if device else None)
            if other := sites - {replay.site, None}:
                raise HTTPException(status_code=400, detail=f"this change set is for fabric {replay.site}, "
                                                            f"not {', '.join(sorted(other))}")
        return   # a change set's step: its window's own job is rolling out
    if (header := request.headers.get(drafts.HEADER)) is not None:
        if (request.method, route) in drafts.NOT_STAGED or route.startswith("/dci"):
            raise HTTPException(status_code=400, detail="this change cannot be saved for a window")
        number = _change_set_number(header)
        path = request.url.path + (f"?{request.url.query}" if request.url.query else "")
        try:
            raise await _resolved(request, get_drafts).stage(number, account, request.method, path, await request.body())
        except drafts.StepRefused as exc:
            raise HTTPException(status_code=exc.status, detail=str(exc))
        except drafts.DraftError as exc:
            raise HTTPException(status_code=409, detail=str(exc))
    if (job_id := await deploys.rolling_out(jobs.sessions)) is not None:
        raise HTTPException(
            status_code=409,
            detail=f"deploy #{job_id} is rolling out; changes are possible again once it finishes",
        )


INTENT_WRITE = [LOGIN, OPERATE, Depends(_intent_unfrozen)]


# -- change sets: intent changes saved for a change window ------------------------------

async def _change_set(site: str, change_set_id: int, store: drafts.Drafts = Depends(get_drafts)) -> dict:
    try:
        change_set = await store.get(change_set_id)
    except drafts.DraftError as exc:
        raise HTTPException(status_code=404, detail=str(exc))
    if change_set["site"] != site:
        raise HTTPException(status_code=404, detail=f"change set {change_set_id} is not of fabric {site}")
    return change_set


@app.post("/fabrics/{site}/change-sets", status_code=201, dependencies=[LOGIN, OPERATE])
async def create_change_set(site: str, user: str = Depends(current_user),
                            store: drafts.Drafts = Depends(get_drafts)) -> dict:
    """A new, empty change set: intent writes sent with `X-Change-Set: <id>` are saved in it."""
    return await store.create(site, user)


@app.get("/fabrics/{site}/change-sets", dependencies=[LOGIN])
async def list_change_sets(site: str, store: drafts.Drafts = Depends(get_drafts)) -> list[dict]:
    return await store.list(site)


@app.get("/fabrics/{site}/change-sets/{change_set_id}", dependencies=[LOGIN])
async def get_change_set(change_set: dict = Depends(_change_set)) -> dict:
    return change_set


@app.post("/fabrics/{site}/change-sets/{change_set_id}/deploy", status_code=201, dependencies=[LOGIN, OPERATE])
async def deploy_change_set(change_set: dict = Depends(_change_set), user: str = Depends(current_user),
                            jobs: deploys.DeployJobs = Depends(get_deploys)) -> dict:
    """Prepare the change set's deploy: each switch's patch with it applied, to approve for a window.
    The change set cannot change any more unless that job ends without applying it."""
    try:
        job_id = await jobs.request_draft(user, change_set["id"])
    except deploys.DeployError as exc:
        raise HTTPException(status_code=409, detail=str(exc))
    except NetBoxError as exc:
        raise HTTPException(status_code=503, detail=str(exc))
    return {"job_id": job_id}


@app.delete("/fabrics/{site}/change-sets/{change_set_id}", dependencies=[LOGIN, OPERATE])
async def discard_change_set(change_set: dict = Depends(_change_set), user: str = Depends(current_user),
                             access: Access = Depends(get_access), store: drafts.Drafts = Depends(get_drafts),
                             accounts: Accounts = Depends(get_accounts)) -> dict:
    """Throw an open change set away (its author, approvers and admins); nothing was applied."""
    if change_set["author"] != user and not access.may_approve(change_set["site"]):
        raise HTTPException(status_code=403, detail="only its author or an approver may discard a change set")
    try:
        result = await store.set_status(change_set["id"], "discarded", ("open",))
    except drafts.DraftError as exc:
        raise HTTPException(status_code=409, detail=str(exc))
    await audit(accounts.sessions, user, "change-set.discard", detail=f"{change_set['site']} #{change_set['id']}")
    return result


async def _segment_call(call, accounts: Accounts, user: str, action: str, detail: str):
    try:
        result = await call
    except segs.SegmentError as exc:
        raise HTTPException(status_code=400, detail=str(exc))
    except NetBoxError as exc:
        raise HTTPException(status_code=503, detail=str(exc))
    await audit(accounts.sessions, user, action, detail=detail)
    return result


@app.get("/segments", dependencies=[LOGIN])
async def list_segments(site: str, segments: segs.Segments = Depends(get_segments)) -> list[dict]:
    """Segments of one fabric (site slug), plus unassigned ones from before fabrics."""
    try:
        return await segments.all(site)
    except segs.SegmentError as exc:
        raise HTTPException(status_code=404, detail=str(exc))
    except NetBoxError as exc:
        raise HTTPException(status_code=503, detail=str(exc))


@app.get("/devices/{name}/ports", dependencies=[LOGIN])
async def attachable_ports(name: str, segments: segs.Segments = Depends(get_segments)) -> list[dict]:
    """Ports of a leaf that may carry segments (server trunks first)."""
    try:
        return await segments.ports(name)
    except segs.SegmentError as exc:
        raise HTTPException(status_code=404, detail=str(exc))


@app.get("/devices/{name}/faceplate", dependencies=[LOGIN])
async def device_faceplate(name: str, netbox: NetBoxClient = Depends(get_netbox)) -> dict:
    """Every front-panel port and what it carries, for the drawn front panel. Read only."""
    try:
        return await fp.faceplate(netbox, name)
    except segs.SegmentError as exc:
        raise HTTPException(status_code=404, detail=str(exc))
    except NetBoxError as exc:
        raise HTTPException(status_code=503, detail=str(exc))


@app.get("/segments/next-bd-id", dependencies=[LOGIN])
async def next_bd_id(site: str, segments: segs.Segments = Depends(get_segments)) -> dict:
    try:
        return {"bd_id": await segments.next_bd_id(site)}
    except segs.SegmentError as exc:
        raise HTTPException(status_code=404, detail=str(exc))


@app.post("/segments", status_code=201, dependencies=INTENT_WRITE)
async def create_segment(
    site: str = Body(), name: str = Body(), vni: int = Body(), bd_id: int = Body(),
    user: str = Depends(current_user), segments: segs.Segments = Depends(get_segments),
    accounts: Accounts = Depends(get_accounts),
) -> dict:
    return await _segment_call(segments.create(site, name, vni, bd_id), accounts, user, "segment.create",
                               f"{site}:{name} vni={vni} bd={bd_id}")


@app.patch("/segments/{site}/{vni}", dependencies=INTENT_WRITE)
async def rename_segment(
    site: str, vni: int, name: str = Body(embed=True), user: str = Depends(current_user),
    segments: segs.Segments = Depends(get_segments), accounts: Accounts = Depends(get_accounts),
) -> dict:
    """Rename a segment; a routed one's VPN instance is replaced at its next deploy."""
    return await _segment_call(segments.rename(site, vni, name), accounts, user, "segment.rename",
                               f"{site} vni={vni} name={name}")


@app.delete("/segments/{site}/{vni}", dependencies=INTENT_WRITE)
async def delete_segment(
    site: str, vni: int, user: str = Depends(current_user), segments: segs.Segments = Depends(get_segments),
    accounts: Accounts = Depends(get_accounts),
) -> dict:
    await _segment_call(segments.delete(site, vni), accounts, user, "segment.delete", f"{site} vni={vni}")
    return {}


@app.post("/segments/{site}/{vni}/attachments", status_code=201, dependencies=INTENT_WRITE)
async def attach_segment(
    site: str, vni: int, device: str = Body(), interface: str = Body(), vid: int | None = Body(default=None),
    user: str = Depends(current_user), segments: segs.Segments = Depends(get_segments),
    accounts: Accounts = Depends(get_accounts),
) -> dict:
    ports = await _segment_call(segments.attach(site, device, interface, vni, vid), accounts, user,
                                "segment.attach",
                                f"{site} vni={vni} {device} {interface} vid={vid if vid is not None else 'untagged'}")
    return {"ports": ports}


@app.patch("/segments/{site}/{vni}/attachments", dependencies=INTENT_WRITE)
async def change_attachment(
    site: str, vni: int, device: str = Body(), interface: str = Body(), vid: int | None = Body(default=None),
    user: str = Depends(current_user), segments: segs.Segments = Depends(get_segments),
    accounts: Accounts = Depends(get_accounts),
) -> dict:
    ports = await _segment_call(segments.set_vid(site, device, interface, vni, vid), accounts, user,
                                "segment.change",
                                f"{site} vni={vni} {device} {interface} vid={vid if vid is not None else 'untagged'}")
    return {"ports": ports}


@app.delete("/segments/{site}/{vni}/attachments", dependencies=INTENT_WRITE)
async def detach_segment(
    site: str, vni: int, device: str, interface: str,
    user: str = Depends(current_user), segments: segs.Segments = Depends(get_segments),
    accounts: Accounts = Depends(get_accounts),
) -> dict:
    ports = await _segment_call(segments.detach(site, device, interface, vni), accounts, user, "segment.detach",
                                f"{site} vni={vni} {device} {interface}")
    return {"ports": ports}

# -- routing: firewall services and routed segments ---------------------------------

@app.get("/services", dependencies=[LOGIN])
async def list_services(site: str, routing: rt.Routing = Depends(get_routing)) -> list[dict]:
    """Firewall services of one fabric; the first is the default for new routed segments."""
    try:
        return await routing.services(site)
    except segs.SegmentError as exc:
        raise HTTPException(status_code=404, detail=str(exc))
    except NetBoxError as exc:
        raise HTTPException(status_code=503, detail=str(exc))


@app.post("/services", status_code=201, dependencies=INTENT_WRITE)
async def create_service(
    site: str = Body(), name: str = Body(), device: str = Body(), port: str = Body(), vlan: int = Body(),
    address: str = Body(), next_hop: str = Body(), asn: int | None = Body(default=None),
    kind: str = Body(default="firewall"), addresses: dict[str, str] | None = Body(default=None),
    ipv6: dict | None = Body(default=None),
    user: str = Depends(current_user), routing: rt.Routing = Depends(get_routing),
    accounts: Accounts = Depends(get_accounts),
) -> dict:
    """On an M-LAG pair's server trunk: `address` is the Vlanif subnet, or the shared M-LAG
    address with each leaf's address in `addresses`."""
    return await _segment_call(routing.create_service(site, name, device, port, vlan, address, next_hop, asn, kind,
                                                      addresses, ipv6),
                               accounts, user, "service.create",
                               f"{site}:{name} {kind} {device} {port} vlan={vlan} {address} next-hop={next_hop} "
                               f"asn={asn}" + (f" addresses={addresses}" if addresses else "")
                               + (f" ipv6={ipv6}" if ipv6 else ""))


class ServiceChange(BaseModel):
    asn: int | None   # null: no BGP session with the firewall


@app.patch("/services/{site}/{name}", dependencies=INTENT_WRITE)
async def change_service(
    site: str, name: str, change: ServiceChange, user: str = Depends(current_user),
    routing: rt.Routing = Depends(get_routing), accounts: Accounts = Depends(get_accounts),
) -> dict:
    return await _segment_call(routing.set_service_asn(site, name, change.asn), accounts, user, "service.change",
                               f"{site}:{name} asn={change.asn}")


class ServiceIpv6(BaseModel):
    address: str                            # the subnet, or the address (a pair's shared M-LAG one)
    next_hop: str
    addresses: dict[str, str] | None = None   # a pair service typed by hand: each leaf's address


@app.put("/services/{site}/{name}/ipv6", dependencies=INTENT_WRITE)
async def set_service_ipv6(
    site: str, name: str, ipv6: ServiceIpv6 | None = Body(default=None), user: str = Depends(current_user),
    routing: rt.Routing = Depends(get_routing), accounts: Accounts = Depends(get_accounts),
) -> dict:
    """A service's IPv6: its Vlanif subnet or address and the next hop; null takes it away."""
    value = ipv6.model_dump(exclude_none=True) if ipv6 else None
    return await _segment_call(routing.set_service_ipv6(site, name, value), accounts, user, "service.ipv6",
                               f"{site}:{name} ipv6={value}")


@app.delete("/services/{site}/{name}", dependencies=INTENT_WRITE)
async def delete_service(
    site: str, name: str, user: str = Depends(current_user), routing: rt.Routing = Depends(get_routing),
    accounts: Accounts = Depends(get_accounts),
) -> dict:
    await _segment_call(routing.delete_service(site, name), accounts, user, "service.delete", f"{site}:{name}")
    return {}


# -- switch lifecycle ---------------------------------------------------------------------

def get_lifecycle(netbox: NetBoxClient = Depends(get_netbox)) -> life.Lifecycle:
    return life.Lifecycle(netbox)


class Activation(BaseModel):
    address: str                    # with its mask, e.g. 172.24.0.104/24
    interface: str = "MEth0/0/0"


# Activation and decommission change what deploys, drift and the collector reach: intent writes.
@app.put("/devices/{name}/management", dependencies=INTENT_WRITE)
async def activate_device(name: str, body: Activation, user: str = Depends(current_user),
                          lifecycle: life.Lifecycle = Depends(get_lifecycle),
                          accounts: Accounts = Depends(get_accounts)) -> dict:
    """Make a device active with its management address (or change that address)."""
    return await _segment_call(lifecycle.activate(name, body.address, body.interface), accounts, user,
                               "device.activate", f"{name} {body.interface} {body.address}")


@app.delete("/devices/{name}/management", dependencies=INTENT_WRITE)
async def decommission_device(name: str, user: str = Depends(current_user),
                              lifecycle: life.Lifecycle = Depends(get_lifecycle),
                              accounts: Accounts = Depends(get_accounts)) -> dict:
    """Back to planned: management address freed, host keys forgotten; the switch is untouched."""
    return await _segment_call(lifecycle.decommission(name), accounts, user, "device.decommission", name)


@app.get("/fabrics/{site}/build", dependencies=[LOGIN])
async def build_options(site: str, netbox: NetBoxClient = Depends(get_netbox)) -> dict:
    """Known switch models and the fabric's spines and leaves with free ports, for adding switches."""
    try:
        return await fabric_build.FabricBuilder(netbox, site).options()
    except segs.SegmentError as exc:
        raise HTTPException(status_code=404, detail=str(exc))
    except NetBoxError as exc:
        raise HTTPException(status_code=503, detail=str(exc))


class NewSpine(BaseModel):
    name: str
    model: str
    links: list[dict[str, str]] = []   # [{spine_port, leaf, leaf_port}]


class NewLeafPair(BaseModel):
    leaves: list[str]
    model: str
    role: str = "leaf"
    peer_link_trunk: int = 0
    peer_link_members: list[str]
    uplinks: list[dict[str, str]] = []  # [{leaf, leaf_port, spine, spine_port}]


def _link_text(links: list[dict[str, str]]) -> str:
    return ", ".join("-".join(f"{l.get(k, '')}" for k in sorted(l)) for l in links)


class NewSwitch(BaseModel):
    name: str
    model: str
    role: str = "spine"
    management: str | None = None   # address with mask: added active; none: planned
    inventory: str | None = None    # serial of the inventory switch it is


class NewPair(BaseModel):
    leaves: list[str]
    model: str
    role: str = "leaf"
    peer_link_trunk: int = 0
    peer_link_members: list[str]
    management: dict[str, str] = {}
    inventory: dict[str, str] = {}   # leaf -> serial of the inventory switch it is
    gateway: bool = False            # a border-leaf pair as a centralized fabric's gateway pair


class NewSpinePair(BaseModel):
    spines: list[str]                # new names, or one existing single spine and a new one
    model: str                       # of the new spine(s)
    peer_link_trunk: int = 0
    peer_link_members: list[str]
    management: dict[str, str] = {}
    inventory: dict[str, str] = {}
    gateway: bool = False            # becomes the fabric's gateway pair (centralized fabrics)


class NewLink(BaseModel):
    spine: str
    spine_port: str
    leaf: str
    leaf_port: str


class NewSwitches(BaseModel):
    spines: list[NewSwitch] = []
    pairs: list[NewPair] = []
    leaves: list[NewSwitch] = []    # lone leaves (no M-LAG peer)
    spine_pairs: list[NewSpinePair] = []
    links: list[NewLink] = []


@app.post("/fabrics/{site}/switches", status_code=201, dependencies=INTENT_WRITE)
async def add_switches(site: str, body: NewSwitches, user: str = Depends(current_user),
                       netbox: NetBoxClient = Depends(get_netbox), accounts: Accounts = Depends(get_accounts)) -> dict:
    """Add several switches at once: leaf pairs, lone leaves, spines and (centralized
    fabrics) spine pairs, with their links."""
    batch, text = _batch(body)
    return await _segment_call(fabric_build.FabricBuilder(netbox, site).add(batch), accounts, user, "fabric.add-switches",
                               f"{site} {text}")


def _batch(body: NewSwitches) -> tuple[dict, str]:
    """The builder's batch, and its audit text."""
    batch = body.model_dump()
    for leaf in batch["leaves"]:
        if leaf["role"] == "spine":
            leaf["role"] = "leaf"
    names = [s["name"] for s in batch["spines"]] \
        + [f"{'+'.join(p['leaves'])}{' (gateway pair)' if p['gateway'] else ''}" for p in batch["pairs"]] \
        + [leaf["name"] for leaf in batch["leaves"]] \
        + [f"{'+'.join(p['spines'])}{' (gateway pair)' if p['gateway'] else ''}" for p in batch["spine_pairs"]]
    links = ", ".join(f"{l['spine']} {l['spine_port']}-{l['leaf']} {l['leaf_port']}" for l in batch["links"])
    return batch, f"{', '.join(names)} links: {links}"


class AddressPlanRequest(BaseModel):
    supernet: str


@app.post("/fabrics/address-plan", dependencies=[LOGIN, OPERATE])
async def fabric_address_plan(body: AddressPlanRequest, netbox: NetBoxClient = Depends(get_netbox)) -> dict:
    """For the new-fabric wizard: a proposed split of one private subnet into the pools,
    an unused gateway MAC, and the switch models with a known port layout."""
    try:
        prefixes = fabric_new.address_plan(body.supernet)
        mac = await fabric_new.proposed_mac(netbox)
    except segs.SegmentError as exc:
        raise HTTPException(status_code=400, detail=str(exc))
    except NetBoxError as exc:
        raise HTTPException(status_code=503, detail=str(exc))
    return {"prefixes": prefixes, "gateway_mac": mac, "bypass_vlan": 4093,
            "models": await _models(netbox)}


class NewFabricSettings(BaseModel):
    name: str
    asn: int
    architecture: str = "symmetric"
    prefixes: dict[str, str]
    bypass_vlan: int = 4093
    gateway_mac: str
    ntp_servers: list[str] = []
    ntp_vpn_instance: str | None = None
    snmp_location: str | None = None
    snmp_contact: str | None = None


class NewFabric(BaseModel):
    settings: NewFabricSettings
    switches: NewSwitches


@app.post("/fabrics", status_code=201, dependencies=INTENT_WRITE)
async def create_fabric(body: NewFabric, user: str = Depends(current_user), netbox: NetBoxClient = Depends(get_netbox),
                        accounts: Accounts = Depends(get_accounts)) -> dict:
    """A new fabric with its first switches: everything checked before the first write."""
    batch, text = _batch(body.switches)
    s = body.settings
    return await _segment_call(fabric_new.create(netbox, s.model_dump(), batch), accounts, user, "fabric.create",
                               f"{s.name} asn={s.asn} {s.architecture} {','.join(f'{k}={v}' for k, v in s.prefixes.items())} "
                               f"{text}")


class InventorySwitch(BaseModel):
    serial: str
    model: str
    mac: str | None = None


@app.get("/inventory", dependencies=[LOGIN])
async def list_inventory(netbox: NetBoxClient = Depends(get_netbox)) -> list[dict]:
    """Switches not yet in a fabric."""
    try:
        return await inv.Inventory(netbox).list()
    except NetBoxError as exc:
        raise HTTPException(status_code=503, detail=str(exc))


@app.get("/inventory/models", dependencies=[LOGIN])
async def inventory_models(netbox: NetBoxClient = Depends(get_netbox)) -> list[str]:
    """Switch models with a known port layout: the only ones the platform can place in a fabric."""
    return sorted(await _models(netbox))


async def _models(netbox: NetBoxClient) -> dict[str, list[str]]:
    """Every model with a known port layout (learned from switches, or known from the start)."""
    await seed_ports.refresh(netbox)
    return {m: seed_ports.ports_of(m) for m in seed_ports.known_models()}


@app.post("/inventory", status_code=201, dependencies=[LOGIN, OPERATE])
async def add_inventory(body: InventorySwitch, user: str = Depends(current_user), netbox: NetBoxClient = Depends(get_netbox),
                        accounts: Accounts = Depends(get_accounts)) -> dict:
    return await _segment_call(inv.Inventory(netbox).add(body.serial, body.model, body.mac), accounts, user,
                               "inventory.add", f"{body.serial} {body.model} mac={body.mac}")


@app.put("/inventory/{serial}", dependencies=[LOGIN, OPERATE])
async def update_inventory(serial: str, body: InventorySwitch, user: str = Depends(current_user),
                           netbox: NetBoxClient = Depends(get_netbox), accounts: Accounts = Depends(get_accounts)) -> dict:
    return await _segment_call(inv.Inventory(netbox).update(serial, body.model, body.mac), accounts, user,
                               "inventory.update", f"{serial} {body.model} mac={body.mac}")


@app.delete("/inventory/{serial}", dependencies=[LOGIN, OPERATE])
async def remove_inventory(serial: str, user: str = Depends(current_user), netbox: NetBoxClient = Depends(get_netbox),
                           accounts: Accounts = Depends(get_accounts)) -> dict:
    await _segment_call(inv.Inventory(netbox).remove(serial), accounts, user, "inventory.remove", serial)
    return {"removed": serial}


@app.post("/fabrics/{site}/spines", status_code=201, dependencies=INTENT_WRITE)
async def add_spine(site: str, body: NewSpine, user: str = Depends(current_user),
                    netbox: NetBoxClient = Depends(get_netbox), accounts: Accounts = Depends(get_accounts)) -> dict:
    """Add a spine (planned) with its links to existing leaves."""
    changes = await _segment_call(fabric_build.FabricBuilder(netbox, site).add_spine(body.name, body.model, body.links),
                                  accounts, user, "fabric.add-spine",
                                  f"{site} {body.name} {body.model} links: {_link_text(body.links)}")
    return {"devices": [body.name], "changes": changes}


@app.post("/fabrics/{site}/leaf-pairs", status_code=201, dependencies=INTENT_WRITE)
async def add_leaf_pair(site: str, body: NewLeafPair, user: str = Depends(current_user),
                        netbox: NetBoxClient = Depends(get_netbox), accounts: Accounts = Depends(get_accounts)) -> dict:
    """Add an M-LAG leaf pair (planned) with its peer-link and uplinks to existing spines."""
    changes = await _segment_call(
        fabric_build.FabricBuilder(netbox, site).add_leaf_pair(body.leaves, body.model, body.role, body.peer_link_trunk,
                                                               body.peer_link_members, body.uplinks),
        accounts, user, "fabric.add-leaf-pair",
        f"{site} {'+'.join(body.leaves)} {body.model} {body.role} peer-link Eth-Trunk{body.peer_link_trunk} "
        f"{','.join(body.peer_link_members)} uplinks: {_link_text(body.uplinks)}")
    return {"devices": body.leaves, "changes": changes}


@app.get("/devices/{name}/removal", dependencies=[LOGIN])
async def removal_plan(name: str, netbox: NetBoxClient = Depends(get_netbox)) -> dict:
    """What removing a planned switch would take with it (its M-LAG peer, links on other switches),
    or why it is refused (409)."""
    device = await netbox.find_one("dcim/devices", name=name)
    if device is None:
        raise HTTPException(status_code=404, detail=f"no device {name!r}")
    try:
        plan = await fabric_build.FabricBuilder(netbox, _slug(device.get("site"))).removal(name)
    except segs.SegmentError as exc:
        raise HTTPException(status_code=409, detail=str(exc))
    return {"devices": plan["devices"], "links": plan["links"], "unpair": plan["unpair"]}


@app.delete("/devices/{name}", dependencies=INTENT_WRITE)
async def remove_device(name: str, user: str = Depends(current_user), netbox: NetBoxClient = Depends(get_netbox),
                        accounts: Accounts = Depends(get_accounts)) -> dict:
    """Remove a planned switch (a leaf with its M-LAG peer) from NetBox, with its cables and addresses."""
    device = await netbox.find_one("dcim/devices", name=name)
    if device is None:
        raise HTTPException(status_code=404, detail=f"no device {name!r}")
    return await _segment_call(fabric_build.FabricBuilder(netbox, _slug(device.get("site"))).remove(name),
                               accounts, user, "fabric.remove-device", name)


# -- host keys from the GUI -----------------------------------------------------------------

async def _hostkey_call(call, accounts: Accounts | None = None, user: str | None = None, action: str = "",
                        detail=None):
    try:
        result = await call
    except hostkeys.HostKeyError as exc:
        raise HTTPException(status_code=400, detail=str(exc))
    except NetBoxError as exc:
        raise HTTPException(status_code=503, detail=str(exc))
    if accounts is not None:
        await audit(accounts.sessions, user, action, detail=detail(result) if callable(detail) else detail)
    return result


@app.post("/devices/{name}/hostkeys/fetch", dependencies=[LOGIN, OPERATE])
async def fetch_hostkeys(name: str, netbox: NetBoxClient = Depends(get_netbox)) -> dict:
    """The host keys the switch offers now (ports 22 and 830), with fingerprints, next to the pins.
    Fetching proves nothing: a person compares the fingerprints with the switch's own display."""
    return await _hostkey_call(hostkeys.offer(netbox, name))


class ApprovedKeys(BaseModel):
    keys: list[str]   # exactly the keys shown by the fetch, "<type> <base64>"


@app.put("/devices/{name}/hostkeys", dependencies=[LOGIN, APPROVE])
async def pin_hostkeys(name: str, body: ApprovedKeys, user: str = Depends(current_user),
                       netbox: NetBoxClient = Depends(get_netbox), accounts: Accounts = Depends(get_accounts)) -> dict:
    """Pin the approved keys (approver), if the switch still offers exactly these; then read what the
    switch is (model, software, ports), which may not stop the pin."""
    result = await _hostkey_call(hostkeys.pin_approved(netbox, name, body.keys), accounts, user, "hostkey.pin",
                                 lambda r: f"{name} {r['address']} " + " ".join(r["fingerprints"]))
    return {**result, "inventory": await _learn_quietly(netbox, accounts, user, name)}


@app.delete("/devices/{name}/hostkeys", dependencies=[LOGIN, APPROVE])
async def forget_hostkeys(name: str, user: str = Depends(current_user), netbox: NetBoxClient = Depends(get_netbox),
                          accounts: Accounts = Depends(get_accounts)) -> dict:
    """Forget the pins: Annet and the collector refuse the switch until it is pinned again."""
    return await _hostkey_call(hostkeys.forget_pins(netbox, name), accounts, user, "hostkey.forget", name)


# -- zero-touch provisioning ----------------------------------------------------------------

def get_ztp(netbox: NetBoxClient = Depends(get_netbox)) -> zt.Ztp:
    return zt.Ztp(netbox)


class ZtpRegistration(BaseModel):
    mac: str
    address: str                    # management address with its mask
    gateway: str
    interface: str = "MEth0/0/0"


@app.get("/ztp", dependencies=[LOGIN])
async def list_ztp(ztp: zt.Ztp = Depends(get_ztp), access: Access = Depends(get_access),
                   netbox: NetBoxClient = Depends(get_netbox)) -> dict:
    """Registered switches and what they reported; the keys are public, nothing here is secret."""
    try:
        registrations = await ztp.registrations()
        if access.limited:
            mine = await _visible_devices(netbox, access)
            registrations = {name: reg for name, reg in registrations.items() if name in mine}
    except NetBoxError as exc:
        raise HTTPException(status_code=503, detail=str(exc))
    for reg in registrations.values():   # its provisioning window, and fingerprints to compare on the console
        reg["expires_at"] = int(reg.get("registered_at", 0) + zt.window_seconds())
        reg["expired"] = zt.expired(reg)
        if reg.get("offered"):
            reg["offered_keys"] = {port: [hostkeys.key_info(k) for k in keys] for port, keys in reg["offered"].items()}
    return {"registrations": registrations, "configured": bool(zt.dnsmasq_conf())}


@app.put("/devices/{name}/ztp", dependencies=INTENT_WRITE)
async def register_ztp(name: str, body: ZtpRegistration, user: str = Depends(current_user),
                       ztp: zt.Ztp = Depends(get_ztp), accounts: Accounts = Depends(get_accounts)) -> dict:
    """Register a planned switch for zero-touch provisioning."""
    return await _segment_call(ztp.register(name, body.mac, body.address, body.gateway, body.interface), accounts,
                               user, "ztp.register", f"{name} {body.mac} {body.address} gw {body.gateway}")


@app.delete("/devices/{name}/ztp", dependencies=INTENT_WRITE)
async def unregister_ztp(name: str, user: str = Depends(current_user), ztp: zt.Ztp = Depends(get_ztp),
                         accounts: Accounts = Depends(get_accounts)) -> dict:
    return await _segment_call(ztp.unregister(name), accounts, user, "ztp.unregister", name)


@app.get("/devices/{name}/ztp/files", dependencies=[LOGIN, OPERATE])
async def ztp_files(name: str, ztp: zt.Ztp = Depends(get_ztp)) -> dict:
    """The intermediate file and the first-boot config the switch gets, passwords masked."""
    try:
        return await ztp.preview(name)
    except segs.SegmentError as exc:
        raise HTTPException(status_code=404, detail=str(exc))


async def _ztp_approval(name: str, request: Request, access: Access = Depends(get_access)) -> None:
    """Approvers, or an operator an admin lets approve the switch's fabric."""
    if access.may_approve(None):
        return
    site = None
    if access.limited:
        device = await (await _netbox(request)).find_one("dcim/devices", name=name)
        site = _slug((device or {}).get("site"))
    if not access.may_approve(site):
        raise HTTPException(status_code=403, detail="approving a provisioned switch needs the approver role"
                                                    + (f" or approval rights on {site}" if site else "")
                                                    + f" (you are {access.role})")


@app.post("/devices/{name}/ztp/approve", dependencies=[LOGIN, OPERATE, Depends(_ztp_approval), Depends(_intent_unfrozen)])
async def approve_ztp(name: str, body: ApprovedKeys, user: str = Depends(current_user), ztp: zt.Ztp = Depends(get_ztp),
                      accounts: Accounts = Depends(get_accounts), netbox: NetBoxClient = Depends(get_netbox)) -> dict:
    """Approve a provisioned switch's reported keys: pinned, then the switch is activated and read."""
    result = await _segment_call(ztp.approve(name, body.keys), accounts, user, "ztp.approve", name)
    return {**result, "inventory": await _learn_quietly(netbox, accounts, user, name)}


# -- what a switch is, read from it ------------------------------------------------------------

async def _learn(netbox: NetBoxClient, accounts: Accounts, user: str | None, name: str) -> dict:
    result = await switch_inventory.learn(netbox, name, await switch_inventory.read(rv.RouteReader(netbox), name))
    if result["changed"] or result["blocked"]:
        await audit(accounts.sessions, user, "switch.inventory", detail=switch_inventory.summary(result))
    return result


async def _learn_quietly(netbox: NetBoxClient, accounts: Accounts, user: str | None, name: str) -> dict:
    """After a pin: what was read, or why not; never an error for the call that pinned."""
    try:
        return await _learn(netbox, accounts, user, name)
    except Exception as exc:   # a switch that cannot be read yet: the hourly sweep or the button retries
        logging.getLogger(__name__).warning("reading %s after its pin failed: %s", name, exc)
        return {"error": str(exc)}


@app.post("/devices/{name}/inventory", dependencies=[LOGIN, OPERATE])
async def read_switch_inventory(name: str, user: str = Depends(current_user), netbox: NetBoxClient = Depends(get_netbox),
                                accounts: Accounts = Depends(get_accounts)) -> dict:
    """Read the switch's model, software and ports now and bring NetBox in step."""
    try:
        return await _learn(netbox, accounts, user, name)
    except segs.SegmentError as exc:
        raise HTTPException(status_code=400, detail=str(exc))
    except NetBoxError as exc:
        raise HTTPException(status_code=503, detail=str(exc))


@app.get("/devices/{name}/inventory", dependencies=[LOGIN])
async def switch_inventory_state(name: str, netbox: NetBoxClient = Depends(get_netbox),
                                 prometheus: PrometheusClient | None = Depends(get_prometheus)) -> dict:
    """The model NetBox has, and the model, release and patch the switch last reported (collector)."""
    device = await netbox.find_one("dcim/devices", name=name)
    if device is None:
        raise HTTPException(status_code=404, detail=f"no device {name!r}")
    reported = None
    try:   # the name is a NetBox device's (validated when it was made), so safe in the query
        rows = await prometheus.query(f'fabric_device_info{{device="{name}"}}') if prometheus else []
        if rows:
            labels = rows[0][0]
            reported = {k: labels.get(k, "") for k in ("model", "version", "patch")}
    except PrometheusError:
        pass
    return {"device": name, "model": (device.get("device_type") or {}).get("model"), "serial": device.get("serial") or "",
            "reported": reported}


# -- location -----------------------------------------------------------------------------

def get_locations(netbox: NetBoxClient = Depends(get_netbox)) -> loc.Locations:
    return loc.Locations(netbox)


@app.get("/fabrics/{site}/racks", dependencies=[LOGIN])
async def list_racks(site: str, locations: loc.Locations = Depends(get_locations)) -> dict:
    """The fabric's locations (rooms, halls) and racks, with the devices in each rack."""
    try:
        return await locations.racks(site)
    except segs.SegmentError as exc:
        raise HTTPException(status_code=404, detail=str(exc))
    except NetBoxError as exc:
        raise HTTPException(status_code=503, detail=str(exc))


class NewRack(BaseModel):
    location: str
    rack: str
    u_height: int = 42


# Location is not device config: no intent freeze, but an operator's change, audited.
@app.post("/fabrics/{site}/racks", status_code=201, dependencies=[LOGIN, OPERATE])
async def add_rack(site: str, rack: NewRack, user: str = Depends(current_user),
                   locations: loc.Locations = Depends(get_locations), accounts: Accounts = Depends(get_accounts)) -> dict:
    return await _segment_call(locations.add_rack(site, rack.location, rack.rack, rack.u_height), accounts, user,
                               "rack.create", f"{site} {rack.location}/{rack.rack} {rack.u_height}U")


@app.delete("/fabrics/{site}/racks", dependencies=[LOGIN, OPERATE])
async def delete_rack(site: str, location: str, rack: str, user: str = Depends(current_user),
                      locations: loc.Locations = Depends(get_locations), accounts: Accounts = Depends(get_accounts)) -> dict:
    await _segment_call(locations.delete_rack(site, location, rack), accounts, user, "rack.delete",
                        f"{site} {location}/{rack}")
    return {}


class Placement(BaseModel):
    location: str | None = None   # none: take the device out of its rack
    rack: str | None = None
    position: int | None = None   # lowest U the device takes
    face: str | None = None       # front or rear, with a position


@app.put("/devices/{name}/location", dependencies=[LOGIN, OPERATE])
async def place_device(name: str, place: Placement, user: str = Depends(current_user),
                       locations: loc.Locations = Depends(get_locations), accounts: Accounts = Depends(get_accounts)) -> dict:
    where = f"{place.location}/{place.rack}" + (f" U{place.position} {place.face}" if place.position else "") \
        if place.rack else "none"
    return await _segment_call(locations.place(name, place.location, place.rack, place.position, place.face),
                               accounts, user, "device.location", f"{name} {where}")


class RoleChange(BaseModel):
    role: str


@app.put("/devices/{name}/role", dependencies=INTENT_WRITE)
async def set_device_role(name: str, change: RoleChange, user: str = Depends(current_user),
                          netbox: NetBoxClient = Depends(get_netbox), accounts: Accounts = Depends(get_accounts)) -> dict:
    """Leaf <-> border-leaf, the M-LAG peer with it."""
    from orchestrator.switch_role import change_role

    return await _segment_call(change_role(netbox, name, change.role), accounts, user, "device.role", f"{name} {change.role}")


# -- config backups ------------------------------------------------------------------------

def get_backups(request: Request) -> backups.Backups:
    return _needs_database(request.app.state.backups)


async def _backup_call(call):
    try:
        return await call
    except backups.BackupError as exc:
        raise HTTPException(status_code=400, detail=str(exc))
    except NetBoxError as exc:
        raise HTTPException(status_code=503, detail=str(exc))
    except AnnetError as exc:
        raise HTTPException(status_code=502, detail=redact(str(exc)))


@app.get("/devices/{name}/configs", dependencies=[LOGIN])
async def list_config_versions(name: str, store: backups.Backups = Depends(get_backups)) -> dict:
    """The switch's kept running configs, newest first (no text), and whether backups are on."""
    return {"versions": await store.versions(name), "problem": store.problem(),
            "keep_days": backups.KEEP_DAYS, "keep_last": backups.KEEP_LAST}


@app.get("/devices/{name}/configs/{version_id}", dependencies=[LOGIN])
async def show_config_version(name: str, version_id: int, store: backups.Backups = Depends(get_backups)) -> dict:
    """One kept config, secrets masked."""
    return await _backup_call(store.shown(name, version_id))


@app.get("/devices/{name}/configs/{older}/diff/{newer}", dependencies=[LOGIN])
async def diff_config_versions(name: str, older: int, newer: int, store: backups.Backups = Depends(get_backups)) -> dict:
    """A unified diff between two kept configs, secrets masked."""
    return await _backup_call(store.diff(name, older, newer))


@app.post("/devices/{name}/configs", status_code=201, dependencies=[LOGIN, OPERATE])
async def back_up_config(name: str, user: str = Depends(current_user), store: backups.Backups = Depends(get_backups),
                         accounts: Accounts = Depends(get_accounts)) -> dict:
    """Back up the switch's running config now (read-only on the switch)."""
    version = await _backup_call(store.capture(name, "manual", user=user))
    if version["new"]:
        await audit(accounts.sessions, user, "config.backup", detail=f"{name} version {version['id']}")
    return version


def get_snapshots(request: Request) -> intent_snapshots.IntentSnapshots:
    return _needs_database(request.app.state.snapshots)


@app.get("/fabrics/{site}/intent-snapshots", dependencies=[LOGIN])
async def list_intent_snapshots(site: str, store: intent_snapshots.IntentSnapshots = Depends(get_snapshots)) -> list[dict]:
    """The fabric's rollback points: its intent at each verified deploy, newest first."""
    return await store.list(site)


@app.get("/fabrics/{site}/intent-snapshots/{snapshot_id}", dependencies=[LOGIN])
async def get_intent_snapshot(site: str, snapshot_id: int,
                              store: intent_snapshots.IntentSnapshots = Depends(get_snapshots)) -> dict:
    found = await store.get(site, snapshot_id)
    if found is None:
        raise HTTPException(status_code=404, detail=f"no rollback point {snapshot_id} of {site}")
    return found


@app.get("/fabrics/{site}/intent-snapshots/{snapshot_id}/rollback", dependencies=[LOGIN])
async def preview_rollback(site: str, snapshot_id: int, device: str | None = None,
                           netbox: NetBoxClient = Depends(get_netbox),
                           store: intent_snapshots.IntentSnapshots = Depends(get_snapshots)) -> dict:
    """The intent operations that would restore the rollback point, for one switch (`device`)
    or the whole fabric; nothing is written."""
    from orchestrator import rollback

    try:
        return await rollback.preview(netbox, store, site, snapshot_id, device)
    except segs.SegmentError as exc:
        raise HTTPException(status_code=404 if "no rollback point" in str(exc) else 400, detail=str(exc))
    except NetBoxError as exc:
        raise HTTPException(status_code=503, detail=str(exc))


@app.get("/fabrics/{site}/checks", dependencies=[LOGIN])
async def fabric_checks(site: str, netbox: NetBoxClient = Depends(get_netbox),
                        prometheus: PrometheusClient | None = Depends(get_prometheus)) -> dict:
    """Pre-deploy checks of the fabric's intent now: errors block approval, warnings inform."""
    from orchestrator import checks

    try:
        return await checks.check_fabric(netbox, prometheus, site)
    except segs.SegmentError as exc:
        raise HTTPException(status_code=404, detail=str(exc))
    except NetBoxError as exc:
        raise HTTPException(status_code=503, detail=str(exc))


@app.get("/fabrics/{site}/health", dependencies=[LOGIN])
async def fabric_health(site: str, request: Request, netbox: NetBoxClient = Depends(get_netbox),
                        prometheus: PrometheusClient | None = Depends(get_prometheus),
                        jobs: diff_jobs.DiffJobs = Depends(get_jobs)) -> dict:
    """Health scores of the fabric's switches, links and segments, with their reasons; the
    fabric's score is its worst switch's or link's."""
    from orchestrator import health

    if prometheus is None:
        raise HTTPException(status_code=503, detail="Prometheus is not configured")
    try:
        watcher = getattr(request.app.state, "event_watcher", None)
        if watcher is not None and netbox is request.app.state.netbox and (recent := watcher.recent(site)):
            return recent   # at most two watcher intervals old; not in draft mode
        if await netbox.find_one("dcim/sites", slug=site) is None:
            raise HTTPException(status_code=404, detail=f"no fabric {site!r}")
        facts = await health.facts(netbox, prometheus, site, await _drift_report(jobs, netbox), COLLECTED_MAX_AGE)
        return health.fabric_health(site, facts)
    except PrometheusError as exc:
        raise HTTPException(status_code=503, detail=str(exc))
    except NetBoxError as exc:
        raise HTTPException(status_code=503, detail=str(exc))


def get_rollups(request: Request):
    return _needs_database(getattr(request.app.state, "rollups", None))


@app.get("/fabrics/{site}/capacity", dependencies=[LOGIN])
async def fabric_capacity(site: str, days: int = 7, rollups=Depends(get_rollups),
                          netbox: NetBoxClient = Depends(get_netbox)) -> dict:
    """Every port and trunk of the fabric with its peak hourly 95th percentile over the last `days`
    (1 to 90) as a share of its speed, and its forecast to 70 %; busiest first."""
    from orchestrator import capacity

    if not 1 <= days <= 90:
        raise HTTPException(status_code=400, detail="days is 1 to 90")
    try:
        return await capacity.fabric_capacity(rollups.sessions, netbox, rollups.prometheus, site, days)
    except (PrometheusError, NetBoxError) as exc:
        raise HTTPException(status_code=503, detail=str(exc))


@app.get("/devices/{name}/capacity", dependencies=[LOGIN])
async def port_capacity(name: str, interface: str, days: int = 28, rollups=Depends(get_rollups)) -> dict:
    """One port's or trunk's hourly traffic over the last `days` (1 to 395), its daily 95th
    percentiles and its forecast."""
    from orchestrator import capacity

    if not 1 <= days <= 395:
        raise HTTPException(status_code=400, detail="days is 1 to 395")
    try:
        return await capacity.port_capacity(rollups.sessions, rollups.prometheus, name, interface, days)
    except PrometheusError as exc:
        raise HTTPException(status_code=400 if "invalid" in str(exc) else 503, detail=str(exc))


def get_events(request: Request):
    return _needs_database(getattr(request.app.state, "events", None))


@app.get("/events", dependencies=[LOGIN])
async def timeline(site: str | None = None, device: str | None = None, kind: str | None = None,
                   since: datetime | None = None, until: datetime | None = None, limit: int = 200,
                   store=Depends(get_events), netbox: NetBoxClient = Depends(get_netbox),
                   access: Access = Depends(get_access)) -> list[dict]:
    """What changed, newest first: state changes the event watcher recorded (links, peers,
    hardware, alerts, drift, health) and deploys and intent changes from the audit trail (kind
    `change`). A limited account sees its fabrics only."""
    if site:
        sites: set[str] | None = {site}
    elif access.limited:
        sites = set(access.fabrics)
    else:
        sites = None
    try:
        names = ({d["name"] for s in sites for d in await netbox.find("dcim/devices", site=s)}
                 if sites is not None else None)
    except NetBoxError as exc:
        raise HTTPException(status_code=503, detail=str(exc))
    return await store.timeline(sites, device=device, kind=kind, since=since, until=until, limit=limit, names=names)


class RollbackRequest(BaseModel):
    device: str | None = None     # None: the whole fabric
    expected: int                 # how many operations the preview showed


@app.post("/fabrics/{site}/intent-snapshots/{snapshot_id}/rollback", dependencies=INTENT_WRITE)
async def apply_rollback(site: str, snapshot_id: int, body: RollbackRequest, user: str = Depends(current_user),
                         netbox: NetBoxClient = Depends(get_netbox), accounts: Accounts = Depends(get_accounts),
                         store: intent_snapshots.IntentSnapshots = Depends(get_snapshots)) -> dict:
    """Restore a rollback point into intent: the switches change only through the usual
    review, approval and deploy. Stops at the first operation the orchestrator refuses."""
    from orchestrator import rollback

    scope = body.device or "fabric"
    try:
        result = await rollback.apply(netbox, store, site, snapshot_id, body.device, body.expected)
    except segs.SegmentError as exc:
        raise HTTPException(status_code=409 if "preview again" in str(exc) else 400, detail=str(exc))
    except NetBoxError as exc:
        raise HTTPException(status_code=503, detail=str(exc))
    if result["done"]:
        await audit(accounts.sessions, user, "fabric.rollback",
                    detail=f"{site} {scope} to point {snapshot_id}: {len(result['done'])} of "
                           f"{len(result['operations'])} operations")
    if result["failed"]:
        await audit(accounts.sessions, user, "fabric.rollback-stopped",
                    detail=f"{site} {scope} at: {result['failed']['text']}: {result['failed']['error']}")
    return result


# -- Eth-Trunks ------------------------------------------------------------------------

def get_trunks(netbox: NetBoxClient = Depends(get_netbox)) -> trk.Trunks:
    return trk.Trunks(netbox)


@app.get("/devices/{name}/trunks", dependencies=[LOGIN])
async def list_trunks(name: str, trunks: trk.Trunks = Depends(get_trunks)) -> dict:
    """A device's Eth-Trunks, its free ports and (on a pair) the ports free on both devices."""
    try:
        return await trunks.of_device(name)
    except segs.SegmentError as exc:
        raise HTTPException(status_code=404, detail=str(exc))
    except NetBoxError as exc:
        raise HTTPException(status_code=503, detail=str(exc))


class NewTrunk(BaseModel):
    number: int
    members: list[str]
    mlag: bool = False   # an M-LAG trunk: the same trunk on both devices of the pair


@app.post("/devices/{name}/trunks", status_code=201, dependencies=INTENT_WRITE)
async def create_trunk(
    name: str, trunk: NewTrunk, user: str = Depends(current_user), trunks: trk.Trunks = Depends(get_trunks),
    accounts: Accounts = Depends(get_accounts),
) -> dict:
    return await _segment_call(trunks.create(name, trunk.number, trunk.members, trunk.mlag), accounts, user,
                               "trunk.create", f"{name} Eth-Trunk{trunk.number} {'m-lag' if trunk.mlag else 'single'} "
                                               f"members={','.join(trunk.members)}")


@app.delete("/devices/{name}/trunks/{trunk}", dependencies=INTENT_WRITE)
async def delete_trunk(
    name: str, trunk: str, user: str = Depends(current_user), trunks: trk.Trunks = Depends(get_trunks),
    accounts: Accounts = Depends(get_accounts),
) -> dict:
    return await _segment_call(trunks.delete(name, trunk), accounts, user, "trunk.delete", f"{name} {trunk}")


class RoutingIntent(BaseModel):
    routed: bool
    prefix_length: int = 24
    # A service name, "default" (the fabric's first service) or null for no default route.
    # A model, not Body() parameters: FastAPI reads an explicit null Body() as "use the default".
    firewall: str | None = "default"
    peers: list[int] = []


@app.put("/segments/{site}/{vni}/routing", dependencies=INTENT_WRITE)
async def set_routing(
    site: str, vni: int, intent: RoutingIntent,
    user: str = Depends(current_user), routing: rt.Routing = Depends(get_routing),
    accounts: Accounts = Depends(get_accounts),
) -> dict:
    """Route a segment (gateway subnet from the fabric pool, firewall default route and/or
    peerings) or stop routing it."""
    detail = (f"{site} vni={vni} routed firewall={intent.firewall} peers={intent.peers}" if intent.routed
              else f"{site} vni={vni} not routed")
    call = routing.set_routing(site, vni, intent.routed, intent.prefix_length, intent.firewall, intent.peers)
    return await _segment_call(call, accounts, user, "segment.routing", detail)


class RelayServer(BaseModel):
    address: str
    service: str | None = None   # the server sits behind this service (its VPN instance)
    segment: int | None = None   # ...or in this peered segment (VNI); neither: the segment's own


class RelayIntent(BaseModel):
    servers: list[RelayServer] = []   # empty: relay off


@app.put("/segments/{site}/{vni}/relay", dependencies=INTENT_WRITE)
async def set_relay(site: str, vni: int, intent: RelayIntent, user: str = Depends(current_user),
                    netbox: NetBoxClient = Depends(get_netbox), accounts: Accounts = Depends(get_accounts)) -> dict:
    """DHCP relay of a routed segment: up to 8 servers; each gateway leaf relays from its
    own loopback (from the fabric's relay pool) with Option 82 link-selection."""
    from orchestrator import dhcp_relay

    servers = [s.model_dump(exclude_none=True) for s in intent.servers]
    detail = f"{site} vni={vni} servers={','.join(s['address'] for s in servers) or 'off'}"
    return await _segment_call(dhcp_relay.set_relay(netbox, site, vni, servers), accounts, user, "segment.relay", detail)


class Ipv6Intent(BaseModel):
    enabled: bool
    hosts: str = "slaac"                 # slaac, dhcpv6 or none
    servers: list[RelayServer] = []      # DHCPv6 servers (hosts dhcpv6), placed as DHCP relay servers


@app.put("/segments/{site}/{vni}/ipv6", dependencies=INTENT_WRITE)
async def set_segment_ipv6(site: str, vni: int, intent: Ipv6Intent, user: str = Depends(current_user),
                           netbox: NetBoxClient = Depends(get_netbox), accounts: Accounts = Depends(get_accounts)) -> dict:
    """IPv6 of a routed segment: its /64 from the fabric's IPv6 pool, gateway ::1, and how
    its hosts get addresses (SLAAC, DHCPv6 relayed to its servers, or none)."""
    from orchestrator import ipv6

    servers = [s.model_dump(exclude_none=True) for s in intent.servers]
    detail = f"{site} vni={vni} " + (f"on hosts={intent.hosts} servers={','.join(s['address'] for s in servers) or 'none'}"
                                     if intent.enabled else "off")
    return await _segment_call(ipv6.set_ipv6(netbox, site, vni, intent.enabled, intent.hosts, servers), accounts, user,
                               "segment.ipv6", detail)


@app.put("/fabrics/{site}/ipv6-pool", dependencies=INTENT_WRITE)
async def set_ipv6_pool(site: str, prefix: str = Body(embed=True), user: str = Depends(current_user),
                        netbox: NetBoxClient = Depends(get_netbox), accounts: Accounts = Depends(get_accounts)) -> dict:
    """The fabric's IPv6 pool: a /64 per segment; its first /64 for relay loopbacks."""
    from orchestrator import ipv6

    return await _segment_call(ipv6.set_pool(netbox, site, prefix), accounts, user, "fabric.ipv6-pool", f"{site} {prefix}")


@app.put("/fabrics/{site}/relay-pool", dependencies=INTENT_WRITE)
async def set_relay_pool(site: str, prefix: str = Body(embed=True), user: str = Depends(current_user),
                         netbox: NetBoxClient = Depends(get_netbox), accounts: Accounts = Depends(get_accounts)) -> dict:
    """The fabric's relay loopback pool, in its address namespace."""
    from orchestrator import dhcp_relay

    return await _segment_call(dhcp_relay.set_pool(netbox, site, prefix), accounts, user, "fabric.relay-pool", f"{site} {prefix}")


# -- general routing: BGP peers, policies, filters, aggregates, static routes, OSPF --------

def get_routing_store(netbox: NetBoxClient = Depends(get_netbox)) -> routing_intent.RoutingStore:
    return routing_intent.RoutingStore(netbox)


@app.get("/fabrics", dependencies=[LOGIN])
async def list_fabrics(netbox: NetBoxClient = Depends(get_netbox), access: Access = Depends(get_access)) -> list[dict]:
    """Every fabric (a NetBox site with a seeded fabric context), for the GUI's fabric picker."""
    try:
        found, sites = await asyncio.gather(netbox.find("extras/config-contexts"), netbox.find("dcim/sites"))
        contexts = {c["name"]: c for c in found}
    except NetBoxError as exc:
        raise HTTPException(status_code=503, detail=str(exc))
    fabrics = []
    for site in sites:
        context = contexts.get(f"fabric-{site['slug']}")
        if context is None or not access.sees(site["slug"]):
            continue
        settings = ((context.get("data") or {}).get("fabric") or {})
        fabrics.append({"site": site["slug"], "name": site.get("name") or site["slug"],
                        "architecture": settings.get("architecture") or "symmetric"})
    return sorted(fabrics, key=lambda f: f["site"])


@app.get("/fabrics/{site}", dependencies=[LOGIN])
async def fabric_architecture(site: str, store: routing_intent.RoutingStore = Depends(get_routing_store),
                              netbox: NetBoxClient = Depends(get_netbox)) -> dict:
    """The fabric's architecture: symmetric, or centralized with its gateway pair; its
    NTP servers (set here once the fabric exists); and its other settings, read only."""
    try:
        from orchestrator import dhcp_relay

        from orchestrator import ipv6

        gateways, ntp, settings, netstream, syslog, relay_pool, (pool6, _) = await asyncio.gather(
            store.gateways(site), fabric_ntp.get_ntp(netbox, site), fabric_ntp.get_settings(netbox, site),
            fabric_ntp.get_netstream(netbox, site), fabric_ntp.get_syslog(netbox, site), dhcp_relay.pool(netbox, site),
            ipv6.prefixes(netbox, site))
    except segs.SegmentError as exc:
        raise HTTPException(status_code=404, detail=str(exc))
    except NetBoxError as exc:
        raise HTTPException(status_code=503, detail=str(exc))
    architecture = {"architecture": "symmetric", "gateway_pair": None} if gateways is None else \
        {"architecture": "centralized", "gateway_pair": sorted(gateways)}
    syslog = {k: syslog[k] for k in ("enabled", "host", "port")}   # syslog (`owned` is the generator's)
    return {"site": site, **architecture, "ntp": ntp, "settings": settings, "netstream": netstream, "syslog": syslog,
            "relay_pool": relay_pool["prefix"] if relay_pool else None, "ipv6_pool": pool6["prefix"] if pool6 else None,
            "deploys_allowed": site in deploys.allowed_sites()}


@app.put("/fabrics/{site}/snmp", dependencies=INTENT_WRITE)
async def set_fabric_snmp(site: str, location: str = Body(default=""), contact: str = Body(default=""),
                          user: str = Depends(current_user), netbox: NetBoxClient = Depends(get_netbox),
                          accounts: Accounts = Depends(get_accounts)) -> dict:
    """SNMP location and contact of every switch of the fabric: intent, deployed as usual."""
    return await _segment_call(fabric_ntp.set_snmp(netbox, site, location, contact), accounts, user,
                               "fabric.snmp", f"{site} location={location!r} contact={contact!r}")


@app.put("/fabrics/{site}/gateway-mac", dependencies=INTENT_WRITE)
async def set_fabric_gateway_mac(site: str, mac: str = Body(embed=True), user: str = Depends(current_user),
                                 netbox: NetBoxClient = Depends(get_netbox), accounts: Accounts = Depends(get_accounts)) -> dict:
    """The fabric's anycast gateway MAC: every VBDIF changes at the next deploy."""
    return {"mac": await _segment_call(fabric_ntp.set_gateway_mac(netbox, site, mac), accounts, user,
                                       "fabric.gateway-mac", f"{site} mac={mac}")}


@app.get("/fabrics/{site}/deletion", dependencies=[LOGIN, ADMIN])
async def fabric_deletion(site: str, netbox: NetBoxClient = Depends(get_netbox)) -> dict:
    """What deleting the fabric would remove, and what still prevents it."""
    try:
        return await fabric_delete.plan(netbox, site)
    except segs.SegmentError as exc:
        raise HTTPException(status_code=404, detail=str(exc))


@app.delete("/fabrics/{site}", dependencies=[*INTENT_WRITE, ADMIN])
async def delete_fabric(site: str, confirm: str = Body(embed=True), user: str = Depends(current_user),
                        netbox: NetBoxClient = Depends(get_netbox), accounts: Accounts = Depends(get_accounts),
                        settings: PlatformSettings = Depends(get_settings)) -> dict:
    """Delete a fabric from NetBox: every switch planned, no deploy running, its name typed.
    Nothing is sent to any switch; the platform's history stays."""
    result = await _segment_call(fabric_delete.delete(netbox, site, confirm), accounts, user, "fabric.delete", site)
    if site in deploys.allowed_sites():
        await settings.set("DEPLOY_ALLOWED_SITES", ",".join(sorted(deploys.allowed_sites() - {site})), user)
    return result


class UsualWindow(BaseModel):
    days: list[str]       # mon .. sun
    start: str            # HH:MM in `zone`
    minutes: int
    zone: str             # e.g. Europe/Paris: the window follows its daylight saving


@app.get("/fabrics/{site}/usual-window", dependencies=[LOGIN])
async def get_usual_window(site: str) -> dict:
    """The fabric's usual change window and its openings of the coming week (UTC), offered when scheduling."""
    from orchestrator import windows

    usual = windows.usual_windows().get(site)
    at = db.now()
    upcoming = [{"start": start.isoformat(), "end": end.isoformat()}
                for start, end in (windows.occurrences(usual, at) if usual else []) if end > at]
    return {"usual": usual, "next": upcoming[0] if upcoming else None, "upcoming": upcoming}


@app.put("/fabrics/{site}/usual-window", dependencies=[LOGIN, APPROVE])
async def set_usual_window(site: str, usual: UsualWindow | None = Body(default=None), user: str = Depends(current_user),
                           netbox: NetBoxClient = Depends(get_netbox),
                           settings: PlatformSettings = Depends(get_settings)) -> dict:
    """Set or clear (no body) a fabric's usual change window: approvers and admins.
    A platform setting, not intent: no switch changes."""
    from orchestrator import windows

    if await netbox.find_one("dcim/sites", slug=site) is None:
        raise HTTPException(status_code=404, detail=f"no fabric {site!r}")
    every = windows.usual_windows()
    try:
        if usual is None:
            every.pop(site, None)
        else:
            every[site] = windows.check_usual(usual.model_dump())
        await settings.set("CHANGE_WINDOWS", json.dumps(every), user)
    except ValueError as exc:
        raise HTTPException(status_code=400, detail=str(exc))
    return await get_usual_window(site)


@app.put("/fabrics/{site}/deploys", dependencies=[LOGIN, ADMIN])
async def set_fabric_deploys(site: str, allowed: bool = Body(), confirm: str = Body(default=""),
                             user: str = Depends(current_user), netbox: NetBoxClient = Depends(get_netbox),
                             settings: PlatformSettings = Depends(get_settings)) -> dict:
    """Allow or stop deploys to one fabric. Allowing asks for the fabric's name, typed."""
    if await netbox.find_one("dcim/sites", slug=site) is None:
        raise HTTPException(status_code=404, detail=f"no fabric {site!r}")
    if allowed and confirm.strip() != site:
        raise HTTPException(status_code=400, detail=f"type the fabric's name ({site}) to allow deploys to it")
    sites = deploys.allowed_sites() | {site} if allowed else deploys.allowed_sites() - {site}
    await settings.set("DEPLOY_ALLOWED_SITES", ",".join(sorted(sites)), user)
    return {"site": site, "deploys_allowed": allowed}


class NtpSettings(BaseModel):
    servers: list[str]               # empty: the platform manages no NTP on this fabric
    vpn_instance: str | None = None  # e.g. _management_vpn_ when the servers are reached over MEth


@app.put("/fabrics/{site}/ntp", dependencies=INTENT_WRITE)
async def set_fabric_ntp(site: str, ntp: NtpSettings, user: str = Depends(current_user),
                         netbox: NetBoxClient = Depends(get_netbox), accounts: Accounts = Depends(get_accounts)) -> dict:
    """Set the fabric's NTP servers (the GUI owns them after the first seed)."""
    return await _segment_call(fabric_ntp.set_ntp(netbox, site, ntp.servers, ntp.vpn_instance), accounts, user,
                               "fabric.ntp", f"{site} servers={','.join(ntp.servers) or 'none'} vpn={ntp.vpn_instance}")


class OverrideValue(BaseModel):
    value: object = None


class OverridePath(BaseModel):
    path: str


OVERRIDE_WRITE = [*INTENT_WRITE, APPROVE]


@app.get("/fabrics/{site}/overrides", dependencies=[LOGIN])
async def fabric_overrides(site: str, netbox: NetBoxClient = Depends(get_netbox)) -> dict:
    """What an imported fabric keeps the way it was found, and what it left unmanaged."""
    return await overrides.view(netbox, site)


@app.post("/fabrics/{site}/overrides/preview", dependencies=[LOGIN, APPROVE])
async def preview_override(site: str, body: OverridePath, netbox: NetBoxClient = Depends(get_netbox),
                           annet: AnnetRunner = Depends(get_annet)) -> dict:
    """The patch "Make it standard" would give; nothing is saved."""
    try:
        return {"patches": await overrides.preview(netbox, annet, site, body.path)}
    except (segs.SegmentError, AnnetError) as exc:
        raise HTTPException(status_code=400, detail=str(exc))


@app.put("/fabrics/{site}/overrides/{path:path}", dependencies=OVERRIDE_WRITE)
async def set_override(site: str, path: str, body: OverrideValue, user: str = Depends(current_user),
                       netbox: NetBoxClient = Depends(get_netbox), accounts: Accounts = Depends(get_accounts)) -> dict:
    return await _segment_call(overrides.put(netbox, site, path, body.value), accounts, user,
                               "fabric.override", f"{site} {path}")


@app.delete("/fabrics/{site}/overrides/{path:path}", dependencies=OVERRIDE_WRITE)
async def make_standard(site: str, path: str, user: str = Depends(current_user),
                        netbox: NetBoxClient = Depends(get_netbox), accounts: Accounts = Depends(get_accounts)) -> dict:
    return await _segment_call(overrides.remove(netbox, site, path), accounts, user,
                               "fabric.override-standard", f"{site} {path}")


class NetStreamSettings(BaseModel):
    enabled: bool
    host: str | None = None   # the collector's IPv4 address, reached over MEth in _management_vpn_
    port: int | None = None   # UDP, 2055 by default


class OspfAuthSetting(BaseModel):
    enabled: bool


class OspfAuthRoll(BaseModel):
    action: str   # add, send or retire


@app.get("/fabrics/{site}/ospf-auth", dependencies=[LOGIN])
async def get_fabric_ospf_auth(site: str, netbox: NetBoxClient = Depends(get_netbox)) -> dict:
    """On or off, the key IDs, which one is sent, and where a roll stands; never a key."""
    try:
        return await ospf_auth.get(netbox, site)
    except segs.SegmentError as exc:
        raise HTTPException(status_code=404, detail=str(exc))
    except NetBoxError as exc:
        raise HTTPException(status_code=503, detail=str(exc))


@app.put("/fabrics/{site}/ospf-auth", dependencies=INTENT_WRITE)
async def set_fabric_ospf_auth(site: str, body: OspfAuthSetting, user: str = Depends(current_user),
                               netbox: NetBoxClient = Depends(get_netbox), accounts: Accounts = Depends(get_accounts),
                               jobs: snmp_passwords.PasswordJobs = Depends(get_password_jobs)) -> dict:
    return await _segment_call(ospf_auth.set_enabled(netbox, accounts.sessions, jobs.verifier, site, body.enabled, user),
                               accounts, user, "fabric.ospf_auth", f"{site} enabled={body.enabled}")


@app.post("/fabrics/{site}/ospf-auth/roll", dependencies=INTENT_WRITE)
async def roll_fabric_ospf_key(site: str, body: OspfAuthRoll, user: str = Depends(current_user),
                               netbox: NetBoxClient = Depends(get_netbox), accounts: Accounts = Depends(get_accounts),
                               jobs: snmp_passwords.PasswordJobs = Depends(get_password_jobs)) -> dict:
    return await _segment_call(ospf_auth.roll(netbox, accounts.sessions, jobs.reader, site, body.action, user),
                               accounts, user, "fabric.ospf_auth.roll", f"{site} {body.action}")


class SwitchLoginSetting(BaseModel):
    enabled: bool
    domain: str = switch_login.DEFAULT_DOMAIN
    servers: list[str] = []
    key: str | None = None   # write-only; needed the first time


@app.get("/fabrics/{site}/switch-login", dependencies=[LOGIN])
async def get_fabric_switch_login(site: str, netbox: NetBoxClient = Depends(get_netbox)) -> dict:
    """On or off, the domain, the servers and whether a key is set; never the key."""
    try:
        return await switch_login.get(netbox, site)
    except segs.SegmentError as exc:
        raise HTTPException(status_code=404, detail=str(exc))
    except NetBoxError as exc:
        raise HTTPException(status_code=503, detail=str(exc))


@app.put("/fabrics/{site}/switch-login", dependencies=INTENT_WRITE)
async def set_fabric_switch_login(site: str, body: SwitchLoginSetting, user: str = Depends(current_user),
                                  netbox: NetBoxClient = Depends(get_netbox),
                                  accounts: Accounts = Depends(get_accounts)) -> dict:
    return await _segment_call(switch_login.set_login(netbox, accounts.sessions, site, body.enabled, body.domain,
                                                      body.servers, body.key, user),
                               accounts, user, "fabric.switch_login", f"{site} enabled={body.enabled}")


class SwitchAccount(BaseModel):
    level: int
    password: str   # the initial one: VRP makes its user change it at first login


@app.put("/fabrics/{site}/switch-accounts/{name}", dependencies=INTENT_WRITE)
async def add_switch_account(site: str, name: str, body: SwitchAccount, user: str = Depends(current_user),
                             netbox: NetBoxClient = Depends(get_netbox), accounts: Accounts = Depends(get_accounts),
                             jobs: deploys.DeployJobs = Depends(get_deploys)) -> dict:
    return await _segment_call(switch_login.add_account(netbox, accounts.sessions, jobs.annet, site, name, body.level,
                                                        body.password, user),
                               accounts, user, "fabric.local_account", f"{site} {name} level={body.level}")


@app.delete("/fabrics/{site}/switch-accounts/{name}", dependencies=INTENT_WRITE)
async def remove_switch_account(site: str, name: str, user: str = Depends(current_user),
                                netbox: NetBoxClient = Depends(get_netbox),
                                accounts: Accounts = Depends(get_accounts)) -> dict:
    return await _segment_call(switch_login.remove_account(netbox, accounts.sessions, site, name, user),
                               accounts, user, "fabric.local_account.delete", f"{site} {name}")


@app.put("/fabrics/{site}/netstream", dependencies=INTENT_WRITE)
async def set_fabric_netstream(site: str, body: NetStreamSettings, user: str = Depends(current_user),
                               netbox: NetBoxClient = Depends(get_netbox), accounts: Accounts = Depends(get_accounts)) -> dict:
    """Sampled NetStream for every switch of the fabric: intent, deployed as usual."""
    return await _segment_call(fabric_ntp.set_netstream(netbox, site, body.enabled, body.host, body.port), accounts, user,
                               "fabric.netstream", f"{site} enabled={body.enabled} host={body.host} port={body.port}")



class SyslogSettings(BaseModel):
    enabled: bool
    host: str | None = None   # the receiver's IPv4 address (the southbound VIP in HA), over MEth in _management_vpn_
    port: int | None = None   # UDP, 514 by default


@app.put("/fabrics/{site}/syslog", dependencies=INTENT_WRITE)
async def set_fabric_syslog(site: str, body: SyslogSettings, user: str = Depends(current_user),
                            netbox: NetBoxClient = Depends(get_netbox), accounts: Accounts = Depends(get_accounts)) -> dict:
    """Syslog from every switch of the fabric to the platform: intent, deployed as usual."""
    result = await _segment_call(fabric_ntp.set_syslog(netbox, site, body.enabled, body.host, body.port), accounts, user,
                                 "fabric.syslog", f"{site} enabled={body.enabled} host={body.host} port={body.port}")
    return {k: result[k] for k in ("enabled", "host", "port")}

# -- SNMP readers: v2c and/or v3 readers, trap targets, passwords ----------

class SnmpReader(BaseModel):
    auth: str = snmp_access.AUTH[0]   # authentication algorithm (SHA2-256 by default)
    priv: str = snmp_access.PRIV[0]   # encryption algorithm (AES256 by default)


class SnmpTrap(BaseModel):
    address: str   # the monitoring system's IPv4 address, over MEth in _management_vpn_
    reader: str    # sent as this reader (v3, authentication and encryption)


class SnmpPasswords(BaseModel):
    auth: str
    priv: str


@app.get("/fabrics/{site}/snmp", dependencies=[LOGIN])
async def fabric_snmp(site: str, netbox: NetBoxClient = Depends(get_netbox),
                      accounts: Accounts = Depends(get_accounts)) -> dict:
    """Who may read the fabric's switches: v2c on or off, v3 readers (and whether their passwords are
    stored: never the passwords), trap targets."""
    try:
        current = await snmp_access.get(netbox, site)
    except segs.SegmentError as exc:
        raise HTTPException(status_code=404, detail=str(exc))
    except NetBoxError as exc:
        raise HTTPException(status_code=503, detail=str(exc))
    stored = set(await snmp_passwords.known(accounts.sessions, site))
    return {**snmp_access.view(current), "passwords": sorted(stored & set(current["readers"])),
            "algorithms": {"auth": list(snmp_access.AUTH), "priv": list(snmp_access.PRIV)}}


@app.put("/fabrics/{site}/snmp/v2c", dependencies=INTENT_WRITE)
async def set_fabric_snmp_v2c(site: str, on: bool = Body(embed=True), user: str = Depends(current_user),
                              netbox: NetBoxClient = Depends(get_netbox), accounts: Accounts = Depends(get_accounts)) -> dict:
    """v2c (the platform's community) on or off on every switch of the fabric: intent, deployed as usual."""
    return snmp_access.view(await _segment_call(snmp_access.set_v2c(netbox, site, on), accounts, user,
                                                "fabric.snmp.v2c", f"{site} on={on}"))


@app.put("/fabrics/{site}/snmp/readers/{name}", dependencies=INTENT_WRITE)
async def set_fabric_snmp_reader(site: str, name: str, body: SnmpReader, user: str = Depends(current_user),
                                 netbox: NetBoxClient = Depends(get_netbox), accounts: Accounts = Depends(get_accounts)) -> dict:
    """A v3 reader (a USM user of group FABRIC-RO): intent; its passwords are typed by a password job."""
    return snmp_access.view(await _segment_call(snmp_access.set_reader(netbox, site, name, body.auth, body.priv), accounts,
                                                user, "fabric.snmp.reader", f"{site} {name} auth={body.auth} priv={body.priv}"))


@app.delete("/fabrics/{site}/snmp/readers/{name}", dependencies=INTENT_WRITE)
async def delete_fabric_snmp_reader(site: str, name: str, user: str = Depends(current_user),
                                    netbox: NetBoxClient = Depends(get_netbox), accounts: Accounts = Depends(get_accounts)) -> dict:
    result = await _segment_call(snmp_access.delete_reader(netbox, site, name), accounts, user,
                                 "fabric.snmp.reader.delete", f"{site} {name}")
    await snmp_passwords.forget(accounts.sessions, site, name, user)
    return snmp_access.view(result)


@app.put("/fabrics/{site}/snmp/readers/{name}/passwords", dependencies=[LOGIN, OPERATE])
async def set_fabric_snmp_passwords(site: str, name: str, body: SnmpPasswords, user: str = Depends(current_user),
                                    netbox: NetBoxClient = Depends(get_netbox), accounts: Accounts = Depends(get_accounts)) -> dict:
    """Store a reader's passwords (write-only; typed on the switches by the next password job)."""
    try:
        readers = (await snmp_access.get(netbox, site))["readers"]
        await snmp_passwords.set_passwords(accounts.sessions, site, readers, name, body.auth, body.priv, user)
    except (segs.SegmentError, deploys.DeployError) as exc:
        raise HTTPException(status_code=400, detail=str(exc))
    except NetBoxError as exc:
        raise HTTPException(status_code=503, detail=str(exc))
    return {"reader": name, "stored": True}


@app.put("/fabrics/{site}/snmp/traps/{name}", dependencies=INTENT_WRITE)
async def set_fabric_snmp_trap(site: str, name: str, body: SnmpTrap, user: str = Depends(current_user),
                               netbox: NetBoxClient = Depends(get_netbox), accounts: Accounts = Depends(get_accounts)) -> dict:
    return snmp_access.view(await _segment_call(snmp_access.set_trap(netbox, site, name, body.address, body.reader), accounts,
                                                user, "fabric.snmp.trap", f"{site} {name} {body.address} as {body.reader}"))


@app.delete("/fabrics/{site}/snmp/traps/{name}", dependencies=INTENT_WRITE)
async def delete_fabric_snmp_trap(site: str, name: str, user: str = Depends(current_user),
                                  netbox: NetBoxClient = Depends(get_netbox), accounts: Accounts = Depends(get_accounts)) -> dict:
    return snmp_access.view(await _segment_call(snmp_access.delete_trap(netbox, site, name), accounts, user,
                                                "fabric.snmp.trap.delete", f"{site} {name}"))


@app.post("/fabrics/{site}/snmp/copy", dependencies=INTENT_WRITE)
async def copy_fabric_snmp(site: str, source: str = Body(embed=True), user: str = Depends(current_user),
                           netbox: NetBoxClient = Depends(get_netbox), accounts: Accounts = Depends(get_accounts),
                           access: Access = Depends(get_access)) -> dict:
    """Readers, trap targets and stored passwords of another fabric, added to this one's."""
    if not access.sees(source):
        raise HTTPException(status_code=403, detail=f"no access to {source}")
    result = await _segment_call(snmp_access.copy(netbox, site, source), accounts, user,
                                 "fabric.snmp.copy", f"{site} from {source}")
    await snmp_passwords.copy(accounts.sessions, site, source, user)
    return snmp_access.view(result)


@app.get("/fabrics/{site}/snmp/state", dependencies=[LOGIN])
async def fabric_snmp_state(site: str, jobs: snmp_passwords.PasswordJobs = Depends(get_password_jobs)) -> list[dict]:
    """Each reader on each active switch, read now from the switches."""
    try:
        return await jobs.switch_state(site)
    except segs.SegmentError as exc:
        raise HTTPException(status_code=404, detail=str(exc))
    except NetBoxError as exc:
        raise HTTPException(status_code=503, detail=str(exc))


@app.post("/snmp-password-jobs", status_code=202, dependencies=[LOGIN, OPERATE])
async def request_snmp_passwords(site: str = Body(), readers: list[str] = Body(), user: str = Depends(current_user),
                                 jobs: snmp_passwords.PasswordJobs = Depends(get_password_jobs),
                                 access: Access = Depends(get_access)) -> dict:
    """Type readers' stored passwords on every active switch of the fabric, after approval."""
    if not access.sees(site):
        raise HTTPException(status_code=403, detail=f"no access to {site}")
    try:
        return {"id": await jobs.request(user, site, readers)}
    except (deploys.DeployError, segs.SegmentError) as exc:
        raise HTTPException(status_code=400, detail=str(exc))
    except NetBoxError as exc:
        raise HTTPException(status_code=503, detail=str(exc))


@app.post("/snmp-password-jobs/{job_id}/approve", dependencies=[LOGIN, OPERATE, Depends(_deploy_approval)])
async def approve_snmp_passwords(job_id: int, user: str = Depends(current_user),
                                 jobs: snmp_passwords.PasswordJobs = Depends(get_password_jobs)) -> dict:
    try:
        await jobs.approve(job_id, user)
    except deploys.DeployError as exc:
        raise HTTPException(status_code=409, detail=str(exc))
    return {"id": job_id}


@app.get("/snmp-password-jobs", dependencies=[LOGIN])
async def list_snmp_password_jobs(limit: int = 20, jobs: snmp_passwords.PasswordJobs = Depends(get_password_jobs),
                                  access: Access = Depends(get_access)) -> list[dict]:
    return [j for j in await deploys.list_deploys(jobs.sessions, min(max(limit, 1), 200), jobs.KIND)
            if access.sees(j["site"])]


@app.get("/snmp-password-jobs/{job_id}", dependencies=[LOGIN])
async def get_snmp_password_job(job_id: int, jobs: snmp_passwords.PasswordJobs = Depends(get_password_jobs),
                                access: Access = Depends(get_access)) -> dict:
    job = await deploys.get_deploy(jobs.sessions, job_id, jobs.KIND)
    if job is None or not access.sees(job["site"]):
        raise HTTPException(status_code=404, detail=f"password job {job_id} not found")
    return job


# -- microsegmentation: Huawei EPGs and GBP contracts ---------------------

class MicrosegMode(BaseModel):
    mode: str   # off, learn (permit between EPGs, counters on) or enforce (deny between EPGs)


class MicrosegGroup(BaseModel):
    segment: int                  # the routed segment's L2 VNI
    name: str
    prefixes: list[str] = []      # inside the segment's subnets
    macs: list[str] = []          # hosts bridged in the segment
    inside: str | None = None     # deny; permit is the default


class MicrosegInside(BaseModel):
    inside: str


class MicrosegContract(BaseModel):
    source: int = Field(alias="from")
    destination: int = Field(alias="to")
    services: list[dict]          # [{"protocol": "tcp", "ports": [5432, 5433]}], or [{"protocol": "any"}]


def _microseg_reader(netbox: NetBoxClient = Depends(get_netbox)) -> rv.RouteReader:
    return rv.RouteReader(netbox)


@app.get("/fabrics/{site}/microsegmentation", dependencies=[LOGIN])
async def get_microsegmentation(site: str, netbox: NetBoxClient = Depends(get_netbox)) -> dict:
    """Mode, EPGs (every routed segment's, named groups inside segments), contracts and the most
    a switch would hold of each resource."""
    try:
        return await microseg.get(netbox, site)
    except segs.SegmentError as exc:
        raise HTTPException(status_code=404, detail=str(exc))
    except NetBoxError as exc:
        raise HTTPException(status_code=503, detail=str(exc))


@app.get("/devices/{name}/microsegmentation", dependencies=[LOGIN])
async def device_microsegmentation(name: str, reader=Depends(_microseg_reader)) -> dict:
    """Read now from the switch: TCAM use per chip, each contract's counters (classifier
    `GBP-<from>-<to>`), and rules or members it could not install. Read only, nothing stored."""
    try:
        return await microseg.state(reader, name)
    except segs.SegmentError as exc:
        raise HTTPException(status_code=400, detail=str(exc))
    except NetBoxError as exc:
        raise HTTPException(status_code=503, detail=str(exc))


@app.put("/fabrics/{site}/microsegmentation/mode", dependencies=INTENT_WRITE)
async def set_microsegmentation_mode(site: str, body: MicrosegMode, user: str = Depends(current_user),
                                     netbox: NetBoxClient = Depends(get_netbox), accounts: Accounts = Depends(get_accounts),
                                     reader=Depends(_microseg_reader)) -> dict:
    """Off, Learn or Enforce. Turning it on is refused while an active switch that would get it
    does not announce the huawei-microsegmentation module (V300R025 or later)."""
    async def change():
        if body.mode != "off":
            await microseg.check_software(netbox, site, lambda name: reader.has_module(name, microseg.MODULE))
        return await microseg.set_mode(netbox, site, body.mode)
    return await _segment_call(change(), accounts, user, "microseg.mode", f"{site} {body.mode}")


@app.post("/fabrics/{site}/microsegmentation/groups", dependencies=INTENT_WRITE)
async def create_microseg_group(site: str, body: MicrosegGroup, user: str = Depends(current_user),
                                netbox: NetBoxClient = Depends(get_netbox), accounts: Accounts = Depends(get_accounts)) -> dict:
    return await _segment_call(microseg.set_group(netbox, site, body.segment, body.name, body.prefixes, body.macs, body.inside),
                               accounts, user, "microseg.group", f"{site} new {body.name} in {body.segment}")


@app.put("/fabrics/{site}/microsegmentation/groups/{epg}", dependencies=INTENT_WRITE)
async def update_microseg_group(site: str, epg: int, body: MicrosegGroup, user: str = Depends(current_user),
                                netbox: NetBoxClient = Depends(get_netbox), accounts: Accounts = Depends(get_accounts)) -> dict:
    return await _segment_call(microseg.set_group(netbox, site, body.segment, body.name, body.prefixes, body.macs, body.inside,
                                                  epg_id=epg), accounts, user, "microseg.group", f"{site} EPG {epg} {body.name}")


@app.delete("/fabrics/{site}/microsegmentation/groups/{epg}", dependencies=INTENT_WRITE)
async def delete_microseg_group(site: str, epg: int, user: str = Depends(current_user),
                                netbox: NetBoxClient = Depends(get_netbox), accounts: Accounts = Depends(get_accounts)) -> dict:
    await _segment_call(microseg.delete_group(netbox, site, epg), accounts, user, "microseg.group", f"{site} delete EPG {epg}")
    return {"deleted": epg}


@app.put("/fabrics/{site}/microsegmentation/epgs/{epg}/inside", dependencies=INTENT_WRITE)
async def set_microseg_inside(site: str, epg: int, body: MicrosegInside, user: str = Depends(current_user),
                              netbox: NetBoxClient = Depends(get_netbox), accounts: Accounts = Depends(get_accounts)) -> dict:
    return await _segment_call(microseg.set_inside(netbox, site, epg, body.inside), accounts, user,
                               "microseg.inside", f"{site} EPG {epg} {body.inside}")


@app.put("/fabrics/{site}/microsegmentation/contracts", dependencies=INTENT_WRITE)
async def set_microseg_contract(site: str, body: MicrosegContract, user: str = Depends(current_user),
                                netbox: NetBoxClient = Depends(get_netbox), accounts: Accounts = Depends(get_accounts)) -> dict:
    """Allow one EPG to another for these services (replaces the contract between them); the
    reply rules are generated."""
    return await _segment_call(microseg.set_contract(netbox, site, body.source, body.destination, body.services), accounts, user,
                               "microseg.contract", f"{site} {body.source} -> {body.destination} {body.services}")


@app.delete("/fabrics/{site}/microsegmentation/contracts/{source}/{destination}", dependencies=INTENT_WRITE)
async def delete_microseg_contract(site: str, source: int, destination: int, user: str = Depends(current_user),
                                   netbox: NetBoxClient = Depends(get_netbox), accounts: Accounts = Depends(get_accounts)) -> dict:
    await _segment_call(microseg.delete_contract(netbox, site, source, destination), accounts, user,
                        "microseg.contract", f"{site} delete {source} -> {destination}")
    return {"deleted": [source, destination]}


# -- QoS: one queue plan on every port, DSCP marks per segment and port ------

class QosEnabled(BaseModel):
    enabled: bool


class QosMark(BaseModel):
    mark: str   # storage (AF31) or scavenger (CS1)


class QosPortMark(BaseModel):
    device: str
    port: str                 # a physical port or an Eth-Trunk
    mark: str | None = None   # None: no mark


@app.get("/fabrics/{site}/qos", dependencies=[LOGIN])
async def get_qos(site: str, netbox: NetBoxClient = Depends(get_netbox)) -> dict:
    """On or off, the segment and port marks, and the queue plan every port gets while on."""
    from generators import qos as plan

    try:
        doc = await qos.get(netbox, site)
    except NetBoxError as exc:
        raise HTTPException(status_code=503, detail=str(exc))
    return {**doc, "plan": {"strict": [5, 6, 7], "weights": plan.WEIGHTS, "marks": plan.MARKS}}


@app.put("/fabrics/{site}/qos/enabled", dependencies=INTENT_WRITE)
async def set_qos_enabled(site: str, body: QosEnabled, user: str = Depends(current_user),
                          netbox: NetBoxClient = Depends(get_netbox), accounts: Accounts = Depends(get_accounts)) -> dict:
    return await _segment_call(qos.set_enabled(netbox, site, body.enabled), accounts, user, "qos.enabled",
                               f"{site} {'on' if body.enabled else 'off'}")


@app.put("/fabrics/{site}/qos/segments/{vni}", dependencies=INTENT_WRITE)
async def set_qos_segment(site: str, vni: int, body: QosMark, user: str = Depends(current_user),
                          netbox: NetBoxClient = Depends(get_netbox), accounts: Accounts = Depends(get_accounts)) -> dict:
    return await _segment_call(qos.set_segment(netbox, site, vni, body.mark), accounts, user, "qos.mark",
                               f"{site} segment {vni} {body.mark}")


@app.delete("/fabrics/{site}/qos/segments/{vni}", dependencies=INTENT_WRITE)
async def delete_qos_segment(site: str, vni: int, user: str = Depends(current_user),
                             netbox: NetBoxClient = Depends(get_netbox), accounts: Accounts = Depends(get_accounts)) -> dict:
    return await _segment_call(qos.set_segment(netbox, site, vni, None), accounts, user, "qos.mark",
                               f"{site} segment {vni} no mark")


@app.put("/fabrics/{site}/qos/ports", dependencies=INTENT_WRITE)
async def set_qos_port(site: str, body: QosPortMark, user: str = Depends(current_user),
                       netbox: NetBoxClient = Depends(get_netbox), accounts: Accounts = Depends(get_accounts)) -> dict:
    """Mark everything entering a port or Eth-Trunk (an M-LAG trunk on both leaves); mark null removes it."""
    return await _segment_call(qos.set_port(netbox, site, body.device, body.port, body.mark), accounts, user, "qos.mark",
                               f"{site} {body.device} {body.port} {body.mark or 'no mark'}")


# -- port settings: name, on/off and frame size of server ports ----------

class PortSettingsEnabled(BaseModel):
    enabled: bool


class PortSettings(BaseModel):
    description: str | None = None   # the port's name; "" removes it
    enabled: bool | None = None      # False: shut down
    frame: int | None = None         # jumbo frame size (Expert); null: the switch's default 9216
    speed: int | None = None         # copper ports only: fixed Mbit/s (10, 100, 1000, 10000); null: auto


@app.get("/fabrics/{site}/port-settings", dependencies=[LOGIN])
async def get_port_settings(site: str, netbox: NetBoxClient = Depends(get_netbox)) -> dict:
    try:
        return await port_settings.document(netbox, site)
    except segs.SegmentError as exc:
        raise HTTPException(status_code=404, detail=str(exc))
    except NetBoxError as exc:
        raise HTTPException(status_code=503, detail=str(exc))


@app.get("/fabrics/{site}/port-settings/adoption", dependencies=[LOGIN, OPERATE])
async def port_settings_adoption(site: str, netbox: NetBoxClient = Depends(get_netbox),
                                 annet: AnnetRunner = Depends(get_annet)) -> dict:
    """What turning port settings on would adopt from the switches (read now; nothing written)."""
    try:
        found = await port_settings.adoption(netbox, annet, site)
    except segs.SegmentError as exc:
        raise HTTPException(status_code=400, detail=str(exc))
    except NetBoxError as exc:
        raise HTTPException(status_code=503, detail=str(exc))
    return {**found, "changes": [{k: v for k, v in c.items() if k != "id"} for c in found["changes"]]}


@app.put("/fabrics/{site}/port-settings/enabled", dependencies=INTENT_WRITE)
async def set_port_settings_enabled(site: str, body: PortSettingsEnabled, user: str = Depends(current_user),
                                    netbox: NetBoxClient = Depends(get_netbox), annet: AnnetRunner = Depends(get_annet),
                                    accounts: Accounts = Depends(get_accounts)) -> dict:
    """On: adopt what the switches have, then manage; off: stop managing (nothing removed)."""
    return await _segment_call(port_settings.set_enabled(netbox, annet, site, body.enabled), accounts, user,
                               "ports.enabled", f"{site} {'on' if body.enabled else 'off'}")


@app.get("/devices/{name}/port-settings/{port:path}", dependencies=[LOGIN])
async def get_port_setting(name: str, port: str, netbox: NetBoxClient = Depends(get_netbox)) -> dict:
    try:
        return await port_settings.get_port(netbox, name, port)
    except segs.SegmentError as exc:
        raise HTTPException(status_code=404, detail=str(exc))
    except NetBoxError as exc:
        raise HTTPException(status_code=503, detail=str(exc))


@app.put("/devices/{name}/port-settings/{port:path}", dependencies=INTENT_WRITE)
async def set_port_setting(name: str, port: str, body: PortSettings, user: str = Depends(current_user),
                           netbox: NetBoxClient = Depends(get_netbox), accounts: Accounts = Depends(get_accounts)) -> dict:
    """Name, on/off, frame size and (copper) speed of a server port or trunk (an M-LAG trunk on both switches)."""
    given = {k: getattr(body, k) for k in body.model_fields_set}
    detail = " ".join(f"{k}={v!r}" for k, v in given.items())
    return await _segment_call(port_settings.set_port(netbox, name, port, **given), accounts, user, "ports.set",
                               f"{name} {port} {detail}")


# -- port protection: storm control, BPDU guard, loop detection ---------------

class ProtectionMode(BaseModel):
    mode: str   # off, watch (log and trap only) or on


class ProtectionTemplate(BaseModel):
    template: str | None = None   # server, hypervisor, or null: unprotected


@app.get("/fabrics/{site}/protection", dependencies=[LOGIN])
async def get_protection(site: str, netbox: NetBoxClient = Depends(get_netbox),
                         prometheus: PrometheusClient | None = Depends(get_prometheus)) -> dict:
    """Off, Watch or On, the protected ports, what each template does, and the ports protection acts
    on now (`tripped`, from the collector's last control poll; empty without Prometheus)."""
    from generators import protection as plan

    try:
        doc, devices = await asyncio.gather(protection.document(netbox, site),
                                            netbox.find("dcim/devices", site=site, status="active"))
        trips = await protection.tripped(prometheus, [d["name"] for d in devices])
    except NetBoxError as exc:
        raise HTTPException(status_code=503, detail=str(exc))
    except PrometheusError:
        trips = {}
    return {"mode": doc["mode"], "ports": doc["ports"],
            "plan": {"storm": plan.STORM, "templates": plan.TEMPLATES, "recovery": plan.RECOVERY},
            "tripped": [{"device": d, "port": p, **t, "text": protection.trip_text(p, t)}
                        for (d, p), ts in sorted(trips.items()) for t in ts]}


@app.put("/fabrics/{site}/protection/mode", dependencies=INTENT_WRITE)
async def set_protection_mode(site: str, body: ProtectionMode, user: str = Depends(current_user),
                              netbox: NetBoxClient = Depends(get_netbox), accounts: Accounts = Depends(get_accounts)) -> dict:
    return await _segment_call(protection.set_mode(netbox, site, body.mode), accounts, user, "protection.mode",
                               f"{site} {body.mode}")


@app.get("/devices/{name}/protection/{port:path}", dependencies=[LOGIN])
async def get_port_protection(name: str, port: str, netbox: NetBoxClient = Depends(get_netbox)) -> dict:
    try:
        return await protection.get_port(netbox, name, port)
    except segs.SegmentError as exc:
        raise HTTPException(status_code=404, detail=str(exc))
    except NetBoxError as exc:
        raise HTTPException(status_code=503, detail=str(exc))


@app.put("/devices/{name}/protection/{port:path}", dependencies=INTENT_WRITE)
async def set_port_protection(name: str, port: str, body: ProtectionTemplate, user: str = Depends(current_user),
                              netbox: NetBoxClient = Depends(get_netbox), accounts: Accounts = Depends(get_accounts)) -> dict:
    """Protect a server port or trunk with a template (an M-LAG trunk on both switches); null removes it."""
    return await _segment_call(protection.set_port(netbox, name, port, body.template), accounts, user,
                               "protection.port", f"{name} {port} {body.template or 'none'}")


# -- DC links: EVPN DCI between two fabrics' border pairs -----------------
# A link spans two fabrics, so changing one needs an account that reaches every fabric (approver).

class DciUplink(BaseModel):
    port: str
    address: str      # this end, a /30 or /31
    neighbour: str    # the other DC's border (dark fibre) or the provider's PE (L3 VPN)
    asn: int


class DciSide(BaseModel):
    fabric: str
    pair: list[str]
    uplinks: dict[str, list[DciUplink]] = {}


class DciLink(BaseModel):
    sides: list[DciSide]
    split_group: str = "DCI"


class DciSegment(BaseModel):
    vnis: dict[str, int]   # the segment's VNI in each fabric; the DCI VNI is picked by the platform


DCI_WRITE = [*INTENT_WRITE, APPROVE]


@app.get("/dci", dependencies=[LOGIN, APPROVE])
async def get_dci(netbox: NetBoxClient = Depends(get_netbox)) -> dict:
    try:
        return await dci.get(netbox)
    except NetBoxError as exc:
        raise HTTPException(status_code=503, detail=str(exc))


@app.put("/dci/links/{name}", dependencies=DCI_WRITE)
async def set_dci_link(name: str, body: DciLink, user: str = Depends(current_user),
                       netbox: NetBoxClient = Depends(get_netbox), accounts: Accounts = Depends(get_accounts)) -> dict:
    sides = [s.model_dump() for s in body.sides]
    return await _segment_call(dci.set_link(netbox, name, sides, body.split_group), accounts, user, "dci.link",
                               f"{name} {' <-> '.join(s.fabric for s in body.sides)}")


@app.delete("/dci/links/{name}", dependencies=DCI_WRITE)
async def delete_dci_link(name: str, user: str = Depends(current_user),
                          netbox: NetBoxClient = Depends(get_netbox), accounts: Accounts = Depends(get_accounts)) -> dict:
    await _segment_call(dci.delete_link(netbox, name), accounts, user, "dci.link", f"delete {name}")
    return {"deleted": name}


@app.put("/dci/links/{name}/segments/{segment}", dependencies=DCI_WRITE)
async def set_dci_segment(name: str, segment: str, body: DciSegment, user: str = Depends(current_user),
                          netbox: NetBoxClient = Depends(get_netbox), accounts: Accounts = Depends(get_accounts)) -> dict:
    return await _segment_call(dci.set_segment(netbox, name, segment, body.vnis), accounts, user,
                               "dci.segment", f"{name} {segment} {body.vnis}")


@app.delete("/dci/links/{name}/segments/{segment}", dependencies=DCI_WRITE)
async def delete_dci_segment(name: str, segment: str, user: str = Depends(current_user),
                             netbox: NetBoxClient = Depends(get_netbox), accounts: Accounts = Depends(get_accounts)) -> dict:
    await _segment_call(dci.delete_segment(netbox, name, segment), accounts, user, "dci.segment", f"{name} stop {segment}")
    return {"deleted": segment}


@app.get("/routing", dependencies=[LOGIN])
async def get_routing_intent(site: str, store: routing_intent.RoutingStore = Depends(get_routing_store)) -> dict:
    """A fabric's routing intent per device, and what is retired (still to be removed)."""
    try:
        return (await store.load(site)).model_dump(mode="json", exclude_defaults=True)
    except segs.SegmentError as exc:
        raise HTTPException(status_code=404, detail=str(exc))
    except NetBoxError as exc:
        raise HTTPException(status_code=503, detail=str(exc))


@app.get("/routing/{site}/targets", dependencies=[LOGIN])
async def routing_targets(site: str, store: routing_intent.RoutingStore = Depends(get_routing_store),
                          netbox: NetBoxClient = Depends(get_netbox)) -> list[dict]:
    """Where routing intent is set in a fabric: each unpaired device and each M-LAG pair, with
    its devices and the VPN instances its routing objects may use (besides the global table)."""
    try:
        state = await store.fabric_state(site)   # may adopt legacy segments (a write): first
        found, gateways, borders = await asyncio.gather(netbox.find("dcim/devices", site=site), store.gateways(site),
                                                        store.borders(site))
        devices = sorted(found, key=lambda d: d["name"])
        by_name = {d["name"]: d for d in devices}
        targets: dict[str, list[dict]] = {}
        for device in devices:
            # From the list itself: a lookup per device made this page take seconds (timing log).
            peer = await store.peer_of(device)
            target = "+".join(sorted((device["name"], peer))) if peer else device["name"]
            targets.setdefault(target, []).append({"name": device["name"], "role": (device.get("role") or {}).get("slug"),
                                                   "status": routing_intent.status_of(device)})
        return [{"target": target, "devices": members,
                 "vpns": await store.vpns(site, target, state, by_name, gateways, borders)}
                for target, members in sorted(targets.items())]
    except segs.SegmentError as exc:
        raise HTTPException(status_code=404, detail=str(exc))
    except NetBoxError as exc:
        raise HTTPException(status_code=503, detail=str(exc))


@app.put("/routing/{site}/devices/{device}", dependencies=INTENT_WRITE)
async def set_device_routing(
    site: str, device: str, routing: routing_intent.DeviceRouting,
    user: str = Depends(current_user), store: routing_intent.RoutingStore = Depends(get_routing_store),
    accounts: Accounts = Depends(get_accounts),
) -> dict:
    """Replace one device's routing intent; what it no longer has is retired (removed by the
    next deploy). The body is validated: only forms verified on the lab switch are accepted."""
    document = await _segment_call(store.set_device(site, device, routing), accounts, user, "routing.set",
                                   f"{site} {device}")
    return document.model_dump(mode="json", exclude_defaults=True)


def get_importer(request: Request) -> routing_import.RoutingImporter:
    return _needs_database(getattr(request.app.state, "importer", None))


@app.get("/routing/{site}/imports", dependencies=[LOGIN])
async def routing_imports(site: str, importer: routing_import.RoutingImporter = Depends(get_importer),
                          netbox: NetBoxClient = Depends(get_netbox)) -> list[dict]:
    """The latest auto-import per device of the fabric: what was adopted, what is unmanaged."""
    try:
        names = {d["name"] for d in await netbox.find("dcim/devices", site=site)}
    except NetBoxError as exc:
        raise HTTPException(status_code=503, detail=str(exc))
    return [vars(r) for name, r in sorted(importer.reports.items()) if name in names]


@app.post("/routing/{site}/devices/{device}/import", dependencies=INTENT_WRITE)
async def import_routing(site: str, device: str, user: str = Depends(current_user),
                         importer: routing_import.RoutingImporter = Depends(get_importer),
                         netbox: NetBoxClient = Depends(get_netbox)) -> dict:
    """Read the switch now and adopt its hand-made routing objects (also runs after each drift
    run and before each deploy). Read-only on the switch."""
    try:
        found = await netbox.find_one("dcim/devices", name=device)
    except NetBoxError as exc:
        raise HTTPException(status_code=503, detail=str(exc))
    if found is None or (found.get("site") or {}).get("slug") != site:
        raise HTTPException(status_code=404, detail=f"{device} is not a device of fabric {site}")
    return vars(await importer.run(device, user=user))


def mount_gui(target: FastAPI, dist: Path) -> bool:
    """Serve the built GUI (gui/dist) at /ui/, if it was built into the image."""
    if not (dist / "index.html").is_file():
        return False
    target.mount("/ui", StaticFiles(directory=dist, html=True), name="gui")

    @target.get("/", include_in_schema=False)
    async def root() -> RedirectResponse:
        return RedirectResponse("/ui/")

    return True


mount_gui(app, Path(os.environ.get("GUI_DIST", "gui/dist")))


# -- route view -----------------------------------------------------------------------------

def get_route_reader(netbox: NetBoxClient = Depends(get_netbox)) -> rv.RouteReader:
    return rv.RouteReader(netbox)


async def _route_call(call):
    try:
        return await call
    except segs.SegmentError as exc:
        raise HTTPException(status_code=400, detail=str(exc))
    except NetBoxError as exc:
        raise HTTPException(status_code=503, detail=str(exc))


def get_clickhouse(request: Request):
    found = getattr(request.app.state, "clickhouse", None)
    if found is None:
        raise HTTPException(status_code=503, detail="the flows store is not configured (CLICKHOUSE_PASSWORD)")
    return found


async def _flows_call(call):
    try:
        return await call
    except ValueError as exc:
        raise HTTPException(status_code=400, detail=str(exc))
    except (RuntimeError, httpx.HTTPError) as exc:   # ClickHouse refused or is away
        raise HTTPException(status_code=503, detail=f"flows store: {exc}")


@app.get("/fabrics/{site}/flows", dependencies=[LOGIN])
async def fabric_flows(site: str, minutes: int = 60, kind: str = "edge", clickhouse=Depends(get_clickhouse)) -> dict:
    """Top talkers, conversations, segment pairs and busiest ports of the fabric's NetStream
    samples over the last `minutes`: edge ports by default, `kind=vxlan` for uplinks."""
    from orchestrator import flows_view

    return await _flows_call(flows_view.view(clickhouse, site, minutes, kind))


@app.get("/devices/{name}/flows", dependencies=[LOGIN])
async def device_flows(name: str, minutes: int = 60, kind: str = "edge", clickhouse=Depends(get_clickhouse),
                       netbox: NetBoxClient = Depends(get_netbox)) -> dict:
    """The same for one switch's own ports."""
    from orchestrator import flows_view

    device = await netbox.find_one("dcim/devices", name=name)
    if device is None:
        raise HTTPException(status_code=404, detail=f"no device {name!r}")
    return await _flows_call(flows_view.view(clickhouse, (device.get("site") or {}).get("slug"), minutes, kind, name))


@app.get("/devices/{name}/logs", dependencies=[LOGIN])
async def device_logs(name: str, severity: int = 7, text: str = "", hours: int = 24, limit: int = 500,
                      clickhouse=Depends(get_clickhouse)) -> list[dict]:
    """A switch's syslog messages, newest first: at `severity` or worse (0 emergency ...
    7 debugging), containing `text`, over the last `hours` (kept 90 days)."""
    from syslogs import store

    return await _flows_call(store.messages(clickhouse, name, severity, text.strip(), hours, limit))


@app.get("/fabrics/{site}/logs", dependencies=[LOGIN])
async def fabric_logs(site: str, severity: int = 4, text: str = "", hours: int = 24, limit: int = 100,
                      clickhouse=Depends(get_clickhouse)) -> list[dict]:
    """Every switch's syslog messages of a fabric, newest first (the NOC's feed): warnings and
    worse unless asked otherwise."""
    from syslogs import store

    return await _flows_call(store.messages(clickhouse, None, severity, text.strip(), hours, limit, site=site))


@app.get("/fabrics/{site}/trace", dependencies=[LOGIN])
async def path_trace(site: str, source: str, destination: str, netbox: NetBoxClient = Depends(get_netbox),
                     reader: rv.RouteReader = Depends(get_route_reader)) -> dict:
    """The path from `source` to `destination` (IPv4 or MAC) in the fabric: ARP and MAC tables
    of its active switches read now, the rest from intent. Nothing is stored or configured."""
    from orchestrator import trace

    try:
        return await trace.run(netbox, trace.TableReader(reader), site, source, destination)
    except ValueError as exc:
        raise HTTPException(status_code=400, detail=str(exc))
    except NetBoxError as exc:
        raise HTTPException(status_code=503, detail=str(exc))


@app.get("/fabrics/{site}/reach", dependencies=[LOGIN])
async def reachability(site: str, source: str = Query(alias="from"), destination: str = Query(alias="to"),
                       proto: str | None = None, port: int | None = None, netbox: NetBoxClient = Depends(get_netbox),
                       reader: rv.RouteReader = Depends(get_route_reader),
                       prometheus: PrometheusClient | None = Depends(get_prometheus)) -> dict:
    """Why can't A reach B: the first place traffic stops, or the path both ways. Nothing is
    stored or configured."""
    from orchestrator import reach

    try:
        return await reach.run(netbox, reader, prometheus, site, source, destination, proto, port)
    except ValueError as exc:
        raise HTTPException(status_code=400, detail=str(exc))
    except NetBoxError as exc:
        raise HTTPException(status_code=503, detail=str(exc))


@app.get("/fabrics/{site}/reach/hosts", dependencies=[LOGIN])
async def reach_hosts(site: str, netbox: NetBoxClient = Depends(get_netbox),
                      reader: rv.RouteReader = Depends(get_route_reader)) -> dict:
    """What the Reachability boxes suggest, from the tables read now."""
    from orchestrator import reach

    try:
        return await reach.hosts(netbox, reader, site)
    except NetBoxError as exc:
        raise HTTPException(status_code=503, detail=str(exc))


@app.get("/devices/{name}/routes", dependencies=[LOGIN])
async def device_routes(name: str, reader: rv.RouteReader = Depends(get_route_reader)) -> dict:
    """Every instance's IPv4 and IPv6 routing tables, read from the switch now (inactive routes included)."""
    return await _route_call(rv.routing_table(reader, name))


@app.get("/devices/{name}/bgp", dependencies=[LOGIN])
async def device_bgp(name: str, vpn: str | None = None, reader: rv.RouteReader = Depends(get_route_reader),
                     store: routing_intent.RoutingStore = Depends(get_routing_store)) -> dict:
    """The BGP tables and peers (IPv4 and IPv6) of the global table or a VPN instance, read from the switch now."""
    return await _route_call(rv.bgp(reader, store, name, vpn or None))


@app.get("/devices/{name}/bgp/simulation", dependencies=[LOGIN])
async def device_bgp_simulation(name: str, peer: str, vpn: str | None = None,
                                reader: rv.RouteReader = Depends(get_route_reader),
                                store: routing_intent.RoutingStore = Depends(get_routing_store)) -> dict:
    """One peer's routes with and without its policies (simulated; the switch is not changed)."""
    return await _route_call(rv.simulation(reader, store, name, vpn or None, peer))


# -- import an existing fabric ----------------------------------------------------------------

def get_imports(request: Request) -> imp.Imports:
    return request.app.state.imports


async def _import_call(call, accounts: Accounts | None = None, user: str | None = None, action: str = "",
                       detail: str = ""):
    try:
        result = await call
    except (segs.SegmentError, hostkeys.HostKeyError) as exc:
        raise HTTPException(status_code=400, detail=redact(str(exc)))
    except NetBoxError as exc:
        raise HTTPException(status_code=503, detail=str(exc))
    if accounts is not None:
        await audit(accounts.sessions, user, action, detail=detail)
    return result


class ImportStart(BaseModel):
    addresses: list[str]   # management addresses with mask


class ImportApproval(BaseModel):
    address: str
    keys: list[str]        # exactly the keys shown, "<type> <base64>"


class ImportChoices(BaseModel):
    name: str
    pools: dict[str, str] = {}
    gateway_mac: str | None = None
    roles: dict[str, str] = {}
    architecture: str | None = None
    gateway_pair: list[str] | None = None
    drop: list[int] = []   # bridge-domain IDs left out of the import (the first deploy would remove them)


@app.post("/imports", status_code=201, dependencies=[LOGIN, OPERATE])
async def start_import(body: ImportStart, netbox: NetBoxClient = Depends(get_netbox),
                       imports: imp.Imports = Depends(get_imports)) -> dict:
    """Start an import: the host keys each address offers (ports 22 and 830), to compare."""
    return await _import_call(imports.start(netbox, body.addresses))


@app.get("/imports/{import_id}", dependencies=[LOGIN])
async def get_import(import_id: str, imports: imp.Imports = Depends(get_imports)) -> dict:
    async def view():
        return imports.view(import_id, imports._session(import_id))
    return await _import_call(view())


@app.post("/imports/{import_id}/approve", dependencies=[LOGIN, APPROVE])
async def approve_import_keys(import_id: str, body: ImportApproval, user: str = Depends(current_user),
                              imports: imp.Imports = Depends(get_imports),
                              accounts: Accounts = Depends(get_accounts)) -> dict:
    """An approver compared the fingerprints with the switch's console: these keys are trusted."""
    return await _import_call(imports.approve(import_id, body.address, body.keys, user), accounts, user,
                              "import.approve-keys",
                              f"{body.address}: {', '.join(hostkeys.fingerprint(k) for k in body.keys if len(k.split()) > 1)}")


@app.post("/imports/{import_id}/read", dependencies=[LOGIN, OPERATE])
async def read_import(import_id: str, imports: imp.Imports = Depends(get_imports)) -> dict:
    """Read every approved switch over SSH (display commands only)."""
    return await _import_call(imports.read(import_id))


@app.post("/imports/{import_id}/preview", dependencies=[LOGIN, OPERATE])
async def preview_import(import_id: str, body: ImportChoices, imports: imp.Imports = Depends(get_imports)) -> dict:
    """The fabric the switches give, and the patch each would get; nothing is written."""
    return await _import_call(imports.preview(import_id, body.model_dump()))


@app.post("/imports/{import_id}/write", status_code=201, dependencies=INTENT_WRITE)
async def write_import(import_id: str, body: ImportChoices, user: str = Depends(current_user),
                       netbox: NetBoxClient = Depends(get_netbox), imports: imp.Imports = Depends(get_imports),
                       accounts: Accounts = Depends(get_accounts)) -> dict:
    """Write the imported fabric to NetBox (its switches active and pinned; deploys stay off)."""
    return await _import_call(imports.write(netbox, import_id, body.model_dump()), accounts, user, "fabric.import",
                              body.name)


@app.delete("/imports/{import_id}", dependencies=[LOGIN, OPERATE])
async def drop_import(import_id: str, imports: imp.Imports = Depends(get_imports)) -> dict:
    async def drop():
        imports.drop(import_id)
        return {"dropped": import_id}
    return await _import_call(drop())
