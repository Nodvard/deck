"""Große Task-Verläufe und Sammelprotokolle."""

from __future__ import annotations

import asyncio
import json
from types import SimpleNamespace
from unittest.mock import AsyncMock

import pytest
from test_ext_backups import (  # noqa: F401
    _FRESH,
    _auth_header,
    _backup_notifications,
    _cleanup_sys_path,
    _make_recent,
    _run_backup_watch,
    _setup_backups,
    ext_backups_src,
    mock_backup_api,
)
from test_ext_backups_group_tasks import OLDER, UPID, _group_job, _jobs


@pytest.mark.asyncio
async def test_history_and_last_success_beyond_500_tasks(client, db_session, test_settings, mock_backup_api):  # noqa: F811
    base_url, state = mock_backup_api
    state["tasks"] = [
        {"upid": f"UPID:pve2:{i}", "node": "pve2", "type": "vzdump", "id": "102",
         "status": "OK", "starttime": 2000 + i, "endtime": 2001 + i}
        for i in range(601)
    ] + [{"upid": "UPID:pve2:old", "node": "pve2", "type": "vzdump", "id": "100",
          "status": "OK", "starttime": 1000, "endtime": 1600}]
    _make_recent(state)
    state["task_page_size"] = 200
    token = await _setup_backups(client, db_session, test_settings, base_url)
    headers = _auth_header(token)

    jobs = await _jobs(client, headers)
    assert jobs["100"]["last_ok_at"] == _FRESH + 1600
    assert jobs["100"]["last_status"] == "ok"
    response = await client.get(f"/api/v1/ext/backups/jobs/{jobs['102']['job_ref']}/history", headers=headers)
    assert response.status_code == 200
    assert len(response.json()) == 601
    assert "X-Deck-Coverage" not in response.headers
    assert [start for _, start, _ in state["task_reads"]] == [0, 199, 398, 597] * 2


@pytest.mark.asyncio
async def test_group_guest_after_log_line_5000(client, db_session, test_settings, mock_backup_api):  # noqa: F811
    base_url, state = mock_backup_api
    _group_job(state, {"vmid": "100,102,103"})
    state["logs"][UPID] = ["INFO: progress"] * 5001 + state["logs"][UPID]
    token = await _setup_backups(client, db_session, test_settings, base_url)
    headers = _auth_header(token)

    jobs = await _jobs(client, headers)
    assert {vmid: job["last_status"] for vmid, job in jobs.items()} == {
        "100": "ok", "102": "failed", "103": "job_error",
    }
    assert state["log_starts"] == [0, 5000]
    cause = await client.get(f"/api/v1/ext/backups/jobs/{jobs['102']['job_ref']}/failure?upid={UPID}", headers=headers)
    assert cause.status_code == 200
    assert cause.json()["key"] == "locked"
    assert cause.json()["coverage_note"] is None


@pytest.mark.asyncio
@pytest.mark.parametrize(("latest_status", "tone"), [("OK", "warn"), ("job failed", "danger")])
async def test_failed_later_page_keeps_history_and_reports_coverage(
    client, db_session, test_settings, mock_backup_api, latest_status, tone,  # noqa: F811
):
    base_url, state = mock_backup_api
    state["tasks"] = [
        {"upid": f"UPID:pve2:{i}", "node": "pve2", "type": "vzdump", "id": "100",
         "status": "OK", "starttime": 1000 + i, "endtime": 1001 + i}
        for i in range(601)
    ]
    state["tasks"][-1]["status"] = latest_status
    state["task_page_error"] = True
    _make_recent(state)
    token = await _setup_backups(client, db_session, test_settings, base_url)
    headers = _auth_header(token)

    jobs = await _jobs(client, headers)
    note = "Weitere Einträge waren nicht abrufbar. Nur 500 von 601 Backup-Läufen gelesen."
    assert jobs["100"]["coverage_note"] == note
    history = await client.get(f"/api/v1/ext/backups/jobs/{jobs['100']['job_ref']}/history", headers=headers)
    assert history.status_code == 200
    assert len(history.json()) == 500
    assert history.headers["X-Deck-Coverage"] == note
    widget = (await client.get("/api/v1/ext/backups/widgets/summary", headers=headers)).json()["data"]
    assert all(note in row["last_status_label"] for row in widget)
    assert {row["vmid"]: row["tone"] for row in widget} == {"100": tone, "102": "warn"}

    state["tasks"][-1]["status"] = "OK"
    for task in state["tasks"]:
        task["starttime"] -= 30 * 86400
        task["endtime"] -= 30 * 86400
    for files in state["backup_files"].values():
        for row in files:
            row["ctime"] -= 30 * 86400
    assert (await _run_backup_watch())["notified"] == 0
    assert await _backup_notifications(db_session) == []


