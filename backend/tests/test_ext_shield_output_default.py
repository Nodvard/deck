from __future__ import annotations

import ast
import inspect
import sys
import tomllib
from pathlib import Path
from types import SimpleNamespace
from unittest.mock import AsyncMock

import pytest
from fastapi import FastAPI
from httpx import ASGITransport, AsyncClient
from nodvard_deck import config
from nodvard_deck.api.deps import get_session
from nodvard_deck.core.ssh import SshError
from nodvard_deck.db import utcnow
from nodvard_deck.db.session import session_scope
from nodvard_deck.ext.context import build_context
from nodvard_deck.ext.runtime import (
    LoadedExtension,
    get_extension_runtime,
    reset_extension_runtime,
)
from nodvard_sdk import ExtensionManifest, Host
from nodvard_sdk.errors import ActionBlocked
from test_ext_shield_propose_permissions import _token

EXT = Path(__file__).resolve().parents[2] / "extensions" / "shield"
OUTPUT = "E: Paketquelle /interne/quelle nicht erreichbar"
SSH_ERROR = "SSH-Verbindung zu 192.0.2.5:22 abgelehnt."
SSH_TARGET_CHANGED = "Das SSH-Ziel hat sich geändert. Bitte prüfe den Zugang und versuche es erneut."
PACKAGE_WARNING = "W: Failed to fetch https://mirror.example/debian/InRelease"
FUNCTIONS = (
    "scan_out", "audit_out", "update_run_out", "defender_overview", "list_scans", "latest_audits", "updates_overview",
    "guest_run_out",
)


@pytest.fixture
async def shield_output(monkeypatch, test_settings, db_session, tmp_path):
    monkeypatch.syspath_prepend(str(EXT / "src"))
    monkeypatch.setattr(config, "_settings", test_settings)
    from nodvard_deck_ext_shield import (
        defender,
        defender_api,
        guest_runs,
        models,
        patching,
        updates,
    )

    reset_extension_runtime()
    await (await db_session.connection()).run_sync(models.Base.metadata.create_all)
    await db_session.commit()
    manifest = ExtensionManifest(
        id="shield", name="Shield", version="0.1.0", api_version="0.1", entrypoint="m:E",
        permissions=["hosts.read", "hosts.execute", "audit.write"],
        legacy_ids=tomllib.loads((EXT / "extension.toml").read_text(encoding="utf-8"))["extension"]["legacy_ids"],
    )
    loaded = LoadedExtension(manifest=manifest, instance=None, ctx=None, granted_permissions=manifest.permissions)
    ctx = build_context(get_extension_runtime(), loaded, manifest, manifest.permissions, tmp_path / "shield", test_settings)
    loaded.ctx = ctx
    async with ctx.db.session() as session:
        scan = models.ScanRecord(
            id="scan", host_id="gast", host_name="Gast", kind="quick", trigger="manual", status="error",
            error=OUTPUT, output_tail=OUTPUT, started_at=utcnow(),
        )
        audit = models.AuditRecord(
            id="audit", host_id="gast", host_name="Gast", status="error", warnings=[], suggestions=[],
            error=OUTPUT, created_at=utcnow(),
        )
        update = models.UpdateRunRecord(
            id="update", host_id="gast", host_name="Gast", mode="all", trigger="manual", status="error",
            summary=OUTPUT, output_tail=OUTPUT, started_at=utcnow(),
        )
        guest = models.GuestRunRecord(
            id="guest", host_id="gast", host_name="Gast", connection="pve", node="pve", kind="lxc", vmid="101",
            way="ssh", was_running=True, snapshot="nodvard-upd-20260101-030000", status="error",
            summary=OUTPUT, started_at=utcnow(),
        )
        session.add_all([scan, audit, update, guest])
    host = Host(id="gast", name="Gast", display_name="Gast", address="192.0.2.5", os_family="linux")
    monkeypatch.setattr(ctx.hosts, "list", AsyncMock(return_value=[host]))
    service = defender.Defender(ctx)
    monkeypatch.setattr(service, "target_hosts", AsyncMock(return_value=[host]))
    ssh_run = AsyncMock(side_effect=SshError(SSH_ERROR))
    monkeypatch.setattr(ctx.exec, "run", ssh_run)
    update_center = patching.UpdateCenter(ctx, service)
    commands = defender_api.ActionCommands(service)
    runs = guest_runs.GuestRuns(ctx, update_center, commands)
    defender_read, defender_manage = defender_api.build_routers(ctx, service, update_center)
    read, _ = guest_runs.build_routers(ctx, runs, update_center, commands)
    ctx.api.include_router(defender_read, permission="soc.read", ssh_read=True)
    ctx.api.include_router(defender_manage, permission="soc.manage")
    ctx.api.include_router(read, permission="soc.read")
    app = FastAPI()
    app.include_router(loaded.router, prefix=manifest.api_prefix)

    async def session():
        async with session_scope() as current:
            yield current

    app.dependency_overrides[get_session] = session
    app.dependency_overrides[config.get_settings] = lambda: test_settings

    async def save_package_status(status):
        await patching.save_baseline(ctx, host.id, "updates", status)

    functions = {
        "scan_out": (defender.scan_out, (scan,)),
        "audit_out": (defender.audit_out, (audit,)),
        "update_run_out": (patching.run_out, (update,)),
        "defender_overview": (service.overview, ()),
        "list_scans": (service.list_scans, ()),
        "latest_audits": (service.latest_audits, ()),
        "updates_overview": (update_center.overview, ()),
        "guest_run_out": (guest_runs.run_out, (guest,)),
    }
    try:
        yield SimpleNamespace(
            app=app, ssh_run=ssh_run, save_package_status=save_package_status, parse_status=updates.parse_status,
            functions=functions,
        )
    finally:
        reset_extension_runtime()
        for name in list(sys.modules):
            if name.startswith("nodvard_deck_ext_shield"):
                del sys.modules[name]


