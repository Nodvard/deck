"""Schutz der oeffentlichen SDK-Namen (`nodvard_sdk`), siehe docs/02-EXTENSION-API.md §10.

Entfernte Namen oder Parameter und neue Pflicht-Parameter sind Brueche; Neues ist erlaubt,
muss aber mit `python scripts/update_api_contract.py` in `sdk_public.json` nachgezogen werden.
"""

from __future__ import annotations

import json

import contract_lib as cl
import pytest


def _saved() -> dict:
    return json.loads(cl.SDK_SNAPSHOT.read_text(encoding="utf-8"))


def test_sdk_bricht_die_abwaertskompatibilitaet_nicht():
    breaks = cl.uncovered(cl.find_sdk_breaks(_saved(), cl.build_sdk_snapshot()), cl.load_exceptions())
    assert not breaks, "\n\n" + cl.format_breaks(breaks)


def test_sdk_schnappschuss_ist_aktuell():
    saved, current = _saved(), cl.build_sdk_snapshot()
    assert cl.dump_json(current) == cl.dump_json(saved), "\n\n" + cl.stale_message("SDK", saved, current, "names")


def test_ssh_zielbindung_und_terminalsteuerzeichen_sind_im_vertrag():
    for snapshot in (_saved(), cl.build_sdk_snapshot()):
        run = snapshot["names"]["nodvard_sdk.context.ExecHandle"]["methoden"]["run"]
        assert run["expected_ssh_identity"] is False
        assert run["terminal_controls"] is False
        assert run["before_send"] is False
        assert run["dedicated_connection"] is False


def test_settings_update_ist_im_vertrag():
    for snapshot in (_saved(), cl.build_sdk_snapshot()):
        assert snapshot["names"]["nodvard_sdk.context.SettingsHandle"]["methoden"]["update"] == {
            "key": True, "transform": True,
        }


def test_unterbrochene_aktionen_sind_im_vertrag():
    for snapshot in (_saved(), cl.build_sdk_snapshot()):
        methods = snapshot["names"]["nodvard_sdk.context.ActionsHandle"]["methoden"]
        assert methods["execution_id"] == {}
        assert methods["finish_interrupted"] == {"action_id": True, "result": True}


def test_rechtepruefung_ist_im_vertrag():
    for snapshot in (_saved(), cl.build_sdk_snapshot()):
        methods = snapshot["names"]["nodvard_sdk.context.ActionsHandle"]["methoden"]
        assert methods["check_permissions"] == {"permissions": True}


@pytest.mark.parametrize("name", ["nodvard_sdk.GuestReadError", "nodvard_sdk.types.GuestReadError"])
def test_guest_read_error_ist_im_vertrag(name):
    for snapshot in (_saved(), cl.build_sdk_snapshot()):
        assert snapshot["names"][name] == {"art": "klasse", "params": {"error": True}}


@pytest.mark.parametrize("name", ["nodvard_sdk.ActionSpec", "nodvard_sdk.actions.ActionSpec"])
def test_fingerprint_ausnahmen_sind_optional_im_vertrag(name):
    for snapshot in (_saved(), cl.build_sdk_snapshot()):
        assert snapshot["names"][name]["params"]["fingerprint_exclude_fields"] is False


def test_freigabe_und_aufruferrechte_bleiben_erhalten():
    from nodvard_sdk import ActionSpec

    spec = ActionSpec(action_type="docker.compose.install", label="Compose installieren")
    assert spec.require_confirmation is False
    assert spec.caller_permissions is None

    spec = ActionSpec(
        action_type=spec.action_type, label=spec.label,
        require_confirmation=True, caller_permissions=["docker.operate"],
    )
    saved = ActionSpec.model_validate(spec.model_dump())
    assert saved.require_confirmation is True
    assert saved.caller_permissions == ["docker.operate"]


def test_ssh_sitzung_ist_im_vertrag():
    for snapshot in (_saved(), cl.build_sdk_snapshot()):
        names = snapshot["names"]
        assert names["nodvard_sdk.context.ExecHandle"]["methoden"]["read_access"] == {
            "deadline": False, "dedicated_connection": False, "host": True, "timeout_s": False,
        }
        assert names["nodvard_sdk.context.ExecHandle"]["methoden"]["ssh_session"] == {
            "credential_id": False, "host": True, "key_credential_id": False,
        }
        assert names["nodvard_sdk.context.SshSession"]["methoden"] == {
            "run": {"command": True, "terminal_controls": False, "timeout_s": False}, "verify_key": {},
        }


@pytest.mark.parametrize("method", ["run", "run_argv", "stream", "stream_argv", "open_shell", "sftp"])
def test_ssh_runtime_contract_has_a_scoped_exception(method):
    change = cl.Break("nodvard_sdk.context.ExecHandle", "SDK", "sdk_verhalten_geaendert", method)
    exceptions = cl.load_exceptions()
    assert cl.is_excepted(change, exceptions)
    assert "Laufzeitverhalten" in change.describe()
    assert not cl.is_excepted(
        cl.Break(change.pfad, "SDK", "sdk_parameter_entfernt", method), exceptions,
    )


@pytest.mark.parametrize("method", ["provide", "query"])
def test_capability_permissions_have_scoped_exceptions(method):
    change = cl.Break("nodvard_sdk.context.CapabilitiesHandle", "SDK", "sdk_verhalten_geaendert", method)
    exceptions = cl.load_exceptions()
    assert cl.is_excepted(change, exceptions), change.describe()
    assert not cl.is_excepted(cl.Break(change.pfad, "SDK", "sdk_parameter_entfernt", method), exceptions)


def test_unusable_permission_scopes_have_a_scoped_exception():
    change = cl.Break("nodvard_sdk.manifest.ExtensionManifest", "SDK", "sdk_verhalten_geaendert", "permissions")
    exceptions = cl.load_exceptions()
    assert cl.is_excepted(change, exceptions), change.describe()
    assert not cl.is_excepted(cl.Break(change.pfad, "SDK", "sdk_parameter_entfernt", "permissions"), exceptions)


def test_ws_broadcast_runtime_contract_has_a_scoped_exception():
    change = cl.Break("nodvard_sdk.context.WsHandle", "SDK", "sdk_verhalten_geaendert", "broadcast")
    exceptions = cl.load_exceptions()
    assert cl.is_excepted(change, exceptions), change.describe()
    assert not cl.is_excepted(
        cl.Break(change.pfad, "SDK", "sdk_parameter_entfernt", "broadcast(): channel"), exceptions,
    )
    assert not cl.is_excepted(
        cl.Break(change.pfad, "SDK", change.art, "other"), exceptions,
    )
