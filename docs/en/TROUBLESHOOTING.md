# Troubleshooting

Nodvard Deck is licensed under PolyForm Noncommercial: source-available, free for personal use. Below are 34 frequent issues during initial setup and everyday operation with symptoms, causes, and solutions.

## 1. Setup code not found
* **Symptom:** Opening the setup wizard at `/setup` prompts for an initial setup code that is not displayed on the web interface.
* **Cause:** Nodvard Deck generates this code randomly on the very first boot to prevent unauthorized initial claims and writes it exclusively into the container log.
* **Solution:** Inspect the container logs via `docker compose logs nodvard-deck` or inside your container management interface to locate the framed code string.

## 2. Port 8080 already allocated
* **Symptom:** Starting the container terminates with an error stating that port 8080 is already allocated or the address is in use.
* **Cause:** Another process on the host machine already binds port 8080, which is common on storage devices such as QNAP NAS management interfaces.
* **Solution:** Create a `.env` file containing `NODVARD_DECK_PORT=8081` or change the port mapping definition in your compose file to `8081:8080`.

## 3. SSH key rejected
* **Symptom:** Host connection testing fails during authentication with a message stating that the remote server rejected the provided key.
* **Cause:** The public key has not yet been appended to `~/.ssh/authorized_keys`, or an alternative server like Dropbear rejects standard restriction options.
* **Solution:** Execute the setup command shown in the host access settings directly on the target machine to install the key with matching daemon options.

## 4. Missing root privileges / sudoers rule absent
* **Symptom:** Administrative actions like quarantine handling, service restarts, or package upgrades fail with a message stating that root privileges and non-interactive sudo are missing.
* **Cause:** Nodvard Deck connects under a non-root account and lacks the specific passwordless sudo rule required to invoke the helper utilities.
* **Solution:** Run the server setup command again with the root privileges checkbox enabled so that the necessary checksummed sudoers rules are placed into `/etc/sudoers.d/`.

## 5. Docker socket permissions / missing docker group
* **Symptom:** The Docker module cannot inspect or manipulate containers on a managed host even though the `docker` tag is properly set on that server.
* **Cause:** The configured user is not a member of the local `docker` group, or a Proxmox unprivileged LXC container lacks nesting and keyctl features.
* **Solution:** Re-run the host setup script with the docker group option checked, or configure `nesting=1` and `keyctl=1` within the Proxmox container options.

## 6. Outdated root helpers after update
* **Symptom:** Under Settings → System → Updates the update helper reports `not ready`, or host access tests flag helper scripts as outdated in yellow.
* **Cause:** A newly deployed release of Nodvard Deck expects updated helper scripts with refreshed checksums or a newer update helper container build.
* **Solution:** Pull the newest update helper image in your compose file and re-run the setup command on each affected host.

## 7. Proxmox token rejected or missing permissions
* **Symptom:** The Proxmox module reports `HTTP 401: Proxmox rejected access` or `HTTP 403: The token lacks a permission for this request`.
* **Cause:** The token ID or secret was entered incorrectly, or the assigned Proxmox role lacks required read permissions like `VM.Audit` for querying guests.
* **Solution:** Save the correct token secret in the extension settings and verify that the corresponding Proxmox role possesses all necessary permissions on the target path.

## 8. Incorrect timezone configuration
* **Symptom:** Scheduled routines such as the morning briefing, database purges, or maintenance quiet windows execute at unexpected local times.
* **Cause:** The timezone selection was skipped during initial setup or configured with an incorrect region.
* **Solution:** Navigate to Settings → System, select your actual geographical location from the timezone picker, and save the form.

## 9. Reverse proxy misconfiguration and redirects
* **Symptom:** The interface continuously displays an insecure connection warning banner, or module connections fail with an error regarding unexpected redirects.
* **Cause:** An upstream reverse proxy fails to pass forwarded HTTPS headers, or issues HTTP redirects that Nodvard Deck rejects for security reasons.
* **Solution:** Add the proxy IP under Settings → System → Trusted Proxies and configure all module URLs using their direct HTTPS destination address.

