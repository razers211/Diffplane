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
- Automation: typed answers on the main API routes, a `diffplane` command-line client for CI,
  and a fabric's intent exported as a YAML file to keep in git and imported back as checked
  intent changes ([Command line](docs/cli.md)).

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
2. **Intent in the platform database (done).** Fabric settings, segments, routing, overrides
   and DC links were JSON documents kept only in NetBox config contexts. The platform database
   is now their source, every version kept (`intent_documents`); a write is recorded there
   first, then published to NetBox, whose contexts are the copy the generators read. An install
   from before is adopted at its first start. Code names documents (`orchestrator/documents.py`);
   the audit trail lists each version with its author, and a rollback point records the versions
   it was taken at.
3. **Annet as a library (done).** A pool of worker processes loads Annet once and calls its
   command functions, results handed back as data instead of parsed from its output; a stuck
   run is killed with its gnetcli server. Annet stays pinned; a test runs each command with it.
4. **One typed API client for the GUI (done).** Every call names its route as the orchestrator's
   OpenAPI schema does, with types generated from it (openapi-typescript), so a changed or removed
   endpoint, or a method it does not take, fails the type check. The main routes' answers (fabrics,
   switches, segments, services, diff and deploy jobs, drift, the signed-in account) have response
   models (`orchestrator/answers.py`), so their GUI types are generated too; the rest are typed by
   hand, a model added when a route's answer is worth a contract.
5. **Read-path services in Go.** The collector, the syslog receiver, the flow aggregator and the
   image server are small, I/O-bound and standalone; Go fits them (gnetcli, GoFlow2 and
   Prometheus are Go already) and builds them to small static binaries. Each one is replaced
   alone, behind the same metrics, tables and ports, and run side by side with the Python one
   before the switch. Measure the memory and CPU it saves first: if the gain is small, skip it.
   The orchestrator, the generators and the rulebook stay Python: Annet is a Python library.

   **Measured (2026-11-13, not done for now).** Five minutes of `docker stats` every 10 s on a
   test install, the collector polling one switch (counters every 5 s, state, control plane and
   hardware every 25-50 s), no syslog or flow traffic:

   | Service | CPU avg (max) | Memory avg | Process RSS |
   |---|---|---|---|
   | collector | 1.4 % (4.4 %) | 40 MiB | 60 MiB |
   | syslog | 0.04 % (0.7 %) | 45 MiB | 57 MiB |
   | flows (Python, beside GoFlow2's 15 MiB) | 0.7 % (5.3 %) | 53 MiB | 61 MiB |
   | sftpd | 0 % | 24 MiB | 41 MiB |

   About 160 MiB and 2 % of one core in all; a Go version might save some 100 MiB, so it is not
   worth a rewrite now. Measure again before deciding when it matters: the collector polling a
   real fabric (its cost grows with each switch), the flow aggregator and syslog receiver under
   real traffic.

## Second vendor: Arista EOS

Chosen after the [design note](docs/design/second-vendor.md): Arista EOS first, the first-version
scope listed there, a fabric is one vendor. Steps, in order, each with the full test suite passing
and every Huawei golden unchanged:

1. **Interface names per vendor.** NetBox keeps each switch's own interface names (EOS:
   `Loopback0`, `Port-Channel<n>`, `Ethernet<n>`, `Management1`, `Vxlan1`, `Vlan<n>`). One
   module (`generators/naming.py`) builds and parses them per vendor, and the generators, the
   seed, the fabric builder and the orchestrator ask it instead of writing VRP names.
2. **Vendor per fabric.** A fabric setting (`huawei` by default), the switch models offered
   limited to it, a port layout for vEOS-lab; Annet takes a model named `Arista ...` as EOS.
   *Built:* `fabric.vendor` in the fabric YAML and New fabric (absent means Huawei), the
   manufacturer of each model's NetBox device type follows it (Annet's breed comes from it), a
   fabric refuses another vendor's models, and vEOS-lab's ports assumed `Ethernet1-8` until read.
