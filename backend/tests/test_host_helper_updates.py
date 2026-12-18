from __future__ import annotations

import asyncio
import shlex
import time
from concurrent.futures import ThreadPoolExecutor
from dataclasses import replace
from hashlib import sha256
from pathlib import Path
from types import SimpleNamespace

import pytest
from nodvard_deck.core import rate_limit, ssh
from nodvard_deck.db.session import get_engine
from nodvard_deck.models import Host, KnownHostKey, Notification, User
from nodvard_deck.services import helper_hints, host_setup, one_time_password
from sqlalchemy import select
from test_apps_api import _user_token
from test_host_check_helpers import _host_with_login, _owner
from test_host_setup_helpers import SHIELD, USER, _helper, _helper_sandbox
from test_host_setup_script import KEY, _run, _stub, needs_sh


def test_setup_guide_offers_bulk_helper_updates_instead_of_repeating_setup():
    guide = (Path(__file__).resolve().parents[2] / "docs/11-ERST-EINRICHTUNG.md").read_text(encoding="utf-8")
    assert "Mit **Hilfsskripte aktualisieren** wählst du mehrere Server aus" in guide
    assert "Die Server-Einrichtung muss nach Deck-Updates dafür nicht erneut ausgeführt werden." in guide
    assert "Wiederhole die\nServer-Einrichtung nach der Aktualisierung" not in guide


def test_setup_notes_point_to_helper_updates_after_removing_the_full_rule():
    notes = " ".join(host_setup.setup_notes(
        USER, groups=[], sudo=True, helpers=["shield-root"], full_sudo=False, drop_full_rule=True,
    ))
    assert "im Cockpit über „Hilfsskripte aktualisieren“" in notes
    assert "erst nach dem nächsten Einrichten" not in notes


@needs_sh
def test_helper_update_changes_only_helpers_and_their_rules(tmp_path):
    bin_dir, log, helper_dir, captured = _helper_sandbox(tmp_path)
    script = host_setup.build_helper_update_script(USER, [SHIELD], helper_dir=str(helper_dir))
    done = _run(script.replace("/etc/sudoers.d/", f"{captured}/"), bin_dir)
    assert done.returncode == 0, done.stdout + done.stderr
    assert (helper_dir / "shield-root").read_text() == SHIELD.text
    assert (captured / "nodvard_shield_deck").read_text() == host_setup.helper_rule(USER, SHIELD, str(helper_dir))
    calls = log.read_text()
    for forbidden in ("useradd", "usermod", "authorized_keys", "NOPASSWD: ALL"):
        assert forbidden not in script and forbidden not in calls
    assert not (tmp_path / "home/.ssh").exists()


@needs_sh
@pytest.mark.parametrize("old_dropin", [False, True])
@pytest.mark.parametrize("full_rule", [False, True])
def test_helper_update_restores_files_when_sudoers_d_is_ignored(tmp_path, old_dropin, full_rule):
    bin_dir, _, helper_dir, captured = _helper_sandbox(tmp_path)
    old, new = SHIELD, _helper(SHIELD.ext_id, 2)
    helper_dir.mkdir(parents=True)
    installed = helper_dir / "shield-root"
    installed.write_bytes(old.text.encode())
    old_rule = host_setup.helper_rule(USER, old, str(helper_dir))
    main = tmp_path / "sudoers-main"
    main_text = f"{USER} ALL=(root) NOPASSWD: ALL\n" if full_rule else old_rule
    main.write_bytes(main_text.encode())
    dropin = captured / "nodvard_shield_deck"
    if old_dropin:
        dropin.write_bytes(old_rule.encode())
    assert _run(f'sudo -n "{installed}" version', bin_dir).stdout.strip() == str(old.version)

    script = host_setup.build_helper_update_script(USER, [new], helper_dir=str(helper_dir))
    done = _run(script.replace("/etc/sudoers.d/", f"{captured}/"), bin_dir)

    assert done.returncode != 0
    assert "wiederhergestellt" in done.stdout
    assert installed.read_text() == old.text
    assert main.read_text() == main_text
    assert dropin.exists() == old_dropin
    if old_dropin:
        assert dropin.read_text() == old_rule
    assert _run(f'sudo -n "{installed}" version', bin_dir).stdout.strip() == str(old.version)


