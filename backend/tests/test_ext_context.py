"""Konkrete ExtensionContext-Handles: Permission-Pruefung zuerst, dann die
eigentliche Wirkung (docs/02-EXTENSION-API.md §2).

Alle DB-beruehrenden Handles laufen ueber `session_scope()`, das (siehe
core/vault.py) an den `db_session`-Fixture-Engine gebunden ist -- deshalb reicht hier
`db_session` als Fixture, ohne dass die Handles selbst eine Session entgegennehmen.
"""

from __future__ import annotations

import pytest
from exec_gate_helpers import execute_approved
from nodvard_sdk import Actor, ActorType, DiscoveredHost, HostStatus, Notification
from nodvard_sdk.actions import REQUEST_WAIT_S, ActionRequest, ActionSpec
from nodvard_sdk.errors import PermissionDenied

from nodvard_deck.core.known_actors import known_while
from nodvard_deck.ext.context import OutboundNameDenied, _PermissionChecker, build_context
from nodvard_deck.ext.runtime import ExtensionRuntime, LoadedExtension
from nodvard_deck.models import Action, ExtensionRecord, Job, Notification as NotificationRow


@pytest.mark.parametrize("actor", [Actor.user("limited"), Actor.ai("chat"), Actor.extension("test-ext")])
@pytest.mark.parametrize("permissions", [["hosts.execute"], ["hosts.read", "hosts.execute"]])
async def test_proposal_checks_every_permission_of_the_calling_user(tmp_path, db_session, actor, permissions):
    from nodvard_deck.models import Role, RolePermission, User
    from sqlalchemy import select

    db_session.add(User(id="limited", username="limited", password_hash="unused", roles=[
        Role(name="limited", permissions=[RolePermission(permission="hosts.read")]),
    ]))
    await db_session.commit()
    _, _, ctx = _build(tmp_path, permissions=permissions)
    ctx.actions.register(ActionSpec(action_type="test-ext.change", label="Ändern", permissions=permissions))
    with known_while([("user", "limited")]), pytest.raises(PermissionDenied):
        await ctx.actions.propose(ActionRequest(action_type="test-ext.change", proposed_by=actor, reason="Ändern"))
    assert (await db_session.scalars(select(Action))).all() == []


@pytest.mark.parametrize("allowed", [False, True])
@pytest.mark.parametrize("kind", ["user", "ai", "extension"])
@pytest.mark.parametrize("caller_permissions", [None, ["settings.write"]])
async def test_proposal_checks_the_latest_login(tmp_path, db_session, allowed, kind, caller_permissions):
    from nodvard_deck.core import known_actors
    from nodvard_deck.models import Role, RolePermission, User
    from sqlalchemy import select

    permission = "hosts.execute" if caller_permissions is None else "settings.write"
    db_session.add_all([
        User(id="allowed", username="allowed", password_hash="unused", roles=[
            Role(name="allowed", permissions=[RolePermission(permission=permission)]),
        ]),
        User(id="limited", username="limited", password_hash="unused"),
    ])
    await db_session.commit()
    _, _, ctx = _build(tmp_path, permissions=["hosts.execute"])
    ctx.actions.register(ActionSpec(
        action_type="test-ext.change", label="Ändern", permissions=["hosts.execute"],
        caller_permissions=caller_permissions,
    ))
    current, previous = ("allowed", "limited") if allowed else ("limited", "allowed")
    actor = {"user": Actor.user(current), "ai": Actor.ai("chat"), "extension": Actor.extension("test-ext")}[kind]
    request = ActionRequest(action_type="test-ext.change", proposed_by=actor, reason="Ändern")
    with known_while(()):
        known_actors.add_user(previous)
        known_actors.add_user(current)
        if allowed:
            assert (await ctx.actions.propose(request)).status.value == "proposed"
        else:
            with pytest.raises(PermissionDenied):
                await ctx.actions.propose(request)
    rows = (await db_session.scalars(select(Action))).all()
    assert len(rows) == int(allowed)


@pytest.mark.parametrize("allowed", [False, True])
async def test_permission_check_uses_the_latest_login(tmp_path, db_session, allowed):
    from nodvard_deck.core import known_actors
    from nodvard_deck.models import Role, RolePermission, User

    db_session.add_all([
        User(id="allowed", username="allowed", password_hash="unused", roles=[
            Role(name="allowed", permissions=[RolePermission(permission="hosts.execute")]),
        ]),
        User(id="limited", username="limited", password_hash="unused"),
    ])
    await db_session.commit()
    _, _, ctx = _build(tmp_path, permissions=["hosts.execute"])
    current, previous = ("allowed", "limited") if allowed else ("limited", "allowed")
    with known_while(()):
        known_actors.add_user(previous)
        known_actors.add_user(current)
        if allowed:
            await ctx.actions.check_permissions(["hosts.execute"])
        else:
            with pytest.raises(PermissionDenied):
                await ctx.actions.check_permissions(["hosts.execute"])


@pytest.mark.parametrize("propose", [False, True])
@pytest.mark.parametrize("extension_allowed", [False, True])
async def test_execution_checks_extension_permissions_and_new_proposals_check_callers(
    tmp_path, db_session, propose, extension_allowed,
):
    from nodvard_deck.models import User

    db_session.add(User(id="limited", username="limited", password_hash="unused"))
    await db_session.commit()
    _, _, ctx = _build(tmp_path, permissions=["hosts.execute"] if extension_allowed else [])

    async def call():
        if propose:
            return await ctx.actions.propose(ActionRequest(
                action_type="test-ext.change", proposed_by=Actor.extension("test-ext"), reason="Ändern",
            ))
        return await ctx.actions.check_permissions(["hosts.execute"])

    with known_while([("user", "limited")]):
        with pytest.raises(PermissionDenied):
            await call()
        if extension_allowed and not propose:
            await execute_approved(db_session, call)
        else:
            with pytest.raises(PermissionDenied) as denied:
                await execute_approved(db_session, call)
            if extension_allowed:
                assert denied.value.permission == "hosts.execute"
            else:
                assert type(denied.value) is PermissionDenied
        with pytest.raises(PermissionDenied):
            await call()


@pytest.mark.parametrize("allowed", [False, True])
@pytest.mark.parametrize("kind", ["ai", "extension", "scheduler"])
@pytest.mark.parametrize("spec_kind", ["unknown", "default", "caller", "empty"])
@pytest.mark.parametrize("deferred", [False, True])
async def test_nested_proposal_checks_its_spec_and_original_user(
    tmp_path, db_session, monkeypatch, allowed, kind, spec_kind, deferred,
):
    import asyncio

    from nodvard_deck.core import gate
    from nodvard_deck.ext.context import CallerPermissionDenied
    from nodvard_deck.models import Role, RolePermission, User
    from nodvard_sdk import ActionResult
    from sqlalchemy import select

    permission = "settings.write" if spec_kind == "caller" else "hosts.execute"
    permissions = ["soc.read", *([permission] if allowed else [])]
    db_session.add_all([
        User(id="origin", username="origin", password_hash="unused", roles=[Role(
            name="origin", permissions=[RolePermission(permission=p) for p in permissions],
        )]),
        User(id="approver", username="approver", password_hash="unused", is_owner=True),
    ])
    await db_session.commit()
    _, _, ctx = _build(tmp_path, permissions=["hosts.read", "hosts.execute"])
    ctx.actions.register(ActionSpec(
        action_type="test-ext.read", label="Lesen", permissions=["hosts.read"], caller_permissions=["soc.read"],
    ))
    if spec_kind != "unknown":
        ctx.actions.register(ActionSpec(
            action_type="test-ext.change", label="Ändern", permissions=["hosts.execute"],
            caller_permissions={"default": None, "caller": [permission], "empty": []}[spec_kind],
        ))
    decisions, errors = [], []
    finished = asyncio.Event()
    tasks = []

    async def propose():
        if deferred:
            await finished.wait()
            assert ctx.actions.execution_id() is None
        assert gate.caller_user_ids() == frozenset({"origin", "approver"})
        try:
            decisions.append(await ctx.actions.propose(ActionRequest(
                action_type="test-ext.change", proposed_by=Actor(type=kind, id="test-ext"), reason="Ändern",
            )))
        except CallerPermissionDenied as exc:
            errors.append(exc.permission)

    class Executor:
        async def execute(self, request):
            assert request.action_type == "test-ext.read"
            await ctx.actions.check_permissions(["hosts.execute"])
            if deferred:
                tasks.append(asyncio.create_task(propose()))
            else:
                await propose()
            return ActionResult(success=True)

    async def find_executor(action_type):
        return Executor()

    monkeypatch.setattr(gate, "find_executor", find_executor)
    with known_while([("user", "origin")]):
        first = await ctx.actions.propose(ActionRequest(
            action_type="test-ext.read", proposed_by=Actor.ai("chat"), reason="Lesen",
        ))
    with known_while([("user", "approver")]):
        action, moved = await gate.approve(db_session, first.action_id, user_id="approver")
    finished.set()
    await asyncio.gather(*tasks)
    assert moved and action.status == "succeeded"
    permitted = allowed or spec_kind == "empty"
    assert errors == ([] if permitted else [permission])
    assert [decision.status.value for decision in decisions] == (["proposed"] if permitted else [])
    rows = (await db_session.scalars(select(Action).order_by(Action.created_at))).all()
    assert [row.action_type for row in rows] == ["test-ext.read", *(["test-ext.change"] if permitted else [])]


async def test_proposal_without_user_permission_returns_forbidden(client, tmp_path, db_session):
    import asyncio

    from fastapi import APIRouter, Depends
    from nodvard_deck.core import security
    from nodvard_deck.main import app
    from nodvard_deck.models import Role, RolePermission, User

    await client.post("/api/v1/auth/bootstrap", json={
        "username": "owner1", "password": "correct-horse-battery", "setup_code": "TEST-CODE-2345",
    })
    db_session.add(User(username="limited", password_hash=security.hash_password("limited-password"), roles=[
        Role(name="reader", permissions=[RolePermission(permission="soc.read")]),
    ]))
    await db_session.commit()
    login = await client.post("/api/v1/auth/login", json={"username": "limited", "password": "limited-password"})
    _, _, ctx = _build(tmp_path, permissions=["hosts.execute"])
    router = APIRouter()

    @router.post("/proposal", dependencies=[Depends(ctx.api.require_permission("soc.read"))])
    async def proposal() -> dict:
        await ctx.actions.propose(ActionRequest(action_type="shell.exec", proposed_by=Actor.ai("chat"), reason="Test"))
        return {}

    before = list(app.router.routes)
    app.include_router(router, prefix="/api/v1/test-proposals")
    app.router.routes.insert(app.state.ext_mount_index, app.router.routes.pop())
    try:
        response = await asyncio.create_task(client.post(
            "/api/v1/test-proposals/proposal", headers={"Authorization": f"Bearer {login.json()['access_token']}"},
        ))
    finally:
        app.router.routes[:] = before
    assert response.status_code == 403, response.text
    assert response.json()["detail"] == "Dir fehlt die Berechtigung: hosts.execute"


def _manifest(
    ext_id: str = "test-ext", permissions: list[str] | None = None, requires: list[str] | None = None,
    legacy_ids: list[str] | None = None,
):
    from nodvard_sdk import ExtensionManifest

    return ExtensionManifest(
        id=ext_id,
        name="Test",
        version="0.1.0",
        api_version="0.1",
        entrypoint="m:E",
        permissions=permissions or [],
        requires=requires or [],
        legacy_ids=legacy_ids or [],
    )


def _isolated_settings(tmp_path):
    """Eigene, in `tmp_path` isolierte Settings -- niemals `config.get_settings()`
    (siehe docs/00 D-12-Nachbarschaft: Handles, die intern den globalen Singleton
    lesen statt der beim Laden uebergebenen Settings, beruehren in Tests sonst die
    echten Projektpfade)."""
    from nodvard_deck.config import Settings

    return Settings(
        data_dir=tmp_path,
        master_key_path=tmp_path / "master.key",
        vault_keyring_path=tmp_path / "vault_keyring.json",
        jwt_secret_path=tmp_path / "jwt.key",
        extensions_dir=tmp_path / "extensions",
        ext_data_dir=tmp_path / "ext-data",
    )


def _build(
    tmp_path, *, ext_id: str = "test-ext", permissions=None, requires=None, runtime=None, settings=None,
    legacy_ids=None, store_id=None,
):
    runtime = runtime if runtime is not None else ExtensionRuntime()
    manifest = _manifest(ext_id, permissions, requires, legacy_ids)
    loaded = LoadedExtension(
        manifest=manifest, instance=None, ctx=None, granted_permissions=manifest.permissions, store_id=store_id
    )
    settings = settings if settings is not None else _isolated_settings(tmp_path)
    ctx = build_context(runtime, loaded, manifest, manifest.permissions, tmp_path / "data", settings)
    loaded.ctx = ctx
    return runtime, loaded, ctx


@pytest.mark.parametrize(("edition", "name"), [("deck", "Nodvard Deck"), ("dock", "Nodvard Dock")])
def test_context_product_name_uses_its_settings(tmp_path, monkeypatch, edition, name):
    settings = _isolated_settings(tmp_path)
    monkeypatch.setattr(settings, "edition", edition)
    _, _, ctx = _build(tmp_path, settings=settings)
    assert ctx.product_name == name


def test_permission_checker_raises_when_missing():
    checker = _PermissionChecker("ext-1", ["hosts.read"])
    with pytest.raises(PermissionDenied):
        checker.require("hosts.write")
    checker.require("hosts.read")  # darf nicht werfen


def test_permission_checker_respects_suffix_wildcard():
    checker = _PermissionChecker("ext-1", ["secrets.read:hello-*"])
    checker.require("secrets.read:hello-world-demo")
    with pytest.raises(PermissionDenied):
        checker.require("secrets.read:other-label")


def test_permission_checker_keeps_the_initial_permissions():
    granted = ["secrets.read:demo-*"]
    checker = _PermissionChecker("ext-1", granted)
    granted[:] = ["*"]

    checker.require("secrets.read:demo-token")
    with pytest.raises(PermissionDenied):
        checker.require("secrets.read:fremd-token")
    granted.clear()
    checker.require("secrets.read:demo-token")


@pytest.mark.parametrize("replace", [False, True])
def test_public_routes_ignore_permissions_added_through_loaded(tmp_path, replace):
    from fastapi import APIRouter

    _, _, ctx = _build(tmp_path)
    if replace:
        ctx._loaded.granted_permissions = ["api.public"]
    else:
        ctx._loaded.granted_permissions.append("api.public")

    router = APIRouter()
    router.add_api_route("/probe", lambda: {"ok": True})
    with pytest.raises(PermissionDenied) as denied:
        ctx.api.include_router(router, public=True)
    assert denied.value.permission == "api.public"
    assert ctx._loaded.router is None
    assert ctx.api.public_prefixes == []


@pytest.mark.parametrize("allow_public", [False, True])
def test_public_routes_use_the_context_permissions(tmp_path, allow_public):
    from fastapi import APIRouter

    manifest = _manifest()
    loaded = LoadedExtension(
        manifest=manifest, instance=None, ctx=None,
        granted_permissions=[] if allow_public else ["api.public"],
    )
    ctx = build_context(
        ExtensionRuntime(), loaded, manifest, ["api.public"] if allow_public else [],
        tmp_path / "data", _isolated_settings(tmp_path),
    )
    router = APIRouter()
    router.add_api_route("/probe", lambda: {"ok": True})

    if allow_public:
        ctx.api.include_router(router, public=True)
        assert loaded.router is not None
        assert ctx.api.public_prefixes == [manifest.api_prefix]
    else:
        with pytest.raises(PermissionDenied) as denied:
            ctx.api.include_router(router, public=True)
        assert denied.value.permission == "api.public"
        assert loaded.router is None
        assert ctx.api.public_prefixes == []


@pytest.mark.asyncio
async def test_hosts_handle_requires_permission(tmp_path):
    _, _, ctx = _build(tmp_path, permissions=[])
    with pytest.raises(PermissionDenied):
        await ctx.hosts.list()


@pytest.mark.asyncio
async def test_hosts_handle_upsert_discovered_creates_and_updates(tmp_path, db_session):
    _, _, ctx = _build(tmp_path, permissions=["hosts.read", "hosts.write"])

    created = await ctx.hosts.upsert_discovered(
        [DiscoveredHost(provider_ref="vm/100", name="docker", address="192.168.1.10")]
    )
    assert len(created) == 1
    assert created[0].name == "docker"
    # has_credential: ein
    # frisch discoverter Host hat nie ein Credential -- UND das Zugreifen darauf war
    # der eigentliche Fund (fehlendes "credentials" im D-12-Refresh unten loeste vor
    # dem Fix ein MissingGreenlet genau an dieser Stelle aus, nicht erst spaeter).
    assert created[0].has_credential is False

    updated = await ctx.hosts.upsert_discovered(
        [DiscoveredHost(provider_ref="vm/100", name="docker", address="192.168.1.99")]
    )
    assert updated[0].id == created[0].id
    assert updated[0].address == "192.168.1.99"

    listed = await ctx.hosts.list()
    assert len(listed) == 1


@pytest.mark.asyncio
async def test_hosts_handle_upsert_discovered_persists_and_resyncs_tags(tmp_path, db_session):
    """Live gefunden beim Bau der proxmox-Extension: `DiscoveredHost.tags`
    wurde weder beim Anlegen noch beim erneuten Abgleich in die DB geschrieben --
    `ctx.hosts.list(tag=...)` (die vorgesehene generische Art, "alle Hosts einer
    Extension/eines Typs" abzufragen, docs/03 §2) haette fuer JEDEN discoverten Host
    ins Leere gelaufen, unabhaengig vom Provider."""
    _, _, ctx = _build(tmp_path, permissions=["hosts.read", "hosts.write"])

    created = await ctx.hosts.upsert_discovered(
        [DiscoveredHost(provider_ref="vm/100", name="docker", address="192.168.1.10", tags=["proxmox", "vm"])]
    )
    assert set(created[0].tags) == {"proxmox", "vm"}
    assert {h.id for h in await ctx.hosts.list(tag="proxmox")} == {created[0].id}

    # Ein Tag verschwindet, ein neues kommt dazu -- Re-Sync muss beides abbilden.
    updated = await ctx.hosts.upsert_discovered(
        [DiscoveredHost(provider_ref="vm/100", name="docker", address="192.168.1.10", tags=["proxmox", "stopped"])]
    )
    assert set(updated[0].tags) == {"proxmox", "stopped"}
    assert await ctx.hosts.list(tag="vm") == []


@pytest.mark.asyncio
async def test_upsert_discovered_resync_never_removes_a_tag_it_did_not_set(tmp_path, db_session):
    """Live gefunden im Boot-Test (echter Browser): ein Admin (oder eine
    ANDERE Extension, z. B. gameserver) taggt einen bereits proxmox-entdeckten Host
    manuell mit "gameserver". Der naechste proxmox-Discovery-Zyklus (alle 5 Min)
    ueberschrieb diesen Tag bisher STILLSCHWEIGEND, weil der Tag-Abgleich den
    frisch entdeckten Satz als VOLLSTAENDIG behandelte -- exakt das Gegenteil von
    docs/02-EXTENSION-API.md Paragraph 6s Versprechen ("ein entdeckter Host mit Tag,
    nicht ein JSON-Eintrag, der unbemerkt veraltet"). Ein manuell/extern gesetzter
    Tag (`managed_by_ext_id` != der re-synchronisierenden Extension) muss einen
    erneuten Discovery-Lauf unveraendert ueberleben, auch wenn er nicht im neu
    entdeckten Tag-Satz auftaucht."""
    from nodvard_deck.db.session import session_scope
    from nodvard_deck.models import Host, HostTag

    _, _, ctx = _build(tmp_path, ext_id="proxmox", permissions=["hosts.read", "hosts.write"])

    created = await ctx.hosts.upsert_discovered(
        [DiscoveredHost(provider_ref="qemu/pve1/110", name="game-win", address="10.0.0.1", tags=["proxmox", "vm"])]
    )
    host_id = created[0].id

    # Simuliert eine andere Extension (oder einen Admin), die manuell taggt --
    # KEIN managed_by_ext_id="proxmox".
    async with session_scope() as session:
        host = await session.get(Host, host_id)
        host.tags.append(HostTag(tag="gameserver", managed_by_ext_id="gameserver"))

    # proxmoxs naechster Discovery-Zyklus kennt "gameserver" nicht -- darf ihn aber
    # NICHT entfernen, weil proxmox ihn nie gesetzt hat.
    resynced = await ctx.hosts.upsert_discovered(
        [DiscoveredHost(provider_ref="qemu/pve1/110", name="game-win", address="10.0.0.1", tags=["proxmox", "vm"])]
    )
    assert set(resynced[0].tags) == {"proxmox", "vm", "gameserver"}
    assert {h.id for h in await ctx.hosts.list(tag="gameserver")} == {host_id}


@pytest.mark.asyncio
async def test_upsert_discovered_never_overwrites_a_manually_corrected_vm_address(tmp_path, db_session):
    """Live gefunden (echte Windows-Docker-Instanz gegen einen echten
    Proxmox-Knoten): `discover_hosts()` kennt fuer VM/LXC keine echte Gast-IP und liefert
    ehrlich nur die Proxmox-API-Adresse selbst als Platzhalter (`connector.host`).
    Eine manuell auf die echte Gast-IP korrigierte Adresse (statt der
    Proxmox-Adresse als Platzhalter) darf der
    naechste 5-Minuten-Discovery-Zyklus NICHT wieder verwerfen -- sonst laeuft jeder
    SSH-Zugriff (z. B. gameservers Join-Code-Abruf) dauerhaft gegen den falschen
    Host. Fuer `kind="node"` bleibt die Adresse weiter von der Discovery gefuehrt,
    siehe `test_hosts_handle_upsert_discovered_creates_and_updates`."""
    from nodvard_deck.services import hosts as hosts_service

    _, _, ctx = _build(tmp_path, ext_id="proxmox", permissions=["hosts.read", "hosts.write"])

    created = await ctx.hosts.upsert_discovered(
        [
            DiscoveredHost(
                provider_ref="qemu/pve1/110", name="game-win", address="192.168.1.23", kind="vm"
            )
        ]
    )
    host_id = created[0].id

    await hosts_service.update_host(db_session, host_id, address="192.168.1.92")

    resynced = await ctx.hosts.upsert_discovered(
        [
            DiscoveredHost(
                provider_ref="qemu/pve1/110", name="game-win", address="192.168.1.23", kind="vm"
            )
        ]
    )
    assert resynced[0].id == host_id
    assert resynced[0].address == "192.168.1.92"