3. **Arista generators and goldens** for the first-version scope: underlay, EVPN with spines as
   route reflectors, MLAG pairs with a shared VTEP, segments (VLAN-to-VNI) on ports and
   port-channels, anycast gateways in one VRF per routed segment, NTP, SNMP, syslog.
   The routing design is the Huawei one: OSPF area 0 on the fabric links with BFD, iBGP EVPN
   in the one fabric ASN, spines as route reflectors (no per-switch ASN, no eBGP underlay). An
   MLAG pair also peers in OSPF over a VLAN on its peer-link (the fabric's bypass VLAN) and
   shares its VTEP on Loopback1.
   *Underlay built:* `hostname`, the loopbacks, the routed uplinks (`no switchport`, MTU 9216,
   the /30), `ip routing` and OSPF (`router ospf 1` with the router ID only, `ip ospf area`,
   point-to-point and BFD per link), goldens in `example-eos`. On a vEOS-lab 4.33 fabric of two
   spines and three pairs, Annet's patches were committed in EOS config sessions, every diff
   was empty afterwards and OSPF and BFD came up on every uplink. EOS adds `max-lsa 12000` to
   the process by itself (not owned), and `ip routing` is owned exactly, never the management
   VRF's.
   *MLAG built:* the bypass VLAN is the pair's peer VLAN (`trunk group mlag-peer`, out of
   spanning tree), its SVI holds the pair's /30 and OSPF link (`no autostate`, MTU 9216), the
   peer-link is a trunk Port-Channel in that trunk group with LACP members, server MLAG
   Port-Channels carry `mlag <n>`, and `mlag configuration` names the SVI, the peer's address
   and the peer-link. On the vEOS-lab fabric all three pairs went Active with empty diffs and
   OSPF between the peers. The lab's virtual links must carry more than 9216 bytes: at 9000 the
   MLAG agents never finished connecting (full-size TCP segments were dropped).
   *EVPN overlay built:* `router bgp <fabric ASN>` with the router ID, `no bgp default
   ipv4-unicast`, iBGP to the fabric peers' Loopback0 (`update-source Loopback0`, `send-community
   extended`, spines' leaves as `route-reflector-client`), activated in `address-family evpn`;
   only peers in the loopback pool are owned. A VTEP's `interface Vxlan1` takes the shared VTEP
   loopback on UDP 4789. On the vEOS-lab fabric every EVPN session came up (six per spine) with
   empty diffs. `Vxlan1` stays down until a VLAN is mapped to a VNI.
   *Segments built:* EOS is VLAN-based, so on an Arista fabric a segment's bridge-domain ID is
   its VLAN on every switch (1-4094, refused otherwise), and a port carries it tagged with that
   VLAN or untagged, never another tag. A VTEP gets `vlan <bd>` with the segment's name,
   `vxlan vlan <bd> vni <vni>` on `Vxlan1`, and in BGP `vlan <bd>` with `rd auto`, `route-target
   both <ASN>:<VNI>` and `redistribute learned`; a port or server Port-Channel carrying segments is
   a trunk allowing their VLANs (written as EOS does, `500-502`), the untagged one as native VLAN.
   Every VLAN but the MLAG peer VLAN and the switchport lines of every server port are owned.
   On the vEOS-lab fabric the diffs were empty, `Vxlan1` came up and the two pairs sharing a
   segment flood it to each other's VTEP. Two hosts, each dual-homed by LACP to an MLAG pair's
   server Port-Channel in one segment, ping each other, and each pair learns the other's host by
   EVPN behind the other pair's shared VTEP.
   *Gateways built (symmetric fabrics):* a routed segment gets `vrf instance <name>-<bd>` and
   `ip routing vrf` where it has a gateway or a VRF (a border leaf has every routed segment's VRF,
   with no VLAN), its L3 VNI on `Vxlan1` (`vxlan vrf <vrf> vni <L3 VNI>`), and in BGP `vrf <vrf>`
   with `rd <Loopback0>:<bd>`, `route-target import evpn` of its own and its peered segments' L3
   route targets, `route-target export evpn` of its own and `redistribute connected`; the
   leaf where it is attached gets `interface Vlan<bd>` with `vrf` and `ip address virtual
   <gateway>/<len>`, and the fabric's gateway MAC as `ip virtual-router mac-address` (stored with
   colons). An MLAG pair's `Vxlan1` adds `vxlan virtual-router encapsulation mac-address
   mlag-system-id`, so both switches advertise the pair's system MAC as router MAC. EOS refuses
   a gateway MAC in the VRRP range (`0000-5e00-01xx`, `-02xx`), so Arista fabrics refuse one too.
   Only VRFs shaped `<name>-<bd>` are owned, so the management VRF is never touched, and every
   VLAN interface but the MLAG peer VLAN's. Firewall services, IPv6 and DHCP relay came later
   (below); Arista fabrics are symmetric only: routing in a centralized fabric is refused, and not planned. On the vEOS-lab
   fabric two routed, peered segments with a host each, on two different pairs, ping each other
   through both anycast gateways over the L3 VNI; unrouting one segment removed its VRF, SVI,
   L3 VNI and BGP VRF, and every diff was empty after each step.
   *NTP, SNMP and syslog built:* EOS has no fixed name for the management VRF, so an Arista fabric
   names it (`fabric.management_vrf`, `MGMT` by default; a segment VRF's shape `<name>-<digits>`
   is refused). All three only name it as their path: `ntp server vrf <vrf> <server>` (in
   `ntp_vpn_instance` when set), `snmp-server location`, `contact`, the read-only community from
   SNMP_COMMUNITY (`snmp-server community <c> ro`, stored as typed and masked in every answer) and
   `snmp-server vrf <vrf>`, and the platform's loghost `logging vrf <vrf> host <host> [<port>]` with
   `logging trap warnings`. EOS has one level for every loghost, so while the platform's syslog is
   on, a hand-made loghost also gets warnings and worse only. The management port is the VRF's only
   interface, so no source line is written. SNMPv3 readers and trap targets came later (below).
   On the vEOS-lab fabric every diff was empty after each step; a v2c GET of `sysName`
   answered in the management VRF (a wrong community got no answer); warnings reached a loghost
   and a notice did not; turning syslog off removed both lines. NTP was checked as config only
   (placeholder servers).
4. **Our rules on Annet's Arista rulebook**, each with a patch test (undo forms, order).
   *Built:* every undo and change form Annet's Arista rulebook writes for our generators was typed
   in an EOS config session on vEOS-lab 4.33 and read back with `show session-config diffs` (then
   aborted). All but two removed exactly their line: `no ip ospf neighbor bfd` is stored as BFD
   forced off on the link, and `no logging trap <level>` as syslog to hosts off (every loghost,
   hand-made ones too). `rulebook/texts/arista.rul` sends `default ...` for both, which removes the
   line. EOS checks a session as a whole at commit, so order matters less than on VRP: Annet's
   order (VLANs and VRFs, then interfaces, routing, BGP, MLAG) is kept. Patch tests in
   `tests/rulebook/test_arista.py` cover a leaf built from nothing, a fabric link removed, a segment
   unrouted, segments removed, everyday changes (trunk VLANs, gateway address, VNI, description,
   MLAG peer), NTP, SNMP and syslog off, and an MLAG pair dissolved.
5. **Deploys:** EOS config sessions; verification as today (empty diff, a fresh poll, links up).
   *Built:* Annet's EOS deploy (`configure session`, `commit`,
   `write memory`) on approval as for Huawei, verified the same way since step 6; the
   `write memory` is its save. On the vEOS-lab fabric a deploy from the
   platform rolled out in pair-safe waves and verified every switch (its links then read over SSH,
   before the collector); each had saved its config (running equal to startup) and no
   configuration session was left open.
6. **Collector over gNMI/OpenConfig** for interface state, counters and LLDP.
   *Built:* gNMI is turned on by hand on each switch, like SSH: a self-signed certificate and an
   SSL profile, `management api gnmi` / `transport grpc default` with that profile in the
   management VRF (operations guide). The platform never writes these lines. The certificate is
   pinned with the host keys (port 6030 next to 22) by its key. The approver compares its serial
   and modulus with `show management security ssl certificate <name>`. The collector then trusts a
   certificate only if it carries that key, so a switch presenting another key is refused before
   the login is sent, while one re-issued on the same key (30000 days at setup;
   `FabricGnmiCertificateExpiring` 30 days before expiry) needs no new pin. It reads
   with gNMI Get alone: `interfaces/interface/state` (status, counters, ifindex) every 5 s, port
   speeds and LLDP neighbours every 25 s, into the same metrics as NETCONF. So topology, traffic,
   health, the pre-deploy port-layout check and deploy verification work as for Huawei. On
   vEOS-lab the three reads took 0.24 s, 0.2 s and 0.1 s.
   The control plane is read every 25 s: BGP peers per family from OpenConfig; OSPF neighbours,
   MLAG, VTEPs, route counts per VRF and MAC counts from show commands through gNMI's `cli` origin
   (their JSON; Get only, from a fixed list in `collector/gnmi.py`), 0.8-1.4 s per switch. Hardware:
   model and release (`show version`), CPU and memory (OpenConfig `system`). Not read from Arista:
   fans, power, temperatures and optics (vEOS has none, so their forms could not be seen); the
   Hardware tab lists them as not read.
7. **EVE-NG lab** (2 spines, 2 MLAG pairs, 2 hosts on vEOS-lab): each form checked on the console,
   then deploys and removals with an empty diff, and traffic between the pairs.
   *Done* on vEOS-lab 4.33 (2 spines, 3 MLAG pairs, a host dual-homed by LACP on each of two
   pairs, one segment each, both routed and peered): every change went through the API, a deploy
   job, its approval and the collector-based verification, and each switch it touched was
   verified with an empty diff. Peering removed then restored (the hosts' pings fail, then pass
   20/20), syslog off then on (`default logging trap`, back to EOS's own level), a segment
   detached from a pair's last port (its VLAN, gateway, VRF and VNIs gone from that pair) then
   attached again, a routed segment unrouted (its VRF, gateway, L3 VNI and the peer's import
   removed) then routed again with its subnet. Not tried on a switch: a fabric link or a whole
   switch removed (console-checked only), and spanning tree on a dissolved MLAG pair.

Steps 1-7 are done: the EOS forms the generators write are the ones seen on vEOS-lab.

**Arista parity.** Every feature a Huawei fabric has is to be built for Arista, each the same way
(EOS forms read on vEOS-lab, a generator with patch tests, a lab deploy and removal with an empty
diff). Until then the API refuses the feature on an Arista fabric. Order, day-to-day first:
single trunks and port settings; firewall and ISP services, routing intent and the route view;
IPv6 segments; DHCP relay; SNMPv3; OSPF authentication; port protection; path trace and
reachability; QoS; flow export as sFlow (GoFlow2 already decodes it); switch login over RADIUS
(EOS has no login domains: local accounts first, then RADIUS, under a self-reverting commit timer); software
upgrades; DC links; import of an existing fabric; switch detection; ZTP; microsegmentation (as an
EOS traffic policy: vEOS-lab has no segment security). Fans, power, temperatures and optics
need a hardware Arista switch.

Done so far: single trunks (a Port-Channel of one switch, `channel-group <n> mode active` on its
members; `no interface Port-Channel<n>` takes the members' line with it) and port settings (name,
on/off, and a fixed speed on copper ports, written as EOS stores it: `10full`, `100full`, `forced
1000full`, `forced 10000full`). Both deployed and removed on vEOS-lab with an empty diff; a port
turned off stopped the test hosts' traffic and turning it on brought it back. The frame size stays
refused on Arista: vEOS-lab has no `l2 mtu`.

Firewall and ISP services are done too: the service's VLAN, its interface in its own VRF (on an
MLAG pair each switch's own address and the shared one as virtual router), and for a firewall the
two inter-VRF routes (`ip route vrf <service> <subnet> egress-vrf <segment> <gateway>` and the
segment's default via the firewall) and the eBGP session in the service's VRF. The platform owns
service VRFs by exact name, so the management VRF is never touched. On vEOS-lab a stand-in firewall
(a second switch's VRF over the MLAG peer-link) brought the session up, took the segment's subnet
and sent a default route that reached the leaves over EVPN; removing the services left nothing
behind. EOS leaks a subnet only through a next hop, never the switch's own gateway address, so on
Arista a firewall may not sit on a switch holding its segment's gateway (a border leaf never does).
Segment VRFs now carry a router ID: EOS kept BGP off in a border leaf's segment VRFs without one.

A service's IPv6 came later: its VLAN interface takes `ipv6 address` (on an MLAG pair each switch's
own, and the shared one as `ipv6 virtual-router address`), the service's VRF gets `ipv6
unicast-routing vrf`, and a dual-stack segment behind a dual-stack firewall gets the two IPv6
inter-VRF routes (`ipv6 route vrf <service> <subnet> egress-vrf <segment> <gateway>` and `::/0` the
other way) and an IPv6 session with the firewall in the service VRF's `address-family ipv6`, both
VRFs redistributing their statics there. EOS keeps a BGP peer when its VRF's IPv6 family is removed
(VRP drops it with the family), so taking a firewall's IPv6 away, or changing its IPv6 next hop,
retires the old session like a deleted firewall's. On vEOS-lab web, the firewall FW and the ISP pair
service were made dual-stack on the border pair and verified, then turned off with nothing left.

Routing intent is done on Arista too: prefix lists, AS-path and community lists, route-maps, static
routes, BGP peers (global or in a VRF) with their route-maps and prefix lists, aggregates, OSPF
processes in a VRF, and the firewall session's filters and `allowas-in`. Auto-import reads them back
from an EOS running config (hand-made objects adopted, other forms reported), and the route view reads
routing tables, BGP peers and tables, and a peer's simulation over the switch's pinned gNMI (`show`
commands' JSON, only those the platform builds). On vEOS-lab all of it was deployed on a border, read
back by the import with an empty diff, and removed with nothing left. EOS stores `no neighbor <ip>
activate` and `no neighbor <ip> allowas-in` as explicit negations, so the platform removes them with
`default`. IPv6 routing objects came later: an IPv6 prefix list is EOS's `ipv6 prefix-list <n>`
block with its `seq` lines, a route-map matches it with `match ipv6 address prefix-list`, static routes
are `ipv6 route`, a peer is enabled in `address-family ipv6`, and peer addresses are written in lower
case as EOS stores them. Global IPv6 routing also writes `ipv6 unicast-routing`, which is never
removed (it may be hand-made). The importer reads all of it back. On LEAF-1 a list, a route-map, a
static route, a peer and an aggregate were deployed and verified, then removed with nothing left but
`ipv6 unicast-routing`. Two things stay refused because EOS has nothing like them: an aggregate's
suppress-policy (only `summary-only`, or a `match-map` choosing the routes that build it) and an OSPF
area with no network in it (`area <id>` alone is incomplete on EOS).

IPv6 segments are done: a dual-stack segment's VLAN interface takes `ipv6 address virtual` (its
/64's ::1, the anycast gateway beside the IPv4 one), its VRF `ipv6 unicast-routing` and an IPv6
family redistributing connected routes; the segment's EVPN route targets carry both families. EOS
sends router advertisements by default: SLAAC needs nothing, DHCPv6 sets the managed and other
flags, "none" disables them. On vEOS-lab the /64s of two peered segments reached every leaf and
border over EVPN; changing the hosts mode and turning IPv6 off left nothing behind. Still refused
on Arista: a service's IPv6.

DHCP relay is done, DHCPv6 relay with it: each gateway switch's relay loopback (`Loopback<n>` in
the segment's VRF, its /32 and /128), `ip helper-address <server> source-interface Loopback<n>`
and `ipv6 dhcp relay destination <server> local-interface Loopback<n>` on the segment's VLAN
interface, Option 82 on (`ip dhcp relay information option`), and a firewall's return routes to the
loopbacks for a server behind it. A server in a peered segment is reached through the imported
routes, so the platform never names its VRF. EOS has no link-selection or server-id-override
setting; whether it adds those sub-options by itself is unverified (no DHCP client in the lab).

The two switches of an Arista MLAG pair share one VTEP, so a route only one of them has (a firewall
on one switch, each switch's relay loopback) was lost when traffic landed on the other. Each VRF a
pair has on both switches now gets a peering VLAN over the peer-link (fabric-wide, counting down
from 4092, kept while a pair has the VRF; no segment or service may take it) with iBGP between the
two switches, using the pair's bypass /30 in every VRF. EOS refuses `no vlan <n>` while the VLAN is
in the peer-link's trunk group, so a removed peering VLAN leaves it first. On vEOS-lab every leaf's
relay loopback then reached a stand-in server behind the firewall (only one leaf did before), and
unrouting a segment removed its peering with nothing left. IPv6 is not carried over the peering
yet, so a DHCPv6 reply to a pair's other switch is still unverified.

SNMPv3 is done, as on Huawei: the generator owns the readers' group (`snmp-server group FABRIC-RO
v3 priv`, EOS's default read view), each reader's user without passwords and the trap targets sent
as a reader (`snmp-server host <address> vrf <management VRF> version 3 priv <reader>`), and the
password job types each reader's line with both passwords (EOS takes them on one line), then `write
memory`, and checks the reader in `show snmp user` over gNMI. EOS stores a user with a localized
key, so the platform compares users by name and group and removes one with `no snmp-server user
<u> <group> v3`. On vEOS-lab a switch polled the others over SNMPv3 (SHA-256, AES-256) after the
job, a password the switch no longer had was refused, v3 alone kept answering with v2c off, and
removing the reader left nothing behind. No password appeared in the job, its log or the
orchestrator's log.

OSPF authentication is done, with Huawei's intent and three-step key roll. EOS has no keychain for
OSPFv2: every fabric link and the MLAG peer SVI (OSPF runs there too) carry `ip ospf authentication
message-digest` and one `ip ospf message-digest-key <id> sha256` per key. Keys are 16 characters
at most on EOS (the platform makes 16 random letters and digits), stored encrypted, so they
compare by key ID, and a retired key goes with `no ip ospf message-digest-key <id>`. EOS sends
with its highest key ID and matches the ID in each packet it receives, so a key added on one end
first keeps the adjacency up; the roll's middle step deploys nothing on Arista, and its checks
read each switch's key ID from `show ip ospf interface`. On vEOS-lab, turning it on, a whole roll
(no adjacency dropped) and turning it off were each deployed and verified, every adjacency FULL
afterwards, nothing left after the removal and no key in any log. Turning it on or off still needs
a fabric with no link up; the lab was switched past that check by a script, which an operator
cannot do.

Port protection is done, Off and On only, without storm limits: vEOS-lab has no storm control
(the owner chose to leave it out rather than write lines no switch here can check), and EOS has
no log-only BPDU guard or loop protection, so Watch is refused on Arista. The Server template is
`spanning-tree portfast` and `spanning-tree bpduguard enable` on the port or Port-Channel, both
templates get loop protection: on by default on every interface, it acts once `monitor
loop-protection` has `no shutdown` and the protected ports' segment VLANs (EOS leaves the MLAG
peer-link and channel members out), so unprotected server ports get `no loop-protection`. A shut
port reopens after 45 s (`errdisable recovery cause bpduguard`, `errdisable recovery interval 45`,
loop protection's `disabled-time 45`); EOS removes the mode cleanly only with `default monitor
loop-protection`. The collector reads shut ports from `show interfaces status errdisabled`. On
vEOS-lab, a host switch sending standard BPDUs into a protected MLAG Port-Channel shut it on the
leaf (cause `bpduguard`), the page showed it, the port reopened 48 s later, and with the host back
to normal both leaves had the Port-Channel up again; turning protection off left nothing behind.
A real loop was not provoked, so the trip of loop protection (cause `loopprotectguard`) is unseen.

Path trace and reachability are done for IPv4. The trace reads each switch's `show ip arp vrf
all`, `show ipv6 neighbors vrf all`, `show mac address-table` and `show vxlan address-table` (JSON
over gNMI; a segment's VLAN is its bridge-domain ID, a MAC on `Vxlan1` is remote and its VTEP comes
from the VXLAN table, the management VRF and the MLAG peer's addresses are left out), and
reachability checks each route against `show ip route vrf all`. On vEOS-lab, hosts in two segments
of two MLAG pairs were traced over the L3 VNI from leaf to leaf and every check passed both ways;
a switch's gateway as an end works too. EOS's IPv6 routing table is not read yet (an IPv6 route on
Arista is reported as not known), and IPv6 neighbour entries are unseen (no IPv6 host in the lab).

QoS is done, with one unverified part. The queue plan is one `qos profile QOS-FABRIC` applied by
`service-profile` on every Ethernet: queues 0-4 round-robin (`no priority`, `bandwidth percent`),
5-7 strict as EOS's default. EOS's default DSCP map puts CS1 and AF1x in traffic class 0 and best
effort in 1, so the weights of queues 0 and 1 are swapped against Huawei's (5 % scavenger, 30 % best
effort). Layer-2 ports and every Port-Channel trust DSCP; a port or Port-Channel mark is a
policy-map whose `class class-default` sets the DSCP, applied with `service-policy type qos input`.
Class-maps and policy-maps go before the interfaces that use them and are removed after them, as is
the profile. On vEOS-lab the plan and a port mark were deployed on all eight switches and verified,
traffic kept flowing, and turning QoS off left nothing behind. Segment marks are unverified:
vEOS-lab cannot match anything in a class-map, so a marked segment is written as Arista documents it
(a class-map per segment VLAN, `match vlan <vlan> 0xfff`, in a policy `QOS-SEGMENTS` on each port
that carries it) without being tried, and a deploy with one fails on vEOS-lab. Some Arista
platforms also need `system profile qos` for VLAN matching; the platform does not set it.

Flow export is done, as sFlow. The Fabric page's flow export setting (NetStream on Huawei) gives an
Arista fabric `sflow sample 1024`, `sflow vrf <management VRF> destination <collector> <port>` and
`source-interface Management1`, `sflow interface disable default` and `sflow run`, and `sflow enable`
on the edge ports and Port-Channels only (uplinks would only show VXLAN outer headers). Removal sends
`default sflow enable` on a port: `no` is stored as sampling forced off. The flows service's GoFlow2
listens with `flow://`, which tells NetFlow v9 from sFlow v5 per datagram, so one port serves both
vendors. On vEOS-lab, pings between the two hosts were sampled on the MLAG Port-Channels, stored as
ICMP from segment db to segment web scaled by the rate, and shown by the flows API; turning it off
left nothing behind. vEOS-lab samples few packets (none at all on some switches), so sampling under
load is unverified.

