"""Ergebnisse je Gast aus dem Protokoll eines VZDump-Sammellaufs."""

from __future__ import annotations

import asyncio
from unittest.mock import AsyncMock

import pytest
from test_ext_backups import (  # noqa: F401
    _FRESH,
    _auth_header,
    ext_backups_src,
    _backup_notifications,
    _cleanup_sys_path,
    _make_recent,
    _run_backup_watch,
    _setup_backups,
    mock_backup_api as mock_backup_api,  # noqa: PLC0414
)

UPID = "UPID:pve2:0001A2B4:00C0FFEF:6703F1A1:vzdump::root@pam:"
OLDER = "UPID:pve2:0001A2B3:00C0FFEE:6703F1A0:vzdump::root@pam:"


def _group_job(state, selection):
    state["jobs"] = [{
        "id": "nightly", "node": "pve2", "storage": "backup-pve1",
        "schedule": "daily", "enabled": 1, **selection,
    }]
    state["resources"] = [
        {"vmid": 100, "node": "pve2", "type": "qemu", "pool": "daily"},
        {"vmid": 102, "node": "pve2", "type": "lxc", "pool": "daily"},
        {"vmid": 103, "node": "pve2", "type": "qemu", "pool": "daily"},
    ]
    state["tasks"] = [
        {"upid": UPID, "node": "pve2", "type": "vzdump", "id": "", "user": "root@pam",
         "status": "job errors", "starttime": 5000, "endtime": 5600},
        {"upid": OLDER, "node": "pve2", "type": "vzdump", "id": "", "user": "root@pam",
         "status": "OK", "starttime": 1000, "endtime": 1600},
    ]
    state["logs"] = {UPID: [
        "INFO: starting new backup job: vzdump 100 102 103 --storage backup-pve1 --mode snapshot",
        "INFO: Starting Backup of VM 100 (qemu)",
        "INFO: Backup started at 2026-11-14 02:00:00",
        "WARN: guest-agent is not running",
        "INFO: Finished Backup of VM 100 (00:03:20)",
        "INFO: Starting Backup of VM 102 (lxc)",
        "ERROR: Backup of VM 102 failed - unable to acquire lock '/run/lock/lxc/pve-config-102.lock' - got timeout",
        "INFO: Starting Backup of VM 103 (qemu)",
        "ERROR: interrupted by signal",
        "TASK ERROR: job errors",
    ]}
    _make_recent(state)


async def _jobs(client, headers):
    response = await client.get("/api/v1/ext/backups/jobs", headers=headers)
    assert response.status_code == 200, response.text
    return {row["vmid"]: row for row in response.json()}


@pytest.mark.parametrize(
    ("connection", "job_id", "vmid"),
    [
        ("pve2", "job1", "100"),
        ("cluster--west", "nightly", "100"),
        ("cluster", "west--nightly", "100"),
        ("cluster", "-nightly-", "100"),
        ("~x", "a", "1"),
    ],
)
def test_job_reference_round_trips_unambiguously(ext_backups_src, connection, job_id, vmid):
    from nodvard_deck_ext_backups.capabilities import _job_ref, _parse_job_ref

    assert _parse_job_ref(_job_ref(connection, job_id, vmid)) == (connection, job_id, vmid)


def test_manipulated_job_id_never_points_at_another_connection(ext_backups_src):
    from nodvard_deck_ext_backups.capabilities import _job_ref, _parse_job_ref

    ref = _job_ref("cluster", "west--nightly", "100")

    assert ref != _job_ref("cluster--west", "nightly", "100")
    assert _parse_job_ref(ref)[0] == "cluster"


def test_new_references_never_contain_the_old_separator(ext_backups_src):
    from nodvard_deck_ext_backups.capabilities import _job_ref

    assert "--" not in _job_ref("cluster--west", "-a--b-", "100")


@pytest.mark.parametrize("ref", ["", "nope", "j2zz", "j2" + b"[1,2,3]".hex(), "2" + b'["a","b","c"]'.hex(), "a--b"])
def test_invalid_job_references_are_rejected(ext_backups_src, ref):
    from nodvard_deck_ext_backups.capabilities import _parse_job_ref

    with pytest.raises(ValueError):
        _parse_job_ref(ref)