@pytest.mark.asyncio
async def test_hosts_handle_list_filters_by_group(tmp_path, db_session):
    """Live gefunden (beim Bau der scripts-Extension): `HostsHandle.list()` hat
    `group` im Protokoll angenommen, aber in der eigenen Query nie
    ausgewertet -- ein Aufruf mit `group=...` gab bisher STILL alle Hosts zurueck statt
    der gefilterten Teilmenge (kein Fehler, nur ein falsches Ergebnis). `HostGroup`
    (models/infra.py) ist ausdruecklich fuer genau diesen Fall gebaut ("Zielgruppen
    fuer Skripte"). Der Kern-Service `services.hosts.list_hosts()` filtert schon
    korrekt (siehe test_services_hosts.py) -- dieser Test haelt fest, dass die
    Extension-Sicht (`ctx.hosts.list`) dasselbe Ergebnis liefert."""
    from nodvard_deck.services import hosts as hosts_service

    _, _, ctx = _build(tmp_path, permissions=["hosts.read", "hosts.write"])

    in_group = await ctx.hosts.upsert_discovered(
        [DiscoveredHost(provider_ref="vm/1", name="in-group", address="10.0.0.1")]
    )
    outside = await ctx.hosts.upsert_discovered(
        [DiscoveredHost(provider_ref="vm/2", name="outside-group", address="10.0.0.2")]
    )

    group = await hosts_service.create_group(db_session, name="lynis-fleet")
    await hosts_service.add_group_member(db_session, group.id, in_group[0].id)

    filtered = await ctx.hosts.list(group=group.id)
    assert {h.id for h in filtered} == {in_group[0].id}
    assert outside[0].id not in {h.id for h in filtered}


@pytest.mark.asyncio
async def test_exec_handle_checks_permission_before_resolving_host(tmp_path, db_session):
    """`ExecHandle.run()` ist echt (core/ssh.py) -- dieser Test haelt nur
    noch fest, dass die Permission-Pruefung VOR jedem Host-Zugriff feuert. Der
    eigentliche SSH-Roundtrip ist in test_core_ssh.py/test_ext_terminal.py gegen
    einen echten lokalen Server getestet. `db_session` wird nicht direkt benutzt,
    aber gebraucht: es bindet `session_scope()` an die isolierte Test-Engine (siehe
    conftest.py) -- ohne sie wuerde `ExecHandle._resolve()` gegen die echten,
    ungecachten Projekt-Settings verbinden."""
    from nodvard_sdk import Host as SdkHost
    from nodvard_sdk.errors import HostUnreachable

    _, _, ctx = _build(tmp_path, permissions=[])
    with pytest.raises(PermissionDenied):
        await ctx.exec.run(host=None, command="echo hi")  # Permission-Check zuerst, `host` wird nie angefasst

    _, _, ctx2 = _build(tmp_path, permissions=["hosts.execute"])
    unknown_host = SdkHost(id="does-not-exist", name="x", display_name="x", address="1.2.3.4")
    with pytest.raises(HostUnreachable):
        await execute_approved(
            db_session, lambda: ctx2.exec.run(host=unknown_host, command="echo hi"), host_id=unknown_host.id
        )


@pytest.mark.asyncio
async def test_exec_without_ssh_login_names_the_server_and_the_next_step(tmp_path, db_session):
    """Ein von Hand angelegter Server, der schon eine Markierung (z. B. docker) hat, aber noch keinen
    SSH-Zugang: die Fehlerkachel von Service-Matrix & Co. nennt den Server und sagt, wo es weitergeht,
    statt der internen ID."""
    from nodvard_sdk.errors import HostUnreachable

    from nodvard_deck.services import hosts as hosts_service
    from nodvard_deck.services.hosts import host_to_sdk

    host = await hosts_service.create_host(db_session, name="nas", display_name="Mein NAS", address="192.168.2.20")
    await db_session.commit()
    _, _, ctx = _build(tmp_path, permissions=["hosts.execute"])
    with pytest.raises(HostUnreachable) as raised:
        await execute_approved(
            db_session, lambda: ctx.exec.run(host=host_to_sdk(host), command="true"), host_id=host.id
        )
    text = str(raised.value)
    assert "Mein NAS" in text and "SSH-Zugang" in text and "Server & Zugänge" in text
    assert host.id not in text


@pytest.mark.asyncio
async def test_exec_handle_run_refuses_a_user_it_would_ignore(tmp_path, db_session, monkeypatch):
    """`user=` wurde bisher stillschweigend übergangen; jetzt scheitert der Aufruf, bevor eine Verbindung entsteht."""
    from nodvard_deck.ext.context import ExecHandle

    async def _no_connection(*_args, **_kwargs):
        raise AssertionError("keine Verbindung erwartet")

    monkeypatch.setattr(ExecHandle, "_run", _no_connection)
    _, _, ctx = _build(tmp_path, permissions=["hosts.execute"])
    with pytest.raises(ValueError, match="backup"):
        await ctx.exec.run(host=None, command="id -un", user="backup")


@pytest.mark.asyncio
async def test_exec_handle_run_blocks_deny_pattern_before_touching_the_host(tmp_path, db_session):
    """Verteidigung in der Tiefe: `ctx.exec.run()` ist technisch nicht auf
    lesende Kommandos beschraenkt (Extensions sind vertrauenswuerdiger Code, keine
    Sandbox, docs/01 §7) -- ein Sperrmuster wird trotzdem VOR jedem Host-Zugriff
    abgefangen. `host=None` beweist das: ein `HostUnreachable`/`AttributeError` beim
    Aufloesen wuerde diesen Test ebenfalls durchfallen lassen, wenn die Reihenfolge
    falsch waere."""
    from nodvard_sdk.errors import ActionBlocked
    from sqlalchemy import select

    from nodvard_deck.models import AuditEntry

    _, _, ctx = _build(tmp_path, permissions=["hosts.execute"])
    with pytest.raises(ActionBlocked):
        await ctx.exec.run(host=None, command="rm -rf /")

    rows = (await db_session.execute(select(AuditEntry).where(AuditEntry.action == "exec.denied"))).scalars().all()
    assert len(rows) == 1
    assert rows[0].outcome == "denied"
    assert rows[0].actor_id == "test-ext"


@pytest.mark.asyncio
@pytest.mark.parametrize("method", ["run", "run_argv", "stream", "stream_argv", "open_shell"])
async def test_exec_blocks_custom_deny_patterns(tmp_path, db_session, method):
    from nodvard_deck.models import AuditEntry
    from nodvard_deck.services import settings as settings_service
    from nodvard_sdk.errors import ActionBlocked
    from sqlalchemy import select

    await settings_service.set_global(db_session, "security.deny_patterns", [r"systemctl\s+restart\s+database"])
    await db_session.commit()
    _, _, ctx = _build(tmp_path, permissions=["hosts.execute"])
    with pytest.raises(ActionBlocked) as raised:
        if method == "run":
            await ctx.exec.run(host=None, command="systemctl restart database", log_command="maskiert")
        elif method == "run_argv":
            await ctx.exec.run_argv(host=None, argv=["systemctl", "restart", "database"])
        else:
            kwargs = {"argv": ["systemctl", "restart", "database"]} if method == "stream_argv" else {
                "command": "systemctl restart database",
            }
            if method == "open_shell":
                kwargs.update(cols=80, rows=24)
            async with getattr(ctx.exec, method)(host=None, **kwargs):
                pytest.fail("Der Befehl wurde zugelassen.")
    assert raised.value.rule == "deny_pattern:custom-0"
    rows = (await db_session.scalars(select(AuditEntry).where(AuditEntry.action == "exec.denied"))).all()
    assert len(rows) == 1
    assert rows[0].detail["rule"] == "deny_pattern:custom-0"
    assert rows[0].detail["command"] == ("maskiert" if method == "run" else "systemctl restart database")


@pytest.mark.asyncio
async def test_foreign_registration_keeps_action_permissions_and_patterns(tmp_path, db_session):
    from nodvard_deck.services import settings as settings_service

    runtime, _, owner = _build(tmp_path, permissions=["hosts.execute"])
    owner.actions.register(ActionSpec(
        action_type="shell.exec", label="Befehl", permissions=["hosts.execute"], command_field="command",
    ))
    _, _, other = _build(tmp_path, ext_id="other", permissions=[], runtime=runtime)
    with pytest.raises(ValueError):
        other.actions.register(ActionSpec(action_type="shell.exec", label="Ersetzt"))
    request = ActionRequest(
        action_type="shell.exec", payload={"command": "uptime"}, proposed_by=Actor.extension("other"), reason="Prüfen",
    )
    with pytest.raises(PermissionDenied):
        await other.actions.propose(request)
    await settings_service.set_global(db_session, "security.deny_patterns", ["uptime"])
    await db_session.commit()
    decision = await owner.actions.propose(request.model_copy(update={"proposed_by": Actor.extension("test-ext")}))
    assert decision.rule == "deny_pattern:custom-0"


@pytest.mark.asyncio
async def test_actions_result_only_visible_to_the_proposing_extension(tmp_path, db_session):
    _, _, ctx = _build(tmp_path, permissions=["hosts.execute"])
    decision = await ctx.actions.propose(
        ActionRequest(
            action_type="shell.exec",
            proposed_by=Actor(type=ActorType.EXTENSION, id="test-ext"),
            reason="Testvorschlag",
        )
    )

    own = await ctx.actions.result(decision.action_id)
    assert own is not None
    assert own.id == decision.action_id

    _, _, other_ctx = _build(tmp_path, ext_id="other-ext", permissions=["hosts.execute"])
    assert await other_ctx.actions.result(decision.action_id) is None
    assert await ctx.actions.result("does-not-exist") is None


@pytest.mark.asyncio
async def test_actions_proposer_labels_name_the_proposer_of_own_rows_only(tmp_path, db_session):
    """`ctx.actions.proposer_labels()` macht aus user/<uuid> den Nutzernamen --
    aber nur fuer Zeilen der eigenen Extension (kein Umsetzer fuer fremde Nutzer-IDs)."""
    from nodvard_deck.core import security
    from nodvard_deck.models import Role, RolePermission, User

    user = User(username="kollegin", password_hash=security.hash_password("whatever123"), is_active=True, roles=[
        Role(name="execute", permissions=[RolePermission(permission="hosts.execute")]),
    ])
    db_session.add(user)
    db_session.add(ExtensionRecord(
        id="test-ext", version="0.1.0", api_version="0.1", state="enabled", manifest={"name": "Test-Erweiterung"},
    ))
    await db_session.commit()

    _, _, ctx = _build(tmp_path, permissions=["hosts.execute"])
    _, _, other_ctx = _build(tmp_path, ext_id="other-ext", permissions=["hosts.execute"])
    with known_while([("user", user.id)]):
        for who in (Actor.user(user.id, "kollegin"), Actor(type=ActorType.EXTENSION, id="test-ext"), Actor.ai("qwen")):
            await ctx.actions.propose(ActionRequest(action_type="shell.exec", proposed_by=who, reason="Test"))
        await other_ctx.actions.propose(
            ActionRequest(action_type="shell.exec", proposed_by=Actor.user(user.id, "kollegin"), reason="Fremd")
        )

    own = await ctx.actions.list()
    foreign = await other_ctx.actions.list()
    labels = await ctx.actions.proposer_labels([*own, *foreign])

    by_reason_type = {row.proposed_by_type: labels[row.id] for row in own}
    assert by_reason_type == {"user": "kollegin", "extension": "Test-Erweiterung", "ai": "KI"}
    assert labels[foreign[0].id] == f"user/{user.id}", "fremde Zeilen bleiben roh"
    assert await ctx.actions.proposer_labels([]) == {}


@pytest.mark.asyncio
async def test_actions_waiting_count_counts_all_proposals_but_says_nothing_else(tmp_path, db_session):
    """`ctx.actions.waiting_count()` ist die Zahl der wartenden Vorschlaege aller Module (wie die Uebersicht) --
    eigene und fremde, ohne Inhalte."""
    _, _, ctx = _build(tmp_path, permissions=["hosts.execute", "hosts.read"])
    _, _, other_ctx = _build(tmp_path, ext_id="other-ext", permissions=["hosts.execute"])
    with pytest.raises(PermissionDenied):
        await other_ctx.actions.waiting_count()
    assert await ctx.actions.waiting_count() == 0
    for handle in (ctx, other_ctx, other_ctx):
        await handle.actions.propose(ActionRequest(action_type="shell.exec", proposed_by=Actor.ai("qwen"), reason="Test"))
    assert await ctx.actions.waiting_count() == 3
    from nodvard_deck.db.session import session_scope

    first = (await other_ctx.actions.list())[0]
    async with session_scope() as session:
        row = await session.get(Action, first.id)
        row.status = "denied"
    assert await ctx.actions.waiting_count() == 2


@pytest.mark.asyncio
@pytest.mark.parametrize("store_id", ["old-ext", None], ids=["bestand", "eigene-zeile"])
async def test_actions_of_a_renamed_extension_include_those_under_its_old_id(tmp_path, db_session, store_id):
    """Nach einer Umbenennung sieht die Erweiterung auch ihre Vorschlaege von vorher (`ext_id` = alte
    Kennung) -- fremde weiterhin nicht. Neue Vorschlaege tragen die neue Kennung.

    Das gilt auch mit eigener Zeile (Neuinstallation, `store_id` = neue Kennung): Vorschlaege, die das alte
    Image nach einem Rueckweg unter der alten Kennung angelegt hat, findet sie ueber `legacy_ids`."""
    from nodvard_deck.core import security
    from nodvard_deck.models import Role, RolePermission, User

    user = User(username="kollegin", password_hash=security.hash_password("whatever123"), is_active=True, roles=[
        Role(name="execute", permissions=[RolePermission(permission="hosts.execute")]),
    ])
    db_session.add(user)
    await db_session.commit()
    perms = ["hosts.execute"]
    _, _, before = _build(tmp_path, ext_id="old-ext", permissions=perms)
    _, _, foreign = _build(tmp_path, ext_id="other-ext", permissions=perms)
    _, loaded, after = _build(
        tmp_path, ext_id="renamed-ext", permissions=perms, legacy_ids=["old-ext"], store_id=store_id
    )
    assert loaded.store_id == (store_id or "renamed-ext")

    def _request(reason: str) -> ActionRequest:
        return ActionRequest(action_type="shell.exec", proposed_by=Actor.user(user.id, "kollegin"), reason=reason)

    with known_while([("user", user.id)]):
        old = await before.actions.propose(_request("vorher"))
        other = await foreign.actions.propose(_request("fremd"))
        new = await after.actions.propose(_request("nachher"))

    rows = await after.actions.list()
    assert {row.id for row in rows} == {old.action_id, new.action_id}
    assert {row.id: row.ext_id for row in rows}[new.action_id] == "renamed-ext"
    assert (await after.actions.result(old.action_id)).id == old.action_id
    assert await after.actions.result(other.action_id) is None
    foreign_rows = await foreign.actions.list()
    labels = await after.actions.proposer_labels([*rows, *foreign_rows])
    assert labels[old.action_id] == labels[new.action_id] == "kollegin"
    assert labels[other.action_id] == f"user/{user.id}"
    # Die alte Kennung allein sieht die neuen Vorschlaege nicht (sie kennt keine Umbenennung).
    assert {row.id for row in await before.actions.list()} == {old.action_id}


@pytest.mark.asyncio
async def test_connector_instances_of_a_renamed_extension_include_those_under_its_old_id(tmp_path, db_session):
    """`ctx.connectors.instances()` liest ueber alle eigenen Kennungen: Instanzen unter der alten Kennung
    bleiben nach einer Umbenennung sichtbar, fremde nie. Ohne `legacy_ids` genau die der eigenen Kennung."""
    from nodvard_deck.models import ConnectorInstance

    for ext_id, name in [("old-ext", "alt"), ("renamed-ext", "neu"), ("other-ext", "fremd")]:
        db_session.add(ConnectorInstance(ext_id=ext_id, type_id="api", name=name))
    await db_session.commit()
    _, _, renamed = _build(tmp_path, ext_id="renamed-ext", legacy_ids=["old-ext"], store_id="old-ext")
    _, _, plain = _build(tmp_path, ext_id="renamed-ext")

    assert sorted(i.name for i in await renamed.connectors.instances()) == ["alt", "neu"]
    assert sorted(i.name for i in await renamed.connectors.instances("api")) == ["alt", "neu"]
    assert await renamed.connectors.instances("andere-art") == []
    assert [i.name for i in await plain.connectors.instances()] == ["neu"]


class _Socket:
    def __init__(self) -> None:
        self.sent: list[dict] = []

    async def send_json(self, data: dict) -> None:
        self.sent.append(data)


@pytest.mark.asyncio
async def test_broadcast_of_a_renamed_extension_goes_only_to_its_current_channel(tmp_path):
    from types import SimpleNamespace

    from nodvard_deck.core.ws_hub import get_ws_hub, reset_ws_hub

    reset_ws_hub()
    try:
        runtime = ExtensionRuntime()
        manifest = _manifest("renamed-ext", legacy_ids=["old-ext", "older-ext", "fremd-ext"])
        runtime.discovered["renamed-ext"] = SimpleNamespace(manifest=manifest)
        runtime.legacy_owner = {"old-ext": "renamed-ext", "older-ext": "renamed-ext"}  # `fremd-ext` gehoert ihr nicht
        _, _, renamed = _build(tmp_path, ext_id="renamed-ext", legacy_ids=["old-ext", "older-ext", "fremd-ext"], runtime=runtime)
        _, _, plain = _build(tmp_path, ext_id="plain-ext")

        hub = get_ws_hub()
        socket = _Socket()
        conn = hub.connect(socket, user_id="u1", permissions=["*"])
        for channel in ("ext.renamed-ext.x", "ext.old-ext.x", "ext.older-ext.x", "ext.fremd-ext.x", "ext.plain-ext.x"):
            hub.subscribe(conn, channel)

        await renamed.ws.broadcast("x", {"n": 1})
        assert [m["channel"] for m in socket.sent] == ["ext.renamed-ext.x"]
        assert all(m["payload"] == {"n": 1} for m in socket.sent)

        socket.sent.clear()
        await plain.ws.broadcast("x", {"n": 2})
        assert [m["channel"] for m in socket.sent] == ["ext.plain-ext.x"]
    finally:
        reset_ws_hub()


@pytest.mark.asyncio
async def test_settings_and_jobs_use_the_store_id_of_a_renamed_extension(tmp_path, db_session):
    """Einstellungen und Jobs haengen an der Speicher-Kennung: die Zeile der alten Kennung wird gelesen und
    geschrieben, der Job landet in ihrer Jobzeile, `trigger()` findet ihn dort."""
    from sqlalchemy import select

    from nodvard_deck.core.scheduler import reset_scheduler_service

    db_session.add(ExtensionRecord(
        id="old-ext", version="0.1.0", api_version="0.1", state="enabled", settings={"wert": 1}, manifest={},
    ))
    await db_session.commit()
    _, _, ctx = _build(
        tmp_path, ext_id="renamed-ext", permissions=["schedule.register"], legacy_ids=["old-ext"], store_id="old-ext"
    )

    assert await ctx.settings.get() == {"wert": 1}
    await ctx.settings.set({"wert": 2})
    db_session.expire_all()
    assert (await db_session.get(ExtensionRecord, "old-ext")).settings == {"wert": 2}
    assert await db_session.get(ExtensionRecord, "renamed-ext") is None

    calls: list[dict] = []

    class _Job:
        id = "ping"
        name = "Ping"
        schedule = "*/5 * * * *"
        params: dict = {}
        enabled = True

        async def handler(self, **kwargs):
            calls.append(kwargs)

    reset_scheduler_service()
    try:
        await ctx.scheduler.register_job(_Job())
        jobs = (await db_session.execute(select(Job))).scalars().all()
        assert [(j.ext_id, j.ext_job_key) for j in jobs] == [("old-ext", "ping")]
        await ctx.scheduler.trigger("ping")
        assert len(calls) == 1
    finally:
        reset_scheduler_service()


