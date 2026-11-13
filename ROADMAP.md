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

## Ideas

- Speed and negotiation lists (`speed auto <list>`) on copper ports.
- NTP authentication.
- A public demo dataset with traffic for the read-path views.

Proposals are welcome as issues; see [CONTRIBUTING.md](CONTRIBUTING.md).