@pytest.mark.asyncio
@pytest.mark.parametrize("kind", ["memory", "time", "repeated"])
async def test_task_read_budgets_keep_partial_results(ext_backups_src, monkeypatch, kind):  # noqa: F811
    from nodvard_deck_ext_backups import connector

    rows = [{"upid": str(i), "type": "vzdump"} for i in range(2)]

    async def request(_method, path, **kwargs):
        if path == "/nodes":
            return [{"node": "pve"}]
        if kwargs["params"]["start"] and kind == "time":
            await asyncio.Event().wait()
        return {"data": rows, "total": 8}

    api = connector.ProxmoxBackupConnector(SimpleNamespace(), base_url="https://pve", token_id="a", token_secret="b")
    monkeypatch.setattr(api, "_request", request)
    if kind == "memory":
        monkeypatch.setattr(connector, "READ_MAX_BYTES", 1300)
    if kind == "time":
        monkeypatch.setattr(connector, "READ_SECONDS", 0.02)
    result = await api.list_tasks(limit=2)
    expected = 1 if kind == "memory" else 2
    assert len(result) == expected
    if kind == "time":
        assert result.note == "Zeitlimit erreicht. Nur 2 von 8 Backup-Läufen gelesen. Versuch es später erneut."
    elif kind == "memory":
        assert result.note == "Größenlimit erreicht. Nur 1 von 8 Backup-Läufen gelesen."
    else:
        assert result.note and f"{expected} von 8 Backup-Läufen" in result.note


@pytest.mark.asyncio
async def test_task_pages_without_total_reach_the_end(ext_backups_src, monkeypatch):  # noqa: F811
    from nodvard_deck_ext_backups import connector

    rows = [{"upid": str(i)} for i in range(5)]

    async def request(_method, path, **kwargs):
        if path == "/nodes":
            return [{"node": "pve"}]
        start = kwargs["params"]["start"]
        return {"data": rows[start:start + 2]}

    api = connector.ProxmoxBackupConnector(SimpleNamespace(), base_url="https://pve", token_id="a", token_secret="b")
    monkeypatch.setattr(api, "_request", request)
    result = await api.list_tasks()
    assert len(result) == result.loaded == result.total == 5
    assert result.complete and result.note is None


@pytest.mark.asyncio
@pytest.mark.parametrize(("status_code", "note"), [
    (None, "Aufgaben eines Knotens waren nicht abrufbar. Nur 0 Backup-Läufe gelesen."),
    (403, "Zugriff auf die Aufgaben eines Knotens fehlt. Nur 0 Backup-Läufe gelesen. "
          "Gib dem Zugang in Proxmox das Recht Sys.Audit auf dem Knoten."),
])
async def test_unreadable_node_has_unknown_coverage(ext_backups_src, monkeypatch, status_code, note):  # noqa: F811
    from nodvard_deck_ext_backups import connector

    api = connector.ProxmoxBackupConnector(SimpleNamespace(), base_url="https://pve", token_id="a", token_secret="b")
    monkeypatch.setattr(api, "_request", AsyncMock(side_effect=[
        [{"node": "pve"}], connector.ProxmoxBackupApiError("Nicht lesbar", status_code=status_code),
    ]))
    result = await api.list_tasks()
    assert result == []
    assert result.note == note


@pytest.mark.asyncio
async def test_permission_error_on_later_task_page_keeps_read_tasks(ext_backups_src, monkeypatch):  # noqa: F811
    from nodvard_deck_ext_backups import connector

    api = connector.ProxmoxBackupConnector(SimpleNamespace(), base_url="https://pve", token_id="a", token_secret="b")
    monkeypatch.setattr(api, "_request", AsyncMock(side_effect=[
        [{"node": "pve"}], {"data": [{"upid": "first"}], "total": 2},
        connector.ProxmoxBackupApiError("Zugriff verweigert", status_code=403),
    ]))

    tasks = await api.list_tasks(limit=1)

    assert [task["upid"] for task in tasks] == ["first"]
    assert tasks.note == (
        "Zugriff auf die Aufgaben eines Knotens fehlt. Nur 1 von 2 Backup-Läufen gelesen. "
        "Gib dem Zugang in Proxmox das Recht Sys.Audit auf dem Knoten."
    )


@pytest.mark.asyncio
@pytest.mark.parametrize("reverse", [False, True])
async def test_unknown_coverage_with_different_node_errors(ext_backups_src, monkeypatch, reverse):  # noqa: F811
    from nodvard_deck_ext_backups import connector

    nodes = {
        "pve1": connector.ProxmoxBackupApiError("Zugriff verweigert", status_code=403),
        "pve2": connector.ProxmoxBackupApiError("Zeitüberschreitung", code="read_timeout"),
    }

    async def request(_method, path, **_kwargs):
        if path == "/nodes":
            return [{"node": node} for node in sorted(nodes, reverse=reverse)]
        raise nodes[path.split("/")[2]]

    api = connector.ProxmoxBackupConnector(SimpleNamespace(), base_url="https://pve", token_id="a", token_secret="b")
    monkeypatch.setattr(api, "_request", request)
    tasks = await api.list_tasks()

    assert not tasks.complete
    assert tasks.note == "Beim Lesen der Aufgaben sind mehrere Probleme aufgetreten. Nur 0 Backup-Läufe gelesen."
    assert "Sys.Audit" in tasks.coverage_for("pve1").note
    assert tasks.coverage_for("pve2").note.startswith("Zeitlimit erreicht.")


@pytest.mark.asyncio
@pytest.mark.parametrize("error_status", [403, 595])
async def test_watch_reports_and_clears_failure_on_readable_node(
    client, db_session, test_settings, mock_backup_api, error_status,  # noqa: F811
):
    base_url, state = mock_backup_api
    state["jobs"][1]["node"] = "pve1"
    state["jobs"].append({**state["jobs"][0], "id": "cluster-wide", "node": None})
    state["task_node_errors"] = {"pve1": error_status}
    _make_recent(state)
    token = await _setup_backups(client, db_session, test_settings, base_url)

    summary = await client.get("/api/v1/ext/backups/jobs", headers=_auth_header(token))
    by_id = {job["job_id"]: job for job in summary.json()}
    assert not by_id["backup-nextcloud"]["age_incomplete"]
    assert by_id["backup-zabbix"]["age_incomplete"]
    assert not by_id["cluster-wide"]["latest_task_known"]

    assert (await _run_backup_watch())["notified"] == 1
    assert await _backup_notifications(db_session) == [("critical", "Backup fehlgeschlagen: VM 100")]

    state["tasks"][0].update(status="OK")
    assert (await _run_backup_watch())["notified"] == 1
    assert [severity for severity, _ in await _backup_notifications(db_session)] == ["critical", "info"]


