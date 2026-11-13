# Roadmap

## Available today

- Fabrics: symmetric (distributed gateways, border leaves) and centralized (a gateway pair of
  spines or border leaves); M-LAG pairs and lone leaves; OSPF underlay with optional keychain
  authentication; iBGP EVPN with spines as route reflectors.
- Intent from the GUI: segments and port attachments, Eth-Trunks, firewall and ISP services,
  routing intent (BGP peers, policies, prefix lists, filters, aggregates, static routes, OSPF
  processes) with automatic import of hand-made objects, IPv6 dual-stack, DHCP relay,
  microsegmentation (EPGs and contracts), QoS marks, port settings, edge-port protection, SNMPv3,
  syslog, NetStream, switch login over RADIUS.
- Lifecycle: new fabrics, adding and removing switches on a map, importing an existing fabric
  (with overrides for values that differ), zero-touch provisioning, software upgrades,
  DC interconnect (EVPN re-origination between two fabrics' border pairs).
- Safe change: diffs, approvals, pair-safe deploy waves, per-switch verification, drift checks,
  pre-deploy checks, change windows with staged drafts, intent rollback, config backups.
- Read path: topology with LLDP checks, traffic and capacity forecasts, health scores and a
  timeline, control-plane state, hardware and optics, anomaly detection, flows, logs,
  reachability ("why can't A reach B?"), a NOC wall view.
- Platform: roles with per-fabric limits, Active Directory and RADIUS sign-in, alerting by email
  or webhook, high availability on two servers and a witness.

## Needs verification on more hardware

Everything has been tested on a single lab switch. Help is welcome with:

- M-LAG negotiation and EVPN between real leaf pairs, forwarding across the fabric;
- two gateway spines in a centralized fabric (whether they need a BGP session with each other);
- DC interconnect traffic between two real sites;
- the V300 zero-touch provisioning boot;
- more switch models (`seed/ports.py`) and software releases;
- queueing under load and NetStream on Eth-Trunk links.

## Code redesign

In order, one step at a time, each with the full test suite passing and nothing visible changing
for users.

1. **API split by area (done).** `orchestrator/app.py` holds start-up and middleware;
   `orchestrator/deps.py` the shared dependencies; `orchestrator/routers/` the routes, in their
   original order.
2. **Intent in the platform database.** Routing, microsegmentation, QoS, DC links, overrides and
   SNMP are JSON documents kept in NetBox config contexts. Move them to versioned tables in the
   platform database and keep NetBox for what it models well (devices, cables, IPAM). Drafts,
   rollback and the audit trail then read one store. Needs a migration of every existing fabric
   and a period where both stores are compared; generators keep reading the same values.
   Every config context moves (fabric settings, segments, routing, overrides, DC links); every
   version is kept. Phases: **(a) shadow (done)**: each config-context write is also recorded in
   the table `intent_documents`, existing fabrics are copied at start, and an alert fires when
   the two stores differ; **(b) flip (done)**: the admin setting "Intent documents are read
   from" makes the database the source (allowed only while the stores agree, undone by setting it
   back); NetBox then holds the published copy, so generators and Annet are unchanged, and
   drafts work on a copy of the database's documents; **(c)** intent is written to the database
   first and published from it, and the direct NetBox reads and writes of intent are removed.
3. **Annet as a library.** Call Annet in-process instead of as a subprocess: no parsing of its
   output (it exits 0 when a device fails), no gnetcli port collisions, no start-up cost per run.
   Annet stays pinned; its internal API is not stable, so this needs a test per call.
4. **One typed API client for the GUI.** Generate the GUI's client from the orchestrator's
   OpenAPI schema instead of hand-written fetch helpers, so a changed endpoint fails the type
   check.
5. **Read-path services in Go.** The collector, the syslog receiver, the flow aggregator and the
   image server are small, I/O-bound and standalone; Go fits them (gnetcli, GoFlow2 and
   Prometheus are Go already) and builds them to small static binaries. Each one is replaced
   alone, behind the same metrics, tables and ports, and run side by side with the Python one
   before the switch. Measure the memory and CPU it saves first: if the gain is small, skip it.
   The orchestrator, the generators and the rulebook stay Python: Annet is a Python library.

## Ideas

- Speed and negotiation lists (`speed auto <list>`) on copper ports.
- NTP authentication.
- A public demo dataset with traffic for the read-path views.

Proposals are welcome as issues; see [CONTRIBUTING.md](CONTRIBUTING.md).
