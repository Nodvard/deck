import { describe, expect, it } from "vitest";

import { sortTerminalHosts, type TerminalHostSortKey } from "./terminalHosts";

const host = (name: string, provider_ref?: string): TerminalHostSortKey => ({
  name,
  display_name: name,
  provider_ext_id: provider_ref ? "proxmox" : null,
  provider_ref: provider_ref ?? null,
});

describe("sortTerminalHosts", () => {
  it("sortiert Proxmox-Gäste nach Knoten und numerischer VMID", () => {
    const hosts = [
      host("Yankee", "zuhause/qemu/pve10/102"),
      host("Bravo", "zuhause/lxc/pve2/1000"),
      host("Alpha", "zuhause/lxc/pve10/101"),
      host("Zulu", "zuhause/qemu/pve2/999"),
    ];

    expect(sortTerminalHosts(hosts).map((item) => item.display_name)).toEqual([
      "Zulu", "Bravo", "Alpha", "Yankee",
    ]);
  });

  it("gruppiert gleichnamige Knoten je Proxmox-Verbindung", () => {
    const hosts = [
      host("West 101", "west/lxc/pve1/101"),
      host("Ost 102", "ost/qemu/pve1/102"),
      host("Ost 100", "ost/lxc/pve1/100"),
    ];

    expect(sortTerminalHosts(hosts).map((item) => item.display_name)).toEqual([
      "Ost 100", "Ost 102", "West 101",
    ]);
  });

  it("trennt unterschiedliche Knotennamen mit gleichem numerischem Vergleich", () => {
    const hosts = [
      host("PVE1 101", "zuhause/lxc/pve1/101"),
      host("PVE01 102", "zuhause/qemu/pve01/102"),
      host("PVE01 100", "zuhause/lxc/pve01/100"),
    ];

    expect(sortTerminalHosts(hosts).map((item) => item.display_name)).toEqual([
      "PVE01 100", "PVE01 102", "PVE1 101",
    ]);
  });

  it("sortiert andere Namen natürlich, ohne Großschreibung oder gleiche Einträge umzuordnen", () => {
    const first = host("Server 9");
    const same = host("server 9");
    const hosts = [host("Server 100"), same, host("Ähre"), first, host("Server 10"), host("NAS")];

    const sorted = sortTerminalHosts(hosts);
    expect(sorted.map((item) => item.display_name)).toEqual(["Ähre", "NAS", "server 9", "Server 9", "Server 10", "Server 100"]);
    expect(sorted.indexOf(same)).toBeLessThan(sorted.indexOf(first));
  });
});