In-band sources came later: a chosen switch sends its samples through a VRF it already has (a routed
segment's or a service's) instead of the management VRF, from its own `Loopback1023` with a /32 from
the fabric's source pool, announced in that VRF like its other connected routes. Unlike Huawei, the
platform does not create the VRF on a switch that lacks it: such a switch is refused with the reason.
On vEOS-lab one leaf sent through a segment's VRF, its source /32 reached the border pair over EVPN,
and turning it off left nothing behind.

Switch login over RADIUS is done. EOS has no login domains, so an Arista fabric gets
`radius-server host <server> vrf <management VRF> key <key>` per server, `ip radius vrf <management VRF>
source-interface Management1` and `aaa authentication login default local group radius`, with
authorization exec the same and accounting exec `start-stop group radius`. Local comes first because
with `group radius local` EOS uses its local accounts only when no server answers: a server's reject
is final, so the platform's own accounts would be locked out (seen on vEOS-lab). A name the switch has
locally is checked locally and never sent to RADIUS; others go to the servers, and the privilege comes
from `Cisco-AVPair = "shell:priv-lvl=<n>"`, else 1. EOS stores the key as `key 7 <cipher>`, a new
cipher at every write, so a server is compared by address and VRF (rulebook) and type 7 cipher text
is masked everywhere the API answers. The deploy has no `commit trial` on EOS: the patch goes into a
configuration session committed with `commit timer`, the platform logs in again over SSH and gNMI,
then confirms with `configure session <name> commit`, or rolls it back with `... abort`. EOS refuses a
committed session's name again ("already completed"), so each trial has its own. vEOS-lab sends no
Message-Authenticator: FreeRADIUS 3.2 drops its requests unless the client is allowed without one.
Turned on and off on every lab switch, each verified with an empty diff: a RADIUS user logged in at
privilege 15 or 1 by its attribute, a wrong password was refused, the platform's account was unaffected,
and an aborted timed commit left nothing behind.

