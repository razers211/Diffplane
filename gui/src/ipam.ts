import type { IpamHost } from "./api";

// IPAM: the pure part of the page, an IPv4 subnet drawn one cell per address.

export type Cell = "network" | "gateway" | "broadcast" | "in use" | "stale" | "conflict" | "free";
export const MAX_CELLS = 1024;   // a /22: larger subnets are listed, not drawn

const toInt = (ip: string) => ip.split(".").reduce((n, o) => n * 256 + Number(o), 0);
export const toIp = (n: number) => [24, 16, 8, 0].map((s) => Math.floor(n / 2 ** s) % 256).join(".");

/** The subnet of a gateway such as "10.100.0.1/24": its first address and size (IPv4 only). */
export function subnetOf(gateway: string): { base: number; size: number } | null {
  const [ip, len] = gateway.split("/");
  if (!ip.includes(".") || !len) return null;
  const size = 2 ** (32 - Number(len));
  return { base: toInt(ip) - (toInt(ip) % size), size };
}

/** One state per address of the subnet; a conflict wins over in use, in use over stale. */
export function cells(gateway: string, hosts: IpamHost[]): Cell[] | null {
  const net = subnetOf(gateway);
  if (!net || net.size > MAX_CELLS) return null;
  const out: Cell[] = Array(net.size).fill("free");
  const rank: Record<string, number> = { stale: 1, "in use": 2, conflict: 3 };
  for (const h of hosts) {
    if (!h.ip.includes(".")) continue;
    const i = toInt(h.ip) - net.base;
    if (i >= 0 && i < net.size && (rank[h.state] ?? 0) > (rank[out[i]] ?? 0)) out[i] = h.state;
  }
  if (net.size >= 4) {
    out[0] = "network";
    out[net.size - 1] = "broadcast";
  }
  out[toInt(gateway.split("/")[0]) - net.base] = "gateway";
  return out;
}

/** "now", "5 min ago", "3 days ago", "4 months ago" from Unix seconds. */
export function ago(seconds: number, now = Date.now() / 1000): string {
  const s = Math.max(0, now - seconds);
  if (s < 600) return "now";
  if (s < 3600) return `${Math.round(s / 60)} min ago`;
  if (s < 86400) return `${Math.round(s / 3600)} h ago`;
  const d = Math.round(s / 86400);
  return d < 60 ? `${d} day${d === 1 ? "" : "s"} ago` : `${Math.round(d / 30)} months ago`;
}
