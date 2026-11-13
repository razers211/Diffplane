"""Intent documents in the platform database, shadow phase: config-context writes kept, versioned, and compared."""

import asyncio
import json

import httpx

from orchestrator import db
from orchestrator.intent_store import IntentStore, metrics
from orchestrator.netbox import NetBoxClient


def run(coro):
    return asyncio.run(coro)


def fake_contexts():
    """A NetBox with only config contexts, rendered as NetBox does (sites as nested objects)."""
    objects: dict[int, dict] = {}

    def render(obj):
        return {**obj, "sites": [{"id": 1, "slug": s} for s in obj.get("sites", [])]}

    def handler(request: httpx.Request) -> httpx.Response:
        parts = request.url.path.strip("/").split("/")   # api, extras, config-contexts[, id]
        oid = int(parts[3]) if len(parts) > 3 and parts[3] else None
        if request.method == "GET" and oid is None:
            name = request.url.params.get("name")
            found = [render(o) for o in objects.values() if name in (None, o["name"])]
            return httpx.Response(200, json={"results": found, "next": None})
        if request.method == "GET":
            return httpx.Response(200, json=render(objects[oid]))
        if request.method == "POST":
            oid = max(objects, default=0) + 1
            objects[oid] = {"id": oid, **json.loads(request.content)}
            return httpx.Response(201, json=render(objects[oid]))
        if request.method == "PATCH":
            objects[oid].update(json.loads(request.content))
            return httpx.Response(200, json=render(objects[oid]))
        del objects[oid]
        return httpx.Response(204)

    return objects, NetBoxClient("http://netbox", "token", transport=httpx.MockTransport(handler))


def test_context_writes_are_versioned_and_compared(database_url):
    objects, nb = fake_contexts()
    store = IntentStore(db.make_sessionmaker(db.make_engine(database_url, pooled=False)))
    nb.on_context_write = store.hook()

    async def scenario():
        made = await nb.create("extras/config-contexts", {"name": "routing-example", "data": {"a": 1}, "sites": ["example"]})
        await nb.update("extras/config-contexts", made["id"], {"data": {"a": 2}})
        await nb.update("extras/config-contexts", made["id"], {"data": {"a": 2}})   # same: no new version
        assert await store.compare(nb) == []
        await nb.delete("extras/config-contexts", made["id"])
        return await store.history("routing-example"), await store.compare(nb)

    history, after = run(scenario())
    assert [(h["version"], h["data"], h["sites"]) for h in history] == \
        [(1, {"a": 1}, ["example"]), (2, {"a": 2}, ["example"]), (3, None, [])]
    assert after == []                                                             # deleted in both


def test_differences_are_reported_and_backfill_takes_only_unseen_documents(database_url):
    objects, nb = fake_contexts()
    store = IntentStore(db.make_sessionmaker(db.make_engine(database_url, pooled=False)))

    async def scenario():
        await nb.create("extras/config-contexts", {"name": "fabric-example", "data": {"x": 1}, "sites": ["example"]})
        await nb.create("extras/config-contexts", {"name": "dci", "data": {"links": {}}, "sites": []})
        missing = await store.compare(nb)
        assert sorted(await store.backfill(nb)) == ["dci", "fabric-example"]
        objects[1]["data"] = {"x": 2}                                              # written outside the hook
        await store.record("segments-gone", {"y": 1}, ["gone"])
        return missing, await store.compare(nb), await store.backfill(nb)

    missing, found, again = run(scenario())
    assert {d["difference"] for d in missing} == {"missing in the database"}
    assert [(d["name"], d["difference"]) for d in found] == \
        [("fabric-example", "differs"), ("segments-gone", "missing in NetBox")]
    assert again == []                                                             # a differing one is not overwritten
    assert "fabric_intent_store_differences 2" in metrics(found)


def test_a_failing_store_never_fails_the_netbox_write(database_url, capsys):
    objects, nb = fake_contexts()

    async def broken(name, context):
        raise RuntimeError("database down")
    nb.on_context_write = broken
    made = run(nb.create("extras/config-contexts", {"name": "fabric-example", "data": {}, "sites": []}))
    assert made["id"] in objects
    assert "fabric-example not recorded" in capsys.readouterr().err