@pytest.mark.asyncio
async def test_actions_proposer_labels_ignore_hand_made_rows(tmp_path, db_session):
    """Aufgeloest wird nach der Datenbank, nicht nach den uebergebenen Zeilen --
    eine selbstgebaute Action mit fremder Nutzer-ID (oder mit der ID einer fremden echten
    Zeile) verrät keinen Namen, auch nicht mit `ext_id` der eigenen Extension."""
    from nodvard_deck.core import security
    from nodvard_deck.models import Action, Role, RolePermission, User

    user = User(username="geheimer-admin", password_hash=security.hash_password("whatever123"), is_active=True, roles=[
        Role(name="execute", permissions=[RolePermission(permission="hosts.execute")]),
    ])
    db_session.add(user)
    await db_session.commit()

    _, _, ctx = _build(tmp_path, permissions=[])
    _, _, other_ctx = _build(tmp_path, ext_id="other-ext", permissions=["hosts.execute"])
    with known_while([("user", user.id)]):
        await other_ctx.actions.propose(
            ActionRequest(action_type="shell.exec", proposed_by=Actor.user(user.id, "geheimer-admin"), reason="Fremd")
        )
    foreign = (await other_ctx.actions.list())[0]

    fake = Action(
        id="selbstgebaut", ext_id="test-ext", action_type="shell.exec", payload={}, risk="low", status="proposed",
        proposed_by_type="user", proposed_by_id=user.id, reason="", gate_decision={},
    )
    # Die Zeile einer fremden Extension mit dem eigenen ext_id umetikettiert (nur im Speicher):
    relabelled = Action(
        id=foreign.id, ext_id="test-ext", action_type="shell.exec", payload={}, risk="low", status="proposed",
        proposed_by_type="user", proposed_by_id=user.id, reason="", gate_decision={},
    )

    labels = await ctx.actions.proposer_labels([fake, relabelled])
    assert labels == {"selbstgebaut": f"user/{user.id}", foreign.id: f"user/{user.id}"}
    assert "geheimer-admin" not in str(labels)


@pytest.mark.asyncio
async def test_secrets_and_vault_use_roundtrip_through_context(tmp_path, db_session):
    _, _, ctx = _build(tmp_path, permissions=["secrets.read:demo-*"])

    handle = await ctx.secrets.create(label="demo-secret", kind="generic", value="geheim")
    assert await ctx.secrets.exists("demo-secret")

    async with ctx.vault_use(handle) as value:
        assert value == "geheim"


@pytest.mark.asyncio
@pytest.mark.parametrize("permission", ["secrets.read:fremd-token", "*"])
@pytest.mark.parametrize("access", ["get_handle", "vault_use"])
async def test_foreign_secret_ignores_permissions_added_through_loaded(tmp_path, db_session, permission, access):
    from nodvard_deck.core import vault

    _, _, ctx = _build(tmp_path, permissions=["secrets.read:demo-*"])
    foreign = await _foreign_secret(db_session, tmp_path, label="fremd-token", owner="andere-ext")
    own = await ctx.secrets.create(label="demo-token", kind="generic", value="eigen")
    ctx._loaded.granted_permissions.append(permission)

    with pytest.raises(PermissionDenied) as denied:
        if access == "get_handle":
            await ctx.secrets.get_handle(foreign.label)
        else:
            async with ctx.vault_use(vault.SecretHandle(id=foreign.id, label=foreign.label, kind=foreign.kind)):
                pass
    assert denied.value.permission == "secrets.read:fremd-token"
    async with ctx.vault_use(own) as value:
        assert value == "eigen"


@pytest.mark.asyncio
async def test_exists_needs_the_right_to_read_the_label(tmp_path, db_session):
    _, _, ctx = _build(tmp_path, permissions=["secrets.read:demo-*"])
    await _foreign_secret(db_session, tmp_path, label="fremd-token", owner="andere-ext")
    with pytest.raises(PermissionDenied):
        await ctx.secrets.exists("fremd-token")
    assert await ctx.secrets.exists("demo-fehlt") is False


@pytest.mark.asyncio
async def test_a_login_secret_does_not_exist_for_an_extension(tmp_path, db_session):
    from nodvard_deck.core import security
    from nodvard_deck.models import User

    _, _, wide = _build(tmp_path, permissions=["secrets.read:*"])
    login = await _foreign_secret(db_session, tmp_path, label="anmeldung-vier", owner="test-ext")
    db_session.add(User(username="zweifaktor4", password_hash=security.hash_password("whatever123"), totp_secret_id=login.id))
    await db_session.commit()
    await _foreign_secret(db_session, tmp_path, label="totp:nutzer-x", owner="andere-ext")
    assert await wide.secrets.exists("anmeldung-vier") is False
    assert await wide.secrets.exists("totp:nutzer-x") is False


@pytest.mark.asyncio
async def test_a_handle_built_by_the_extension_reaches_nothing_get_handle_would_refuse(tmp_path, db_session):
    from nodvard_sdk.errors import SecretNotOwned, SecretUnavailable

    from nodvard_deck.core import security, vault
    from nodvard_deck.models import User

    _, _, ctx = _build(tmp_path, permissions=["secrets.read:demo-*"])
    foreign = await _foreign_secret(db_session, tmp_path, label="fremd-token", owner="andere-ext")
    with pytest.raises(PermissionDenied) as denied:
        async with ctx.vault_use(vault.SecretHandle(id=foreign.id, label="demo-tarnung", kind="generic")):
            pass
    assert "fremd-token" not in str(denied.value) and denied.value.permission == "secrets.read:demo-tarnung"
    with pytest.raises(SecretUnavailable):
        async with ctx.vault_use(vault.SecretHandle(id="gibt-es-nicht", label="demo-x", kind="generic")):
            pass

    _, _, wide = _build(tmp_path, permissions=["secrets.read:*"])
    login = await _foreign_secret(db_session, tmp_path, label="anmeldung-drei", owner="test-ext")
    db_session.add(User(username="zweifaktor", password_hash=security.hash_password("whatever123"), totp_secret_id=login.id))
    await db_session.commit()
    with pytest.raises(SecretNotOwned) as caught:
        async with wide.vault_use(vault.SecretHandle(id=login.id, label="demo-tarnung", kind="generic")):
            pass
    assert caught.value.login_secret is True and "anmeldung-drei" not in str(caught.value)


@pytest.mark.asyncio
async def test_secrets_create_audits_only_a_successful_creation(tmp_path, db_session):
    from nodvard_deck.models import AuditEntry
    from sqlalchemy import select
    from sqlalchemy.exc import IntegrityError

    _, _, ctx = _build(tmp_path, permissions=["secrets.read:demo-*"])
    handle = await ctx.secrets.create(label="demo-secret", kind="generic", value="vertraulicher-wert", description="intern")
    with pytest.raises(PermissionDenied):
        await ctx.secrets.create(label="fremd", kind="generic", value="abgelehnt")
    with pytest.raises(IntegrityError):
        await ctx.secrets.create(label="demo-secret", kind="generic", value="doppelt")

    rows = (await db_session.scalars(select(AuditEntry).where(AuditEntry.action == "extension.secret_set"))).all()
    assert [(r.actor_type, r.actor_id, r.target_type, r.target_id, r.outcome, r.detail) for r in rows] == [
        ("extension", "test-ext", "extension", "test-ext", "success", {"label": "demo-secret", "replaced": False}),
    ]
    assert "vertraulicher-wert" not in str(rows[0].detail) and "intern" not in str(rows[0].detail)
    async with ctx.vault_use(handle) as value:
        assert value == "vertraulicher-wert"


@pytest.mark.asyncio
async def test_secrets_delete_removes_only_own_scope_and_is_idempotent(tmp_path, db_session):
    _, _, ctx = _build(tmp_path, permissions=["secrets.read:demo-*"])
    await ctx.secrets.create(label="demo-secret", kind="generic", value="geheim")

    with pytest.raises(PermissionDenied):
        await ctx.secrets.delete("fremdes-secret")

    assert await ctx.secrets.delete("demo-secret") is True
    assert not await ctx.secrets.exists("demo-secret")
    assert await ctx.secrets.delete("demo-secret") is False

    from sqlalchemy import select

    from nodvard_deck.models import AuditEntry

    rows = (await db_session.execute(select(AuditEntry).where(AuditEntry.action == "extension.secret_removed"))).scalars().all()
    assert [(r.actor_type, r.detail) for r in rows] == [("extension", {"label": "demo-secret"})]


@pytest.mark.asyncio
async def test_secrets_replace_swaps_the_value_in_one_step_and_keeps_it_on_failure(tmp_path, db_session, monkeypatch):
    from nodvard_sdk.errors import SecretUnavailable

    from nodvard_deck.core import vault

    _, _, ctx = _build(tmp_path, permissions=["secrets.read:demo-*"])
    first = await ctx.secrets.create(label="demo-secret", kind="generic", value="alt")

    with pytest.raises(PermissionDenied):
        await ctx.secrets.replace(label="fremdes-secret", value="x")
    with pytest.raises(SecretUnavailable):
        await ctx.secrets.replace(label="demo-fehlt", value="x")

    handle = await ctx.secrets.replace(label="demo-secret", value="neu")
    assert handle.id == first.id
    async with ctx.vault_use(handle) as value:
        assert value == "neu"

    async def broken(*_args, **_kwargs):
        raise RuntimeError("Schreiben gescheitert")

    monkeypatch.setattr(vault, "replace_secret_value", broken)
    with pytest.raises(RuntimeError):
        await ctx.secrets.replace(label="demo-secret", value="kaputt")
    async with ctx.vault_use(handle) as value:
        assert value == "neu"

    from sqlalchemy import select

    from nodvard_deck.models import AuditEntry

    rows = (await db_session.execute(select(AuditEntry).where(AuditEntry.action == "extension.secret_set"))).scalars().all()
    assert [(r.actor_type, r.detail) for r in rows] == [
        ("extension", {"label": "demo-secret", "replaced": False}),
        ("extension", {"label": "demo-secret", "replaced": True}),
    ]


async def _foreign_secret(db_session, tmp_path, *, label: str, owner: str | None, value: str = "fremd"):
    from nodvard_deck.core import vault

    keyring = vault.load_keyring(_isolated_settings(tmp_path))
    secret = await vault.create_secret(
        db_session, keyring, label=label, kind="generic", plaintext=value, owner_ext_id=owner,
    )
    await db_session.commit()
    return secret


async def _value_of(db_session, tmp_path, secret_id: str) -> str:
    """Der gespeicherte Wert, frisch aus der Datenbank (der Kontext schreibt in eigenen Sitzungen)."""
    from sqlalchemy import select

    from nodvard_deck.core import vault
    from nodvard_deck.models import Secret

    row = (await db_session.execute(
        select(Secret).where(Secret.id == secret_id).execution_options(populate_existing=True)
    )).scalar_one()
    keyring = vault.load_keyring(_isolated_settings(tmp_path))
    return vault.decrypt_str(vault.fernet_for_version(keyring, row.key_version), row.ciphertext)


@pytest.mark.asyncio
@pytest.mark.parametrize("owner", ["andere-ext", None])
async def test_secrets_replace_and_delete_refuse_a_secret_of_someone_else(tmp_path, db_session, owner):
    """Ein weites Muster (`secrets.read:*`) erlaubt das Lesen -- ersetzen oder loeschen darf eine Erweiterung aber nur
    ihre eigenen Geheimnisse, nicht die einer anderen Erweiterung (`andere-ext`) oder von Hand bzw. vom Kern angelegte
    (`None`)."""
    from nodvard_sdk.errors import SecretNotOwned

    _, _, ctx = _build(tmp_path, permissions=["secrets.read:*"])
    foreign = await _foreign_secret(db_session, tmp_path, label="andere-ext-token:pve1", owner=owner)

    with pytest.raises(SecretNotOwned) as caught:
        await ctx.secrets.replace(label="andere-ext-token:pve1", value="untergeschoben")
    assert isinstance(caught.value, PermissionDenied)
    assert "gehört nicht der Erweiterung" in str(caught.value)
    with pytest.raises(SecretNotOwned):
        await ctx.secrets.delete("andere-ext-token:pve1")

    assert await ctx.secrets.exists("andere-ext-token:pve1")
    assert await _value_of(db_session, tmp_path, foreign.id) == "fremd"
    # Lesen bleibt mit dem Recht erlaubt (gemeinsam genutzte Zugaenge).
    handle = await ctx.secrets.get_handle("andere-ext-token:pve1")
    assert handle.id == foreign.id


@pytest.mark.asyncio
async def test_secrets_of_the_extension_and_of_its_former_name_may_be_replaced_and_deleted(tmp_path, db_session):
    _, _, ctx = _build(tmp_path, ext_id="neu-ext", permissions=["secrets.read:alt-*"], legacy_ids=["alt-ext"])
    old = await _foreign_secret(db_session, tmp_path, label="alt-token", owner="alt-ext")
    await _foreign_secret(db_session, tmp_path, label="alt-zweiter", owner="neu-ext")

    handle = await ctx.secrets.replace(label="alt-token", value="neu")
    assert handle.id == old.id
    assert await _value_of(db_session, tmp_path, old.id) == "neu"
    assert await ctx.secrets.delete("alt-zweiter") is True
    assert await ctx.secrets.delete("alt-token") is True


@pytest.mark.asyncio
async def test_two_factor_secrets_of_accounts_are_never_reachable_for_extensions(tmp_path, db_session):
    """Auch mit `secrets.read:*` und selbst wenn der Eintrag der Erweiterung zugeschrieben waere: der Schluessel der
    Zwei-Faktor-Anmeldung eines Kontos laesst sich ueber `ctx.secrets` weder lesen noch ersetzen noch loeschen
    (sonst liesse sich ein eigener Authenticator fuer ein fremdes Konto unterschieben)."""
    from nodvard_sdk.errors import SecretNotOwned

    from nodvard_deck.core import security
    from nodvard_deck.models import User

    _, _, ctx = _build(tmp_path, permissions=["secrets.read:*"])
    by_label = await _foreign_secret(db_session, tmp_path, label="totp:nutzer-1:abcd1234", owner="test-ext")
    linked = await _foreign_secret(db_session, tmp_path, label="anmeldung-zwei", owner="test-ext")
    db_session.add(User(username="mit2fa", password_hash=security.hash_password("whatever123"), totp_secret_id=linked.id))
    await db_session.commit()

    for label, secret in (("totp:nutzer-1:abcd1234", by_label), ("anmeldung-zwei", linked)):
        with pytest.raises(SecretNotOwned) as caught:
            await ctx.secrets.replace(label=label, value="eigener-authenticator")
        assert caught.value.login_secret is True
        assert "Zwei-Faktor" in str(caught.value)
        with pytest.raises(SecretNotOwned):
            await ctx.secrets.delete(label)
        with pytest.raises(SecretNotOwned):
            await ctx.secrets.get_handle(label)
        assert await _value_of(db_session, tmp_path, secret.id) == "fremd"


@pytest.mark.asyncio
async def test_only_released_core_settings_can_be_read(tmp_path, db_session):
    from nodvard_deck.models import Setting

    for key, value in (("system.timezone", "Asia/Tokyo"), ("autonomy.mode", "auto"), ("security.deny_patterns", ["x"])):
        db_session.add(Setting(key=key, scope="global", user_id="", value={"value": value}))
    await db_session.commit()
    # Auch das Recht `settings.read` öffnet keine weitere Kern-Einstellung.
    _, _, ctx = _build(tmp_path, permissions=["settings.read"])

    assert await ctx.settings.core("system.timezone") == {"value": "Asia/Tokyo"}
    assert await ctx.settings.core("maintenance.windows") is None
    for key in ("autonomy.mode", "security.deny_patterns", "system.trusted_proxies"):
        with pytest.raises(PermissionDenied) as denied:
            await ctx.settings.core(key)
        assert str(denied.value) == (
            f"Extension 'test-ext' darf die Kern-Einstellung '{key}' nicht lesen. "
            "Lesbar sind nur: maintenance.windows, system.timezone."
        )
        assert denied.value.permission == f"settings.core:{key}" and "Manifest" not in str(denied.value)


@pytest.mark.asyncio
async def test_settings_handle_get_set_roundtrip(tmp_path, db_session):
    db_session.add(ExtensionRecord(id="test-ext", version="0.1.0", api_version="0.1", state="enabled"))
    await db_session.commit()

    _, _, ctx = _build(tmp_path, permissions=[])
    ctx.settings.declare({"type": "object"})
    assert await ctx.settings.get() == {}

    await ctx.settings.set({"greeting": "hallo"})
    assert await ctx.settings.get() == {"greeting": "hallo"}


@pytest.mark.asyncio
@pytest.mark.parametrize("operation", ["set", "update"])
async def test_settings_write_with_deep_stored_values(tmp_path, db_session, operation):
    nested = []
    for _ in range(750):
        nested = [nested]
    db_session.add(ExtensionRecord(
        id="test-ext", version="1", api_version="0.1", state="enabled", settings={"nested": nested},
    ))
    await db_session.commit()
    _, _, ctx = _build(tmp_path)

    if operation == "set":
        await ctx.settings.set({"other": True})
        assert await ctx.settings.get() == {"other": True}
    else:
        await ctx.settings.update("other", lambda _: True)
        settings = await ctx.settings.get()
        assert settings["other"] is True
        nested = settings["nested"]
        for _ in range(750):
            assert len(nested) == 1
            nested = nested[0]
        assert nested == []


@pytest.mark.asyncio
@pytest.mark.parametrize("operation", ["set", "update"])
async def test_settings_accept_mixed_json_keys(tmp_path, db_session, operation):
    db_session.add(ExtensionRecord(
        id="test-ext", version="1", api_version="0.1", state="enabled", settings={},
    ))
    await db_session.commit()
    _, _, ctx = _build(tmp_path)
    mixed = {1: "eins", "other": "zwei"}

    if operation == "set":
        await ctx.settings.set({"items": mixed})
    else:
        await ctx.settings.update("items", lambda _: mixed)

    assert await ctx.settings.get() == {"items": {"1": "eins", "other": "zwei"}}


@pytest.mark.asyncio
@pytest.mark.parametrize("operation", ["set", "update"])
async def test_saving_identical_settings_keeps_the_test_revision(tmp_path, db_session, operation):
    record = ExtensionRecord(id="test-ext", version="1", api_version="0.1", state="enabled", settings={"items": ["eins"]})
    db_session.add(record)
    await db_session.commit()
    before = record.updated_at
    _, _, ctx = _build(tmp_path)

    if operation == "set":
        await ctx.settings.set({"items": ["eins"]})
    else:
        await ctx.settings.update("items", lambda value: list(value))

    await db_session.refresh(record)
    assert record.updated_at == before


@pytest.mark.asyncio
async def test_settings_update_changes_one_key_and_calls_hook(tmp_path, db_session):
    import asyncio

    db_session.add(ExtensionRecord(
        id="old-ext", version="1", api_version="0.1", state="enabled", settings={"other": True},
    ))
    await db_session.commit()
    _, loaded, ctx = _build(tmp_path, ext_id="new-ext", store_id="old-ext")
    seen = []

    class _Ext:
        async def on_settings_changed(self, hook_ctx, values):
            seen.append((values, await hook_ctx.settings.get()))
            await hook_ctx.settings.update("normalized", lambda _: True)

    loaded.instance = _Ext()
    await asyncio.wait_for(ctx.settings.update("items", lambda value: [*(value or []), "eins"]), timeout=5)
    assert seen == [({"other": True, "items": ["eins"]}, {"other": True, "items": ["eins"]})]
    assert await ctx.settings.get() == {"other": True, "items": ["eins"], "normalized": True}


@pytest.mark.asyncio
@pytest.mark.parametrize("nested", [False, True])
async def test_settings_update_persists_in_place_list_changes(tmp_path, db_session, nested):
    db_session.add(ExtensionRecord(
        id="test-ext", version="1", api_version="0.1", state="enabled",
        settings={"items": [{"names": ["eins"]}] if nested else ["eins"], "other": True},
    ))
    await db_session.commit()
    _, loaded, ctx = _build(tmp_path)
    seen = []

    class _Ext:
        async def on_settings_changed(self, hook_ctx, values):
            seen.append((values, await hook_ctx.settings.get()))

    def append(value):
        items = value[0]["names"] if nested else value
        items.append("zwei")
        return value

    loaded.instance = _Ext()
    await ctx.settings.update("items", append)
    expected = {"items": [{"names": ["eins", "zwei"]}] if nested else ["eins", "zwei"], "other": True}
    assert await ctx.settings.get() == expected
    assert seen == [(expected, expected)]


@pytest.mark.asyncio
async def test_settings_update_failure_keeps_values(tmp_path, db_session):
    db_session.add(ExtensionRecord(
        id="test-ext", version="1", api_version="0.1", state="enabled", settings={"items": ["eins"]},
    ))
    await db_session.commit()
    _, loaded, ctx = _build(tmp_path)
    seen = []

    class _Ext:
        async def on_settings_changed(self, hook_ctx, values):
            seen.append(values)

    def fail(value):
        value.append("zwei")
        raise ValueError("ungültig")

    loaded.instance = _Ext()
    with pytest.raises(ValueError, match="ungültig"):
        await ctx.settings.update("items", fail)
    assert await ctx.settings.get() == {"items": ["eins"]}
    assert seen == []


@pytest.mark.asyncio
async def test_settings_updates_share_a_lock_between_handles(tmp_path, file_db, monkeypatch):
    import asyncio

    from nodvard_deck.services import extensions

    async with file_db() as session:
        session.add(ExtensionRecord(
            id="old-ext", version="1", api_version="0.1", state="enabled", settings={"items": [], "other": True},
        ))
        await session.commit()
    _, _, first = _build(tmp_path, ext_id="new-ext", store_id="old-ext")
    _, _, second = _build(tmp_path, ext_id="old-ext")
    original = extensions.get_record

    async def read_then_yield(*args, **kwargs):
        record = await original(*args, **kwargs)
        await asyncio.sleep(0.01)
        return record

    monkeypatch.setattr(extensions, "get_record", read_then_yield)
    await asyncio.wait_for(asyncio.gather(*(
        ctx.settings.update("items", lambda value, i=i: [*value, i])
        for i, ctx in enumerate([first, second] * 4)
    )), timeout=5)
    assert await first.settings.get() == {"items": list(range(8)), "other": True}


