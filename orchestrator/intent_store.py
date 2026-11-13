"""Intent documents in the platform database (ROADMAP, code redesign step 2), first phase: a shadow.

NetBox config contexts are still the source: every config-context write through the live NetBox
client (`NetBoxClient.on_context_write`) also records a new version here, and `compare` lists where
the two stores differ (exported on /metrics, alert FabricIntentStoreDiffers). Generators keep reading
the contexts through Annet. Every version is kept. The drafts' NetBox copy has no hook, so staged
changes are recorded only when applied at their window.

    python -m orchestrator.intent_store check      # differences; exit 1 if any
    python -m orchestrator.intent_store backfill   # first copy of every context the database lacks
"""

import asyncio
import sys

from sqlalchemy import func, select
from sqlalchemy.exc import IntegrityError

from orchestrator import db
from orchestrator.db import IntentDocument

CONTEXTS = "extras/config-contexts"
METRIC = "fabric_intent_store_differences"


def _sites(context: dict) -> list[str]:
    return sorted(s["slug"] if isinstance(s, dict) else str(s) for s in context.get("sites") or [])


class IntentStore:
    def __init__(self, sessions):
        self.sessions = sessions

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
        contexts, stored = await asyncio.gather(nb.find(CONTEXTS), self.latest())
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
        contexts, stored = await asyncio.gather(nb.find(CONTEXTS), self.latest())
        added = []
        for context in contexts:
            if context["name"] not in stored:
                await self.record(context["name"], context.get("data"), _sites(context))
                added.append(context["name"])
        return added

    def hook(self):
        """For `NetBoxClient.on_context_write`: the object NetBox returned (None: deleted)."""
        async def written(name: str, context: dict | None) -> None:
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
    if len(sys.argv) != 2 or sys.argv[1] not in ("check", "backfill"):
        sys.exit("usage: python -m orchestrator.intent_store check|backfill")
    sys.exit(asyncio.run(_main(sys.argv[1])))
