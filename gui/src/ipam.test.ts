import { describe, expect, it } from "vitest";
import type { IpamHost } from "./api";
import { ago, cells, subnetOf } from "./ipam";

const host = (ip: string, state: IpamHost["state"]): IpamHost =>
  ({ ip, mac: "00e0-fc00-0001", switch: "leaf1", interface: "10GE1/0/3", first: 0, last: 0, state });

describe("ipam", () => {
  it("draws a subnet one cell per address, the gateway and both ends marked", () => {
    const grid = cells("10.100.0.1/24", [host("10.100.0.10", "in use"), host("10.100.0.11", "stale"),
      host("10.100.0.12", "stale"), host("10.100.0.12", "conflict"), host("10.100.1.5", "in use"), host("fd00::5", "in use")])!;
    expect(grid).toHaveLength(256);
    expect([grid[0], grid[1], grid[10], grid[11], grid[12], grid[13], grid[255]])
      .toEqual(["network", "gateway", "in use", "stale", "conflict", "free", "broadcast"]);
  });
  it("lists a subnet larger than a /22 instead of drawing it", () => {
    expect(cells("10.0.0.1/21", [])).toBeNull();
    expect(cells("fd00::1/64", [])).toBeNull();
    expect(subnetOf("10.100.6.1/23")).toEqual({ base: 174327296 - 0, size: 512 });
  });
  it("says when in plain words", () => {
    expect(ago(1000, 1100)).toBe("now");
    expect(ago(0, 3 * 86400)).toBe("3 days ago");
    expect(ago(0, 120 * 86400)).toBe("4 months ago");
  });
});