@pytest.mark.asyncio
async def test_running_backups_reads_only_active_tasks(ext_backups_src, monkeypatch):  # noqa: F811
    from nodvard_deck_ext_backups import capabilities, connector

    finished = [{"upid": str(i), "type": "vzdump", "id": "101", "endtime": i} for i in range(3)]
    running = {"upid": "running", "type": "vzdump", "id": "100", "starttime": 1}
    reads = []

    async def request(_method, path, *, params=None, **_kwargs):
        if path == "/nodes":
            return [{"node": "pve"}]
        source, start = params["source"], params["start"]
        reads.append((source, start))
        rows = [running] if source == "active" else [*finished, running]
        return {"data": rows[start:start + 2], "total": len(rows)}

    api = connector.ProxmoxBackupConnector(SimpleNamespace(), base_url="https://pve", token_id="a", token_secret="b")
    monkeypatch.setattr(api, "_request", request)
    provider = capabilities.ProxmoxBackupProvider(SimpleNamespace(), AsyncMock(return_value={"lab": api}))

    assert await provider.running_backups() == {
        "running": [{"connection": "lab", "vmid": "100", "started_at": 1}], "errors": [],
    }
    assert reads == [("active", 0)]


@pytest.mark.asyncio
@pytest.mark.parametrize("older", [False, True])
async def test_retry_looks_past_first_page_only_if_needed(ext_backups_src, monkeypatch, older):  # noqa: F811
    from nodvard_deck_ext_backups import capabilities, connector

    job = {"id": "daily", "vmid": "100"}
    tasks = [
        {"upid": str(i), "type": "vzdump", "id": "100" if i == (1 if older else 3) else "102", "starttime": i}
        for i in (3, 2, 1)
    ]
    reads = []

    async def request(_method, path, *, params=None, **_kwargs):
        if path == "/cluster/backup":
            return [job]
        if path == "/cluster/backup/daily":
            return job
        if path == "/cluster/resources":
            return []
        if path == "/nodes":
            return [{"node": "pve"}]
        start = params["start"]
        reads.append(start)
        return {"data": tasks[start:start + 2], "total": len(tasks)}

    api = connector.ProxmoxBackupConnector(SimpleNamespace(), base_url="https://pve", token_id="a", token_secret="b")
    monkeypatch.setattr(api, "_request", request)
    ctx = SimpleNamespace(hosts=SimpleNamespace(list=AsyncMock(return_value=[])))
    provider = capabilities.ProxmoxBackupProvider(ctx, AsyncMock(return_value={"lab": api}))
    monkeypatch.setattr(capabilities.demo, "find_job", AsyncMock(return_value=None))

    retry = await provider.retry(capabilities._job_ref("lab", "daily", "100"))

    assert retry.payload["node"] == "pve"
    if older:
        assert reads[-1] == 1
    else:
        assert reads == [0]


@pytest.mark.asyncio
async def test_changed_task_archive_note_survives_history_and_failure_search(ext_backups_src, monkeypatch):  # noqa: F811
    from nodvard_deck_ext_backups import capabilities, connector

    task = {"upid": "old", "type": "vzdump", "id": "100", "starttime": 1, "endtime": 2, "status": "OK"}
    api = connector.ProxmoxBackupConnector(SimpleNamespace(), base_url="https://pve", token_id="a", token_secret="b")
    provider = capabilities.ProxmoxBackupProvider(SimpleNamespace(), AsyncMock(return_value={"lab": api}))
    monkeypatch.setattr(capabilities.demo, "find_job", AsyncMock(return_value=None))
    replies = [
        [{"id": "daily", "vmid": "100"}], [{"node": "pve"}], {"data": [task]},
        {"data": [{**task, "upid": "new"}], "total": 1},
    ]
    monkeypatch.setattr(api, "_request", AsyncMock(side_effect=replies * 2))
    ref = capabilities._job_ref("lab", "daily", "100")

    history = await provider.job_history(ref)
    assert history[0]["upid"] == "old"
    assert not history.order_known
    assert history.note == "Aufgabenarchiv konnte nicht bestätigt werden. Versuch es später erneut."
    with pytest.raises(connector.ProxmoxBackupApiError, match="Aufgabenarchiv konnte nicht bestätigt werden"):
        await provider.failure_cause(ref, "missing")


@pytest.mark.asyncio
@pytest.mark.parametrize("timestamp", ["starttime", "endtime"])
async def test_task_page_with_non_integer_timestamp_keeps_valid_rows(ext_backups_src, monkeypatch, timestamp):  # noqa: F811
    from nodvard_deck_ext_backups import connector

    first = {"upid": "first", "starttime": 20, "endtime": 21}
    second = {"upid": "second", "starttime": 10, "endtime": 11, timestamp: "10"}
    api = connector.ProxmoxBackupConnector(SimpleNamespace(), base_url="https://pve", token_id="a", token_secret="b")
    monkeypatch.setattr(api, "_request", AsyncMock(side_effect=[
        [{"node": "pve"}], {"data": [first], "total": 2}, {"data": [first, second], "total": 2},
    ]))

    result = await api.list_tasks(limit=1)

    assert [row["upid"] for row in result] == ["first"]
    assert result.note and "1 von 2 Backup-Läufen gelesen" in result.note
    assert not result.latest_known(result[0])


