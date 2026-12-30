# Nodvard Shield

## CVE matching and external checks from the home network

The Shield overview has two cards per server. **CVE matching** ("CVE-Abgleich") lists installed packages with
known vulnerabilities, including installed version, CVE, severity and the fixed version when available.
The card counts high and critical findings. **View updates** ("Updates ansehen") opens the Update Center
for that server. Findings do not install updates. Failed or unsupported checks do not mean a server is safe.

Shield lists at most 100 findings per source package, the most severe first. Below the list it states how many more
there are and in which packages; the numbers of high and critical findings include all of them. Tens of thousands of
findings at once usually come from old kernel packages that are still installed. They disappear with the next check
after you have removed these packages.

For non-root logins, Shield reads the installed package list through the helper if its checksum matches
that of the bundled helper and `sudo -n` reports a sufficient version when it runs `version`.
If this initial check fails, Shield queries packages directly with `dpkg-query` or `rpm`, using `sudo` when permitted.
If the initial check passes and the helper's `package-inventory` call fails, Shield reports a read error.
Package names and versions only travel from the managed server to Deck. Deck downloads public security data,
caches it for 24 hours and matches packages locally. Package lists, names and installed versions are never
sent to the data providers. No account with an external security service is required. Matching considers
the distribution, its release, package epochs and distribution version suffixes.