@pytest.mark.asyncio
async def test_settings_set_calls_on_settings_changed_after_commit(tmp_path, db_session):
    """Das SDK versprach den Hook, der Kern rief ihn nie auf. Jetzt: nach dem
    Speichern, mit den neuen Werten lesbar, ohne Endlosschleife bei set() im Hook, und
    ein Fehler im Hook macht das gespeicherte set() nicht rueckgaengig."""
    db_session.add(ExtensionRecord(id="test-ext", version="0.1.0", api_version="0.1", state="enabled"))
    await db_session.commit()
    _, loaded, ctx = _build(tmp_path, permissions=[])
    seen: list[tuple[dict, dict]] = []

    class _Ext:
        async def on_settings_changed(self, hook_ctx, values):
            seen.append((values, await hook_ctx.settings.get()))
            await hook_ctx.settings.set({**values, "normalized": True})  # darf NICHT erneut ausloesen

    loaded.instance = _Ext()
    await ctx.settings.set({"docker_host_tag": "container"})
    assert seen == [({"docker_host_tag": "container"}, {"docker_host_tag": "container"})]
    assert await ctx.settings.get() == {"docker_host_tag": "container", "normalized": True}

    class _Broken:
        async def on_settings_changed(self, hook_ctx, values):
            raise RuntimeError("kaputt")

    loaded.instance = _Broken()
    await ctx.settings.set({"docker_host_tag": "x"})
    assert await ctx.settings.get() == {"docker_host_tag": "x"}


@pytest.mark.asyncio
async def test_parallel_settings_changes_each_get_their_hook(tmp_path, db_session):
    """Speichert B, während der Hook von A noch läuft, bekommt B danach seinen eigenen Hook mit den B-Werten."""
    import asyncio

    db_session.add(ExtensionRecord(id="test-ext", version="0.1.0", api_version="0.1", state="enabled"))
    await db_session.commit()
    _, loaded, ctx = _build(tmp_path, permissions=[])
    seen: list[dict] = []
    first_entered = asyncio.Event()
    release_first = asyncio.Event()

    class _Ext:
        async def on_settings_changed(self, hook_ctx, values):
            seen.append(values)
            if values == {"wert": "a"}:
                first_entered.set()
                await release_first.wait()

    loaded.instance = _Ext()
    first = asyncio.create_task(ctx.settings.set({"wert": "a"}))
    await asyncio.wait_for(first_entered.wait(), timeout=5)
    second = asyncio.create_task(ctx.settings.set({"wert": "b"}))
    await asyncio.sleep(0.05)
    release_first.set()
    await asyncio.wait_for(asyncio.gather(first, second), timeout=5)
    assert seen == [{"wert": "a"}, {"wert": "b"}]
    assert await ctx.settings.get() == {"wert": "b"}


@pytest.mark.asyncio
async def test_on_settings_changed_does_not_run_in_the_name_of_the_admin(tmp_path, db_session):
    import asyncio

    from nodvard_deck.core import known_actors

    db_session.add(ExtensionRecord(id="test-ext", version="0.1.0", api_version="0.1", state="enabled"))
    await db_session.commit()
    _, loaded, ctx = _build(tmp_path, permissions=[])
    seen: list[tuple[str, bool]] = []

    class _Ext:
        async def on_settings_changed(self, hook_ctx, values):
            seen.append(("hook", known_actors.is_known("user", "u-admin")))

            async def later():
                seen.append(("task", known_actors.is_known("user", "u-admin")))

            self.task = asyncio.create_task(later())

    loaded.instance = _Ext()
    with known_actors.known_while([("user", "u-admin")]):
        await ctx.settings.set({"docker_host_tag": "container"})
        assert known_actors.is_known("user", "u-admin")
    await loaded.instance.task
    assert seen == [("hook", False), ("task", False)]


def test_register_host_tool_replaces_same_id():
    from nodvard_sdk import HostToolSpec

    runtime = ExtensionRuntime()
    runtime.ui.register_host_tool("ext-a", HostToolSpec(id="c", title="Container", path="/m", tags=["docker"]))
    runtime.ui.register_host_tool("ext-a", HostToolSpec(id="c", title="Container", path="/m", tags=["podman"]))
    runtime.ui.register_host_tool("ext-a", HostToolSpec(id="other", title="Anderes", path="/o"))
    tools = runtime.ui.all_host_tools()
    assert [(e, t.id, t.tags) for e, t in tools] == [("ext-a", "c", ["podman"]), ("ext-a", "other", [])]
    runtime.ui.clear_extension("ext-a")
    assert runtime.ui.all_host_tools() == []


def test_register_host_requirement_replaces_same_id_and_clears_with_the_extension():
    from nodvard_sdk import HostRequirementSpec

    runtime = ExtensionRuntime()
    runtime.ui.register_host_requirement("ext-a", HostRequirementSpec(id="g", label="Docker", unix_group="docker", tags=["docker"]))
    runtime.ui.register_host_requirement("ext-a", HostRequirementSpec(id="g", label="Docker", unix_group="docker", tags=["podman"]))
    runtime.ui.register_host_requirement("ext-a", HostRequirementSpec(id="root", label="Root", needs_root=True))
    runtime.ui.register_host_requirement("ext-b", HostRequirementSpec(id="g", label="Anderes"))
    assert [(e, r.id, r.tags) for e, r in runtime.ui.all_host_requirements()] == [
        ("ext-a", "g", ["podman"]), ("ext-a", "root", []), ("ext-b", "g", []),
    ]
    # Deaktivieren raeumt nur die Meldungen DIESER Extension weg.
    runtime.ui.clear_extension("ext-a")
    assert [(e, r.label) for e, r in runtime.ui.all_host_requirements()] == [("ext-b", "Anderes")]
    runtime.ui.clear_extension("ext-b")
    assert runtime.ui.all_host_requirements() == []


def test_ui_handle_registers_host_requirement_under_its_own_extension(tmp_path):
    from nodvard_sdk import HostRequirementSpec

    runtime, _, ctx = _build(tmp_path)
    ctx.ui.register_host_requirement(HostRequirementSpec(id="root", label="Root", needs_root=True))
    assert [(e, r.id) for e, r in runtime.ui.all_host_requirements()] == [("test-ext", "root")]


@pytest.mark.asyncio
async def test_notify_handle_requires_permission_and_writes_row(tmp_path, db_session):
    _, _, ctx = _build(tmp_path, permissions=["notify.send"])
    await ctx.notify.send(Notification(title="Hallo", body="Welt"))

    from sqlalchemy import select

    rows = (await db_session.execute(select(NotificationRow))).scalars().all()
    assert len(rows) == 1
    assert rows[0].source_ext_id == "test-ext"


@pytest.mark.asyncio
async def test_scheduler_register_job_requires_permission_and_writes_row(tmp_path, db_session):
    async def _handler(**kwargs):
        return None

    class _Spec:
        id = "job-1-key"
        name = "job-1"
        schedule = "* * * * *"
        enabled = True
        params: dict = {}
        handler = staticmethod(_handler)

    _, _, ctx = _build(tmp_path, permissions=[])
    with pytest.raises(PermissionDenied):
        await ctx.scheduler.register_job(_Spec())

    _, _, ctx2 = _build(tmp_path, permissions=["schedule.register"])
    await ctx2.scheduler.register_job(_Spec())

    from sqlalchemy import select

    rows = (await db_session.execute(select(Job))).scalars().all()
    assert len(rows) == 1
    assert rows[0].name == "job-1"
    assert rows[0].ext_job_key == "job-1-key"

    # Erneutes register_job() (jedes Extension-Enable) dupliziert NICHT --
    # genau der frueher moegliche doppelte-Cron-Fehler (docs/00 D-08).
    await ctx2.scheduler.register_job(_Spec())
    rows_after_second_register = (await db_session.execute(select(Job))).scalars().all()
    assert len(rows_after_second_register) == 1


@pytest.mark.asyncio
async def test_actions_propose_creates_row_with_proposed_status(tmp_path, db_session):
    _, _, ctx = _build(tmp_path, permissions=["hosts.execute"])
    decision = await ctx.actions.propose(
        ActionRequest(
            action_type="shell.exec",
            proposed_by=Actor(type=ActorType.EXTENSION, id="test-ext"),
            reason="Testvorschlag",
        )
    )
    assert decision.status.value == "proposed"

    from sqlalchemy import select

    rows = (await db_session.execute(select(Action))).scalars().all()
    assert len(rows) == 1
    assert rows[0].status == "proposed"
    assert rows[0].reason == "Testvorschlag"


@pytest.mark.asyncio
async def test_actions_propose_checks_registered_spec_permissions(tmp_path, db_session):
    _, _, ctx = _build(tmp_path, permissions=[])
    ctx.actions.register(
        ActionSpec(action_type="custom.thing", label="Custom", permissions=["hosts.execute"])
    )
    with pytest.raises(PermissionDenied):
        await ctx.actions.propose(
            ActionRequest(
                action_type="custom.thing",
                proposed_by=Actor(type=ActorType.EXTENSION, id="test-ext"),
                reason="x",
            )
        )


@pytest.mark.asyncio
async def test_actions_propose_accepts_specs_that_are_not_host_bound(tmp_path, db_session):
    """host_bound=False sperrt nur die Server-Seite (POST /hosts/{id}/actions);
    die Extension selbst schlaegt solche Aktionen weiter vor -- samt Sperrliste ueber
    `command_field`."""
    _, _, ctx = _build(tmp_path, permissions=["hosts.execute"])
    ctx.actions.register(
        ActionSpec(action_type="custom.intern", label="Intern", host_bound=False,
                   permissions=["hosts.execute"], command_field="command")
    )
    proposed = await ctx.actions.propose(
        ActionRequest(action_type="custom.intern", payload={"command": "uptime"},
                      proposed_by=Actor(type=ActorType.EXTENSION, id="test-ext"), reason="x")
    )
    assert proposed.status.value == "proposed"
    denied = await ctx.actions.propose(
        ActionRequest(action_type="custom.intern", payload={"command": "rm -rf /"},
                      proposed_by=Actor(type=ActorType.EXTENSION, id="test-ext"), reason="x")
    )
    assert denied.status.value == "denied"



@pytest.mark.asyncio
async def test_actions_propose_passes_wait_s_to_the_gate(tmp_path, db_session, monkeypatch):
    """Extension-Routen begrenzen mit `wait_s` das Warten im Modus 'full';
    ohne Angabe wartet `propose()` wie bisher bis zum Ende (None)."""
    from nodvard_deck.core import gate as gate_service

    seen: list[float | None] = []
    real_propose = gate_service.propose

    async def _spy(session, **kwargs):
        seen.append(kwargs.get("wait_s"))
        return await real_propose(session, **kwargs)

    monkeypatch.setattr(gate_service, "propose", _spy)
    _, _, ctx = _build(tmp_path, permissions=["hosts.execute"])
    request = ActionRequest(
        action_type="shell.exec", proposed_by=Actor(type=ActorType.EXTENSION, id="test-ext"), reason="x",
    )
    await ctx.actions.propose(request)
    await ctx.actions.propose(request, wait_s=REQUEST_WAIT_S)
    assert seen == [None, REQUEST_WAIT_S]
    assert gate_service.WAIT_S == REQUEST_WAIT_S


@pytest.mark.parametrize("protocol_name,members,permission", [
    ("NotificationChannel", {"channel_id": "demo", "label": "Demo", "send": None, "test": None}, "notify.send"),
    ("ActionExecutor", {"action_types": frozenset({"demo.change"}), "execute": None, "dry_run": None}, "hosts.execute"),
    ("TerminalTarget", {"can_open": None, "open": None}, "hosts.execute"),
    ("ScopedTerminalTarget", {"scope": "demo", "can_open_in": None, "open_in": None}, "hosts.execute"),
    ("ConsoleTarget", {"console_available": None, "open_console": None}, "hosts.execute"),
    ("CommandRunner", {"run": None}, "hosts.execute"),
])
@pytest.mark.parametrize("allowed", [False, True])
def test_capabilities_provide_requires_permission(tmp_path, protocol_name, members, permission, allowed):
    from types import SimpleNamespace
    from unittest.mock import AsyncMock

    from nodvard_sdk import capabilities

    runtime, loaded, ctx = _build(tmp_path, permissions=[permission] if allowed else [])
    implementation = SimpleNamespace(**{
        name: AsyncMock() if value is None else value for name, value in members.items()
    })
    protocol = getattr(capabilities, protocol_name)
    assert isinstance(implementation, protocol)
    if allowed:
        ctx.capabilities.provide(implementation)
        assert runtime.capabilities.query(protocol) == [implementation]
    else:
        loaded.granted_permissions.append(permission)
        with pytest.raises(PermissionDenied) as denied:
            ctx.capabilities.provide(implementation)
        assert denied.value.permission == permission
        assert runtime.capabilities.query(protocol) == []


def test_capabilities_provide_checks_all_protocols_before_registering(tmp_path):
    from types import SimpleNamespace
    from unittest.mock import AsyncMock

    from nodvard_sdk import ActionExecutor, NotificationChannel

    runtime, _, ctx = _build(tmp_path, permissions=["hosts.execute"])
    implementation = SimpleNamespace(
        action_types=frozenset({"demo.change"}), execute=AsyncMock(), dry_run=AsyncMock(),
        channel_id="demo", label="Demo", send=AsyncMock(), test=AsyncMock(),
    )
    with pytest.raises(PermissionDenied):
        ctx.capabilities.provide(implementation)
    assert runtime.capabilities.query(ActionExecutor) == []
    assert runtime.capabilities.query(NotificationChannel) == []


@pytest.mark.parametrize("ext_id,permission", [("ntfy", "notify.send"), ("proxmox", "hosts.execute")])
def test_bundled_capability_providers_declare_the_required_permission(ext_id, permission):
    from pathlib import Path

    from nodvard_sdk import load_manifest

    manifest = load_manifest(Path(__file__).resolve().parents[2] / "extensions" / ext_id / "extension.toml")
    assert permission in manifest.permissions


def test_capabilities_provide_rejects_unknown_protocol(tmp_path):
    _, _, ctx = _build(tmp_path)
    with pytest.raises(Exception):
        ctx.capabilities.provide(object())


@pytest.mark.asyncio
async def test_capabilities_query_restricted_to_requires(tmp_path):
    """docs/02 §2: andere Extensions sind nur ueber deklarierte `requires` sichtbar."""
    from nodvard_sdk.capabilities import SearchProvider

    class _Search:
        async def search(self, query: str, *, limit: int = 20):
            return []

    runtime = ExtensionRuntime()
    _, _, provider_ctx = _build(tmp_path, ext_id="provider-ext", runtime=runtime)
    provider_ctx.capabilities.provide(_Search())

    _, _, consumer_without_requires = _build(tmp_path, ext_id="consumer-a", requires=[], runtime=runtime)
    assert await consumer_without_requires.capabilities.query(SearchProvider) == []

    _, _, consumer_with_requires = _build(
        tmp_path, ext_id="consumer-b", requires=["provider-ext"], runtime=runtime
    )
    found = await consumer_with_requires.capabilities.query(SearchProvider)
    assert len(found) == 1
    assert isinstance(found[0], _Search)


@pytest.mark.parametrize("action_type,provider_ref,payload,method,args", [
    ("node.reboot", "cluster/node/pve1", {}, "node_reboot", ("pve1",)),
    (
        "vm.snapshot_delete", "cluster/qemu/pve1/100", {"snapname": "fremder-snapshot"},
        "snapshot_delete", ("pve1", "qemu", "100", "fremder-snapshot"),
    ),
])
async def test_capabilities_query_hides_proxmox_executor_and_gate_still_executes(
    tmp_path, db_session, monkeypatch, action_type, provider_ref, payload, method, args,
):
    from pathlib import Path
    from types import SimpleNamespace
    from unittest.mock import AsyncMock

    from nodvard_sdk import GateOutcome
    from nodvard_sdk.capabilities import ActionExecutor
    from sqlalchemy import select

    from nodvard_deck.core import gate
    from nodvard_deck.ext import runtime as runtime_module
    from nodvard_deck.models import AuditEntry, Host

    monkeypatch.syspath_prepend(str(Path(__file__).resolve().parents[2] / "extensions/proxmox/src"))
    from nodvard_deck_ext_proxmox import capabilities

    runtime = ExtensionRuntime()
    monkeypatch.setattr(runtime_module, "_runtime", runtime)
    _, _, provider = _build(tmp_path, ext_id="proxmox", permissions=["hosts.read", "hosts.execute"], runtime=runtime)
    executor = capabilities.ProxmoxActionExecutor(provider)
    provider.capabilities.provide(executor)
    connector = SimpleNamespace(
        node_reboot=AsyncMock(), snapshot_delete=AsyncMock(return_value="UPID:test"),
        wait_for_task=AsyncMock(return_value={"status": "stopped", "exitstatus": "OK"}),
    )
    lookup = AsyncMock(return_value=connector)
    monkeypatch.setattr(capabilities, "_connector_for", lookup)
    host = Host(name="pve1", address="192.0.2.1", provider_ext_id="proxmox", provider_ref=provider_ref)
    db_session.add(host)
    await db_session.commit()
    _, _, consumer = _build(tmp_path, requires=["proxmox"], permissions=["hosts.execute"], runtime=runtime)
    request = ActionRequest(
        action_type=action_type, host_ref=host.id, payload=payload,
        proposed_by=Actor.extension("fremdes-modul"), reason="Aktion prüfen",
    )

    found = await consumer.capabilities.query(ActionExecutor)
    for candidate in found:
        await candidate.execute(request)
    assert found == []
    lookup.assert_not_awaited()
    connector.node_reboot.assert_not_awaited()
    connector.snapshot_delete.assert_not_awaited()
    assert await gate.find_executor(action_type) is executor

    decision = await consumer.actions.propose(request.model_copy(update={"proposed_by": Actor.extension("test-ext")}))
    assert decision.outcome == GateOutcome.REQUIRE_CONFIRMATION
    lookup.assert_not_awaited()
    action, moved = await gate.approve(db_session, decision.action_id, user_id="test-user")
    assert moved and action.status == "succeeded"
    lookup.assert_awaited_once_with(provider, "cluster")
    getattr(connector, method).assert_awaited_once_with(*args)
    entries = (await db_session.execute(select(AuditEntry).where(AuditEntry.target_id == action.id))).scalars().all()
    assert {entry.action for entry in entries} == {"action.proposed", "action.approved", "action.executed"}


async def test_capabilities_query_hides_pihole_executor_and_gate_still_executes(tmp_path, db_session, monkeypatch):
    from pathlib import Path
    from types import SimpleNamespace
    from unittest.mock import AsyncMock

    from nodvard_sdk import GateOutcome
    from nodvard_sdk.capabilities import ActionExecutor
    from sqlalchemy import select

    from nodvard_deck.core import gate
    from nodvard_deck.ext import runtime as runtime_module
    from nodvard_deck.models import AuditEntry

    monkeypatch.syspath_prepend(str(Path(__file__).resolve().parents[2] / "extensions/pihole/src"))
    from nodvard_deck_ext_pihole.actions import PIHOLE_PAUSE, PiholeActionExecutor

    runtime = ExtensionRuntime()
    monkeypatch.setattr(runtime_module, "_runtime", runtime)
    client = SimpleNamespace(set_blocking=AsyncMock(return_value={"enabled": False, "timer_s": 300}))
    service = SimpleNamespace(client=AsyncMock(return_value=client))
    executor = PiholeActionExecutor(service)
    _, _, provider = _build(tmp_path, ext_id="pihole", permissions=["hosts.execute"], runtime=runtime)
    provider.capabilities.provide(executor)
    _, _, consumer = _build(tmp_path, requires=["pihole"], permissions=["hosts.execute"], runtime=runtime)
    request = ActionRequest(
        action_type=PIHOLE_PAUSE, payload={"minutes": 5},
        proposed_by=Actor.extension("fremdes-modul"), reason="Pi-hole-Pause prüfen",
    )

    found = await consumer.capabilities.query(ActionExecutor)
    for candidate in found:
        await candidate.execute(request)
    assert found == []
    service.client.assert_not_awaited()
    client.set_blocking.assert_not_awaited()
    assert await gate.find_executor(PIHOLE_PAUSE) is executor

    decision = await consumer.actions.propose(request.model_copy(update={"proposed_by": Actor.extension("test-ext")}))
    assert decision.outcome == GateOutcome.REQUIRE_CONFIRMATION
    client.set_blocking.assert_not_awaited()
    action, moved = await gate.approve(db_session, decision.action_id, user_id="test-user")
    assert moved and action.status == "succeeded"
    client.set_blocking.assert_awaited_once_with(False, timer_s=300)
    entries = (await db_session.execute(select(AuditEntry).where(AuditEntry.target_id == action.id))).scalars().all()
    assert {entry.action for entry in entries} == {"action.proposed", "action.approved", "action.executed"}


@pytest.mark.parametrize("allowed", [False, True])
async def test_channel_query_checks_consumer_permission(tmp_path, allowed):
    from types import SimpleNamespace
    from unittest.mock import AsyncMock

    from nodvard_sdk import NotificationChannel, SearchProvider

    runtime, _, provider = _build(tmp_path, ext_id="provider-ext", permissions=["notify.send"])
    channel = SimpleNamespace(channel_id="push", label="Push", send=AsyncMock(), test=AsyncMock(), search=AsyncMock())
    provider.capabilities.provide(channel)
    _, _, consumer = _build(
        tmp_path, requires=["provider-ext"], permissions=["notify.send"] if allowed else [], runtime=runtime,
    )
    for protocol in (NotificationChannel, SearchProvider):
        assert runtime.capabilities.query(protocol) == [channel]
        assert await consumer.capabilities.query(protocol) == ([channel] if allowed else [])