@pytest.mark.asyncio
@pytest.mark.parametrize("changed_anchor", [False, True])
async def test_large_task_pages_check_the_anchor_separately(ext_backups_src, monkeypatch, changed_anchor):  # noqa: F811
    from nodvard_deck_ext_backups import connector

    rows = [{"upid": str(i)} for i in range(3)]
    reads = []

    async def request(_method, path, *, params=None, **_kwargs):
        if path == "/nodes":
            return [{"node": "pve"}]
        start, limit = params["start"], params["limit"]
        reads.append((start, limit))
        if limit > 1:
            raise connector.ProxmoxBackupApiError("Antwort zu groß", code="read_limit")
        page = rows[start:start + limit]
        if changed_anchor and start == 0 and reads.count((0, 1)) > 1:
            page = [{"upid": "replacement"}]
        return {"data": page, "total": len(rows)}

    api = connector.ProxmoxBackupConnector(SimpleNamespace(), base_url="https://pve", token_id="a", token_secret="b")
    monkeypatch.setattr(api, "_request", request)
    tasks = await api.list_tasks(limit=2)
    assert reads.count((0, 1)) == (2 if changed_anchor else 3)
    assert [task["upid"] for task in tasks] == (["0"] if changed_anchor else ["0", "1", "2"])
    assert tasks.complete is not changed_anchor


@pytest.mark.asyncio
async def test_task_size_uses_json_escape_length(ext_backups_src, monkeypatch):  # noqa: F811
    from nodvard_deck_ext_backups import connector

    row = {"upid": "task", "node": "pve", "label": "Sicherung für Köln"}
    api = connector.ProxmoxBackupConnector(SimpleNamespace(), base_url="https://pve", token_id="a", token_secret="b")
    monkeypatch.setattr(api, "_request", AsyncMock(side_effect=[
        [{"node": "pve"}], {"data": [row], "total": 1},
    ]))
    result = await api.list_tasks()
    assert result.complete and result.loaded == 1
    assert result.memory == len(json.dumps(row).encode("ascii")) * 4 + 1024


@pytest.mark.asyncio
async def test_single_row_pagination_detects_removal_after_anchor(ext_backups_src, monkeypatch):  # noqa: F811
    from nodvard_deck_ext_backups import connector

    rows = [{"upid": str(i), "starttime": 3 - i} for i in range(3)]
    reads = []

    async def request(_method, path, *, params=None, **_kwargs):
        if path == "/nodes":
            return [{"node": "pve"}]
        start, limit = params["start"], params["limit"]
        if limit > 1:
            raise connector.ProxmoxBackupApiError("Antwort zu groß", code="read_limit")
        reads.append(start)
        if start == 1 and len(reads) == 3:
            rows.pop(0)
        return {"data": rows[start:start + 1]}

    api = connector.ProxmoxBackupConnector(SimpleNamespace(), base_url="https://pve", token_id="a", token_secret="b")
    monkeypatch.setattr(api, "_request", request)
    tasks = await api.list_tasks(limit=2)
    assert reads == [0, 0, 1, 0]
    assert [task["upid"] for task in tasks] == ["0"]
    assert not tasks.complete and not tasks.latest_known(tasks[0])


@pytest.mark.asyncio
async def test_invalid_task_text_keeps_valid_jobs_and_history(ext_backups_src, monkeypatch):  # noqa: F811
    from nodvard_deck_ext_backups import capabilities, connector

    task = {"upid": "first", "node": "pve", "type": "vzdump", "id": "100",
            "status": "OK", "starttime": 2, "endtime": 3}
    bad_task = {**task, "upid": "second", "id": "102", "node": "\ud800", "starttime": 1}

    async def request(_method, path, **_kwargs):
        if path == "/nodes":
            return [{"node": "pve"}]
        if path == "/cluster/backup":
            return [{"id": "first", "vmid": "100"}, {"id": "second", "vmid": "102"}]
        return {"data": [task, bad_task], "total": 2}

    api = connector.ProxmoxBackupConnector(SimpleNamespace(), base_url="https://pve", token_id="a", token_secret="b")
    monkeypatch.setattr(api, "_request", request)
    ctx = SimpleNamespace(hosts=SimpleNamespace(list=AsyncMock(return_value=[])))
    provider = capabilities.ProxmoxBackupProvider(ctx, AsyncMock(return_value={"lab": api}))
    monkeypatch.setattr(capabilities.demo, "jobs", AsyncMock(return_value=[]))
    monkeypatch.setattr(capabilities.demo, "find_job", AsyncMock(return_value=None))
    first, second = await provider.list_jobs()
    assert json.dumps([first, second], ensure_ascii=False).encode("utf-8")
    assert (first["node"], first["last_status"]) == ("pve", "ok")
    assert second["last_status"] == "unknown"
    assert "1 von 2 Backup-Läufen gelesen" in second["task_coverage_note"]
    assert await provider.job_history(first["job_ref"])
    assert await provider.job_history(second["job_ref"]) == []


