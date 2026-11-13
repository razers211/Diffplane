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
        return {**obj, "sites": [{"id": 1, "slug": "example" if s == 1 else s} for s in obj.get("sites", [])]}

    def handler(request: httpx.Request) -> httpx.Response:
        parts = request.url.path.strip("/").split("/")   # api, extras, config-contexts[, id]
        if parts[1:3] == ["dcim", "sites"]:
            return httpx.Response(200, json={"results": [{"id": 1, "slug": "example"}], "next": None})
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


def flipped(database_url):
    objects, nb = fake_contexts()
    store = IntentStore(db.make_sessionmaker(db.make_engine(database_url, pooled=False)))
    store.attach(nb, "database")
    return objects, nb, store


def test_with_the_database_as_the_source_reads_never_use_netboxs_copy(database_url):
    objects, nb, store = flipped(database_url)

    async def scenario():
        made = await nb.create("extras/config-contexts", {"name": "fabric-example", "data": {"x": 1}, "sites": ["example"]})
        await nb.create("extras/config-contexts", {"name": "dci", "data": {}, "sites": []})
        objects[made["id"]]["data"] = {"x": "changed in NetBox only"}
        read = await nb.find_one("extras/config-contexts", name="fabric-example")
        assert (read["id"], read["data"], read["sites"]) == (made["id"], {"x": 1}, [{"id": 1, "slug": "example"}])
        assert sorted(c["name"] for c in await nb.find("extras/config-contexts")) == ["dci", "fabric-example"]
        await nb.update("extras/config-contexts", read["id"], {"data": {**read["data"], "y": 2}})   # as every caller does
        assert (await nb.find_one("extras/config-contexts", name="fabric-example"))["data"] == {"x": 1, "y": 2}
        assert await store.compare(nb) == []
        await nb.delete("extras/config-contexts", read["id"])
        assert await nb.find_one("extras/config-contexts", name="fabric-example") is None

    run(scenario())


def test_republish_makes_netbox_equal_to_the_database(database_url):
    objects, nb, store = flipped(database_url)

    async def scenario():
        kept = await nb.create("extras/config-contexts", {"name": "routing-example", "data": {"a": 1}, "sites": []})
        gone = await nb.create("extras/config-contexts", {"name": "qos-example", "data": {"q": 1}, "sites": ["example"]})
        objects[kept["id"]]["data"] = {"a": "wrong"}                               # NetBox's copy drifted
        del objects[gone["id"]]                                                    # ... and lost one
        objects[99] = {"id": 99, "name": "stray", "data": {}, "sites": []}         # ... and has one the database never had
        done = await store.republish(nb)
        return done, await store.compare(nb), await store.history("routing-example")

    done, after, history = run(scenario())
    assert sorted(d.split(" ")[0] + " " + d.split(" ")[1] for d in done) == \
        ["created qos-example", "deleted stray", "updated routing-example"]
    assert after == [] and len(history) == 1                                       # no new version from publishing


def test_as_the_source_a_write_the_database_did_not_record_is_an_error(database_url):
    import pytest
    from orchestrator.netbox import NetBoxError
    objects, nb, store = flipped(database_url)

    async def broken(name, context):
        raise RuntimeError("database down")
    nb.on_context_write = broken
    with pytest.raises(NetBoxError, match="not saved in the platform database"):
        run(nb.create("extras/config-contexts", {"name": "fabric-example", "data": {}, "sites": []}))


def test_the_flip_is_refused_while_the_stores_differ(database_url, monkeypatch):
    from fastapi.testclient import TestClient
    from orchestrator.app import ADMIN, app, current_user, get_settings
    from orchestrator.deps import LOGIN
    from orchestrator.platform_settings import PlatformSettings

    objects, nb = fake_contexts()
    sessions = db.make_sessionmaker(db.make_engine(database_url, pooled=False))
    store = IntentStore(sessions)
    store.attach(nb, "netbox")
    env: dict = {}
    settings = PlatformSettings(sessions, env=env)
    monkeypatch.setattr("orchestrator.intent_store.os.environ", env)
    app.state.intent_store, app.state.netbox, app.state.drift = store, nb, None
    app.dependency_overrides.update({get_settings: lambda: settings, current_user: lambda: "ada",
                                     LOGIN.dependency: lambda: None, ADMIN.dependency: lambda: None})
    try:
        client = TestClient(app, base_url="https://testserver")
        objects[1] = {"id": 1, "name": "fabric-example", "data": {"x": 1}, "sites": []}   # never recorded
        refused = client.put("/settings/INTENT_SOURCE", json={"value": "database"})
        assert refused.status_code == 409 and "fabric-example" in refused.json()["detail"]
        assert nb.context_reads is None
        run(store.backfill(nb))
        assert client.put("/settings/INTENT_SOURCE", json={"value": "database"}).status_code == 200
        assert nb.context_reads is not None                                        # applied without a restart
        assert client.put("/settings/INTENT_SOURCE", json={"value": "netbox"}).status_code == 200
        assert nb.context_reads is None
    finally:
        app.dependency_overrides.clear()
