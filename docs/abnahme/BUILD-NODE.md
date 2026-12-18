# Frontend-Bau mit Node.js 22.23.5

Stand vom 07.12.2026 für Deck 0.15.2 (`39ab52bfc`).

Festgelegtes Abbild:

```text
node:22.23.5-slim@sha256:be979e5523c76fa4d5ca4ebd3099078f220aa47ec39c48ad5b5df9314debd6eb
```

[Node.js 22.23.5](https://nodejs.org/en/blog/release/v22.23.5) ist die Sicherheitsversion vom
11.11.2026. Die [Herstellerübersicht](https://nodejs.org/en/about/previous-releases) führt Node 22 als LTS.
Das [November-Update](https://nodejs.org/en/blog/vulnerability/november-2026-security-releases)
umfasst die 22er-Reihe.

Der Digest ist laut [offiziellen Docker-Metadaten](https://raw.githubusercontent.com/docker-library/repo-info/master/repos/node/remote/22.23.5-slim.md)
ein OCI-Index (`application/vnd.oci.image.index.v1+json`). Er enthält unter anderem:

| Plattform | Manifest-Digest |
| --- | --- |
| linux/amd64 | `sha256:d20a7b8b4184bf74fe77499b5460a3d69e582bc733d50287e40c3fe791764851` |
| linux/arm64/v8 | `sha256:dbfc182a6fa77abdfded8170166d26879e4ed30401683c2e46f1acd5ba55805d` |

Beide Manifeste nennen `NODE_VERSION=22.23.5`. Der Index-Digest ist zusätzlich auf
[Docker Hub](https://hub.docker.com/layers/library/node/22.23.5-slim/images/sha256-47725aca53d3295ec2d3be8f62726599b3033cc262edc2c7e429909b3ac599fc?tab=layers) ausgewiesen.
Dockerfile und beide CI-Schritte geben vor `npm ci` die tatsächliche Node- und npm-Version aus.

Lokale Vertragsprüfung:

```sh
node --test scripts/test_build_node.mjs
```

Die Vertragsprüfung läuft auch im Frontend-Job der CI mit Node.js `22.23.5`.

Container-Bau für beide Zielplattformen:

```sh
docker buildx build --progress=plain --no-cache --platform linux/amd64,linux/arm64 --target frontend-build -f deploy/Dockerfile .
```

Durch `$BUILDPLATFORM` läuft Node.js auf der Architektur des Builders.
Die Frontend-Stufe erzeugt statische Dateien für beide Zielplattformen.