@pytest.mark.asyncio
async def test_overlapping_task_pages_are_incomplete(ext_backups_src, monkeypatch):  # noqa: F811
    from nodvard_deck_ext_backups import connector

    api = connector.ProxmoxBackupConnector(SimpleNamespace(), base_url="https://pve", token_id="a", token_secret="b")
    monkeypatch.setattr(api, "_request", AsyncMock(side_effect=[
        [{"node": "pve"}],
        {"data": [{"upid": "0"}, {"upid": "1"}], "total": 4},
        {"data": [{"upid": "1"}, {"upid": "0"}], "total": 4},
    ]))
    result = await api.list_tasks(limit=2)
    assert len(result) == 2
    assert result.note and "2 von 4 Backup-Läufen gelesen" in result.note


@pytest.mark.asyncio
async def test_log_cache_stays_within_its_memory_budget(ext_backups_src, monkeypatch):  # noqa: F811
    from nodvard_deck_ext_backups import capabilities

    monkeypatch.setattr(capabilities, "CAUSE_CACHE_BYTES", 600)
    provider = capabilities.ProxmoxBackupProvider(SimpleNamespace(), AsyncMock())
    api = SimpleNamespace(task_log=AsyncMock(return_value=["x" * 100]))
    first = {"upid": "first", "node": "pve"}
    second = {"upid": "second", "node": "pve"}
    assert await provider._task_log("lab", api, first) == ["x" * 100]
    assert await provider._task_log("lab", api, second) == ["x" * 100]
    await provider._task_log("lab", api, second)
    assert api.task_log.await_count == 2
    await provider._task_log("lab", api, first)
    assert api.task_log.await_count == 3


@pytest.mark.asyncio
async def test_log_budget_is_visible_and_incomplete_logs_are_retried(
    client, db_session, test_settings, mock_backup_api, monkeypatch, ext_backups_src,  # noqa: F811
):
    base_url, state = mock_backup_api
    _group_job(state, {"vmid": "100,102,103"})
    from nodvard_deck_ext_backups import capabilities, connector

    state["logs"][UPID] = ["INFO: Finished Backup of VM 100 (00:01:00)"] * 5000 + [
        "ERROR: Backup of VM 102 failed - got timeout",
    ]
    monkeypatch.setattr(connector, "READ_MAX_BYTES", 8192)
    monkeypatch.setattr(capabilities, "LOG_FAILURE_CACHE_SECONDS", 0)
    token = await _setup_backups(client, db_session, test_settings, base_url)
    headers = _auth_header(token)
    jobs = await _jobs(client, headers)
    assert jobs["102"]["last_status"] == "job_error"
    note = jobs["102"]["coverage_note"]
    assert note.startswith("Größenlimit erreicht.") and "von 5001" in note
    assert "Versuch es später erneut." not in note
    assert len(state["log_reads"]) == 1
    monkeypatch.setattr(connector, "READ_MAX_BYTES", 64 * 1024 * 1024)
    jobs = await _jobs(client, headers)
    assert jobs["102"]["last_status"] == "failed"
    assert jobs["102"]["coverage_note"] is None
    assert len(state["log_reads"]) == 3


@pytest.mark.asyncio
@pytest.mark.parametrize("replace_task", [False, True])
async def test_task_removal_between_pages_marks_the_result_incomplete(
    ext_backups_src, monkeypatch, replace_task,  # noqa: F811
):
    from nodvard_deck_ext_backups import connector

    rows = [{"upid": str(i)} for i in range(5)]
    changed = rows[1:] + ([{"upid": "replacement"}] if replace_task else [])

    async def request(_method, path, *, params=None, **_kwargs):
        if path == "/nodes":
            return [{"node": "pve"}]
        current = changed if params["start"] else rows
        start, limit = params["start"], params["limit"]
        return {"data": current[start:start + limit], "total": len(current)}

    api = connector.ProxmoxBackupConnector(SimpleNamespace(), base_url="https://pve", token_id="a", token_secret="b")
    monkeypatch.setattr(api, "_request", request)
    tasks = await api.list_tasks(limit=2)
    assert tasks.note is not None
    assert [task["upid"] for task in tasks][:2] == ["0", "1"]


@pytest.mark.asyncio
async def test_oversized_log_page_is_retried_with_a_smaller_limit(ext_backups_src, monkeypatch):  # noqa: F811
    from nodvard_deck_ext_backups import connector

    lines = [{"t": f"ERROR: Zeile {i}"} for i in range(4)]
    reads = []

    async def request(_method, _path, *, params, **_kwargs):
        start, limit = params["start"], params["limit"]
        reads.append((start, limit))
        if limit > 2:
            raise connector.ProxmoxBackupApiError("Antwort zu groß", code="read_limit")
        return {"data": lines[start:start + limit], "total": len(lines)}

    api = connector.ProxmoxBackupConnector(SimpleNamespace(), base_url="https://pve", token_id="a", token_secret="b")
    monkeypatch.setattr(api, "_request", request)
    result = await api.task_log("pve2", UPID, limit=4)
    assert result == [line["t"] for line in lines]
    assert result.complete
    assert reads == [(0, 4), (0, 2), (2, 2)]


@pytest.mark.asyncio
async def test_log_with_inconsistent_total_keeps_read_lines(ext_backups_src, monkeypatch):  # noqa: F811
    from nodvard_deck_ext_backups import connector

    api = connector.ProxmoxBackupConnector(SimpleNamespace(), base_url="https://pve", token_id="a", token_secret="b")
    line = "ERROR: Sicherung fehlgeschlagen"
    monkeypatch.setattr(api, "_request", AsyncMock(side_effect=[
        {"data": [{"t": line}], "total": 3},
        {"data": [{"t": "ERROR: Weitere Zeile"}], "total": 1},
    ]))

    log = await api.task_log("pve2", UPID, limit=1)

    assert log == [line] and not log.complete
    assert log.note == (
        "Protokoll konnte nicht bestätigt werden. Nur 1 von 3 Protokollzeilen gelesen. Versuch es später erneut."
    )