## 10. Mobile app / ntfy push notifications absent
* **Symptom:** No push notifications arrive on the phone despite active status reporting or generated briefings.
* **Cause:** The topic subscribed in the mobile ntfy app does not match the channel setting, or the minimum priority filter suppresses informational alerts.
* **Solution:** Scan the QR code displayed inside the notification settings using your smartphone camera and verify delivery with the test message button.

## 11. Host key unconfirmed or changed
* **Symptom:** SSH operations stop with an error indicating that the server key is not yet confirmed or has changed.
* **Cause:** Strict host key validation requires confirmation of any new key fingerprint, or a server reinstall generated new identity keys.
* **Solution:** Verify the new fingerprint independently (for example directly on the server console). Then forget the server's old key under "Server keys", click Test Connection and confirm the new key. As long as the old key is stored, the new one cannot be confirmed.

## 12. Locked out / lost password or 2FA
* **Symptom:** Access to the administrative owner account is completely blocked due to forgotten credentials and lost authenticator codes.
* **Cause:** Login credentials and the set of ten emergency recovery codes are no longer accessible.
* **Solution:** In the folder with the Compose file on the Docker host: `docker compose exec nodvard-deck python -m nodvard_deck.admin list-users` shows the user names; then `docker compose exec nodvard-deck python -m nodvard_deck.admin reset-password <username>` or `docker compose exec nodvard-deck python -m nodvard_deck.admin disable-2fa <username>`. The commands run inside the container, not on the host.

## 13. Rescue mode active / dashboard does not start
* **Symptom:** Following an update, the browser displays a white rescue page returning status 503 instead of the expected application.
* **Cause:** A database schema migration failed, storage space was insufficient for the pre-migration backup, or the database is newer than the container image.
* **Solution:** Obtain the rescue code from the container log and log into the rescue page. Out of disk space: free up space and choose "Retry". Failed migration: start the previous image version (reset the tag in the Compose file, `docker compose up -d`). The "Restore pre-update state" button only exists when the data comes from a newer version and a rollback copy is available.

## 14. File permissions on NAS `/app/data` denied
* **Symptom:** The container crashes on startup with a log entry stating that ownership on `/app/data` could not be set.
* **Cause:** A bind-mounted folder on a network share or NAS access control list denies write and ownership permissions to container user UID 1000.
* **Solution:** Switch to the standard `nodvard-deck-data` Docker volume or adjust file ownership and permissions on the host directory to allow UID 1000 write access.

## 15. Server unreachable / connection timeout
* **Symptom:** The terminal, file browser, and background metrics report a timeout, connection drop, or missing network route.
* **Cause:** The target device is turned off, a firewall blocks the configured SSH port, or the stored IP address contains a typo.
* **Solution:** Check the host address under Servers & Access and verify that the target system is reachable and listening on port 22.

## 16. Proxmox certificate rejected
* **Symptom:** Proxmox communication fails with an error indicating that the server certificate is not accepted or changed.
* **Cause:** Proxmox generates a self-signed TLS certificate whose fingerprint has not been approved within Nodvard Deck.
* **Solution:** Navigate to the connections tab in the Proxmox extension, open the certificate dialog, and confirm the displayed fingerprint.

## 17. Rate limit active after repeated attempts
* **Symptom:** Login or code input gets temporarily blocked with an error warning about too many attempts or concurrent sessions.
* **Cause:** Internal brute-force protection throttles repeated failed attempts for setup codes, passwords, or TOTP codes.
* **Solution:** Wait for the displayed waiting time before trying again. After many wrong codes within 24 hours an additional daily lock applies, so even a correct app code only works the next day. A recovery code still lets you in.

## 18. Backup restore fails or container stays down
* **Symptom:** After triggering a backup restore, the container remains stopped or the file upload gets rejected.
* **Cause:** The Docker container lacks the required `restart: unless-stopped` directive, or the backup archive was produced on a newer application version.
* **Solution:** Start the container manually from your compose folder and ensure the running image version matches or exceeds the backup version.

## 19. Updates held back by phasing or apt-hold
* **Symptom:** Packages in the Nodvard Shield update manager appear permanently as delayed or held back and cannot be installed.
* **Cause:** Ubuntu delivers certain packages in staggered phases, apt requires the removal or installation of other packages, or a package was explicitly locked with `apt-mark hold`.
* **Solution:** Phasing: wait. Held-back dependencies: run `sudo apt full-upgrade` on the server and review the listed changes. Explicit hold: `apt-mark showhold` lists it; if unintended, `sudo apt-mark unhold <package>` lifts it. A `full-upgrade` does not lift such a hold.