Local accounts made from the GUI are done for Arista too, and with them **command authorization**.
On vEOS-lab, with no enable password, any session at privilege 1 typed `enable` and reached config,
so a RADIUS user with no privilege attribute was not limited to looking. Whenever switch login or a
local account is on, the platform now writes `aaa authorization commands all default local`, and
`aaa authorization exec default local` (`local group radius` with switch login), so each person's role
decides. A "Look" account is `username <n> role network-operator secret 0 <password>`; a "Change
config" one adds `privilege 15 role network-admin`. EOS stores the password as `secret sha512 <hash>`,
a new hash at every write, so an account is compared by name and rights; Annet's own rule removes it
with `no username <n>`. A RADIUS user needs `Arista-AVPair = "shell:roles=network-admin"` to change
config, or `shell:roles=network-operator` to look; with no role, every command is refused ("Unknown
role"). A hand-made local account without a role would fall back to network-operator, so turning
either on is refused while a switch has one, naming it. On every lab switch (each deploy under the
timed commit, verified with an empty diff): a Change config account configured; a Look account
typed `enable` but was refused `configure`; a RADIUS user with the network-admin role configured; one
with no role could run nothing; turning everything off left no line behind. A level change retypes
the account's privilege and role in place (Annet's rule); that form was not tried on a switch.