@pytest.mark.asyncio
async def test_recent_tasks_are_read_from_every_node_before_archives(ext_backups_src, monkeypatch):  # noqa: F811
    from nodvard_deck_ext_backups import connector

    async def request(_method, path, *, params=None, **_kwargs):
        if path == "/nodes":
            return [{"node": "first"}, {"node": "second"}]
        if path == "/nodes/first/tasks" and params["start"]:
            await asyncio.Event().wait()
        return {"data": [{"upid": path + str(i)} for i in range(2)], "total": 3}

    api = connector.ProxmoxBackupConnector(SimpleNamespace(), base_url="https://pve", token_id="a", token_secret="b")
    monkeypatch.setattr(api, "_request", request)
    monkeypatch.setattr(connector, "READ_SECONDS", 0.1)
    result = await api.list_tasks(limit=2)
    assert {task["node"] for task in result} == {"first", "second"}
    assert not result.complete


@pytest.mark.asyncio
@pytest.mark.parametrize("early_timeout", [False, True])
async def test_slow_group_log_keeps_job_rows_within_summary_budget(ext_backups_src, monkeypatch, early_timeout):  # noqa: F811
    from nodvard_deck_ext_backups import capabilities, connector

    now = 100.0
    resolution = 0.01
    if early_timeout:
        clock = SimpleNamespace(monotonic=lambda: now, get_clock_info=lambda _: SimpleNamespace(resolution=resolution))
        monkeypatch.setattr(connector, "time", clock)
        monkeypatch.setattr(capabilities, "time", clock)

    tasks = [
        {"type": "vzdump", "upid": UPID, "node": "pve2", "starttime": 5, "endtime": 6, "status": "job errors"},
        {"type": "vzdump", "upid": OLDER, "node": "pve2", "starttime": 3, "endtime": 4, "status": "job errors"},
        {"type": "vzdump", "id": "102", "starttime": 1, "endtime": 2, "status": "OK"},
    ]
    logs_read = []

    async def request(_method, path, *, timeout=None, **_kwargs):
        nonlocal now
        if path == "/cluster/backup":
            return [{"id": "daily", "vmid": "100,102", "node": "pve2"}]
        if path == "/nodes":
            return [{"node": "pve2"}]
        if path.endswith("/tasks"):
            return {"data": tasks, "total": len(tasks)}
        logs_read.append(path)
        if early_timeout:
            now += max(0.0, timeout - resolution / 2)
            raise TimeoutError
        await asyncio.Event().wait()

    api = connector.ProxmoxBackupConnector(SimpleNamespace(), base_url="https://pve", token_id="a", token_secret="b")
    monkeypatch.setattr(api, "_request", request)
    ctx = SimpleNamespace(hosts=SimpleNamespace(list=AsyncMock(return_value=[])))
    monkeypatch.setattr(capabilities.demo, "jobs", AsyncMock(return_value=[]))
    provider = capabilities.ProxmoxBackupProvider(ctx, AsyncMock(return_value={"lab": api}))
    jobs = await asyncio.wait_for(provider.list_summary_jobs(timeout=0.1), timeout=0.5)
    assert logs_read == [f"/nodes/pve2/tasks/{UPID}/log"]
    assert {job["vmid"] for job in jobs} == {"100", "102"}
    assert all(job["coverage_note"] for job in jobs)
    assert jobs[1]["last_ok_at"] == 2


@pytest.mark.asyncio
async def test_old_group_run_is_classified_per_guest_in_history(
    client, db_session, test_settings, mock_backup_api,  # noqa: F811
):
    base_url, state = mock_backup_api
    _group_job(state, {"vmid": "100,102"})
    state["tasks"][0]["status"] = "OK"
    state["tasks"][1]["status"] = "job errors"
    state["logs"][OLDER] = state["logs"].pop(UPID)
    token = await _setup_backups(client, db_session, test_settings, base_url)
    headers = _auth_header(token)
    jobs = await _jobs(client, headers)
    assert state.get("log_reads", []) == []

    for vmid, expected in (("100", "ok"), ("102", "failed")):
        ref = jobs[vmid]["job_ref"]
        history = await client.get(f"/api/v1/ext/backups/jobs/{ref}/history", headers=headers)
        assert [run["status"] for run in history.json()] == ["ok", expected]
        cause = await client.get(f"/api/v1/ext/backups/jobs/{ref}/failure", params={"upid": OLDER}, headers=headers)
        assert cause.status_code == (404 if vmid == "100" else 200)


@pytest.mark.asyncio
async def test_failure_response_reports_an_incomplete_task_search(
    client, db_session, test_settings, mock_backup_api,  # noqa: F811
):
    base_url, state = mock_backup_api
    state["tasks"] = [
        {"upid": upid, "node": "pve2", "type": "vzdump", "id": "100",
         "status": "unexpected status", "starttime": time, "endtime": time + 1}
        for upid, time in ((UPID, 3000), (OLDER, 2000), ("missing", 1000))
    ]
    state["task_page_size"] = 2
    state["task_page_error"] = True
    token = await _setup_backups(client, db_session, test_settings, base_url)
    headers = _auth_header(token)
    jobs = await _jobs(client, headers)
    failure_url = f"/api/v1/ext/backups/jobs/{jobs['100']['job_ref']}/failure"

    missing = await client.get(failure_url, params={"upid": "missing"}, headers=headers)
    assert missing.status_code == 409
    assert "2 von 3 Backup-Läufen gelesen" in missing.json()["detail"]
    found = await client.get(failure_url, headers=headers)
    assert found.status_code == 200
    assert "2 von 3 Backup-Läufen gelesen" in found.json()["coverage_note"]