## 20. Image updates: Docker CLI cannot read OCI manifests
* **Symptom:** The image update check fails with a message stating that the Docker CLI on the server cannot read OCI manifests.
* **Cause:** An older Docker CLI is installed on the server and cannot read OCI manifests.
* **Solution:** Update the Docker CLI on the server or install a current Docker Buildx plugin, then repeat the check.

## 21. NPMplus login fails or shows a wait time
* **Symptom:** During setup or "Test connection" for NPMplus, Nodvard Deck reports an HTTPS requirement, missing session data, unsupported two-factor authentication, a remaining wait time, or a prompt to reload the page.
* **Cause:** The NPMplus login mode only sends the password over HTTPS and does not support two-factor authentication. After too many login attempts, Nodvard Deck waits up to 15 minutes; if the management URL, certificate check, or login mode changed elsewhere, the form in an older tab is outdated.
* **Solution:** Use an HTTPS address for NPMplus and an account without two-factor authentication. Wait out the displayed time if rate-limited, reload the page when prompted, and enter the password again.

## 22. Shield virus scan aborted (restart, SSH, or timeout)
* **Symptom:** A virus scan stops and reports a Deck restart, an SSH connection drop, a timeout, or a failed scan start in the scan list, finding note, and push notification. An additional note may warn that the scan can still be running on the server.
* **Cause:** Nodvard Deck was restarted or shut down normally while the scan ran, the server rejected the SSH session or dropped the connection, or a long deep scan exceeded the timeout (default: 4 hours).
* **Solution:** Restart the scan after a Deck restart or after checking the SSH connection. For long deep scans, adjust the timeout in the Shield settings (configurable from 1 to 168 hours).

## 23. Shield: Update check or package inspection failed
* **Symptom:** The update check reports an error in the job status, names the server and affected check step or a timeout, while keeping the last known update state. Skipped servers may appear in the report as stored states.
* **Cause:** A server did not respond in time during the package or Deck check, the connection failed, or the package check output was incomplete or unreadable.
* **Solution:** Check whether the reported server is reachable, review any warnings about unreachable package sources, and run the update check again. Other servers continue to be checked.

## 24. Shield warns again about container ports or port check fails
* **Symptom:** Shield reports previously known container ports again, warns about publicly reachable ports despite an earlier approval, or shows a port check error in the security tile and morning briefing.
* **Cause:** Port approvals are bound to the Docker container ID, so recreated container instances and older name-based approvals require confirmation again. Older local single-port approvals do not cover network exposure or a standalone service taking over the port.
* **Solution:** Check the approval scope shown in the confirmation dialog and approve the port or port group again if the change is expected. If the port check fails, Shield keeps the stored state; check the server connection and repeat the check.

## 25. Shield: ClamAV or Lynis not detected / signature update failed
* **Symptom:** ClamAV or Lynis is not reported as installed, the system service status remains unknown, or the signature update shows an error or instructions for updating manually.
* **Cause:** Shield only treats ClamAV and Lynis as installed when they return a valid version output; missing service details or failed queries leave the service status unknown. Servers using OpenRC or no supported system service require manual signature updates.
* **Solution:** Check on the server that ClamAV or Lynis outputs a valid version, and re-run the server access setup if Shield reports missing root privileges. On servers with OpenRC or without a supported system service, follow the manual signature update hint shown in Shield.

## 26. Shield: Real-time guard asks for reconfiguration
* **Symptom:** After changing server access settings, Shield asks you to set up the real-time guard again, older activation proposals no longer apply, or the guard falls back to interval checks when tool exclusions are active.
* **Cause:** The real-time guard, activation proposals, and tool exclusions are tied to the verified SSH target (address, default access, and server key). Older guards without a stored SSH target also require clearing the existing binding first.
* **Solution:** Open the server's quarantine view as an admin, clear the previous binding by confirming that the old guard is no longer running, and turn on real-time scanning again.