@pytest.mark.parametrize("name", FUNCTIONS)
async def test_show_output_is_required_and_keyword_only(shield_output, name):
    function, args = shield_output.functions[name]
    parameter = inspect.signature(function).parameters["show_output"]
    assert parameter.kind is inspect.Parameter.KEYWORD_ONLY
    with pytest.raises(TypeError):
        result = function(*args)
        if inspect.isawaitable(result):
            await result


def _output_rows(value):
    if isinstance(value, dict):
        if "output_hidden" in value:
            yield value
        for item in value.values():
            yield from _output_rows(item)
    elif isinstance(value, list):
        for item in value:
            yield from _output_rows(item)


@pytest.mark.parametrize("name", FUNCTIONS)
@pytest.mark.parametrize("show_output", [False, True])
async def test_output_is_hidden_only_when_requested(shield_output, name, show_output):
    function, args = shield_output.functions[name]
    result = function(*args, show_output=show_output)
    if inspect.isawaitable(result):
        result = await result
    rows = list(_output_rows(result))
    assert rows
    assert (OUTPUT in repr(result)) is show_output
    for row in rows:
        assert row["output_hidden"] is not show_output
        if not show_output:
            assert row.get("error") is None
            assert row.get("output_tail") is None


@pytest.mark.parametrize(("error", "detail"), [
    (SshError(SSH_ERROR), SSH_ERROR),
    (TimeoutError(), "Zeitüberschreitung"),
    (ActionBlocked("blocked", "Interne Abfragedetails."), "Interne Abfragedetails."),
])
async def test_overview_hides_status_error_details(shield_output, error, detail):
    shield_output.ssh_run.side_effect = error
    overview, _ = shield_output.functions["defender_overview"]
    [redacted] = (await overview(show_output=False))["hosts"]
    [detailed] = (await overview(show_output=True))["hosts"]
    assert redacted["reachable"] is detailed["reachable"] is False
    assert redacted["error"] == "Statusabfrage fehlgeschlagen."
    assert detail in detailed["error"]


