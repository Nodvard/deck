# Changelog

All notable changes to Nodvard Deck are documented here. The project uses
[Semantic Versioning](https://semver.org/); until 1.0, minor versions may contain breaking
changes.

The detailed release notes (in German) live in
[`backend/src/nodvard_deck/changelog/versions/`](backend/src/nodvard_deck/changelog/versions/) and are
shown inside Nodvard Deck under *Settings → About Nodvard Deck*. This file is the short English summary.

## [Unreleased]

## [0.16.5] – 2026-12-31

A bug fix release without new modules. Disk space warnings take the free space into account, stack updates keep the selected backup, and a slow Docker server no longer hides the others in the overview.

### Fixed

- “Server-Zustand” (server status) and Proxmox VE only warn about full disks when less than 100 GB are free as well. From 98% usage they always warn. The reserve can be changed or turned off.
- During a stack update, the backup tick and the selected services stay set after other stack actions, and “Erneut prüfen” (check again) reloads the plan.
- The overview shows the services of all Docker servers that answered and names the ones it could not read. Slow servers share the remaining time for their ports.
- The “Aktionen” (Actions) page tells servers with the same or almost the same name apart, also in the question before a bulk approval.
- For Jellyfin, a new film appears under “Zuletzt hinzugefügt” (recently added) even if a full page of episodes was added after it.
- The dialog for turning on a module always shows the name and the permissions of the selected module.

### Security

- For installations from the repository, `backup.sh` asks at the terminal before it creates an unencrypted backup. `--unverschluesselt` skips the question, runs without a terminal are not affected.

## [0.16.4] – 2026-12-30

A bug fix release without new features. Shield can harden SSH on servers that start SSH through a socket and undo it there again, and Jellyfin shows recently added films again. If the server account uses sudo, including full sudo, run the setup command for the server again after the update.

### Fixed

- Shield hardens SSH and undoes the hardening on servers that start SSH through a socket. Open SSH sessions stay open. Shield stops hardening and undoing beforehand if it detects that SSH could not start again after a restart, for example because of the file `sshd_not_to_be_run`.
- SSH hardening that got stuck can be removed with “Härtung zurücknehmen” (undo hardening) after the update, also with an `ssh.socket` that uses `Accept=yes`, as shipped with Debian 11 and Ubuntu 22.04. Shield refuses to harden SSH there while this socket is turned on. Shield helper 49 needs the setup command once more if the server account uses sudo, including full sudo.
- After hardening, Deck waits for the SSH service and tries the connection again before it undoes the change.
- For Jellyfin, “Zuletzt hinzugefügt” (recently added) shows new films from existing film series and new single films again, sorted by the date the film was added.
- Nodvard Dock asks for your consent when a module that needs new permissions is turned on in the module settings, instead of only showing an error message.

## [0.16.3] – 2026-12-27

A bug fix release without new features. Shield's CVE matching now reads the current security data for Ubuntu completely. The file manager, the live log of bots, the Actions page, addresses with invalid IDs, signing out and the update helper get security fixes. If you use the update helper, renew it by hand after the update.

### Security

- Renaming over SFTP also checks the source path and stops at foreign links, replaceable entries or missing access rights for a folder on the way. Empty source paths and a single dot are rejected. For checked paths on Windows servers, the forward slash is the only path separator.
- The live log of bots redacts secret values even with interrupted colour codes and with control characters or square brackets inside the secret value.
- The Actions page shows the target and all details of every action before approval, also when approving several at once. Deck rejects actions for a server with fields that are not intended.
- Addresses with an invalid server or extension ID show the not found page without sending a request. The server status page only takes valid server IDs from the address and shows the not found page instead of the server chosen last.
- Signing out usually also ends the session on the server when two tabs signed in at almost the same time. The displaced second session still stays open until it expires, and so can your own after a sign-out within about a second or with three sign-ins at once.
- The update helper gets the current Debian security updates for its system packages. It does not renew itself: take the `image:` line from this version's `compose.standalone-mit-helfer.yml` and run `docker compose up -d updater` (see `deploy/README.md`).

### Fixed

- Shield's CVE matching for Ubuntu reads the complete security archive through a small shared index, reports only vulnerabilities with an available update as for Debian, and shows Ubuntu releases that only get fixes through Ubuntu Pro as not supported.
- Long CVE lists show the 100 most severe findings first, also again after a new check. Per source package, Shield lists at most 100 findings and counts the rest, and the weekly report gives the total number of CVE findings.
- A short server restart no longer reports that Fail2ban is not running, and the notice resolves itself once Fail2ban runs again.
- Excluding a folder in Shield now explains correctly that owners and write permissions below it are still checked.
- The connection test of Nodvard AI recognises models that think before they answer and no longer shows Nodvard AI as unreachable for them.
- The file manager limits the path check when renaming, reports missing sources, timeouts and lost connections clearly, cleans up probe folders reliably and reports the real target when a link is moved into the folder it points to.
- The VM console keeps the size chosen when connecting and adapts when a narrow screen is rotated. On narrow screens, the overview shows loading states and errors in the tiles, and small text and tap targets are larger.
- The history of a Proxmox guest says when fetching it from Proxmox failed instead of showing the shorter history as a complete one.
- While signing in, user name and password are locked. After a rejection or too many wrong two-factor codes the password field is empty, and after a lost connection you can retry without typing it again.
- If Deck blocks an action only at approval, the reason is shown.
- The ping check reports an outage only when none of the addresses of a server name answers, and on Linux a socket error after an answer no longer causes a false packet loss alarm.
- The container list reads up to four Docker servers at the same time and no longer loses the ports of stopped containers when single servers answer slowly. On stack updates, the box to back up volumes first stays ticked and blocks the update until the backup is possible.
- The container list gives the time for port queries to the servers that need them and marks containers with missing port details, and the address check of Nginx Proxy Manager points this out. With all offered services selected, checking a stack update again also shows newly found updates without selecting them.
- “Neues Skript” (new script) opens the editor even when the list is empty, and the list shows changes right away.
- Nginx Proxy Manager: after a certificate is replaced by one with the same expiry date, the warning period follows the new certificate.
- The live log of bots no longer cuts lines with many replacement characters or control sequences short.

## [0.16.2] – 2026-12-23

A security release without new features. Signing in from a browser now consists of two parts: the sign-in cookie
and a second value that only the Nodvard Deck page itself knows. A session is only extended with both. After the
update, sign in again once in every browser and in Nodvard Link.

### Security

- Browser sign-in needs the cookie and a second value to extend or end a session. Scripts that sign in as a command-line program or app (`client_type` `cli` or `android`) stay signed in. Scripts that sign in like a browser must sign in again and send the second value (`refresh_key`) when extending and signing out.
- If other web services run on the same machine, the setup and reverse proxy guides now recommend a name or address of its own for Nodvard.
- Shield events about changed files no longer contain the file checksum in the API and in new log entries.

### Fixed

- Acknowledging Shield events in bulk leaves events after the cut-off date open, even when the cut-off date is given in another time zone.
- Timestamps with another time zone are converted to UTC before they are stored and compared, so time filters with such values match the right period.

## [0.16.1] – 2026-12-19

A bug fix release. Shield’s CVE matching reads the current Debian data completely again and handles Fedora’s
duplicate updates and updates without a CVE number, and ClamAV, Lynis and Fail2ban install reliably. Servers whose account may only use sudo for the Shield helper need the setup
command again for helper 48.

### Fixed

- The Debian CVE matching no longer stops at an incomplete fixed version in the Security Tracker; the package counts as affected without a known fix.
- The Fedora CVE matching handles updates listed twice and updates without a CVE number, and has room for all current Fedora releases.
- ClamAV, Lynis and Fail2ban install even when a package source is unreachable; Shield reports “Done” for ClamAV and Lynis only after finding the program and names the reason when an installation fails (#19).
- On Alpine Linux, the package check names the unreachable mirror (#19).
- The provenance check command in the software bill of materials spells the release workflow the way GitHub expects.

## [0.16.0] – 2026-12-18

Deck warns about unusual and missing metrics, failed services and unplanned reboots, and can check servers by ping.
Under Pelican, Deck can be updated from Deck, the server setup command is a single short line, and Shield, Docker
and the modules get many fixes.

### Added

- Alert rules for CPU, load per core, RAM and swap with a ready-made Linux template, adjustable for each server, with alerts and all-clears.
- Deck warns when a server sends no metrics for more than five minutes; the waiting time is configurable.
- Deck also checks servers and standalone Proxmox nodes by ping, with separate alerts for packet loss, ping failures and the fallback port check.
- Important services can be selected for regular checks on each server; Deck reports failures and all-clears.
- Deck reports unplanned reboots of Linux servers and guests; planned reboots, including automatic reboots by Shield, stay silent.
- Under Pelican, Deck shows the approved stable version and restarts the server through the panel to apply the update, with the owner's password and two-factor code.
- Deck can install a missing Docker Compose v2 from the server's package sources after High risk approval.
- Vard can be turned on or off for each account.

### Improved

- Large file lists and search results load page by page, and restore supports larger backups with many module files.
- Users who may run server commands see the usage of up to 32 file systems; Proxmox guests with SSH access show Linux metrics in their original resolution.
- Outdated helper scripts can be updated together in the cockpit.
- Shield keeps earlier Ubuntu findings after a timeout, and the Fedora check detects missing updates.
- Jellyfin shows up to twelve recently added items, and the Plex page shows when libraries are hidden by the display limit.
- The demo shows more server and guest types, and the user in the container is now called `nodvard-deck`.
- Every release builds the Pelican image for amd64 and arm64 and lists its digest, software bills of materials and signed provenance.
- Deck applies all database changes of an update in a single step; an interrupted startup leaves the previous state, and the next startup tries again.

### Fixed

- The server setup command is a single short line that downloads the setup script from Deck and only runs it if the checksum matches (#23).
- Shield virus scans use the running antivirus service and only start their own scan with enough free memory; the watcher keeps its progress after failed runs.
- Shield keeps open findings visible and counts them correctly, loads more findings per server filter and keeps unchecked findings in excluded folders open until a rescan.
- Shield detects root access with a login greeting, explains missing permissions and updates its database completely after updates from 0.14.4 or 0.15.0.
- Deck recognizes its own Docker container by its ID, checks the target before stopping and supports stack updates with up to 1,000 services.
- Long backup histories and large package lists load with a visible partial state; the update search time limit includes the SSH setup.
- Nginx Proxy Manager detects NPMplus and private registries (#24), checks certificates hourly and warns at most 14 days before expiry (#25).
- Self-installed modules that list a permission which cannot grant anything still load, and Deck points this out once.
- Fixes for Jellyfin, Home Assistant, Nextcloud, Plex, the file manager, push delivery, module settings, Pelican and Nodvard Dock.

### Security

- Custom block patterns also apply to commands run by modules, and modules can no longer override other modules' action types.
- Modules need their own permissions for push messages, server actions and terminals, and Deck asks about open module permissions before enabling a module.
- Trusted proxies, block patterns and backup keys only change with the owner's password and, with two-factor sign-in, a current code.
- An account permission with an empty scope grants no access; terminal, console and live connection end if permissions cannot be checked in time.
- Deck limits the size of responses from connected services, and Shield only shows update and audit details to accounts that may run commands on servers.
- The backup script checks settings and sources before stopping containers, and new backup jobs require High risk approval.
- The Pelican image only gets the `stable` tag once its signed approval is publicly available.

### Upgrade notes

- If the server account may only use sudo for the Shield helper, run the server setup command again to update it to version 47.
- Terminal no longer turns itself on with the first SSH access. Turn it on under Settings → Extensions and confirm the SSH permissions.
- Self-installed modules that provide push channels or run commands on servers need the matching permissions in their manifest.
- In operate-only Docker mode, stopping containers requires docker-root version 7 or later. Update outdated helper scripts in the cockpit.
- Proposals with an unclear assignment must be created again after the update.
- See the [German notes](docs/release-notes/0.16.0.md#hinweise-zum-update) or [English notes](docs/en/release-notes/0.16.0.md#upgrade-notes).

## [0.15.4] – 2026-12-17

A maintenance release for the build tools and the login throttle.

### Security

- The web interface is built with Vite 7.3.8. The fixed issue only affects Vite's development server, which does not run in Nodvard Deck. The build tools also move to semver 6.3.2.
- The login throttle counts wrong two-factor codes by the ID of the intermediate token and no longer keeps the token itself in memory.

## [0.15.3] – 2026-12-14

A bugfix release without new features. Shield's SSH hardening works in LXC containers, its CVE check processes more
package entries per security advisory on Ubuntu, and several modules get fixes.

### Security

- Modules need their own permission to send events under other module names; only the core sends core events, and an event can no longer reuse another action's server approval.
- The login throttle protects its internal identifiers with keys that are created anew on every restart.
- The bot live log masks known secret values one line at a time. It accounts for control characters and hides partial secret values in truncated lines.
- The native installation is only reachable on the server itself by default and prints the matching SSH tunnel command.
- Security warnings when applying from Git stay complete and show Docker build addresses without credentials. The update dismisses open Git apply proposals. Recreate any that you still need.

### Fixed

- Shield only enables SSH hardening when it can check the SSH service through systemd; reverting works in LXC containers (#26).
- On Ubuntu, the Shield CVE check skips oversized advisories, keeps usable findings and limits memory use. Findings from partially checked sources carry a warning. Shield reports an error if an incomplete check has no findings.
- The Shield file watcher checks Debian programs against their package even with different paths and shows when root is missing.
- The setup command uses short lines so it pastes completely into Proxmox web consoles and PuTTY (#23).
- The ntfy QR code holds the topic address without credentials (#28).
- Fixes for Vaultwarden, Pi-hole, Uptime Kuma, qBittorrent, Jellyfin, Nginx Proxy Manager, server health and Proxmox tokens.
- If the Shield helper may only be used via sudo, run the server setup command again to update it to version 44.

## [0.15.2] – 2026-12-07

A bugfix release without new features. Shield quick scans get more time on large servers, folder exclusions can be
edited, and server health shows CPU usage of LXC containers.

### Security

- Replacing stored credentials when connecting Proxmox VE with a password requires your own password and, if enabled, the two-factor code.
- Manually started Shield scan jobs check the permission to run server commands and show quarantine actions only with it.
- New approvals for Deck updates are valid for at most 90 days; approvals already issued stay valid until they expire.
- The public export checks file names and contents more thoroughly and rejects links and local key, configuration and database files.
- Installations from source use only the tested HTTP and WebSocket library versions.

### Fixed

- Shield quick scans get more time and can check folders one by one with visible progress. If the server reports a scan timeout, Shield shows the returned findings and warnings about missing folders or incomplete checks in the scan history. If no SSH response arrives, only results and warnings from earlier scan sections are kept.
- "Exclude folder" lets you change the suggested path or choose a parent folder.
- The Shield real-time guard reports findings during other scans; findings already in quarantine no longer show up as open again.
- The Shield weekly report and SSH check mark uncertain counts as unknown and name the reason for failures.
- Server health shows CPU usage of LXC containers in total and per core.
- Action proposals check the permissions of the signed-in account; backup jobs can be managed with the settings permission.
- Empty patterns for blocked commands and empty file searches show a hint.
- The menu switches to the wide layout at 900 pixels; self-installed extensions that take over credentials keep loading after updates.
- If the Shield helper may only be used via sudo, run the server setup command again to update it to version 42.

## [0.15.1] – 2026-12-05

A bugfix release without new features. Shield handles updates, scans and ports more reliably, and there are security
fixes for permissions and the login throttle.

### Security

- Error texts and output of runs, and the raw output of virus scans, require the permission to run server commands.
- All Shield jobs started from the job list require the Shield management permission; a deferred reboot stays subject to approval until a new check no longer reports a reboot need.
- Approving a container port requires proof that the socket belongs to the container. Findings with unsafe file paths stay open even in excluded folders.
- Guessing an account's password from a few networks no longer blocks other networks; limits apply per user name.
- Custom roles can no longer change notifications of accounts they cannot see, and the actions page reloads its data after switching accounts.
- Navigation uses a library version with current security fixes.

### Fixed

- Shield update runs are matched and resumed correctly after a Deck restart, and updates for other servers continue if one server answers too late.
- Long deep scans stopped after 4 hours; the time limit can now be set from 1 to 168 hours. Scan aborts name the reason.
- Shield finding lists load in pages of up to 1000 entries, and findings in excluded folders are closed and reopened correctly.
- Shield groups changing high ports of a Home Assistant container and ties port approvals to the container ID.
- ClamAV, Lynis and the Ubuntu CVE check are detected and processed more reliably, also with terminal control sequences.
- Proxmox shows sizes, task warnings, unreachable nodes, templates and locks correctly.
- NPMplus sign-in works with cookie-only sessions and requires HTTPS before Deck sends the password.
- The command palette, SSH file search, terminal sorting and the actions page behave correctly in more edge cases.
- If the Shield helper may only be used via sudo, run the server setup command again to update it to version 39.

## [0.15.0] – 2026-11-28

Gameserver can host bots, Docker shows recent events, and Shield can take snapshots before Proxmox guest updates.
Deck can also be installed in an unprivileged Proxmox container.

### Added

- Gameserver hosts bots from templates with CPU, memory and autostart controls, file management, live logs and a shell.
- Docker adds a read-only events tab with filters and lets you change container restart policies with approval. For stack containers, the policy in the Compose file takes effect again when Compose recreates the container. Apply may reuse an unchanged container.
- Shield lists Proxmox guests. Choose “Mit Snapshot aktualisieren” (Update with snapshot) to take a snapshot before updating a guest with its own SSH access.
- A guided Proxmox installer sets up Deck in an unprivileged LXC container. Pelican has a guide and a template for one assigned port.
- The demo includes examples for Docker, Proxmox, server status, services and backups.

### Improved

- A shared overview links to Deck, package and container updates and flags incomplete results. Deck lists the prerequisites for using the update helper.
- Shield's weekly report adds reboot requirements, SSH activity and security events. An optional check covers all TCP ports from the home network.
- Server cards, widgets and extension tables fit narrow screens. Older notifications can be loaded directly from the list.
- Deck and Dock use the same save mechanism for downloads such as log exports and recovery codes.

### Security

- Server actions require permission to view servers. Proxmox guest actions require approval for the specific guest, and snapshot rollback requires High risk approval.
- Updates to individual Docker containers require High risk approval only for data stores identified by image or service name, such as Redis, PostgreSQL or MariaDB.
- Bot secrets are masked in logs. File access is checked at the destination and changes are logged.
- Extension access to local addresses now requires explicit permission. Login warns about HTTP, and terminal tickets have limits per account.
- New Shield installations leave findings open by default. The Deck image includes Kerberos library fixes.

### Fixed

- Docker shows configured ports on stopped containers with the current helper and counts shared image layers once. Portainer stack detection and migration are more reliable.
- Proxmox keeps the last successful package count with a timestamp when a refresh fails. Shield follows up on long guest updates after a restart.
- ClamAV setup repairs conflicting signature update services. Shield handles partial port checks and low disk space in quarantine.
- Nextcloud handles spaces and accented characters in usernames. A missing bundled extension can be disabled and keeps its settings.

### Upgrade notes

- Rename old `LATTICE_` settings to `NODVARD_DECK_`. Obsolete data, key or session settings without an effective replacement can block startup.
- Docker uses `NODVARD_DECK_DATA_DIR` for the startup data directory. SQLite and key files default to paths under `/app/data`, with separate settings in `NODVARD_DECK_DATABASE_URL`, `NODVARD_DECK_MASTER_KEY_PATH`, `NODVARD_DECK_VAULT_KEYRING_PATH` and `NODVARD_DECK_JWT_SECRET_PATH`. Keep the existing mount points and paths for the data directory, database and keys when updating.
- Re-run server setup where you need updated Docker or Shield helpers. If you use a restricted sudo rule and need service restarts, set up the server again with root access without a password.
- Reload open pages for renamed modules. Review local addresses in module settings, and set up the update helper key if the prerequisites show it is missing.
- See the full upgrade steps in the [German notes](docs/release-notes/0.15.0.md#hinweise-zum-update) or [English notes](docs/en/release-notes/0.15.0.md#upgrade-notes).

## [0.14.4] – 2026-11-22

Bugfix release with one change.

### Fixed

- Shield: open findings are listed completely again under “Quarantäne”. They were missing from the list when
  more than 200 newer findings had already been handled, while the number on the tab still counted them.

## [0.14.3] – 2026-11-21

Security and bugfix release: permissions in Shield, the audit log and live messages, login renewal, stored
credentials, backups, uploads to servers and smaller fixes.

### Upgrade notes

- Only with limited accounts: triggering updates, quarantine or bans in Shield now also needs the permission to run
  commands on servers.

### Fixed

- Shield offers to exclude a folder with many findings from scans and to reopen its findings later.
- Shield keeps scan findings with the right server after a merge during the scan.
- Shield says that a scan was cut off (for example at its time limit) instead of blaming a line break in a file name.
- Unreachable Proxmox storage is shown clearly and reported once; connections with leading or trailing spaces in the
  name can be removed again.
- Backup jobs and connections with double hyphens in the name are no longer mixed up.
- Docker image updates always run in the project folder of the stack; several smaller Docker fixes.
- Nginx Proxy Manager keeps a path in its address and reports a starting service instead of a login error.
- Uptime Kuma, ntfy and Nextcloud files show short German sentences when unreachable.
- Saving module settings keeps concurrent changes to hidden values.

### Security

- Shield actions that run as root need the permission to run commands on servers, also with full automation.
- The audit log hides server texts and other accounts from accounts without the matching permission.
- Live messages only reach accounts with the matching permission; at most 20 live connections per account.
- A reused, already renewed login ends the whole login chain; a login started with an old password cannot be
  completed after a password change.
- Stored credentials cannot be deleted, pointed elsewhere or used with weaker certificate checking without the
  password.
- Retrying a Proxmox backup job only covers guests of that job; only the owner cancels a running automatic backup;
  backup download links are bound to the login.
- Uploads to a server no longer follow links owned by other accounts.
- Modules can no longer run actions, commands, terminals or consoles through other modules without approval.

## [0.14.2] – 2026-11-17

Security and bugfix release: Shield with deleted servers, first setup, two-factor login, credentials in service
addresses, Nextcloud lockout, group backups and smaller fixes.

### Upgrade notes

- Only for installations that are not set up yet: a self-chosen setup code now needs at least 12 characters, otherwise
  Deck uses a random code shown in the container log.

### Fixed

- Shield no longer lists or counts deleted servers; merged servers stay in reports with all findings.
- Errors of Proxmox group backups only count for the guests that actually failed.
- The start page no longer counts unhealthy containers as running.
- The ntfy connection test reliably detects foreign servers and missing write access.
- Turning on the same module twice at once loads it only once; a stalled browser tab no longer holds up live messages.

### Security

- Turning on two-factor login signs out all other devices.
- First setup throttles wrong setup codes across all addresses, requires stronger self-chosen codes and creates only
  one owner account.
- Pi-hole and Nginx Proxy Manager reject addresses containing credentials and never show them to readers.
- Deck no longer triggers a Nextcloud lockout by refreshing after rejected credentials.
- Overly complex Compose files are rejected.

## [0.14.1] – 2026-11-15

Bugfix release for 0.14: CVE matching, Shield with root login, pending updates on German systems, Docker 29 images,
unhealthy containers and hanging network drives.

### Fixed

- CVE matching on Debian and Proxmox servers no longer aborts and only reports vulnerabilities with an available update.
- Server status and live view stay reachable when a network drive hangs; disk commands stop after five seconds.
- Pending updates are counted again on servers with a German system language.
- Docker 29 shows orphaned images again; unhealthy containers are yellow; a clear message when Docker Compose is missing.
- Proxmox disks whose health cannot be read show as unknown instead of failed.
- Shield weekly report shows expiring certificates; Shield SSH hardening and Fail2ban work with root login.
- Gameserver, ntfy, Uptime Kuma and Vaultwarden report correctly; warnings keep running for other servers.
- Storage sizes show whole values ("608 GB" instead of "608.0 GB").

### Security

- Stricter input checks at login and logout; overly complex logo files are rejected.
- SSH hardening no longer shows raw server output; the HTTPS requirement can be turned off with `NODVARD_DECK_HSTS=false`.

## [0.14.0] – 2026-11-13

Nodvard Shield grows into a security centre, SSH hardening at the press of a button, more of the interface as cards on
the phone and a large round of hardening and fixes.

### Upgrade notes

- Run the server setup command once more on every server. Fail2ban settings, CVE matching, the weekly report and SSH
  hardening need the new Shield helper script and the sudo rule from 0.13.
- With the update helper: renew the helper image and store this installation's public key in it. Deck sends updates and
  rollbacks only in signed form and the helper executes only signed requests; until then the buttons "Jetzt
  aktualisieren" (update now) and "Zurück zu Version …" (back to version …) stay locked. Updating by hand keeps
  working. Steps: `deploy/README.md`, section "Schlüssel für Update-Anforderungen". Without the helper nothing changes.

### Added

- Shield: Fail2ban settings per server (ban time, find time, attempts, exceptions, jails), CVE matching of installed
  packages against public security advisories, weekly security reports with twelve weeks of history.
- Shield: SSH hardening per server (key-only login, root password login off) with an automatic 60-second rollback and a
  warning if Deck would lock itself out.
- Shield: a read-only check of reachable TCP ports and HTTPS certificates, run from Deck inside the home network, not
  from the internet. It warns about newly open ports, expiring or self-signed certificates and weak TLS protocols.
- Nodvard KI can use OpenAI-compatible providers besides Ollama, with a fallback model and a connection test.
- Voluntary usage data in three levels, off by default, with a log of what was sent and a delete button.
- Docker: the images tab shows the total size and removes unused images without a name after approval.

### Security

- Deck signs every request to the update helper with a key per installation; the helper also requires the release
  approval and rejects missing, forged, repeated and expired signatures.
- The release signing tool rejects redirects from ghcr.io so registry credentials cannot reach another destination.
- Image builds run the Debian upgrade again when `APT_REFRESH` changes, so each release picks up current Debian security updates.
- Component list (SBOM) and provenance for every version.
- Compose changes to a service that already has docker.sock or privileged rights stay a high-level approval; the
  Compose templates run without root and with a read-only root file system; stacks from Git read their environment
  files in a separate process with fixed limits.
- Login: after 30 wrong passwords in five minutes, further attempts are blocked only from foreign networks, so nobody
  can lock you out of your home network from the internet. The API rejects unknown fields and wrong JSON types.
- SSH access only with an unambiguous target; a pause after three rejected SSH logins (30 minutes to 6 hours).

### Fixed

- Nodvard Dock answers HEAD on released GET routes, including `/api/v1/health`.
- Backups: without backups the overview shows a grey notice instead of a green success.
- Docker: results and rollbacks survive aborts and restarts; the deletion protection for stack folders also applies
  across links.
- Files: incomplete partial downloads are detected as errors.
- Virus scans, background checks and resumed tasks run with matching access contexts instead of being skipped silently.

### Changed

- Phone layout: overview, Proxmox, Synology, backups, registries, Shield packages, inventory and documents show cards;
  stack cards show the most important buttons and a more menu.
- Docker: missing stack values can be entered directly; stopping a stack offers to keep the containers.
- Update centre: the search is at the top, the guide for updating by hand opens on demand.

## [0.13.0] – 2026-11-05

Docker expansion, a phone-friendly interface and stricter security. Nodvard Dock ships as its own Docker-only edition.

### Upgrade notes

- Run the server setup command once more on every server: sudo now starts the Nodvard Deck helper scripts only in
  the exact version that arrived during setup (not with sudo-rs, the default from Ubuntu 25.10). Servers keep working
  until then.
- Log in again if you updated from a version before 0.6.2 or did not reload Deck since: the browser login now uses only
  the Nodvard Deck cookie.
- Git servers on your own network (for example Gitea): enable "Git-Server im eigenen Netz erlauben" in the Docker
  module settings under "Erweitert". Behind a proxy, Deck fetches from numeric addresses only; add named Git servers to
  `NO_PROXY`.
- Old variable names in `deploy/.env`: `deploy_pi.sh` renames `LATTICE_*` to `NODVARD_DECK_*` on the target host
  and keeps a copy of the file. Rename them yourself if you deploy by hand.

### Added

- Docker: create networks and connect or disconnect containers, pull images by name and tag, save your own stack
  templates, scheduled checks for new commits in Git-backed stacks.
- Updates: a found security update is reported once in red and as a push message; the owner can approve automatic
  security updates with password and second factor; each new version shows what kind of changes it brings.
- Push messages about security updates can be switched on or off per kind and get their own priority.

### Security

- Stricter content security policy for the web interface; uploaded SVG logos keep their colours, oversized or overly
  styled logos are rejected with a clear message.
- Helper scripts are pinned by checksum in the sudo rule; the Shield helper is shipped with the setup again.
- Git-backed stacks resolve the server name first and connect only to that address; the plain-HTTP warning also appears
  behind a local proxy; responses with credentials are no longer cacheable; changed secrets apply at once in all modules.

### Fixed

- Phone layout: Docker, Shield, inventory, game servers, messages, actions, files and the overview show cards instead of
  cut-off tables; the browser bar no longer hides the end of a page.
- Proxmox guests show CPU, memory and uptime instead of dashes and keep the console button; nodes and LXC containers show the disk; invalid metrics
  affect only the server concerned.
- Nginx Proxy Manager lists an expired certificate once, with the time since expiry.
- Update centre: approved updates stay installable while older version data loads slowly; switching between stable and
  beta does not repeat security notices.
- Nodvard Dock shows its own name everywhere, locks unavailable features even on direct calls and checks for its own
  image.

### Changed

- Login page with field-level errors and better keyboard support; containers can be sorted by state, status, CPU or
  memory; CPU clock with average, minimum and maximum; service
  pages with buttons instead of links; collapsed time zone list; shorter setup command; immutable systems such as
  Bazzite get instructions instead of an error; new guides for first setup, Tailscale and Nodvard Dock.

## [0.12.1] (2026-11-02)

### Upgrade notes

- New SSH host keys require confirmation, including on existing installations. For an unknown server, select
  "Verbindung prüfen" (check connection) and confirm its fingerprint. Already known servers keep working.

### Fixed

- The update centre distinguishes held-back and locked packages from installable updates and explains the next step.
- Security updates leave held-back, locked and phased packages untouched, never remove other packages and check the
  server again before installation.
- Ubuntu phasing shows an explicit status when its check is pending or unavailable.

## [0.12.0] – 2026-10-31

Docker stacks from Git, Fail2ban in Nodvard Shield and tighter limits for modules and logins.

The web interface is in German only for now, so names of buttons and pages are given in German as they appear, with a
translation in brackets.

### Upgrade notes

- Servers that get root rights only through helper scripts: run the setup command again. Until then, Nodvard Shield
  blocks actions that need root on those servers. Servers with a full sudo rule or root login need no action.
- Rename `LATTICE_*` variables to `NODVARD_DECK_*`. In the `.env` file next to the Compose file: `LATTICE_PORT` →
  `NODVARD_DECK_PORT`, `LATTICE_DNS_1` → `NODVARD_DECK_DNS_1`, `LATTICE_DNS_2` → `NODVARD_DECK_DNS_2`.
- Remove the old full sudo rule `<user> ALL=(root) NOPASSWD: ALL` where the overview suggests it. The release notes and
  the setup guide, section 6, show how.
- Check third-party extensions and your own scripts: the Python packages `lattice` and `lattice_sdk`, the classes
  `LatticeExtension` and `LatticeError` and the entry point group `lattice.extensions` are gone. Change `import lattice`
  or `python -m lattice.…` to `nodvard_deck`, and `window.__lattice` to `window.__nodvardDeck` in extension interfaces.
- No database migration.

### Added

- Docker: a stack that Deck manages (created in Deck or adopted with “Übernehmen”) can use a Git repository as its
  source (`https://` only).
- Docker: before applying, you see which files would be new or changed, including the Compose diff and hints about
  anything that does not come from the repository.
- Docker: changes from Git are applied after a confirmation and an approval (“Freigabe”), with the permissions of the
  stack folder's owner.
- Docker: if Compose rejects the new files, the previous state is restored immediately.
- Docker: “Zurück zum Stand davor” (back to previous state) restores the files from before the last apply and only
  removes files Deck wrote itself that nobody has changed since.
- Docker: Deck never replaces existing environment files such as `.env`, and only removes one it created itself when you
  use “Zurück zum Stand davor” (back to previous state).
- Docker: only the services named in the approval are restarted, and “Jetzt neu starten” (restart now) handles any
  others with its own approval.
- Docker: after a restart, Deck checks that the services keep running, including ones that were stopped before.
- Docker: stack volumes can be backed up before applying, which stops the services using them during the backup.
- Docker: those backups are restored in the Stacks tab under “Sicherungen” (backups).
- Docker: Git credentials for private repositories, with the token kept in the vault (“Tresor”) and only sent to the
  server it is for.
- Nodvard Shield: the intrusion protection shows the addresses Fail2ban has banned on each server, and you can unban
  them or ban addresses yourself.
- Nodvard Shield: your browser's IP address and the address Deck uses to reach the server cannot be banned, so nobody
  locks themselves out.
- Nodvard Shield: the update centre shows how many Ubuntu updates are held back by phased rollout, with a short
  explanation.
- Nodvard Shield: “Alle einspielen” (install all) only installs those updates once the server's turn comes, and the
  confirmation points this out beforehand.
- Server setup: “Volle sudo-Regel entfernen” (remove full sudo rule) under “Erweitert” (advanced) checks every helper
  script before and after, and restores the rule if anything breaks.
- Servers: the new option “Volle sudo-Regel gewollt” (full sudo rule wanted) is for people who run their own sudo
  commands through Deck.
- Settings: a hint when the owner logs in through a home network proxy that is not listed as trusted, because without
  that entry Deck cannot see the real addresses.

### Changed

- First setup: two-factor login can be skipped with “Später einrichten” (set up later), even after starting it.
- Modules: a module that crashes on start shows the reason and offers “Neu starten” (restart) and “Ausschalten” (turn
  off).
- Updates: the “Updates” card shows whether a new version is approved and whether your update helper checks approvals
  itself.
- Update helper: its Compose file is attached to every release and names the checksum of the verified helper.
- sudo: “Verbindung prüfen” (check connection) and the overview flag a full sudo rule that is no longer needed and link
  to the right setup command.
- Backups: if Deck cannot write to the backup folder, “Einstellungen → System” (Settings → System) shows the user, the
  folder's owner and the command to fix it.
- Backups: in that case, push notifications and job logs also say where to find help.
- Pi-hole and Nginx Proxy Manager: when unreachable, they explain in plain German why and what to do next, instead of
  showing an English error message.
- Home page: widgets only show buttons you are allowed to use.
- Home page: the owner sees which `LATTICE_*` settings are still in use and what they are called now.
- Logins: logins that expired or ended long ago are deleted every night, including their address and browser.
- Audit log: when a module proposes an action on behalf of the AI, a schedule or a person, the entry also names the
  module.
- Interface: Deck recognises a new version of its start page by its content instead of its file size and modification
  time, and allows exactly its inline scripts right away.
- Interface: only the Nodvard Deck names are used, so a browser tab opened before the update needs one reload when it
  first opens a module page (the page offers a button).
- Licences: the third-party licence list names the chosen licence for dual-licensed packages and includes the image's
  operating system packages.
- Docs: the setup guide has a table of what the helper scripts may do as root, and the file watcher section says what
  root reads from watched files.

### Deprecated

- `LATTICE_*` environment variables still work in 0.12 and will be removed in one of the next versions, 1.0 at the
  latest.

### Removed

- The Python packages `lattice` and `lattice_sdk`, the classes `LatticeExtension` and `LatticeError` and the entry point
  group `lattice.extensions`: extensions that use them are no longer loaded, and the extension list shows which ones,
  why and what helps.
- Extensions whose interface uses the old names no longer show their page until their author ships a new version.
- Your own scripts with `import lattice` or `python -m lattice.…` must be changed to use `nodvard_deck`.

### Fixed

- Overview: with many widgets it now loads reliably instead of failing with a database error after half a
  minute. Thanks for the report!
- Vault: a new password, token or key now takes effect immediately for qBittorrent, Synology DSM, Pi-hole, Nginx Proxy
  Manager, Home Assistant, Jellyfin, Plex, Nextcloud and Uptime Kuma, and a pause after a rejected login ends right
  away. Before, depending on the module, the old values stayed in use for up to 30 minutes or until someone saved the
  settings or pressed “Verbindung testen” (test connection).
- Pi-hole and Nginx Proxy Manager: “Verbindung testen” (test connection) logs in again every time, so a wrong new
  password shows up.
- Approvals: expired approvals are labelled “Abgelaufen” (expired) and can only be dismissed.
- Docker: a server tagged both “docker” and “docker-bedienen” counts as a full Docker server.
- Docker: setup, “Verbindung prüfen” (check connection) and the overview now report a missing Docker helper script as a
  problem.
- Docker: “Verbindung prüfen” and the overview now show correctly that an older Docker helper script keeps working until
  the setup command runs again.
- Docker: on a server that lost its “docker” tag, image updates, stack actions, Portainer migration and registry login
  now say why instead of just “Kein Docker-Host.” (no Docker host).
- Docker: if a volume restore aborts before the data swap, Deck starts the stack again and removes the half-extracted
  folder.
- Docker: if a stack stays stopped after such an abort, a message gives the reason and the next step.
- Docker: an unexpected registry response only makes that image uncheckable, not the whole server.
- Helper scripts: for an ACL on the helper script folder, setup now suggests `setfacl -b` followed by `chmod g-w`
  (`setfacl -b` alone was not enough).
- Nodvard Shield: files with permissions such as 044 or 000 can be restored from quarantine again (on servers with
  helper scripts only, after running the setup command again).
- Synology DSM: Hyper Backup integrity checks no longer show up as errors.
- Server setup: if you disabled Deck's key on a server with a leading `#`, running the setup command again puts back a
  working key.
- Jobs: the nightly cleanup of old job runs no longer stops on an unusable file name from a restored backup.
- Display: Docker stacks with many buttons wrap, dates and times are always in German, and the wording of inventory and
  proxy hints is fixed.

### Security

- Updates: Deck only offers “Jetzt aktualisieren” (update now) for versions approved at their release with the
  project's signing key.
- Updates: a current update helper verifies the signature of that approval itself and rejects a wrong one. Until 1.0
  the helper also accepts a request without an approval, for example from an older Deck version; from 1.0 the
  signature is mandatory for every update.
- Updates: with a current update helper, “Jetzt aktualisieren” (update now) installs exactly the version the update
  check verified.
- Updates: if the update has changed since, the button downloads nothing and asks you to check for updates again.
- Logins: access tokens stop working immediately on logout, on password change (for the other logins) and when an
  account is deactivated and activated again, instead of up to 15 minutes later.
- Logins: after 10 failed logins for one user name within 24 hours, each further attempt from the same network waits
  twice as long as the previous one, up to 5 minutes, and you get an alert.
- Logins: the throttling applies per network, so you can still log in right away from your home network, a VPN or any
  other network.
- Logins: against attackers with very many addresses, a long password and two-factor login still help.
- Browser: camera, microphone, location and other devices Deck never needs are blocked.
- Browser: other sites can no longer embed Deck, except for the logo, icons and the reachability check.
- Browser: the interface only loads images, data and connections from its own server, and the browser now blocks other
  addresses instead of only reporting them.
- Modules: database access only reaches each module's own tables, not accounts, the vault or the audit log.
- Modules: a module only gets a vault secret with the right for that exact secret, not even indirectly, and never the
  accounts' two-factor keys.
- Modules: from the dashboard settings, modules only read the time zone and maintenance window, not for example the
  approval rules or the list of trusted proxies.
- Modules: a module limited to certain address ranges can no longer get around that through host names.
- Modules: only the proposing module and modules allowed to run commands learn which command an action ran.
- Modules: the audit log only names a person as the actor if they were actually involved.
- Modules: an extension that wants to take over the data of a removed module needs an admin's permission under
  “Einstellungen → Erweiterungen” (Settings → Extensions).
- Helper scripts: they are only installed in folders that nobody but root can write to, not even a group.
- Helper scripts: if the folder is too open, setup names the reason and the fix, and “Verbindung prüfen” (check
  connection) warns about servers already set up.
- Docker: a proposed action no longer runs once the server has been switched to “Nur bedienen” (operate only), except
  starting, stopping and restarting containers.
- Docker: a proposed Docker action no longer runs on a server that is no longer tagged as a Docker server.
- Docker: after running the setup command again, “Nur bedienen” (operate only) always uses Docker on the server itself,
  even if root points to a different Docker daemon there through `DOCKER_HOST` or a Docker context.
- Nodvard Shield: without the helper script, a file is only quarantined if ClamAV reports it again at that moment.
- Nodvard Shield: restore only puts a file back where it was, with its old permissions, also without the helper script.
- Nodvard Shield: the confirmation and approval for a restore say “an den hinterlegten Ort” (to the stored location),
  and the result names where the file actually went.
- Nodvard Shield: files quarantined with Deck 0.8 or older have to be put back or deleted by hand, because their
  original location is unknown.
- Nodvard Shield: managing incidents requires the `soc.manage` right, and with only `soc.read` they stay readable.
- Backups: the user ID and fix command for a failed backup only appear under “Einstellungen → System” (Settings →
  System), not in logs and notifications.
- Dependencies: document text recognition (Tesseract) gets the latest security updates with every release.
- Dependencies: the bundled Git library is up to date and no longer crashes on deliberately broken Git data.

## [0.11.1] – 2026-10-24

Security update: narrower rights during server setup and protection against modified backups.

- **Security:** if no enabled module needs root, the "root without password" option no longer sets up sudo (previously
  full sudo). Helper scripts are only placed in folders that nobody but root and the root group can write to,
  including extended ACLs. A Deck key already present without restrictions gets them during setup. Documents,
  inventory images, job run output and the Shield quarantine only use files where Deck stores them, so a modified
  backup cannot make Deck read, move or delete other files; the document preview only shows PDFs and images. Pages
  only run scripts served by Deck. A disabled job can no longer be started through the API. Docker registry login
  approvals are bound to the proposed user name, and a volume restore checks the archive is still the verified one.
- **Fixed:** "Check connection" no longer asks for sudo when no module needs root; an expired proposal is logged when
  someone approves it; Docker restore, backup list, Portainer migration, registry list and file manager fixes.
- **Note:** no database migration. On older Debian, where the group "staff" can write to `/usr/local`, run
  `chmod g-w /usr/local /usr/local/lib` as root before setting up a server with helper scripts only.

## [0.11.0] – 2026-10-23

Editable home page, Nodvard Dock as a ready-made image and setup with helper scripts only.

- **New:** widget groups on the home page that can be collapsed and show a dot when something needs attention, and an
  edit mode for position, height, width, group and group names.
- **New:** Nodvard Dock is published as `ghcr.io/nodvard/dock` (amd64, arm64). Private Docker registries with
  credentials in the vault and a "Registries" tab per server; volume backups of a stack can be restored (after
  checking archive and free space) and deleted.
- **New:** Docker mode "Operate only" (tag `docker-bedienen`): list, start, stop and restart containers and read their
  logs without adding the login user to the docker group, through the fixed helper script `docker-root`; no stacks,
  images, deleting or console there. "Check connection" warns if such a server's login can still do everything.
- **New:** Synology DSM (beta) supports several devices with their own name, account, password and certificate; an
  existing setup is taken over automatically.
- **New:** custom port ranges per program in intrusion detection, capped at 1000 ports unless marked as wide.
- **Security:** new servers get only the helper scripts' narrow sudo rules when those are enough, full rights stay
  available under "Advanced"; the helper folder check includes ACLs and new users' groups. Updated Pillow, certifi
  and markdown-it. The "Operate only" helper checks every call itself. Duplicate short names in module settings no
  longer send a password to another entry's address. Docker hides transformed variable values in errors.
- **Improved:** "Check connection" recognises helper-only servers and keys rejected by Dropbear; one alert for a
  degraded Synology pool with a failed volume; Docker volume backups record their volumes.
- **Fixed:** password setup, Shield updates and audit on Dropbear servers (DietPi); a Proxmox node that stops
  answering for 4 minutes no longer counts as online; random DNS ports of Pi-hole and similar services; many Shield,
  Docker and Synology fixes; no tracebacks on shutdown during scheduled tasks.
- **Note:** one database migration (home page groups), applied automatically.

## [0.10.0] – 2026-10-18

Docker stacks, Synology DSM (beta) and servers grouped by type.

- **New:** a "Stacks" tab in the Docker module. Stacks can be adopted, applied, stopped, taken down, edited as text or
  as a form (validated by Compose, with a diff, approval and the last 20 versions), created from a template, updated as
  a whole with an automatic rollback (except for databases) and an optional volume backup, and deleted. Stacks from
  Portainer move into their own folder under the same name, and a container started without Compose can be turned
  into a stack.
- **New:** container logs with a time range, search and download; the container list filters by server, stack and
  state and counts how often Docker restarted a container on its own.
- **New:** Synology DSM module (beta, read-only) with model, DSM version, load, volumes, storage pools, disks, updates
  and Hyper Backup tasks, three widgets and alerts when a pool, a disk, the temperature or a backup is not okay.
- **New:** servers are grouped into physical servers, VMs and LXC containers; a guest deleted in Proxmox is marked and
  can be removed with one click, and the overview points out servers that should be set up again for narrow
  permissions. "About Nodvard Deck" has a "Community and credits" section.
- **Security:** app tiles, search, widgets and module pages only open real web addresses. Errors from a broken .env
  file no longer quote its content, which can contain a password.
- **Improved:** widgets are as tall as their content, hide when their module isn't set up yet and look calmer. Docker
  shows when it runs in an LXC or VM and allows one change per stack at a time. Synology DSM works with older and newer
  DSM versions and can be pinned to its certificate. The installation guide covers many more platforms.
- **Fixed:** guests switched off in Proxmox no longer count as faults; pages fit at half screen width; detected apps no
  longer show twice and app addresses with a sub-page work. Nodvard Shield no longer reboots a server after a failed
  update, keeps file-watcher confirmations, keeps checking a slow quarantine move and handles a real-time watcher that
  fails to start. Helper script messages are no longer cut off, charts with many or invalid values work, and new
  database IDs are real UUIDs.
- **Note:** no database migration in this release. The ready-made Nodvard Dock image (`ghcr.io/nodvard/dock`) is only
  published from 0.11.0 on; until then it can be built from `deploy/nodvard-dock/`.

## [0.9.0] – 2026-10-16

A new look, Docker as its own module, a vault page and new integrations.

- **New:** a calmer look with three themes (classic light, plain dark as the default, pro dark) and a
  fourth one, "Bisher", with the look up to 0.8. After the update Nodvard Deck asks once whether you
  want to keep the new look; the choice applies to your account on every device. Admins can add
  their own CSS under *Settings → Appearance*.
- **New:** Docker is a module of its own (formerly "Service Matrix"). Per server it shows images,
  volumes and networks with their size and the containers using them; anything unused can be
  removed after approval.
- **New:** Pi-hole and Nginx Proxy Manager are modules of their own with their own pages. Settings,
  tiles, credentials and open suggestions move over by themselves. Pi-hole adds the most active
  clients, updating block lists and allowing or blocking a domain.
- **New:** read-only beta modules for Home Assistant, Jellyfin, Plex, qBittorrent, Uptime Kuma and
  Vaultwarden, each with a page and a tile, plus a Nextcloud tile with version, updates, storage
  and load.
- **New:** a "Vault" page under Settings lists all stored passwords, keys and tokens with their
  expiry date and what uses them, with reminders 14 and 3 days before a token expires.
- **New:** Nodvard Shield checks whether a server is suited for real-time virus scanning and can
  switch it on after approval (no button in the interface yet). A server that always runs warmer
  can get its own temperature limit.
- **Security:** Nodvard Shield and Server status bring their own small helper, each with a narrow
  sudo rule. Quarantine, updates, scans, audits and service restarts use it once it is installed on
  the server, and it is only called if it is exactly the shipped version. Replacing or deleting
  stored credentials needs your password and, with two-factor login on, the code. Only the owner
  can change how independently Nodvard Deck acts. Logo and favicon only come from Nodvard Deck
  itself, and images from other addresses in Markdown tiles show as links. Nextcloud files in the
  file manager are for admins only, and every access is logged. Other sites can no longer embed
  Nodvard Deck, and outgoing links no longer reveal which page was open. Image update checks no
  longer send the names of self-built images to Docker Hub. Lists return at most 1000 entries per
  request, the emergency page is local-only by default, and the backup script on the server
  encrypts when a backup key is set.
- **Improved:** the overview shows the servers in a table with load bars. The installation guide has
  one expandable section per way: command line, Portainer and Raspberry Pi. After Nodvard Deck
  restarts during an update, the update center shows the real result. File manager uploads are
  limited to 10 GB, with a clear message when the target is full. A temperature warning needs two
  hot readings in a row. Without its own setting, the container uses the host's name server.
- **Fixed:** a line break in "Watched files" no longer stops intrusion detection and the file
  watcher. Shield messages no longer repeat the event type. The metric history is stored reliably
  with several servers. "Test connection" in Uptime Kuma really asks again. The operating system is
  detected on regular servers too, not only on the Raspberry Pi.

## [0.8.0] – 2026-10-12

Proxmox in one step, an Apps page, the inventory as a homelab builder, and security updates.

- **New:** connect Proxmox in one step: enter address and password, Nodvard Deck sets up the rest
  and remembers the certificate. Alerts for nearly full Proxmox storage, missing recent backups,
  degraded ZFS pools and hot disks. Restore a guest from a backup as a copy, with a summary and
  checks before anything is created.
- **New:** an "Apps" page with all tiles in one place, folders and drag and drop, plus suggestions
  from Nginx Proxy Manager and detected containers. The address behind "Open" can be set per container.
- **New:** the inventory as a homelab builder: manufacturer, model, serial number and product link
  per device, build projects with what has been spent, racks with height units, reading the parts
  of a Linux server, and importing an order list (for example your Amazon order history). Documents
  can be attached to inventory items and picked up from a Nextcloud folder.
- **New:** push notifications also via Telegram, Discord, Gotify, Pushover, Matrix, Slack and
  Mattermost, with a minimum level. Servers can be set up once with a password instead of a command
  on the server. A shell into running containers, a file viewer and "important places" per server.
- **New:** the vault shows which module, server or account uses a secret and when it was last
  used, with an optional expiry date.
- **Security:** script IDs from requests can no longer point outside the script store. SVG uploads
  and Nextcloud (WebDAV) answers are read with a hardened XML parser. Checking a crafted backup
  before a restore always finishes quickly. Proxmox errors no longer show internal details in the
  browser. The password for server setup only goes to a host whose key or certificate is confirmed.
  With two-factor login on, changing your password needs the code; the login lockout counts IPv6
  addresses per /64 network; only the owner can change trusted proxies; extensions can only replace
  their own vault entries. Build tool dependencies updated.
- **Improved:** a clearer Proxmox page, picking servers by tiles, a Shield score that also counts
  open security updates, Fail2ban and SSH settings, restarts that are checked to keep running, and
  clearer module names ("Proxmox backups", "Push notifications", "Server status").
- **Fixed:** lists that fail to load show the reason and "Try again" instead of looking empty. App
  tiles open the right address. The Shield score no longer drops during a scan. A backup with
  warnings no longer counts as failed.

## [0.7.0] – 2026-10-07

Update helper, Shield under its own name and more protection.

- **New:** an optional update helper (switched on with its own Compose file). With it, the owner
  installs future versions from Settings → System → Updates with password and two-factor code,
  follows every step, and goes back once within 7 days if needed. A new version that does not
  start is rolled back automatically. The first update by button is the step from 0.7.0 to the
  next version.
- **New:** "Propose all updates" and "Propose all security updates" in the Nodvard Shield update
  center, each still approved under "Actions".
- **Security:** turning off two-factor login and creating new recovery codes need password and
  code; with two-factor on, downloading and restoring a backup need the code too. The lockout after
  wrong codes survives a restart. User accounts, autonomy, blocked commands and maintenance windows
  are written to the audit log. Extensions follow no redirects and cannot write the core's own
  audit entries.
- **Fixed:** redirects and unexpected answers from Pi-hole, Nginx Proxy Manager, ntfy, Nextcloud,
  Proxmox and the AI server show a clear sentence instead of raw text or a false "works". The
  hardening audit also finishes on servers where Lynis needs more than an hour, shows "running
  since …" right away and never starts twice. Ignored or restored findings stay out of quarantine.
  Scripts keep `$HOME`, `$(date)` and similar, and a failed scheduled run counts as failed. Broken
  schedules can no longer be saved and no longer stop Shield or Scripts. Automatic updates restart
  the dashboard's own server last.
- **Improved:** Nodvard Shield uses `shield` as its internal name; old links, settings and
  findings keep working, and extensions can be renamed later without losing data. Names instead
  of internal IDs on the actions page, in notifications and in the audit log.

## [0.6.2] – 2026-10-02

Security and polish release.

- **Security:** fixes from a full security review:
  - Files on servers (SSH) only for users who may run commands on servers. File access, actions
    and failed logins land in the audit log; login names that do not exist are never stored in
    plain text.
  - Commands and output of actions only for users with server rights. The live connection
    re-checks account, session and rights and ends with its token.
  - Two-factor codes and login steps are single-use, with a per-account lockout; setting up 2FA
    asks for the current password. Deactivating an account or changing a password signs it out
    everywhere, terminal and console included.
  - Extension routes require a login by default; extension secrets are bound to their target
    address. Console and extension requests never follow redirects or use proxies from the
    environment.
  - Request size limit (1 MiB, with separate limits for uploads), SVG logos checked and served
    sandboxed, hardened rescue page, backups no longer carry Git settings, hardened image
    (code owned by root, data readable only by its owner).
  - The AI container watch only ever proposes a fixed container restart.
  - New installations ask you to confirm the fingerprint of a new server before any password
    or key is sent.
- **Fixed:** `backup.sh`/`restore.sh` work with sudo, with a lock and a safe swap; "Retry" on
  Proxmox backups keeps the job's retention; copying a file onto itself no longer empties it;
  quarantine restore follows no links; the virus-scan watcher no longer skips files silently;
  update check with reason and catch-up; no port alarms for random ports; the Pi deploy script no
  longer rolls back after a database migration.
- **New:** scheduled scripts can run without a click (per script, owner or admin only, ends with
  any change); new SSH logins are called `nodvard`; clearer error pages and hints; Nodvard Shield
  explains the next step and its terms; a server only turns green after a real login.

## [0.6.1] – 2026-10-02

- **Fixed:** every SSH connection failed in the Docker image with "Permission denied: '/root/.ssh/crt'"
  (the service ran as its own user but with root's home folder). Server pages, Service Matrix,
  Nodvard Shield and the file manager reach your servers again.
- **Security:** the antivirus scan can no longer be tricked by crafted file names.
- **New:** update check under Settings → System → Updates (daily, can be switched off), with a
  "What's new?" link to this changelog.
- The whole interface now uses informal German ("du"); API documentation only for signed-in admins
  or in development mode; a missing extension stays enabled; more complete third-party license notices.

## [0.6.0] – 2026-10-01

First public beta.

- **Set up without code:** published container image (`ghcr.io/nodvard/deck`), setup
  assistant with time zone, module choice and two-factor login, "First steps" card, empty
  states with next steps, demo data you can remove with one click.
- **Servers & access:** add servers in the web interface, Nodvard Deck generates the SSH key
  and shows a one-line setup command, "Test connection" explains what is missing, regular
  reachability checks with alerts.
- **Backup & restore:** encrypted backups (manual, scheduled, download), restore in the web
  interface or during setup, automatic copy before every database migration and a rescue
  page if a start fails, recovery codes and emergency commands for lost logins.
- **Custom apps:** your own tiles and links on the dashboard, next to discovered containers.
- **Monitoring:** disk-usage and temperature warnings, CPU/RAM/disk cards in the cockpit,
  Nodvard Shield incidents survive restarts and name the cause determined by the system.
- **Module settings:** "Test connection" for every module, secrets editable in place.
- **Renamed to Nodvard Deck:** packages `nodvard_deck`, SDK `nodvard_sdk`, extensions
  `nodvard_deck_ext_*`, environment variables `NODVARD_DECK_*`. Old names keep working.
- Project documents for the public release: PolyForm Noncommercial 1.0.0 license (source available,
  free for noncommercial use, commercial use only with permission), third-party licenses, README in
  German and English, contribution guide, security policy, code of conduct, English guides.

## [0.5.0] – 2026-09-30

- Apply container image updates from the Service Matrix with a preview, automatic health
  check and a kept backup image for rollback.
- Many fixes across the web interface and backend.

## [0.4.0] – 2026-09-30

- Image update check for Docker containers with optional daily push notification.
- New Nodvard Shield options, readable "proposed by" names in the gate, maintenance windows
  also mute watcher alerts, in-app changelog, many fixes.

## [0.3.0] – 2026-09-30

- Approved actions run in the background; updates keep running on the server even if the
  connection drops.
- Bulk approval in the gate, graceful VM/container shutdown, service restart, editable
  server tags, secret script parameters are no longer shown in plain text.

## [0.2.0] – 2026-09-29

- Security hardening: command injection in Nodvard Shield closed, login rate limiting, sessions
  revoked on password change.
- Reliability fixes across core and extensions, Network extension (Pi-hole, Nginx Proxy
  Manager), first-setup and Proxmox token guides.

## [0.1.0] – 2026-09-26

- First version: core with dashboard, server pages, approval gate, users and 2FA, audit
  log, secrets vault, web terminal and file manager, plus extensions for Proxmox VE,
  backups, Docker, Linux systems, security (Nodvard Shield), game servers, scripts, documents,
  inventory, Nextcloud and ntfy.
