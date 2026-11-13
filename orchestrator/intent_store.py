"""Intent documents in the platform database (ROADMAP, code redesign step 2).

Every config-context write through the live NetBox client (`NetBoxClient.on_context_write`) also
records a new version here; every version is kept. `compare` lists where the two stores differ
(exported on /metrics, alert FabricIntentStoreDiffers). Generators read the contexts in NetBox
through Annet, whichever store is the source.

The setting INTENT_SOURCE says which store the platform reads intent from:
- `netbox` (default, the shadow): NetBox's config contexts; a version that could not be recorded
  here is logged and shows in `compare`.
- `database` (the flip, allowed only while the stores agree): the newest versions here
  (`NetBoxClient.context_reads`); NetBox holds the published copy, still written first, and a
  write that could not be recorded here fails with an error. `republish` makes NetBox equal to
  the database again. Flipping back needs nothing.

The drafts' NetBox copy is made from the source's documents and has no hook, so staged changes
are recorded only when applied at their window.

    python -m orchestrator.intent_store check      # differences; exit 1 if any
    python -m orchestrator.intent_store backfill   # first copy of every context the database lacks
    python -m orchestrator.intent_store republish  # database is the source: NetBox made equal to it
"""

import asyncio
import os
import sys

from sqlalchemy import func, select
from sqlalchemy.exc import IntegrityError

from orchestrator import db
from orchestrator.db import IntentDocument, Setting

CONTEXTS = "extras/config-contexts"
METRIC = "fabric_intent_store_differences"
SETTING = "INTENT_SOURCE"


def _sites(context: dict) -> list[str]:
    return sorted(s["slug"] if isinstance(s, dict) else str(s) for s in context.get("sites") or [])


def source() -> str:
    return "database" if os.environ.get(SETTING) == "database" else "netbox"


async def saved_source(sessions) -> str:
    """For other processes (the seed, this module's commands): the GUI's value over .env."""
    async with sessions() as session:
        row = await session.get(Setting, SETTING)
    return "database" if (row.value if row else os.environ.get(SETTING)) == "database" else "netbox"


