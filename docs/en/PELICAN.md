# Running Deck on a Pelican Panel

The additional image adapts the official Deck image to Pelican. It runs without root, uses the single allocated port
for the interface, API, and WebSocket, and persists data in `/home/container/data`. Keeping a separate data directory
also separates application data from files managed through Pelican's file manager. Deck only writes temporary files to
`/tmp` outside `/home/container`, so the root filesystem may be read-only.

## Build the image and import the egg

1. Build at the repository root and push the result to the panel's registry:
   `docker build -f deploy/pelican/Dockerfile -t registry.example/nodvard-deck-pelican:0.14.3 .`
2. Change only the registry image in `deploy/pelican/egg-nodvard-deck.json`, then import the file under
   **Administration > Eggs > Import**.
3. Create a server with exactly one TCP allocation. Pelican supplies `SERVER_PORT`. Deck needs no second port and does
   not assume port 8080.
4. Start the server, open its allocated address, and enter the `Einrichtungscode` shown in the console into the setup
   assistant.

The egg follows the format of the [official generic Python egg](https://github.com/pelican-eggs/generic/blob/main/python/egg-pterodactyl-python-generic.json).
When stopping or restarting from the panel, Wings sends SIGINT through the [stop value `^C`](https://pelican.dev/docs/eggs/creating-a-custom-egg/#stop-command) so Deck shuts down gracefully.
When using a reverse proxy, enter its network as a trusted proxy. Enable secure cookies only when the server is
available exclusively through HTTPS.

## Updates and limitations

For an update, build an additional image from a new fixed Deck version, change the egg's image, and let Pelican recreate
the server. Back up `/home/container` first. The built-in update helper does not work under Pelican. Docker features also
need access to a Docker Engine and do not work without it.

Deck must be able to reach managed external servers from Wings through SSH. Configure the network rules and reachable
SSH ports accordingly.

Nodvard Deck is licensed under the PolyForm Noncommercial License 1.0.0 and its source is viewable. Offering it as a
hosted service requires an agreement with Nodvard.
