import { useState } from "react";
import { fetchIpam, fetchIpamSegment, fetchSegments, readIpam, type Ipam, type IpamHost, type IpamSegment, type Segment } from "./api";
import { ago, cells, toIp, subnetOf, type Cell } from "./ipam";
import { colourOf } from "./ports";
import { useFetch } from "./useFetch";

// Overview › IPAM: each routed segment's subnet and
// the addresses its hosts use, read from the switches' ARP, ND and MAC tables every 5 minutes and
// kept 13 months; an address not seen for 7 days is stale and never offered as free.

const pct = (n: number, of: number) => (of ? (100 * n) / of : 0);

function Bar({ used, stale, size }: { used: number; stale: number; size: number }) {
  const share = pct(used, size);
  return (
    <div className={`ipam-bar${share >= 90 ? " full" : share >= 80 ? " high" : ""}`}
         title={`${used} in use, ${stale} stale, ${Math.max(0, size - used - stale)} free`}>
      <i><b style={{ width: `${share}%` }} /><s style={{ width: `${pct(stale, size)}%` }} /></i>
      <span className="num">{used} / {size}</span>
    </div>
  );
}

const CELL_TEXT: Record<Cell, string> = {
  network: "the subnet's network address", gateway: "the segment's anycast gateway", broadcast: "the broadcast address",
  "in use": "", stale: "", conflict: "", free: "free: never seen, or not seen for 13 months",
};

function SegmentDetail({ site, segment, ipam, colour }: { site: string; segment: Segment; ipam: Ipam; colour: number }) {
  const data = useFetch(() => fetchIpamSegment(site, segment.vni), [site, segment.vni, ipam.read_at]);
  const [picked, setPicked] = useState<number | null>(null);
  const routing = segment.routing!;
  const counts = ipam.segments.find((s) => s.vni === segment.vni);
  const hosts = data.data?.hosts ?? [];
  const grid = cells(routing.gateway, hosts);
  const net = subnetOf(routing.gateway);
  const history = data.data?.history ?? [];
  const top = Math.max(1, ...history.map((d) => d.hosts));
  const at = picked === null || !net ? null : toIp(net.base + picked);
  const owners = at ? hosts.filter((h) => h.ip === at) : [];

  return (
    <section className="panel" data-tour="ipam-segment">
      <header>
        <h2><span className="seg-dot" style={{ background: `var(--s${colour})` }} />{segment.name}</h2>
        <span className="mono faint">{routing.gateway}</span>
        {counts && <span className="hint">{counts.in_use} in use · {counts.stale} stale · {Math.max(0, counts.size - counts.in_use - counts.stale)} free</span>}
      </header>
      <div className="ipam-detail">
        <div>
          <dl className="facts">
            <dt>VNI / bridge domain</dt><dd className="mono">{segment.vni} / {segment.bd_id}</dd>
            <dt>Gateway</dt><dd className="mono">{routing.gateway.split("/")[0]}</dd>
            <dt>IPv6</dt><dd>{routing.ipv6 ? <><span className="mono">{routing.ipv6.gateway}</span>, hosts by {routing.ipv6.hosts === "slaac" ? "SLAAC" : routing.ipv6.hosts === "dhcpv6" ? "DHCPv6" : "fixed addresses"}{counts ? `, ${counts.in_use6} in use` : ""}</> : <span className="faint">IPv4 only</span>}</dd>
            <dt>Default route</dt><dd>{routing.firewall ? `through ${routing.firewall}` : <span className="faint">none</span>}</dd>
            <dt>Peered with</dt><dd>{routing.peers.length ? routing.peers.join(", ") : <span className="faint">no segment</span>}</dd>
            <dt>DHCP</dt><dd>{routing.relay?.servers.length ? `relayed to ${routing.relay.servers.map((s) => s.address).join(", ")}` : <span className="faint">none relayed</span>}</dd>
          </dl>
          {data.error && <p className="error">{data.error}</p>}
          {grid ? (
            <>
              <div className="ipam-grid" style={{ gridTemplateColumns: `repeat(${grid.length > 256 ? 32 : 16}, minmax(0, 1fr))` }}
                   onPointerLeave={() => setPicked(null)}>
                {grid.map((c, i) => (
                  <button key={i} type="button" className={`c-${c.replace(" ", "-")}`} aria-label={`${toIp(net!.base + i)}: ${c}`}
                          onPointerEnter={() => setPicked(i)} onFocus={() => setPicked(i)} />
                ))}
              </div>
              <div className="ipam-legend">
                <span><i className="c-gateway" />gateway</span><span><i className="c-in-use" />in use</span>
                <span><i className="c-stale" />stale: not seen for 7 days</span><span><i className="c-conflict" />two MACs</span>
                <span><i className="c-free" />free</span>
              </div>
              <p className="ipam-cell">
                {at ? <><b className="mono">{at}</b>: {owners.length
                  ? owners.map((h) => `${h.mac} on ${h.switch} ${h.interface}, last seen ${ago(h.last)}`).join("; ")
                  : CELL_TEXT[grid[picked!]]}</> : "Point at an address to see who has it."}
              </p>
            </>
          ) : <p className="muted">This subnet is too large to draw one square per address: its hosts are listed.</p>}
          {history.length > 0 && (
            <>
              <h3 className="ipam-h3">Addresses seen per day, last 30 days</h3>
              <div className="ipam-history" role="img" aria-label={`Addresses seen per day: ${history.map((d) => d.hosts).join(", ")}`}>
                {history.map((d) => <i key={d.day} style={{ height: `${pct(d.hosts, top)}%` }} title={`${d.day}: ${d.hosts}`} />)}
              </div>
              <div className="ipam-axis"><span>{history[0].day}</span><span>{history[history.length - 1].day}</span></div>
            </>
          )}
        </div>
        <div className="tablewrap ipam-hosts">
          <table className="devices">
            <thead><tr><th>Address</th><th>MAC</th><th>Switch / port</th><th>First seen</th><th>Last seen</th></tr></thead>
            <tbody>
              {hosts.map((h: IpamHost) => (
                <tr key={`${h.ip} ${h.mac}`} className={at === h.ip ? "selected" : ""}>
                  <td className="mono">{h.ip}{h.state === "conflict" && <span className="pill bad"> two MACs</span>}</td>
                  <td className="mono">{h.mac}</td>
                  <td>{h.switch} <span className="mono faint">{h.interface}</span></td>
                  <td>{ago(h.first)}</td>
                  <td>{h.state === "stale" ? <span className="pill warnpill">{ago(h.last)}</span> : ago(h.last)}</td>
                </tr>
              ))}
              {!hosts.length && !data.loading && <tr><td colSpan={5} className="muted">No host seen in this segment yet.</td></tr>}
            </tbody>
          </table>
        </div>
      </div>
    </section>
  );
}