def test_old_job_reference_of_an_open_page_still_parses(ext_backups_src):
    from nodvard_deck_ext_backups.capabilities import _parse_job_ref

    assert _parse_job_ref("pve2--backup-1a2b-3c--100") == ("pve2", "backup-1a2b-3c", "100")


def test_watch_state_keys_keep_connections_apart(ext_backups_src):
    from nodvard_deck_ext_backups.watch import _key_connection, age_key
    from nodvard_deck_ext_backups.capabilities import _job_ref

    assert _key_connection(_job_ref("cluster--west", "nightly", "100")) == "cluster--west"
    assert _key_connection(age_key("~2d", "100")) == "~2d"
    assert age_key("~2d", "100") != age_key("-", "100")


@pytest.mark.asyncio
@pytest.mark.parametrize("selection", [{"vmid": "100,102,103"}, {"all": 1}, {"pool": "daily"}])
async def test_group_failure_belongs_only_to_the_failed_guest(
    client, db_session, test_settings, mock_backup_api, selection,
):
    base_url, state = mock_backup_api
    _group_job(state, selection)
    token = await _setup_backups(client, db_session, test_settings, base_url)
    headers = _auth_header(token)

    jobs = await _jobs(client, headers)
    assert {vmid: job["last_status"] for vmid, job in jobs.items()} == {
        "100": "ok", "102": "failed", "103": "job_error",
    }
    assert jobs["100"]["last_ok_at"] == _FRESH + 5600
    assert jobs["102"]["last_ok_at"] == jobs["103"]["last_ok_at"] == _FRESH + 1600
    assert state["log_reads"] == [("pve2", UPID, "5000")]

    for vmid, status in [("100", "ok"), ("102", "failed"), ("103", "job_error")]:
        ref = jobs[vmid]["job_ref"]
        history = await client.get(f"/api/v1/ext/backups/jobs/{ref}/history", headers=headers)
        assert history.status_code == 200, history.text
        assert [run["status"] for run in history.json()] == [status, "ok"]
        cause = await client.get(f"/api/v1/ext/backups/jobs/{ref}/failure?upid={UPID}", headers=headers)
        if vmid == "102":
            assert cause.status_code == 200, cause.text
            assert cause.json()["key"] == "locked"
        else:
            assert cause.status_code == 404, cause.text

    assert (await _run_backup_watch())["notified"] == 1
    assert await _backup_notifications(db_session) == [("critical", "Backup fehlgeschlagen: VM 102")]
    assert (await _run_backup_watch())["notified"] == 0
    assert len(state["log_reads"]) == 1


@pytest.mark.asyncio
@pytest.mark.parametrize("log_status, lines", [
    (403, []),
    (500, []),
    (None, []),
    (None, ["ERROR: could not activate storage 'nas': mount error", "TASK ERROR: job errors"]),
    (None, ["INFO: Starting Backup of VM 100 (qemu)", "ERROR: write error - Broken pipe"]),
])
async def test_group_error_without_guest_result_is_unclear(
    client, db_session, test_settings, mock_backup_api, log_status, lines,
):
    base_url, state = mock_backup_api
    _group_job(state, {"vmid": "100,102,103"})
    state["logs"][UPID] = lines
    state["log_status"] = log_status
    token = await _setup_backups(client, db_session, test_settings, base_url)
    headers = _auth_header(token)

    jobs = await _jobs(client, headers)
    assert {job["last_status"] for job in jobs.values()} == {"job_error"}
    assert {job["last_ok_at"] for job in jobs.values()} == {_FRESH + 1600}
    assert len(state["log_reads"]) == 1
    assert (await _run_backup_watch())["notified"] == 0
    assert await _backup_notifications(db_session) == []
    ref = jobs["100"]["job_ref"]
    history = await client.get(f"/api/v1/ext/backups/jobs/{ref}/history", headers=headers)
    assert history.json()[0]["status"] == "job_error"
    assert history.json()[0]["log_readable"] is (log_status is None)

    widget = (await client.get("/api/v1/ext/backups/widgets/summary", headers=headers)).json()["data"]
    assert {(row["last_status_label"], row["tone"]) for row in widget} == {
        ("Job mit Fehlern, Gast unklar", "warn"),
    }
    assert len(state["log_reads"]) == 1