@needs_sh
@pytest.mark.parametrize("setup", [False, True])
def test_parallel_helper_update_cannot_be_undone_by_another_rollback(tmp_path, setup):
    bin_dir, _, helper_dir, captured = _helper_sandbox(tmp_path)
    helper_dir.mkdir(parents=True)
    installed = helper_dir / "shield-root"
    installed.write_text(SHIELD.text)
    rule = captured / "nodvard_shield_deck"
    rule.write_text(host_setup.helper_rule(USER, SHIELD, str(helper_dir)))

    def update(helper):
        script = host_setup.build_helper_update_script(USER, [helper], helper_dir=str(helper_dir))
        return _run(script.replace("/etc/sudoers.d/", f"{captured}/"), bin_dir)

    ready = tmp_path / "probing"
    resume = tmp_path / "resume"
    failing = _helper(SHIELD.ext_id, 2, body=(
        f"touch {shlex.quote(str(ready))}\n"
        f"while [ ! -e {shlex.quote(str(resume))} ]; do sleep 0.05; done\n"
        "exit 1\n"
    ))
    new = _helper(SHIELD.ext_id, 3)
    with ThreadPoolExecutor(max_workers=1) as pool:
        first = pool.submit(update, failing)
        try:
            deadline = time.monotonic() + 10
            while not ready.exists() and not first.done() and time.monotonic() < deadline:
                time.sleep(0.01)
            assert ready.exists(), first.result().stdout if first.done() else "Versionsprobe nicht erreicht"
            if setup:
                script, _ = host_setup.build_setup_script(USER, KEY, sudo=True, helpers=[new], helper_dir=str(helper_dir))
                second = _run(script.replace("/etc/sudoers.d/", f"{captured}/"), bin_dir)
            else:
                second = update(new)
        finally:
            resume.touch()
        failed = first.result()

    if second.returncode == 0:
        assert installed.read_text() == new.text, "Die Rücksicherung hat das erfolgreiche Update überschrieben."
    assert second.returncode != 0
    assert "läuft bereits" in second.stdout
    assert failed.returncode != 0 and "wiederhergestellt" in failed.stdout
    assert installed.read_text() == SHIELD.text
    assert update(new).returncode == 0
    assert installed.read_text() == new.text
    assert rule.read_text() == host_setup.helper_rule(USER, new, str(helper_dir))


@needs_sh
@pytest.mark.parametrize(
    "comment", ["", " # Regel für den zweiten Zugang", "\n# Regel für den zweiten Zugang"],
    ids=["ohne-kommentar", "kommentar-hinter-regel", "eigene-kommentarzeile"],
)
@pytest.mark.parametrize("user", [USER, "root"])
def test_helper_update_preserves_other_users_digest_rules(tmp_path, user, comment):
    bin_dir, _, helper_dir, captured = _helper_sandbox(tmp_path)
    helper_dir.mkdir(parents=True)
    installed = helper_dir / "shield-root"
    installed.write_text(SHIELD.text)
    other_rule = captured / "nodvard_shield_other"
    original = host_setup.helper_rule("other", SHIELD, str(helper_dir)).rstrip("\n") + comment + "\n"
    other_rule.write_text(original)
    script = host_setup.build_helper_update_script(user, [_helper(SHIELD.ext_id, 2)], helper_dir=str(helper_dir))

    done = _run(script.replace("/etc/sudoers.d/", f"{captured}/"), bin_dir)

    assert done.returncode != 0, done.stdout + done.stderr
    assert "nodvard_shield_other" in done.stdout
    assert installed.read_text() == SHIELD.text
    assert list(captured.iterdir()) == [other_rule]
    assert other_rule.read_text() == original