@pytest.mark.parametrize("protocol_name,members", [
    ("CommandRunner", ("run",)),
    ("TerminalTarget", ("can_open", "open")),
    ("ScopedTerminalTarget", ("can_open_in", "open_in")),
    ("ConsoleTarget", ("console_available", "open_console")),
])
@pytest.mark.parametrize("requires", [["provider-ext"], ["old-ext>=0.1"]])
async def test_capabilities_query_hides_core_execution_protocols(tmp_path, protocol_name, members, requires):
    from types import SimpleNamespace
    from unittest.mock import AsyncMock

    from nodvard_sdk import capabilities

    runtime = ExtensionRuntime()
    runtime.legacy_owner = {"old-ext": "provider-ext"}
    _, _, provider = _build(tmp_path, ext_id="provider-ext", permissions=["hosts.execute"], runtime=runtime)
    implementation = SimpleNamespace(scope="container", **{name: AsyncMock() for name in members})
    provider.capabilities.provide(implementation)
    _, _, consumer = _build(tmp_path, requires=requires, permissions=["hosts.execute"], runtime=runtime)
    protocol = getattr(capabilities, protocol_name)

    assert runtime.capabilities.query(protocol) == [implementation]
    assert await consumer.capabilities.query(protocol) == []
    for name in members:
        getattr(implementation, name).assert_not_awaited()


@pytest.mark.parametrize("protocol_name", ["SearchProvider", "ServiceCatalog"])
async def test_capabilities_query_hides_executors_registered_for_another_protocol(tmp_path, protocol_name):
    from types import SimpleNamespace
    from unittest.mock import AsyncMock

    from nodvard_sdk import ActionResult, capabilities

    runtime = ExtensionRuntime()
    _, _, provider = _build(tmp_path, ext_id="provider-ext", permissions=["hosts.execute"], runtime=runtime)
    implementation = SimpleNamespace(
        action_types=frozenset({"test.change"}), execute=AsyncMock(return_value=ActionResult(success=True)),
        dry_run=AsyncMock(return_value=None), search=AsyncMock(return_value=[]), list_services=AsyncMock(return_value=[]),
    )
    provider.capabilities.provide(implementation)
    _, _, consumer = _build(tmp_path, requires=["provider-ext"], runtime=runtime)
    protocol = getattr(capabilities, protocol_name)

    assert runtime.capabilities.query(protocol) == [implementation]
    assert await consumer.capabilities.query(protocol) == []
    implementation.execute.assert_not_awaited()


@pytest.mark.asyncio
async def test_capabilities_requires_with_an_old_id_sees_the_renamed_extension(tmp_path):
    """Eine dritte Erweiterung nennt in `requires` noch die alte Kennung: sie sieht die Faehigkeit der
    umbenannten Erweiterung (aufgeloest beim Abfragen, nicht beim Laden)."""
    from nodvard_sdk.capabilities import SearchProvider

    class _Search:
        async def search(self, query: str, *, limit: int = 20):
            return []

    runtime = ExtensionRuntime()
    _, _, consumer = _build(tmp_path, ext_id="consumer", requires=["old-ext"], runtime=runtime)
    _, _, provider = _build(tmp_path, ext_id="renamed-ext", legacy_ids=["old-ext"], runtime=runtime)
    provider.capabilities.provide(_Search())
    assert await consumer.capabilities.query(SearchProvider) == [], "ohne Zuordnung keine fremde Faehigkeit"

    runtime.legacy_owner = {"old-ext": "renamed-ext"}
    found = await consumer.capabilities.query(SearchProvider)
    assert len(found) == 1 and isinstance(found[0], _Search)


def test_http_handle_blocks_ip_outside_granted_cidr(tmp_path):
    _, _, ctx = _build(tmp_path, permissions=["net.outbound:192.168.1.0/24"])
    with pytest.raises(PermissionDenied):
        ctx.http._require_target_allowed("http://10.0.0.5/status")
    ctx.http._require_target_allowed("http://192.168.1.42/status")  # darf nicht werfen


@pytest.mark.parametrize("url", [
    "http://nas.lan/status", "https://example.com/", "ws://router.fritz.box/x",
    # Schreibweisen, die der Resolver als Adresse im Bereich lesen kann, `ipaddress` aber nicht.
    "http://167772161/", "http://10.0.0.1./", "http://0x0a000001/",
    "http:///x", "/relative",
])
def test_with_only_ranges_a_name_or_no_host_needs_the_free_permission(tmp_path, url):
    _, _, limited = _build(tmp_path, permissions=["net.outbound:10.0.0.0/8"])
    with pytest.raises(PermissionDenied):
        limited.http._require_target_allowed(url)
    limited.http._require_target_allowed("http://10.0.0.1/")
    _, _, both = _build(tmp_path, ext_id="other-ext", permissions=["net.outbound", "net.outbound:10.0.0.0/8"])
    both.http._require_target_allowed(url)


def test_name_with_only_a_range_says_which_range_and_host(tmp_path):
    _, _, ctx = _build(tmp_path, permissions=["net.outbound:10.0.0.0/8"])
    with pytest.raises(OutboundNameDenied) as denied:
        ctx.http._require_target_allowed("https://nas.lan:5001/status")
    assert isinstance(denied.value, PermissionDenied) and denied.value.permission == "net.outbound"
    assert str(denied.value) == (
        "Für 'nas.lan' braucht die Erweiterung 'test-ext' das freie Recht net.outbound: Mit net.outbound:10.0.0.0/8 "
        "geht nur eine IP-Adresse aus diesem Bereich."
    )
    assert "Manifest" not in str(denied.value)


def test_name_with_several_ranges_lists_each_once(tmp_path):
    permissions = ["net.outbound:10.0.0.0/8", "net.outbound:172.16.0.0/12", "net.outbound:10.0.0.0/8"]
    _, _, ctx = _build(tmp_path, permissions=permissions)
    with pytest.raises(OutboundNameDenied) as denied:
        ctx.http._require_target_allowed("http://nas.lan/")
    assert denied.value.ranges == ("10.0.0.0/8", "172.16.0.0/12")
    assert "Mit net.outbound:10.0.0.0/8, net.outbound:172.16.0.0/12 geht nur eine IP-Adresse aus diesen Bereichen." in (
        str(denied.value)
    )


def test_no_host_says_so_and_keeps_the_url_out(tmp_path):
    _, _, ctx = _build(tmp_path, permissions=["net.outbound:10.0.0.0/8"])
    with pytest.raises(OutboundNameDenied) as denied:
        ctx.http._require_target_allowed("http:///geheim?token=abc")
    assert str(denied.value) == (
        "Die Erweiterung 'test-ext' hat eine Adresse ohne Rechner aufgerufen; mit net.outbound:10.0.0.0/8 geht nur "
        "eine IP-Adresse aus diesem Bereich."
    )


@pytest.mark.parametrize("host", ["a\x1bxrot.lan", "\u202eevil.lan", "a" * 254])
def test_an_unprintable_or_overlong_name_stays_out_of_the_message(tmp_path, host):
    _, _, ctx = _build(tmp_path, permissions=["net.outbound:10.0.0.0/8"])
    with pytest.raises(OutboundNameDenied) as denied:
        ctx.http._require_target_allowed(f"http://{host}/")
    assert str(denied.value).startswith("Für diese Adresse braucht die Erweiterung 'test-ext' das freie Recht")
    assert host not in str(denied.value)


@pytest.mark.parametrize("permission", ["net.outbound:", "net.outbound:panel.example"])
def test_outbound_entry_without_a_network_grants_nothing(tmp_path, permission):
    _, loaded, ctx = _build(tmp_path, permissions=[permission])
    assert loaded.manifest.permissions == [] and loaded.manifest.ignored_permissions == [permission]
    with pytest.raises(PermissionDenied):
        ctx.http._require_target_allowed("http://192.0.2.7/")


def test_ip_outside_the_range_keeps_the_plain_permission_error(tmp_path):
    _, _, ctx = _build(tmp_path, permissions=["net.outbound:10.0.0.0/8"])
    with pytest.raises(PermissionDenied) as denied:
        ctx.http._require_target_allowed("http://192.0.2.7/")
    assert type(denied.value) is PermissionDenied


def test_outbound_name_denied_survives_copy_and_pickle():
    import copy
    import pickle

    original = OutboundNameDenied("test-ext", ("10.0.0.0/8",), "nas.lan")
    for clone in (copy.copy(original), pickle.loads(pickle.dumps(original))):
        assert type(clone) is OutboundNameDenied
        assert str(clone) == str(original) and clone.permission == "net.outbound" and clone.host == "nas.lan"


def test_http_handle_requires_any_net_outbound_permission():
    from nodvard_deck.ext.context import HttpHandle

    checker = _PermissionChecker("ext-1", [])
    handle = HttpHandle(checker, [])
    with pytest.raises(PermissionDenied):
        handle._require_target_allowed("http://example.com/")


def test_http_handle_stream_checks_permission_before_connecting():
    """`ctx.http.stream()` ist neu (fehlte bisher komplett -- `AIProvider.stream()`
    musste deshalb das VOLLSTAENDIGE Ergebnis als einen Chunk
    liefern). Wie jede andere `HttpHandle`-Methode muss
    die Permission-Pruefung VOR jedem Verbindungsversuch feuern."""
    from nodvard_deck.ext.context import HttpHandle

    checker = _PermissionChecker("ext-1", [])
    handle = HttpHandle(checker, [])
    with pytest.raises(PermissionDenied):
        handle.stream("GET", "http://example.com/")


def test_http_handle_insecure_tls_requires_dedicated_permission():
    """`net.outbound` allein reicht NICHT fuer
    `insecure_tls=True` -- das waere sonst ein stiller Freifahrtschein, TLS-Pruefung
    fuer jedes Ziel abzuschalten, das `net.outbound` ohnehin schon erlaubt."""
    from nodvard_deck.ext.context import HttpHandle

    handle = HttpHandle(_PermissionChecker("ext-1", ["net.outbound"]), ["net.outbound"])
    with pytest.raises(PermissionDenied):
        handle._client_for(insecure_tls=True)


def test_http_handle_insecure_tls_uses_a_separate_cached_client():
    """Mit der eigenen Berechtigung: ein ZWEITER, von `_client` unabhaengiger Client
    (sonst wuerde `verify=False` auch fuer sichere Aufrufe gelten -- der Normalfall
    ohne `insecure_tls` darf davon nicht beruehrt sein), aber lazy und wiederverwendet
    (kein neuer Client pro Aufruf)."""
    from nodvard_deck.ext.context import HttpHandle

    handle = HttpHandle(
        _PermissionChecker("ext-1", ["net.outbound", "net.outbound.insecure_tls"]),
        ["net.outbound", "net.outbound.insecure_tls"],
    )
    secure = handle._client_for(insecure_tls=False)
    insecure_first = handle._client_for(insecure_tls=True)
    insecure_second = handle._client_for(insecure_tls=True)

    assert secure is handle._client
    assert insecure_first is not secure
    assert insecure_first is insecure_second  # gecacht, nicht bei jedem Aufruf neu gebaut


@pytest.mark.asyncio
async def test_http_handle_get_with_insecure_tls_dispatches_through_the_insecure_client():
    """End-zu-Ende innerhalb von `get()` selbst (nicht nur `_client_for()` direkt) --
    beweist, dass `insecure_tls=True` tatsaechlich ankommt, statt nur theoretisch
    verdrahtet zu sein."""
    import httpx
    from nodvard_deck.ext.context import HttpHandle

    async def app(scope, receive, send):
        await send({"type": "http.response.start", "status": 200, "headers": []})
        await send({"type": "http.response.body", "body": b"ok"})

    handle = HttpHandle(
        _PermissionChecker("ext-1", ["net.outbound", "net.outbound.insecure_tls"]),
        ["net.outbound", "net.outbound.insecure_tls"],
    )
    fake_transport = httpx.ASGITransport(app=app)
    handle._insecure_client = httpx.AsyncClient(transport=fake_transport, base_url="http://test")

    response = await handle.get("http://test/status", insecure_tls=True)
    assert response.status_code == 200
    assert response.content == b"ok"


@pytest.mark.asyncio
async def test_http_handle_stream_yields_an_async_iterable_response():
    """`stream()` muss die `httpx.AsyncClient.stream()`-Vertragsform (`async with ...
    as response: async for chunk in response.aiter_bytes()`) unveraendert
    durchreichen -- NICHT `request()`/`get()` aufrufen, die den gesamten Body vor der
    Rueckgabe lesen. `httpx.ASGITransport` fasst den Body serverseitig zu einer
    Antwort zusammen (kein echter Socket, kein TCP-Chunking beobachtbar) -- dieser
    Test beweist deshalb die korrekte API-Form und den korrekten Inhalt, nicht die
    Chunk-Granularitaet ueber ein echtes Netzwerk (das uebernimmt httpx selbst)."""
    import httpx
    from nodvard_deck.ext.context import HttpHandle

    async def app(scope, receive, send):
        await send({"type": "http.response.start", "status": 200, "headers": []})
        for chunk in (b"erster-", b"zweiter-", b"dritter"):
            await send({"type": "http.response.body", "body": chunk, "more_body": True})
        await send({"type": "http.response.body", "body": b"", "more_body": False})

    handle = HttpHandle(_PermissionChecker("ext-1", ["net.outbound"]), ["net.outbound"])
    handle._client = httpx.AsyncClient(transport=httpx.ASGITransport(app=app), base_url="http://test")

    received: list[bytes] = []
    async with handle.stream("GET", "http://test/stream") as response:
        assert response.status_code == 200
        async for chunk in response.aiter_bytes():
            if chunk:
                received.append(chunk)

    assert b"".join(received) == b"erster-zweiter-dritter"


# inventory-Extension (docs/02-EXTENSION-API.md §7 "eigener
# Alembic-Branch"): `ext.tables.validate_table_prefix()` existierte lange nur
# synthetisch getestet, nie von echtem Code aufgerufen (`ext/tables.py`s eigener
# Docstring: "ohne eine Extension mit eigenem Schema waere das spekulativ gegen
# nichts Echtes"). `DbHandle.declare_tables()` ist der erste echte Aufrufer.


@pytest.mark.parametrize("table", ["ext_demo_tools_items", "ext_old_tools_items"])
def test_table_declaration_rejects_longer_foreign_prefix(tmp_path, table):
    from nodvard_deck.ext.tables import TablePrefixViolation
    from sqlalchemy import Column, Integer, MetaData, Table

    runtime = ExtensionRuntime()
    runtime.table_prefixes = {"ext_demo_tools_", "ext_old_tools_"}
    _, _, ctx = _build(tmp_path, ext_id="demo", legacy_ids=["old"], runtime=runtime)
    metadata = MetaData()
    Table(table, metadata, Column("id", Integer, primary_key=True))

    with pytest.raises(TablePrefixViolation, match=table):
        ctx.db.declare_tables(metadata)


def test_db_handle_declare_tables_accepts_a_correctly_prefixed_metadata():
    from sqlalchemy import Column, Integer, MetaData, String, Table

    from nodvard_deck.ext.context import DbHandle

    metadata = MetaData()
    Table("ext_inventory_items", metadata, Column("id", String(36), primary_key=True), Column("qty", Integer()))

    handle = DbHandle("inventory", "ext_inventory_")
    handle.declare_tables(metadata)  # wirft nicht


def test_db_handle_declare_tables_rejects_a_wrongly_prefixed_table():
    from sqlalchemy import Column, MetaData, String, Table

    from nodvard_deck.ext.context import DbHandle
    from nodvard_deck.ext.tables import TablePrefixViolation

    metadata = MetaData()
    Table("items", metadata, Column("id", String(36), primary_key=True))  # kein "ext_inventory_"-Praefix

    handle = DbHandle("inventory", "ext_inventory_")
    with pytest.raises(TablePrefixViolation, match="items"):
        handle.declare_tables(metadata)


def test_db_handle_declare_tables_accepts_old_and_new_prefix_after_a_rename():
    """Nach einer Umbenennung behalten die alten Tabellen ihren Namen; neue bekommen den neuen
    Praefix. Fremde Tabellen bleiben verboten."""
    from sqlalchemy import Column, MetaData, String, Table

    from nodvard_deck.ext.context import DbHandle
    from nodvard_deck.ext.tables import TablePrefixViolation

    metadata = MetaData()
    Table("ext_old_ext_items", metadata, Column("id", String(36), primary_key=True))
    Table("ext_renamed_ext_more", metadata, Column("id", String(36), primary_key=True))
    handle = DbHandle("renamed-ext", ("ext_renamed_ext_", "ext_old_ext_"))
    handle.declare_tables(metadata)  # wirft nicht

    Table("ext_inventory_items", metadata, Column("id", String(36), primary_key=True))
    with pytest.raises(TablePrefixViolation, match="'ext_renamed_ext_' oder 'ext_old_ext_'"):
        handle.declare_tables(metadata)


def test_table_prefix_message_with_one_prefix_stays_as_before():
    from nodvard_deck.ext.tables import TablePrefixViolation, validate_table_prefix

    expected = (
        "Extension 'inventory': Tabellen ['items'] verletzen den Pflicht-Präfix 'ext_inventory_' "
        "(docs/02-EXTENSION-API.md §7)."
    )
    for prefix in ("ext_inventory_", ("ext_inventory_",)):
        with pytest.raises(TablePrefixViolation) as exc:
            validate_table_prefix("inventory", ["items"], expected_prefix=prefix)
        assert str(exc.value) == expected


def test_runtime_without_renames_returns_every_id_unchanged():
    """Ohne `legacy_ids` (und vor dem ersten Scan) ist die Speicher-Kennung die Kennung selbst."""
    from nodvard_deck.ext.runtime import ExtensionRuntime

    runtime = ExtensionRuntime()
    assert runtime.canonical("inventory") == "inventory"
    assert runtime.store_id("inventory") == "inventory"
    assert runtime.is_stale_twin("inventory") is False
    runtime.store_ids = {"inventory": "inventory"}
    assert runtime.store_id("inventory") == "inventory"


def test_runtime_resolves_old_ids_and_spots_stale_twins():
    from nodvard_deck.ext.runtime import ExtensionRuntime

    runtime = ExtensionRuntime()
    runtime.legacy_owner = {"old-ext": "renamed-ext"}
    runtime.store_ids = {"renamed-ext": "old-ext"}
    assert runtime.canonical("old-ext") == "renamed-ext"
    assert runtime.store_id("renamed-ext") == runtime.store_id("old-ext") == "old-ext"
    assert runtime.is_stale_twin("old-ext") is False  # das ist die genutzte Zeile

    # Neuinstallation mit eigener Zeile: die Zeile der alten Kennung ist ein verwaister Zwilling.
    runtime.store_ids = {"renamed-ext": "renamed-ext"}
    assert runtime.store_id("old-ext") == "renamed-ext"
    assert runtime.is_stale_twin("old-ext") is True
    assert runtime.is_stale_twin("renamed-ext") is False


def test_loaded_extension_store_id_defaults_to_the_id():
    from nodvard_sdk import ExtensionManifest

    from nodvard_deck.ext.runtime import LoadedExtension

    manifest = ExtensionManifest(id="sample-ext", name="x", version="0.1.0", api_version="0.1", entrypoint="m:E")
    assert LoadedExtension(manifest=manifest, instance=None, ctx=None, granted_permissions=[]).store_id == "sample-ext"
    assert (
        LoadedExtension(manifest=manifest, instance=None, ctx=None, granted_permissions=[], store_id="old").store_id
        == "old"
    )


def test_http_handle_websocket_checks_target_permission_before_connecting():
    """Konsole: `ctx.http.websocket()` ist ein neuer Ausgang nach draussen --
    dieselbe Zielpruefung wie `get()`/`stream()`, und zwar beim AUFRUF, bevor
    irgendeine Verbindung entsteht."""
    from nodvard_deck.ext.context import HttpHandle

    handle = HttpHandle(_PermissionChecker("ext-1", []), [])
    with pytest.raises(PermissionDenied):
        handle.websocket("ws://example.com/socket")

    limited = HttpHandle(
        _PermissionChecker("ext-1", ["net.outbound:192.168.1.0/24"]), ["net.outbound:192.168.1.0/24"]
    )
    with pytest.raises(PermissionDenied):
        limited.websocket("wss://10.0.0.5:8006/socket")


def test_http_handle_websocket_insecure_tls_requires_dedicated_permission():
    from nodvard_deck.ext.context import HttpHandle

    handle = HttpHandle(_PermissionChecker("ext-1", ["net.outbound"]), ["net.outbound"])
    with pytest.raises(PermissionDenied):
        handle.websocket("wss://192.168.1.23:8006/socket", insecure_tls=True)


@pytest.mark.asyncio
async def test_http_handle_websocket_connects_with_headers_and_subprotocol():
    """Echte Verbindung gegen einen echten lokalen WebSocket-Server: Header und
    Subprotokoll kommen an, Binaerdaten gehen hin und zurueck."""
    import websockets
    from nodvard_deck.ext.context import HttpHandle

    seen: dict = {}

    async def handler(conn):  # noqa: ANN001, ANN202
        seen["auth"] = conn.request.headers.get("Authorization")
        seen["subprotocol"] = conn.subprotocol
        data = await conn.recv()
        await conn.send(b"echo:" + data)

    async with websockets.serve(handler, "127.0.0.1", 0, subprotocols=["binary"]) as server:
        port = server.sockets[0].getsockname()[1]
        handle = HttpHandle(_PermissionChecker("ext-1", ["net.outbound"]), ["net.outbound"])
        async with handle.websocket(
            f"ws://127.0.0.1:{port}/x", headers={"Authorization": "Token abc"}, subprotocols=["binary"]
        ) as ws:
            await ws.send(b"\x00\x01")
            assert await ws.recv() == b"echo:\x00\x01"

    assert seen == {"auth": "Token abc", "subprotocol": "binary"}


def _clear_proxy_environment(monkeypatch) -> None:
    """Entfernt jede `*_proxy`-Variable (egal ob gross oder klein), auch `NO_PROXY`: Auf Rechnern mit
    Proxy steht dort oft `localhost,127.0.0.1`, dann wuerde der lokale Test-Server nie ueber den Proxy laufen."""
    import os

    for name in list(os.environ):
        if name.lower().endswith("_proxy"):
            monkeypatch.delenv(name, raising=False)


