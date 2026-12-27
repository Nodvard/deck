export const testNamePattern = "390 px|960 px|Mobiles Layout|Tabellenlayout bei";

export const suites = [
  ["vitest.config.ts", [
    "src/routes/Cockpit.test.tsx", "src/routes/UsersPage.test.tsx",
    "src/routes/SchmaleAnsicht.styles.test.tsx",
    "src/routes/settings/Settings.test.tsx", "src/routes/settings/AuditSettingsLabels.test.tsx",
    "src/routes/settings/ExtensionsSettingsGroups.test.tsx",
    "src/components/FolderPickerDialog.test.tsx", "src/components/DialogWidths.test.js", "src/widgets/views/TableView.test.tsx",
  ]],
  ["vitest.extensions.config.ts", [
    "backups/BackupsPage", "docker/Registries", "docker/ContainersPage", "documents/DocumentsPage", "inventory/InventoryPage",
    "proxmox/ProxmoxNodePage", "shield/UpdatesTab", "synology/SynologyPage", "system/SystemPage",
  ].map(entry => {
    const [module, name] = entry.split("/");
    return `../extensions/${module}/frontend/src/${name}.test.tsx`;
  })],
];