@pytest.mark.asyncio
@pytest.mark.parametrize(("line_number", "page_error"), [(5000, False), (5001, False), (5001, True)])
@pytest.mark.parametrize(("result", "expected"), [
    ("INFO: Finished Backup of VM 100 (00:00:02)", "ok"),
    ("ERROR: Backup of VM 100 failed - unable to acquire lock", "failed"),
])
async def test_history_uses_only_the_read_lines(
    client, db_session, test_settings, mock_backup_api, line_number, page_error, result, expected,
):
    base_url, state = mock_backup_api
    _group_job(state, {"vmid": "100,102"})
    state["logs"][UPID] = ["INFO: backup progress"] * (line_number - 1) + [result]
    state["log_page_error"] = page_error
    token = await _setup_backups(client, db_session, test_settings, base_url)

    response = await client.get(
        "/api/v1/ext/backups/jobs/primary--nightly--100/history",
        headers=_auth_header(token), params={"upid": UPID},
    )

    assert response.status_code == 200, response.text
    (run,) = response.json()
    assert run["status"] == ("job_error" if page_error else expected)
    assert run["log_readable"] is True
    assert run["coverage_note"] == (
        "Weitere Einträge waren nicht abrufbar. Nur 5000 von 5001 Protokollzeilen gelesen." if page_error else None
    )
    expected_starts = [0] if line_number == 5000 else [0, 5000]
    assert state["log_starts"] == expected_starts
    assert state["log_reads"] == [("pve2", UPID, "5000")] * len(expected_starts)


@pytest.mark.asyncio
async def test_selected_history_run_retries_a_failed_log_read(client, db_session, test_settings, mock_backup_api):
    base_url, state = mock_backup_api
    _group_job(state, {"vmid": "100,102"})
    state["log_status"] = 500
    token = await _setup_backups(client, db_session, test_settings, base_url)
    path = "/api/v1/ext/backups/jobs/primary--nightly--100/history"
    headers = _auth_header(token)

    history = await client.get(path, headers=headers)
    assert history.status_code == 200, history.text
    assert history.json()[0]["status"] == "job_error"
    assert state["log_reads"] == [("pve2", UPID, "5000")]
    del state["log_status"]

    # Der normale Verlauf nutzt den Cache, eine Einzelprüfung kann sofort erneut lesen.
    history = await client.get(path, headers=headers)
    assert history.status_code == 200, history.text
    assert history.json()[0]["status"] == "job_error"
    assert state["log_reads"] == [("pve2", UPID, "5000")]

    for _ in range(2):
        response = await client.get(path, headers=headers, params={"upid": UPID})
        assert response.status_code == 200, response.text
        (run,) = response.json()
        assert run["status"] == "ok"
        assert run["log_readable"] is True
        assert state["log_reads"] == [("pve2", UPID, "5000")] * 2


@pytest.mark.asyncio
async def test_group_logs_stop_after_the_first_success(
    client, db_session, test_settings, mock_backup_api,
):
    base_url, state = mock_backup_api
    _group_job(state, {"vmid": "100,102,103"})
    state["tasks"].append({
        "upid": "UPID:pve2:0001A2B2:00C0FFED:6703F19F:vzdump::root@pam:",
        "node": "pve2", "type": "vzdump", "id": "", "status": "job errors",
        "starttime": 500, "endtime": 900,
    })
    token = await _setup_backups(client, db_session, test_settings, base_url)

    await _jobs(client, _auth_header(token))

    assert state["log_reads"] == [("pve2", UPID, "5000")]


@pytest.mark.asyncio
async def test_group_logs_stop_after_each_guest_succeeded_in_a_failed_job(
    client, db_session, test_settings, mock_backup_api,
):
    base_url, state = mock_backup_api
    _group_job(state, {"vmid": "100,102"})
    state["tasks"] = [
        {"upid": f"UPID:pve2:{i:08X}:00C0FFEF:6703F1A1:vzdump::root@pam:",
         "node": "pve2", "type": "vzdump", "id": "",
         "status": "job errors", "starttime": 5000 - i * 10, "endtime": 5005 - i * 10}
        for i in range(500)
    ]
    state["logs"] = {
        task["upid"]: [
            f"INFO: Finished Backup of VM {100 if i % 2 == 0 else 102} (00:00:02)",
            f"ERROR: Backup of VM {102 if i % 2 == 0 else 100} failed - locked",
        ]
        for i, task in enumerate(state["tasks"])
    }
    _make_recent(state)
    token = await _setup_backups(client, db_session, test_settings, base_url)
    headers = _auth_header(token)

    for _ in range(2):
        jobs = await _jobs(client, headers)
        assert jobs["100"]["last_status"] == "ok"
        assert jobs["102"]["last_status"] == "failed"
        assert jobs["100"]["last_ok_at"] == _FRESH + 5005
        assert jobs["102"]["last_ok_at"] == _FRESH + 4995
        assert state["log_reads"] == [("pve2", task["upid"], "5000") for task in state["tasks"][:2]]