@pytest.mark.asyncio
async def test_partial_tasks_do_not_clear_a_failure(client, db_session, test_settings, mock_backup_api):  # noqa: F811
    base_url, state = mock_backup_api
    _group_job(state, {"vmid": "100,102"})
    await _setup_backups(client, db_session, test_settings, base_url)
    assert (await _run_backup_watch())["notified"] == 1

    state["tasks"][0]["status"] = "OK"
    state["task_page_size"] = 1
    state["task_page_error"] = True
    assert (await _run_backup_watch())["notified"] == 0
    assert await _backup_notifications(db_session) == [("critical", "Backup fehlgeschlagen: VM 102")]


@pytest.mark.asyncio
@pytest.mark.parametrize("complete", [False, True])
async def test_group_log_confirms_success_only_when_complete(ext_backups_src, monkeypatch, complete):  # noqa: F811
    from nodvard_deck_ext_backups import capabilities, connector

    task = {"upid": UPID, "node": "pve2", "type": "vzdump", "status": "job errors", "starttime": 20, "endtime": 21}
    tasks = connector.TaskReadResult()
    tasks.append(task)
    tasks.loaded = tasks.total = 1
    log = connector.ReadResult(["INFO: Finished Backup of VM 100 (00:01:00)"])
    log.complete = complete
    log.loaded, log.total = 1, 1 if complete else 2
    api = SimpleNamespace(
        list_jobs=AsyncMock(return_value=[{"id": "nightly", "node": "pve2", "vmid": "100,102"}]),
        list_tasks=AsyncMock(return_value=tasks),
        task_log=AsyncMock(return_value=log),
    )
    ctx = SimpleNamespace(hosts=SimpleNamespace(list=AsyncMock(return_value=[])))
    provider = capabilities.ProxmoxBackupProvider(ctx, AsyncMock(return_value={"lab": api}))
    monkeypatch.setattr(capabilities.demo, "jobs", AsyncMock(return_value=[]))

    first, _ = await provider.list_jobs()

    assert first["last_status"] == ("ok" if complete else "job_error")
    assert first["last_ok_at"] == (21 if complete else None)
    assert first["age_incomplete"] is not complete


@pytest.mark.asyncio
async def test_watch_reports_latest_failure_when_only_the_archive_fails(
    client, db_session, test_settings, mock_backup_api,  # noqa: F811
):
    base_url, state = mock_backup_api
    _group_job(state, {"vmid": "100,102"})
    state["tasks"].append({**state["tasks"][1], "upid": "oldest", "starttime": _FRESH - 3600})
    state["task_page_size"] = 2
    state["task_page_error"] = True
    await _setup_backups(client, db_session, test_settings, base_url)

    assert (await _run_backup_watch())["notified"] == 1
    assert set(state.get("task_page_errors", [])) == {1}
    assert await _backup_notifications(db_session) == [("critical", "Backup fehlgeschlagen: VM 102")]


@pytest.mark.asyncio
@pytest.mark.parametrize("same_total", [False, True])
async def test_watch_does_not_report_failure_when_archive_changes(
    client, db_session, test_settings, mock_backup_api, same_total,  # noqa: F811
):
    base_url, state = mock_backup_api
    _group_job(state, {"vmid": "100,102"})
    latest, older = state["tasks"]
    oldest = {**older, "upid": "oldest", "starttime": _FRESH - 3600}
    success = {**latest, "upid": "new-success", "status": "OK", "starttime": latest["starttime"] + 1}
    state["tasks"].append(oldest)
    state["task_archive_rows"] = [success, latest, older] + ([] if same_total else [oldest])
    state["task_page_size"] = 2
    await _setup_backups(client, db_session, test_settings, base_url)

    assert (await _run_backup_watch())["notified"] == 0
    assert state["task_reads"] == [("pve2", 0, 2), ("pve2", 1, 2)]
    assert await _backup_notifications(db_session) == []


@pytest.mark.asyncio
@pytest.mark.parametrize("archive_changed", [False, True])
async def test_watch_rechecks_earlier_pages_of_a_complete_archive(ext_backups_src, monkeypatch, archive_changed):  # noqa: F811
    from nodvard_deck_ext_backups import capabilities, connector

    rows = [
        {"upid": str(i), "type": "vzdump", "id": "100", "starttime": i, "endtime": i + 1, "status": "OK"}
        for i in (3, 2, 1)
    ]
    reads = []

    async def request(_method, path, *, params=None, **_kwargs):
        if path == "/nodes":
            return [{"node": "pve"}]
        start, limit = params["start"], min(params["limit"], 2)
        reads.append(start)
        page = [dict(row) for row in rows[start:start + limit]]
        if archive_changed and reads == [0, 1, 0]:
            page[0]["label"] = "Aufgabe ergänzt"
        return {"data": page, "total": len(rows)}

    api = connector.ProxmoxBackupConnector(SimpleNamespace(), base_url="https://pve", token_id="a", token_secret="b")
    monkeypatch.setattr(api, "_request", request)
    monkeypatch.setattr(api, "list_jobs", AsyncMock(return_value=[{"id": "nightly", "vmid": "100"}]))
    ctx = SimpleNamespace(hosts=SimpleNamespace(list=AsyncMock(return_value=[])))
    provider = capabilities.ProxmoxBackupProvider(ctx, AsyncMock(return_value={"lab": api}))
    monkeypatch.setattr(capabilities.demo, "jobs", AsyncMock(return_value=[]))

    (job,) = await provider.list_jobs(watch_causes={})

    assert reads == [0, 1, 0]
    assert bool(job["task_coverage_note"]) is archive_changed
    assert job["last_ok_at"] == (None if archive_changed else 4)


