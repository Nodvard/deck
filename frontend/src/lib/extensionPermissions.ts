import { confirmDialog } from "../state/dialogs";

export function extensionEnablePayload(permissions?: string[]) {
  return permissions?.length ? { confirmed_permissions: permissions } : undefined;
}

export async function confirmExtensionPermissions(name: string, permissions?: string[]): Promise<boolean> {
  if (!permissions?.length) return true;
  return confirmDialog(`„${name}“ einschalten und diese neuen Rechte gewähren? ${permissions.join(", ")}`, {
    confirmLabel: "Einschalten",
  });
}