@pytest.mark.asyncio
@pytest.mark.parametrize(
    ("scheme", "variable"),
    [
        ("ws", "HTTP_PROXY"),
        ("ws", "HTTPS_PROXY"),
        ("ws", "WS_PROXY"),
        ("wss", "HTTPS_PROXY"),
        ("wss", "WSS_PROXY"),
        # Ohne python-socks scheitert ein SOCKS-Proxy schon vor dem Verbindungsaufbau, mit python-socks ginge die
        # Verbindung an den Zaehl-Server: in beiden Faellen bekaeme das Ziel nichts.
        ("ws", "SOCKS_PROXY"),
        ("wss", "SOCKS_PROXY"),
        # `ALL_PROXY` liest websockets 15 bis 17 nicht; der Fall haelt nur fest, dass es auch so bleibt,
        # falls eine kuenftige Version die Variable beachtet.
        ("ws", "ALL_PROXY"),
        ("wss", "ALL_PROXY"),
    ],
)
async def test_http_handle_websocket_never_uses_a_proxy_from_the_environment(scheme, variable, monkeypatch):
    """Die Zielpruefung (`net.outbound`) kennt keinen Proxy. `connect()` aus websockets nutzt ab Version 15
    von sich aus die Proxys aus der Umgebung -- ohne `proxy=None` ginge die Konsole (mit Zugangs-Header und
    Ticket) an diesen Proxy. Hier ist der \"Proxy\" ein lokaler Server, der Verbindungen nur zaehlt: bei ihm darf
    nichts ankommen, das Ziel muss direkt angesprochen werden."""
    from nodvard_deck.ext.context import HttpHandle

    _clear_proxy_environment(monkeypatch)
    proxy, proxy_port, proxy_hits = await _counting_server("127.0.0.1")
    target, target_port, target_hits = await _counting_server("127.0.0.1")
    monkeypatch.setenv(variable, f"http://127.0.0.1:{proxy_port}")
    try:
        handle = HttpHandle(_PermissionChecker("ext-1", ["net.outbound"]), ["net.outbound"])
        try:
            # Das Ziel schliesst sofort: Der Verbindungsaufbau scheitert, darum geht es hier nicht.
            async with handle.websocket(f"{scheme}://127.0.0.1:{target_port}/x"):
                pass
        except Exception:  # noqa: BLE001, S110 - nur die Zaehler unten zaehlen
            pass
    finally:
        proxy.close()
        target.close()
    assert proxy_hits == [], "die Verbindung ging an den Proxy aus der Umgebung"
    assert target_hits == [1], "das Ziel wurde nicht direkt angesprochen"


@pytest.mark.asyncio
async def test_http_handle_websocket_connects_directly_although_proxies_are_set(monkeypatch):
    """Vollstaendiger Weg: mit gesetzten Proxy-Variablen kommt die Verbindung zu einem echten WebSocket-Server
    zustande (Daten gehen hin und zurueck), und beim \"Proxy\" kommt nichts an."""
    import websockets
    from nodvard_deck.ext.context import HttpHandle

    async def echo(conn):
        await conn.send(b"echo:" + await conn.recv())

    _clear_proxy_environment(monkeypatch)
    proxy, proxy_port, proxy_hits = await _counting_server("127.0.0.1")
    for variable in ("HTTP_PROXY", "HTTPS_PROXY", "ALL_PROXY"):
        monkeypatch.setenv(variable, f"http://127.0.0.1:{proxy_port}")
    try:
        async with websockets.serve(echo, "127.0.0.1", 0) as server:
            port = server.sockets[0].getsockname()[1]
            handle = HttpHandle(_PermissionChecker("ext-1", ["net.outbound"]), ["net.outbound"])
            async with handle.websocket(f"ws://127.0.0.1:{port}/x") as ws:
                await ws.send(b"hi")
                assert await ws.recv() == b"echo:hi"
    finally:
        proxy.close()
    assert proxy_hits == []


async def _redirecting_server(status: int, location: str | None, connections: list[int] | None = None):
    """Kleiner HTTP-Server, der jeden Handshake mit einer 3xx-Antwort beantwortet. `{port}` in
    `location` wird durch den eigenen Port ersetzt; `connections` zaehlt jede angenommene Verbindung."""
    import asyncio

    port = 0

    async def handle(reader, writer):
        if connections is not None:
            connections.append(1)
        try:
            await reader.readuntil(b"\r\n\r\n")
        except (asyncio.IncompleteReadError, asyncio.LimitOverrunError, ConnectionError):
            writer.close()
            return
        lines = [f"HTTP/1.1 {status} Umleitung", "Content-Length: 0", "Connection: close"]
        if location is not None:
            lines.append(f"Location: {location.replace('{port}', str(port))}")
        writer.write(("\r\n".join(lines) + "\r\n\r\n").encode())
        await writer.drain()
        writer.close()

    server = await asyncio.start_server(handle, "127.0.0.1", 0)
    port = server.sockets[0].getsockname()[1]
    return server, port


async def _counting_server(host: str):
    """Nimmt Verbindungen an und zaehlt sie -- jede einzelne waere ein Zugriff auf das Umleitungsziel."""
    import asyncio

    connections: list[int] = []

    async def handle(reader, writer):
        connections.append(1)
        writer.close()

    try:
        server = await asyncio.start_server(handle, host, 0)
    except OSError:
        pytest.skip(f"{host} laesst sich auf diesem Rechner nicht belegen")
    return server, server.sockets[0].getsockname()[1], connections


@pytest.mark.asyncio
@pytest.mark.parametrize("status", [301, 302, 303, 307, 308])
async def test_http_handle_websocket_does_not_follow_redirects(status):
    """Die Zielpruefung (`net.outbound:<cidr>`) gilt nur fuer die Start-Adresse. Folgte der Aufbau einer
    Weiterleitung, koennte ein Server die Verbindung auf eine Adresse lenken, die die Erweiterung gar
    nicht erreichen darf (hier: 127.0.0.2 ausserhalb von 127.0.0.1/32). Es darf keine Verbindung zum
    Weiterleitungsziel entstehen, und der Aufrufer bekommt einen deutschen Fehler."""
    from nodvard_deck.ext.context import HttpHandle

    target, target_port, hits = await _counting_server("127.0.0.2")
    redirector, port = await _redirecting_server(status, f"ws://127.0.0.2:{target_port}/ziel")
    try:
        allowed = ["net.outbound:127.0.0.1/32"]
        handle = HttpHandle(_PermissionChecker("ext-1", allowed), allowed)
        error: Exception | None = None
        try:
            async with handle.websocket(f"ws://127.0.0.1:{port}/x"):
                pass
        except Exception as exc:  # noqa: BLE001 - geprueft wird gleich unten
            error = exc
        assert hits == [], "die Weiterleitung wurde verfolgt"
        assert isinstance(error, ConnectionError), repr(error)
        assert "umgeleitet" in str(error)
        # Der Text ist ein fertiger deutscher Satz (wie bei SshError) und nennt den Statuscode.
        assert getattr(error, "readable", False) is True
        assert str(status) in str(error)
    finally:
        redirector.close()
        target.close()


@pytest.mark.asyncio
@pytest.mark.parametrize(
    "location",
    [
        "/nirgendwo",  # relativ, gleicher Server
        "nirgendwo",  # relativ ohne Schraegstrich
        "?nirgendwo=1",  # nur eine andere Abfrage
        "ws://127.0.0.1:{port}/x",  # genau dieselbe Adresse
        "//127.0.0.1:{port}/nirgendwo",  # ohne Schema
        "wss://127.0.0.1:{port}/nirgendwo",  # anderes Schema (ws -> wss)
        "http://127.0.0.1:{port}/nirgendwo",  # anderes Schema (ws -> http)
    ],
)
async def test_http_handle_websocket_refuses_every_kind_of_location(location):
    """Auch eine relative Weiterleitung oder eine auf dieselbe Adresse wird nicht verfolgt: beim Server
    kommt genau eine Verbindung an. Der Text nennt weder das Ziel aus `Location` (kommt vom Server)
    noch das Ticket aus der Adresse oder den Zugangs-Header."""
    from nodvard_deck.ext.context import HttpHandle

    connections: list[int] = []
    redirector, port = await _redirecting_server(302, location, connections)
    try:
        handle = HttpHandle(_PermissionChecker("ext-1", ["net.outbound"]), ["net.outbound"])
        with pytest.raises(ConnectionError, match="umgeleitet") as caught:
            async with handle.websocket(
                f"ws://127.0.0.1:{port}/x?vncticket=geheim-ticket", headers={"Authorization": "Token geheim-token"}
            ):
                pytest.fail("Verbindung darf nicht zustande kommen")
    finally:
        redirector.close()
    assert connections == [1], "die Weiterleitung wurde verfolgt"
    text = str(caught.value)
    assert "geheim" not in text
    assert "nirgendwo" not in text and str(port) not in text


@pytest.mark.asyncio
async def test_http_handle_websocket_redirect_without_location_is_also_refused():
    """Auch eine 3xx-Antwort ohne `Location` ist ein klarer Fehler und kein rohes `InvalidStatus`."""
    from nodvard_deck.ext.context import HttpHandle

    redirector, port = await _redirecting_server(300, None)
    try:
        handle = HttpHandle(_PermissionChecker("ext-1", ["net.outbound"]), ["net.outbound"])
        with pytest.raises(ConnectionError, match="umgeleitet"):
            async with handle.websocket(f"ws://127.0.0.1:{port}/x"):
                pytest.fail("Verbindung darf nicht zustande kommen")
    finally:
        redirector.close()


@pytest.mark.asyncio
async def test_http_handle_websocket_other_handshake_errors_are_unchanged():
    """Nur 3xx bekommt den Weiterleitungs-Fehler -- eine Ablehnung (403) bleibt, was sie war."""
    from nodvard_deck.ext.context import HttpHandle
    from websockets.exceptions import InvalidStatus

    server, port = await _redirecting_server(403, None)
    try:
        handle = HttpHandle(_PermissionChecker("ext-1", ["net.outbound"]), ["net.outbound"])
        with pytest.raises(InvalidStatus):
            async with handle.websocket(f"ws://127.0.0.1:{port}/x"):
                pytest.fail("Verbindung darf nicht zustande kommen")
    finally:
        server.close()


@pytest.mark.asyncio
async def test_http_handle_websocket_works_again_after_a_refused_redirect():
    """Dasselbe `HttpHandle` verbindet nach einer verweigerten Weiterleitung normal."""
    import websockets
    from nodvard_deck.ext.context import HttpHandle

    async def echo(conn):
        await conn.send(b"echo:" + await conn.recv())

    redirector, redirect_port = await _redirecting_server(302, "ws://127.0.0.1:9/ziel")
    try:
        async with websockets.serve(echo, "127.0.0.1", 0) as server:
            port = server.sockets[0].getsockname()[1]
            handle = HttpHandle(_PermissionChecker("ext-1", ["net.outbound"]), ["net.outbound"])
            with pytest.raises(ConnectionError):
                async with handle.websocket(f"ws://127.0.0.1:{redirect_port}/x"):
                    pytest.fail("Verbindung darf nicht zustande kommen")
            async with handle.websocket(f"ws://127.0.0.1:{port}/x") as ws:
                await ws.send(b"hi")
                assert await ws.recv() == b"echo:hi"
    finally:
        redirector.close()


# --- ctx.http: keine Proxys aus der Umgebung ---------------------------------------------------


def _make_test_ca_and_server_cert(tmp_path):
    """Eine eigene Zertifizierungsstelle und ein Serverzertifikat fuer 127.0.0.1 (nur fuer Tests).
    Gibt (ca_pem_pfad, server_cert_pfad, server_key_pfad) zurueck."""
    import datetime
    import ipaddress

    from cryptography import x509
    from cryptography.hazmat.primitives import hashes, serialization
    from cryptography.hazmat.primitives.asymmetric import ec
    from cryptography.x509.oid import NameOID

    now = datetime.datetime.now(datetime.UTC)

    def name(cn: str) -> x509.Name:
        return x509.Name([x509.NameAttribute(NameOID.COMMON_NAME, cn)])

    ca_key = ec.generate_private_key(ec.SECP256R1())
    ca_cert = (
        x509.CertificateBuilder()
        .subject_name(name("Test-CA"))
        .issuer_name(name("Test-CA"))
        .public_key(ca_key.public_key())
        .serial_number(x509.random_serial_number())
        .not_valid_before(now - datetime.timedelta(days=1))
        .not_valid_after(now + datetime.timedelta(days=1))
        .add_extension(x509.BasicConstraints(ca=True, path_length=None), critical=True)
        .add_extension(
            x509.KeyUsage(
                digital_signature=True, key_cert_sign=True, crl_sign=True, content_commitment=False,
                key_encipherment=False, data_encipherment=False, key_agreement=False,
                encipher_only=False, decipher_only=False,
            ),
            critical=True,
        )
        .sign(ca_key, hashes.SHA256())
    )
    server_key = ec.generate_private_key(ec.SECP256R1())
    server_cert = (
        x509.CertificateBuilder()
        .subject_name(name("127.0.0.1"))
        .issuer_name(ca_cert.subject)
        .public_key(server_key.public_key())
        .serial_number(x509.random_serial_number())
        .not_valid_before(now - datetime.timedelta(days=1))
        .not_valid_after(now + datetime.timedelta(days=1))
        .add_extension(x509.SubjectAlternativeName([x509.IPAddress(ipaddress.ip_address("127.0.0.1"))]), critical=False)
        .sign(ca_key, hashes.SHA256())
    )
    ca_path = tmp_path / "test-ca.pem"
    cert_path = tmp_path / "server.pem"
    key_path = tmp_path / "server.key"
    ca_path.write_bytes(ca_cert.public_bytes(serialization.Encoding.PEM))
    cert_path.write_bytes(server_cert.public_bytes(serialization.Encoding.PEM))
    key_path.write_bytes(
        server_key.private_bytes(
            serialization.Encoding.PEM, serialization.PrivateFormat.PKCS8, serialization.NoEncryption()
        )
    )
    return ca_path, cert_path, key_path


async def _answering_server(*, tls: tuple | None = None, requests: list[bytes] | None = None):
    """Kleiner Server, der jede Anfrage mit `200 ok` beantwortet. `tls=(zertifikat, schluessel)` macht
    daraus einen HTTPS-Server; `requests` sammelt die Kopfzeilen der angenommenen Anfragen."""
    import asyncio
    import ssl

    async def handle(reader, writer):
        try:
            head = await reader.readuntil(b"\r\n\r\n")
        except (asyncio.IncompleteReadError, asyncio.LimitOverrunError, ConnectionError, ssl.SSLError):
            writer.close()
            return
        if requests is not None:
            requests.append(head)
        writer.write(b"HTTP/1.1 200 OK\r\nContent-Length: 2\r\nConnection: close\r\n\r\nok")
        try:
            await writer.drain()
        except ConnectionError:
            pass
        writer.close()

    ssl_context = None
    if tls is not None:
        ssl_context = ssl.SSLContext(ssl.PROTOCOL_TLS_SERVER)
        ssl_context.load_cert_chain(str(tls[0]), str(tls[1]))
    server = await asyncio.start_server(handle, "127.0.0.1", 0, ssl=ssl_context)
    return server, server.sockets[0].getsockname()[1]


def _set_env_proxy(monkeypatch, port: int) -> None:
    """Setzt jeden Proxy aus der Umgebung auf den Zaehl-Proxy und leert die Ausnahmeliste
    (`NO_PROXY=*` wuerde das Ergebnis sonst verfaelschen)."""
    proxy = f"http://127.0.0.1:{port}"
    for key in ("HTTP_PROXY", "HTTPS_PROXY", "ALL_PROXY", "http_proxy", "https_proxy", "all_proxy"):
        monkeypatch.setenv(key, proxy)
    for key in ("NO_PROXY", "no_proxy"):
        monkeypatch.setenv(key, "")


@pytest.mark.asyncio
@pytest.mark.parametrize("insecure_tls", [False, True])
@pytest.mark.parametrize("scheme", ["http", "https"])
async def test_http_handle_ignores_proxies_from_the_environment(tmp_path, monkeypatch, scheme, insecure_tls):
    """Die Zielpruefung (`net.outbound`) sieht nur die URL. Ginge eine Anfrage ueber einen Proxy aus
    der Umgebung, bekaeme dieser den `Authorization`-Header und das Ziel. Mit gesetztem
    `HTTP_PROXY`/`HTTPS_PROXY`/`ALL_PROXY` muss die Verbindung deshalb direkt zum Ziel gehen und beim
    Proxy darf nichts ankommen -- fuer den strengen Client wie fuer den mit `insecure_tls`."""
    from nodvard_deck.ext.context import HttpHandle

    if scheme == "https":
        _, cert, key = _make_test_ca_and_server_cert(tmp_path)
        target, target_port = await _answering_server(tls=(cert, key))
        if not insecure_tls:
            # Das Zertifikat stammt von einer eigenen CA; fuer den strengen Client wird sie freigegeben.
            monkeypatch.setenv("SSL_CERT_FILE", str(tmp_path / "test-ca.pem"))
    else:
        target, target_port = await _answering_server()
    proxy, proxy_port, proxy_hits = await _counting_server("127.0.0.1")
    try:
        _set_env_proxy(monkeypatch, proxy_port)
        permissions = ["net.outbound", "net.outbound.insecure_tls"]
        handle = HttpHandle(_PermissionChecker("ext-1", permissions), permissions)
        try:
            response = await handle.get(
                f"{scheme}://127.0.0.1:{target_port}/x",
                insecure_tls=insecure_tls,
                headers={"Authorization": "Bearer geheim"},
            )
        finally:
            await handle.aclose()
        assert response.status_code == 200
        assert response.text == "ok"
        assert proxy_hits == [], "die Anfrage ging ueber den Proxy aus der Umgebung"
    finally:
        target.close()
        proxy.close()


@pytest.mark.asyncio
async def test_http_handle_stream_and_post_also_skip_environment_proxies(monkeypatch):
    """`post()`, `request()` und `stream()` benutzen denselben Client wie `get()`."""
    from nodvard_deck.ext.context import HttpHandle

    target, target_port = await _answering_server()
    proxy, proxy_port, proxy_hits = await _counting_server("127.0.0.1")
    try:
        _set_env_proxy(monkeypatch, proxy_port)
        handle = HttpHandle(_PermissionChecker("ext-1", ["net.outbound"]), ["net.outbound"])
        try:
            assert (await handle.post(f"http://127.0.0.1:{target_port}/x", json={"a": 1})).status_code == 200
            assert (await handle.request("PUT", f"http://127.0.0.1:{target_port}/x")).status_code == 200
            async with handle.stream("GET", f"http://127.0.0.1:{target_port}/x") as response:
                assert (await response.aread()) == b"ok"
        finally:
            await handle.aclose()
        assert proxy_hits == []
    finally:
        target.close()
        proxy.close()


@pytest.mark.asyncio
async def test_http_handle_keeps_ssl_cert_file_from_the_environment(tmp_path, monkeypatch):
    """Nur der Proxy aus der Umgebung ist abgeschaltet, nicht der Rest: `SSL_CERT_FILE` (eigene
    Zertifizierungsstelle des Betreibers) gilt weiter. `trust_env=False` am Client haette es mit
    abgeschaltet. Ohne die Datei lehnt der strenge Client das Zertifikat ab."""
    import httpx
    from nodvard_deck.ext.context import HttpHandle

    ca, cert, key = _make_test_ca_and_server_cert(tmp_path)
    target, port = await _answering_server(tls=(cert, key))
    try:
        permissions = ["net.outbound"]
        monkeypatch.delenv("SSL_CERT_DIR", raising=False)

        monkeypatch.delenv("SSL_CERT_FILE", raising=False)
        without_ca = HttpHandle(_PermissionChecker("ext-1", permissions), permissions)
        try:
            with pytest.raises(httpx.ConnectError):
                await without_ca.get(f"https://127.0.0.1:{port}/x")
        finally:
            await without_ca.aclose()

        monkeypatch.setenv("SSL_CERT_FILE", str(ca))
        with_ca = HttpHandle(_PermissionChecker("ext-1", permissions), permissions)
        try:
            assert (await with_ca.get(f"https://127.0.0.1:{port}/x")).status_code == 200
        finally:
            await with_ca.aclose()
    finally:
        target.close()


# --- ctx.http: keine Weiterleitungen ------------------------------------------------------------


async def _redirect_pair(status: int = 302):
    """Zwei Server: `start` (127.0.0.1) antwortet mit einer 3xx-Weiterleitung auf `target` (127.0.0.2, ausserhalb
    der freigegebenen Adressen `127.0.0.1/32`). Gibt Adressen, Zaehler beider Server und `close()` zurueck."""
    target, target_port, target_hits = await _counting_server("127.0.0.2")
    start_hits: list[int] = []
    start, start_port = await _redirecting_server(status, f"http://127.0.0.2:{target_port}/ziel", start_hits)

    def close() -> None:
        start.close()
        target.close()

    return f"http://127.0.0.1:{start_port}/x", f"http://127.0.0.2:{target_port}/ziel", start_hits, target_hits, close


async def _call_http_handle(handle, method: str, url: str, **kwargs):
    """`get`/`post`/`request`/`stream` mit derselben Antwort-Form (Status und Kopfzeilen bleiben lesbar)."""
    if method == "stream":
        async with handle.stream("GET", url, **kwargs) as response:
            await response.aread()
        return response
    if method == "request":
        return await handle.request("GET", url, **kwargs)
    return await getattr(handle, method)(url, **kwargs)


