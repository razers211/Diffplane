# Diffplane: contributor notes

Diffplane manages a leaf-spine fabric (BGP EVPN, VXLAN, M-LAG) of Huawei CloudEngine
switches on VRP V300 from one web GUI. Operators express intent; the platform turns it into
device config and deploys it safely. Read `docs/architecture.md` and `docs/concepts.md` first.

## Architecture

Write path: GUI (`gui/`) -> orchestrator API (`orchestrator/`, FastAPI, the GUI's only entry
point) -> NetBox (headless source of truth) -> Annet runs our generators (`generators/`) and
rulebook (`rulebook/`) -> gnetcli (CLI over SSH) -> switches.

Read path: the collector (`collector/`, NETCONF, read-only) -> Prometheus -> the orchestrator's
views (topology, health, control plane, capacity).

## Hard rules

- **One writer.** Only the orchestrator writes to NetBox. The GUI never calls NetBox.
- **Store intent, derive the rest.** If a value can be computed from other data, a generator
  computes it; do not add a NetBox field for it. The one exception: an imported fabric keeps the
  values its switches use where they differ from the derived ones (the overrides document,
  catalogue in `orchestrator/overrides.py`).
- **Never deploy without a diff.** Generate, diff, show the patch, explicit approval, deploy,
  verify each switch on the read path, continue. Rollouts go in pair-safe waves
  (`deploys.rollout_waves`).
- **No direct device access outside Annet/gnetcli** for config changes. The collector is
  read-only; on-demand CLI reads use fixed `display` allow-lists.
- **No secrets in the repo.** Credentials and tokens come from environment variables or the
  platform settings store.
- **No secrets in API responses.** Every secret a generator puts into config is listed in
  `SECRET_ENV` (or registered in `EXTRA`) in `orchestrator/redact.py`. Add each new one there.
- **Never manage the management plane.** No generator ACL may cover MEth, `_management_vpn_` or
  its default route, or AAA local users, except the opt-in switch-login feature (RADIUS domain
  and platform-made local accounts, under `commit trial`).
- **Every intent write path** goes through the shared freeze check (`INTENT_WRITE` in
  `orchestrator/deps.py`), so it is refused while a deploy rolls out and can be staged for a
  change window.
- **Verify, do not guess, vendor syntax.** If unsure of a VRP command or of how Annet's Huawei
  rulebook handles a block, say so and add a lab test for it instead of inventing behaviour.
  Record what was verified, on which software, in the code comment next to the form.
- **Never run `annet deploy` against anything but a lab switch** unless a person explicitly asks.

## Data model conventions (NetBox)

- One NetBox site per fabric; its internal addressing in the VRF `fabric-<site>` (an address
  namespace, not a device VPN instance). Management addresses stay in the global table.
- Device names are unique across fabrics. Roles: `spine`, `leaf`, `border-leaf`. Status:
  `active` (management address on MEth, set as primary IPv4) or `planned` (never contacted).
- Fabric ASN: one NetBox ASN on the site, also written into the fabric config context
  (`fabric.asn`), since Annet's device model only carries the site's name.
- M-LAG pair: device custom field `mlag_peer`; the peer-link is the Eth-Trunk tagged
  `peer-link`; the M-LAG ID equals the Eth-Trunk number. Server M-LAG trunks are tagged `m-lag`.
- Segments: NetBox L2VPN (VXLAN-EVPN) with custom fields `fabric` and `bd_id`, stored name
  `<site>:<name>`. Port attachments in the interface custom field `segments`
  (`[{"vni": N, "vid": X or null}]`). Annet cannot read L2VPNs, so the orchestrator publishes
  `{vni: {bd_id, name}}` in the config context `segments-<site>` whenever segments change.
- Fabric-wide settings (NTP, SNMP, gateway MAC, ...) in the config context `fabric-<site>`
  under `fabric`; routing intent and other documents are config contexts written only by the
  orchestrator.
