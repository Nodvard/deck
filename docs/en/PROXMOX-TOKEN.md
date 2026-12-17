# Proxmox API token for Nodvard Deck – with as few privileges as possible

> The Nodvard Deck interface is currently available in German only; an English interface is planned. UI labels are given in English with the German original in quotes.

As of 29 September 2026. The privileges listed here are derived from the Proxmox calls in the Nodvard Deck code
(`extensions/proxmox`, `extensions/backups` – no other extension talks to Proxmox) and
checked against the privilege requirements of the Proxmox API (Proxmox VE 9, double-checked
against VE 8). Special cases for Proxmox VE 8 and older versions are listed under
[Notes](#notes) at the very bottom.

## Quick way: connect with a password

Instead of the commands below, you can let Nodvard Deck create the access itself. You enter the address and password of a Proxmox administrator **once** (usually `root@pam`). Nodvard Deck uses the password for exactly one login and forgets it immediately: it is never written to the database, the vault, or the log. For the ongoing connection it creates a dedicated user with an API token, just as described manually below.

**Open Nodvard Deck over HTTPS before entering the Proxmox administrator password.** Over HTTP, the password travels unencrypted from your browser to Nodvard Deck, even on a home network. The certificate check in step 3 protects the connection from Nodvard Deck to Proxmox. If you only have HTTP access to Deck, follow the [manual API token setup](#which-variant) below.

1. Page **"Proxmox"** → **"Connect with password"** („Mit Passwort verbinden“; centered when no server is configured yet, otherwise in the "Connections" tab, „Verbindungen“). You need admin rights in Nodvard Deck for this.
2. Enter the **address**, e.g. `https://192.168.2.10:8006` (without a port, Nodvard Deck uses 8006). `http://` does not work here, because the password would otherwise travel unencrypted over the network.
3. **Compare the fingerprint.** Proxmox usually has a self-signed certificate. Nodvard Deck only reads it first (sending nothing) and shows the SHA-256 fingerprint. In Proxmox you find it like this: click the node on the left → **System** → **Certificates** („Zertifikate“), column "Fingerprint" („Fingerabdruck“), on `pveproxy-ssl.pem` if that row exists, otherwise on `pve-ssl.pem`. On the server you can also run `openssl x509 -noout -fingerprint -sha256 -in /etc/pve/local/pve-ssl.pem` (or `pveproxy-ssl.pem`). If both match, tick the checkbox. After that, the password is only sent to a server showing **this exact** certificate. If it shows a different one in the meantime, Nodvard Deck stops before sending the password and shows the new fingerprint. If the certificate changes **after** login (while Nodvard Deck is creating the access), it also stops immediately and states this clearly: the password only went to the server with the confirmed certificate, and the message lists the new fingerprint and what was already created in Proxmox. If the fingerprint does not match, do not enter anything. If the certificate is trusted by a recognised authority (for example Let's Encrypt via Proxmox's ACME feature), this step is skipped.
4. **User** (default `root@pam`, always with realm), **password**, an optional **short name** (empty uses the name of the cluster or node), and **"View and control"** („Ansehen und steuern“, default) or **"View only"** („Nur ansehen“). If the **"Proxmox-Backups"** module is enabled, **"Also connect Proxmox backups"** („Auch Proxmox-Backups verbinden“, on by default) appears below: it then gets its own access (see below). Click **"Connect"** („Verbinden“).
5. **Two-factor authentication:** If your account requires a second factor, Nodvard Deck asks for the code: from your authenticator app (TOTP), a recovery key, or a YubiKey one-time code. The password is not sent again. A security key (WebAuthn, U2F) only works in the browser at Proxmox itself; in that case use the manual commands below. Nodvard Deck requires Proxmox VE 7.1 or newer for this.

Right afterwards, Nodvard Deck reads in nodes, VMs, and containers (in the background, usually visible on the page after a few seconds). If that fails, the regular sync every 5 minutes catches up.

**What Nodvard Deck creates in Proxmox** (running it a second time creates nothing twice):

- Role `NodvardDeck` ("View and control") or `NodvardDeckRO` ("View only") with the privileges below, limited to those that exist in your Proxmox version. If the role already exists, missing privileges are added and nothing is removed. If an existing role allows more than Nodvard Deck needs, Nodvard Deck lists those extra privileges after connecting (and in the log). The new token inherits them; remove them in Proxmox if you did not grant them intentionally.
- Nodvard Deck creates `nodvard@pve` without a password. Existing accounts keep any password they already have, and re-enabling a disabled account can restore password-based sign-in to the Proxmox web interface.
- API token `nodvard@pve!deck` with privilege separation. If `deck` already exists, the new token is named `deck-2`, `deck-3`, and so on. An existing token is never deleted or replaced, because it might still be used elsewhere.
- Permission on `/` with the role, for the user **and** the token (with privilege separation the token may only do what both may do, so it receives exactly the role).
- With **"Also connect Proxmox backups"** („Auch Proxmox-Backups verbinden“), an additional dedicated access for it (table below) with its **own user** `nodvard-backup@pve` (same password and reactivation rules as for `nodvard@pve`): role `NodvardDeckBackup` (`NodvardDeckBackupRO` for "View only") on `/`, token `nodvard-backup@pve!deck` (`deck-2`, …) with privilege separation, and for "View and control" also the role `NodvardDeckBackupStore` **only** on storages with content "Backup" (all that exist when connecting) and the pool `nodvard-kopien` (comment "Nodvard Deck: wiederhergestellte Kopien") with the role `NodvardDeckRestore` **only** on that pool. Each is granted to both `nodvard-backup@pve` and its token. `nodvard@pve` and the Proxmox token receive none of these privileges, not even a token of `nodvard@pve` without privilege separation. If `nodvard-backup@pve` already has a token **without** privilege separation, Nodvard Deck does not create a backup access (that token would receive all backup privileges) and names it. Afterwards, the connection appears under "Proxmox-Backups" with the same short name. If the address already exists there, that connection receives the new token and otherwise stays as it is: its certificate check is never weakened, it remembers the confirmed fingerprint like the Proxmox connection, and if it is disabled it stays off. If this part fails, the Proxmox connection still stays in place and the message states what is missing.

Afterwards, Nodvard Deck performs one read with the new token (node list and status of a node; for the backup token, the backup jobs). Only when that succeeds are the connection and token secret saved in Nodvard Deck, just as if you had entered them under "Settings → Extensions → Proxmox VE" („Einstellungen → Erweiterungen → Proxmox VE“). If it fails, Nodvard Deck deletes the new token right away. If deleting it also fails (or the connection dropped right after creation), the message names the token so you can delete it in Proxmox yourself. Everything else already created (roles, users, permissions, pool) is listed in every error message ("Created in Proxmox: …", „In Proxmox angelegt: …“), and a new attempt reuses it. If the address is already registered as a connection, it receives the new token: its secret is replaced in one step, and if that fails it keeps working with the old one. The old token remains in Proxmox (see "Old tokens").

| Privilege | What for | View only |
|---|---|---|
| `Sys.Audit` | Nodes: status, history, disks, tasks, kernel | yes |
| `VM.Audit` | VMs and containers: list, status, hardware, snapshots | yes |
| `VM.GuestAgent.Audit` | Real IP addresses of VMs (only exists from Proxmox VE 9; on VE 8 Nodvard Deck leaves it out and never uses VE 8's `VM.Monitor`) | yes |
| `Datastore.Audit` | Storage usage | yes |
| `VM.PowerMgmt`, `VM.Snapshot`, `VM.Console` | Start, shut down, reboot, snapshots, console | no |
| `VM.Config.CPU`, `VM.Config.Memory`, `VM.Config.Options` | Change hardware (cores, RAM, autostart, start order) | no |
| `Sys.PowerMgmt` | Reboot node | no |
| `Sys.Modify` | **Read** pending updates, refresh package lists, start order for VMs (in Proxmox this also allows changing system settings) | no |
| `VM.Config.Disk` | **Read** which guest disks lie on which storage (in Proxmox this also allows resizing or moving disks) | no |

Not included here are `VM.Backup` and `Datastore.AllocateSpace`: only "Proxmox-Backups" needs them, and they also allow deleting backups. That is why "Proxmox-Backups" gets its own access:

| Role (path) | Privileges | What for |
|---|---|---|
| `NodvardDeckBackup` (`/`) | `Sys.Audit`, `VM.Audit`, `Datastore.Audit` (this is also `NodvardDeckBackupRO`) | Backup jobs, "Not backed up", nightly runs, guests and disk sizes, backup storage |
| | `VM.Backup` | Start a backup now, view existing backups, read a backup to restore it. In Proxmox this also allows restoring a backup **over** an existing guest and deleting backups; Nodvard Deck never does either |
| | `Sys.Modify` | Create and change backup jobs (Proxmox requires this on `/`), runs with bandwidth limit or ionice, restore privileged containers (in Proxmox this also allows changing system settings, as with the `NodvardDeck` role) |
| | `Datastore.AllocateSpace` | Space on the target storage when restoring as a copy, fleecing storage of a job |
| | `SDN.Use` (from Proxmox VE 8) | Bridges of a restored copy |
| `NodvardDeckBackupStore` (`/storage/<backup-storage>`) | `Datastore.Audit`, `Datastore.AllocateSpace`, `Datastore.Allocate` | Create and change jobs using this storage, runs with retention (Nodvard Deck always sends one). `Datastore.Allocate` can also delete files on that storage, so it is granted only there |
| `NodvardDeckRestore` (`/pool/nodvard-kopien`) | `VM.Allocate`, `VM.Audit`, `VM.Config.Options`, `VM.Config.Network` | Create a copy from a backup that lands in this pool and finish setting it up (name, autostart, disconnect network cards). This access may also edit and delete guests in the pool, so do not put other guests there |

Nodvard Deck only adopts an existing pool `nodvard-kopien` if its comment is exactly "Nodvard Deck: wiederhergestellte Kopien" and it contains nothing foreign: no storage, and guests only if `nodvard-backup@pve` already had the `NodvardDeckRestore` role there (which means they are copies from Nodvard Deck). Otherwise the access gets no permissions on the pool (since it could edit and delete guests inside it), and the message says so.

If you add another backup storage later, use these commands only if the current backup token was automatically set up with **"View and control"** („Ansehen und steuern“) and the token belongs to `nodvard-backup@pve`. For that connection, you can also reconnect with a password using "View and control" to grant the role automatically.

```bash
pveum acl modify /storage/STORAGE_NAME --users nodvard-backup@pve --roles NodvardDeckBackupStore
pveum acl modify /storage/STORAGE_NAME --tokens 'BACKUP_TOKEN_ID' --roles NodvardDeckBackupStore
```

Replace `STORAGE_NAME` with the new storage name. For `BACKUP_TOKEN_ID`, use the full **API token ID** („API-Token-ID“) currently shown for that server under **Settings → Extensions → Proxmox-Backups → Configure** („Einstellungen → Erweiterungen → Proxmox-Backups → Konfigurieren“), for example `nodvard-backup@pve!deck-2`.

Good to know:

- For a self-signed certificate, Nodvard Deck remembers the confirmed fingerprint and checks it on every later request, including for Proxmox-Backups ([see below](#certificate-remember-the-fingerprint)). "Allow self-signed certificate" („Selbstsigniertes Zertifikat erlauben“) stays off. For a recognised certificate, normal verification applies.
- At most 5 attempts in 10 minutes per Proxmox server (10 per user), and only one at a time. Counting is per address and per certificate, so another spelling of the same address does not grant extra attempts. Every attempt appears under Settings → Log („Einstellungen → Protokoll“) as „Proxmox mit Passwort verbinden“ with address, user, token IDs, fingerprint, and what was created, never the password.
- The Proxmox account must be allowed to create roles, users, permissions, pools, and tokens; `root@pam` is allowed to do this.
- If `nodvard@pve` (or `nodvard-backup@pve`) has a token **without** privilege separation, Nodvard Deck names it after connecting: it may do everything its user may do.
- Nodvard Deck stores the token secrets in its vault under `proxmox-token:<short-name>` and `backups-token:<short-name>`. It preserves secrets created outside the respective extension, such as a secret you added through the vault API.
  - For a new Proxmox connection with a short name you enter, Deck stops before sending the password to Proxmox. If Deck derives the short name, it checks for the conflict after logging in. For an existing connection, Deck detects the conflict when saving after logging in. A conflict with the Proxmox secret returns HTTP 409 (`secret_foreign`).
  - If only the backup secret conflicts, Deck saves the Proxmox connection and returns HTTP 200 with a warning, without saving a backup connection.
  - The message explains how to delete the conflicting secret yourself under Settings → Vault („Einstellungen → Tresor“) using your own password and, if two-factor authentication is on, your app code (API: `DELETE /api/v1/secrets/{id}` with `current_password` and `totp_code` if applicable). If a Proxmox VE secret conflicts while you are adding a new connection, you can also choose a different short name. For an existing connection, keep its short name and resolve the conflict in the vault. If only the backup secret conflicts, resolve it in the vault and reconnect using the same Proxmox VE name.

**Old tokens.** Each password connection creates new tokens while the old ones stay in place. For this reason, connecting replaces the token in Nodvard Deck without asking for your Deck password (the only exception of this kind, see [API.md](API.md) §3, "Vault"): it requires the Proxmox server's password, and the old token remains valid in Proxmox.

Right after connecting and under "Connections" → "Old tokens" („Verbindungen“ → „Alte Tokens“), Deck lists tokens for `nodvard@pve` and `nodvard-backup@pve` named `deck` or `deck-` followed by one to four digits, if this Deck instance has no connection using their token IDs. Deck needs to check the token IDs in Proxmox-Backups before either account's tokens can appear in the list. If the module is off, enable it to check the list. The list can include manually created tokens. Before deleting a token, check whether scripts or other Nodvard Deck instances still use it.

To delete a token yourself, use Datacenter → Permissions → API Tokens in Proxmox or run the displayed command on the server, for example `pveum user token remove nodvard@pve deck-2`. Deleting tokens of its own user would require `User.Modify`, which would also let a token grant itself all of its user's privileges by creating a token without privilege separation, or delete the user.

**Undo:** In Nodvard Deck on the Proxmox page in the "Connections" tab („Verbindungen“) → "Remove" („Entfernen“; the token secret is deleted along with it), and the same on the "Backups" page. In Proxmox under Datacenter → Permissions („Rechenzentrum → Rechte“), delete the API tokens, then the users `nodvard@pve` and `nodvard-backup@pve`, the roles, and the pool, or run on the server:

```bash
pveum user token remove nodvard@pve deck
pveum user token remove nodvard-backup@pve deck
pveum user delete nodvard@pve              # also deletes its tokens and permissions
pveum user delete nodvard-backup@pve       # same
pveum role delete NodvardDeck              # or NodvardDeckRO
pveum role delete NodvardDeckBackup        # or NodvardDeckBackupRO
pveum role delete NodvardDeckBackupStore
pveum role delete NodvardDeckRestore
pveum pool delete nodvard-kopien           # only once no copy is left in it (older versions: pvesh delete /pools/nodvard-kopien)
```

## In brief

- Nodvard Deck talks to Proxmox only through the web API (port 8006) and logs in with an
  **API token**, never with a password. (In the quick way above, the password is only used once to create the token.)
- Two extensions need the token: **Proxmox VE** (servers, VMs, containers) and
  **Proxmox-Backups** (backup jobs and backups). Each has its own server list and its own token
  field. You can enter the same token in both.
- The examples assume two separate Proxmox servers without a cluster: `pve1` (192.168.1.20)
  and `pve2` (192.168.1.21). Users and tokens then exist **per server**: run the commands
  below on **each** of them. The token has the same name everywhere (`nodvard@pve!dashboard`),
  but the secret is different on each server. In a cluster, users, roles and tokens apply to
  all nodes, so doing it once is enough.
- Do **not** use `root@pam`. A dedicated user `nodvard@pve` with its own role may do only
  what Nodvard Deck needs, and can be locked or deleted at any time.

## Which variant?

| Function in Nodvard Deck | A: view only | B: everything |
|---|---|---|
| Discover nodes, VMs and containers; status, utilization, history | yes | yes |
| View hardware and snapshots, disks/SMART, task history, storage usage | yes | yes |
| Real IP addresses of the VMs (via the guest agent) | yes | yes |
| Backup jobs, last run, "Not backed up" list („nicht gesichert“) | yes | yes |
| "Proxmox updates" tile („Proxmox-Updates“; pending packages) | no ¹ | yes |
| Storage overview: which guest disks are on which storage | no ² | yes |
| Backups: existing backups per guest | only with A+ ³ | yes |
| Start, hard power off, reboot | no | yes |
| Create, delete, roll back snapshots | no | yes |
| Change hardware (cores, RAM, autostart, start order) | no | yes |
| Console | no | yes |
| Refresh package lists, reboot node | no | yes |
| Start a backup now / retry | no | yes, with an extra role for the backup storage |
| Create and change backup jobs | no | yes, with an extra role for the backup storage |
| Restore a backup as a copy („Als Kopie wiederherstellen“) | no | yes, with its own pool and the extra role "NodvardDeckRestore" ([below](#restore-as-a-copy-backups)) |

¹ Proxmox only returns the list of pending updates with `Sys.Modify` – even though Nodvard Deck
only reads it. The tile then shows "Not available: … HTTP 403: the token lacks a privilege for this query"
(„Nicht abrufbar: … HTTP 403: Dem Token fehlt ein Recht für diese Abfrage.“), followed by the reason Proxmox gives
(„Grund laut Proxmox: …“).
² Proxmox only shows guest disks in the storage content with `VM.Config.Disk`.
³ Proxmox only shows existing backups to someone who may back up the guest (`VM.Backup`) and
may allocate space on the storage (`Datastore.AllocateSpace`). With read-only privileges the
list stays empty.

<a id="how-permissions-work-read-once-then-it-just-works"></a>

## How permissions work

- **Role** = a list of privileges. **Permission** = "this user/token gets this role on this
  path". Path `/` with "Propagate" applies to everything below it.
- **Privilege separation** (`--privsep 1`, the default): the token may do only what **the user
  and the token both** may do. That is why both always get the same permission below. If the
  line for the user is missing, the token may do nothing at all (HTTP 403).
- A permission on a deeper path (e.g. `/storage/local`) **replaces** the privileges inherited
  from `/` there; it does not add to them. This matters for variant B.

All commands run on the Proxmox server as root: in the Proxmox web interface click the node
on the left → "Shell", or use `ssh root@192.168.1.20` (second server: `192.168.1.21`).

## Variant A: view only

```bash
pveum role add NodvardRO --privs "Sys.Audit VM.Audit VM.GuestAgent.Audit Datastore.Audit"
pveum user add nodvard@pve --comment "Nodvard Deck (API token only)"
pveum user token add nodvard@pve dashboard --privsep 1 --comment "Nodvard Deck"
pveum acl modify / --users nodvard@pve --roles NodvardRO
pveum acl modify / --tokens 'nodvard@pve!dashboard' --roles NodvardRO
```

`pveum user token add` shows a table with `full-tokenid` (`nodvard@pve!dashboard`) and
`value` – **`value` is the secret and is shown only this one time.** Copy it right away.
`nodvard@pve` does not need a password; without a password nobody can log in to the Proxmox
web interface with it either.

**A+ – additionally the list of existing backups.** Note: with these two privileges the token
can also trigger backups through the Proxmox API and **delete** existing backups of the guests.
The same applies to variant B. Nodvard Deck itself never deletes a backup directly. But if you start a
backup in Nodvard Deck ("Start a backup now / retry", variant B only), Proxmox may prune afterwards
according to the job's retention.

```bash
pveum role modify NodvardRO --append 1 --privs "VM.Backup Datastore.AllocateSpace"
```

## Variant B: everything Nodvard Deck can do

```bash
pveum role add NodvardFull --privs "Sys.Audit Sys.Modify Sys.PowerMgmt VM.Audit VM.GuestAgent.Audit VM.PowerMgmt VM.Console VM.Snapshot VM.Config.CPU VM.Config.Memory VM.Config.Options VM.Config.Disk VM.Backup Datastore.Audit Datastore.AllocateSpace"
pveum user add nodvard@pve --comment "Nodvard Deck (API token only)"
pveum user token add nodvard@pve dashboard --privsep 1 --comment "Nodvard Deck"
pveum acl modify / --users nodvard@pve --roles NodvardFull
pveum acl modify / --tokens 'nodvard@pve!dashboard' --roles NodvardFull
```

**Creating and changing backup jobs** additionally requires `Datastore.Allocate` in Proxmox on
the job's backup storage (when changing a job, also on its previous storage). The same applies to
**starting a backup now / retry**: Nodvard Deck sends the job's settings and retention along. If the
job has a retention, Proxmox may prune afterwards and delete older backups of the guest on that
storage, including manual ones and those of other jobs; the confirmation prompt says so. Without a
retention of its own, `keep-all=1` is sent and everything is kept.
On that storage `Datastore.Allocate` also allows deleting files – so grant it only there, not on `/`. And because the
deeper path replaces the inherited privileges, Audit and AllocateSpace are part of this role:

```bash
pvesm status                      # shows the names of your storages
pveum role add NodvardBackupStore --privs "Datastore.Audit Datastore.AllocateSpace Datastore.Allocate"
pveum acl modify /storage/STORAGE_NAME --users nodvard@pve --roles NodvardBackupStore
pveum acl modify /storage/STORAGE_NAME --tokens 'nodvard@pve!dashboard' --roles NodvardBackupStore
```

Replace `STORAGE_NAME` with the storage your backup jobs write to; if you have several backup
storages, repeat the two `acl` lines for each storage.

### Restore as a copy (Backups)

„Als Kopie wiederherstellen“ creates a **new** guest from a backup: new number, new MAC addresses, autostart off,
network cards disconnected if you want. Nodvard Deck does not touch the original; it reads its settings from the
backup. Autostart is switched off right when the copy is created; disconnecting the network cards and setting the note
only works once Proxmox has finished the restore. If the action ends earlier (dashboard restart, more than 45 minutes),
the backup watch catches up (every 15 minutes) and reports back; do not start the copy until then. There is exactly one
message at the end: finished setting up, refused or failed by Proxmox, or the copy could not be found. The watch only
sets up guests that are in the pool `nodvard-kopien` (see below). Before creating anything, Nodvard Deck checks the
token's privileges (`GET /access/permissions`) and the Proxmox version, and creates nothing without the required ones.

**Only in its own pool.** Every copy is created in the pool `nodvard-kopien` – the name is fixed. The token needs the
privilege to create guests (`VM.Allocate`) only on this pool and nowhere else: Nodvard Deck cannot create a guest
outside the pool, and guests you create in Proxmox yourself stay out of reach. As a member of the pool the copy inherits
the pool's privileges, which is how Nodvard Deck can finish setting it up afterwards. The setup "connect Proxmox with a
password" creates pool and privileges itself as soon as it is in your version (the roles `NodvardDeckBackup` on `/`,
`NodvardDeckBackupStore` on the backup storage and `NodvardDeckRestore` on `/pool/nodvard-kopien`; `Mapping.Use` is not
part of it). If you created the token by hand, you need these privileges:

| Privilege | Where | What for |
|---|---|---|
| `VM.Allocate` | on the pool `nodvard-kopien` | create the new guest |
| `VM.Audit` | on the pool | read the copy back afterwards |
| `VM.Config.Options` | on the pool | name, note and "autostart off" |
| `VM.Config.Network` | on the pool | disconnect the copy's network cards; for containers also set the new name |
| `SDN.Use` (Proxmox VE 8 and later) | on `/` | attach the copy to the same bridges as the original |
| `Datastore.AllocateSpace` (already in B) | on the target storage | create the copy's disks |
| `VM.Backup` for the backed-up guest and `Datastore.AllocateSpace` (already in B or `NodvardBackupStore`) | backup storage | read the backup |
| `Sys.Modify` (already in B) | on `/` | only for privileged containers |
| `Mapping.Use` | on the mapping (`/mapping/pci/…`, `/mapping/usb/…`) | only if the VM passes a device through via a mapping; only to be granted by you |
| `Sys.Audit` (already in B) | on `/` | check that no HA rule exists for the new number (it would start the copy) |

You create pool and role on the Proxmox server as root (the user AND the token get the role, as with the other roles
above):

```bash
pveum pool add nodvard-kopien --comment "Nodvard Deck: wiederhergestellte Kopien"
pveum role add NodvardDeckRestore --privs "VM.Allocate VM.Audit VM.Config.Options VM.Config.Network"
pveum acl modify /pool/nodvard-kopien --users nodvard@pve --roles NodvardDeckRestore
pveum acl modify /pool/nodvard-kopien --tokens 'nodvard@pve!dashboard' --roles NodvardDeckRestore
# Proxmox VE 8 and later only: the copy may use the original's bridges
pveum role add NodvardDeckNet --privs "SDN.Use"
pveum acl modify / --users nodvard@pve --roles NodvardDeckNet
pveum acl modify / --tokens 'nodvard@pve!dashboard' --roles NodvardDeckNet
```

If the pool or the privilege on it is missing, the dialog „Als Kopie wiederherstellen“ stays locked, and Nodvard Deck
shows these commands (with your token ID) right there. Without `Pool.Audit` the token cannot see whether the pool
exists; Nodvard Deck concludes it from `VM.Allocate` on the pool, because Proxmox removes the privileges together with
the pool.

**Keeping a copy.** The copy stays a member of the pool until you take it out – and the token keeps its privileges on
it. If you want to keep it, take it out of the pool: in Proxmox under Datacenter → Permissions → Pools →
`nodvard-kopien` → Members select the copy and click „Remove“ (this does not delete it, it only leaves the pool; in the
German interface: Rechenzentrum → Rechte → Pools → Mitglieder → Entfernen). There is deliberately no button for it in
Nodvard Deck: it would need the `Pool.Allocate` privilege.

**Proxmox version.** Restoring a **VM** as a copy works from **Proxmox VE 7.2**: only there does Proxmox take `name` and
`onboot` from the call when restoring (qemu-server 7.2-1). On an older server Nodvard Deck creates nothing and says so
(„Eine VM als Kopie wiederherstellen braucht Proxmox VE 7.2 oder neuer. Dein Server hat …“). On VE 7.0 and 7.1 the
normal updates (Shield → Updates) bring it up to date. On VE 6 and older a big update to a new major version is
needed, which the update center does not apply; Proxmox describes the way in its upgrade guide in the Proxmox wiki, and
Nodvard Deck says so too. **Containers** also work on older versions, with two limits: up to Proxmox VE 5 `unique`
(new MAC addresses) is missing, so Nodvard Deck creates nothing there. And up to VE 7.0 Proxmox additionally required
`Permissions.Modify` or `Pool.Allocate` on the pool when creating a container in a pool (pve-container before 4.1-4);
Nodvard Deck does not give the token that, so there it only works after the updates (on VE 6 after the update to VE 7).
If the version cannot be read, Nodvard Deck creates the copy anyway (Proxmox checks itself) and points this out.

**Caution:** In Proxmox `VM.Allocate` also allows **deleting** guests – in the pool `nodvard-kopien`, that means the
copies. Nodvard Deck never deletes a guest, but the token could. If you do not need the feature, leave pool and role out:
the restore then stays locked and creates nothing. Proxmox VE 7 has no `SDN.Use` yet; leave it out there. Containers that
bind folders or devices of the server (bind mounts) can only be restored by `root@pam`; Nodvard Deck therefore refuses
such a backup right away. The same applies to VMs that pass through PCI or USB devices without a mapping.

### What you can leave out in B

| Privilege | What Nodvard Deck needs it for | If it is missing … |
|---|---|---|
| `Sys.PowerMgmt` | "Reboot node" („Knoten neu starten“) | only this button fails |
| `Sys.Modify` (on `/`) | "Proxmox updates" tile („Proxmox-Updates“), "Refresh package lists" („Paketlisten aktualisieren“), creating/changing backup jobs, starting a backup now / retry for jobs with a bandwidth limit or ionice, start order for VMs | the updates tile shows HTTP 403, these actions fail |
| `VM.Console` | Console | no console |
| `VM.Config.Disk` | Guest disks in the storage overview (Nodvard Deck only reads – but with this privilege Proxmox also allows growing/moving disks) | this list is missing |
| `VM.GuestAgent.Audit` | Real IP addresses of the VMs | Nodvard Deck enters the address of the Proxmox server as a placeholder; then set the correct address by hand ([FIRST-SETUP.md](FIRST-SETUP.md#e3-correcting-the-address)) |

If you want to add `Sys.Modify` or the privileges for making changes later: changing the role
is enough, the token and the Nodvard Deck settings stay, e.g.
`pveum role modify NodvardRO --append 1 --privs "VM.PowerMgmt"`.

## The same in the Proxmox web interface

Datacenter → Permissions („Rechenzentrum → Rechte“) – menu names as in the English Proxmox
interface, with the German label in quotes; they can differ slightly depending on the version:

1. **Roles** („Rollen“) → "Create" („Erstellen“): name `NodvardRO` or `NodvardFull`, tick the
   privileges as above.
2. **Users** („Benutzer“) → "Add" („Hinzufügen“): user name `nodvard`, realm "Proxmox VE
   authentication server".
3. **API Tokens** („API-Token“) → "Add": user `nodvard@pve`, token ID `dashboard`, **leave** the
   "Privilege Separation" („Privilegientrennung“) checkbox **ticked**. Copy the secret that is shown
   right away.
4. **Permissions** („Rechte“) → "Add" → "User Permission" („Benutzer-Berechtigung“): path `/`,
   user `nodvard@pve`, role as above, "Propagate" („Vererben“) on. Then "Add" once more → "API Token
   Permission" („API-Token-Berechtigung“): path `/`, token `nodvard@pve!dashboard`, same role.
5. Only for variant B, for backup jobs and "Start a backup now / retry": the same with path
   `/storage/STORAGE_NAME` and role `NodvardBackupStore`, again for the user **and** the token.

## Check before you enter it in Nodvard Deck

On the Proxmox server – shows what the token can really do:

```bash
pveum user token permissions nodvard@pve dashboard
```

From the machine running Nodvard Deck (checks network, token and privileges in one go;
`NODE_NAME` is the name shown in the Proxmox web interface on the left under "Datacenter"):

```bash
curl -sk -H 'Authorization: PVEAPIToken=nodvard@pve!dashboard=YOUR-SECRET-HERE' \
  https://192.168.1.20:8006/api2/json/nodes/NODE_NAME/status
```

Keep the **single** quotes – otherwise bash trips over the `!`.
A response with `{"data":{...}}` = all good. `401` = token ID or secret wrong.
`403 … Permission check failed` = permission missing (usually the line for the user).

## Enter it in Nodvard Deck

Turn on **Settings → Extensions → "Proxmox VE"** („Einstellungen → Erweiterungen → Proxmox VE“;
switch on the right), then "Configure" („Konfigurieren“):

1. Under "Proxmox servers" („Proxmox-Server“) click **"Add server"** („Server hinzufügen“) and
   fill in:
   - **Short name** („Kurzname“): `pve1` (or `pve2`). Do not change it after the first
     discovery – the short name is part of the server names (e.g. `proxmox-pve1-vm-100`).
   - **Address** („Adresse“): `https://192.168.1.20:8006` (second server:
     `https://192.168.1.21:8006`)
   - **API token ID** („API-Token-ID“): `nodvard@pve!dashboard`
   - **Certificate fingerprint (SHA-256)** („Fingerabdruck des Zertifikats (SHA-256)“): enter it here, or confirm it
     after saving on the Proxmox page in the "Connections" tab („Verbindungen“) → **"Certificate"** („Zertifikat“), see the next
     section. "Allow self-signed certificate" („Selbstsigniertes Zertifikat erlauben“) is deprecated and no longer
     needed.
2. Top right: **"Save"** („Speichern“). Only after that does the row
   **"API token secret – pve1"** („API-Token-Geheimnis – pve1“) appear further down under
   "Credentials" („Zugangsdaten“).
3. Paste the secret there → "Save". The badge changes from "Missing" („Fehlt“) to
   "Stored" („Hinterlegt“).
4. Do the same for `pve2`.

Then turn on **Settings → Extensions → "Proxmox-Backups"** („Einstellungen → Erweiterungen → Proxmox-Backups“),
click "Configure" („Konfigurieren“) and, under "Proxmox servers for backups"
(„Proxmox-Server für Backups“), create the same entries – **with the same short names** as in
Proxmox VE. Otherwise the Proxmox-Backups page cannot find the guest names and shows only VM IDs.

Proxmox discovery runs every 5 minutes. After that at the latest, nodes, VMs and containers
show up on the "Proxmox" page and in the "Overview" („Übersicht“).

Good to know:

- **Replacing the token:** in the row "API token secret – …" („API-Token-Geheimnis – …“)
  click "Replace" („Ersetzen“), enter the new value and click "Replace" again. On the
  Proxmox page ("Connections" tab, „Verbindungen“) or Proxmox-Backups page (under "Manage connections"
  („Verbindungen verwalten“)) the button is
  called "Replace token" („Token ersetzen“) when a token exists and "Set token" („Token setzen“)
  when it is missing.
- **Changing the address or removing a connection:** Nodvard Deck then deletes the token secret of
  this connection (also when removing it under "Manage connections" („Verbindungen verwalten“));
  after a new address you enter it again. The same applies to a new short name. A different spelling
  of the same address (upper/lower case in the host name, `:443` with `https://`, trailing `/`) does
  not count as a change.
- **No redirects:** Nodvard Deck never follows redirects when calling Proxmox, not even when opening
  the console. So enter the final address of the node (`https://…:8006`, not `http://`), not a reverse proxy that
  redirects. Otherwise queries, "Test connection" („Verbindung testen“) and the console fail with "Der Server hat die
  Verbindung auf eine andere Adresse umgeleitet …" (the server redirected the connection to another address).
- **No proxy from the environment:** Nodvard Deck always connects directly to the address you entered, also when
  opening the console. A proxy set in the environment of Nodvard Deck (`HTTP_PROXY`, `HTTPS_PROXY` etc.) is never used
  for this, so the address must be directly reachable from the machine running Nodvard Deck.
- **Temporarily switching a server off** without losing the token: Proxmox page → "Connections" tab
  („Verbindungen“), or Proxmox-Backups page → "Manage connections" („Verbindungen verwalten“) → click the "active" („aktiv“) button (it
  changes to "disabled" („deaktiviert“)).

## Certificate: remember the fingerprint

- Proxmox ships with a self-signed certificate. Nodvard Deck normally checks certificates against recognised
  certificate authorities, so with the default certificate this fails ("Das Zertifikat von Proxmox wird nicht
  akzeptiert. …" – the Proxmox certificate is not accepted; with a self-signed certificate, compare its fingerprint
  and remember it under "Manage connections", button "Certificate").
- **Remember the fingerprint:** Proxmox page → "Connections" tab („Verbindungen“; Backups page: "Manage connections")
  → at the connection **"Certificate"** („Zertifikat“). Nodvard Deck only reads the certificate (nothing is sent) and shows
  its fingerprint. Compare it in Proxmox: node → **System** → **Certificates**, column "Fingerprint" (`pveproxy-ssl.pem`
  if the row exists, otherwise `pve-ssl.pem`), or on the server with
  `openssl x509 -noout -fingerprint -sha256 -in /etc/pve/local/pve-ssl.pem`. If it matches, tick the box and press
  **"Remember fingerprint"** („Fingerabdruck merken“). From then on the connection only talks to the server that shows
  exactly this certificate – if it shows another one, the connection fails before the token goes out. "Allow
  self-signed certificate" is switched off at the same time. You can also enter the value by hand (extension settings,
  field "Certificate fingerprint (SHA-256)", with or without colons). The [quick way](#quick-way-connect-with-a-password)
  does this by itself.
- **Certificate changed** (new certificate in Proxmox, e.g. after a reinstall): the connection reports "Der Server
  zeigt ein anderes Zertifikat als das gemerkte …" (the server shows a different certificate than the remembered one)
  and stops. Under "Certificate" you then see the new and the previously remembered fingerprint. Compare the new one
  in Proxmox and press **"Confirm new fingerprint"** („Neuen Fingerabdruck bestätigen“). Only what the server shows at
  that moment is stored. If you did not change the certificate yourself, confirm nothing – another machine may be
  answering at that address. Every confirmation made here is in the log („Proxmox: Fingerabdruck des Zertifikats bestätigt“ or
  „Proxmox-Backups: …“, with old and new fingerprint). If the address of a connection changes, the remembered
  fingerprint is dropped.
- If the field holds something that is not a fingerprint, Nodvard Deck does not connect to the server (it never falls
  back to "do not verify"); the table then shows "Fingerabdruck ungültig" (fingerprint invalid).
- **"Allow self-signed certificate"** (deprecated; shown in the table as „wird nicht geprüft“, not verified) turns the
  check off completely for this connection. It stays for older settings but does not apply while a fingerprint is set.
  The remaining risk with it: someone who gets into your network and impersonates Proxmox could read the token. With a
  remembered fingerprint that is no longer possible.
- A publicly trusted certificate (e.g. Let's Encrypt via Proxmox's ACME feature – requires a domain of your own) is
  checked normally without a fingerprint. Leave the field empty then: Let's Encrypt renews the certificate every few
  weeks, and with a remembered fingerprint you would have to confirm it again each time.

## Proxmox without a subscription

- The API works fully without a subscription; the token has nothing to do with it.
- Without a subscription the **enterprise package repository answers with `401`**. Nodvard Deck
  shows this in the Nodvard Shield update center („Update-Zentrale“) as a notice, not as an error
  ("The Proxmox enterprise package repository requires a subscription (401) …" –
  „Die Proxmox-Enterprise-Paketquelle verlangt ein Abo (401) …“).
- Remedy in Proxmox: node → Updates → Repositories: disable the `enterprise` repositories
  (PVE and Ceph) and add the "No-Subscription" repository via "Add".

## Reference: which call needs which privilege

**"Proxmox VE" extension**

| What Nodvard Deck does | Proxmox call | Privilege |
|---|---|---|
| Check the connection | `GET /version` | none |
| List nodes | `GET /nodes` | none (utilization only with `Sys.Audit`) |
| Node status, utilization, history | `GET /nodes/{n}/status`, `/rrddata` | `Sys.Audit` |
| Disks, SMART and ZFS pools | `GET /nodes/{n}/disks/list`, `/disks/smart`, `/disks/zfs` | `Sys.Audit` (SMART on `/`) |
| Task history, log, result of an action | `GET /nodes/{n}/tasks`, `…/tasks/{upid}/status`, `…/log` | `Sys.Audit` (for tasks started by others, e.g. nightly backups) |
| Installed kernels | `GET /nodes/{n}/apt/versions` | `Sys.Audit` |
| Pending updates | `GET /nodes/{n}/apt/update` | `Sys.Modify` |
| Refresh package lists | `POST /nodes/{n}/apt/update` | `Sys.Modify` |
| Reboot node | `POST /nodes/{n}/status` | `Sys.PowerMgmt` |
| List VMs/containers, status | `GET …/qemu`, `…/lxc`, `…/status/current` | `VM.Audit` (guests without this privilege are simply missing) |
| View configuration, pending changes, snapshots, history | `GET …/config`, `…/pending`, `…/snapshot`, `…/rrddata` | `VM.Audit` |
| IP address of a container | `GET …/lxc/{id}/interfaces` | `VM.Audit` |
| IP address of a VM (guest agent) | `GET …/qemu/{id}/agent/network-get-interfaces` | `VM.GuestAgent.Audit` (PVE 9), `VM.Monitor` (PVE 8) |
| Storage usage | `GET /nodes/{n}/storage` | `Datastore.Audit` per storage (without it: storage invisible) |
| Storage content | `GET …/storage/{s}/content` | `Datastore.Audit`; guest disks additionally `VM.Config.Disk`, backups `VM.Backup` + `Datastore.AllocateSpace` |
| Start, hard power off, reboot | `POST …/status/start`, `/stop`, `/reboot` | `VM.PowerMgmt` |
| Create, delete snapshot | `POST …/snapshot`, `DELETE …/snapshot/{name}` | `VM.Snapshot` |
| Roll back snapshot | `POST …/snapshot/{name}/rollback` | `VM.Snapshot` or `VM.Snapshot.Rollback` (either is enough, B has `VM.Snapshot`) |
| Hardware: cores, sockets | `PUT …/config` | `VM.Config.CPU` |
| Hardware: RAM, balloon, swap | `PUT …/config` | `VM.Config.Memory` |
| Hardware: autostart | `PUT …/config` | `VM.Config.Options` |
| Hardware: start order | `PUT …/config` | `VM.Config.Options`, for VMs additionally `Sys.Modify` on `/` |
| Console | `POST …/vncproxy`, `GET …/vncwebsocket` | `VM.Console` |

**"Proxmox-Backups" extension**

| What Nodvard Deck does | Proxmox call | Privilege |
|---|---|---|
| Show backup jobs | `GET /cluster/backup`, `/cluster/backup/{id}` | `Sys.Audit` on `/` |
| "Not backed up" list („nicht gesichert“) | `GET /cluster/backup-info/not-backed-up` | `Sys.Audit` on `/` |
| Backup runs (including the nightly ones) | `GET /nodes/{n}/tasks?typefilter=vzdump` | `Sys.Audit` |
| Reason for a failed run (plain language) | `GET /nodes/{n}/tasks/{upid}/log` | `Sys.Audit` (without it: only the status of the run) |
| Resolve guests, disk sizes for the space check | `GET /cluster/resources`, `…/config` | `VM.Audit` |
| Backup storage | `GET /nodes/{n}/storage?content=backup` | `Datastore.Audit` |
| Existing backups | `GET …/storage/{s}/content?content=backup` | `VM.Backup` + `Datastore.AllocateSpace` |
| Back up now / retry | `POST /nodes/{n}/vzdump` | `VM.Backup` + `Datastore.AllocateSpace` + `Datastore.Allocate` on the storage (a retention is always sent, `keep-all=1` if the job has none); for jobs with a bandwidth limit or ionice additionally `Sys.Modify` on `/` |
| Create, change a job | `POST /cluster/backup`, `PUT /cluster/backup/{id}` | `Sys.Modify` on `/` + `Datastore.Allocate` on the storage |
| Restore as a copy: check the backup | `GET …/storage/{s}/content?content=backup&vmid=…`, `GET /nodes/{n}/vzdump/extractconfig` | `VM.Backup` + `Datastore.AllocateSpace` |
| Restore as a copy: free number, target storage | `GET /cluster/nextid`, `GET /nodes/{n}/storage?content=images`, `…/storage/{s}/status` | none; `Datastore.Audit` or `Datastore.AllocateSpace` |
| Restore as a copy | `POST /nodes/{n}/qemu` or `/lxc` (always with `pool=nodvard-kopien`, `unique=1` and `onboot=0`, never with `force` or `start`) | `VM.Allocate`, `VM.Config.Options` (containers: also `VM.Config.Network`) on the pool `nodvard-kopien`, `Datastore.AllocateSpace` on the target, reading the backup as above, VE 8 and later `SDN.Use`, privileged containers `Sys.Modify` |
| Restore as a copy: own privileges (also on the pool), version, HA rules | `GET /access/permissions?path=…`, `GET /version`, `GET /cluster/ha/resources` | none (own privileges, version); `Sys.Audit` on `/` for HA |
| Progress of the restore | `GET /nodes/{n}/tasks/{upid}/status`, `GET /nodes/{n}/tasks?typefilter=qmrestore\|vzrestore` | none (own task) |
| Finish the copy (disconnect network cards, note) | `GET`/`PUT /nodes/{n}/qemu\|lxc/{new number}/config` | `VM.Audit`, `VM.Config.Network`, `VM.Config.Options` (they come through the pool) |

## Notes

- **If something fails with `403`:** `pveum user token permissions nodvard@pve dashboard` shows
  which privileges the token really has; the tables above help to find the missing one.
  "Start a backup now / retry" names the required privileges itself on a `403`, and so does restoring as a copy.
- **Proxmox VE 8:** `VM.GuestAgent.Audit` does not exist there yet, and `pveum role add`
  aborts with `invalid privilege 'VM.GuestAgent.Audit'`. In that case simply leave that
  privilege out (`pveversion` shows the version). Better **not** grant the VE 8 counterpart
  `VM.Monitor`: there it also allows running commands inside the VM and setting passwords.
  Enter the VM addresses by hand instead.
- **Backup jobs:** That Proxmox requires `Datastore.Allocate` (not just `AllocateSpace`) on
  the storage applies to VE 8 and 9. Older versions may have been more generous – the
  additional role does no harm there.