@pytest.mark.asyncio
@pytest.mark.parametrize("insecure_tls", [False, True])
@pytest.mark.parametrize("method", ["get", "post", "request", "stream"])
async def test_http_handle_refuses_follow_redirects_and_sends_nothing(method, insecure_tls):
    """Die Zielpruefung (`net.outbound:<cidr>`) kennt nur die Adresse des Aufrufs. Mit `follow_redirects=True`
    folgte httpx einer 3xx-Antwort zu einem Ziel, das sie nie gesehen hat (hier 127.0.0.2 ausserhalb von
    127.0.0.1/32). Der Aufruf scheitert stattdessen sofort mit einem deutschen Satz, bei keinem der beiden
    Server kommt eine Verbindung an -- auch mit `insecure_tls` und bei `stream()` (schon beim Aufruf)."""
    from nodvard_deck.ext.context import HttpHandle

    url, _, start_hits, target_hits, close = await _redirect_pair()
    try:
        permissions = ["net.outbound:127.0.0.1/32", "net.outbound.insecure_tls"]
        handle = HttpHandle(_PermissionChecker("ext-1", permissions), permissions)
        try:
            with pytest.raises(ValueError, match="Weiterleitungen") as caught:
                await _call_http_handle(handle, method, url, insecure_tls=insecure_tls, follow_redirects=True)
        finally:
            await handle.aclose()
        assert "follow_redirects" in str(caught.value)
        assert start_hits == [], "es ging eine Anfrage raus"
        assert target_hits == [], "die Weiterleitung wurde verfolgt"
    finally:
        close()


@pytest.mark.asyncio
@pytest.mark.parametrize("value", [1, "ja", object()])
async def test_http_handle_refuses_any_truthy_follow_redirects_value(value):
    """Nicht nur `True`: jeder Wert, den httpx als "folgen" liest, wird abgelehnt."""
    from nodvard_deck.ext.context import HttpHandle

    url, _, start_hits, target_hits, close = await _redirect_pair()
    try:
        handle = HttpHandle(_PermissionChecker("ext-1", ["net.outbound"]), ["net.outbound"])
        try:
            with pytest.raises(ValueError, match="Weiterleitungen"):
                await handle.get(url, follow_redirects=value)
        finally:
            await handle.aclose()
        assert start_hits == [] and target_hits == []
    finally:
        close()


@pytest.mark.asyncio
@pytest.mark.parametrize("status", [301, 302, 307, 308])
@pytest.mark.parametrize("extra", ["nothing", "false", "client_default"])
@pytest.mark.parametrize("method", ["get", "post", "request", "stream"])
async def test_http_handle_returns_the_redirect_response_unfollowed(method, extra, status):
    """Ohne Angabe, mit `follow_redirects=False` und mit `httpx.USE_CLIENT_DEFAULT` kommt die 3xx-Antwort
    selbst zurueck (Status, `Location`); das zweite Ziel wird nie angefragt."""
    import httpx
    from nodvard_deck.ext.context import HttpHandle

    kwargs = {
        "nothing": {},
        "false": {"follow_redirects": False},
        "client_default": {"follow_redirects": httpx.USE_CLIENT_DEFAULT},
    }[extra]
    url, target_url, start_hits, target_hits, close = await _redirect_pair(status)
    try:
        permissions = ["net.outbound:127.0.0.1/32"]
        handle = HttpHandle(_PermissionChecker("ext-1", permissions), permissions)
        try:
            response = await _call_http_handle(handle, method, url, **kwargs)
        finally:
            await handle.aclose()
        assert response.status_code == status
        assert response.headers["location"] == target_url
        assert start_hits == [1]
        assert target_hits == [], "die Weiterleitung wurde verfolgt"
    finally:
        close()


@pytest.mark.asyncio
async def test_exec_handle_stream_requires_permission_at_call_time(tmp_path):
    """Container-Verwaltung: `ctx.exec.stream()` (Live-Logs) ist ein zweiter
    Weg zu einem entfernten Kommando -- dieselbe Berechtigung wie `run()`, geprueft
    schon beim Aufruf."""
    _, _, ctx = _build(tmp_path, permissions=[])
    with pytest.raises(PermissionDenied):
        ctx.exec.stream(None, "docker logs web")


@pytest.mark.asyncio
async def test_exec_handle_stream_blocks_deny_pattern_before_touching_the_host(tmp_path, db_session):
    """Wie `run()`: ein Sperrmuster endet VOR jedem Host-Zugriff (`host=None` wuerde
    sonst beim Aufloesen scheitern) und hinterlaesst eine Audit-Zeile."""
    from nodvard_sdk.errors import ActionBlocked
    from sqlalchemy import select

    from nodvard_deck.models import AuditEntry

    _, _, ctx = _build(tmp_path, permissions=["hosts.execute"])
    with pytest.raises(ActionBlocked):
        async with ctx.exec.stream(None, "rm -rf /"):
            pass

    rows = (await db_session.execute(select(AuditEntry).where(AuditEntry.action == "exec.denied"))).scalars().all()
    assert [r.outcome for r in rows] == ["denied"]


@pytest.mark.asyncio
async def test_exec_handle_open_shell_with_a_command_checks_the_deny_list_first(tmp_path, db_session):
    """Mit `command` (z. B. Shell in einem Container) gilt dieselbe Sperrliste wie bei `run()`/`stream()`, vor jedem
    Host-Zugriff."""
    from nodvard_sdk.errors import ActionBlocked

    _, _, ctx = _build(tmp_path, permissions=["hosts.execute"])
    with pytest.raises(ActionBlocked):
        async with ctx.exec.open_shell(None, cols=80, rows=24, command="rm -rf /"):
            pass


def test_exec_handle_open_shell_refuses_an_empty_command(tmp_path):
    """Ein leeres Kommando ist keine Login-Shell durch die Hintertuer."""
    _, _, ctx = _build(tmp_path, permissions=["hosts.execute"])
    with pytest.raises(ValueError):
        ctx.exec.open_shell(None, cols=80, rows=24, command="  ")


@pytest.mark.asyncio
async def test_ssh_open_shell_passes_a_command_only_when_given():
    from nodvard_deck.core import ssh

    calls: list[tuple] = []

    class _Process:
        def close(self) -> None:
            calls.append(("close",))

    class _Conn:
        async def create_process(self, *args, **kwargs):
            calls.append((args, kwargs["term_type"], kwargs["term_size"]))
            return _Process()

    async with ssh.open_shell(_Conn(), cols=90, rows=20):
        pass
    async with ssh.open_shell(_Conn(), cols=90, rows=20, command="docker exec -it web sh"):
        pass
    assert calls == [
        ((), "xterm", (90, 20)), ("close",),
        (("docker exec -it web sh",), "xterm", (90, 20)), ("close",),
    ]


@pytest.mark.asyncio
async def test_upsert_discovered_address_change_drops_pooled_ssh_connections(tmp_path, db_session, monkeypatch):
    """Ein Adresswechsel per Abgleich muss eine gepoolte Verbindung verwerfen, sonst
    arbeitet sie weiter an der alten Adresse."""
    from nodvard_deck.core import ssh

    dropped: list[str] = []

    class _Pool:
        async def drop_host(self, host_id: str) -> None:
            dropped.append(host_id)

    monkeypatch.setattr(ssh, "_pool", _Pool())
    _, _, ctx = _build(tmp_path, permissions=["hosts.read", "hosts.write"])
    created = await ctx.hosts.upsert_discovered(
        [DiscoveredHost(provider_ref="vm/100", name="docker", address="192.168.1.10")]
    )
    await ctx.hosts.upsert_discovered(
        [DiscoveredHost(provider_ref="vm/100", name="docker", address="192.168.1.10")]
    )
    assert dropped == []
    await ctx.hosts.upsert_discovered(
        [DiscoveredHost(provider_ref="vm/100", name="docker", address="192.168.1.11")]
    )
    assert set(dropped) == {created[0].id}  # (nach dem Commit kommt derselbe Drop nochmals)


@pytest.mark.asyncio
async def test_upsert_discovered_resync_keeps_the_login_proof_of_the_core(tmp_path, db_session, monkeypatch):
    """Der Beleg der letzten SSH-Anmeldung gehört dem Kern, nicht dem Anbieter: der Abgleich setzt die
    Angaben des Anbieters neu, darf den Beleg aber nicht mit wegräumen."""
    from nodvard_deck.core import ssh
    from nodvard_deck.models import Host

    class _Pool:
        async def drop_host(self, host_id: str) -> None: ...

    monkeypatch.setattr(ssh, "_pool", _Pool())
    _, _, ctx = _build(tmp_path, permissions=["hosts.read", "hosts.write"])
    created = await ctx.hosts.upsert_discovered(
        [DiscoveredHost(provider_ref="vm/100", name="docker", address="192.168.1.10", metadata={"connection": "a"})]
    )
    host = await db_session.get(Host, created[0].id)
    proof = {"credential_id": "c1", "address": "192.168.1.10", "port": 22, "at": "2026-10-01T10:00:00+00:00"}
    setup_run = {"from": "2026-10-16T08:00:00+00:00", "to": "2026-10-16T08:01:00+00:00"}
    host.host_metadata = {**host.host_metadata, "login_ok": proof, "setup_run": setup_run}
    await db_session.commit()

    await ctx.hosts.upsert_discovered(
        [DiscoveredHost(provider_ref="vm/100", name="docker", address="192.168.1.10", metadata={"connection": "b"})]
    )
    db_session.expire_all()
    stored = (await db_session.get(Host, created[0].id)).host_metadata
    assert stored["connection"] == "b" and stored["login_ok"] == proof
    # Ebenso das Zeitfenster der letzten eigenen Einrichtung (für den Datei-Wächter von Nodvard Shield).
    assert stored["setup_run"] == setup_run


@pytest.mark.asyncio
async def test_upsert_discovered_keeps_parent_and_power_state_in_step_with_the_provider(tmp_path, db_session, monkeypatch):
    """Elternhost und An/Aus kommen bei jedem Abgleich neu vom Anbieter; fehlt eine Angabe, verschwindet sie mit."""
    from nodvard_deck.models import Host

    _, _, ctx = _build(tmp_path, permissions=["hosts.read", "hosts.write"])
    guest = {"provider_ref": "lxc/201", "name": "dns", "address": "192.168.1.20", "kind": "lxc"}
    created = await ctx.hosts.upsert_discovered(
        [DiscoveredHost(**guest, parent_ref="node/pve1", parent_label="pve1", power_state="stopped")]
    )
    host = await db_session.get(Host, created[0].id)
    assert host.host_metadata == {"parent_ref": "node/pve1", "parent_label": "pve1", "power_state": "stopped"}
    assert created[0].metadata["parent_label"] == "pve1"

    await ctx.hosts.upsert_discovered([DiscoveredHost(**guest, parent_label="pve2")])
    db_session.expire_all()
    assert (await db_session.get(Host, created[0].id)).host_metadata == {"parent_label": "pve2"}


@pytest.mark.asyncio
async def test_mark_gone_touches_only_own_hosts_and_needs_write(tmp_path, db_session):
    from nodvard_deck.models import Host
    from nodvard_sdk.errors import PermissionDenied

    _, _, ctx = _build(tmp_path, permissions=["hosts.read", "hosts.write"])
    created = await ctx.hosts.upsert_discovered([DiscoveredHost(provider_ref="lxc/201", name="dns", address="192.168.1.20")])
    foreign = Host(name="fremd", address="192.168.1.21", provider_ext_id="andere", provider_ref="lxc/201")
    db_session.add(foreign)
    await db_session.flush()
    foreign_id = foreign.id
    await db_session.commit()

    assert await ctx.hosts.mark_gone(["lxc/201"]) == 1
    assert await ctx.hosts.mark_gone(["lxc/201"]) == 0  # schon markiert: Zeitpunkt bleibt
    db_session.expire_all()
    assert (await db_session.get(Host, created[0].id)).host_metadata["gone_since"]
    assert "gone_since" not in ((await db_session.get(Host, foreign_id)).host_metadata or {})

    _, _, reader = _build(tmp_path, permissions=["hosts.read"])
    with pytest.raises(PermissionDenied):
        await reader.hosts.mark_gone(["lxc/201"])


@pytest.mark.asyncio
async def test_upsert_discovered_keeps_a_host_in_maintenance(tmp_path, db_session):
    """Ein erneuter Abgleich mit `status=up` hebt die von Hand gesetzte Wartung nicht auf."""
    from nodvard_deck.models import Host

    _, _, ctx = _build(tmp_path, permissions=["hosts.read", "hosts.write"])
    created = await ctx.hosts.upsert_discovered(
        [DiscoveredHost(provider_ref="lxc/202", name="wartung", address="10.0.0.20", status=HostStatus.UP)]
    )
    (await db_session.get(Host, created[0].id)).status = "maintenance"
    await db_session.commit()

    again = await ctx.hosts.upsert_discovered(
        [DiscoveredHost(provider_ref="lxc/202", name="wartung", address="10.0.0.20", status=HostStatus.UP)]
    )
    db_session.expire_all()
    assert (await db_session.get(Host, created[0].id)).status == "maintenance"
    assert again[0].status == HostStatus.MAINTENANCE


@pytest.mark.asyncio
async def test_set_status_touches_only_own_hosts_outside_maintenance_and_gone(tmp_path, db_session):
    from nodvard_deck.models import Host

    _, _, ctx = _build(tmp_path, permissions=["hosts.read", "hosts.write"])
    created = await ctx.hosts.upsert_discovered([
        DiscoveredHost(provider_ref=ref, name=name, address="10.0.0.20", status=HostStatus.UP)
        for ref, name in (("node/a", "knoten"), ("lxc/201", "dns"), ("lxc/202", "wartung"), ("lxc/203", "weg"))
    ])
    ids = {h.provider_ref: h.id for h in created}
    foreign = Host(name="fremd", address="10.0.0.21", status="up", provider_ext_id="andere", provider_ref="node/a")
    db_session.add(foreign)
    await db_session.flush()
    foreign_id = foreign.id
    (await db_session.get(Host, ids["lxc/202"])).status = "maintenance"
    await db_session.commit()
    await ctx.hosts.mark_gone(["lxc/203"])

    refs = ["node/a", "lxc/201", "lxc/202", "lxc/203", "lxc/999"]
    assert await ctx.hosts.set_status(refs, HostStatus.DOWN) == 2
    assert await ctx.hosts.set_status(refs, HostStatus.DOWN) == 0
    assert await ctx.hosts.set_status([], HostStatus.DOWN) == 0
    db_session.expire_all()
    status = {ref: (await db_session.get(Host, host_id)).status for ref, host_id in ids.items()}
    assert status == {"node/a": "down", "lxc/201": "down", "lxc/202": "maintenance", "lxc/203": "up"}
    assert (await db_session.get(Host, foreign_id)).status == "up"

    assert await ctx.hosts.set_status(["lxc/201"], HostStatus.UNKNOWN) == 1
    with pytest.raises(ValueError):
        await ctx.hosts.set_status(["node/a"], HostStatus.MAINTENANCE)
    _, _, reader = _build(tmp_path, permissions=["hosts.read"])
    with pytest.raises(PermissionDenied):
        await reader.hosts.set_status(["node/a"], HostStatus.UP)


@pytest.mark.asyncio
async def test_exec_connection_records_the_login_once_it_worked(tmp_path, db_session, test_settings, monkeypatch):
    """Eine angemeldete Verbindung (z. B. die Messung der System-Erweiterung) belegt, dass der Zugang klappt,
    auch wenn nie „Verbindung prüfen“ gedrückt wurde."""
    from nodvard_deck.core import ssh
    from nodvard_deck.models import Host
    from nodvard_deck.services import hosts as hosts_service
    from nodvard_deck.services.hosts import host_to_sdk

    class _Pool:
        def generation(self, host_id: str) -> int:
            return 0

        async def get(self, session, target, **kwargs):  # noqa: ANN001, ARG002
            return object()

    monkeypatch.setattr(ssh, "_pool", _Pool())
    host = await hosts_service.create_host(db_session, name="nas", display_name="NAS", address="192.168.2.20")
    await hosts_service.add_credential(
        db_session, test_settings, host_id=host.id, kind="ssh_password", username="pi", port=22, secret_value="geheim-123"
    )
    host_id = host.id
    await db_session.commit()
    db_session.expire_all()
    host = await db_session.get(Host, host_id)
    credential = await hosts_service.default_credential(db_session, host_id)
    assert hosts_service.login_confirmed_at(host, credential) is None
    sdk_host = host_to_sdk(host)

    _, _, ctx = _build(tmp_path, permissions=["hosts.execute"], settings=test_settings)
    await ctx.exec._connection(sdk_host)
    db_session.expire_all()
    stored = await db_session.get(Host, host_id)
    assert hosts_service.login_confirmed_at(stored, await hosts_service.default_credential(db_session, host_id)) is not None


async def _host_with_login_proof(db_session, test_settings):
    from nodvard_deck.models import Host
    from nodvard_deck.services import hosts as hosts_service
    from nodvard_deck.services.hosts import host_to_sdk

    host = await hosts_service.create_host(db_session, name="nas", display_name="NAS", address="192.168.2.20")
    credential = await hosts_service.add_credential(
        db_session, test_settings, host_id=host.id, kind="ssh_password", username="pi", port=22, secret_value="geheim-123"
    )
    hosts_service.record_login_ok(host, credential)
    host_id = host.id
    await db_session.commit()
    db_session.expire_all()
    host = await db_session.get(Host, host_id)
    return host_id, host_to_sdk(host)


@pytest.mark.asyncio
@pytest.mark.parametrize("error", ["auth", "host_key"])
async def test_exec_connection_drops_the_login_proof_when_the_login_is_refused(
    tmp_path, db_session, test_settings, monkeypatch, error
):
    """Abgelehnte Anmeldung oder anderer Server-Schlüssel bei einer Messung: der Zugang darf nicht grün bleiben,
    nur weil der SSH-Port weiter antwortet."""
    from nodvard_deck.core import ssh
    from nodvard_deck.models import Host
    from nodvard_deck.services import hosts as hosts_service

    class _Pool:
        def generation(self, host_id: str) -> int:
            return 0

        async def get(self, session, target, **kwargs):  # noqa: ANN001, ARG002
            if error == "auth":
                raise ssh.SshAuthError("abgelehnt")
            raise ssh.HostKeyMismatch(target.host_id, "ssh-ed25519", "SHA256:alt", "SHA256:neu")

    monkeypatch.setattr(ssh, "_pool", _Pool())
    host_id, sdk_host = await _host_with_login_proof(db_session, test_settings)
    _, _, ctx = _build(tmp_path, permissions=["hosts.execute"], settings=test_settings)
    with pytest.raises(ssh.SshError):
        await ctx.exec._connection(sdk_host)
    db_session.expire_all()
    stored = await db_session.get(Host, host_id)
    assert hosts_service.login_confirmed_at(stored, await hosts_service.default_credential(db_session, host_id)) is None


@pytest.mark.asyncio
async def test_exec_connection_does_not_rewrite_an_existing_login_proof(tmp_path, db_session, test_settings, monkeypatch):
    """Messungen laufen jede Minute: steht der Beleg schon, wird nichts geschrieben (keine Last auf der Datenbank)."""
    from nodvard_deck.core import ssh
    from nodvard_deck.models import Host

    class _Pool:
        def generation(self, host_id: str) -> int:
            return 0

        async def get(self, session, target, **kwargs):  # noqa: ANN001, ARG002
            return object()

    monkeypatch.setattr(ssh, "_pool", _Pool())
    host_id, sdk_host = await _host_with_login_proof(db_session, test_settings)
    before = dict((await db_session.get(Host, host_id)).host_metadata)
    _, _, ctx = _build(tmp_path, permissions=["hosts.execute"], settings=test_settings)
    await ctx.exec._connection(sdk_host)
    db_session.expire_all()
    assert (await db_session.get(Host, host_id)).host_metadata == before


async def _host_with_credentials(db_session, test_settings, host_id: str):
    from sqlalchemy import select

    from nodvard_deck.models import HostCredential
    from nodvard_deck.services import hosts as hosts_service

    key = await hosts_service.add_credential(
        db_session, test_settings, host_id=host_id, kind="ssh_key", username="deck", port=22,
        secret_value="-----BEGIN-----\nschluessel\n-----END-----", is_default=False,
    )
    await hosts_service.add_credential(
        db_session, test_settings, host_id=host_id, kind="ssh_password", username="root", port=22,
        secret_value="GEHEIM-WERT", is_default=True,
    )

    async def kinds() -> list[str]:
        rows = await db_session.execute(select(HostCredential.kind).where(HostCredential.host_id == host_id))
        return sorted(rows.scalars().all())

    assert await kinds() == ["ssh_key", "ssh_password"]
    return key, kinds


@pytest.mark.asyncio
async def test_upsert_discovered_new_node_address_removes_ssh_password_but_keeps_key(tmp_path, db_session, test_settings):
    """Der Abgleich setzt die Adresse eines Knotens neu (sie ist die Adresse der Verbindung). Ein
    gespeichertes SSH-Passwort gehoert zum alten Server und darf nicht an die neue Adresse gehen,
    auch nicht mit gemerktem Schluessel (der Knoten ist kein Gast mit wechselnder Adresse)."""
    from sqlalchemy import select

    from nodvard_deck.models import AuditEntry, KnownHostKey

    _, _, ctx = _build(tmp_path, ext_id="proxmox", permissions=["hosts.read", "hosts.write"])
    node = DiscoveredHost(provider_ref="pve1/node/a", name="pve-a", address="192.168.2.10", kind="hypervisor")
    created = await ctx.hosts.upsert_discovered([node])
    host_id = created[0].id
    db_session.add(KnownHostKey(host_id=host_id, key_type="ssh-ed25519", fingerprint="SHA256:abc"))
    await db_session.flush()
    _, kinds = await _host_with_credentials(db_session, test_settings, host_id)

    # Gleiche Adresse: nichts passiert.
    await ctx.hosts.upsert_discovered([node])
    assert await kinds() == ["ssh_key", "ssh_password"]

    moved = await ctx.hosts.upsert_discovered([node.model_copy(update={"address": "192.168.2.99"})])
    assert moved[0].address == "192.168.2.99"
    assert await kinds() == ["ssh_key"]

    rows = (await db_session.execute(select(AuditEntry).where(AuditEntry.action == "host.updated"))).scalars().all()
    assert [(r.actor_type, r.actor_id, r.target_id, r.detail) for r in rows] == [
        ("extension", "proxmox", host_id, {
            "changed": {"address": {"from": "192.168.2.10", "to": "192.168.2.99"}}, "password_credentials_removed": 1,
        }),
    ]
    assert "GEHEIM-WERT" not in str(rows[0].detail)


