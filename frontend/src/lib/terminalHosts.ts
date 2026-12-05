export interface TerminalHostSortKey {
  display_name: string;
  name: string;
  provider_ext_id?: string | null;
  provider_ref?: string | null;
}

const natural = new Intl.Collator("de", { numeric: true, sensitivity: "base" });

function proxmoxKey(host: TerminalHostSortKey): { node: string; nodeRef: string; vmid: number } | null {
  if (host.provider_ext_id !== "proxmox" || !host.provider_ref) return null;
  const parts = host.provider_ref.split("/");
  if (parts.length !== 4 || !["qemu", "lxc"].includes(parts[1])) return null;
  const [connection, , node, guestId] = parts;
  const vmid = Number(guestId);
  return Number.isSafeInteger(vmid) && vmid >= 0 ? { node, nodeRef: `${connection}/node/${node}`, vmid } : null;
}

export function sortTerminalHosts<T extends TerminalHostSortKey>(hosts: readonly T[]): T[] {
  return hosts
    .map((host, index) => ({ host, index, proxmox: proxmoxKey(host) }))
    .sort((a, b) => {
      if (a.proxmox && b.proxmox) {
        const byNode = natural.compare(a.proxmox.node, b.proxmox.node);
        if (byNode) return byNode;
        const { nodeRef: aRef } = a.proxmox;
        const { nodeRef: bRef } = b.proxmox;
        if (aRef !== bRef) return aRef < bRef ? -1 : 1;
        return a.proxmox.vmid - b.proxmox.vmid || a.index - b.index;
      }
      if (a.proxmox || b.proxmox) return a.proxmox ? -1 : 1;
      return natural.compare(a.host.display_name || a.host.name, b.host.display_name || b.host.name) || a.index - b.index;
    })
    .map(({ host }) => host);
}
