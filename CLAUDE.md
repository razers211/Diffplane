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
- Intent documents in the platform database (code redesign step 2): every config-context
  write through the live NetBox client (and the seed's) is also kept as a new version in the
  table `intent_documents`, every version kept (`orchestrator/intent_store.py`). The admin
  setting `INTENT_SOURCE` says where the platform reads intent: `netbox` (default; the
  orchestrator copies every context the database lacks at start) or `database` (allowed only
  while the stores agree; every `find` of config contexts is then answered from the database,
  NetBox holds the published copy generators read, and a write the database could not record is
  an error). Writes still go to NetBox first in both modes. `/metrics` exports
  `fabric_intent_store_differences` and the alert `FabricIntentStoreDiffers` fires on any
  difference; `python -m orchestrator.intent_store check|backfill|republish` (republish: NetBox
  made equal to the database, only while the database is the source). Code keeps reading and
  writing `extras/config-contexts` through the NetBox client, by name only.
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

`annet gen/diff/patch` exit 0 even when a device fails; `orchestrator/annet.py` treats any
unlabelled section, "No devices found" or an ERROR log line as a failure.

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

## Tests

```sh
pytest                                  # Python: unit, golden and patch tests
cd gui && npm ci && npx tsc --noEmit -p . && npx vitest run
```

## Working agreements

- Small commits, one concern each. Run the tests before saying a task is done.
- When a decision is not covered here or in `docs/`, ask instead of choosing silently.
