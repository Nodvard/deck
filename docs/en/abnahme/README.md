# Acceptance Checklists

This directory links to the acceptance checklists for testing extensions on real devices in the local network. Each checklist provides roughly ten test points covering setup, normal operation, and failure modes.

The full checklists are in German, matching the primary language of the Nodvard Deck interface.

## Available Checklists

* [Pi-hole Acceptance Checklist](../../abnahme/ABNAHME-PIHOLE.md):
  Tests for Pi-hole v6 on hardware or container. Covers initial unconfigured state, URL normalization, vault password storage, 24-hour DNS statistics, blocking pauses (5, 15, and 60 minutes), resumption of blocking, unconfirmed or timerless pause responses, top client rankings, gravity list updates (timeout of 600 seconds / 10 minutes per connect and read step, not a total duration limit, with console output limited to 2,000 characters), domain allow/block validation, 30-second brute-force protection pause on failed authentication, timeouts, HTTP redirects, and detection of legacy Pi-hole v5.

* [Plex Acceptance Checklist](../../abnahme/ABNAHME-PLEX.md):
  Tests for Plex Media Server. Covers read-only operation and local network communication, vault token storage, server identification and version display, active streams (up to 50 sessions), playback method detection (direct play, direct stream, transcode), progress bars, library counters (up to 30 libraries, 4 parallel requests), recently added media, isolated partial failures, 5-minute protection pause on rejected tokens, TLS certificate fingerprint pinning, timeouts, and response size guards.

* [Synology DSM Acceptance Checklist](../../abnahme/ABNAHME-SYNOLOGY.md):
  Tests for Synology DiskStation and RackStation systems under DSM 7.x. Covers multi-device tab navigation (up to 10 devices), API discovery and session token redaction in logs, hardware metrics and DSM updates (including the 90 percent warning threshold on CPU), storage pools and RAID types, volume capacity warnings (90 percent threshold), drive SMART status and temperature thresholds (55 °C for HDD, 65 °C for SSD, 70 °C for NVMe), Hyper Backup monitoring (25-second timeout, 6-hour overdue detection), 5-minute background watcher with temperature hysteresis, 30-minute auto-block backoff, port confusion checks (HTTP 5000 vs HTTPS 5001), and TLS certificate handling.

* [Jellyfin Acceptance Checklist](../../abnahme/ABNAHME-JELLYFIN.md):
  Tests for Jellyfin Media Server in the local network. Covers unconfigured state, vault API key storage with address binding, read-only operation, active playbacks with and without transcoding (up to 50 streams), library counts by media type, up to twelve recently added titles, isolated partial failures, 5-minute protection pause on rejected keys, timeouts, TLS certificate fingerprint pinning, Deck restarts, and permission checks without leaking user or device names.

* [qBittorrent Acceptance Checklist](../../abnahme/ABNAHME-QBITTORRENT.md):
  Tests for the qBittorrent WebUI using freely available test downloads. Covers unconfigured state, vault password storage with address binding and optional subnet bypass, transfer speeds and speed limits, connection status, torrent counts by state, free disk space, up to 50 active torrents, 30-minute lockout protection pause with credential rotation, timeouts, response size limits (including the 8 MB guard on full torrent lists), TLS certificate handling, Deck restarts with session logout, and read permissions.

* [Vaultwarden Acceptance Checklist](../../abnahme/ABNAHME-VAULTWARDEN.md):
  Tests for a Vaultwarden instance without storing passwords or an admin token in Nodvard Deck. Covers unconfigured state, URL normalization and rejection of credentials in addresses, reachability and version checks via public endpoints, HTTPS and domain verification, open registration checks, error handling for unreachable hosts or non-Vaultwarden targets, 10-second request timeouts, HTTP redirect blocking, self-signed certificate allowance, Deck restarts, and read permissions.

* [Home Assistant Acceptance Checklist](../../abnahme/ABNAHME-HOME-ASSISTANT.md):
  Tests for Home Assistant installations via the read-only REST API. Covers initial unconfigured state, URL normalization and vault token storage, version and location display, entity counters and pending updates (up to 50 items), selected entities (up to 30) and unavailable lists, overview widget rows, 30-minute protection pause on rejected tokens, timeouts (10, 30, and 50 seconds), HTTP redirects, response size limits (1 MB and 16 MB), SHA-256 certificate pinning and self-signed TLS handling, restart persistence, and permission checks.

* [Nginx Proxy Manager Acceptance Checklist](../../abnahme/ABNAHME-NPM.md):
  Tests for Nginx Proxy Manager and NPMplus instances. Covers initial unconfigured state, URL normalization and vault password storage, proxy host and certificate displays on page and widget, enabling and disabling proxy hosts via the action gate, the Docker address check (including starting stopped containers), daily expiring-certificate notifications (14-day warning threshold), failed login and 2FA handling with retry backoff, unreachable and timeout errors (10 seconds), HTTP redirects, self-signed TLS certificates, restart persistence, and permission checks.

* [Uptime Kuma Acceptance Checklist](../../abnahme/ABNAHME-UPTIME-KUMA.md):
  Tests for Uptime Kuma installations via `/metrics` and optional public status pages. Covers read-only unconfigured state, URL normalization and vault API key storage, monitor counters, status and certificate badges, 24-hour uptime and recent outages (up to 10), overview widget rows and partial failures, invalid API keys and status page errors, unreachable errors, timeouts (10 and 20 seconds), HTTP redirects, 2 MB response size limits, self-signed TLS certificates, restart persistence, and permission checks.

## Structure of Test Points

Each test point in the checklists contains three parts:
1. **Step (Schritt):** The action to perform on the device or in the web interface.
2. **Expected Behavior (Erwartetes Verhalten):** What Nodvard Deck displays and how the backend handles the request.
3. **Failure Mode (Fehlerfall):** Signs of failure, error codes, and symptoms to watch out for.

All dynamic values (such as query counts, library sizes, or device names) are examples, and your personal values will differ. Fixed values defined in code (such as pause durations, timeouts, and warning thresholds) are marked accordingly.