- Intent documents (fabric settings, the segments copy, routing, overrides, DC links): the
  platform database is their source, every version kept in the table `intent_documents`
  (`orchestrator/intent_store.py`), each with who wrote it. Code reads and writes them by name
  through `orchestrator/documents.py`, passing the NetBox it works on; the platform's client hands
  those calls to the store, which records a new version first and then publishes it to NetBox.
  The audit trail lists the versions (`intent.document`, per fabric for limited accounts) and a
  rollback point records the version of each of its fabric's documents. NetBox's config contexts are the
  published copy the generators read through Annet: never read or write them any other way.
  A version NetBox did not take is an error naming `python -m orchestrator.intent_store
  republish`; the orchestrator republishes at every start, `/metrics` exports
  `fabric_intent_store_differences` and the alert `FabricIntentStoreDiffers` fires on any
  difference. The seed needs `DATABASE_URL` (it writes the fabric's settings document).
- Allocation: NetBox "next available" calls for IPs and prefixes. Never compute free addresses
  ourselves.

## Generators

One generator per concern, small and independently testable (`generators/`). Each has golden
files in `tests/golden/<fabric>/<device>.cfg`; regenerate them with
`UPDATE_GOLDEN=1 pytest tests/generators` and review the diff.

For every generator, also test the patch in both directions (add and remove):

- ordering: DFS group before M-LAG bindings; bridge domain before sub-interfaces; undo in
  reverse order;
- **one owner per line**: Annet refuses two enabled generators whose ACLs may delete the same
  line (`AclNotExclusiveError`). A shared parent line is owned by one generator; others mark it
  `%cant_delete=1` and own only their children. The test harness checks this on every golden
  device;
- ownership by kind must not come from intent itself (a deleted service must still be removed).

Custom Annet rules live in `rulebook/` (module `rulebook.texts`), each file starting with
`%inherit_from=annet.rulebook.texts.huawei`. Every rule has a patch test in `tests/rulebook/`
that runs Annet's patching with a CE6881H hardware view.

Annet runs in a pool of worker processes (`orchestrator/annet_worker.py`, at most 8): each loads
Annet, the generators and the rulebook once and runs Annet's own command functions, results handed
back as data. Annet succeeds even when a device fails, so `orchestrator/annet.py` treats a failed
result, a result for another device, "No devices found" or an ERROR log record as a failure. A
worker that times out is killed with its gnetcli server; one started before `generators/` or
`rulebook/` changed is replaced. Each run carries the platform's current settings.
`tests/orchestrator/test_annet_worker.py` runs each command with the pinned Annet: rerun it before
changing Annet's version.

## Orchestrator

- NetBox calls cost ~100-150 ms: avoid one lookup per device, run independent reads in parallel
  (`asyncio.gather`), never put a write in a `gather`. Device lists use
  `exclude=config_context`.
- Every request logs a `timing:` line and a `Server-Timing` header (`orchestrator/timing.py`).
- Database migrations are in `orchestrator/migrations/`.

## Stack and versions

Python (FastAPI, Annet 4.6.14, gnetcli_adapter 2.8.5, pinned), gnetcli v1.3.17 built with our
known-hosts patch, NetBox 4.4.10, PostgreSQL, Redis, Prometheus, Alertmanager, ClickHouse,
React + TypeScript (Vite; dependencies pinned exactly in `gui/package.json`). Everything runs in
Docker Compose (`deploy/`); `deploy/ha/` for two servers and a witness.

The GUI calls the API only through `gui/src/api.ts`, naming each route as the OpenAPI schema does
(`get<T>("/fabrics/{site}/checks", { path: { site } })`), so a route changed or removed in the API
fails the type check. After changing a route: `python -m orchestrator.openapi > gui/openapi.json`,
then `npm run api-types` in `gui/` (writes `gui/src/schema.d.ts`); `pytest` and `npm test` fail
while either copy is stale. Answers stay typed by hand (the API declares no response models).

## Tests

```sh
pytest                                  # Python: unit, golden and patch tests
cd gui && npm ci && npx tsc --noEmit -p . && npm test
```

## Working agreements

- Small commits, one concern each. Run the tests before saying a task is done.
- When a decision is not covered here or in `docs/`, ask instead of choosing silently.