Software upgrades are done. An EOS image (`.swi`) is uploaded like Huawei's; its release comes from
the image's own `version` file (`SWI_VERSION`), and the store keeps its SHA-512 next to the SHA-256
because EOS verifies only SHA-512 and MD5. EOS has no patches. The switch downloads the image with
`copy sftp:<one-time login>@<server>:<port>/<file> vrf <management VRF> flash:<file>` (the password
answered to its question, never on the command line), `verify /sha512` must give the store's digest,
then `boot system`, `write memory` and `reload now`, one switch at a time with the MLAG peer healthy,
verified as Huawei's. EOS pins SSH host keys for port 22 only (`known-hosts` in the management VRF),
and an unknown server is trusted silently, so on Arista the image's digest is what is trusted: a fake
server could catch the one-time password, never get a wrong image booted. An interrupted `copy` left a
truncated file under the destination name on vEOS-lab, so a file of the wrong size is deleted and
fetched again. Nothing else is deleted from an Arista switch's flash (EOS does not say which file it
booted from): with too little space the job refuses. `copy` prints nothing until done, so each switch
command waits for output as long as its own timeout. On vEOS-lab a switch was moved to the same
release under a test name (601 MB downloaded through the management VRF, digest matched, rebooted,
verified with an empty diff, the collector and links) and back with the copy already on flash (only
its digest checked).

