# Nodvard Deck documentation

> The user guides, the extension API, the architecture decisions, the architecture and the data model are available in English under [en/](en/).
> The other documents are in German. If something is unclear, open an issue. See
> [CONTRIBUTING.md](../CONTRIBUTING.md).

## For users

[Optional usage data](en/USAGE-DATA.md) · [Freiwillige Nutzungsdaten](18-NUTZUNGSDATEN.md): consent, exact fields, preview, local history, deletion and administrator configuration.

| Document | Content |
|---|---|
| [en/SHIELD.md](en/SHIELD.md) · [Deutsch](18-SHIELD.md) | Shield: CVE checks, port checks, antivirus, quarantine, updates, model providers and Fail2ban settings |
| [en/dock/README.md](en/dock/README.md) · [Deutsch](dock/README.md) | Nodvard Dock: Docker edition, quick start, stacks from Git, image updates, templates, FAQ and troubleshooting |
| [en/FIRST-SETUP.md](en/FIRST-SETUP.md) · [Deutsch](11-ERST-EINRICHTUNG.md) | First setup step by step: quick start, setup assistant, first server, extensions, push notifications, backups, common stumbling blocks; appendix with users, two-factor, automation, updates, troubleshooting and rescue page |
| [en/INSTALLATION.md](en/INSTALLATION.md) · [Deutsch](13-INSTALLATION.md) | Installation per platform: terminal, Portainer, Dockge, Synology, UGREEN, QNAP, Unraid, TrueNAS, OpenMediaVault, ZimaOS, Raspberry Pi, Proxmox, Docker Desktop |
| [en/PELICAN.md](en/PELICAN.md) · [Deutsch](19-PELICAN.md) | Installation as a Pelican Panel egg with one allocated port |
| [en/ROOT-RIGHTS.md](en/ROOT-RIGHTS.md) · [Deutsch](14-ROOT-RECHTE.md) | Root rights without a password, the docker group and the modules' helper scripts |
| [en/18-SSH-HARDENING.md](en/18-SSH-HARDENING.md) · [Deutsch](18-SSH-HAERTUNG.md) | SSH hardening with Shield, key access, approval and automatic rollback |
| [en/SYNOLOGY-DSM.md](en/SYNOLOGY-DSM.md) · [Deutsch](15-SYNOLOGY-DSM.md) | The Synology DSM module: account, several devices, notifications, Hyper Backup |
| [en/BACKUP.md](en/BACKUP.md) · [Deutsch](16-SICHERUNG.md) | Backups in detail: NAS or NFS, opening a backup without Nodvard Deck, the backup scripts |
| [en/WITHOUT-INTERFACE.md](en/WITHOUT-INTERFACE.md) · [Deutsch](17-OHNE-OBERFLAECHE.md) | Setting up servers through the API with a small helper script |
| [en/PROXMOX-TOKEN.md](en/PROXMOX-TOKEN.md) · [Deutsch](10-PROXMOX-TOKEN.md) | Creating a Proxmox API token with limited rights |
| [en/REVERSE-PROXY.md](en/REVERSE-PROXY.md) · [Deutsch](12-REVERSE-PROXY.md) | Running Nodvard Deck behind Nginx Proxy Manager, Traefik or Caddy: trusted proxy, HTTPS, real client addresses |
| [en/TAILSCALE.md](en/TAILSCALE.md) · [Deutsch](13-TAILSCALE.md) | Connecting servers through Tailscale: installation, Docker connectivity, SSH access and troubleshooting |
| [en/release-notes/0.16.5.md](en/release-notes/0.16.5.md) · [Deutsch](release-notes/0.16.5.md) | Release notes 0.16.5. Earlier releases include [0.16.4](en/release-notes/0.16.4.md), [0.16.3](en/release-notes/0.16.3.md), [0.16.2](en/release-notes/0.16.2.md), [0.16.1](en/release-notes/0.16.1.md), [0.16.0](en/release-notes/0.16.0.md), [0.15.4](en/release-notes/0.15.4.md), [0.15.3](en/release-notes/0.15.3.md), [0.15.2](en/release-notes/0.15.2.md), [0.15.1](en/release-notes/0.15.1.md), [0.15.0](en/release-notes/0.15.0.md), [0.14.4](en/release-notes/0.14.4.md), [0.14.3](en/release-notes/0.14.3.md), [0.14.2](en/release-notes/0.14.2.md), [0.14.1](en/release-notes/0.14.1.md), [0.14.0](en/release-notes/0.14.0.md), [0.13.0](en/release-notes/0.13.0.md), [0.12.1](en/release-notes/0.12.1.md) and [0.12.0](en/release-notes/0.12.0.md) |
| [FEHLERSUCHE.md](FEHLERSUCHE.md) | Fehlersuche: Die 34 häufigsten Probleme bei Erst-Einrichtung und Betrieb |
| [en/TROUBLESHOOTING.md](en/TROUBLESHOOTING.md) | Troubleshooting: 34 frequent problems during setup and operation |
| [../deploy/README.md](../deploy/README.md) | Building the image, deployment, backup and restore, demo mode |
| [../SECURITY.md](../SECURITY.md) | Reporting vulnerabilities, hardening notes |
| [en/SBOM.md](en/SBOM.md) · [Deutsch](BAUSTEINLISTE.md) | Reading component lists, comparing image digests and verifying release provenance |
| [en/FAQ-LICENSE.md](en/FAQ-LICENSE.md) · [Deutsch](FAQ-LIZENZ.md) | PolyForm Noncommercial and the additional evaluation permission |
| [SSH-MIT-2FA.md](SSH-MIT-2FA.md) | SSH-Zugang bei Zwei-Faktor-Anmeldung |

## For developers

| Document | Content |
|---|---|
| [en/DECISIONS.md](en/DECISIONS.md) · [Deutsch](00-DECISIONS.md) | Architecture decisions and their reasons |
| [en/ARCHITECTURE.md](en/ARCHITECTURE.md) · [Deutsch](01-ARCHITECTURE.md) | Overall architecture: core, extensions, gate, scheduler |
| [en/EXTENSION-API.md](en/EXTENSION-API.md) · [Deutsch](02-EXTENSION-API.md) | How to write an extension with `nodvard_sdk` |
| [en/DATA-MODEL.md](en/DATA-MODEL.md) · [Deutsch](03-DATA-MODEL.md) | Database tables and relations |
| [en/API.md](en/API.md) · [Deutsch](04-API.md) | REST and WebSocket API reference |
| [api-schema-streng.md](api-schema-streng.md) | Strenge Validierung der API-Eingaben |
| [../CONTRIBUTING.md](../CONTRIBUTING.md) | Feedback and issues, notes for building it yourself |