## 27. Shield: Ubuntu CVE check aborted
* **Symptom:** The CVE check for an Ubuntu server aborts, is unavailable or is marked as incomplete and states the reason.
* **Cause:** The security archive contains no or hardly any new fixes for that Ubuntu release that are available without Ubuntu Pro (unsupported), the source was unreachable, the archive was damaged or exceeded a size or reading time limit, individual advisories were invalid, or the Deck data folder is out of space.
* **Solution:** Follow the displayed hint. If the release is unsupported, Shield cannot assess the state of the server; upgrade it to an Ubuntu release that still receives standard security updates. After a network error you can run the check again right away. Shield reads an unreadable archive again only after an hour unless Ubuntu provides a new one before that. Until then the last checked version applies, and its age is shown. Shield rebuilds a damaged index in the data folder on its own.

## 28. Pi-hole not configured, unreachable, outdated, or login failed
* **Symptom:** The Pi-hole beta module shows “not configured”, “unreachable”, “outdated”, or “login failed” on its page or tile, with messages such as “Pi-hole v5 is not supported”, “Pi-hole requires a password”, “Pi-hole rejected the password. With two-factor authentication, use an app password.”, or “Pi-hole does not allow a login right now (too many attempts or all API slots busy). Try again later.”.
* **Cause:** The address is missing or invalid, the service is down, or it does not answer as Pi-hole version 6 or newer (“No Pi-hole interface (v6) answers at this address.”). Other causes distinguished by the module are HTTP redirects (3xx), an untrusted HTTPS certificate, a missing or wrong password in the vault, active two-factor authentication without an app password, or exhausted API session slots and rate limits (HTTP 429).
* **Solution:** Follow “Configure under Settings → Extensions → Pi-hole.” and enter the final base URL without a username or password together with a password or app password in the vault (an app password is required when two-factor authentication is enabled). For a self-signed certificate on your own network, enable “Allow self-signed certificate”; upgrade Pi-hole v5 to version 6, and wait briefly before retrying on HTTP 429.

## 29. Plex not configured, unreachable, error, or login failed
* **Symptom:** The Plex beta module reports “not configured”, “unreachable”, “error”, or “login failed” and displays messages such as “The token was rejected (HTTP 401).” or “The token was rejected or lacks permission (HTTP 403).”.
* **Cause:** No connection or Plex token is stored in the vault yet, the address (default port 32400) or short name is invalid, the server does not respond or issues a redirect, or `http://` and `https://` do not match the port. Token failures occur when the token is invalid, unreadable, contains disallowed characters (such as a pasted `X-Plex-Token=` prefix), or was rejected; over HTTPS, an untrusted certificate or a mismatch against the pinned SHA-256 fingerprint also stops the connection.
* **Solution:** Follow “Configure under Settings → Extensions → Plex.”, check the final base URL including port, and store only the raw Plex token in the vault. For a self-signed certificate, prefer setting its SHA-256 fingerprint (with `https://` only) or enable “Allow self-signed certificate” on your own network, then click “Test connection” after fixing the settings to end the five-minute pause after a rejected login immediately.

## 30. Jellyfin not configured, unreachable, error, or login failed
* **Symptom:** The Jellyfin beta module shows “not configured”, “unreachable”, “error”, or “login failed”, for example with “The API key was rejected (HTTP 401).” or “The API key was rejected or lacks permission (HTTP 403).”.
* **Cause:** No connection or API key is stored in the vault yet, the address (usually port 8096 for HTTP or 8920 for HTTPS) or a reverse-proxy subpath is wrong, the server is unreachable or redirects, or the protocol does not match the port. Jellyfin also rejects deleted or invalid API keys, disallowed characters in the key prevent requests, and HTTPS fails when the certificate is untrusted or no longer matches the pinned SHA-256 fingerprint.
* **Solution:** Follow “Configure under Settings → Extensions → Jellyfin.”, verify the address, port, and subpath, and create a new key in Jellyfin under Dashboard → API Keys without spaces or special characters if needed. For a self-signed certificate, enter its SHA-256 fingerprint (with `https://` only) or enable “Allow self-signed certificate” on your own network, then click “Test connection” to clear the five-minute pause after a rejected key.

