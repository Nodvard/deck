# Running Deck on a Pelican Panel

The additional image adapts the Deck image to Pelican. It runs without root, uses the single allocated port
for the interface, API, and WebSocket, and persists data in `/home/container/data`. Keeping a separate data directory
also separates application data from files managed through Pelican's file manager. Deck only writes temporary files to
`/tmp` outside `/home/container`, so the root filesystem may be read-only.

## Import the egg

The egg uses the published image `ghcr.io/nodvard/deck-pelican`. You only need your own image if you want to build
Deck yourself, see [Build your own image](#build-your-own-image).

1. Import `deploy/pelican/egg-nodvard-deck.json` under **Administration > Eggs > Import**.
2. Select the official image `ghcr.io/nodvard/deck-pelican:stable`. A fixed version remains available as an option.
3. Create a server with exactly one TCP allocation. Pelican supplies `SERVER_PORT`. Deck needs no second port and does
   not assume port 8080.

### Setup code

4. Start the server, open its allocated address, and enter the setup code (`Einrichtungscode`) from the server console.
   Only automatically generated codes in the default data directory appear under `data/setup_code.txt` in the file
   manager before the first account is created. If you changed `NODVARD_DECK_DATA_DIR`, look in that directory instead.
   With a valid `NODVARD_DECK_SETUP_CODE`, Deck writes no file. An existing file may contain an old code.
   Use the code shown in the console at the most recent startup.

## Running Deck in the panel

The egg follows the format of the [official generic Python egg](https://github.com/pelican-eggs/generic/blob/main/python/egg-pterodactyl-python-generic.json).
When stopping or restarting from the panel, Wings sends SIGINT through the [stop value `^C`](https://pelican.dev/docs/eggs/creating-a-custom-egg/#stop-command) so Deck shuts down gracefully.

The **Vertrauenswürdige Proxys** (trusted proxies) field in the Pelican panel is empty by default. Deck then uses its saved proxy list if no other
proxy environment variable takes effect. Before starting, copy the list from `LATTICE_TRUSTED_PROXIES` into the
field only if that list was in effect. Keep any panel value already in effect and remove the old variable.
Deck will not start with the old setting alone.

If you use a reverse proxy, enter the IP address it connects from to reach the Deck container.
For a proxy on the same Wings host, this may be the Docker gateway address, for example `172.18.0.1`.
Trust the gateway address only if all connections to Deck from that address come from your proxy. The first proxy must
overwrite `X-Forwarded-For` with the client's IP address and `X-Forwarded-Proto` with the protocol the client used to
connect. For how to pass these headers along a proxy chain, see the
[security section of the reverse proxy guide](REVERSE-PROXY.md#6-security-what-to-keep-in-mind).

A value in the panel takes precedence and locks the list in Deck. To manage the list in Deck again, clear the field
in the panel, remove any other proxy list overrides from the environment and from `.env` if present, and restart the
server. Enable secure cookies only when the server is available exclusively through HTTPS.

### Build your own image

Each release builds the Pelican image for amd64 and arm64 from the Deck image digest. For your own build, build Deck
first and then the Pelican image on that local base, both from the root of the same checkout. Replace
`registry.example` with your registry:

```sh
docker build -f deploy/Dockerfile -t nodvard-deck:pelican-base .
docker build -f deploy/pelican/Dockerfile --build-arg BASIS=nodvard-deck:pelican-base -t registry.example/nodvard-deck-pelican:0.16.1 .
```

Push the image to the panel's registry with `docker push`, set its name and tag in the egg, and import it. Give each
further build of the same source a unique tag, for example with a suffix such as `-build2`. For an update, build both
images from the new version and set the new image in the panel.

## Updates

Under **Settings > System > Updates**, Deck shows the running version and the available stable version. The `:stable`
tag moves only after signed approval for the highest final release, never for prereleases or a patch to an older
series. `:<version>` and `:<major>.<minor>` remain available. Existing servers do not automatically inherit egg changes.

The installation owner saves the panel's HTTPS origin without a path and a Client API key from their Pelican account
under **Pelican-Zugang hinterlegen**. That account must be able to view this server and use `control.restart`.
An Application API key does not work. Deck encrypts the key in its vault and never returns it. Replacing the key and
applying updates require the same confirmation as regular Deck updates: the owner's login password and a current
two-factor code when enabled. Only the owner can replace the key here.

1. Check for updates in Deck. Deck displays the full image reference from the signed grant for `:stable`.
2. Set that reference, including `@sha256:…`, as the server image in the panel. If the panel limits the selection to
   egg images, have a panel administrator add the reference to the egg first.
3. Back up `/home/container` and click **Jetzt aktualisieren** in Deck. If you have no key, restart the server in the panel.

Deck checks the current grant and reads the server UUID and selected image through `GET /api/client/servers/{uuid}`.
It requests a restart with `POST /api/client/servers/{uuid}/power` and `{"signal":"restart"}` only if the selected
reference matches the approved digest. Wings supplies `P_SERVER_UUID`;
the entrypoint also marks the Pelican environment. Panel requests never follow redirects, ignore environment
proxies, and have a ten-second limit per request. The Docker update helper is unnecessary under Pelican.

Wings removes and recreates the container before starting it, as shown in
[`OnBeforeStart`](https://github.com/pelican-dev/wings/blob/main/environment/docker/power.go).
[`Create` and `ensureImageExists`](https://github.com/pelican-dev/wings/blob/main/environment/docker/container.go)
attempt to pull the image again. A failed pull can fall back to the local image. Deck therefore records success
only after the next startup confirms that the requested version is running. Otherwise, it shows the actual
version and an error. If no restart occurs, it reports an error after 30 minutes and refers to the panel.

If the panel refuses the restart (`400`, `401`, `403`, `404`, `409`, `422`, or `429`), Deck drops the request
right away. The same applies if no connection to the panel can be established; a new attempt works right away.
For any other answer, such as `502` or `504` from a proxy in front of the panel, on a timeout, and if the
connection breaks after sending, Deck keeps tracking it because the restart may still run. Check the server in
the panel then.

Wings uses the image configured in the panel at restart. Keep the digest reference selected until the update
completes. An actual panel test is still needed for switching to a new digest reference, registry failure with local
fallback, and the message after a rejected restart.

### Keep old settings

Before updating from Deck 0.14.3, check the process environment and `.env`. Keep the values that were in effect for
**Sichere Cookies** (secure cookies, `1` for on, `0` for off) and **Vertrauenswürdige Proxys** (trusted proxies). In
Deck 0.14.3, the process environment took precedence over `.env`. When both values were set in the same source, the
value under `NODVARD_DECK_…` took precedence. If the value under `NODVARD_DECK_…` was empty, the old value from the
same source was in effect. Copy that value into the panel. A blank panel field does not override an existing setting.
Copy an old value into the panel only if it was in effect. Then remove `LATTICE_COOKIE_SECURE`
and `LATTICE_TRUSTED_PROXIES` from both sources. For other old variable names, see the
[0.15.0 upgrade notes](release-notes/0.15.0.md#rename-old-settings).

Examples of conflicting values in the same source

| Panel field | New name | Old name | Keep in the panel |
| --- | --- | --- | --- |
| **Sichere Cookies** | `NODVARD_DECK_COOKIE_SECURE=1` | `LATTICE_COOKIE_SECURE=0` | `1` |
| **Vertrauenswürdige Proxys** | `NODVARD_DECK_TRUSTED_PROXIES=192.0.2.10` | `LATTICE_TRUSTED_PROXIES=192.0.2.0/24` | `192.0.2.10` |

For automatic detection, leave **Sichere Cookies** blank and clear any cookie overrides from the environment
and `.env`. If only the old cookie setting remains, Deck starts in emergency mode.

### Release grant

The Pelican image has a different digest and requires its own grant using the same trusted release keys. After
the release build, the publisher additionally signs:

```sh
python scripts/release_grant.py sign v<VERSION> --pelican --key <current.pem> --expect-digest sha256:<DIGEST> --verify-attestation --upload
```

Use the digest from the `pelican-image` job. This attaches `freigabe-pelican.json` and `freigabe-pelican.json.sig`
to the Deck release, separately from the normal `freigabe.json`. New grants are valid for at most 90 days. Without
a valid grant, Deck still shows the update and disables the restart button.

Publish the release with both files, then set `:stable` from the release workstation:

```sh
python scripts/release_grant.py promote-pelican v<VERSION> --grant-dir .
```

The command checks that the local and publicly downloadable grants cover the same digest. A newer built image
with a valid public grant takes precedence. The current `:stable` version can stay the same or advance. Run every
promotion from the same release workstation. It runs concurrent invocations one at a time across user accounts.
Docker Buildx and write access to ghcr.io are required. If promotion fails, run the command again with a valid grant.

Maintain public release keys only in `deploy/updater/nodvard_deck_updater/trust.py`. After a key change, run
`python scripts/release_grant.py sync-keys` to regenerate the backend's `release_keys.py`. A test compares the backend
keys with `trust.py`.

## Limitations

Docker features require access to a Docker Engine.

Deck must be able to reach managed external servers from Wings through SSH. Configure the network rules and reachable
SSH ports accordingly.

Nodvard Deck is licensed under the PolyForm Noncommercial License 1.0.0 and its source is viewable. Offering it as a
hosted service requires an agreement with Nodvard.