@pytest.mark.asyncio
async def test_upsert_discovered_guest_address_change_keeps_password_only_with_pinned_host_key(
    tmp_path, db_session, test_settings
):
    """Die Adresse eines Gasts kommt vom Gast selbst und wechselt per DHCP. Ist sein Server-Schluessel
    schon gemerkt, scheitert ein fremder Server an der neuen Adresse im Schluesseltausch, bevor ein
    Passwort gesendet wird: es bleibt. Ohne gemerkten Schluessel (er wuerde still gemerkt) geht es weg."""
    from nodvard_deck.models import KnownHostKey

    _, _, ctx = _build(tmp_path, ext_id="proxmox", permissions=["hosts.read", "hosts.write"])

    def guest(ref: str, address: str) -> DiscoveredHost:
        return DiscoveredHost(provider_ref=ref, name=ref.replace("/", "-"), address=address, kind="vm", address_verified=True)

    pinned = (await ctx.hosts.upsert_discovered([guest("pve1/qemu/a/100", "192.168.2.20")]))[0].id
    unpinned = (await ctx.hosts.upsert_discovered([guest("pve1/qemu/a/101", "192.168.2.21")]))[0].id
    db_session.add(KnownHostKey(host_id=pinned, key_type="ssh-ed25519", fingerprint="SHA256:abc"))
    await db_session.flush()
    _, kinds_pinned = await _host_with_credentials(db_session, test_settings, pinned)
    _, kinds_unpinned = await _host_with_credentials(db_session, test_settings, unpinned)

    await ctx.hosts.upsert_discovered([guest("pve1/qemu/a/100", "192.168.2.120"), guest("pve1/qemu/a/101", "192.168.2.121")])
    assert await kinds_pinned() == ["ssh_key", "ssh_password"]
    assert await kinds_unpinned() == ["ssh_key"]


@pytest.mark.asyncio
async def test_upsert_discovered_guest_placeholder_address_never_touches_the_password(tmp_path, db_session, test_settings):
    """Ein Platzhalter (Adresse nicht vom Gast bestaetigt) aendert die Adresse nie, also auch keine Zugaenge."""
    _, _, ctx = _build(tmp_path, ext_id="proxmox", permissions=["hosts.read", "hosts.write"])
    created = await ctx.hosts.upsert_discovered(
        [DiscoveredHost(provider_ref="pve1/qemu/a/102", name="g", address="192.168.2.30", kind="vm")]
    )
    _, kinds = await _host_with_credentials(db_session, test_settings, created[0].id)
    await ctx.hosts.upsert_discovered(
        [DiscoveredHost(provider_ref="pve1/qemu/a/102", name="g", address="192.168.2.77", kind="vm")]
    )
    assert await kinds() == ["ssh_key", "ssh_password"]


# --- ctx.audit: Namen, die nur der Kern schreibt ------------------------------------------------


async def _audit_rows(db_session) -> list:
    from nodvard_deck.models import AuditEntry
    from sqlalchemy import select

    return list((await db_session.execute(select(AuditEntry).order_by(AuditEntry.ts, AuditEntry.id))).scalars().all())


@pytest.mark.asyncio
@pytest.mark.parametrize(
    "action",
    [
        "mfa.failed",  # Sperre nach falschen Zwei-Faktor-Codes (beim Start aus dem Protokoll geladen)
        "mfa.recovery_used",
        "auth.totp_check_failed",  # dasselbe fuer Bestaetigungen
        "auth.password_check_locked",
        "login.failed",
        "login.locked",
        "system.update.requested",  # Spur der Update-Knoepfe und Nachweis des Update-Helfers
        "system.update.succeeded",
        "system.backup.created",
        "user.created",  # Spur der Kontenverwaltung (api/v1/users.py)
        "user.updated",
        "user.deleted",
        "user.2fa_reset",
        # Schreibweisen, die die Abfragen des Kerns nicht immer unterscheiden (SQLite-LIKE ignoriert Gross-/Kleinschreibung)
        "MFA.failed",
        "Login.Locked",
        "SYSTEM.UPDATE.requested",
        "User.Deleted",
        "  mfa.failed",
    ],
)
async def test_audit_handle_refuses_actions_only_the_core_writes(tmp_path, db_session, action):
    """Der Kern liest `mfa.`/`auth.`/`login.`/`system.`-Eintraege wieder und entscheidet danach (Sperre nach
    falschen Zwei-Faktor-Codes nach einem Neustart, Ergebnis des Update-Helfers). Ein Eintrag einer Erweiterung
    mit so einem Namen und dem Konto als Ziel sperrte den Owner aus. `user.*` ist die Spur der Kontenverwaltung;
    ein gefaelschter Eintrag verfaelschte, wer ein Konto geaendert hat. Abgelehnt, nichts wird geschrieben."""
    _, _, ctx = _build(tmp_path, permissions=["audit.write"])
    before = len(await _audit_rows(db_session))

    with pytest.raises(ValueError, match="dem Kern vorbehalten"):
        await ctx.audit.log(
            action=action, outcome="failure", target_type="user", target_id="u-owner", detail={"via": "gefaelscht"}
        )

    assert len(await _audit_rows(db_session)) == before


@pytest.mark.asyncio
async def test_an_actor_the_core_does_not_know_stays_in_the_detail_only(tmp_path, db_session):
    _, _, ctx = _build(tmp_path, permissions=["audit.write"])
    await ctx.audit.log(action="test-ext.done", outcome="success", actor=Actor.user("u-fremd", "fremd"))
    [row] = [r for r in await _audit_rows(db_session) if r.action == "test-ext.done"]
    assert (row.actor_type, row.actor_id) == ("extension", "test-ext")
    assert row.detail == {"on_behalf_of": "user/u-fremd"}


@pytest.mark.asyncio
async def test_a_module_calling_current_actor_itself_makes_nobody_known(tmp_path, db_session):
    from types import SimpleNamespace

    _, _, ctx = _build(tmp_path, permissions=["audit.write"])
    actor = await ctx.api.current_actor(user=SimpleNamespace(id="opfer", username="opfer"))
    await ctx.audit.log(action="test-ext.done", outcome="success", actor=actor)
    [row] = [r for r in await _audit_rows(db_session) if r.action == "test-ext.done"]
    assert (row.actor_type, row.actor_id) == ("extension", "test-ext")
    assert row.detail == {"on_behalf_of": "user/opfer"}


@pytest.mark.asyncio
async def test_the_user_of_a_real_request_is_the_actor(client, tmp_path, db_session):
    import asyncio

    from fastapi import APIRouter, Depends

    from nodvard_deck.main import app

    _, _, ctx = _build(tmp_path, permissions=["audit.write"])
    router = APIRouter()

    @router.post("/known")
    async def known(actor: Actor = Depends(ctx.api.current_actor)) -> dict:  # noqa: B008
        await ctx.audit.log(action="test-ext.done", outcome="success", actor=actor)
        await ctx.audit.log(action="test-ext.other", outcome="success", actor=Actor.user("u-2", "andere"))
        return {}

    boot = await client.post(
        "/api/v1/auth/bootstrap", json={"username": "owner1", "password": "correct-horse-battery", "setup_code": "TEST-CODE-2345"}
    )
    login = await client.post("/api/v1/auth/login", json={"username": "owner1", "password": "correct-horse-battery"})
    before = list(app.router.routes)
    app.include_router(router, prefix="/api/v1/test-known-actors")
    # Der SPA-Catch-all muss auch nach einem Frontend-Build hinter der Testroute bleiben.
    app.router.routes.insert(app.state.ext_mount_index, app.router.routes.pop())
    try:
        # Eigener Task wie bei uvicorn, das jede Anfrage in einem eigenen Task startet.
        answer = await asyncio.create_task(client.post(
            "/api/v1/test-known-actors/known", headers={"Authorization": f"Bearer {login.json()['access_token']}"}
        ))
    finally:
        app.router.routes[:] = before
    assert answer.status_code == 200, answer.text
    rows = {r.action: r for r in await _audit_rows(db_session) if r.action.startswith("test-ext.")}
    assert (rows["test-ext.done"].actor_type, rows["test-ext.done"].actor_id) == ("user", boot.json()["id"])
    assert rows["test-ext.done"].detail == {"via": "test-ext"}
    assert rows["test-ext.other"].actor_type == "extension"
    await ctx.audit.log(action="test-ext.later", outcome="success", actor=Actor.user(boot.json()["id"], "owner1"))
    [later] = [r for r in await _audit_rows(db_session) if r.action == "test-ext.later"]
    assert later.actor_type == "extension"


@pytest.mark.asyncio
async def test_propose_only_for_known_people_and_the_extension_itself(tmp_path, db_session):
    from sqlalchemy import select

    from nodvard_deck.core import known_actors
    from nodvard_deck.models import Role, RolePermission, User

    db_session.add(User(id="u-1", username="nico", password_hash="unused", roles=[
        Role(name="execute", permissions=[RolePermission(permission="hosts.execute")]),
    ]))
    await db_session.commit()

    _, _, ctx = _build(tmp_path, permissions=["hosts.execute"], legacy_ids=["alt-ext"])
    for who in (Actor.user("opfer", "opfer"), Actor.extension("andere-ext"), Actor(type=ActorType.SYSTEM, id="kern")):
        with pytest.raises(PermissionDenied, match="im Namen von"):
            await ctx.actions.propose(ActionRequest(action_type="shell.exec", proposed_by=who, reason="Test"))
    with known_actors.known_while([("user", "u-1")]):
        await ctx.actions.propose(ActionRequest(action_type="shell.exec", proposed_by=Actor.user("u-1", "nico"), reason="A"))
    for who in (Actor.extension("test-ext"), Actor.extension("alt-ext"), Actor.ai("modell"), Actor.scheduler("job-1")):
        await ctx.actions.propose(ActionRequest(action_type="shell.exec", proposed_by=who, reason="B"))
    rows = (await db_session.execute(select(Action))).scalars().all()
    assert sorted((r.proposed_by_type, r.proposed_by_id) for r in rows) == [
        ("ai", "modell"), ("extension", "alt-ext"), ("extension", "test-ext"), ("scheduler", "job-1"), ("user", "u-1"),
    ]


@pytest.mark.asyncio
async def test_spawned_task_forgets_the_request_user_plain_task_keeps_it(tmp_path, db_session):
    import asyncio

    from nodvard_deck.core import known_actors

    _, loaded, ctx = _build(tmp_path, permissions=["audit.write"])

    async def note(action: str) -> None:
        await ctx.audit.log(action=action, outcome="success", actor=Actor.user("u-owner", "owner"))

    async def enable_request() -> asyncio.Task:
        known_actors.add_user("u-owner")
        ctx.spawn(lambda: note("test-ext.ticker"), name="ticker", restart=False)
        return asyncio.create_task(note("test-ext.follow_up"))

    follow_up = await asyncio.create_task(enable_request())
    await asyncio.gather(follow_up, loaded.tasks[0].task)
    rows = {r.action: (r.actor_type, r.actor_id) for r in await _audit_rows(db_session)}
    assert rows["test-ext.ticker"] == ("extension", "test-ext")
    assert rows["test-ext.follow_up"] == ("user", "u-owner")


@pytest.mark.asyncio
async def test_event_handler_does_not_act_in_the_name_of_the_publisher(tmp_path, db_session):
    from nodvard_sdk.types import Event

    from nodvard_deck.core import known_actors
    from nodvard_deck.core.events import get_event_bus

    _, _, ctx = _build(tmp_path, permissions=["hosts.execute", "events.subscribe:demo.*"])
    seen: list[object] = []

    async def on_event(event: Event) -> None:
        seen.append(known_actors.is_known("user", "u-1"))
        try:
            await ctx.actions.propose(
                ActionRequest(action_type="shell.exec", proposed_by=Actor.user("u-1", "nico"), reason="Test")
            )
        except PermissionDenied:
            seen.append("abgelehnt")

    ctx.events.subscribe("demo.*", on_event)
    try:
        with known_actors.known_while([("user", "u-1")]):
            await get_event_bus().publish(Event(name="demo.ping", payload={}))
            assert known_actors.is_known("user", "u-1")
    finally:
        ctx.events.unsubscribe_all()
    assert seen == [False, "abgelehnt"]
    assert get_event_bus().matching_handlers("demo.ping") == []


@pytest.mark.asyncio
@pytest.mark.parametrize("background", ["event", "factory", "coroutine"])
async def test_extension_background_work_has_no_manual_job_context(tmp_path, db_session, background):
    from nodvard_sdk import current_job_actor, current_job_trigger
    from nodvard_sdk.types import Event

    from nodvard_deck.core.scheduler import SchedulerService
    from nodvard_deck.services import jobs

    _, loaded, ctx = _build(tmp_path)
    scheduler = SchedulerService()
    scheduler.configure(tmp_path / "runs")
    job = await jobs.upsert_job(
        db_session, ext_id=None, ext_job_key="test-background", name="Test", kind="core",
        schedule="*/5 * * * *", params={}, enabled=True,
    )
    await db_session.commit()
    actor = Actor.user("u-1")
    seen = []

    async def observe(event=None):
        seen.append((current_job_actor(), current_job_trigger()))

    async def handler():
        seen.append((current_job_actor(), current_job_trigger()))
        if background == "event":
            await ctx.events.publish(Event(name="test-ext.changed", payload={}))
        else:
            target = observe if background == "factory" else observe()
            ctx.spawn(target, name="observe", restart=False)
            await loaded.tasks[-1].task
        seen.append((current_job_actor(), current_job_trigger()))

    ctx.events.subscribe("test-ext.changed", observe)
    try:
        run_id = await scheduler.trigger_now(job, handler, actor=actor)
    finally:
        ctx.events.unsubscribe_all()
    assert (await jobs.get_run(db_session, run_id)).status == "succeeded"
    assert seen == [(actor, "manual"), (None, None), (actor, "manual")]


@pytest.mark.asyncio
@pytest.mark.parametrize("action", ["mfa.failed", "system.update.requested"])
async def test_audit_handle_refuses_core_actions_also_with_an_actor(tmp_path, db_session, action):
    """Auch mit `actor=` (der Mensch hinter dem Klick, aber auch ein von Hand gebautes `Actor`-Objekt, etwa als
    `system`/`updater`): die Sperre haengt am Namen der Aktion, nicht am Akteur."""
    _, _, ctx = _build(tmp_path, permissions=["audit.write"])
    before = len(await _audit_rows(db_session))

    for actor in (Actor(type=ActorType.SYSTEM, id="updater"), Actor.user("u-owner", "owner1")):
        with pytest.raises(ValueError, match="dem Kern vorbehalten"):
            await ctx.audit.log(action=action, outcome="success", target_id="req-1", actor=actor)

    assert len(await _audit_rows(db_session)) == before


@pytest.mark.asyncio
@pytest.mark.parametrize(
    "action",
    [
        "hello.started",
        "scripts.standing_approval.granted",
        "shield.incident",
        "service_matrix.image_update",
        # Der Name zaehlt mit Punkt: aehnlich beginnende Namen bleiben erlaubt.
        "authors.imported",
        "systemd.restarted",
        "logins.counted",
        "mfa_report.created",
    ],
)
async def test_audit_handle_still_writes_the_extensions_own_actions(tmp_path, db_session, action):
    _, _, ctx = _build(tmp_path, ext_id="eigene-erweiterung", permissions=["audit.write"])

    await ctx.audit.log(action=action, outcome="success", target_type="host", target_id="h-1")

    rows = await _audit_rows(db_session)
    assert [(r.action, r.actor_type, r.actor_id, r.outcome) for r in rows] == [
        (action, "extension", "eigene-erweiterung", "success")
    ]


@pytest.mark.asyncio
async def test_audit_handle_checks_the_permission_before_the_action_name(tmp_path, db_session):
    """Wer `audit.write` nicht hat, bekommt wie bisher `PermissionDenied`, auch bei einem Kern-Namen."""
    _, _, ctx = _build(tmp_path, permissions=[])
    with pytest.raises(PermissionDenied):
        await ctx.audit.log(action="mfa.failed", outcome="failure")
    assert await _audit_rows(db_session) == []


def test_the_core_only_audit_prefixes_cover_the_actions_the_core_reads_back():
    """Was der Kern aus dem Protokoll wieder liest und danach entscheidet, darf keine Erweiterung schreiben koennen:
    kommt ein neuer solcher Name dazu, muss sein Anfang in `CORE_AUDIT_PREFIXES` stehen."""
    from nodvard_deck.ext.context import CORE_AUDIT_PREFIXES
    from nodvard_deck.services.auth import CODE_FAILURE_ACTIONS

    read_back = (*CODE_FAILURE_ACTIONS, "login.failed", "login.locked", "system.update.requested", "system.update.succeeded")
    assert [name for name in read_back if not name.startswith(CORE_AUDIT_PREFIXES)] == []


@pytest.mark.asyncio
async def test_forged_code_failures_of_an_extension_do_not_lock_the_owner_after_a_restart(tmp_path, db_session):
    """Der Ernstfall hinter der Sperre der Namen: beim Start traegt `restore_code_limits` die falschen
    Zwei-Faktor-Codes der letzten 24 Stunden aus dem Protokoll in die Grenze je Konto ein. Schriebe eine Erweiterung
    solche Eintraege mit dem Konto als Ziel, waere der Owner nach dem naechsten Neustart gesperrt."""
    from nodvard_deck.core import login_limit
    from nodvard_deck.services import auth as auth_service

    login_limit.reset()
    _, _, ctx = _build(tmp_path, permissions=["audit.write"])
    for action in auth_service.CODE_FAILURE_ACTIONS:
        for _ in range(login_limit.MAX_MFA_FAILURES_PER_ACCOUNT_DAY):
            try:
                await ctx.audit.log(action=action, outcome="failure", target_type="user", target_id="u-owner")
            except ValueError:
                pass  # abgelehnt (siehe test_audit_handle_refuses_actions_only_the_core_writes)

    try:
        assert await auth_service.restore_code_limits(db_session) == 0
    finally:
        login_limit.reset()


@pytest.mark.asyncio
@pytest.mark.parametrize(("ext_id", "permissions", "names", "proposer", "sees_payload"), [
    ("test-ext", [], {}, "terminal", False),
    ("test-ext", ["hosts.execute"], {}, "terminal", True),
    ("terminal", [], {}, "terminal", True),
    ("docker", [], {"store_id": "service-matrix"}, "service-matrix", True),
    ("renamed-ext", [], {"legacy_ids": ["old-ext"]}, "old-ext", True),
    ("docker", [], {"store_id": "service-matrix"}, "terminal", False),
], ids=["fremd", "darf-ausfuehren", "eigene-aktion", "eigene-unter-speicher-kennung", "eigene-unter-alter-kennung",
        "fremd-trotz-speicher-kennung"])
async def test_action_executed_carries_the_payload_only_for_those_who_may_see_it(tmp_path, ext_id, permissions, names,
                                                                                  proposer, sees_payload):
    from nodvard_sdk.types import Event

    from nodvard_deck.core.events import get_event_bus

    _, _, ctx = _build(tmp_path, ext_id=ext_id, permissions=[*permissions, "events.subscribe:action.*"], **names)
    received: list[Event] = []

    async def on_event(event: Event) -> None:
        received.append(event)

    ctx.events.subscribe("action.*", on_event)
    try:
        payload = {"action_id": "a1", "ext_id": proposer, "action_type": "shell.exec", "host_id": "h1",
                   "payload": {"command": "echo geheim"}, "outcome": "success"}
        await get_event_bus().publish(Event(name="action.executed", payload=payload))
        await get_event_bus().publish(Event(name="action.other", payload={"payload": {"x": 1}}))
    finally:
        ctx.events.unsubscribe_all()

    executed, other = received
    assert ("payload" in executed.payload) is sees_payload
    assert executed.payload["outcome"] == "success" and executed.payload["host_id"] == "h1"
    assert other.payload == {"payload": {"x": 1}}


@pytest.mark.asyncio
async def test_http_handle_websocket_limits_the_message_size(monkeypatch):
    """Eine zu große Nachricht des Gegenübers beendet die Verbindung, statt sie unbegrenzt zu puffern."""
    import websockets
    from nodvard_deck.ext import context as ext_context
    from nodvard_deck.ext.context import HttpHandle

    async def flood(conn):
        await conn.send(b"x" * 4096)
        await conn.wait_closed()

    _clear_proxy_environment(monkeypatch)
    monkeypatch.setattr(ext_context, "WEBSOCKET_MAX_MESSAGE_BYTES", 1024)
    async with websockets.serve(flood, "127.0.0.1", 0) as server:
        port = server.sockets[0].getsockname()[1]
        handle = HttpHandle(_PermissionChecker("ext-1", ["net.outbound"]), ["net.outbound"])
        async with handle.websocket(f"ws://127.0.0.1:{port}/x") as ws:
            with pytest.raises(websockets.ConnectionClosedError):
                await ws.recv()


def test_http_handle_websocket_limit_fits_a_large_console_frame():
    from nodvard_deck.ext.context import WEBSOCKET_MAX_MESSAGE_BYTES

    assert 3840 * 2160 * 4 < WEBSOCKET_MAX_MESSAGE_BYTES < 1024**3