## 31. qBittorrent not configured, unreachable, error, or login failed
* **Symptom:** The qBittorrent beta module reports “not configured”, “unreachable”, “error”, or “login failed”, for instance with “Username or password rejected”, “qBittorrent banned the dashboard address after too many failed logins.”, or “Is a proxy stripping cookies?”.
* **Cause:** A connection, username, or vault password is missing (when qBittorrent requires authentication), or the address (usually port 8080), certificate, or fingerprint does not match. Other causes distinguished by the module are wrong credentials, a temporary IP ban in qBittorrent after repeated failed logins, a reverse proxy stripping session cookies, strict Host-header or CSRF checks in the WebUI, and HTTP redirects.
* **Solution:** Follow “Configure under Settings → Extensions → qBittorrent.”, check the address, username, and vault password (or enable “Bypass authentication for clients in whitelisted IP subnets” in qBittorrent under Options → WebUI), and on HTTP 401 or 403 review Host-header validation, CSRF protection, and proxy cookie handling. For a self-signed certificate, enter the SHA-256 fingerprint or enable “Allow self-signed certificate” on your own network, wait out any active IP ban, and click “Test connection” after fixing the settings to end the 30-minute dashboard pause.

## 32. Uptime Kuma not configured, unreachable, error, or login failed
* **Symptom:** The Uptime Kuma beta module shows “not configured”, “unreachable”, “error”, or “login failed”, for example with “did not accept the API key.”, “No Uptime Kuma answers at this address or /metrics is disabled.”, or a status page message stating it “requires a login and cannot be read this way.”.
* **Cause:** No connection or neither data source (vault API key and optional status page slug) is configured, the address is invalid or unreachable, or encryption and port do not match. Requests also fail if the API key is invalid or disabled, `/metrics` is turned off or returns no metrics, the configured status page does not exist or requires login, a redirect occurs, or the HTTPS certificate is not accepted.
* **Solution:** Follow “Configure under Settings → Extensions → Uptime Kuma.”, check the final base URL, and configure at least one valid, active API key from Uptime Kuma (Settings → API Keys) or the slug of a public status page. For a self-signed certificate on your own network, enable “Allow self-signed certificate” and avoid protected status pages or redirects.

## 33. Home Assistant not configured, unreachable, error, or login failed
* **Symptom:** The Home Assistant beta module reports “not configured”, “unreachable”, “error”, or “login failed”, including “The access token was rejected (HTTP 401).”, “The access token was rejected or Home Assistant banned this machine's address (HTTP 403).”, or “No Home Assistant runs at this address or the API is disabled.”.
* **Cause:** A connection or long-lived access token in the vault is missing, the address (usually port 8123) or configured entity IDs (at most 30) are invalid, the server does not respond or redirects, or the API integration is disabled. On HTTP 401 or 403, the token was rejected or the machine's IP was banned after repeated failed attempts; disallowed characters in the token, an untrusted certificate, or a changed SHA-256 fingerprint also abort the connection.
* **Solution:** Follow “Configure under Settings → Extensions → Home Assistant.”, verify the address, entity IDs, and long-lived access token (ideally from a dedicated non-admin user, without spaces or line breaks), and on HTTP 403 check `ip_bans.yaml` for a ban. For a self-signed certificate, enter its SHA-256 fingerprint (with `https://` only) or enable “Allow self-signed certificate” on your own network, then click “Test connection” after fixing the settings to end the 30-minute pause immediately.

## 34. Vaultwarden not configured or unreachable
* **Symptom:** The Vaultwarden beta module shows “not configured” or “unreachable” on its page or tile, for example with “The address contains a username or password.”, “No Vaultwarden answers at this address (/api/config missing or unreadable).”, or “Nodvard Deck does not follow such redirects.”.
* **Cause:** No address is entered yet, the address is invalid or contains credentials (this module needs no login and no vault password), or the service is unreachable at the given address or port. Other causes are HTTP redirects (3xx, often from `http://` to `https://`), an untrusted self-signed HTTPS certificate, or another service at that address that does not answer `/alive` or `/api/config` like Vaultwarden.
* **Solution:** Follow “Enter the address under Settings → Extensions → Vaultwarden.” and use the final address directly without a username or password (preferably over `https://` so the web vault and Bitwarden apps work without warnings). For a self-signed certificate on your own network, enable “Allow self-signed certificate” and make sure Vaultwarden answers directly without redirects.