@needs_sh
@pytest.mark.parametrize("other", ["without_digest", "new_digest", "include"])
def test_helper_update_checks_commented_rules_for_other_users(tmp_path, other):
    bin_dir, _, helper_dir, captured = _helper_sandbox(tmp_path)
    helper_dir.mkdir()
    installed = helper_dir / "shield-root"
    installed.write_text(SHIELD.text)
    new = _helper(SHIELD.ext_id, 2)
    other_rule = captured / "nodvard_shield_other"
    rule = host_setup.helper_rule("other", new, str(helper_dir), digest=other != "without_digest")
    if other == "include":
        rule += "#include /etc/sudoers.extra\n"
    rule += "# Regel für den zweiten Zugang\n"
    other_rule.write_text(rule)
    script = host_setup.build_helper_update_script(USER, [new], helper_dir=str(helper_dir))

    done = _run(script.replace("/etc/sudoers.d/", f"{captured}/"), bin_dir)

    permitted = other != "include"
    assert (done.returncode == 0) is permitted, done.stdout + done.stderr
    assert installed.read_text() == (new if permitted else SHIELD).text
    assert other_rule.read_text() == rule


@needs_sh
def test_helper_update_works_when_listing_requires_a_password(tmp_path):
    bin_dir, log, helper_dir, captured = _helper_sandbox(tmp_path)
    (tmp_path / "sudo-listpw-always").touch()
    script = host_setup.build_helper_update_script(USER, [SHIELD], helper_dir=str(helper_dir))

    done = _run(script.replace("/etc/sudoers.d/", f"{captured}/"), bin_dir)

    assert done.returncode == 0, done.stdout + done.stderr
    assert (captured / "nodvard_shield_deck").read_text() == host_setup.helper_rule(USER, SHIELD, str(helper_dir))
    assert f"runuser -u {USER} -- sudo -n {helper_dir}/shield-root version" in log.read_text()


async def _update_request(client, headers, host, target):
    data = {"host_ids": [host], "password": "nur-einmal-123"}
    if target is not None:
        data["targets"] = {host: target}
    return await client.post("/api/v1/hosts/helpers/update", headers=headers, json=data)


async def _host_for_update(client, headers):
    response = await client.post("/api/v1/hosts", headers=headers, json={"name": "Testserver", "address": "127.0.0.1"})
    assert response.status_code == 201
    host_id = response.json()["id"]
    response = await client.post(f"/api/v1/hosts/{host_id}/credentials", headers=headers, json={
        "kind": "ssh_password", "username": "testuser", "port": 22, "secret_value": "test-password-123",
    })
    assert response.status_code == 201
    return host_id, response.json()["id"]


@pytest.mark.asyncio
@pytest.mark.parametrize("changed", ["address", "port", "known_keys", "username", "missing_credential", "unconfirmed"])
async def test_bulk_update_requires_the_selected_ssh_target(client, db_session, monkeypatch, changed):
    from nodvard_deck.api.v1 import host_access

    headers = await _owner(client)
    host_id, credential_id = await _host_for_update(client, headers)
    db_session.add(KnownHostKey(host_id=host_id, key_type="ssh-ed25519", fingerprint="SHA256:aktuell"))
    await db_session.commit()
    monkeypatch.setattr(host_access, "root_helpers_for", lambda host: [SHIELD])

    async def forbidden(**kwargs):
        pytest.fail("Bei abweichendem oder fehlendem Ziel darf keine Anmeldung stattfinden.")

    monkeypatch.setattr(ssh.asyncssh, "connect", forbidden)
    target = {
        "address": "127.0.0.1", "port": 22, "known_keys": {"ssh-ed25519": "SHA256:aktuell"},
        "credential_id": credential_id, "username": "testuser",
    }
    if changed == "unconfirmed":
        target = None
    elif changed == "missing_credential":
        del target["credential_id"]
    else:
        changes = {
            "address": "anderer.example", "port": 2222, "known_keys": {"ssh-ed25519": "SHA256:vorher"},
            "username": "anderer",
        }
        target[changed] = changes[changed]

    response = await _update_request(client, headers, host_id, target)

    assert response.status_code == 200, response.text
    assert response.json()[0]["updated"] is False
    assert "Passwort wurde nicht gesendet" in response.json()[0]["detail"]


