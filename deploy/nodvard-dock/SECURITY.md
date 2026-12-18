# Security Policy

Nodvard Dock manages Docker hosts over SSH and stores their access credentials.

## Reporting a vulnerability

**Please report security problems privately.**

Use [GitHub vulnerability reporting](https://github.com/nodvard/dock/security/advisories/new)
or email **kontakt@nodvard.com**.

Include the affected version (image tag or the `version` field of `/api/v1/health`), the impact,
steps to reproduce and relevant logs. Remove passwords, tokens, private keys and internal
addresses from logs and attachments. The maintainer handles reports and fixes.

## Supported versions

Dock is in beta. Only the latest release receives security fixes.

## Notes for operators

- Use a VPN, HTTPS reverse proxy or SSH tunnel when accessing Dock over a network.
  Keep the Dock port off the public internet. Behind a proxy, trust only the proxy's own address.
- Enable two-factor login for every account and assign roles to match the required access.
- Give SSH users only the rights needed for the selected Docker operations.
- SSH users in the `docker` group have privileges equivalent to root on their hosts.
  The `docker-bedienen` tag limits the available operations; remove any existing
  Docker group membership or full sudo rule separately during server setup.
- The database and the key files `master.key` and `vault_keyring.json` are in the same
  data volume by default. Access to the database and the key files allows decryption
  of stored credentials. This encryption does not replace access controls.
- Keep encrypted backups and their backup password or recovery key outside that volume.
  Back up application volumes and bind mounts on Docker hosts separately.

See the [operator guide](https://github.com/nodvard/deck/blob/main/docs/en/dock/README.md).