class IntentStore:
    def __init__(self, sessions):
        self.sessions = sessions
        self._ids: dict[str, int] = {}   # NetBox's id of each context: callers update and delete by it
        self._site_ids: dict[str, int] = {}

    def attach(self, nb, reads_from: str | None = None) -> None:
        """Hook this store to a NetBox client, reads included when the database is the source."""
        nb.on_context_write = self.hook()
        nb.context_reads = self.contexts if (reads_from or source()) == "database" else None

    async def contexts(self, nb) -> list[dict]:
        """The newest version of every document, in the shape NetBox lists config contexts."""
        rows = [row for row in (await self.latest()).values() if row.data is not None]
        # NetBox's ids never change: read once, then again only for a name or site not seen yet
        if any(row.name not in self._ids or set(row.sites) - set(self._site_ids) for row in rows):
            published, sites = await asyncio.gather(nb.published_contexts(), nb.find("dcim/sites"))
            self._ids = {c["name"]: c["id"] for c in published}
            self._site_ids = {site["slug"]: site["id"] for site in sites}
        # id None: in the database but not published (compare shows it; republish creates it)
        return [{"id": self._ids.get(row.name), "name": row.name, "data": row.data,
                 "sites": [{"id": self._site_ids.get(slug), "slug": slug} for slug in row.sites]} for row in rows]

    async def latest(self) -> dict[str, IntentDocument]:
        """The newest version of each document, deleted ones included."""
        newest = select(IntentDocument.name, func.max(IntentDocument.version).label("v")) \
            .group_by(IntentDocument.name).subquery()
        async with self.sessions() as session:
            rows = await session.scalars(select(IntentDocument).join(
                newest, (IntentDocument.name == newest.c.name) & (IntentDocument.version == newest.c.v)))
            return {row.name: row for row in rows}

    async def record(self, name: str, data: dict | None, sites: list[str]) -> int | None:
        """A new version when it differs from the newest one (None: unchanged)."""
        for _ in range(3):   # two writers of one document at once: the second takes the next number
            async with self.sessions() as session:
                last = await session.scalar(select(IntentDocument).where(IntentDocument.name == name)
                                            .order_by(IntentDocument.version.desc()).limit(1))
                if last is not None and last.data == data and (data is None or last.sites == sites):
                    return None
                if last is None and data is None:
                    return None
                version = (last.version if last else 0) + 1
                session.add(IntentDocument(name=name, version=version, data=data, sites=sites))
                try:
                    await session.commit()
                    return version
                except IntegrityError:
                    await session.rollback()
        raise RuntimeError(f"intent document {name}: no free version number after 3 tries")

    async def history(self, name: str) -> list[dict]:
        async with self.sessions() as session:
            rows = await session.scalars(select(IntentDocument).where(IntentDocument.name == name)
                                         .order_by(IntentDocument.version))
            return [{"version": r.version, "written_at": r.written_at.isoformat(), "sites": r.sites, "data": r.data}
                    for r in rows]

    async def compare(self, nb) -> list[dict]:
        """Where NetBox's config contexts and the newest versions here differ."""
        contexts, stored = await asyncio.gather(nb.published_contexts(), self.latest())
        out = []
        for context in contexts:
            row = stored.pop(context["name"], None)
            if row is None or row.data is None:
                out.append({"name": context["name"], "difference": "missing in the database"})
            elif row.data != context.get("data") or row.sites != _sites(context):
                out.append({"name": context["name"], "difference": "differs", "version": row.version})
        out += [{"name": name, "difference": "missing in NetBox", "version": row.version}
                for name, row in stored.items() if row.data is not None]
        return sorted(out, key=lambda d: d["name"])

    async def backfill(self, nb) -> list[str]:
        """Record every context the database has never seen (a fabric made before the store);
        one it has, but differently, is left for `compare` to show."""
        contexts, stored = await asyncio.gather(nb.published_contexts(), self.latest())
        added = []
        for context in contexts:
            if context["name"] not in stored:
                await self.record(context["name"], context.get("data"), _sites(context))
                added.append(context["name"])
        return added

    async def republish(self, nb) -> list[str]:
        """NetBox's config contexts made equal to the newest versions here (the database is the
        source): what was done. Straight to NetBox, so nothing is recorded as a new version."""
        contexts, stored = await asyncio.gather(nb.published_contexts(), self.latest())
        site_ids = {site["slug"]: site["id"] for site in await nb.find("dcim/sites")}
        done = []
        for context in contexts:
            row = stored.pop(context["name"], None)
            if row is None or row.data is None:
                await nb._request("DELETE", f"{CONTEXTS}/{context['id']}/")
                done.append(f"deleted {context['name']}")
            elif row.data != context.get("data") or row.sites != _sites(context):
                await nb._request("PATCH", f"{CONTEXTS}/{context['id']}/",
                                  json={"data": row.data, "sites": [site_ids[s] for s in row.sites]})
                done.append(f"updated {context['name']} to version {row.version}")
        for name, row in stored.items():
            if row.data is not None:
                await nb._request("POST", f"{CONTEXTS}/", json={
                    "name": name, "data": row.data, "sites": [site_ids[s] for s in row.sites]})
                done.append(f"created {name} at version {row.version}")
        self._ids = {}
        return done

    def hook(self):
        """For `NetBoxClient.on_context_write`: the object NetBox returned (None: deleted)."""
        async def written(name: str, context: dict | None) -> None:
            if context is None:
                self._ids.pop(name, None)
            else:
                self._ids[name] = context["id"]
            await self.record(name, None if context is None else context.get("data"),
                              [] if context is None else _sites(context))
        return written


def metrics(differences: list[dict] | None) -> str:
    lines = [f"# HELP {METRIC} Intent documents that differ between NetBox and the platform database.",
             f"# TYPE {METRIC} gauge"]
    if differences is not None:
        lines.append(f"{METRIC} {len(differences)}")
    return "\n".join(lines) + "\n"


async def _main(command: str) -> int:
    from orchestrator.config import Settings
    from orchestrator.netbox import NetBoxClient

    settings = Settings.from_env()
    engine = db.make_engine(settings.database_url, pooled=False)
    netbox = NetBoxClient(settings.netbox_url, settings.netbox_token, settings.netbox_timeout)
    store = IntentStore(db.make_sessionmaker(engine))
    try:
        if command == "republish":
            if await saved_source(store.sessions) != "database":
                print("NetBox is the source of intent: nothing to republish (see check and backfill).", file=sys.stderr)
                return 1
            for line in await store.republish(netbox):
                print(line)
            return 0
        if command == "backfill":
            for name in await store.backfill(netbox):
                print(f"recorded {name}")
            return 0
        found = await store.compare(netbox)
        for d in found:
            print(f"{d['name']}: {d['difference']}")
        print(f"{len(found)} differences" if found else "NetBox and the database agree.")
        return 1 if found else 0
    finally:
        await netbox.aclose()
        await engine.dispose()


if __name__ == "__main__":
    if len(sys.argv) != 2 or sys.argv[1] not in ("check", "backfill", "republish"):
        sys.exit("usage: python -m orchestrator.intent_store check|backfill|republish")
    sys.exit(asyncio.run(_main(sys.argv[1])))
