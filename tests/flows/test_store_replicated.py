"""on the HA servers the flows tables are created on both replicas with replicated engines."""

from flows.store import SCHEMA, replicated


def test_every_table_and_view_is_created_on_the_cluster_with_a_replicated_engine():
    out = [replicated(s, "fabric") for s in SCHEMA]
    assert all(" ON CLUSTER fabric" in s.splitlines()[0] for s in out)
    assert "ENGINE = ReplicatedMergeTree PARTITION BY toDate(time)" in out[0]
    assert out[1].count("ENGINE = ReplicatedSummingMergeTree((bytes, packets, flows))") == 1
    assert out[2].startswith("CREATE MATERIALIZED VIEW IF NOT EXISTS flows_minute_mv ON CLUSTER fabric TO flows_minute")
    assert not any("ENGINE = MergeTree" in s or "ENGINE = SummingMergeTree" in s for s in out)


def test_an_older_raw_table_takes_the_new_retention_once():
    import asyncio

    from flows import store

    class Fake(store.ClickHouse):
        def __init__(self, ttl, cluster=None):
            self.database, self.cluster, self.sent, self.ttl = "flows", cluster, [], ttl

        async def execute(self, sql, data=None):
            self.sent.append(sql)

        async def rows(self, sql, **params):
            return [{"q": f"CREATE TABLE flows.flows_raw (...) TTL time + toIntervalDay({self.ttl}) SETTINGS x = 1"}]

    old, new, ha = Fake(7), Fake(store.RAW_DAYS), Fake(7, cluster="fabric")
    for c in (old, new, ha):
        asyncio.run(c.create())
    assert old.sent[-1] == "ALTER TABLE flows_raw MODIFY TTL time + INTERVAL 30 DAY"
    assert not any(s.startswith("ALTER") for s in new.sent)
    assert ha.sent[-1] == "ALTER TABLE flows_raw ON CLUSTER fabric MODIFY TTL time + INTERVAL 30 DAY"