Sources are the [Debian Security Tracker](https://security-tracker.debian.org/tracker/data/json),
[public Ubuntu security data](https://documentation.ubuntu.com/security/security-updates/osv/) and
[Red Hat security data](https://access.redhat.com/security/data).
Fedora uses public Bodhi security advisories because no official OVAL/CSAF feed is available. These cover
published security updates; unpublished fixes and advisories without identifiable CVEs are not fully covered.
Debian matches use the distribution codename; Ubuntu uses the official JSON data in the OSV archive. For both, Shield
only reports vulnerabilities for which an update is available. For vulnerabilities without an available fix, the card
only shows their number, because no update helps against them yet.

Shield reports Ubuntu releases as unsupported if no or hardly any fixes for them are published without Ubuntu Pro. This
applies to releases whose standard support has ended, currently 20.04 and older as well as 25.04 and 25.10. The archive
still lists new vulnerabilities for some of them, but the fixes only appear in the Ubuntu Pro (ESM) data, which Shield
does not evaluate. Shield therefore cannot assess the state of such a server, even with Ubuntu Pro enabled, and does not
show older vulnerabilities there either for which a free update still exists. To let Shield check the server again,
upgrade to an Ubuntu release that still receives standard security updates.

The Ubuntu archive is about 75 MB compressed and about 14 GiB unpacked. Shield asks for a new version at most once a day
and only reads the archive if it has changed. It stores the result as an index of about 10 MB in the Deck data folder,
which all Ubuntu servers share; the archive itself is then deleted. Building the index takes a few minutes, longer on
small machines, and the first check of the day waits for it. Size, time and memory are limited. Shield leaves out
individual advisories that are invalid or too large and states how many; where available, the information from the last
complete version applies to them. If the archive as a whole cannot be read or the source is unreachable, Shield uses the
last checked version and states its age. Shield reads the same unreadable archive again only after an hour. A damaged
index is rebuilt during the same check. If the archive has listed no new fixes for 90 days, it is considered outdated
and the check incomplete.

RHEL 8 and 9 use OVAL including unfixed vulnerabilities; RHEL 10 and later use
published CSAF security advisories. Those advisories do not fully cover unfixed vulnerabilities.
OVAL rules that cannot be evaluated from package inventory and ambiguous product variants are reported as
check problems. Third party packages and unsupported distribution releases may fall outside the data sources.

**External checks** ("Externe Prüfung") make short TCP connections from Deck to common and known service ports
on the server (at most 128 ports with four concurrent connections). The first successful run establishes a baseline. Later runs warn
about newly open ports. A failed run does not replace the last successful baseline. Checks run from the home network, from the
machine running Deck, not from the internet. Whether a port is reachable from the internet also depends on the
router and its port forwarding and is not checked. UDP is not scanned. Under **Advanced → Scan all TCP ports**,
you can scan all 65,535 TCP ports, checking known service ports first, for at most 90 seconds with up to 128
concurrent connections. This option is off by default: it creates many connections and may trigger firewall or
intrusion prevention alerts. Changing service ports may repeatedly appear as newly reachable.
If the time limit is reached, ports already found remain visible and the number of checked ports is reported.
If the server responds on at least one port, the partial result is saved with a warning and comparisons only
use ports that were actually checked. Unchecked ports retain their previous baseline.
If the server does not respond at all or other subchecks fail, the previous baseline is retained.

Known HTTPS services are checked for certificate expiry, issuer, hostname match, trust and weak TLS protocols.
Warnings explain certificates expiring in less than 14 days, self-signed certificates and hostname mismatches.
A self-signed certificate is vouched for by the endpoint itself. This may be intentional on a private network,
but does not provide independent confirmation of its identity. When Deck cannot perform a protocol check,
the card reports that limitation instead of treating the result as safe.

**Check now** ("Jetzt prüfen") starts both read-only checks. The initial security data download may take longer.
Disable external checks per server or globally using **Allow external checks** ("Außenprüfung erlauben") in
Shield settings. Disabled external checks make no connections, including during manual runs. Previous results
remain visible with their original timestamp. Duplicate starts and switch changes are rejected while a run is active.

The shared **CVE matching and external checks** schedule defaults to 06:30 every day in the installation's
timezone. Change the time or disable scheduled runs in Shield settings. Checks use the same selected Linux
servers with SSH credentials as antivirus checks. They do not change packages, firewall rules or certificates.
Viewing requires `soc.read`; starting checks and changing the per-server switch requires `soc.manage`.

## Automatic quarantine

Automatic quarantine is off by default. When a scan or the real-time watcher finds malware, the finding stays open
and you get a notification. Under **Quarantine** you move it with a button, release it or delete it. If you want
findings locked away immediately, turn on **Move findings to quarantine automatically** in the Shield settings.
This can be undone, but it can also hit a file a program still needs.

If Shield has already done work (scans, findings, audits, intrusion protection or incidents), nothing changes: Deck
explicitly stores the previous value "on" on the first start of the new version. Saved settings alone do not count,
and where Shield has never checked anything, the new default "off" applies. A saved value is never overwritten.

## Virus scans, finding list and exclusions

You can set the time limit for deep scans in Shield settings from 1 to 168 hours; the default remains 4 hours. After an
SSH timeout, Deck warns you if the scan may still be running on the server. Scan aborts name a confirmed SSH
disconnect, a Deck restart or a time limit, and show the reason in the scan list, the finding note and the push
notification. Without a clear indication, the reason stays unknown. If the server rejects the SSH session or command,
or drops the connection while opening the session, Shield reports a failed scan start. The raw output of virus scans is
only visible with the permission to run server commands.

Shield loads finding lists in pages of at most 1000 entries. Many findings on one server do not push findings from
other servers out of the filtered list. Loading more entries stays gap-free even when another session closes already
loaded findings. If loading more fails, the loaded findings remain usable and you can retry the request.

Shield also reads findings from the real-time watcher during a deep scan. In the quarantine view, you can switch the
virus watcher per server to interval mode and back to real-time. After changing the SSH target, or for an older watcher
without a stored SSH target, admins can clear the binding there after confirming that the previous watcher is stopped,
and then re-enable real-time scanning. Shield closes open findings in excluded folders across all servers and marks
them in the overview; when you remove the exclusion, Shield reopens them unless an active finding already exists for
the same file. Findings reopened with "Wieder beachten" stay open after saving other settings and after a restart.
Findings with an unsafe file path stay open even in excluded folders and show their warning alongside any quarantine
note. An exclusion for `/` prevents moving files to quarantine. To avoid false positives from bundled pentest tools,
you can exclude their preset folders, including Kali ExploitDB files, after confirmation; Shield checks ownership,
write permissions and mounted filesystems for the checked SSH target first.

Shield reports ClamAV and Lynis as installed only with valid version output and shows the system service separately,
including automatic signature updates under OpenRC. If a signature update fails, Shield shows its own error message. On
servers with OpenRC or without a supported system service, Shield shows how to update signatures manually.

Installing ClamAV, Lynis and Fail2ban also continues when the package lists cannot be loaded completely, for example
because of an unreachable extra source; on Alpine Linux Shield loads the package index first. For ClamAV and Lynis,
Shield reports "done" only when the status query finds the program afterwards. If the installation fails, Shield names
the reason when it knows it: if the package is missing from the server's package sources, for example Lynis on Alpine
Linux (only in "edge/testing"), Shield says so. If the package lists are empty because the sources are unreachable, the
general message stays. The helper script is version 49 for this. For this installation, run the setup command again only
on servers whose account may use sudo for the Shield helper alone; with root or full sudo, Deck's own command runs
directly with the new logic. [SSH hardening](18-SSH-HARDENING.md) and the Fail2ban settings, however, need helper script
version 49 even with full sudo. Run the setup command again for them after the update. If Deck logs in as root, there is
nothing to do.

## Update search, Update Center and daily report

The update search uses fixed messages for connection errors. Its time limit also covers the extra check of the Deck
server. If a server does not answer during the package or Deck check, the search ends with a visible timeout reason; if
the SSH connection setup itself hangs, the search can still take longer. Failed checks also appear as errors in the job
status. Saved errors of skipped servers do not fail the daily job and are marked as saved states in the daily report.
Incomplete or unreadable package check results do not replace the last known update state; Shield names the server and
the affected check step.

Shield allows at most one open update action per server. A manually started update job follows the approval rules of
the Update Center, waits for immediately approved installations one after another and handles the Deck server last. If a
server answers too late during Deck detection, automatic updates continue for the remaining servers. While a triggered
reboot is pending, Shield does not start a package installation on that server. The Update Center also shows pending
reboots for servers whose package state has never been checked. A deferred reboot stays subject to approval until a
check started after the stored update completion no longer reports a reboot need. Before every automatic reboot, Shield
checks the latest package run again; a running or failed package run also pauses a deferred reboot.

All Shield jobs, including the weekly report, require the Shield management permission when started from the job list.
Virus scans, the real-time watcher and automatic updates additionally require the server execution permission. For
helper calls, Shield verifies the installed helper script against the checksum of bundled version 49. Older helpers
are not accepted, including when querying running updates. If the server account is only allowed to use `sudo` for the Shield
helper, run the server setup command again to update the helper to version 49. For SSH hardening and the Fail2ban
settings, this also applies with full `sudo`.

## Port checks and container port approvals

Shield groups changing high ports of a detected Home Assistant container per protocol. Additional public ports trigger
a warning until you explicitly approve the port group; approving a local notice allows local ports. Shield ties port
approvals to the Docker container ID and requires proof that the observed socket belongs to the container. New
instances and old approvals by name require a new confirmation.

Old single-port approvals apply locally only if Shield first observes the port locally; if the port becomes reachable on
the network, Shield warns you. If a standalone service takes over a container port, Shield reports it. If the port check
fails, Shield keeps the stored state and shows the error in the security tile and the morning briefing.

## Nodvard AI: configure a provider

Select a provider under **Settings → Extensions → Nodvard Shield**.
**Ollama (local)** remains the default. For OpenRouter, vLLM or llama.cpp, select
**OpenAI-compatible** (`openai_compat`) and enter the base URL and exact model name.
A service in the same network namespace as Deck can use a URL such as `http://127.0.0.1:8080/v1`.
Within the loopback range, Shield can reach only `127.0.0.1` and `::1`. If your hostname resolves
to `127.0.1.1` via `/etc/hosts` (as is common on Debian), Shield blocks the connection. Use one
of the two allowed addresses if the service listens there. If Deck runs in a container, these
addresses refer to that container's network namespace. Use HTTPS over your home network to encrypt
the API key in transit.

The provider must support `POST /v1/chat/completions` without streaming. An existing `/v1` is not
appended twice; provider prefixes before `/v1` are preserved.

Store the token in the matching **vault field**, never in the base URL or model name.
Local providers without authentication do not need a token. A provider's primary and fallback
servers share one token. Only configure a fallback server that is allowed to use the same
credentials. The fallback model is used if the primary model does not respond. Without a
fallback server, a primary failure is reported as an unavailable connection.

Save the settings and token before pressing **Test connection** ("Verbindung testen").
The test uses the saved configuration, sends a small request and shows response time and model.
If `GET /v1/models` is available, it also shows the model list. An unavailable model list does
not prevent use; you can enter the model name manually. For rejected credentials, check the
token in the vault. For a timeout, check the address, port and reachability from Deck.
Testing requires permission to change settings.

A public base URL automatically shows **Daten verlassen dein Netz** ("Data leaves your network").
This also applies to a public fallback server. The notice is omitted for localhost, private IP
networks and Tailscale names. It describes the configured address rather than verifying the
provider: a private server can also forward requests. The configured primary or fallback server
receives the current request and the server or container data assembled for it, including server
names and, for container analysis, log excerpts. The entire Deck database is not sent for this
purpose. A stored provider token is used for authentication. Without a configured address, no
request is made. With external providers, this data leaves your network. Before using a provider,
consider which data you want to send there.

## Fail2ban settings per server

Under **Shield → Intrusion protection** ("Einbruchschutz"), each server with Fail2ban installed has a
**Fail2ban settings** ("Fail2ban-Einstellungen") card. Opening it reads the current server configuration.
Ban duration (`bantime`) and detection window (`findtime`) use seconds; `maxretry` is the number of failed
attempts within that window that triggers a ban. Durations range from 1 to 31,536,000 seconds; retries range
from 1 to 1,000.
If the service or SSH jail is unavailable, the card shows saved managed settings or defaults with a notice.
The Fail2ban service must be running to activate changes.

**Additional exceptions** ("Weitere Ausnahmen") accepts IPv4 and IPv6 addresses and CIDR networks, one per line.
Shield automatically includes the SSH source address reported by the server for Deck's connection. It is
visible and cannot be removed. This address comes from SSH, independently of the browser address. If it cannot
be determined or changes after approval, Shield refuses the change. Close the card and reload the page.

`sshd` is mandatory. Additional jails discovered in the server's jail configuration can be selected. All selected
jails receive the same durations, retry count and exceptions. Deselected discovered jails are disabled in the
managed file. If another configuration file overrides Deck's exception, Shield refuses to apply the change.
It checks the effective configuration of all active jails using `fail2ban-client -d`.

**Apply settings** ("Einstellungen übernehmen") proposes a medium risk action through the action gate, using
the same approval process as other Shield changes. The change is recorded in the audit log. The helper only
writes `/etc/fail2ban/jail.d/nodvard.local`; it leaves `jail.conf` and `jail.local` unchanged, including during
installation. A systemd backend previously configured by Shield for `sshd` is preserved.
It runs `fail2ban-client -t` before activation and only runs `fail2ban-client reload` after a successful test.
If testing or reloading fails, the previous file is restored. A failed reload may already have partially changed
the running service; fix the error and apply again.

The bundled Shield helper version 49 is required. Run server setup again after updating Deck if Shield
reports an outdated helper. The new `fail2ban-config-read` and `fail2ban-config-write` subcommands accept fixed
arguments and validate allowed content instead of accepting an arbitrary root command.

The existing status and banned IP lists per jail remain read-only queries. Reading the card requires Shield
read permission. Applying changes additionally requires management and execution permissions and the relevant
action approval.
