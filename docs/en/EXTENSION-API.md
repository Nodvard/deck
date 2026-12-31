# The Extension Interface

> The Nodvard Deck interface is currently available in German only; an English interface is planned. UI labels are given in English with the German original in quotes.

The core does not know about any particular extension. It knows **capabilities**. An extension declares which
of them it fulfills, and the core uses them generically.

This document is the specification. The matching, importable contract lives in
`sdk/python/nodvard_sdk/`.

The executable SDK example [hello-world](../../extensions/hello-world/extension.toml) remains in the source tree as a
template for extensions and for integration tests. It is not included in the standard image.
For a custom build, select it explicitly in `NODVARD_DECK_EXTENSIONS`,
see [module selection when building](../../deploy/README.md#bauen).

From the repository, verify the manifest and loading through the real extension path without any other services:

```bash
PYTHONPATH=sdk/python python -c "from pathlib import Path; from nodvard_sdk import load_manifest; print(load_manifest(Path('extensions/hello-world/extension.toml')).entrypoint)"
cd backend && pytest -q tests/test_extensions_api.py -k sdk_example
```

The test enables the extension through the loader and reads fixed example data from
`GET /api/v1/ext/hello-world/examples`. Access without a login or without `hosts.read` remains denied.

---

## 1. Anatomy of an extension

```
extensions/shield/
├─ extension.toml            ← manifest, readable without importing code
├─ settings.schema.json      ← settings as a JSON Schema
├─ root-helper/              ← helper script for commands as root
├─ migrations/               ← own Alembic branch
├─ src/nodvard_deck_ext_shield/
│  ├─ __init__.py            ← contains  class Extension(NodvardExtension)
│  ├─ defender_api.py        ← APIRouter, schedules and ActionExecutor of the antivirus
│  ├─ ollama.py              ← connector type and AIProvider for Ollama
│  ├─ incident_queue.py      ← incident queue, survives a restart
│  └─ models.py              ← own tables (prefix ext_shield_; older: ext_nexus_soc_)
└─ frontend/
   ├─ build.mjs              ← builds src/SocPage.tsx into the ESM bundle dist/index.js
   └─ src/SocPage.tsx        ← the page, a named export of the bundle
```

An extension that is installed as a package of its own also has a `pyproject.toml`.

### Manifest (`extension.toml`)

The example is modeled on the manifest of Nodvard Shield (`extensions/shield/extension.toml`). Shield itself does not set
`requires`, `enable_on` and `stage`; they only show the syntax.

```toml
[extension]
id          = "shield"             # stable, lowercase, namespace for everything
legacy_ids  = ["nexus-soc"]        # optional: earlier IDs, see "Renaming an extension"
name        = "Nodvard Shield"
version     = "0.1.0"
api_version = "0.1.0"              # SemVer against nodvard_sdk.API_VERSION
author      = "…"
description = "Antivirus for all servers, plus the AI container watch."
icon        = "shield-alert"
entrypoint  = "nodvard_deck_ext_shield:Extension"
frontend    = "frontend/dist/index.js"    # optional
requires    = ["terminal>=0.1"]           # other extensions, optional
enable_on   = ["host_credential"]         # optional: see below
category    = "security"                  # optional: group in the module selection of the setup wizard
sort_order  = 10                          # optional: order within the group (default 100)
stage       = "beta"                      # optional: maturity, "stable" (default) or "beta"
editions    = ["dock"]                    # optional: fixed editions that ship the module

# What the extension asks of the core. The admin confirms this at installation.
# The core enforces it on EVERY ctx call.
permissions = [
  "hosts.read",
  "hosts.execute",          # run commands on hosts (only through the gate)
  "secrets.read:nexus-soc-*",
  "audit.write",
  "notify.send",
  "schedule.register",
  "net.outbound",
]

[settings]                  # JSON Schema; the core renders the settings page from it
schema = "settings.schema.json"
```

If a name in `permissions` is unknown, the module is not loaded. The error identifies the module ID, the
`permissions` manifest field, and the unknown name, but does not include other manifest values.

**Package name (`entrypoint`):** The Python packages of the bundled extensions are called
`nodvard_deck_ext_<id>` (hyphens in the ID become `_`, so `home-assistant` becomes `nodvard_deck_ext_home_assistant`) and live
under `extensions/<id>/src/`. This is the convention for new extensions; the core does not enforce
it. It imports exactly the module named in `entrypoint` and reads the manifest fresh from disk on
every start. **Third-party extensions that follow the old convention `lattice_ext_<id>` (or use any
other package name) therefore keep loading unchanged**; they do not have to be renamed. The bundled
extensions are no longer available under the old name (not even as an alias): extensions do not
import each other anyway (other extensions are reached only through `ctx.events` and `requires` +
`ctx.capabilities.query()`, see "Deliberately not available on the context" further down). If you
ever imported a module of a bundled extension directly, use the new name.

**SDK dependency (pip-installable extensions):** The SDK distribution is now called
`nodvard-sdk` (import name `nodvard_sdk`), the entry point group `nodvard_deck.extensions`. The old
import name `lattice_sdk` (including `LatticeExtension` and `LatticeError`), the old core package
`lattice` and the old group `lattice.extensions` are gone since 0.12: an extension that still uses them
is not loaded, and the extension list names the reason and the new name. Do not list the SDK as a
dependency in your `pyproject.toml`, not even under the old name `lattice-sdk`: Deck brings it along.
For development, install it from the source tree of the Deck version your module is made for:
`pip install ./sdk/python`.

**`category` and `sort_order` (optional):** The setup wizard shows the installed modules as tiles,
grouped by `category` (known: `servers`, `security`, `tools`, `connections`, `example`; anything
else, and a missing value, ends up under "More modules" („Weitere Module“)) and, within the group,
by `sort_order` (smaller = further up; on a tie, by name). The values are also in `GET /extensions`. Modules with
`example` (examples for developers such as hello-world) are not shown in the wizard; they only appear under
Settings → Extensions („Einstellungen → Erweiterungen“).

**`stage` (optional):** Maturity of the extension, `stable` (default when the field is missing) or `beta`. For `beta`
the interface shows a quiet "Beta" badge (Settings → Extensions, the wizard, the menu and above the extension's page)
with a note that the module works but is not yet as thoroughly tested as the rest. The extension itself does not
have to do anything. An unknown value (a typo or a maturity level only a newer core knows) counts as `beta`; the extension still
loads.

**`enable_on` (optional):** Events on which the core switches the extension on automatically.
`host_credential` means that a server received an SSH login. The core only switches an extension
on automatically if it is marked untouched and its requested permissions are already confirmed.
Switching it on or off manually removes that marker. The audit log records `extension.auto_enabled`.
Administrators enable Terminal and confirm its SSH permissions under **Settings → Extensions**.

**New permissions after an update:** If an enabled module requests permissions at startup that are not confirmed
yet, the core looks at where it comes from. A bundled module (`source = "bundled"`, whose row already belonged to it
before the start) keeps running: the new permissions from its manifest in the image count as confirmed with the
update, and the audit log records `extension.permissions_updated` with the list. A self-installed package, even with
the name or id of a bundled module, stays enabled but only loads after confirmation under **Settings → Extensions**.
Deck creates a notification for it (`deck.extension_permissions`).

**Permissions without effect:** An entry whose scope cannot grant anything does not make the manifest invalid. This
applies to `net.outbound:` with a host name instead of an IP network and to an empty scope such as `hosts.read:`.
The SDK lists it in `ignored_permissions` (computed from `permissions` only), the core never grants it, never asks for it, and warns once per list in
the log and with a notification. For names, the manifest needs `net.outbound` without a scope.

**`editions` (optional):** Fixed editions that ship the module (today `dock` for Nodvard Dock). A fixed edition only
serves modules that name it here: settings, test, interface and the routes under `/api/v1/ext/<id>/`. The core does not
know any extension by name for this; it only reads this marker. Empty = only in Nodvard Deck, where modules are chosen
freely.

**Reserved IDs:** `core` belongs to the core, which uses it as the `ext_id` of actions someone starts in the
interface. If it appears as `id`, in `legacy_ids` or in `adopts.from`, the extension does not load (list:
`RESERVED_EXTENSION_IDS` in the SDK): otherwise it would read these actions, command included, as its own through
`ctx.actions.list()`.

**Why the manifest is a file and not a Python constant:** The core must be able to read
the manifests of all extensions — including disabled and broken ones — without importing
their code. An import is code execution; a broken or switched-off extension must not run
just because it is shown in the registry.

### Renaming an extension: `legacy_ids`

The ID (`id`) is the namespace for everything. If an extension still needs a new ID, it lists the earlier one in
`legacy_ids` (this is how Nodvard Shield moved from `nexus-soc` to `shield` in 0.7):

```toml
[extension]
id         = "new-name"
legacy_ids = ["old-name"]
```

After several renames, all earlier IDs are listed, the most recent first (`["middle-name", "old-name"]`). Without
`legacy_ids` (the normal case) nothing changes. Only if data of another extension is still stored under its own
`id` does the new one wait for an admin's consent (see "Conflicts" below).

**Basic idea: the ID changes, the stored data does not.** Nothing is copied, renamed or migrated. A way back to the old
image finds its data unchanged.

**Rules in the manifest:** every old ID is a valid ID (`a-z`, `0-9`, `-`), none appears twice, and the extension's own
`id` is not in the list; reserved IDs such as `core` are not allowed either. Otherwise the extension does not load.

**Storage ID.** The core looks for the registry row like this:
1. If there is a row with the new ID, that one applies. If it belongs to another extension, the new one first
   waits for an admin's consent (see "Conflicts" below).
2. Otherwise the first existing row in the order of `legacy_ids` applies. The log says
   "Erweiterung 'neuer-name' nutzt den gespeicherten Stand von 'alter-name'." (extension 'new-name' uses the stored
   state of 'old-name').
3. If there is none, a row with the new ID is created, as for any new extension.

The `id` of that row is the **storage ID**. Everything that is stored permanently and read again after a way back
hangs on it:
- settings, state and permissions (the registry row itself),
- the markers `extension.untouched.<storage ID>` and `extension.test.<storage ID>`,
- the schedules (`jobs.ext_id` and with it the run history); no duplicate jobs are created,
- the data folder (see below).

Everything else runs under the **new** ID: addresses `/api/v1/ext/<id>/…`, pages, widgets, capabilities, new actions,
notifications, audit entries, loggers and live channels.

**What still works with the old name:**
- **Addresses:** the core additionally mounts the routes under every old ID (`/api/v1/ext/<old>/…`, same login check,
  marked as deprecated in the OpenAPI schema, throughout 1.x). The core addresses `/api/v1/extensions/<old>/…` and the
  bundle resolve the old ID. Saved links, open tabs with an old bundle and the app keep working without changes.
  `request.url_for` always builds the new address. New code only uses the new ID; the API names the old ones in
  `legacy_ids` and `legacy_ext_ids` ([API, section 7](API.md#7-compatibility)).
- **Interface:** the web interface follows the rename by itself. `/ext/<old>/<page>` and `/settings/extensions/<old>`
  redirect to the new ID, replacing the history entry (query and anchor are kept). Dashboard widgets keep their
  position, size and visibility. Notifications, audit log and actions show the extension's name, also for entries under
  the old ID.
- **Tables:** the prefixes of all IDs are allowed (`ext_new_name_*`, `ext_old_name_*`). Existing tables keep their
  name, new ones get the new prefix. The tables belong to all IDs together.
- **Migrations:** shipped revisions, their branch name and their file names stay unchanged; only the folder moves.
- **Actions:** `ctx.actions.list()`, `result()` and `proposer_labels()` also see proposals under an old ID. Action
  types do not change; execution goes by type.
- **Live messages:** `ctx.ws.broadcast` sends only on `ext.<new>.<channel>`. Widgets must name the new identifier in
  `Refresh(ws_channel=...)`, otherwise they get no live messages any more. Open pages with an old state get them again
  after a reload.
- **`requires`:** if another extension still names the old ID, it keeps seeing the capabilities of the renamed one.
- **Data folder:** the first non-empty folder under `data/ext/`, in the order storage ID, new ID, old IDs. An empty
  folder, for example one an earlier start created, does not hide a filled one. If all are empty, the first existing one
  is used; if there is none, `data/ext/<storage ID>` is created. A folder that cannot be read counts as filled. Nothing
  is moved.
- **Backups:** extensions are also recognized under their old IDs. A backup with the old row does not produce a
  "does not exist here" warning when restored.
- **Secrets:** they are found by their label. Labels and permission patterns such as `secrets.read:old-name-*` stay.

**Conflicts:**
- **Old extension still installed:** if a folder with the old ID is still there (even with a broken manifest), or the
  old extension is installed as a package with a readable manifest, the new one is not loaded. The log says
  "Erweiterung '…' wird nicht geladen: Die alte Kennung „…“ gehört noch zu einer installierten Erweiterung …"
  (the old ID still belongs to an installed extension). The old one keeps loading as long as its manifest is
  readable. Fix: remove the old folder or package.
- **Duplicate migrations:** if the same migrations are in two extension folders (for example after unpacking over an
  old state), startup stops with "Die Migrationen der Erweiterungsordner „…“ und „…“ sind doppelt …" (the migrations
  of the extension folders … are duplicated). The message is also on the rescue page. So empty `extensions/` before
  unpacking over an old state.
- **Shared old ID:** if two extensions name the same old ID, neither is loaded.
- **Data of another extension:** if data of another extension is already stored under one of the new extension's IDs
  (its `id` or one from `legacy_ids`), the new one only takes it over once an admin (`extensions.manage`) allows it.
  - "Data of another extension" means a registry row that has the ID as its `id`, as `id` in its stored manifest or in
    that manifest's `legacy_ids`, and belongs to a different extension (a different `id` in the stored manifest, or a
    package wants to replace a bundled module). For an earlier ID, actions and vault entries under it count too when
    no row is left for them.
  - Until then it is not loaded. The log says "Unter „…“ liegen noch gespeicherte Daten einer anderen Erweiterung. Die
    neue übernimmt sie erst, wenn ein Admin das unter Einstellungen → Erweiterungen erlaubt." (stored data of another
    extension is still under …; an admin has to allow the takeover first).
  - It is allowed on the previous extension's card ("Übernahme erlauben", `POST /api/v1/extensions/<new>/takeover`);
    the audit log then has `extension.takeover_allowed`. The takeover applies from the next start; until then the card
    says it is allowed, and neither extension runs.
  - The consent covers the ID, the source (package or folder) and the permissions the new one had when it was given,
    not one particular package. If it later wants more permissions or comes from a different source, Deck asks again.
    If it is missing at a start, the consent ends.
  - If the new one wants more permissions than the previous one had, allowing it switches the previous row off, and no
    occasion from `enable_on` switches it on by itself; the new one is then switched on deliberately, as with `adopts`.
  - Going back to the previous extension after a takeover asks again too, because the row then carries the new one's
    manifest.
  - A rename applies without asking if nothing is stored under the ID, or if the new extension is bundled and all
    affected rows are bundled too (like `docker` with `service-matrix`). A row that already carries the new one's
    manifest is its own; what was taken over before this version stays taken over.
  - Reason: otherwise an installed package with the ID of a removed module would get its row including state, settings,
    actions and vault entries. If the module was switched on, the package would run on the next start with all
    permissions from its own manifest, without anyone switching it on.
  - A waiting extension does not count as a claim, so a package with an earlier ID of a bundled module (such as
    `service-matrix`) does not push it out. If two packages want the same data, both wait.
  - Data under an ID with neither a row nor actions or vault entries (only a data folder, say) is not recognized; that
    only happens if someone deletes rows by hand.

**Orphaned twin.** After "fresh install with the new ID → way back to the old image → new again", or with several old
rows, only one row applies (order as above). Any other one stays untouched and is never loaded, never switched on
automatically, never changed and not listed in `GET /extensions`. Changing calls through the old core address
(`/api/v1/extensions/<old>/…`) then answer with `409`; reading still works. The log says "Erweiterung 'neuer-name'
nutzt die Zeile '…'; die Zeile der alten Kennung '…' bleibt unverändert liegen und wird nicht geladen." What was set up
under the old ID during the way-back period (settings, schedules) does not come along.

**Limits:**
- **Server providers:** an extension that creates servers (`hosts.write`, `ctx.hosts.upsert_discovered()`) cannot be
  renamed yet: the servers and their tags carry the provider's ID (`provider_ext_id`, `managed_by_ext_id`). The core
  refuses `legacy_ids` together with `hosts.write` during discovery ("Erweiterungen, die Server anlegen, können noch
  nicht umbenannt werden (legacy_ids zusammen mit hosts.write)."); the extension is not loaded, and the reason is in
  the log and in the extension's row. All other permissions work.
- `GET /jobs?ext_id=` filters by the storage ID, `GET /capabilities` only names the new ID.

### Taking over part of another module: `adopts`

When a part moves from one module into its own (this is how Pi-hole moved out of "Network" into the module `pihole`),
the new module names the source in `[[extension.adopts]]`:

```toml
[[extension.adopts]]
from     = "network"                            # ID of the module that had the part so far
settings = "pihole"                             # this section of its settings becomes the module's own
widgets  = { pihole = "status" }                # tiles on the dashboard: old ID = own ID
routes   = { "/pihole" = "/summary" }           # old address below /api/v1/ext/network = own route
secrets  = ["network-pihole-password"]          # vault entries that become the module's own
```

Everything except `from` is optional; an unknown key is an error in the manifest.

**When the takeover happens:** once, when the new module is discovered for the very first time, and only from a row
that already existed before this start. On a fresh installation both modules are simply new. The source's row stays
unchanged, so a way back to the old image finds it as it was. The audit log records `extension.adopted` (`from`,
`settings`, `enabled`, `widgets`, `secrets`, `extra_permissions`).
- **Settings:** the source's `settings` section, as a copy.
- **On/off:** switched on if the source was on, the section is really filled in (not just defaults) **and** the source
  already had all permissions of the new module (its `granted_permissions`). Otherwise it stays off until someone
  switches it on on purpose; missing permissions are listed in `extra_permissions` and in the log. Either way the on/off
  state counts as chosen, so `enable_on` does not switch the module on by itself.
- **Tiles:** on every dashboard in the same place, with size and visibility. If the new tile is already there, no second
  one is added.
- **Vault:** entries owned by the source that the new module may read via `secrets.read:` belong to the new module
  afterwards.
- **Old addresses (`routes`):** while the new module is on, `/api/v1/ext/<from>/<old>` answers like the module's own
  route (same login check, same permissions, marked deprecated in the OpenAPI schema). If the loaded source still serves
  an old address itself, it stays with the source (log: "… bedient … selbst, keine Weiterleitung."). An old address
  without a matching own route is reported in the log when the module is switched on.

**Only between bundled modules:** the takeover happens only if the new module **and** the source are bundled
(`source = "bundled"`, from the `extensions/` folder). A package installed later (pip) with `adopts` takes over nothing
and does not hook into another module's addresses. The log then says "Erweiterung '…' (pip) übernimmt nichts von '…': nur
mitgelieferte Module übernehmen voneinander."

**Each id only once:** if an id turns up twice (say, a package with the id of a bundled module), the first find counts,
and the `extensions/` folder is searched before the packages. Any further find is not loaded; the log says
"Erweiterung '…' (pip, …) wird nicht geladen: Die Kennung gibt es schon (bundled, …)." So a package cannot replace a
bundled module along with its settings, permissions and takeover. In `adopts.routes`, `.` and `..` are not allowed as a
part of the address.

The old addresses remain in all 1.x releases (marked deprecated) and go away with 2.0 at the earliest
([API, section 7](API.md#7-compatibility)).

### Settings schema: `settings.schema.json` and the `x-*` additions

From the JSON Schema, the core builds the extension's settings page (Settings → Extensions –
„Einstellungen → Erweiterungen“). Supported are `type` (`string`, `integer`, `number`, `boolean`,
`array`, `object`), `title`, `description`, `default`, `enum`, `required`, `properties`, `items`
and `pattern`. In addition, these additions (all optional; unknown ones are ignored):

| Addition | Where | Effect |
|---|---|---|
| `x-advanced` | field | Appears under "Advanced" („Erweitert“), collapsed. |
| `x-hidden` | field | Is not displayed (internal state). At the top level, `PUT /extensions/{id}/settings` ignores the field; it belongs to the extension's own routes (`ctx.settings.set()`). |
| `x-item-title` | list of objects | What an entry is called ("Add server" – „Server hinzufügen“). |
| `x-enum-labels` | field with `enum` | Readable texts per value: `{"all": "Alle Updates"}` ("All updates"). |
| `x-warning` | field | Yellow notice below the heading, shown right while entering, e.g. when the field weakens a protection. Short: the reason and what to do. |
| `x-widget: "schedule"` | text (cron) | Schedule picker instead of a cron field. `PUT /extensions/{id}/settings` checks the expression like registering the job does and rejects an invalid one with `422`; empty stays allowed (then the extension's default applies). |
| `x-widget: "host"` | text or list of texts | Choice from the servers (value = server name, from `GET /hosts`). List: chips with "Add server" („Server hinzufügen“). Without a server list: a text field or word list. |
| `x-widget: "host-tag"` | text or list of texts | Like `host`, but a choice from the servers' tags, with a count. A stored tag that no longer exists stays visible. |
| `x-widget: "remote-select"` | text | Selection list that the extension supplies itself (e.g. the models of an AI server). Needs `x-options-url`. If the query fails or the list is empty, a text field and the reason appear. |
| `x-options-url` | `remote-select` | Path under `/api/v1`, e.g. `/ext/shield/ai/models?which=primary`. The interface sends no form values along; the extension only asks for what is stored (no address parameter – otherwise the route would be a way to send requests to arbitrary addresses, including the key). After entering a new address: save, then "Reload" („Neu laden“). Response: `{"options": [{"value": "…", "label": "…"}], "error": null}`; on problems `options: []` and `error` as a German sentence (no error status). |
| `x-empty-label` | selection | Text for "nothing selected" (default "– nicht gesetzt –", i.e. "– not set –"), e.g. "alle Server" ("all servers"). |
| `x-generate` | text | Button next to the field (caption `label`, default "Zufällig wählen", i.e. "Choose randomly") that inserts `prefix` plus `length` random characters from `a-z0-9`: `{"label": "Zufällig wählen", "prefix": "nodvard-", "length": 20}`. The randomness comes from the browser's `crypto.getRandomValues`. The result must satisfy the field's `pattern` (and fit in `maxLength`), otherwise the interface inserts nothing; a test checks this for the bundled extensions. |
| `x-qr-url` | top level | Path under `/api/v1`, e.g. `/ext/ntfy/subscribe-link`. A card with a QR code and the link as text appears below the form. The response includes `url`, `text`, and `error`. When `qr_url` is set, the card uses that URL with the optional instructions in `qr_text`. Otherwise it uses `url` and `text`. If no link can be built, `error` contains a German sentence and the status is `200`. The extension builds the link from the saved settings, and the interface reloads after every save. The link must not contain a secret. |
| `pattern` | text, words of a list | Regular expression (as in JSON Schema, not anchored). The interface shows the message at the field and disables "Save"; the backend checks the same (`422`). Empty values are always allowed. |
| `x-pattern-message` | next to `pattern` | German message when the pattern does not match (default: "Das Format stimmt nicht.", i.e. "The format is not correct."). |
| `minimum`, `maximum` | number (`integer`, `number`) | Smallest and largest allowed value, both inclusive. The UI limits the field and shows "Erlaubt sind Werte von 2 bis 59." ("Allowed are values from 2 to 59.") next to it; `PUT /extensions/{id}/settings` checks the same (`422`). The backend always rejects `NaN` and infinity. Empty stays allowed (then `default` applies). A value stored before the bound existed stays as it is: the extension should clamp it itself when reading. |
| `enum` with numbers | number (`integer`, `number`) | A selection list that stores a **number**, not text; `x-enum-labels` names the values readably (`{"10": "alle 10 Minuten"}`, "every 10 minutes"). A stored value the list no longer offers stays visible ("7 (nicht mehr wählbar)", i.e. "7 (no longer selectable)"); the field reports it and disables "Save". The backend rejects such a value with `422` and names the field's **title** instead of its path. For intervals in minutes that run as a schedule `*/N`, offer only divisors of 60 (e.g. 5, 6, 10, 12, 15, 20, 30): `*/7` would run at :49, at :56 and again at :00. A value stored earlier runs with the next smaller divisor (7 → 6, 25 → 20); the extension does this itself when reading (Nodvard Shield `steps.minute_step`, System `warn_interval_min`). |
| `x-test-message` | top level | `true` if the extension provides a `NotificationChannel`: the connection card shows "Send test message" („Testnachricht senden“). |
| `x-secrets` | top level | List of the secrets (vault labels): `{"label": "proxmox-token:{name}", "title": "…", "description": "…", "per_item": "connections", "optional": true}`. `per_item` creates one secret per entry of the named list (via its `name`); if an entry disappears or is renamed when saving via `PUT /extensions/{id}/settings`, the core deletes its secret, and a newly created entry starts without one (an old secret under the same name is deleted). `optional: true`: the extension also works without it; if a non-optional secret or a `required` field is missing, `GET /extensions` reports `needs_setup`. |
| `x-secret-bound-to` | entry in `x-secrets` | Fields the secret is bound to: with `per_item`, field names of the entry (`["base_url"]`), otherwise paths like `pihole.url`. If one of them changes via `PUT /extensions/{id}/settings`, the core deletes the secret (response `secrets_cleared`, audit log `detail.secrets_cleared`), also for the first address (empty → value); without a stored value, the field's `default` counts. Other spellings of the same address are not a change: upper/lower case of scheme and host name, default port (`:80` for http, `:443` for https), trailing `/`, fragment (`#…`), missing scheme (= `http://`). A different path or query (`?…`) counts as a change. `PUT /extensions/{id}/secrets` only accepts the secret once one of the fields has a stored value or `default`, otherwise `409` („Erst die Adresse eintragen und die Einstellungen speichern, danach die Zugangsdaten hinterlegen.“, i.e. "First enter the address and save the settings, then store the credentials."). |

**Own routes for connections.** If an extension saves settings itself (`ctx.settings.set()`, e.g. via
its own `/connections` routes), the core deletes no secrets. The extension then calls
`ctx.secrets.delete(label)` itself when a connection is created or removed or its address changes.
For the comparison there is `nodvard_sdk.same_target(old, new)` (`True` = same target, by the same
rules as for `x-secret-bound-to`; the interface computes the same in
`frontend/src/lib/targetAddress.ts`). Proxmox VE and Proxmox-Backups do it this way.

**Testing the connection.** Every extension with settings gets the button "Test connection"
(„Verbindung testen“) in the interface (`POST /extensions/{id}/test`). For this, the core calls the
extension's `health()` (and `test()` of its `NotificationChannel`, if it provides one) and
translates technical errors into understandable German sentences (no response, credentials
rejected, certificate, address not found, redirect (3xx) …). For good messages it is enough to leave the HTTP
client's error text in `HealthReport.message`; with several connections, `HealthReport.details`
returns `{"name": {"healthy": bool, "error": "…"}}` per connection – this becomes the list "Result
per connection" („Ergebnis je Verbindung“). Secrets never belong in `message` or `details`; the
core blacks out known values anyway.

### Entry class

```python
from nodvard_sdk import NodvardExtension, ExtensionContext

class Extension(NodvardExtension):
    async def setup(self, ctx: ExtensionContext) -> None:
        """Register only. No I/O, no network access, no DB writes."""

    async def on_start(self, ctx: ExtensionContext) -> None:
        """Start background tasks. Use ctx.spawn() instead of asyncio.create_task()."""

    async def on_stop(self, ctx: ExtensionContext) -> None:
        """Clean up. Tasks started via ctx.spawn are stopped automatically."""

    async def health(self, ctx: ExtensionContext) -> HealthReport:
        """Optional. Feeds the registry UI and the notification center."""

    async def on_settings_changed(self, ctx: ExtensionContext, values: dict) -> None:
        """Optional. After every ctx.settings.set() -- after saving, get() already returns
        the new values. A set() in here does not trigger the hook again; an exception is
        logged and does not undo the save."""

    async def on_secret_changed(self, ctx: ExtensionContext, label: str) -> None:
        """Optional. A secret the extension may read (`secrets.read:<label>`) was created,
        replaced or deleted via the vault or the module settings. Called after saving;
        drop cached logins here. At most 10 seconds, an exception is logged. Not called for
        changes via ctx.secrets or after a restore (the extension starts fresh then)."""
```

The split into `setup` / `on_start` is not cosmetic: it lets the core collect **all**
registrations first (and thereby build routers, navigation and the widget catalog in one
go) before any background task runs and pushes events onto a bus that is still half
built.

### Receiving vault changes

An extension registers by overriding `on_secret_changed(ctx, label)` in its
`NodvardExtension` class. No separate registration call is needed. `label` is the
secret's key name and `ctx.ext_id` identifies the receiving module. The plaintext
is never included. Every loaded module with a matching granted `secrets.read:<label>`
permission receives the call, including patterns such as `service-*`. The secret's
owner does not have to be the receiving module.

The core commits first, then waits for the hooks. Reading the secret again in the hook
already returns the new value. This covers creation, replacement and deletion through
the vault and module settings, including automatic removal of a secret bound to a
changed address. Metadata changes alone do not trigger a call. Hooks of different
modules run concurrently, with at most ten seconds per module for all affected labels.
Errors and timeouts are logged; the saved value remains in place. The hook does not
inherit a user's identity.

Discard sessions, results and authentication failure pauses for the affected connection
in the hook. An in-flight request must not leave a valid cache entry or a new shared
session using the old value. The next connection and connection test read the secret
again. Changes made through `ctx.secrets` do not trigger the hook, so their caller must
invalidate its own cache.

The bundled modules handle credentials as follows:

| Modules | Behaviour when a secret changes | Evidence in `backend/tests/` |
|---|---|---|
| Pi-hole, Nginx Proxy Manager | Shared hook discards the session; connection tests log in afresh | `test_ext_pihole.py`, `test_ext_npm.py` |
| qBittorrent, Synology DSM | Hook discards the session, result and authentication pause per connection | `test_ext_qbittorrent.py`, `test_ext_synology.py`, `test_ext_synology_devices.py` |
| Home Assistant, Jellyfin, Plex, Uptime Kuma | Hook discards the result and authentication pause per connection | `test_ext_home_assistant.py`, `test_ext_jellyfin.py`, `test_ext_plex.py`, `test_ext_uptime_kuma.py` |
| Nextcloud | Hook discards the server information result and pause; WebDAV reads the app password per connection | `test_ext_nextcloud.py`, `test_ext_nextcloud_serverinfo.py` |
| Proxmox, Backups | Build connectors with the current token on every call, without a credential cache | `test_ext_proxmox.py`, `test_ext_backups.py` |
| Docker | Git fetch and head requests read the token per job; registry login reads the password per login | `test_ext_docker_git.py`, `test_ext_docker_registries.py` |
| Shield-Ollama | Generation, model lists and connection tests read the key on every call | `test_ext_shield_models.py` |
| ntfy | Sending and connection tests read the token on every call; additional channels read their URL from the vault | `test_ext_ntfy.py`, `test_ext_ntfy_kanaele.py` |
| Scripts | Read secret parameters on each execution, including after approval | `test_ext_scripts.py` |
| Vaultwarden | Public status requests without passwords or tokens; no credential cache | `test_ext_vaultwarden.py` |

A registry login is also stored on the Docker server. Changing its password in the
vault does not automatically log in there; the next explicitly requested login uses
the new password.

---

## 2. The `ExtensionContext`

The only object an extension receives from the core. Everything on it is
permission-checked and writes to the audit log where needed.

| Handle | Purpose | Permission |
|---|---|---|
| `ctx.api` | `include_router(r, permission=…, public=…)` → `/api/v1/ext/<id>/…`, without further arguments only with a login (see "Routes and login" below). If a route does not catch `HostUnreachable` or an SSH error itself, the core answers `502` with the reason in `detail` (not `500`, no traceback in the container log). For responses that stay open for a long time (such as a live log), `Depends(ctx.api.access_watch("<permission>"))` yields an object whose `await ended_reason()` returns `None` while account, permission and login still hold, otherwise the reason as a sentence; the route asks it regularly and then ends the response | —; `public=True`: `api.public` |
| `ctx.ui` | `register_page()`, `register_widget()`, `unregister_widget()`, `register_nav()` | — |
| `ctx.connectors` | `register_type(ConnectorType)` | — |
| `ctx.capabilities` | `provide(protocol_instance)` | per protocol |
| `ctx.actions` | `register(ActionSpec)`, `propose(ActionRequest)` (optionally with `standing_approval`, see section 3; as `proposed_by` a person counts only if the core knows them right now, an extension only under its own id, AI and schedule are free, otherwise `PermissionDenied`; older cores accepted anyone; if the extension itself is not the proposer, the audit log names it in `detail.via`; details in section 3, "Who proposes"), `check_standing_approval(granted_by_user_id, risk=…)` (would a standing approval by this person still apply today? `None` = yes, otherwise the reason), `waiting_count()` (how many proposals of all modules are waiting for approval, just the number) | `hosts.execute` and others; standing approval: `actions.standing_approval`; `waiting_count()`: `hosts.read` |
| `ctx.hosts` | `list()`, `get()`, `upsert_discovered()`, `mark_gone(provider_refs)`: marks the extension's own servers (only those of this extension) as no longer present at the provider, such as a guest deleted in Proxmox; the interface shows them greyed out and offers "Entfernen". A server that is already marked keeps its first timestamp (`gone_since`), and a later `upsert_discovered()` with the same ID clears the mark. Call it only for areas that were just read completely, never for a connection that could not be reached. Returns how many servers were newly marked. Older cores do not have the method. `set_status(provider_refs, status)`: sets only the state of the extension's own servers without reporting all other fields again, such as `HostStatus.DOWN` for the nodes of a connection that could not be reached (the start page then shows them as "nicht erreichbar") or `HostStatus.UNKNOWN` for guests whose list could not be read. Servers in maintenance and servers marked as no longer present are left alone, and the method does not set `HostStatus.MAINTENANCE` (`ValueError`). The next `upsert_discovered()` sets the reported state again. Returns how many servers changed; it sends no notification and no event. Older cores do not have the method | `hosts.read` / `hosts.write` (`mark_gone()`, `set_status()` and `upsert_discovered()` need `hosts.write`) |
| `ctx.exec` | `run(host, command)`, `stream(host, command)` (live output, e.g. live logs), `open_shell(host)`, `sftp(host)`. Also `run_argv(host, argv, stdin=None)` and `stream_argv(host, argv)`: the extension passes a list of words (`["docker", "compose", "-f", path, "config"]`), and the core joins them into the command line with POSIX quoting (`shlex.join`). A value from user input therefore never becomes shell syntax; for anything that is not fixed, this is the recommended way. Quoting does not protect against options: the program reads a value with a leading `-` as an option, so separate input values used as arguments from the rest with `--`. A string instead of a list, an empty `argv`, an empty first word, a first word like `NAME=value` (the shell would set it as a variable), a word that is not a string or a NUL character: `TypeError`/`ValueError` before any connection is made. Deny list and permission as with `run()`, checked against the joined line. `stdin` (text as UTF-8 or bytes) only goes to standard input, never onto the command line and never into the audit log; afterwards the process gets EOF, even for empty data (e.g. to check a file without writing it). The server's login shell has to be a POSIX shell (sh, bash, dash, zsh), as with `run()`. For `run()` and `run_argv()` without `stdin`, the core sends a command over 8000 bytes through standard input (except to Windows servers), because small SSH servers such as Dropbear otherwise drop the whole connection. Such a command must not contain a NUL character (`ValueError`). With `stdin` and for `stream()`, `stream_argv()` and `open_shell(command=…)` this is not possible (standard input belongs to the command, or the terminal would echo it): there a command over 8000 bytes fails before anything is sent, even to a server such as OpenSSH that would accept it, with an `SshError` whose text is a finished sentence (`readable = True`, „Der Befehl ist mit … Byte zu lang für eine SSH-Befehlszeile …“). Windows servers are exempt. Older cores do not have either method | `hosts.execute` |
| `ctx.secrets` | `get_handle(label)`, `exists(label)` (only with the permission for this label, a login secret counts as not present; older cores do not check this), `create()`, `delete(label)` (deletes the secret; `True` if there was one, otherwise `False`; audit log `extension.secret_removed`; older cores do not have it), `replace(label=, value=)` (new value in one step, the old one stays if it fails; `SecretUnavailable` if there is none; audit log `extension.secret_set`; older cores do not have it). An extension may replace or delete only its **own** secrets (created under its id or a former one, via `create()` or its settings page); otherwise `SecretNotOwned` (a kind of `PermissionDenied`) and the secret stays unchanged. Reading still follows the permission. No extension gets the two-factor secret of an account, not even for reading | `secrets.read:<label>` |
| `ctx.vault_use` | context manager that materializes a value in memory only. Permission and login secret are checked on the stored secret for the handle's ID, not on the label in the handle: a handle the extension builds itself reaches nothing that `get_handle()` would not return as well (otherwise `PermissionDenied` or `SecretNotOwned`, both naming only the label from the handle; `SecretUnavailable` if the ID does not exist) | same |
| `ctx.db` | AsyncSession factory, **only** on `ext_<id>_*` tables (after a rename also on the prefixes of the old IDs, see section 1 "Renaming an extension"). SQLite checks every statement: other tables (including `sqlite_master`), PRAGMA, ATTACH and schema changes end with `sqlalchemy.exc.DatabaseError` ("not authorized" or "access to … is prohibited") and a warning in the log. A session is valid only inside `async with`; afterwards every statement raises `RuntimeError` | — |
| `ctx.settings` | `declare(schema)`, `get()`, `set()`, `core(key)` (reads only the core settings `system.timezone` and `maintenance.windows`, otherwise `PermissionDenied`; older cores returned any) | — |
| `ctx.scheduler` | `register_job(JobSpec)`; On `POST /jobs/{id}/run`, the core checks the optional `manual_permission` and every permission in `manual_permissions` (`JobSpecWithManualPermissions`). `nodvard_sdk.current_job_actor()` gives the handler the authenticated user of that request, or `None` otherwise. If a user initiates a run through `trigger()`, the extension is responsible for checking the required permissions. `validate_schedule(schedule)` checks a cron expression exactly like `register_job()` does, without registering anything (`ValueError` with a German message): for schedules that an extension stores itself (such as a script's), check first, then store, because a stored broken schedule would make `register_job()` fail on the next start. Older cores do not have the method. If a job handler reports an expected failure with `NodvardError`, the run is shown as failed with that text, without a traceback (in the run log and in the container log); any other exception comes with a traceback. A scheduled run knows no person, even if the job was registered during a request; a manual run (`POST /jobs/{id}/run`) knows whoever started it (section 3, "Who proposes") | `schedule.register` |
| `ctx.events` | `publish(Event)`, `subscribe(pattern, handler)`; names start with `<id>.`, including `legacy_ids` and the storage ID for own names. Only the core may publish core events. Each handler receives its own copy of the event and inherits neither the caller's user nor action approval or SSH access (section 3, "Who proposes") | Own names need no extra permission. For other names, publishing requires `events.publish:<name>` and subscriptions require `events.subscribe:<pattern>` when the manifest declares subscription permissions. |
| `ctx.notify` | `send(Notification, raise_on_failure=False)` → `NotifyResult` (`notification_id`, `suppressed`, `delivered`) – with `raise_on_failure=True` it raises `NotificationNotDelivered` if there were channels and none delivered (for "try again"); `would_suppress(host_id=…, host_ids=…)` only asks whether a maintenance window would currently silence a notification (see below) | `notify.send` |
| `ctx.audit` | `log(entry)`. Extensions write under their own name, for example `<id>.<event>`. Actions whose name starts with `mfa.`, `auth.`, `login.`, `system.` or `user.` (case and surrounding spaces do not matter) are written only by the core, because it reads them back and decides on them: the call then raises `ValueError` and writes nothing. With `actor=` a person is the actor of the entry only if the core knows them right now: the user of the running request (the core remembers them when it checks the access token, for example via `Depends(ctx.api.current_actor)`) or, while the core runs an action, whoever proposed and approved it (section 3, "Who proposes"). Otherwise the core writes the entry under the extension and keeps the named actor only in `detail.on_behalf_of` (older cores took anyone) | `audit.write` |
| `ctx.http` | preconfigured `httpx.AsyncClient` with target checking, plus `websocket(url, …)`. The target check only covers the start address: `websocket()` never follows redirects (3xx) during the handshake (`async with` then raises a `ConnectionError` with a German message, no second connection is made); `get()`, `post()`, `request()` and `stream()` never follow them either: a response with status 3xx comes back unchanged, and the extension queries the new address itself. `follow_redirects=True` (or any other true value) raises `ValueError` before a request goes out, also with `insecure_tls=True`; `follow_redirects=False` is still allowed. Reason: the check of allowed addresses (`net.outbound`) only knows the address of the call and would never see the target of a redirect. `ctx.http` never uses a proxy from the environment (`HTTP_PROXY`, `HTTPS_PROXY`, `ALL_PROXY`, for `websocket()` also `WS_PROXY`, `WSS_PROXY`, `SOCKS_PROXY`), every connection goes directly to the checked address; `SSL_CERT_FILE` and `SSL_CERT_DIR` still apply. `peer_certificate(url)` only reads the certificate of an `https://`/`wss://` target (SHA-256 fingerprint, `trusted`: valid according to the certificate authorities) without sending a request. `pinned_sha256=` on `get()`, `post()`, `request()`, `stream()` and `websocket()` accepts exactly the certificate with this fingerprint and otherwise aborts in the TLS handshake with `CertificateMismatch` before a single byte of the request is sent (for self-signed certificates when something secret goes out; like `insecure_tls` it needs `net.outbound.insecure_tls`); such calls never keep cookies set by the server. With only `net.outbound:<cidr>`, only IP addresses from those ranges work; a DNS name needs the free permission `net.outbound` (older cores let it through unchecked). The resolved address is checked when the connection is opened, and the connection goes to exactly that address: addresses of the machine itself (127.0.0.0/8, `::1`), link-local addresses (169.254.0.0/16, `fe80::/10`) and 0.0.0.0 or `::` are blocked even with the free `net.outbound`, also as IPv4 in IPv6 (`::ffff:127.0.0.1`, `::127.0.0.1`, NAT64 `64:ff9b::7f00:1`, 6to4 `2002:7f00:1::`), as a number (`2130706433`) or through a name such as `localhost`. They are reachable only with an entry of their own whose range lies entirely inside such a network, for example `net.outbound:127.0.0.1` or `net.outbound:::1/128` (a wide range such as `net.outbound:0.0.0.0/0` does not count); otherwise the call raises `TargetAddressBlocked` (from `nodvard_sdk`, a kind of `PermissionDenied`; a module may show its text unchanged) with a sentence for users (address or name and advice depending on the kind: enter the address in the home network, for a name other than `localhost` also check a DNS filter or hosts entry, give the device a fixed address, enter the real address instead of 0.0.0.0 or `::`, or, for a name that points there, check the block list of the DNS filter); the entry the manifest needs goes to the log (`nodvard_deck.ext`, at most every ten minutes per extension, name and address). If a name resolves to several allowed addresses, `ctx.http` tries them in order, each with a share of the time limit, so that a silent address does not use up the time of the others (one after the other, not in parallel: if the first one hangs, for example IPv6 without a route, the next one gets its turn after about half of the time limit) | `net.outbound:<cidr>` |
| `ctx.ws` | `broadcast(channel, payload)` on `ext.<id>.*` (after a rename only under the new identifier); received only by accounts allowed to see a widget with this `refresh.ws_channel`, without a widget only by `*` | — |
| `ctx.spawn` | supervised background task with restart policy; it knows no person, even if it was started during a request (section 3, "Who proposes") | — |
| `ctx.logger` | structured logger, pre-tagged with the extension ID | — |
| `ctx.data_dir` | the extension's own writable folder (in the image `/app/data/ext/<id>/`; after a rename the folder of the storage ID, see section 1). Files belong here: the code in the image belongs to root and is read-only, including the extension's own package folder. New files are readable only by the user `nodvard-deck` | — |

Deliberately not available on the context: direct access to core tables, the `asyncio`
loop object, other extensions (only via `ctx.events` and declared `requires` +
`ctx.capabilities.query()`).

### Event permissions when updating custom modules

Existing subscriptions continue to work when the manifest omits `events.subscribe` entries. Once the manifest declares
a subscription permission, every subscription outside the module's own namespace needs a matching entry. Add a
permission like `events.subscribe:action.*` or `events.subscribe:inventory.item_deleted` to `permissions`.
`events.subscribe:*` allows all subscriptions.

To publish to another module's namespace, add `events.publish:<name>` to `permissions`.
A module's own events must start with its ID.

### SSH and approval

`ctx.exec.run()`, `run_argv()`, `stream()`, `stream_argv()`, `open_shell()` and `sftp()`
require a matching approval context in addition to `hosts.execute`. Without it,
the call raises `ActionBlocked` from `nodvard_sdk.errors` with
`rule == "action_gate"` before connecting. This is not a connection failure:
do not report it as an unreachable host. Propose changes through
`ctx.actions.propose()` and execute them in the registered `ActionExecutor.execute()`.

Three contexts permit SSH commands:

| Context | Scope and limits |
|---|---|
| Running action | The gate grants access during `ActionExecutor.execute()` only for a nonempty `host_ref`. It ends with execution, including failures. An action without a host grants no SSH access. A read context inside the action additionally limits the host, extension, operation and duration; it cannot override the action's host. |
| Protected route | `GET` and `HEAD` receive a command context with `permission="hosts.read"` or `permission="hosts.execute"`. `ssh_read=True` also enables this for another explicitly set permission. `host_id` must unambiguously identify a host in the path or query. Conflicting values and repeated query parameters are rejected. Without a host there is no automatic SSH context. `ssh_preflight=True` requires `permission="hosts.execute"` and allows preflight checks in `POST` and other methods as well. The context ends with the request. |
| Explicit read context | `with ctx.exec.read_access(host, timeout_s=30):` requires `hosts.read` and `hosts.execute`. It covers only this extension and host, with `0 < timeout_s <= 60`, and ends no later than leaving the block. |

Scheduled and manually triggered jobs, and requests collecting multiple hosts,
open a separate `read_access` block for each host. `ctx.scheduler.register_job()` grants no SSH access.

The two read contexts permit `run`, `run_argv`, `stream` and `stream_argv`, but
not `open_shell`. Only a route context with `hosts.execute` additionally permits
reading through `sftp`; writing, renaming and deleting remain blocked there,
including through open files. A running action permits shells and writable SFTP.
The core grants separate access to the web terminal and file manager.
Manifest permissions and command deny patterns still apply.

**Limit:** A read context does not check whether a shell command actually only reads.
The gate protects against accidental direct changes from ordinary POST routes
and background tasks without a context. It is not a security boundary against
an extension deliberately making changes through GET, a job or `read_access`.
Shield also uses `read_access` for quarantine and for starting and stopping Lynis;
Docker uses it after a restart for automatic rollback to the previous image.
Shield's automatic updates also run in a job context without individual action
approval. The name “read context” does not make these workflows read-only.

**Migration for extension authors:** `ctx.spawn` and event handlers receive no
SSH approval of their own. An inherited context becomes invalid when its original
call ends, even if the background task continues. Open a separate block for short
read queries and propose an action for changes:

```python
with ctx.exec.read_access(host, timeout_s=30):
    result = await ctx.exec.run_argv(host, ["uname", "-r"])
```

The deadline limits new calls; it does not cancel an SSH command already running.
Use `timeout_s` on `run()` or `run_argv()` to limit that command's duration.
Older cores did not require this approval context. The runtime change is recorded
in `backend/tests/contract/breaking_exceptions.toml`; the SDK snapshot alone
cannot detect it.

### Routes and login

`ctx.api.include_router(router, prefix=…, permission=…, public=…)` mounts a FastAPI router under
`/api/v1/ext/<id><prefix>`. The check applies to **all** routes of that router:

| Call | Who gets through |
|---|---|
| `include_router(r)` | any logged-in account, no particular permission needed (`401` without a token) |
| `include_router(r, permission="hosts.read")` | logged in **and** holding this permission (`401` without a token, `403` without the permission) |
| `include_router(r, public=True)` | anyone, even without logging in; needs `api.public` in the manifest |

**A login is not a permission.** Without `permission=`, any logged-in account gets through, whatever
its role. Routes that show data or change something therefore set `permission=` or check for
themselves. A route without `permission=` used to have no check at all; if you deliberately offer an
address without login (e.g. for a webhook), switch to `public=True`.

**`public=True`** only works with the permission `api.public` in the manifest; otherwise the call
raises `PermissionDenied` and the extension ends up in the error state. Combined with `permission=`
it is an error as well (`InvalidRegistration`). When the extension is enabled, the public addresses
(`/api/v1/ext/<id><prefix>`) go into the audit log, in `detail.public_routes` of `extension.enabled`
or `extension.auto_enabled`; a warning also appears in the log.

**Limits of the check.** It only works for normal FastAPI routes (`@router.get` etc.). WebSocket
routes, `router.add_route()` and `router.mount()` (e.g. `StaticFiles`) are rejected by the core
without `public=True` (`InvalidRegistration`), and the extension cannot be enabled. With
`public=True` the extension secures them itself. The check runs after `setup()` and after
`on_start()`; if `on_start()` adds such routes, the core takes the extension out again. Anything
attached to an already mounted router later at runtime (for example from a background task) is no
longer seen by the core: such routes must secure themselves.

**Request size.** The core accepts at most 1 MiB on every route (`NODVARD_DECK_MAX_BODY_BYTES`) and answers anything
larger with `413` ([API, section 1](API.md#1-conventions)). A route that deliberately accepts larger
uploads declares this with `nodvard_sdk.max_body_bytes(limit)`: `@router.post(...)` outermost, `@max_body_bytes(...)`
directly above the function. `limit` is an upper bound in bytes, or a function without arguments that returns it on
every request (for configurable limits). The core checks the `Content-Length` and counts along for requests without a
length. The declaration only raises the limit; it cannot lower it below the general limit. The route should still read
its data as a stream or keep its own checks. Among the bundled extensions, `documents` (20 MB per document) and
`inventory` (5 MB per image) use it.

Pages in the frontend bundle send the token along for these routes (`Authorization: Bearer …` with
the token from `window.__nodvardDeck.getAccessToken()`). The bundled extensions use `authedFetch` for this, which
refreshes the token on a 401 (see section 5); `HelloPage.tsx` in hello-world shows it as a template.

### Notifications and maintenance windows

A notification with `payload["host_id"]` (one server) or `payload["host_ids"]`
(collective notification; silent only if **all** servers fall into a running window)
is silenced by a maintenance window: it appears in the history but goes to no channel
(see [Data model, section 9](DATA-MODEL.md#9-settings-and-branding)). Without a host reference a notification is never silent.

- `send()` returns `NotifyResult(notification_id, suppressed, delivered)`. `suppressed=True`
  means: history only, no push. `delivered=True` means: at least one channel delivered the
  notification; `False`: none did – no channel is set up, all of them failed, or a
  maintenance window suppressed the push; `None`: unknown (older cores). Older cores and
  test doubles return `None` instead of `NotifyResult` – extensions treat that like
  `suppressed=False` and `delivered=None` (e.g. `getattr(result, "suppressed", False) is True`,
  `getattr(result, "delivered", None)`). If you do not need the return value,
  nothing changes for you.
- `NotifyResult.skipped=True` means: no channel delivered, at least one skipped the notification on purpose
  (e.g. below ntfy's minimum level), and none failed. If another channel failed next to the skipped one, `skipped`
  is `False`: the failure wins and must not pass as "only below the minimum level". A channel
  (`NotificationChannel.send`) signals skipping with the exception `NotificationSkipped` from `nodvard_sdk.errors`;
  the core then records the delivery as `skipped` (neither `sent` nor `failed`), and `raise_on_failure` does not
  raise because of it. Older cores do not have the class, so the import itself fails there, and `skipped` is
  `None`. A channel that should also run there imports it like this:
  `try: from nodvard_sdk.errors import NotificationSkipped` / `except ImportError: NotificationSkipped = None` and
  simply returns without the class (older cores record that as `sent`, as before).
- `would_suppress(host_id=None, host_ids=None) -> bool` checks the same rule but creates
  nothing. As in `send()`, a single string passed as `host_ids` counts as a broken list
  (never silent). It also requires `notify.send`.

**Pattern for state watchers** (Proxmox, backups, game servers): A watcher reports only
state changes and remembers "reported". If that notification was silent, it additionally
remembers this ("reported silently") and on the following checks only asks
`would_suppress()` – so exactly **one** silent history entry is created in the window,
not one per check. When the window is over and the condition still persists, the
notification follows **once, audibly**, with "(since the maintenance window)"
(„(seit dem Wartungsfenster)“) in the title. If the condition has already recovered
within the window, no belated outage notification is sent; the all-clear ("back online",
„wieder online“) goes through the same window check like any notification – so within the
window it, too, goes to the history only. If the all-clear is only noticed after the
window (between two checks), it is sent audibly, with a note that the disruption fell
within the maintenance window.

**The all-clear follows the outage.** If the outage was audible (it came before the
window or as a belated notification) and only the all-clear falls into the window, it
stays silent in the window (nobody gets woken at night) and follows **once, audibly**
after the window, with "(during the maintenance window)" („(im Wartungsfenster)“) in the
title – an alarm that was heard is always closed by an all-clear that is heard, otherwise
it would stay open on the phone. If outage and all-clear both fall into the window, both
stay silent. For this, the watcher remembers "all-clear pending" (including the host) in
the same state; if the condition fails again beforehand, the all-clear is obsolete and is
dropped. What if the belated notification itself falls into a window? Then it stays silent
and follows after that window.

The state ("reported silently", "all-clear pending", plus the host the window applied to)
is kept where the watcher already keeps its state (for all three, in
`data_dir/watch-state.json`), so it survives a restart of the dashboard. If the host
cannot currently be read, the watcher sticks with the remembered host instead of
immediately sending a belated audible notification. If the state file is lost, the worst
outcome is one notification too many – except for the game server's join code: afterwards
it is only remembered, as on the very first run, so a code that stayed silent in the window
is no longer sent later.

---

## 3. Capabilities — the heart of the decoupling

The core defines a small, finite set of `Protocol` classes. It calls them without knowing
who fulfills them.

```python
ctx.capabilities.provide(ProxmoxHostProvider(ctx))
```

When calling `ctx.capabilities.provide()`, a `NotificationChannel` needs `notify.send`.
`ActionExecutor` (including HTTP implementations), `CommandRunner`, `TerminalTarget`,
`ScopedTerminalTarget` and `ConsoleTarget` need `hosts.execute`. If a permission is missing,
the call raises `PermissionDenied` before registering any protocol. `query()` only returns
push channels from `requires` if the caller itself has `notify.send`. Execution protocols
are reserved for the core.

For existing packages, add the required permissions to `[extension].permissions` in
`extension.toml`, install the updated version and confirm the permissions when enabling
the module under Settings → Extensions.

| Protocol | Who implements it | What the core builds with it |
|---|---|---|
| `HostProvider` | proxmox, docker, static inventory | the host list, node page, start/stop actions |
| `TerminalTarget` | terminal (SSH), serial/container shells in the future | the web terminal |
| `ConsoleTarget` | proxmox (vncproxy/vncwebsocket) | the graphical console (`/console/:hostId`, noVNC) |
| `FileSource` | terminal (SFTP), nextcloud (WebDAV) | the **one** file manager with sidebar |
| `FilePlaceProvider` | docker, proxmox, system | "Important places" of a server in the file manager |
| `AppSuggestionProvider` | npm (Nginx Proxy Manager) | Suggestions for app tiles on the "Apps" page (`GET /apps/suggestions`): `app_suggestions()` → `[AppSuggestion(name, url, source, host?)]`, only knowledge the extension already has; the core checks, de-duplicates and drops existing ones |
| `ActionExecutor` | terminal (SSH exec), proxmox (API actions) | execution behind the gate |
| `AIProvider` | shield (Ollama), others in the future | chat, diagnosis, summaries |
| `NotificationChannel` | ntfy, email, webhook | the notification center |
| `MetricsProvider` | proxmox, docker, node-exporter | tiles and history charts |
| `ServiceCatalog` | docker (Docker API) | the app launcher |
| `BackupProvider` | backups (Proxmox jobs, restic …) | the backup center |
| `SearchProvider` | any | the global search |
| `ConnectionReceiver` | backups (kind `proxmox`) | hands connections between extensions |
| `ConnectionReceiverWithSecretConfirmation` | backups (kind `proxmox`) | automatic setup of Proxmox backups, with confirmation for changes to stored secrets |
| `GuestOps` | proxmox | nothing on its own, only between extensions: limited access to guests (state, own `nodvard-upd-*` snapshots, start and orderly shutdown); the provider checks host, snapshot name and action itself and logs every change; the caller must obtain the user's approval |

**`GuestOps`: approval for guest changes.** `ctx.capabilities.query(GuestOps)` returns a wrapper.
Reads remain available without approval. `power` (start and orderly shutdown), `snapshot_and_wait`
and `delete_snapshot` require an active, approved action execution for that exact guest at risk level
`MEDIUM`, `HIGH` or `CRITICAL`. `LOW` permits no changes, including with automatic execution up to
low risk. `rollback_and_restore` remains restricted to `HIGH`; `CRITICAL` does not allow it.
Rejected calls never reach the provider.

**`ConnectionReceiver` – an access for another extension.** Extensions do not import each other, and secrets never go
over the event bus. When an extension creates an access on a server for another one, it queries that extension's
`ConnectionReceiver` through `ctx.capabilities.query()` – visible only for extensions listed in `requires`.
`requires` does not make the other one
mandatory: if it is off, the list is empty and that part is skipped. Flow: `connection_conflict(name=, base_url=)`
before creating anything (a German sentence or `None`), then `receive_connection(name=, base_url=, token_id=,
token_secret=SecretStr, tls_insecure_skip_verify=, pinned_sha256=None)` – the receiver stores the connection like its
settings form and puts the secret into its own vault entry. `pinned_sha256` (optional, added): the certificate
fingerprint the person explicitly confirmed with the provider – the receiver remembers it (the connection then only
talks to exactly this certificate, "do not verify" does not apply) and replaces an old one; without it a remembered one
stays. Returns `{name, replaced_token_id}`, optionally with `tls_insecure_skip_verify`, `tls_fingerprint_sha256` and `enabled` (what applies afterwards: an existing connection is never silently weakened, a disabled one stays disabled). Only what could also be entered by hand is accepted; a foreign secret under the name stays untouched (`SecretNotOwned`, nothing changed). `received_token_ids()` lists the token
IDs of all its connections (never a secret).

For automatic setup of "Proxmox backups", "Proxmox VE" queries the additional
`ConnectionReceiverWithSecretConfirmation` protocol. Its `stored_secret_at_stake(name=, base_url=)` reports whether
a stored secret would be affected. `receive_connection` replaces or deletes that secret only with
`secret_change_confirmed=True`. For this the provider checks the password of the signed-in person via
`Depends(ctx.api.secret_change_confirmation)`: the function `await confirm(password, code, detail)` checks the password
and, if needed, the two-factor code like the vault (throttled, failed attempts logged) and returns `None` or the
finished response (without a password `403 confirm_required`). The receiver does not check who calls it; the provider
secures its own path (admin route, audit log).

### Example: `FileSource` — the interface the file manager is built on

```python
@runtime_checkable
class FileSource(Protocol):
    source_id: str          # unique within the extension
    label: str              # "Nextcloud", "TrueNAS · tank/media", "root@docker"
    icon: str
    caps: FileSourceCaps    # write/rename/search/range_read/sync_status/quota/trash

    async def stat(self, path: PurePosixPath) -> FileEntry: ...
    async def list_dir(self, path, *, cursor=None) -> Page[FileEntry]: ...
    async def open_read(self, path, *, offset=0) -> AsyncIterator[bytes]: ...
    async def open_write(self, path, stream, *, size) -> FileEntry: ...
    async def mkdir(self, path) -> FileEntry: ...
    async def remove(self, path, *, recursive: bool) -> None: ...
    async def rename(self, src, dst) -> FileEntry: ...
    async def search(self, query: str, *, root) -> AsyncIterator[FileEntry]: ...
    async def info(self) -> SourceInfo: ...   # quota, health, deep link for the info panel
```

From this the core provides, **without knowing a single line about Nextcloud or
TrueNAS**:

- the sidebar (all registered sources of all extensions),
- the explorer view,
- the global search as a fan-out across all sources with `caps.search`,
- **drag & drop between sources** as a generic `open_read(A) → open_write(B)` with
  progress over WS,
- sync status icons for sources with `caps.sync_status` (the OneDrive cloud behavior),
- the info panel from `info()` (storage usage, pool health, SMART warnings, deep link
  into the native UI).

Adding a new source means: registering one object. No core code changes.

`open_write` should replace the target only once everything has arrived and never truncate it up front: otherwise
an abort would lose the old content, and if source and target are the same file, writing would truncate the source
itself (the SFTP source of the terminal extension therefore writes, where possible, to a temp file in the target folder and renames it
afterwards).

If the entry returned by `open_write` carries a text under `notice` in `metadata`, the file manager shows it after the
upload behind the success message (200 characters at most, plain text), for example "takes effect after a restart".

Optional, deliberately **not** a required member of the protocol: `async file_identity(path) -> dict | None`. With
it the core detects before a transfer whether source and target are the same file (link, `..` detour, second entry
for the same machine), and `/files/transfer` then answers `409`. Return value: `path` (the resolved, absolute path)
and, as far as known, `size`, `mtime`, `uid`, `gid`, `mode` plus `machine` (a fixed ID of the machine, e.g.
`/etc/machine-id`); `None` if the file does not exist or the source cannot determine it. An exception or a return
value that is not a `dict` counts as `None`. Within the same source, `path` decides. Across two sources, two
different `machine` IDs are always two files; otherwise, besides `path`, all five values must be present and match
(cloned machines often share the same ID). Without `file_identity` the core only recognizes the same path within
the same source. The core reads it with `getattr(source, "file_identity", None)`; older sources without the method
stay valid.

**Sources with a server behind them:** Optionally, a source names `host_id: str | None`, the ID of the server it
stands for (for example SFTP to a host; the SSH sources of the terminal extension set it). The core passes it on in
`GET /files/sources` as `host_id` ([API, section 3](API.md#files)), and the file manager shows the
status light and the operating system of that server next to the source. If the attribute is missing or the value is
not a non-empty string, `null` applies. Like `required_permission` the attribute is not a member of the protocol; the
core reads it with `getattr(source, "host_id", None)`, older sources without it stay valid.

**Sources with their own permission:** Optionally, a source names `required_permission: str | None`
(if the attribute is missing, `None` applies). The core then shows and opens it only for users who
hold that permission themselves; `files.read`/`files.write` alone are not enough. This is meant for
sources that work with someone else's credentials: the SSH sources of the terminal extension require
`hosts.execute`, because access runs with the server's login (often root), not with the user's
account. Downloads, searches, writes, copies and denied attempts on such sources are recorded in the
audit log ([API, section 3](API.md#files)). The attribute is deliberately not a
member of the protocol (otherwise `@runtime_checkable` would reject older sources without it); the
core reads it with `getattr`. If the value is not a string or is empty, only the owner and `admin`
can see and open the source.

**Errors of a source:** A source does not have to translate its errors itself. The core answers `404` for a
`FileNotFoundError` and `502` with `Zugriff auf die Quelle fehlgeschlagen: <Grund>` (access to the source failed:
reason) for any other exception ([API, section 3](API.md#files)). Network errors (timeout, connection
refused or lost, unknown name, no route to the server) become a German sentence, from any other `OSError` only the
exception's name gets through (its text can contain paths), otherwise its text. If the text of an exception of your
own is already a finished sentence for the interface, the source sets `readable = True` on the class (like
`WebDavError` of the Nextcloud source): a non-empty text then arrives unchanged, and the case counts as expected, like
a network error (no traceback in the container log). Like `required_permission`, the attribute is not a member of the
protocol; the core reads it with `getattr`. The same applies to exceptions from `TerminalTarget.open()`; there the
reason appears in the terminal's error message ([API, section 4](API.md#4-websocket)).

**Important places:** A `FilePlaceProvider` names shortcuts for a server in the file manager (project folders, logs,
backups). `async places_for_host(host_id) -> list[FilePlace]`; `FilePlace` has `label` (short, German), `path`
(absolute, starting with `/`), `icon` and an optional `hint`. A provider names only what its extension already knows
(labels from a `docker ps` it has read anyway, a node's storage list, the host entry) and asks the server nothing just
to guess places; without knowledge it returns an empty list. The core asks all providers at the same time
(`GET /files/places`, [API, section 3](API.md#files)), gives each six seconds, lets a failing provider
cost only its own places, removes duplicate paths and shows at most 30. Only users who may also open a file source for
that server get places. New in this version, purely additive; older extensions are not affected.

### Example: `ActionExecutor` — the interface Nodvard Shield and the script repository are built on

```python
@runtime_checkable
class ActionExecutor(Protocol):
    action_types: frozenset[str]     # e.g. {"shell.exec", "docker.restart"}
    async def execute(self, req: ActionRequest) -> ActionResult: ...
    async def dry_run(self, req: ActionRequest) -> DryRunReport | None: ...
```

Extensions **never** execute anything themselves. They propose:

```python
decision = await ctx.actions.propose(ActionRequest(
    action_type="shell.exec",
    host_ref=host.id,
    payload={"command": "docker restart nextcloud-app"},
    risk=Risk.MEDIUM,
    proposed_by=Actor.ai(model="qwen2.5:7b"),
    reason=justification,                # mandatory field, otherwise ValidationError
    correlation_id=incident.id,
))
```

The core decides (the gate; see [Architecture, section 4](ARCHITECTURE.md#4-the-action-gate)), writes the audit entry and, if applicable, executes the action via the matching
`ActionExecutor`.
`reason` is anchored in the data type as a mandatory field — so the obligation to give a
reason cannot be bypassed by accident.

**Who proposes (`proposed_by`).** A person (`Actor.user`) counts only if the core knows them right now: the user of the
running request (remembered when the core checks the access token, for example via `Depends(ctx.api.current_actor)`) or,
while the core runs an action, whoever proposed and approved it. A task that a route or an executor starts with
`asyncio.create_task` keeps knowing these people (for example a follow-up check that writes to the audit log later).
Tasks from `ctx.spawn`, scheduled runs, `setup()`, `on_start()`, `on_stop()`, `on_settings_changed()` and
`on_secret_changed()` (including tasks they start with `asyncio.create_task`) and handlers from
`ctx.events.subscribe()`, on the other hand, start without any known person, even if they run during a request, for
example when the module is enabled, when its settings are saved or after an approval; a manual run
(`POST /jobs/{id}/run`) runs inside the request and knows whoever started it. Otherwise an extension proposes only under
its own id (or one from `legacy_ids`), AI (`Actor.ai`) and schedule (`Actor.scheduler`) are free. If a proposal does not
come under the extension's current id (including one from `legacy_ids`), the matching audit entry (`action.proposed`,
`action.approved` when approved immediately, `action.denied` when the gate refuses it) names the extension in
`detail.via`. Anything else raises `PermissionDenied`, and nothing is created (older cores accepted anyone). A proposal
from `BackupProvider.retry()` carries `Actor.extension("backups")`; whoever passes it on sets `proposed_by` beforehand
(their own id or the user of the request).

If the core approves the action immediately (mode `full`), it runs in the background.
By default `propose()` waits until it has finished — right for background jobs that need
the result. An HTTP route passes `wait_s=REQUEST_WAIT_S` (20 s, from `nodvard_sdk`); if
the action is not finished by then, `status = executing` is returned, and the page points
to Actions („Aktionen“).

`ctx.actions.result(action_id)` and `ctx.actions.list(correlation_id=…, limit=…)` return only
the extension's own actions, but with the full `result` and the full `payload`, i.e. including the
command as well as output and error text from the server. The core does not check who calls the route
here (its own API shows output and error text only with `hosts.execute`, the full `payload` only with
`hosts.execute` or the matching `actions.approve:<risk>`; see [API, Actions](API.md#actions-the-confirmation-workflow)). A route that shows them must therefore require `hosts.execute` itself, e.g. with
`ctx.api.include_router(router, permission="hosts.execute")` like the scripts extension.
`ctx.actions.list()` also accepts `host_id` and `action_type` filters. With `open_only=True`, it returns
unexpired proposals, approved actions, and running actions. Filters apply before `limit`.

From the result, the core puts no text from the server into the audit log (`action.executed`), only
success, exit code, duration and the length of output and error text (plus a fixed sentence when
the gate sets the reason itself). In `detail` of your own entries (`ctx.audit.log`) the core
empties the fields `output`, `stdout`, `stderr` and `command` for readers without `hosts.execute`,
but not `reason` or any other field – so text from the server belongs neither in `reason` nor in
other fields of `detail`, nor in notifications, and a command only in `detail.command` (users who
may only read see notifications as well). In-process handlers (`ctx.events.subscribe`) receive
`action.executed` (with `ext_id` of the proposing extension) with the action's `payload` only if the action
comes from their own extension or the extension has `hosts.execute`; otherwise the field is missing (older
cores gave it to everyone). Over the WebSocket, users without `hosts.execute` get only a shortened `payload`
([API, section 4](API.md#4-websocket)).

**Standing approval (without a click).** A proposal can rely on an approval that a person gave in advance:
`ActionRequest.standing_approval = StandingApproval(granted_by_user_id=…, granted_at=…, label=…)`. This only works
with the permission `actions.standing_approval` in the manifest. Whether the approval still fits the proposal (for
scripts: nothing has changed) is checked by the extension itself. On every proposal, the gate checks whether the
person is still active and may grant standing approvals and approve actions of this risk level
(`actions.standing_approval` and `actions.approve:<risk>`; built in: owner and `admin`). Proposals from an AI never
run via a standing approval. If it applies, the action starts without a click, even in mode `propose` (blocklist and
anti-flapping still apply); `GateDecision.rule` is then `standing_approval`, and the gate appends „– ohne Klick, lief
mit Dauerfreigabe vom <Datum> durch <Benutzername>“ (without a click, ran with the standing approval of <date> by
<username>) to `reason` (date in the dashboard's configured time zone). Otherwise it becomes a normal proposal:
`reason` gets „– Dauerfreigabe vom … durch … gilt nicht: <Grund>“ (standing approval … does not apply: <reason>), and
if the action waits for a click, `GateDecision.detail` names the reason. The name of a missing permission is only in
`gate_decision.standing_approval_rejected.permission` (and thus in `detail` of the audit entry), never in the text.
So the extension's own `reason` only says what is to run.

The executor receives `req.standing_approval` only if the action really started without a click (after a click it is
`None`); this lets it check right before the command whether the approval still applies. For displays such as
"standing approval applies" („Dauerfreigabe gilt“), `ctx.actions.check_standing_approval()` checks the person the same
way as the gate, read-only. Related: `nodvard_sdk.current_job_trigger()` tells a `JobSpec.handler` whether it runs on
schedule (`"schedule"`), by hand (`"manual"`: `POST /jobs/{id}/run` or `ctx.scheduler.trigger()`) or outside a job
(`None`); `Host.credential_username` and `Host.credential_port` give the account and SSH port of the default login
(never the secret; `None` without a login or with older cores).

---

## 4. Widgets — declarative, not code

**The rule:** No widget without a declarative form. For the reason, see
decision D-04 in [DECISIONS](DECISIONS.md): extensions ship React; the Flutter app cannot run React. If the widget
format were code, the Android app would see nothing of any extension.

```python
ctx.ui.register_widget(WidgetSpec(
    id="incidents",
    title="Vorfälle",                         # "Incidents"
    icon="siren",
    size=GridSize(w=2, h=2, min_w=1, min_h=1),
    refresh=Refresh(interval_s=60, ws_channel="ext.shield.incidents"),
    data_endpoint="widgets/incidents",        # relative to /api/v1/ext/shield/
    permissions=["soc.read"],
    view=ListView(
        item=ListItem(
            title="{{ title }}",
            subtitle="{{ host }} · {{ ts | relative }}",
            badge=Badge(text="{{ status_label }}", tone="{{ tone }}"),   # display text in German, color set explicitly
            actions=[
                WidgetAction(id="confirm", label="Bestätigen",          # "Confirm"
                             endpoint="incidents/{{ id }}/confirm",
                             method="POST", confirm=True, style="primary",
                             permissions=["soc.manage"]),       # more than the widget itself
                WidgetAction(id="dismiss", label="Verwerfen",           # "Dismiss"
                             endpoint="incidents/{{ id }}/dismiss", method="POST",
                             permissions=["soc.manage"]),
            ],
        ),
        empty_text="Keine offenen Vorfälle",                            # "No open incidents"
    ),
    component="IncidentFeed",   # optional, web ONLY: richer presentation
))
```

**View types** (a finite set; React and Flutter both implement all of them):

`StatView` · `ListView` · `TableView` · `ChartView` (line/bar/area) · `StatusGridView`
(the container tiles of the Docker module) · `GaugeView` · `MarkdownView` · `ActionsView` (a plain
button bar) · `LogView` (monospace, auto-scroll)

**Template expressions** are deliberately tiny and free of logic: `{{ field.path }}` plus
a fixed list of filters (`relative`, `datetime`, `date`, `bytes`, `percent`, `number`,
`duration`, `tone`, `truncate`, `upper`, `lower`). No expressions, no conditionals, no
loops — otherwise the Flutter side would have to ship an interpreter, and you would have
acquired a second programming language.

**Showing/hiding buttons per row:** `WidgetAction.show_if="{{ can_start }}"` shows the
button only if the rendered value is truthy (not empty, not `false`/`0`/`none`). The
decision is made by the BACKEND (it delivers `can_start` as a ready-made field) — this,
too, is not a condition in the template, just a yes/no field.

**Buttons by permission:** `WidgetSpec.permissions` decides who sees the widget,
`WidgetAction.permissions` additionally who gets a button in it. If the person lacks a
permission of the action, the core already leaves the button out of `GET /api/v1/widgets`;
web and app do not have to check anything for that. The route behind it still checks the
permission itself (`include_router(..., permission=...)`); the missing button is not a barrier.

**Do not derive badge colors from the display text:** `| tone` guesses the color from
keywords ("critical", "warning" …). For German display words, take the text from a
`*_label` field and the color from the machine value (`{{ status | tone }}`) or from an
explicit `tone` field.

**Data contract:** `GET /api/v1/ext/<id>/<data_endpoint>` returns
`{"data": …, "meta": {…}}`, shaped to match the view type. The core validates the shape
against the view type and reports deviations as an extension error instead of a broken
UI.

**More fields than the tile shows:** A widget's data may contain more fields than the view needs; the tile ignores
them, the extension's own page can read them. New fields are only ever added, nothing is removed. Example:
"Server-Zustand" (server status) of the `system` extension (`GET /api/v1/ext/system/widgets/health`, one SSH call per
server, cached for 5 minutes) returns per server `name`, `host_id`, `summary`, `badge` and `tone`, and for a server
that answers also `cpu_percent` (CPU load at the time of the query) and `mem_percent` (memory used in percent, from
`MemTotal` and `MemAvailable`); both are `null` when the value is unknown. The dashboard tile still shows only name,
summary and badge. The server tiles on the Server status page turn them into "CPU 12 % · RAM 48 %" and put a finding (yellow
or red, for example "/mnt/daten at 95 %") below as a hint, without another SSH call. The numbers can therefore be up
to 5 minutes old; the "Live" tab shows them live.

**Group on the dashboard: `WidgetSpec.group`.** The dashboard sorts widgets into collapsible groups: `servers`
(Server und Proxmox, servers and Proxmox), `security` (Sicherheit, security), `apps` (Docker und Apps, Docker and apps),
`backups` (Backups) and `services` (Dienste, services). Without a value the group follows the category in the manifest:
`security` → security, `servers` → servers and Proxmox, everything else → services. `GET /widgets` therefore always
returns the group. The core knows only these five keys, no extensions; any other value is rejected at registration.
Whoever moves a widget to another group saves that in their own layout (`config.group` of the item); the extension's
default stays.

**Creating tiles from the settings: `unregister_widget()`.** If an extension needs one group of tiles per entry of a list
in its settings (one group per device, say), it creates them in `setup()` and in `on_settings_changed()`. Registering the
same `id` again **replaces** the tile in place (so the title follows a change); `ctx.ui.unregister_widget(id)` takes one of
its own tiles out of the catalog again (`True` if there was one, otherwise `False`; it never touches another extension's
tiles). The home page no longer shows a tile the catalog does not know, and places a newly added one by itself. Older
cores do not have the method.

**The limit, stated clearly:** `component` is an enhancement, not a replacement. A widget
that exists only as a `component` is rejected at registration — otherwise you get exactly
the web-only imbalance this rule is meant to prevent.

---

## 5. Pages (full UI views)

```python
ctx.ui.register_page(PageSpec(
    id="soc",
    path="/soc",                      # becomes /ext/shield/soc
    title="Nodvard Shield",
    icon="shield-check",
    nav_section="Sicherheit",         # "Security"
    nav_order=20,
    permissions=["soc.read"],
    component="SocPage",              # export from the frontend bundle
    mobile=MobileFallback.WIDGETS,    # WIDGETS | WEBVIEW | HIDDEN
))
```

Full pages are React — that is fine here, because `mobile` explicitly defines what the
Android app does instead. The default `WIDGETS` means: the app shows this extension's
widgets instead of the page. `WEBVIEW` is allowed for exceptions (e.g. the script editor),
but must be justified in review — a webview is the beginning of the end of the native
feel that is the reason for choosing Flutter.

### Tools on the host page (`register_host_tool`)

In the core, every host has its own page (`/hosts/<id>`, Plesk style: everything about ONE
server in one place). The core does not know any extension by name — what an extension can
do for a host, it declares as a tool tile:

```python
ctx.ui.register_host_tool(HostToolSpec(
    id="guest",
    title="Hardware, Netzwerk & Snapshots",        # "Hardware, network & snapshots"
    description="Kerne, RAM, Disks mit Speicherort, Netzwerk, Snapshots",   # "Cores, RAM, disks with storage location, network, snapshots"
    icon="server",
    category="settings",              # control | monitoring | services | data | settings
    path="/nodes?host={host_id}",     # page of THIS extension, {host_id} is substituted
    kinds=["vm", "lxc"],              # only for these host kinds (empty = all)
    tags=[],                          # at least one of these tags (empty = don't care)
    own_hosts_only=True,              # only hosts that this extension creates itself
    os_families=[],                   # e.g. ["linux"] (empty = all)
    permissions=[],                   # user needs all of them (empty = hosts.read is enough)
))
```

All conditions that are set must match. `GET /hosts/{id}/tools` returns the matching
tiles sorted by category, `order`, title. Registering the same `id` again **replaces** the
tool — so an extension can re-declare it in `on_settings_changed` with new conditions
(example: docker, whose server tag is configurable).

### What an extension needs on a server (`register_host_requirement`)

Some extensions need more on the server than just an SSH login: root without a password (`sudo`),
membership in a group (containers without sudo), a program. Here too, the core knows no extension
and no tool by name — the extension declares it, the core offers it in the setup command and checks
it at "Check connection" („Verbindung prüfen“):

```python
ctx.ui.register_host_requirement(HostRequirementSpec(
    id="docker-group",
    label="Docker ohne sudo (Container-Verwaltung)",  # "Docker without sudo (container management)"
    check_command="docker ps -q",         # read-only; exit 0 = ok, 127 = not installed
    ok_text="Docker lässt sich ohne sudo benutzen.",   # "Docker can be used without sudo."
    fail_hint="Benutzer zur Gruppe docker hinzufügen: sudo usermod -aG docker {user}",   # "Add the user to the docker group: …"
    unix_group="docker",                  # the setup command offers "add to group"
    tags=["docker"],                      # only servers with one of these tags (empty = all)
    skip_tags=[],                         # never on servers with one of these tags (default empty)
    os_families=["linux"],                # default; empty = any system
))
ctx.ui.register_host_requirement(HostRequirementSpec(
    id="root", label="Root-Rechte", needs_root=True, root_reason="Updates einspielen, Quarantäne",
))                                        # "Root rights" / "apply updates, quarantine"
```

`skip_tags` is for a tag that overrides another: the items for Docker in the "operate only" mode
(`tags=["docker-bedienen"]`, `skip_tags=["docker"]`) do not apply to a server that also has `docker`.

Registering the same `id` again **replaces** the declaration (so that it follows a configurable tag
in `on_settings_changed`); when the extension is deactivated, it disappears. `unix_group` must
match `^[a-z_][a-z0-9_-]{0,31}$`, otherwise the core ignores the name (it ends up in a shell
command). It also ignores privileged groups (`root`, `sudo`, `wheel`, `admin`, `shadow`, `disk`,
`adm`, `staff`, `lxd`, `libvirt`, `kvm`) and writes a log entry; `docker` is allowed.
`GET /hosts/{id}/requirements` returns the matching declarations. Additive: `API_VERSION` stays.

The target page reads `?host=` via the `useUrlParams()` hook (below) and highlights the
host or filters to it — with a visible, removable filter. For the highlighting there is
the core class `nodvard-deck-focus` (`FOCUS_CLASS` in the UI kit). If the query changes from the
router's point of view, the core also rebuilds the page.

A page cannot rely on that alone once it maintains its **own** address via
`replaceState` (tabs in the tab strip ↔ `?tab=`, removing a filter, choosing another server):
from the router's point of view the query then does not change even though the address bar
shows a different one, and a link to the same address does not rebuild anything. The core
therefore fires the event `nodvard-deck:navigate` on `window` after every navigation within an
extension page (`ExtensionPage.tsx`; the browser otherwise reports `pushState` to nobody),
also after back/forward, and sets `window.__nodvardDeck.navigateEvents` for this. The `useUrlParams()` hook (`extensions/_shared/frontend/src/location.ts`) follows this event —
and only without this marker (tests, preview) additionally `popstate`: in the core shell
the old page would otherwise briefly show the new address and query the server before the
core rebuilds it. The hook returns the current query together with a setter (`replaceState`;
other values, the anchor and the history state are preserved). The third return value is a
trigger: it changes on every navigation to the page (even to exactly the same address), but
not on the page's own changes made through the setter — use it as an effect dependency for whatever
every link should re-trigger although it is not in the address (scrolling to something,
expanding something). Its value does not matter.

For these pages the address bar is the source of truth: what the page filters or shows is
in the query, and "Remove filter" („Filter entfernen“) removes only that one value. A link
without a query (menu item) to the page that is already open resets it to its initial state
(Nodvard Shield: the Overview („Übersicht“) tab, no server filter), even if the router already
considered this address current.

**All bundled pages that read their query use the hook:** Nodvard Shield (`?tab=`,
`?host=`); Proxmox-Backups (`?host=`); Scripts („Skripte“, `?host=`); Docker
(`?host=`, `?logs=`); Server status (`?host=`, the server picker writes it too);
Game servers („Gameserver“, `?host=`: bring to the front, scroll to it); and the Proxmox
node page (`?host=`, `&tasks=1`: highlight, expand, filter the history, scroll to it). A new
page that reads its query only once at mount (`new URLSearchParams(window.location.search)`),
on the other hand, does not follow the address bar: a link to the same address no longer has any effect there once the page has
changed itself in the meantime. End-to-end tests with a real router: the pages'
`*.navigation.test.tsx` files; helpers in `extensions/_shared/frontend/src/testShell.tsx`.

Actions appear on the host page automatically (`GET /hosts/{id}/actions`): what a
`HostProvider` offers for exactly this host via `host_actions()` appears as a button at
the top (`source="host"`); actions registered for every host that take an input field
(`params_schema.required`, `command_field`) are listed under "More actions"
(„Weitere Aktionen“). `ActionSpec.host_tags` restricts a globally registered action to
hosts with at least one of these tags — both the listing AND triggering check this
(example: `container.*`/`docker.prune_*` only on Docker hosts). Actions with
`host_bound=False` never appear there and cannot be triggered via
`POST /hosts/{id}/actions/{typ}` either (404) — only the extension itself proposes them
via `ctx.actions.propose`. Required fields of type object/list get no form there; such
actions need their own form in the extension (example: `vm.config_set`).

When someone triggers an action that has a `params_schema` via `POST /hosts/{id}/actions/{typ}`, the core checks
`payload` against that schema first and answers a non-matching value right away with `422` and a German sentence
(field and error); no action is created then. The check is deliberately narrow (`core/schema_check.py`: `type`,
`enum`, `pattern`, `minLength`/`maxLength`, `minimum`/`maximum`, `properties`, `required`, `additionalProperties`,
`items`, `minItems`/`maxItems`); other keywords pass through. The executor therefore still validates on its own,
and that is the binding check.

On the same path the core answers any field the action doesn't name with `422`. Named fields are the keys from
`properties` and `required` of the `params_schema`, including the branches of `allOf`, `anyOf` and `oneOf`, plus the
`command_field`. The core does not resolve other keywords such as `$ref`, `patternProperties` or `if`/`then` for this.
Without a `params_schema` only the `command_field` is allowed. If your action takes more fields, name them in
`properties` or set `additionalProperties` at the top level to `true` or a schema. With `additionalProperties: false` only
the keys from `properties` count, so the `command_field` must be listed there too.

On approval the gate checks the fields of such proposals again against the current action type. If it does not (or no
longer) name a field, the gate denies the proposal (`host_action_undeclared_field`, `409`). Neither check affects
proposals via `ctx.actions.propose`. The "Actions" page („Aktionen“) shows every field of the `payload` before approval;
only the `command_field` appears as a command.

### Loading the frontend bundle

The bundle is an **ESM module**, built with React, ReactDOM and the SDK as `external`.
The core serves it at `/api/v1/ext/<id>/frontend/index.js` and loads it via `import(url)`.
Shared singletons hang off `window.__nodvardDeck`; an import-map shim (`/nodvard-deck-shim/*.js`) resolves
`react`, `react/jsx-runtime` and `react-dom` to it.

The bundle runs under the Content Security Policy of the app page (`script-src 'self'`, see
[ARCHITECTURE.md](ARCHITECTURE.md)): code only from the Nodvard Deck server, no `eval` and no
`new Function` (not in libraries either, such as template or schema compilers), no `on…=` attributes in inserted
HTML, no loading from a CDN, no workers from `blob:` and no WebAssembly. The browser blocks anything that breaks
these rules and names the reason in the console.

Styles follow `style-src 'self' 'nonce-…'` and `style-src-attr 'none'`. Use classes for fixed values;
for dynamic dimensions and colors, `ref={styleRef({ width: percent + "%" })}` from
`extensions/_shared/frontend/src/csp.ts` writes a stylesheet with the current nonce. `createStyle()` from the same
module creates authorized `<style>` elements. The nonce comes from the HTML response and must not be hardcoded in a bundle.
Libraries must not insert style attributes through `setAttribute("style", …)` or HTML. Direct assignments to
individual CSSOM properties are permitted. `npm run test:csp` checks real components in Chromium under the CSP;
jsdom does not enforce these rules.

**Names in the frontend contract.** Bundles hook into `window.__nodvardDeck` (the UI kit reads it via `deck()` from
`extensions/_shared/frontend/src/deck.ts`), the events `nodvard-deck:navigate` and `nodvard-deck:timezone`, the CSS
class `nodvard-deck-focus` and the TypeScript type `NodvardDeckTokenRefreshResult`. The old names from before Nodvard
Deck (`window.__lattice`, `lattice:*`, `lattice-focus`, `LatticeTokenRefreshResult`, import map `/lattice-shim/`) are
gone since 0.12: a bundle with an older UI kit that only knows them does not find the core shell. A tab that was open
before the update needs one "Reload page" („Seite neu laden“) when it opens an extension page for the first time
afterwards (the extension page offers the button).

For calls to the dashboard API, the pages of the bundled extensions share a UI kit
(`extensions/_shared/frontend/src/`): `authedFetch` attaches the token from
`window.__nodvardDeck.getAccessToken()` and, on a 401, refreshes it once via
`window.__nodvardDeck.refreshAccessTokenResult()`. That returns `{status: "ok", token}`,
`{status: "rejected"}` (the server rejects the login) or `{status: "unavailable"}` (the
server is not responding right now or responded with an error; the login is kept) and
never throws. If the server responded with a real error (e.g. 507 "Insufficient storage",
500), `unavailable` additionally contains `httpStatus` and `message` (its status and
reason); without these fields (network error, timeout, 502/503/504 without a readable
reason) there is no statement from the server. Both fields are optional; older cores do
not supply them. Older cores also lack `refreshAccessTokenResult()` itself; in that case
`authedFetch` uses `window.__nodvardDeck.refreshAccessToken()`, which, as before, returns the
new token or `null` on any failure and likewise never throws. If the server does not
respond — network error, 502/503/504 without a reason of its own, refreshing currently
impossible — `authedFetch` throws `ServerUnavailableError` with the same message as the
core ("Server currently unreachable – please try again shortly.", „Server gerade nicht
erreichbar – bitte gleich noch einmal versuchen.“). If the server responds to the refresh
with a real error and names a reason, the error carries `status` and the message "Server
reports: <reason>" („Server meldet: <Grund>“); older cores without `message` stay with the
first message. Only a login that was truly rejected comes back as a 401 ("Not
authenticated.", „Nicht authentifiziert.“). `runAction` proposes an action, approves it
itself if the user has the permission, and on a 202 "executing" polls `GET /actions/{id}`
every 3 s until it has finished (server outages during polling do not count as a result).

There is deliberately **no** Module Federation: it couples the extension to the build tool
and the exact bundler version of the core. A plain ESM module with externals is
tool-neutral — an extension can be built with Vite, esbuild or `tsc`.

```tsx
// extensions/<id>/frontend/src/index.tsx (example)
// Every `component` from the manifest is a named export of the bundle.
export { SocPage } from "./SocPage";
export { IncidentFeed } from "./IncidentFeed";
```

A real, minimal example is [HelloPage.tsx](../../extensions/hello-world/frontend/src/HelloPage.tsx),
using `authedFetch` and the UI kit. [build.mjs](../../extensions/hello-world/frontend/build.mjs) builds the page.

### UI kit and module rule

The shared UI kit lives in `extensions/_shared/frontend/src/`. It is source code, not a package: every bundle takes
in, at build time, the parts it imports. It contains:

| File | Contents |
|---|---|
| `ui.tsx` | Building blocks for pages: `Page`, `Card`, `Button`, `Badge`, `Stat`, `EmptyState`, `Notice`, `Field`, `SearchInput`, `Loading`, icons |
| `loadError.tsx` | `fetchJson`, `errorMessage` and `LoadError`: a load error shows the reason and "Try again" („Erneut versuchen“) instead of an empty list |
| `format.ts` | display helpers, such as `formatBytes` |
| `AuthImage.tsx`, `links.tsx`, `menu.tsx` | an image from a protected endpoint (`AuthImage`), a button to the settings page and a setting value for empty states (`SettingsLink`, `useSettingText`), the "More" („Mehr“) menu (`MoreMenu`) |
| `hostKind.tsx`, `certificate.tsx`, `passwordWarning.tsx` | the kind of a server (physical, VM, LXC) for groups and badges, the certificate fingerprint of a connection, a notice about a password without HTTPS |
| `api.ts`, `actions.ts` | `authedFetch` with token renewal and the error texts; `runAction` (propose, approve and poll an action, see above) |
| `deck.ts`, `location.ts`, `lifecycle.ts` | Access to `window.__nodvardDeck`, `useUrlParams()` (follows the address bar), abort when the page is left |
| `HostPicker.tsx` | the server picker (see below) |
| `SchedulePicker.tsx`, `timezone.ts` | the schedule picker and the dashboard's time zone, which it needs |
| `testShell.tsx` | helpers for tests only |

**Server picker (`HostPicker`).** Whoever lets people choose a server on a page uses this component instead of a
drop-down of their own. It shows tiles: per server the name, address, operating system as a word, the status as a
traffic-light dot (reachable, not reachable, unknown, taken from the core's status) and, if the page knows it, a short
extra (`extra`, for example the load) and a hint (`hint`, for example "ohne SSH-Zugang", i.e. "no SSH access"). The
page passes the servers as a list of `HostTile` (`id`, `name`, `address`, `os`, `status`, `extra`, `hint`) and stays
in charge of the selection (`value`/`onChange`, for example via `?host=` in the address bar).

- From six servers on (`searchFrom`) there is a search field over name, address and system.
- The server chosen last is remembered per page (`storageKey`) in the browser and preselected on the next visit, but
  only if the page has no server yet (a `?host=` from a link wins) and the server still exists. Without browser
  storage (private window) there is no preselection.
- Once a server is chosen, the picker shrinks to one line with "Server wechseln" (switch server); "Abbrechen" (cancel)
  closes the tiles again.
- With `actions` the picker becomes a launcher (terminal page): each tile shows its buttons, nothing is chosen or
  remembered. `gridClass` sets the columns for narrow sidebars.
- `StatusDot` and `osLabel` (traffic-light dot and operating system as a word) can be used on their own; the file
  manager uses them for its server sources.

**Schedule picker (`SchedulePicker`).** The alarm-clock style picker (frequency, time of day, weekdays, plain-language
text, next run) reads and writes a cron expression, matching `x-widget: "schedule"`. The dashboard's time zone comes
through `timezone.ts`: it passes `browserTimeZone`, `foreignDeckTimezone` and `useDeckTimezone` on from the core,
without a second copy of the logic; the value lives on `window.__nodvardDeck.timezone`, so core and bundles see the
same zone although each bundle has its own copy of the module. Scripts and Nodvard Shield take the picker from the
kit.

**The module rule: an extension imports only itself and the UI kit.** The code under `extensions/<id>/frontend/src`
may load only files of its own extension and of the kit, never source code from `frontend/` (the core) and never
another extension. Otherwise core code would end up as a copy in the bundle, and a third-party extension could never
replicate that. What core and extensions share therefore belongs in the kit. The rule applies **without exceptions**;
`backend/tests/test_extension_frontend_imports.py` checks it for every bundled extension. Not checked are test files
(`*.test.ts(x)`; they run in the real core shell and end up in no bundle) and the kit itself: it is the one bridge to
the core (`deck.ts` and `timezone.ts` pass parts of `frontend/src/lib` on), and `testShell.tsx` exists for tests only.

**How the core uses the kit.** Core pages also import parts of the kit (the terminal page the `HostPicker`, the
settings the `SchedulePicker`, the file manager `StatusDot` and `osLabel`). The kit lives under `extensions/`, which
has no `node_modules` of its own; so that React is loaded only once, there is one place for this:
`frontend/kit.resolve.ts`. `kitDedupe` makes Vite always load `react`, `react-dom`, `react-router-dom` and the Testing
Library from `frontend/node_modules`, wherever the importing file lives (the same copy as in the core, no second
React). `kitFsAllow` lets the dev server and the tests serve the kit's files. It is used by `vite.config.ts` (core
build), `vitest.config.ts` (core tests), `vitest.extensions.config.ts` (extension tests) and `vite.preview.config.ts`
(design preview); for the types the same is done through `paths` in `frontend/tsconfig.json` and
`extensions/tsconfig.json`.

---

## 6. Connectors — configurable connections to third-party systems

An extension registers a **type**; the user creates **instances** in the UI.

```python
ctx.connectors.register_type(ConnectorType(
    id="ollama",
    label="Ollama",
    icon="cpu",
    schema=OLLAMA_SCHEMA,             # JSON Schema → form
    secret_fields=["api_key"],        # move into the vault automatically
    test=test_ollama,                 # async (config) -> ConnectorHealth
    factory=build_ollama_client,
))
```

The core takes care of: the form, saving, moving secrets into the vault, a "test
connection" button, the periodic health check, and showing errors in the notification
center.

This structurally replaces hand-maintained lists of hosts, web addresses and critical
containers: a new game server is a connector instance or a discovered
host with a tag, not a JSON entry that quietly goes stale.

---

## 7. Data, migrations, namespaces

- An extension's tables must be named `ext_<id>_<name>` (with `-` → `_`; after a rename the prefix of every old ID
  is allowed too, see section 1 "Renaming an extension").
  The core checks this on load and otherwise refuses the extension.
- Every extension has its **own Alembic branch**
  (`alembic upgrade heads` brings up the core plus all extensions).
- `ctx.db` provides sessions whose access is restricted to the extension's own prefix. SQLite itself checks this for
  every statement (authorizer), also for SQL text from `text()`, from the moment the connection is checked out (also
  through `get_raw_connection()`). The guard is an extra layer against mistakes and injected SQL, not a sandbox:
  extension code runs in the same process as the core and can get around it if it sets out to, for example with
  `session.bind.execution_options(nodvard_table_guard=None)`, which returns an engine without the guard.
  The owner recorded by a migration or the registry takes precedence. Without a recorded owner,
  the longest known prefix applies. For example, `ext_inventory_x_*` normally belongs to
  `inventory-x`, so `inventory` cannot access it. If ownership of an existing table remains
  unresolved, the guard denies all modules access to that table.
  Table-valued functions such as `json_each` or `pragma_table_info` are refused too (to SQLite they read other tables;
  `json_extract` works), as are recursive `WITH` queries without your own prefix in their name
  (`WITH RECURSIVE ext_<id>_n(...)` works) and foreign keys from your own tables to core tables (such as `hosts.id`):
  SQLite reads the core table while checking, so inserts and deletes fail. Joins with `USING (…)` or `NATURAL` are
  refused altogether, also between your own tables: SQLite never shows the columns it builds for them to the
  authorizer. Write `JOIN … ON` instead (ORM and Core do anyway). The word counts anywhere in the SQL text, also
  inside string literals, names and comments; pass values as parameters and do not name a column `using` or `natural`.
  This check only sees statements that go through SQLAlchemy; what an extension runs directly on the driver through
  `get_raw_connection()` is checked by the authorizer alone. Your own FTS5 tables work. The guard exists only for
  SQLite so far; with another database every statement through `ctx.db` ends with `RuntimeError`. Core data is never
  read directly, but through `ctx.hosts`, `ctx.audit` and so on — otherwise the core's data model would be frozen as
  soon as the first extension exists.
- Uninstallation: `state=uninstalling` → `on_stop` → optional
  `drop_data` hook → remove tables → delete the registry row.

---

## 8. How three modules are implemented against the interface

This is the proof that the interface is sufficient for them.

### Nodvard Shield

Supported systems: On immutable rpm-ostree systems such as Bazzite and Fedora Atomic, Shield shows manual installation instructions for missing protection tools using `rpm-ostree install clamav clamav-update lynis fail2ban`, followed by a reboot; Deck does not install packages there.

| Component | Implementation against the interface |
|---|---|
| Ollama chat | `ConnectorType("ollama")` + `AIProvider` capability |
| Free-text chat UI | `register_page("soc")`, streaming via `ctx.ws` |
| Incident queue/batching | own tables `ext_nexus_soc_incidents`, background task via `ctx.spawn` |
| Docker watcher (8 s) | `ctx.spawn` + `ctx.exec.run()` inside `ctx.exec.read_access(host)` against hosts with the tag `docker` |
| Remediation | `ctx.actions.propose(...)`; SSH commands run in `ActionExecutor.execute()`. Automatic remediation only proposes restarting a crashed container (`shell.exec`); the extension builds the command itself |
| Blocklist / anti-flapping | core gate; the extension only supplies additional patterns |
| Obligation to give a reason | `ActionRequest.reason` is a mandatory field |
| Two operating modes | core setting `autonomy.mode`, not extension code |
| Scheduled audits (e.g. nightly Lynis) | `ctx.scheduler.register_job(...)` — the same scheduler as in the script repository |
| ntfy notifications | `ctx.notify.send(...)` → `NotificationChannel` of the ntfy extension |
| Incident feed widget | `WidgetSpec` with `ListView` → automatically appears in the Android app as well |

What the core does **not** know in all this: that Ollama exists, that hosts are Proxmox
guests, what a container is.

### Script repository

| Component | Implementation |
|---|---|
| Versioning | own Git repo under `<data folder>/ext/scripts/repo`, using `dulwich`; the extension sets the Git settings itself on every start, and hooks, filters and signing never run (from `.git`, a backup only carries the history) |
| Metadata, parameters | per script a `script.sh` and a `meta.json` in the Git repository (no tables of its own); `params_schema` in the `meta.json` describes the parameters. In the script, parameters are written as `$name` or `${name}`. Only declared parameters are replaced (value via `shlex.quote`), `$$` becomes `$`, every other `$` (`$HOME`, `"$f"`, `$(date)`) stays for the shell; so the shell's process ID is written `$$$$` |
| "Run now" | `ctx.actions.propose(ActionSpec("script.run"))` → the same SSH layer as the terminal (no second execution path) |
| Fleet-wide schedule | `ctx.scheduler` — **one** view, because there is **one** scheduler |
| Scheduled runs without a click | standing approval per script, stored in `ctx.data_dir` (not in the Git repo: resetting the script does not revive an expired approval). Only real scheduled runs (`current_job_trigger() == "schedule"`) send it as `ActionRequest.standing_approval`. Beforehand the extension checks that content, parameters, target, schedule and the servers' account, address and SSH port are still as they were when it was granted; the core gate checks that the person who granted it is still allowed to |
| Run history | core tables `jobs`/`job_runs` + audit |
| Secrets | `ctx.secrets.get_handle(...)`, never plaintext in the script |
| In-browser editor | `register_page` (`ScriptsPage`), a plain `<textarea>` |
| Security gate | the same core gate as in Nodvard Shield — no second confirmation UI |
| AI "promotes" a recurring fix | `ctx.events.subscribe("action.executed")` in the scripts extension; the proposal is kept as a draft in the repo. The two extensions talk via the event bus, not to each other. |

### File manager sources

Every source is a `FileSource`. The SFTP source (host admin access, `ssh-sftp:<host-id>` per server) lives in the
terminal extension because it already has the SSH layer; `nextcloud` (WebDAV) is a separate extension with exactly one
instance, which is set in its settings. There is no TrueNAS or Syncthing; further sources would be extensions of
their own. The core renders one explorer across all of them.

---

## 9. Why the script repository is a *bundled* extension and not a core module

The script repository ships as a bundled extension for three reasons:

1. **Check the interface.** The script repository uses execution, scheduling, secrets,
   the gate, run logs and its own editor. Implementing it through the SDK shows
   which features the interface covers and where features are missing.
2. **Keep infrastructure features outside the core.** The renameable core
   ([Architecture, section 1](ARCHITECTURE.md#1-the-three-layers)) contains no infrastructure modules.
   A script runner in the core would be present in every installation and could not be switched off.
3. **Operation.** The extension is bundled and enabled by default.
   You can switch it off.

The script repository uses the core services: execution layer, scheduler, gate,
vault, run log and audit.

---

## 10. Versioning and compatibility

`nodvard_sdk.API_VERSION` is SemVer. An extension declares `api_version`.

| Change | Version | Behavior |
|---|---|---|
| New optional field, new protocol | Minor | Old extensions keep working |
| A field's meaning changes, a protocol method is removed | Major | The core does not load old extensions; it marks them "Not compatible" („Nicht kompatibel“) and names the API version the extension requires and the one the core provides |
| Bug fix | Patch | — |

**SDK stability (from now on):** Even while the version is `0.x`, `nodvard_sdk` changes only in a
backward-compatible way. Public names (`__all__` and the public classes/functions of the modules)
are not removed or renamed, parameters are not dropped, and new parameters get a default value.
Renaming is only possible with a transition: the old name stays in parallel for several releases
(documented as deprecated). Background: Nodvard Link, see [API, section 7](API.md#7-compatibility). A test (`backend/tests/contract/test_sdk_contract.py`) compares against the checked-in
list `sdk_public.json`; new names are brought up to date with `python scripts/update_api_contract.py`,
exceptions only with a justification in `backend/tests/contract/breaking_exceptions.toml`. The major
version will be raised to `1.0` once the bundled extensions are stable; the rules of the table
above then apply unchanged.

**One-time exception in 0.12:** The old names from before Nodvard Deck (`lattice_sdk`, `LatticeExtension`,
`LatticeError`, the entry point group `lattice.extensions`) are removed; they were marked as deprecated since the
rename. An extension that still uses them does not load and gets a clear reason naming the new name.

**Deliberately stricter for security reasons:** `ctx.api.include_router()` without `permission=` requires a login
(such a route used to be reachable without one), and the core rejects WebSocket routes, `add_route()` and `mount()`
without `public=True`; the extension then cannot be enabled (see section 2). The signature stays backward-compatible,
`public=` is new and optional. Older cores know neither `api.public` nor `public=` (an extension with `api.public` in its
manifest does not load there) and leave routes without `permission=` open; if you also support them, set `permission=`.

The same goes for the request size: the core rejects any request over 1 MiB on extension routes with `413`; a route that
accepts larger uploads needs `max_body_bytes` for that (see section 2). Older cores do not know the name (the import
fails there) and have no general limit.

The same goes for redirects: `ctx.http` refuses `follow_redirects=True` with `ValueError` (see section 2); older cores pass
it on to httpx and then follow the redirect. And for the audit log: `ctx.audit.log()` refuses actions starting with
`mfa.`, `auth.`, `login.`, `system.` or `user.`; older cores write them.

The same goes for actions triggered via `POST /hosts/{id}/actions/{type}`: the core rejects fields that neither the
`params_schema` nor the `command_field` names (see section 5). Older cores pass them on to the executor. If your action
takes such fields, name them in `properties` or set `additionalProperties`; older cores understand both.

The same goes for the network: `ctx.http` does not use a proxy from the environment (see section 2). A target that the
machine can only reach through such a proxy is therefore out of reach for the extension. Older cores use a proxy from
`HTTP_PROXY`, `HTTPS_PROXY` or `ALL_PROXY` for `get()`, `post()`, `request()` and `stream()`, and for `websocket()`
(with websockets 15 or later) one from `HTTP_PROXY`, `HTTPS_PROXY`, `WS_PROXY`, `WSS_PROXY` or `SOCKS_PROXY`.
