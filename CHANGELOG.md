# Changelog

Each release's images are on ghcr.io (`diffplane-orchestrator`, `diffplane-ztp`), built for
amd64 and arm64 and signed; `deploy/compose.yaml` pulls the release it names.

## v0.3.0 (2026-12-16)

- **Arista EOS:** a fabric is Huawei or Arista. Arista fabrics (symmetric) get the same platform:
  underlay, MLAG pairs, the EVPN overlay, segments and anycast gateways, firewall and ISP services,
  routing intent with its auto-import and route view, IPv6, DHCP relay, DC links (multi-domain
  EVPN gateway), QoS, port settings and protection, sFlow (also in-band), syslog, NTP, SNMP v2c
  and v3, OSPF authentication, switch login over RADIUS with local accounts and command
  authorization, software upgrades, import of an existing fabric, switch detection, zero-touch
  provisioning and microsegmentation (as an EOS traffic policy). The collector reads Arista
  switches over gNMI, trusting only each switch's pinned certificate key. Checked on vEOS-lab;
  real Arista hardware is unverified. Centralized routing is not planned for Arista.
- **Services:** several services on one port, each in its own VLAN; joining another service's VPN
  instance, also from another switch; one switch alone or both switches of an M-LAG pair; iBGP
  firewalls and per-session filters set in Routing; allow-as-loop for routes back through a
  firewall. A service on an M-LAG pair uses each switch's own address.
- **Routing:** prefix lists and route-policies shared fabric-wide; each switch of a pair may have
  routing of its own; a routed segment may take the operator's own network.
- **Ports:** a server trunk's member ports have their own name, on/off and copper speed; an M-LAG
  trunk's ports may differ between its two switches.
- **Read path:** Overview › IPAM (each segment's hosts, read every 5 minutes); flows from outside
  with time, server and port; raw flow records kept 30 days, with 7 d and 30 d windows; in-band
  NetStream sources; switch logs in plain words.
- **Speed:** saves, diffs and deploys faster (shared reads, Annet in reusable workers, one patch run
  for many switches); deploy waves take half the fabric; verification reads the collector every
  second. A switch refusing a counters poll stays polled.
- **HA:** active-only services are started by the agent alone after a crash or reboot; NetBox
  starts after a hard kill.
- **Demo:** `scripts/demo.sh` shows the example fabric live: made-up traffic, state, flows, logs
  and hosts, with a flapping port, a traffic spike and a weak optic.
- **Security:** busybox 1.37.0 and OpenSSL 3.5.10 in the images; the test directory's admin
  password comes from `deploy/.env`.

## v0.2.1 (2026-11-25)

Security fixes found by code scanning:
- `/health` (no login needed) no longer returns NetBox's error text; the details go to the log.
- Masking switch cipher text in API answers runs in one pass (the old pattern could be made
  very slow by a crafted line).
- `deploy/.env` and the collector's login file are created readable by their owner only,
  instead of being restricted just after they are written.
- Port names are matched with a bounded pattern.

## v0.2.0 (2026-11-25)

- **Command line:** `diffplane` (`client/diffplane.py`, `pip install ./client`), one file with
  only Python's standard library: fabrics, switches, drift, diffs, and preparing, approving
  (now or in a change window) and following deploys. `diff` and `drift --check` exit 1 when a
  switch differs from intent, for CI. HTTPS only; the password never on the command line.
  See [docs/cli.md](docs/cli.md).
- **Intent in git:** `GET /fabrics/<site>/intent` exports a fabric's intent as YAML;
  `diffplane intent import` shows the changes a file would make and `--apply` makes them through
  the orchestrator's own checks, stopping at the first refusal. Switches still change only
  through review, approval and deploy. A file is untrusted input (safe YAML, no aliases, strict
  types, the fabric it names); microsegmentation, QoS, port protection, port settings, SNMPv3
  readers, DC links and import overrides stay set from the GUI.
- **Typed API:** the main routes (fabrics, switches, segments, services, diff and deploy jobs,
  drift, the signed-in account) declare their answers; the GUI's types for them are generated
  from the schema.
- **Fix:** a fabric rollback to a point with neither a routed segment nor its firewall service
  stopped at deleting the service; the segment now leaves its firewall first.
- README: the demo's first run takes about 18 minutes.

## v0.1.4 (2026-11-24)

- Import report: one card per switch with its patch, what it keeps as found and what is not
  managed; [docs/onboarding.md](docs/onboarding.md): import, a week diff-only, then deploys.
- Compose pulls the signed release images from ghcr.io (`DIFFPLANE_VERSION`); `--build` builds
  them from the checkout. Images run only their own code: the checkout's mounts moved to
  `compose.dev.yaml`, and `scripts/demo.sh` pulls the release images.

## v0.1.3 (2026-11-24)

- Release images are scanned before they are pushed, with an SBOM and build provenance
  attached, and signed with cosign.

## v0.1.2 (2026-11-24)

- Orchestrator image: krb5-libs 1.22.3 and golang.org/x/net v0.62.0 (fixed HIGH CVEs).
- CI: Dependabot waits 7 days before proposing a new version.

## v0.1.1 (2026-11-24)

- Ready-built images for amd64 and arm64 on ghcr.io, built on a version tag.
- Network › Ports shows every switch, spines and border leaves included; services offer a
  centralized fabric's gateway pair; DC links pick the border's M-LAG peer with it.
- A demo GIF in the README.

## v0.1.0 (2026-11-22)

- First public release, with the one-command demo (`scripts/demo.sh`).