@pytest.mark.parametrize("may_execute", [False, True])
@pytest.mark.parametrize(("error", "detail", "reason"), [
    (SshError(SSH_ERROR), SSH_ERROR, "Statusabfrage fehlgeschlagen."),
    (TimeoutError(), "Zeitüberschreitung", "Statusabfrage fehlgeschlagen."),
    (ActionBlocked("blocked", "Interne Abfragedetails."), "Interne Abfragedetails.", "Statusabfrage fehlgeschlagen."),
    (ActionBlocked("ssh_target_changed", SSH_TARGET_CHANGED), SSH_TARGET_CHANGED, SSH_TARGET_CHANGED),
])
async def test_realtime_readiness_hides_status_error_details(
    shield_output, db_session, test_settings, may_execute, error, detail, reason,
):
    shield_output.ssh_run.side_effect = error
    permissions = ["soc.read", "hosts.execute"] if may_execute else ["soc.read"]
    token = await _token(db_session, test_settings, permissions)
    async with AsyncClient(transport=ASGITransport(app=shield_output.app), base_url="http://test") as client:
        response = await client.get(
            "/api/v1/ext/shield/defender/realtime/readiness", headers={"Authorization": f"Bearer {token}"},
        )
    assert response.status_code == 200, response.text
    [host] = response.json()["hosts"]
    assert host["reachable"] is False
    assert host["possible"] is False
    assert host["reasons"] == [reason]
    if may_execute:
        assert detail in host["error"]
    else:
        assert host["error"] == "Statusabfrage fehlgeschlagen."


@pytest.mark.parametrize("virt", [OUTPUT, "lxc", "docker", "podman"])
async def test_readiness_only_returns_known_container_types(shield_output, db_session, test_settings, virt):
    shield_output.ssh_run.side_effect = None
    shield_output.ssh_run.return_value = SimpleNamespace(
        stdout=f"@@virt\n{virt}\n@@mem\nMemTotal: 8388608 kB\nMemAvailable: 4194304 kB\n@@end\n",
    )
    token = await _token(db_session, test_settings, ["soc.read"])
    async with AsyncClient(transport=ASGITransport(app=shield_output.app), base_url="http://test") as client:
        response = await client.get(
            "/api/v1/ext/shield/defender/realtime/readiness", headers={"Authorization": f"Bearer {token}"},
        )
    assert response.status_code == 200
    [host] = response.json()["hosts"]
    assert host["reachable"] and not host["possible"]
    assert OUTPUT not in response.text
    if virt == OUTPUT:
        assert host["container"] is None
        assert host["reasons"] == ["Der Container-Typ ließ sich nicht bestimmen."]
    else:
        assert host["container"] == virt and f"({virt})" in host["reasons"][0]


@pytest.mark.parametrize("may_execute", [False, True])
@pytest.mark.parametrize("legacy_error", [False, True])
async def test_updates_hide_package_diagnostics(shield_output, db_session, test_settings, may_execute, legacy_error):
    if legacy_error:
        status = {"manager": None, "refresh_error": None, "error": SSH_ERROR}
        expected_error = (
            SSH_ERROR if may_execute else "Die Update-Suche ist fehlgeschlagen. Bitte anschließend erneut prüfen."
        )
        expected_warning = None
    else:
        status = shield_output.parse_status(
            f"@@pm\napt\n@@refresh\n{PACKAGE_WARNING}\nrc refresh 1\n@@list\n"
            "openssl/stable 3.0.14 amd64\nrc list 0\n@@end\n",
        ).as_dict()
        expected_error = None
        expected_warning = (
            f"Nicht alle Paketquellen erreichbar: {PACKAGE_WARNING}" if may_execute else "Nicht alle Paketquellen erreichbar."
        )
    await shield_output.save_package_status(status)

    permissions = ["soc.read", "hosts.execute"] if may_execute else ["soc.read"]
    token = await _token(db_session, test_settings, permissions)
    async with AsyncClient(transport=ASGITransport(app=shield_output.app), base_url="http://test") as client:
        response = await client.get(
            "/api/v1/ext/shield/defender/updates", headers={"Authorization": f"Bearer {token}"},
        )
    assert response.status_code == 200, response.text
    data = response.json()
    [host] = data["hosts"]
    assert host["status"] == {**status, "error": expected_error, "refresh_error": expected_warning}
    assert data["summary"]["checked"] == (0 if legacy_error else 1)
    assert data["summary"]["errors"] == (1 if legacy_error else 0)


@pytest.mark.parametrize("may_execute", [False, True])
async def test_propose_all_keeps_package_diagnostics_for_accounts_with_hosts_execute(
    shield_output, db_session, test_settings, may_execute,
):
    await shield_output.save_package_status({"manager": None, "refresh_error": None, "error": SSH_ERROR})
    permissions = ["soc.manage", "hosts.execute"] if may_execute else ["soc.manage"]
    token = await _token(db_session, test_settings, permissions)
    async with AsyncClient(transport=ASGITransport(app=shield_output.app), base_url="http://test") as client:
        response = await client.post(
            "/api/v1/ext/shield/defender/updates/propose-all",
            json={"mode": "all", "host_ids": ["gast"]},
            headers={"Authorization": f"Bearer {token}"},
        )
    if not may_execute:
        assert response.status_code == 403, response.text
        assert SSH_ERROR not in response.text
        return
    assert response.status_code == 200, response.text
    [result] = response.json()["results"]
    assert result["host_id"] == "gast"
    assert result["result"] == "skipped"
    assert result["reason"] == SSH_ERROR
    shield_output.ssh_run.assert_not_awaited()