@pytest.mark.asyncio
@pytest.mark.usefixtures("ext_backups_src")
async def test_history_limits_group_log_reads_and_keeps_all_runs(
    client, db_session, test_settings, mock_backup_api, monkeypatch,
):
    from nodvard_deck_ext_backups import capabilities

    monkeypatch.setattr(capabilities, "GROUP_LOG_LIMIT", 2)
    base_url, state = mock_backup_api
    _group_job(state, {"vmid": "100,102"})
    state["tasks"][0]["status"] = "OK"
    state["tasks"] += [
        {**state["tasks"][0], "upid": f"UPID:pve2:{i:08X}:00C0FFEF:6703F1A1:vzdump::root@pam:",
         "status": "job errors", "starttime": _FRESH + 900 - i * 100}
        for i in range(3)
    ]
    state["logs"].update({task["upid"]: ["INFO: Finished Backup of VM 100 (00:00:02)"] for task in state["tasks"][2:]})
    token = await _setup_backups(client, db_session, test_settings, base_url)
    headers = _auth_header(token)

    for _ in range(2):
        response = await client.get("/api/v1/ext/backups/jobs/primary--nightly--100/history", headers=headers)

        assert response.status_code == 200, response.text
        assert state["log_reads"] == [("pve2", task["upid"], "5000") for task in state["tasks"][2:4]]
        assert [(run["upid"], run["status"]) for run in response.json()] == [
            (task["upid"], "ok") for task in state["tasks"][:4]
        ] + [(state["tasks"][4]["upid"], "job_error")]
        assert [run["upid"] for run in response.json() if run.get("log_unchecked")] == [state["tasks"][4]["upid"]]


@pytest.mark.asyncio
@pytest.mark.usefixtures("ext_backups_src")
@pytest.mark.parametrize(("vmid", "log_status", "expected"), [
    ("100", None, "ok"),
    ("102", None, "failed"),
    ("103", None, "job_error"),
    ("100", 403, "job_error"),
    ("100", None, None),
])
async def test_history_checks_only_the_selected_group_log(
    client, db_session, test_settings, mock_backup_api, monkeypatch, vmid, log_status, expected,
):
    from nodvard_deck_ext_backups import capabilities

    monkeypatch.setattr(capabilities, "GROUP_LOG_LIMIT", 1)
    base_url, state = mock_backup_api
    _group_job(state, {"vmid": "100,102,103"})
    state["tasks"][1].update(status="job errors", starttime=_FRESH + 6000, endtime=_FRESH + 6600)
    state["logs"][OLDER] = ["TASK ERROR: job errors"]
    state["log_status"] = log_status
    token = await _setup_backups(client, db_session, test_settings, base_url)
    headers = _auth_header(token)
    path = f"/api/v1/ext/backups/jobs/primary--nightly--{vmid}/history"

    history = await client.get(path, headers=headers)
    assert history.status_code == 200, history.text
    assert [run["upid"] for run in history.json() if run.get("log_unchecked")] == [UPID]
    assert state["log_reads"] == [("pve2", OLDER, "5000")]

    upid = UPID if expected is not None else "nicht-vorhanden"
    response = await client.get(path, headers=headers, params={"upid": upid})
    assert response.status_code == 200, response.text
    if expected is None:
        assert response.json() == []
        assert state["log_reads"] == [("pve2", OLDER, "5000")]
    else:
        (run,) = response.json()
        assert run["upid"] == UPID
        assert run["status"] == expected
        assert run["log_readable"] is (log_status is None)
        assert "log_unchecked" not in run
        assert state["log_reads"] == [("pve2", OLDER, "5000"), ("pve2", UPID, "5000")]