DC links are done. An Arista border pair is an EOS multi-domain EVPN gateway: each DCI uplink is a
routed port (`no switchport`, its /30 or /31, MTU 9216) with eBGP IPv4 to its neighbour, advertising
the switch's Loopback0 and the pair's VTEP (`network <address>/32`); the other DC's borders are
multihop eBGP EVPN peers from Loopback0 in the remote domain (`neighbor <address> domain remote`), so
EOS re-originates MAC and MAC/IP routes between the domains itself, with no split group or
re-origination lines. A stretched segment's VLAN on the border takes `rd evpn domain all
<Loopback0>:<VLAN>` and the other side's route target with `route-target import export evpn domain
remote`. EOS maps a VLAN to one VNI only, so towards an Arista side the DCI VNI is that side's own
segment VNI rather than one the platform picks: the other fabric must not use it already, and two
Arista sides need the same segment VNI. EOS stores `ebgp-multihop 255`, its default, as bare
`ebgp-multihop`. On vEOS-lab, against a modelled Huawei fabric (all planned), the link, a stretched
segment, stopping the stretch and deleting the link were each deployed on the border pair and
verified with an empty diff, the fabric's own EVPN sessions stayed up, and nothing was left behind.
Traffic between DCs, re-origination in action and gateway redundancy within the pair are unverified
(no second DC); EOS's ethernet-segment forms for two gateways sharing a VTEP were not found on
vEOS-lab.

Importing an existing fabric is done. The importer tells an Arista switch by its prompt and its
`show version`, logs in over SSH with the approved host key and sends only `enable` (privileged mode
for this session: `show running-config` needs it), `terminal length 0`, `show version`, `show lldp
neighbors` and `show running-config`. It reads the platform's own EOS design: routed fabric links
found by LLDP, a shared subnet or their description, MLAG pairs from `mlag configuration` (peer
VLAN, peer-link, `mlag <n>` trunks), segments from their VLAN's VNI or a routed segment's VRF
(`<name>-<VLAN>`, L3 VNI and route targets, the anycast `ip address virtual`, peering from imported
route targets, the firewall from the VRF's default route), services from a VRF with one VLAN
interface on one port (a pair's with `ip virtual-router address`; an ISP's next hop, on no switch,
is the subnet's last free host), port attachments from the trunk VLANs, and each pair's per-VRF
peering VLANs as the switches number them. The EOS generators adopt only descriptions, so a link,
peer-link or server trunk description that differs is kept and any other difference is a misfit;
the preview's patch shows the rest. The switches of one import are one vendor. On vEOS-lab the
preview of the whole lab fabric (two spines, three MLAG pairs, routed and peered segments, a firewall
and an ISP service) gave an empty patch on every switch. Attaching or detaching a port now republishes
an Arista fabric's segments, so a pair's VRF peering follows a routed segment's first and last port
there.

Switch detection is done. An Arista switch has no NETCONF, so New fabric and Add switches read
its model, release, serial and front-panel ports over SSH with the approved port-22 key (`enable`,
`terminal length 0`, `show version`, `show interfaces status`); a Huawei switch is still read
over NETCONF, and a switch without NETCONF whose prompt is VRP's is sent nothing and reported. The
same read keeps an active Arista switch's model, serial and ports in step (Read from the switch, and
the hourly sweep). A port's type comes from the Type and Speed columns: `10GBASE-T` copper, an
optic or an empty cage by its speed; vEOS-lab's test ports stay `other`. Read on vEOS-lab: model,
release, serial and all eight ports, and a second read changed nothing. Unverified: real hardware's
Type column, breakout ports (`Ethernet1/1`), and line cards. A detected Arista switch is activated
with its SSH key; its gNMI certificate is pinned afterwards from its page, as for any switch given an
address.

Zero-touch provisioning is done. A registered Arista switch gets its fixed address by DHCP and
the name of its first-boot script in option 67 (a bare file name with the server in option 66: a
`tftp://` URL there is sent whole as the TFTP file name), an EOS CLI script that makes the
switch's own key and self-signed certificate, then commits, in a config session started from
EOS's factory config (`rollback clean-config`), the hostname, the platform accounts, Management1
in the management VRF with its address and default route, SSH and gNMI, and saves it. Saving ZTP
mode's own running config instead kept its banner, logging filter, a default-VRF route from DHCP,
IPv6 autoconfiguration and CoPP turned off. Approval pins the SSH keys and the gNMI certificate
together. Proven on a blank vEOS-lab on its own network: DHCP, the script, ZTP's reboot, SSH and
gNMI up in the management VRF with the switch's own certificate, a startup config of only those
lines, and the platform's key fetch passing the pin check. Unverified: real hardware, and a
switch whose other ports also get a DHCP answer.