@pytest.mark.asyncio
@pytest.mark.parametrize("replacement_user", ["testuser", "anderer"])
async def test_bulk_update_rejects_a_replaced_default_credential(client, db_session, monkeypatch, replacement_user):
    from nodvard_deck.api.v1 import host_access, overview

    headers = await _owner(client)
    host_id, _ = await _host_for_update(client, headers)
    db_session.add(KnownHostKey(host_id=host_id, key_type="ssh-ed25519", fingerprint="SHA256:aktuell"))
    await helper_hints.record(db_session, host_id, {SHIELD.ext_id: SHIELD.version})
    await db_session.commit()
    monkeypatch.setattr(overview, "root_helpers_for", lambda host: [SHIELD])
    monkeypatch.setattr(host_access, "root_helpers_for", lambda host: [SHIELD])
    response = await client.get("/api/v1/overview", headers=headers)
    assert response.status_code == 200
    target = response.json()["helper_hints"][0]["update_target"]

    writer_token = await _user_token(client, db_session, "zugangsverwaltung", permissions=("hosts.write",))
    response = await client.post(
        f"/api/v1/hosts/{host_id}/credentials", headers={"Authorization": f"Bearer {writer_token}"},
        json={
            "kind": "ssh_password", "username": replacement_user, "port": 22,
            "secret_value": "ersatz-test-passwort", "is_default": True,
        },
    )
    assert response.status_code == 201

    async def forbidden(*args, **kwargs):
        pytest.fail("Bei ausgetauschtem Standardzugang darf keine Anmeldung stattfinden.")

    monkeypatch.setattr(host_access.one_time_password, "run_once", forbidden)
    response = await _update_request(client, headers, host_id, target)
    assert response.status_code == 200, response.text
    assert response.json()[0]["updated"] is False
    assert "Passwort wurde nicht gesendet" in response.json()[0]["detail"]


@pytest.mark.asyncio
@pytest.mark.parametrize("known_key", [False, True])
async def test_bulk_update_releases_pool_while_ssh_waits(client, file_db, monkeypatch, known_key):
    from nodvard_deck.api.v1 import host_access

    headers = await _owner(client)
    host_id, credential_id = await _host_for_update(client, headers)
    keys = {"ssh-ed25519": "SHA256:aktuell"} if known_key else {}
    if known_key:
        async with file_db.begin() as session:
            session.add(KnownHostKey(host_id=host_id, key_type="ssh-ed25519", fingerprint=keys["ssh-ed25519"]))
    monkeypatch.setattr(host_access, "root_helpers_for", lambda host: [SHIELD])
    waiting = asyncio.Event()
    resume = asyncio.Event()
    checked_out = []

    async def wait_for_ssh(*args, **kwargs):
        checked_out.append(get_engine().pool.checkedout())
        waiting.set()
        await resume.wait()
        return ssh.HostKeyReport("ssh-ed25519", "SHA256:gesehen", "new")

    class Connection:
        async def run(self, *args, **kwargs):
            await wait_for_ssh()
            return SimpleNamespace(exit_status=0, stdout=host_setup.SETUP_STARTED, stderr="")

        def close(self):
            pass

        async def wait_closed(self):
            pass

    async def connect(**kwargs):
        assert get_engine().pool.checkedout() == 0
        kwargs["client_factory"]()
        return Connection()

    monkeypatch.setattr(ssh.asyncssh, "connect", connect)
    monkeypatch.setattr(ssh, "inspect_host_key", wait_for_ssh)
    target = {"address": "127.0.0.1", "port": 22, "known_keys": keys, "credential_id": credential_id, "username": "testuser"}
    request = asyncio.create_task(_update_request(client, headers, host_id, target))
    try:
        await asyncio.wait_for(waiting.wait(), timeout=5)
    finally:
        resume.set()
        response = await request
    assert response.status_code == 200, response.text
    assert response.json()[0]["updated"] is known_key
    assert checked_out == [0]