@pytest.mark.asyncio
async def test_watch_reuses_the_failed_group_task_for_each_guest(
    client, db_session, test_settings, mock_backup_api,  # noqa: F811
):
    base_url, state = mock_backup_api
    _group_job(state, {"vmid": "100,102"})
    state["logs"][UPID] = [
        "ERROR: Backup of VM 100 failed - No space left on device",
        "ERROR: Backup of VM 102 failed - No space left on device",
    ]
    await _setup_backups(client, db_session, test_settings, base_url)

    assert (await _run_backup_watch())["notified"] == 2
    assert state["task_reads"] == [("pve2", 0, 500)]
    assert [upid for _, upid, _ in state["log_reads"]] == [UPID]


@pytest.mark.asyncio
@pytest.mark.parametrize("target_index, log_stalls", [(0, False), (2, False), (0, True)])
async def test_targeted_failure_stops_after_finding_the_task(
    ext_backups_src, monkeypatch, target_index, log_stalls,  # noqa: F811
):
    from nodvard_deck_ext_backups import capabilities, connector

    tasks = [
        {"upid": f"UPID:pve2:{i:08X}:00C0FFEF:6703F1A1:vzdump:100:root@pam:",
         "type": "vzdump", "id": "100", "status": "Fehlgeschlagen", "endtime": 1}
        for i in range(4)
    ]
    target = tasks[target_index]["upid"]
    reads = []

    async def request(_method, path, *, params=None, **_kwargs):
        if path == "/cluster/backup":
            return [{"id": "daily", "vmid": "100"}]
        if path == "/nodes":
            return [{"node": "pve2"}]
        reads.append(path)
        if path.endswith("/log"):
            if log_stalls:
                await asyncio.Event().wait()
            return {"data": [{"t": "ERROR: Backup fehlgeschlagen"}], "total": 1}
        start = params["start"]
        if start > target_index - 1 and start != 0:
            await asyncio.Event().wait()
        return {"data": tasks[start:start + 2], "total": len(tasks)}

    api = connector.ProxmoxBackupConnector(SimpleNamespace(), base_url="https://pve", token_id="a", token_secret="b")
    monkeypatch.setattr(api, "_request", request)
    monkeypatch.setattr(capabilities, "READ_SECONDS", 0.1)
    provider = capabilities.ProxmoxBackupProvider(SimpleNamespace(), AsyncMock(return_value={"lab": api}))
    monkeypatch.setattr(capabilities.demo, "find_job", AsyncMock(return_value=None))
    result = await provider.failure_cause(capabilities._job_ref("lab", "daily", "100"), target)
    assert result["upid"] == target
    assert result["log_readable"] is not log_stalls
    note = "Zeitlimit erreicht. Nur 0 Protokollzeilen gelesen. Versuch es später erneut."
    assert result["coverage_note"] == (note if log_stalls else None)
    assert reads == ["/nodes/pve2/tasks"] * (1 if target_index == 0 else 2) + [f"/nodes/pve2/tasks/{target}/log"]


@pytest.mark.asyncio
async def test_partial_group_log_does_not_hide_an_old_backup(
    client, db_session, test_settings, mock_backup_api, monkeypatch, ext_backups_src,  # noqa: F811
):
    from nodvard_deck_ext_backups import connector

    base_url, state = mock_backup_api
    _group_job(state, {"vmid": "100,102"})
    state["logs"][UPID] = ["ERROR: Protokollzeile"] * 5000
    state["jobs"].append({"id": "single", "node": "pve2", "vmid": "104"})
    state["tasks"].append({
        "upid": "old-104", "node": "pve2", "type": "vzdump", "id": "104",
        "starttime": _FRESH - 10 * 86400, "endtime": _FRESH - 10 * 86400 + 60, "status": "OK",
    })
    monkeypatch.setattr(connector, "READ_MAX_BYTES", 8192)
    await _setup_backups(client, db_session, test_settings, base_url)

    assert (await _run_backup_watch())["notified"] == 1
    assert await _backup_notifications(db_session) == [("warning", "Backup zu alt: VM 104")]


@pytest.mark.asyncio
async def test_running_backups_reports_partial_tasks(ext_backups_src):  # noqa: F811
    from nodvard_deck_ext_backups import capabilities, connector

    tasks = connector.ReadResult()
    tasks.complete = False
    tasks.total = 1
    api = SimpleNamespace(list_tasks=AsyncMock(return_value=tasks))
    provider = capabilities.ProxmoxBackupProvider(SimpleNamespace(), AsyncMock(return_value={"lab": api}))
    assert await provider.running_backups() == {
        "running": [], "errors": [{"connection": "lab", "error": "Nur 0 von 1 Backup-Lauf gelesen."}],
    }