def test_output_calls_pass_show_output():
    other_overviews = {
        "checks.py": {"service"},
        "defender_api.py": {"guard", "Guests(ctx)"},
        "guard.py": {"self"},
    }
    missing = []
    for path in sorted((EXT / "src" / "nodvard_deck_ext_shield").glob("*.py")):
        tree = ast.parse(path.read_text(encoding="utf-8"))
        for node in ast.walk(tree):
            if not isinstance(node, ast.Call):
                continue
            function = node.func
            name = function.id if isinstance(function, ast.Name) else function.attr if isinstance(function, ast.Attribute) else None
            if name == "overview" and isinstance(function, ast.Attribute):
                if ast.unparse(function.value) in other_overviews.get(path.name, set()):
                    continue
            elif name not in {"scan_out", "audit_out", "run_out", "list_scans", "latest_audits", "overview"}:
                continue
            if not any(keyword.arg == "show_output" for keyword in node.keywords):
                missing.append(f"{path.name}:{node.lineno}: {ast.unparse(function)}")
    assert not missing, "show_output fehlt:\n" + "\n".join(missing)


@pytest.mark.parametrize("may_execute", [False, True])
async def test_guest_runs_hide_server_output_without_hosts_execute(shield_output, db_session, test_settings, may_execute):
    permissions = ["soc.read", "hosts.execute"] if may_execute else ["soc.read"]
    token = await _token(db_session, test_settings, permissions)
    async with AsyncClient(transport=ASGITransport(app=shield_output.app), base_url="http://test") as client:
        response = await client.get(
            "/api/v1/ext/shield/defender/guests/runs", headers={"Authorization": f"Bearer {token}"},
        )
    assert response.status_code == 200, response.text
    [run] = response.json()["runs"]
    assert run["status"] == "error"
    assert run["summary"] == (OUTPUT if may_execute else "Gast-Update fehlgeschlagen.")
    assert run["output_hidden"] is not may_execute
    assert run["can_rollback"] is True
    assert run["can_discard"] is True


@pytest.mark.parametrize(("state", "summary"), [
    ("queued", "Gast-Update wartet."),
    ("snapshotting", "Snapshot wird angelegt."),
    ("starting", "Gast wird gestartet."),
    ("updating", "Gast-Update läuft."),
    ("checking", "Gast wird geprüft."),
    ("stopping", "Gast wird angehalten."),
    ("ok", "Gast-Update abgeschlossen."),
    ("error", "Gast-Update fehlgeschlagen."),
    ("rolled_back", "Gast wurde zurückgesetzt."),
    ("unknown", "Gast-Update-Status unbekannt."),
])
async def test_guest_run_summaries_are_fixed_per_status(shield_output, state, summary):
    function, (row,) = shield_output.functions["guest_run_out"]
    row.status = state
    result = function(row, show_output=False, can_rollback=True, can_discard=True)
    assert result["summary"] == summary
    assert result["output_hidden"] is True
    assert result["can_rollback"] is True and result["can_discard"] is True


