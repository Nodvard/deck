# syntax=docker/dockerfile:1
# Der Release-Bau übergibt den Digest des Deck-Abbilds, ein Bau aus dem Checkout nodvard-deck:pelican-base
# (docs/19-PELICAN.md). Die Vorgabe hebt scripts/release.py mit jeder Version an.
ARG BASIS=ghcr.io/nodvard/deck:0.16.0
FROM ${BASIS}

LABEL org.opencontainers.image.url="https://nodvard.com" \
      org.opencontainers.image.documentation="https://github.com/nodvard/deck/blob/main/docs/en/PELICAN.md"

USER 0:0
RUN groupadd --gid 1001 container \
    && useradd --uid 1001 --gid container --home-dir /home/container --create-home --shell /bin/sh container \
    && mkdir -p /home/container/data \
    && chown -R container:container /home/container \
    && chmod 1777 /home/container /home/container/data

COPY --chmod=755 deploy/pelican/entrypoint.sh /pelican-entrypoint.sh
COPY --chmod=755 deploy/start.sh /usr/local/bin/nodvard-deck-start

ENV HOME=/home/container \
    NODVARD_DECK_HOSTING=pelican \
    NODVARD_DECK_DATA_DIR=/home/container/data \
    NODVARD_DECK_EXT_DATA_DIR=/home/container/data/ext \
    NODVARD_DECK_DATABASE_URL=sqlite+aiosqlite:////home/container/data/lattice.db \
    NODVARD_DECK_MASTER_KEY_PATH=/home/container/data/master.key \
    NODVARD_DECK_VAULT_KEYRING_PATH=/home/container/data/vault_keyring.json \
    NODVARD_DECK_JWT_SECRET_PATH=/home/container/data/jwt_secret.key \
    NODVARD_DECK_FRONTEND_DIST=/app/frontend/dist \
    NODVARD_DECK_EXTENSIONS_DIR=/app/extensions \
    STARTUP="uvicorn nodvard_deck.main:app --host 0.0.0.0 --port {{SERVER_PORT}} --ws-max-size 1048576 --no-proxy-headers"

WORKDIR /app
USER container:container
HEALTHCHECK NONE
ENTRYPOINT ["/pelican-entrypoint.sh"]