export function IpamPage({ site }: { site: string }) {
  const segments = useFetch(() => fetchSegments(site), [site]);
  const ipam = useFetch(() => fetchIpam(site), [site]);
  const [vni, setVni] = useState<number | null>(null);
  const [q, setQ] = useState("");
  const [reading, setReading] = useState<string | null>(null);

  const all = (segments.data ?? []).filter((s) => s.fabric === site);
  const routed = all.filter((s) => s.routing);
  const data = ipam.data;
  const counts = new Map((data?.segments ?? []).map((s) => [s.vni, s]));
  const term = q.trim().toLowerCase();
  const shown = all.filter((s) => !term || s.name.toLowerCase().includes(term) || String(s.vni).includes(term)
    || (s.routing?.gateway ?? "").startsWith(term));
  const selected = routed.find((s) => s.vni === vni) ?? routed[0];
  let fullest: IpamSegment | undefined;
  for (const s of routed) {
    const c = counts.get(s.vni);
    if (c?.size && (!fullest || pct(c.in_use, c.size) > pct(fullest.in_use, fullest.size))) fullest = c;
  }
  const fullName = fullest ? routed.find((s) => s.vni === fullest.vni)?.name : null;

  const read = async () => {
    setReading("Reading the switches…");
    try {
      const r = await readIpam(site);
      setReading(r.unread.length ? `Not read: ${r.unread.join("; ")}` : null);
      ipam.reload();
    } catch (e) {
      setReading(e instanceof Error ? e.message : String(e));
    }
  };

  if (segments.error || ipam.error) return <p className="error">{segments.error ?? ipam.error}</p>;
  if (!segments.data || !data) return <p className="muted">Loading…</p>;
  const share = fullest ? Math.round(pct(fullest.in_use, fullest.size)) : 0;

  return (
    <div className="ipam">
      <section className="strip" aria-label="Addresses" data-tour="ipam-tiles">
        <div className="tile"><span className="value">{all.length}</span><span className="label">Segments</span>
          <span className="sub">{routed.length} routed · {all.length - routed.length} layer 2 only</span></div>
        <div className="tile"><span className="value">{data.in_use}<small>/{data.size}</small></span><span className="label">IPv4 addresses in use</span>
          <span className="sub">{Math.round(pct(data.in_use, data.size))} % of the routed subnets</span></div>
        <div className={`tile${share >= 90 ? " bad" : share >= 80 ? " warn" : ""}`}><span className="value">{share}<small> %</small></span>
          <span className="label">Fullest subnet</span><span className="sub">{fullest ? `${fullName} · ${fullest.in_use} of ${fullest.size}` : "no host seen yet"}</span></div>
        <div className={`tile${data.conflicts.length ? " bad" : ""}`}><span className="value">{data.conflicts.length}</span>
          <span className="label">Address conflicts</span>
          <span className="sub">{data.conflicts.length ? data.conflicts.map((c) => c.ip).join(", ") : "no address with two MACs"}</span></div>
        <div className="tile"><span className="value">{data.new_this_week}</span><span className="label">New hosts this week</span>
          <span className="sub">first seen in the last 7 days</span></div>
      </section>

      <section className="panel" data-tour="ipam-segments">
        <header>
          <h2>Segments</h2>
          <span className="hint">subnets from intent; hosts read from the switches every {Math.round((data.interval ?? 300) / 60)} minutes</span>
          <div className="ipam-actions">
            <input type="search" value={q} placeholder="Segment, VNI or subnet" aria-label="Search segments" onChange={(e) => setQ(e.target.value)} />
            <span className="faint">{data.read_at ? `read ${ago(data.read_at)}` : "not read yet"}</span>
            <button type="button" className="primary" disabled={reading === "Reading the switches…"} onClick={read} data-tour="ipam-read">
              {reading === "Reading the switches…" ? reading : "Read now"}</button>
          </div>
        </header>
        {reading && reading !== "Reading the switches…" && <p className="warning ipam-note">{reading}</p>}
        <div className="tablewrap">
          <table className="devices">
            <thead><tr><th>Segment</th><th>VNI / BD</th><th>IPv4 subnet</th><th>In use</th><th>IPv6</th><th>Leaves through</th><th>DHCP</th><th>Ports</th></tr></thead>
            <tbody>
              {shown.map((s) => {
                const c = counts.get(s.vni);
                const choose = () => s.routing && setVni(s.vni);
                return (
                  <tr key={s.vni} className={`${s.routing ? "clickable" : ""}${s === selected ? " selected" : ""}`}
                      tabIndex={s.routing ? 0 : undefined} onClick={choose} onKeyDown={(e) => e.key === "Enter" && choose()}>
                    <td><span className="seg-dot" style={{ background: `var(--s${colourOf(all, s.vni) || 1})` }} /><b>{s.name}</b></td>
                    <td className="mono">{s.vni} / {s.bd_id}</td>
                    {s.routing ? <>
                      <td className="mono">{s.routing.gateway}</td>
                      <td>{c ? <Bar used={c.in_use} stale={c.stale} size={c.size} /> : <span className="faint">—</span>}</td>
                      <td>{s.routing.ipv6 ? <span className="mono">{s.routing.ipv6.gateway}</span> : <span className="faint">IPv4 only</span>}</td>
                      <td>{s.routing.firewall ?? <span className="faint">no default route</span>}</td>
                      <td>{s.routing.relay?.servers.length ? `relay to ${s.routing.relay.servers.length}` : <span className="faint">none</span>}</td>
                    </> : <td colSpan={5} className="faint">Not routed: layer 2 only, no subnet in the platform</td>}
                    <td>{s.attachments.length}</td>
                  </tr>
                );
              })}
              {!shown.length && <tr><td colSpan={8} className="muted">{all.length ? `Nothing matches “${q}”.` : "This fabric has no segment yet."}</td></tr>}
            </tbody>
          </table>
        </div>
      </section>

      {selected && <SegmentDetail site={site} segment={selected} ipam={data} colour={colourOf(all, selected.vni) || 1} />}

      <section className="panel" data-tour="ipam-pools">
        <header><h2>Address pools</h2><span className="hint">allocated in NetBox, in the fabric's namespace</span></header>
        <div className="ipam-pools">
          {data.pools.map((p) => (
            <div key={p.prefix} className="ipam-pool">
              <span><b>{p.name}</b> <span className="mono faint">{p.prefix}</span></span>
              <span className="num muted">{p.allocated} {p.unit} · {p.share < 1 && p.allocated ? "<1" : Math.round(p.share)} %</span>
              <div className={`ipam-bar${p.share >= 90 ? " full" : p.share >= 80 ? " high" : ""}`}><i><b style={{ width: `${Math.max(p.share, p.allocated ? 0.8 : 0)}%` }} /></i></div>
            </div>
          ))}
          {!data.pools.length && <p className="muted">No pool found for this fabric.</p>}
        </div>
      </section>
    </div>
  );
}