@needs_sh
def test_helper_update_fails_if_standard_user_cannot_access_the_script(tmp_path):
    folder = tmp_path / "usr-local-lib" / "nodvard-deck"
    bin_dir, _, helper_dir, captured = _helper_sandbox(tmp_path, stat_values={("%a", str(folder)): "700"})
    helper_dir.mkdir(parents=True, mode=0o700)
    old_mode = helper_dir.stat().st_mode
    installed = helper_dir / "shield-root"
    installed.write_text(SHIELD.text)
    rule = captured / "nodvard_shield_deck"
    old_rule = host_setup.helper_rule(USER, SHIELD, str(helper_dir))
    rule.write_text(old_rule)
    _stub(bin_dir / "runuser", '''shift 3
case "$1" in
  test) case "$2" in -r|-w|-x) exit 1;; esac;;
esac
exec "$@"
''')
    new = _helper(SHIELD.ext_id, 2)
    script = host_setup.build_helper_update_script(USER, [new], helper_dir=str(helper_dir))

    done = _run(script.replace("/etc/sudoers.d/", f"{captured}/"), bin_dir)

    assert done.returncode != 0, done.stdout + done.stderr
    assert "lesen und ausführen" in done.stdout
    assert "wiederhergestellt" in done.stdout
    assert installed.read_text() == SHIELD.text
    assert rule.read_text() == old_rule
    assert helper_dir.stat().st_mode == old_mode


@needs_sh
def test_helper_update_rejects_modified_content(tmp_path):
    bin_dir, _, helper_dir, captured = _helper_sandbox(tmp_path)
    script = host_setup.build_helper_update_script(USER, [replace(SHIELD, sha256="0" * 64)], helper_dir=str(helper_dir))
    done = _run(script.replace("/etc/sudoers.d/", f"{captured}/"), bin_dir)
    assert done.returncode != 0
    assert not (helper_dir / "shield-root").exists()
    assert not list(captured.iterdir())


@pytest.mark.asyncio
async def test_bulk_helper_update_uses_each_server_without_repeating_setup(
    client, db_session, local_ssh_server, monkeypatch,
):
    from nodvard_deck.api.v1 import host_access, overview

    _, port, *_ = local_ssh_server
    headers = await _owner(client)
    ids = [await _host_with_login(client, headers, port)]
    other = (await client.post("/api/v1/hosts", headers=headers, json={"name": "zweiter", "address": "127.0.0.1"})).json()
    ids.append(other["id"])
    response = await client.post(f"/api/v1/hosts/{ids[1]}/credentials", headers=headers, json={
        "kind": "ssh_password", "username": "testuser", "port": port, "secret_value": "test-password-123",
    })
    assert response.status_code == 201
    keys = await ssh.load_known_fingerprints(db_session, ids[0])
    db_session.add(KnownHostKey(host_id=ids[1], key_type="ssh-ed25519", fingerprint=keys["ssh-ed25519"]))
    for host_id in ids:
        await helper_hints.record(db_session, host_id, {SHIELD.ext_id: SHIELD.version})
    await db_session.commit()
    calls = []
    monkeypatch.setattr(host_access, "root_helpers_for", lambda host: [SHIELD])
    monkeypatch.setattr(overview, "root_helpers_for", lambda host: [SHIELD])
    response = await client.get("/api/v1/overview", headers=headers)
    assert response.status_code == 200
    targets = {hint["host_id"]: hint["update_target"] for hint in response.json()["helper_hints"]}
    for host_id in ids:
        response = await client.get(f"/api/v1/hosts/{host_id}/credentials", headers=headers)
        credential = response.json()[0]
        assert targets[host_id] == {
            "address": "127.0.0.1", "port": port, "known_keys": keys,
            "credential_id": credential["id"], "username": credential["username"],
        }

    async def run(session, **kw):
        calls.append(kw)
        if kw["host"].id == ids[0]:
            raise one_time_password.PasswordUseError("wrong_password")
        stdout = "\n".join((
            host_setup.SETUP_STARTED,
            f"Hilfsskript {SHIELD.ext_id}-root (Version {SHIELD.version}) eingerichtet, mit eigener sudo-Regel.",
            host_setup.KEY_ADDED,
            f"{host_setup.STATE_MARK} after {'0' * 64} 644 root /home/test/.ssh/authorized_keys",
        ))
        return one_time_password.RemoteResult(0, stdout, "", frozenset({"started"}), kw["extract"](stdout))

    monkeypatch.setattr(host_access.one_time_password, "run_once", run)
    response = await client.post("/api/v1/hosts/helpers/update", headers=headers, json={
        "host_ids": ids, "targets": targets, "login_user": "root", "password": "nur-einmal-123", "sudo_password_same": False,
    })
    assert response.status_code == 200, response.text
    results = response.json()
    assert [(r["host_id"], r["updated"]) for r in results] == [(ids[0], False), (ids[1], True)]
    assert results[1]["detail"] == "Hilfsskripte aktualisiert."
    assert [c["host"].id for c in calls] == ids
    assert all("authorized_keys" not in c["command"] and "useradd" not in c["command"] for c in calls)
    assert "nur-einmal-123" not in response.text
    host = await db_session.get(Host, ids[1], populate_existing=True)
    record = host.host_metadata["setup_run"]
    assert record["actions"] == []
    assert record["files"] == {}
    rule = host_setup.helper_rule("testuser", SHIELD)
    assert record["sudoers"] == {"/etc/sudoers.d/nodvard_shield_testuser": sha256(rule.encode()).hexdigest()}