@pytest.mark.parametrize(("detail", "summary"), [
    (
        "Das Update hat sich nicht mehr gemeldet, der Ausgang ist unklar. Der Snapshot nodvard-upd-20260101-030000 bleibt stehen.",
        "Das Gast-Update hat keine Rückmeldung geliefert. Der Ausgang ist unklar. Prüfe den Gast und den Snapshot in Proxmox.",
    ),
    (
        "Das Dashboard wurde währenddessen neu gestartet, der Ausgang des Updates ist unklar.",
        "Nodvard Deck wurde während des Gast-Updates neu gestartet. Der Ausgang ist unklar. Prüfe den Gast und den Snapshot in Proxmox.",
    ),
    (
        "Das Dashboard wurde währenddessen neu gestartet. Updates wurden nicht eingespielt.",
        "Gast-Update nach einem Neustart von Nodvard Deck abgebrochen. Prüfe in Proxmox, ob ein Snapshot vorhanden ist.",
    ),
    (
        (
            "Das Dashboard wurde währenddessen neu gestartet. Updates wurden nicht eingespielt."
            " Bei Proxmox liegt trotzdem ein Snapshot nodvard-upd-20260101-030000."
            " Verwirf ihn hier, bevor du es noch einmal versuchst."
        ),
        "Gast-Update nach einem Neustart von Nodvard Deck abgebrochen. Prüfe in Proxmox, ob ein Snapshot vorhanden ist.",
    ),
    (
        "Der Lauf wurde abgebrochen, bevor er fertig war. Prüfe den Gast, bevor du es noch einmal versuchst.",
        "Gast-Update abgebrochen. Prüfe den Gast und einen vorhandenen Snapshot, bevor du es erneut versuchst.",
    ),
    (
        (
            "Nach dem Update läuft der Gast nicht mehr. Der Snapshot nodvard-upd-20260101-030000 bleibt stehen, "
            "zurückgesetzt wird nur auf deinen Klick."
        ),
        "Nach dem Update läuft der Gast nicht mehr. Prüfe den Gast und den Snapshot in Proxmox.",
    ),
], ids=[
    "gast-ohne-rueckmeldung", "gast-neustart-unklar", "gast-neustart-abbruch", "gast-neustart-mit-snapshot",
    "gast-abbruch", "gast-laeuft-nicht-mehr",
])
async def test_hidden_guest_summary_explains_uncertainty_or_abort(shield_output, detail, summary):
    function, (row,) = shield_output.functions["guest_run_out"]
    row.summary = detail
    hidden = function(row, show_output=False)
    assert hidden["status"] == "error" and hidden["output_hidden"] is True
    assert hidden["summary"] == summary
    assert function(row, show_output=True)["summary"] == detail


@pytest.mark.parametrize(("kind", "detail", "summary"), [
    (
        "no_reply",
        "Der Update-Lauf hat keine Rückmeldung geliefert.",
        "Der Update-Lauf hat keine Rückmeldung geliefert. Der Ausgang ist unklar. Prüfe den Update-Stand auf dem Server.",
    ),
    (
        "no_reply",
        (
            "Keine Rückmeldung mehr – der Lauf kann auf dem Server noch weiterlaufen."
            " Bei Bedarf den Stand auf dem Server prüfen (Protokoll: /interner/pfad)."
        ),
        "Der Update-Lauf hat keine Rückmeldung geliefert. Der Ausgang ist unklar. Prüfe den Update-Stand auf dem Server.",
    ),
    (
        "restart",
        "Abgebrochen. Grund: Nodvard Deck wurde neu gestartet.",
        "Update-Lauf nach einem Neustart von Nodvard Deck abgebrochen. Prüfe den Update-Stand auf dem Server.",
    ),
    (
        None,
        "Abgebrochen – Dashboard wurde neu gestartet",
        "Update fehlgeschlagen.",
    ),
    (
        "lost",
        (
            "Der Update-Lauf wurde auf dem Server abgebrochen (Neustart oder Absturz?). "
            "Bitte dort „sudo dpkg --configure -a“ ausführen und neu prüfen."
        ),
        "Der Update-Lauf wurde auf dem Server abgebrochen. Der Ausgang ist unklar. Prüfe den Update-Stand auf dem Server.",
    ),
    (
        "missing",
        "Der Update-Lauf wurde auf dem Server nicht gefunden.",
        "Der Update-Lauf wurde auf dem Server nicht gefunden. Der Ausgang ist unklar. Prüfe den Update-Stand auf dem Server.",
    ),
], ids=[
    "server-ohne-rueckmeldung", "server-wartezeit-abgelaufen",
    "server-neustart-abbruch", "server-neustart-alter-eintrag", "server-lauf-abgebrochen", "server-lauf-fehlt",
])
async def test_hidden_update_summary_uses_recorded_cause(shield_output, kind, detail, summary):
    function, (row,) = shield_output.functions["update_run_out"]
    row.error_kind = kind
    row.summary = detail

    hidden = function(row, show_output=False)
    assert hidden["status"] == "error"
    assert hidden["summary"] == summary
    assert hidden["output_hidden"] is True
    assert function(row, show_output=True)["summary"] == detail
