# Security Policy

Nodvard Dock manages Docker hosts over SSH and stores access credentials.

## Reporting a vulnerability

**Please do not open a public issue for security problems.**

Report vulnerabilities privately through GitHub's private vulnerability reporting for
[nodvard/dock](https://github.com/nodvard/dock/security/advisories/new),
or by e-mail to **kontakt@nodvard.com**.

Please include:

- the affected Nodvard Dock version (image tag or the `version` field of `/api/v1/health`),
- a description of the issue and its impact,
- steps to reproduce,
- relevant logs with passwords, tokens and internal addresses removed.

## Supported versions

Nodvard Dock is in beta. Only the latest Nodvard Dock release is maintained.
Older Dock releases are not maintained.

## Notes for operators

- Do not expose Nodvard Dock directly to the internet. Use a VPN or a reverse proxy with HTTPS.
- Behind a proxy, enter only the proxy's own address as a trusted proxy.
- Enable two-factor login for every account.
- Give Nodvard Dock's SSH users only the rights needed for the selected Docker operations.
- Back up the data volume. It contains the credentials vault and its key.