@pytest.mark.asyncio
@pytest.mark.parametrize("example_note", [None, "Beispiel für ein veraltetes Hilfsskript"])
async def test_overview_combines_helper_updates_and_neutral_expiry_titles(client, db_session, monkeypatch, example_note):
    from nodvard_deck.api.v1 import overview

    headers = await _owner(client)
    host_id, credential_id = await _host_for_update(client, headers)
    await helper_hints.record(db_session, host_id, {SHIELD.ext_id: SHIELD.version})
    db_session.add(Notification(
        title="Zugang abgelaufen: Interner Zugang", body="Interner Zugang", severity="warning",
        payload={"tags": ["warning", "key"]},
    ))
    await db_session.commit()
    monkeypatch.setattr(overview, "root_helpers_for", lambda host: [SHIELD])
    current_hints = helper_hints.current_hints

    async def hints_with_note(*args):
        return [replace(hint, example_note=example_note) for hint in await current_hints(*args)]

    monkeypatch.setattr(helper_hints, "current_hints", hints_with_note)

    response = await client.get("/api/v1/overview", headers=headers)

    assert response.status_code == 200, response.text
    body = response.json()
    assert [item["title"] for item in body["attention"]] == ["Zugang abgelaufen"]
    (hint,) = body["helper_hints"]
    assert hint["host_id"] == host_id
    assert hint["example_note"] == example_note
    assert hint["update_target"] == {
        "address": "127.0.0.1", "port": 22, "known_keys": {},
        "credential_id": credential_id, "username": "testuser",
    }
    assert body["helper_update_attempts_remaining"] == one_time_password.ATTEMPTS_PER_USER


@pytest.mark.asyncio
async def test_overview_shows_the_current_password_attempt_budget(client, db_session, monkeypatch):
    headers = await _owner(client)
    user_id = await db_session.scalar(select(User.id).where(User.username == "owner1"))
    now = 1000
    monkeypatch.setattr(rate_limit, "_now", lambda: now)

    async def remaining():
        response = await client.get("/api/v1/overview", headers=headers)
        assert response.status_code == 200
        return response.json()["helper_update_attempts_remaining"]

    for i in range(one_time_password.ATTEMPTS_PER_USER):
        assert await remaining() == one_time_password.ATTEMPTS_PER_USER - i
        one_time_password.claim_attempt(address=f"test{i}.example", port=22, user_id=user_id)
    assert await remaining() == 0
    now += one_time_password.ATTEMPT_WINDOW_S
    assert await remaining() == one_time_password.ATTEMPTS_PER_USER


@pytest.mark.asyncio
@pytest.mark.parametrize("permissions", [("hosts.write",), ("hosts.execute",)])
async def test_bulk_helper_update_needs_write_and_execute(client, db_session, permissions, monkeypatch):
    from nodvard_deck.api.v1 import host_access

    await _owner(client)

    async def forbidden(*args, **kwargs):
        pytest.fail("Ohne beide Rechte darf kein Passwort gesendet werden.")

    monkeypatch.setattr(host_access.one_time_password, "run_once", forbidden)
    token = await _user_token(client, db_session, "eingeschraenkt", permissions=permissions)
    response = await client.post("/api/v1/hosts/helpers/update", headers={"Authorization": f"Bearer {token}"}, json={
        "host_ids": ["server"], "password": "nur-einmal-123",
    })
    assert response.status_code == 403