Microsegmentation is done, as an EOS traffic policy: vEOS-lab has no segment security ("not
supported on this hardware platform"), and a traffic policy works on any EOS switch. Each group is
a prefix field set (a segment's own minus the groups inside it, with `except`, so a host is in one
group only), and one policy is applied as input on every port or Port-Channel that carries a routed
segment. It is not applied on the VLAN interface, where vEOS-lab refuses it. Its rules run in this
order: traffic to the anycast gateways (always forwarded), each contract with its reply rule, each
group's inside behaviour, then between groups (dropped in Enforce, forwarded in Learn), then EOS's
two defaults. EOS matches the rules in the order they are typed, so the policy is named by its
content: a change types a new policy, moves the ports to it and removes the old one, in one config
session. Groups are prefixes only (no host MACs), and there are no per-contract counters to read
(Learn drops nothing and counts nothing). Deployed on eos-lab: Learn, then Enforce stopped the test
hosts' ping between two segments, while each host still reached its own gateway. A contract for ICMP
let it through again. Off removed every line. Each deploy was verified. A hand-made traffic policy
is left alone. Unverified: real hardware's TCAM limits, IPv6 rules with real hosts, and a group
inside a segment with real hosts.

## Demo with live traffic

`scripts/demo.sh` starts the example fabric as if it were running: its switches are active at
documentation addresses nothing answers, and a demo collector (`python -m demo`, through
`deploy/compose.demo.yaml`) takes the real collector's place. It makes up what the switches would
report (port traffic with a day and night rhythm, BGP, OSPF, M-LAG and tunnels up, fans, power,
temperatures and optics), writes flow records, warnings and seen hosts, and back-fills four weeks
of hourly traffic, a week of flows and a month of hosts so Capacity, Flows and IPAM have history.
Three problems are scripted: a server port flapping in the first 20 minutes of each hour, a traffic
spike from minute 30 to 50, and a weak optic. Nothing is sent anywhere; the drift check reports an
error for each example switch because nothing answers at its address.

## Ideas

- Speed and negotiation lists (`speed auto <list>`) on copper ports.
- NTP authentication.

Proposals are welcome as issues; see [CONTRIBUTING.md](CONTRIBUTING.md).