@pytest.mark.asyncio
@pytest.mark.usefixtures("ext_backups_src")
@pytest.mark.parametrize(("lines", "status"), [
    (["INFO: Finished Backup of VM 100 (00:00:02)"], "ok"),
    (["ERROR: Backup of VM 100 failed - locked"], "failed"),
    ([], "job_error"),
])
async def test_history_keeps_a_log_read_success_when_a_parallel_read_fails(lines, status):
    from nodvard_deck_ext_backups.capabilities import ProxmoxBackupProvider
    from nodvard_deck_ext_backups.connector import (
        ProxmoxBackupApiError,
        ProxmoxBackupConnector,
        ReadResult,
    )

    state = {"backup_files": {}}
    _group_job(state, {"vmid": "100,102"})
    connector = AsyncMock(spec=ProxmoxBackupConnector)
    connector.list_tasks.return_value = ReadResult(state["tasks"][:1])
    connector.list_jobs.return_value = state["jobs"]
    provider = ProxmoxBackupProvider(None, AsyncMock(return_value={"primary": connector}))
    job = "primary--nightly--100"
    error = ProxmoxBackupApiError("Protokoll nicht lesbar", status_code=403)
    connector.task_log.side_effect = error
    (initial,) = await provider.job_history(job)
    assert initial["log_readable"] is False

    pending = asyncio.Queue()

    async def read_log(node, upid, *, deadline=None):
        reply = asyncio.get_running_loop().create_future()
        pending.put_nowait(reply)
        return await reply

    connector.task_log.side_effect = read_log
    checking = asyncio.create_task(provider.job_history(job, upid=UPID))
    try:
        checked = await asyncio.wait_for(pending.get(), timeout=2)
        opening = asyncio.create_task(provider.job_history(job))
        try:
            opened = await asyncio.wait_for(pending.get(), timeout=2)
            checked.set_result(lines)
            (selected,) = await checking
            opened.set_exception(error)
            assert await opening == [selected]
        finally:
            opening.cancel()
            await asyncio.gather(opening, return_exceptions=True)
    finally:
        checking.cancel()
        await asyncio.gather(checking, return_exceptions=True)

    assert selected["log_readable"] is True
    assert selected["status"] == status
    assert await provider.job_history(job) == [selected]
    assert connector.task_log.await_count == 3


@pytest.mark.asyncio
@pytest.mark.parametrize(
    ("requested", "expected", "reads"),
    [(None, UPID, [UPID]), (OLDER, OLDER, [OLDER]), ("nicht-vorhanden", None, [])],
)
async def test_failure_reads_only_the_needed_group_logs(
    client, db_session, test_settings, mock_backup_api, requested, expected, reads,
):
    base_url, state = mock_backup_api
    _group_job(state, {"vmid": "100,102,103"})
    state["tasks"][1]["status"] = "job errors"
    state["logs"][OLDER] = ["ERROR: Backup of VM 102 failed - unable to acquire lock"]
    state["tasks"].append({
        **state["tasks"][1],
        "upid": "UPID:pve2:0001A2B2:00C0FFED:6703F19F:vzdump::root@pam:",
        "starttime": _FRESH + 500,
    })
    token = await _setup_backups(client, db_session, test_settings, base_url)

    response = await client.get(
        "/api/v1/ext/backups/jobs/primary--nightly--102/failure",
        headers=_auth_header(token),
        params={"upid": requested} if requested is not None else {},
    )

    if expected is None:
        assert response.status_code == 404, response.text
    else:
        assert response.status_code == 200, response.text
        assert response.json()["upid"] == expected
    assert state.get("log_reads", []) == [("pve2", upid, "5000") for upid in reads]


