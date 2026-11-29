"""Die vier Vorlagen für neue Bots: Dateien, Image und Startskript."""
from __future__ import annotations

from dataclasses import dataclass, field

PYTHON_IMAGE = "python:3.13-slim"
NODE_IMAGE = "node:22-slim"

_PY_START = """#!/bin/sh
set -e
mkdir -p /data/home /data/tmp /data/.cache
[ -d /data/venv ] || python -m venv /data/venv
if [ "$(sha256sum /app/requirements.txt | cut -d' ' -f1)" != "$(cat /data/.req.sha 2>/dev/null)" ]; then
  /data/venv/bin/pip install -r /app/requirements.txt
  sha256sum /app/requirements.txt | cut -d' ' -f1 > /data/.req.sha
fi
exec /data/venv/bin/python /app/main.py
"""

_NODE_START = """#!/bin/sh
set -e
mkdir -p /data/home /data/tmp /data/.cache
cp /app/package.json /data/package.json
[ -f /app/package-lock.json ] && cp /app/package-lock.json /data/package-lock.json
if [ -f /app/package-lock.json ]; then npm ci --prefix /data; else npm install --prefix /data; fi
exec node /app/index.js
"""

_PY_MAIN = """import time

print("Hallo von deinem Bot", flush=True)
while True:
    time.sleep(60)
    print("Ich laufe noch", flush=True)
"""

_NODE_MAIN = """console.log("Hallo von deinem Bot");
setInterval(() => console.log("Ich laufe noch"), 60000);
"""

_DISCORD_PY = """import os

import discord

# Das Token legst du bei den Geheimnissen des Bots als DISCORD_TOKEN ab.
token = os.environ.get("DISCORD_TOKEN")
if not token:
    raise SystemExit("DISCORD_TOKEN fehlt. Lege es bei den Geheimnissen des Bots an.")

intents = discord.Intents.default()
intents.message_content = True
client = discord.Client(intents=intents)


@client.event
async def on_ready():
    print(f"Angemeldet als {client.user}", flush=True)


@client.event
async def on_message(message):
    if message.author == client.user:
        return
    if message.content == "!ping":
        await message.channel.send("pong")


client.run(token)
"""

_DISCORD_NODE = """const { Client, GatewayIntentBits } = require("discord.js");

// Das Token legst du bei den Geheimnissen des Bots als DISCORD_TOKEN ab.
const token = process.env.DISCORD_TOKEN;
if (!token) {
  console.error("DISCORD_TOKEN fehlt. Lege es bei den Geheimnissen des Bots an.");
  process.exit(1);
}

const client = new Client({
  intents: [GatewayIntentBits.Guilds, GatewayIntentBits.GuildMessages, GatewayIntentBits.MessageContent],
});
client.once("ready", () => console.log(`Angemeldet als ${client.user.tag}`));
client.on("messageCreate", (message) => {
  if (!message.author.bot && message.content === "!ping") message.channel.send("pong");
});
client.login(token);
"""

_PACKAGE = '{\n  "name": "bot",\n  "version": "1.0.0",\n  "private": true,\n  "dependencies": {%s}\n}\n'


@dataclass(frozen=True)
class Template:
    id: str
    label: str
    description: str
    image: str
    node: bool
    secret_names: tuple[str, ...] = ()
    files: dict[str, tuple[str, str]] = field(default_factory=dict)
    """Pfad unter `code/` -> (Inhalt, Dateimodus)."""


def _template(id_: str, label: str, description: str, node: bool, main: str, extra: dict[str, str],
              secret_names: tuple[str, ...] = ()) -> Template:
    files = {".start.sh": (_NODE_START if node else _PY_START, "0755"), ("index.js" if node else "main.py"): (main, "0644")}
    files.update({path: (content, "0644") for path, content in extra.items()})
    return Template(id_, label, description, NODE_IMAGE if node else PYTHON_IMAGE, node, secret_names, files)


TEMPLATES: dict[str, Template] = {t.id: t for t in (
    _template("python", "Python", "Ein einfacher Bot in Python.", False, _PY_MAIN, {"requirements.txt": ""}),
    _template("node", "Node.js", "Ein einfacher Bot in Node.js.", True, _NODE_MAIN, {"package.json": _PACKAGE % ""}),
    _template("discord-python", "Discord (Python)", "Ein Discord-Bot mit discord.py.", False, _DISCORD_PY,
              {"requirements.txt": "discord.py>=2.4,<3\n"}, ("DISCORD_TOKEN",)),
    _template("discord-node", "Discord (Node.js)", "Ein Discord-Bot mit discord.js.", True, _DISCORD_NODE,
              {"package.json": _PACKAGE % '\n    "discord.js": "^14.16.0"\n  '}, ("DISCORD_TOKEN",)),
)}
