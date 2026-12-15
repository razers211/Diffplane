import { useEffect, useState } from "react";
import { fetchDevices, saveNetStream, type Device, type NetStream } from "./api";
import { useCan } from "./role";

// Sampled NetStream: per fabric, off by default. On, every switch exports
// 1-in-1024 samples of edge ports (IPv4) and leaf uplinks (VXLAN inner) over MEth to the collector.
// In-band: chosen switches send from their own LoopBack1023 in a VPN instance instead (some
// switches count NetStream records sent over MEth that never arrive).
// Intent: it shows in the pending bar and is deployed as usual.

export function FabricNetStream({ site, netstream, onSaved, arista = false }: { site: string; netstream: NetStream; onSaved: (text: string) => void; arista?: boolean }) {
  const name = arista ? "sFlow" : "NetStream";
  const canOperate = useCan("operator");
  const [editing, setEditing] = useState(false);
  const [host, setHost] = useState("");
  const [port, setPort] = useState("");
  const [inband, setInband] = useState(false);
  const [vpn, setVpn] = useState("");
  const [chosen, setChosen] = useState<string[]>([]);
  const [pool, setPool] = useState("");
  const [vni, setVni] = useState("");
  const [rt, setRt] = useState("");
  const [switches, setSwitches] = useState<Device[]>([]);
  const [error, setError] = useState<string | null>(null);

  useEffect(() => {
    if (!editing) return;
    fetchDevices(site).then((all) => setSwitches(all.filter((d) => d.status === "active")), () => setSwitches([]));
  }, [editing, site]);

  const open = () => {
    setHost(netstream.host ?? "");
    setPort(String(netstream.port ?? 2055));
    setInband(!!netstream.inband);
    setVpn(netstream.inband?.vpn ?? "");
    setChosen(Object.keys(netstream.inband?.sources ?? {}));
    setPool(netstream.pool ?? "");
    setVni(netstream.inband?.vni ? String(netstream.inband.vni) : "");
    setRt(netstream.inband?.route_target ?? "");
    setError(null);
    setEditing(true);
  };
  const toggle = (name: string) => setChosen((c) => (c.includes(name) ? c.filter((n) => n !== name) : [...c, name]));
  const save = async (enabled: boolean) => {
    setError(null);
    try {
      const path = editing ? { vpn: inband ? vpn.trim() : "", switches: inband ? chosen : [], pool: inband ? pool.trim() || null : null,
        vni: inband && vni.trim() ? Number(vni) : null, route_target: inband ? rt.trim() || null : null } : {};
      const saved = await saveNetStream(site, { enabled, host: host.trim() || null, port: Number(port) || null, ...path });
      setEditing(false);
      onSaved(enabled ? `${name} on: switches will export to ${saved.host}:${saved.port} at their next deploy.`
        : `${name} off: switches stop exporting at their next deploy.`);
    } catch (e) {
      setError(e instanceof Error ? e.message.replace(/^\d+: /, "") : String(e));
    }
  };
  const sources = Object.entries(netstream.inband?.sources ?? {});

  return (
    <div className="routing">
      {!editing ? (
        <>
          <p>
            {name}:{" "}
            <span className="mono">{netstream.enabled ? `on, to ${netstream.host}:${netstream.port} through ${arista ? "the management VRF" : "_management_vpn_"}` : "off"}</span>{" "}
            {canOperate && <button onClick={open}>{netstream.enabled ? "Change" : "Turn on"}</button>}
            {canOperate && netstream.enabled && <button onClick={() => save(false)}>Turn off</button>}
          </p>
          {netstream.inband && sources.length > 0 && (
            <p>
              Except{" "}
              <span className="mono">{sources.map(([name, address]) => `${name} (${address.split("/")[0]})`).join(", ")}</span>
              , which send through <span className="mono">{netstream.inband.vpn}</span> from {arista ? "Loopback1023" : "LoopBack1023"}.
            </p>
          )}
        </>
      ) : (
        <div className="form-row">
          <label htmlFor="ns-host">
            Collector address
            <input id="ns-host" value={host} onChange={(e) => setHost(e.target.value)} placeholder="IPv4" />
          </label>
          <label htmlFor="ns-port">
            UDP port
            <input id="ns-port" value={port} onChange={(e) => setPort(e.target.value)} inputMode="numeric" />
          </label>
          <fieldset>
            <legend>Send records through</legend>
            <label><input type="radio" name="ns-path" checked={!inband} onChange={() => setInband(false)} /> {arista ? "The management VRF (every switch)" : "MEth, the management network (every switch)"}</label>
            <label><input type="radio" name="ns-path" checked={inband} onChange={() => setInband(true)} /> {arista ? "A VRF, from the switches ticked below (the others keep the management VRF)" : "A VPN instance, from the switches ticked below (the others keep MEth)"}</label>
          </fieldset>
          {inband && (
            <>
              <label htmlFor="ns-vpn">
                {arista ? "VRF" : "VPN instance"}
                <input id="ns-vpn" value={vpn} onChange={(e) => setVpn(e.target.value)} placeholder="must reach the collector" />
              </label>
              <label htmlFor="ns-pool">
                Source addresses
                <input id="ns-pool" value={pool} onChange={(e) => setPool(e.target.value)} placeholder="a pool, e.g. 10.250.198.0/24" />
              </label>
              {!arista && <label htmlFor="ns-vni">
                Its L3 VNI, for switches without it
                <input id="ns-vni" inputMode="numeric" value={vni} onChange={(e) => setVni(e.target.value)} placeholder="as where it exists, e.g. 20110" />
              </label>}
              {!arista && <label htmlFor="ns-rt">
                Its route target, for switches without it
                <input id="ns-rt" value={rt} onChange={(e) => setRt(e.target.value)} placeholder="as where it exists, e.g. 20110:20110" />
              </label>}
              <fieldset>
                <legend>Switches</legend>
                {switches.length === 0 && <span className="faint small">No active switch.</span>}
                {switches.map((d) => (
                  <label key={d.name}><input type="checkbox" checked={chosen.includes(d.name)} onChange={() => toggle(d.name)} /> {d.name}</label>
                ))}
              </fieldset>
            </>
          )}
          <button className="primary" onClick={() => save(true)}>Save and turn on</button>
          <button onClick={() => setEditing(false)}>Cancel</button>
          {error && <p className="error">{error}</p>}
        </div>
      )}
      {arista ? (
        <p className="faint small">
        Edge ports and their Port-Channels sample 1 packet in 1024; never the management port. Off by default. Through a VRF,
        each ticked switch gets its own Loopback1023 with a /32 from the pool, announced in that VRF; the network there must
        route those addresses back. Every ticked switch must already have the VRF (a routed segment's or a service's).
        </p>
      ) : (
        <p className="faint small">
        Edge ports and leaf uplinks sample 1 packet in 1024; never MEth. Off by default. Through a VPN instance, each ticked switch
        gets its own LoopBack1023 with a /32 from the pool; the network there must route those addresses back. A ticked
        switch without the instance gets it from the platform with that VNI and route target, and the switches that have it
        announce its static routes (the way to the collector) to them over EVPN.
        </p>
      )}
    </div>
  );
}