@pytest.mark.asyncio
@pytest.mark.parametrize(("task_count", "older_single_failure"), [(16, False), (17, False), (17, True)])
async def test_failure_limits_group_log_reads_without_losing_explicit_runs(
    client, db_session, test_settings, mock_backup_api, task_count, older_single_failure,
):
    base_url, state = mock_backup_api
    _group_job(state, {"vmid": "100,102"})
    state["tasks"] = [
        {**state["tasks"][0], "upid": f"UPID:pve2:{i:08X}:00C0FFEF:6703F1A1:vzdump::root@pam:",
         "starttime": _FRESH + 5000 - i}
        for i in range(task_count)
    ]
    older = state["tasks"][-1]["upid"]
    state["logs"] = {task["upid"]: ["INFO: Finished Backup of VM 100 (00:00:02)"] for task in state["tasks"]}
    if task_count > 16:
        state["logs"][older] = ["ERROR: Backup of VM 100 failed - unable to acquire lock"]
    if older_single_failure:
        state["tasks"].append({
            **state["tasks"][-1], "upid": "UPID:pve2:0001A2B3:00C0FFEE:6703F1A0:vzdump:100:root@pam:",
            "id": "100", "status": "write error", "starttime": _FRESH + 1000,
        })
    token = await _setup_backups(client, db_session, test_settings, base_url)
    path = "/api/v1/ext/backups/jobs/primary--nightly--100/failure"
    headers = _auth_header(token)

    response = await client.get(path, headers=headers)

    assert state["log_reads"] == [("pve2", task["upid"], "5000") for task in state["tasks"][:16]]
    if task_count == 16:
        assert response.status_code == 404, response.text
        return
    assert response.status_code == 409, response.text
    assert "Suche ist unvollständig" in response.json()["detail"]

    selected = await client.get(path, headers=headers, params={"upid": older})

    assert selected.status_code == 200, selected.text
    assert selected.json()["upid"] == older
    assert state["log_reads"][16:] == [("pve2", older, "5000")]


@pytest.mark.asyncio
@pytest.mark.parametrize("view", ["history", "failure", "failure?upid=" + OLDER])
async def test_two_group_errors_preserve_the_success_of_the_same_guest(
    client, db_session, test_settings, mock_backup_api, view,
):
    base_url, state = mock_backup_api
    _group_job(state, {"vmid": "100,102,103"})
    state["tasks"][1]["status"] = "job errors"
    state["logs"][OLDER] = [
        "INFO: Finished Backup of VM 100 (00:00:20)",
        "ERROR: Backup of VM 103 failed - unable to acquire lock",
        "TASK ERROR: job errors",
    ]
    token = await _setup_backups(client, db_session, test_settings, base_url)
    headers = _auth_header(token)
    ref = (await _jobs(client, headers))["100"]["job_ref"]
    response = await client.get(f"/api/v1/ext/backups/jobs/{ref}/{view}", headers=headers)

    if view == "history":
        assert response.status_code == 200, response.text
        assert [(run["upid"], run["status"]) for run in response.json()] == [(UPID, "ok"), (OLDER, "ok")]
    else:
        assert response.status_code == 404, response.text


@pytest.mark.asyncio
async def test_group_log_failure_before_guest_start_has_an_explicit_vmid(
    client, db_session, test_settings, mock_backup_api,
):
    base_url, state = mock_backup_api
    _group_job(state, {"vmid": "100,102,103"})
    state["logs"][UPID] = [
        "ERROR: Backup of VM 100 failed - Configuration file 'nodes/pve2/qemu-server/100.conf' does not exist",
        "INFO: Starting Backup of VM 102 (lxc)",
        "INFO: Finished Backup of VM 102 (00:00:20)",
        "TASK ERROR: job errors",
    ]
    token = await _setup_backups(client, db_session, test_settings, base_url)
    jobs = await _jobs(client, _auth_header(token))
    assert {vmid: job["last_status"] for vmid, job in jobs.items()} == {
        "100": "failed", "102": "ok", "103": "job_error",
    }


@pytest.mark.asyncio
async def test_group_log_is_not_needed_for_running_or_successful_tasks(
    client, db_session, test_settings, mock_backup_api,
):
    base_url, state = mock_backup_api
    _group_job(state, {"vmid": "100,102,103"})
    state["tasks"][0].pop("endtime")
    token = await _setup_backups(client, db_session, test_settings, base_url)
    headers = _auth_header(token)
    assert {job["last_status"] for job in (await _jobs(client, headers)).values()} == {"running"}
    state["tasks"][0].update({"status": "WARNINGS: 1", "endtime": _FRESH + 5600})
    assert {job["last_status"] for job in (await _jobs(client, headers)).values()} == {"ok"}
    assert state.get("log_reads", []) == []
    state["tasks"][0]["status"] = "job errors"
    jobs = await _jobs(client, headers)
    assert jobs["100"]["last_status"] == "ok"
    assert jobs["102"]["last_status"] == "failed"
    assert len(state["log_reads"]) == 1
