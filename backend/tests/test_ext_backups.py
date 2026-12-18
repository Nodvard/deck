"""backups-Extension -- Proxmox-VZDump-Sichtbarkeit + Retry.
Getestet gegen einen echten, lokal laufenden
Proxmox-Backup-API-Mock (echtes HTTP/JSON, kein Monkeypatch von `httpx`) --
dasselbe Prinzip wie `test_ext_proxmox.py`.
"""

from __future__ import annotations

import asyncio
import json
import socket
import time
import urllib.parse
import sys
from pathlib import Path

import pytest
import pytest_asyncio
import uvicorn
from fastapi import Depends, FastAPI, Header, HTTPException, Request, Response
from fastapi.responses import JSONResponse
from raw_http_helpers import BROKEN_ANSWERS, REDIRECT_ANSWERS, raw_http_server
from sqlalchemy import select

from nodvard_deck.ext.runtime import get_extension_runtime
from nodvard_deck.models import ExtensionRecord
from nodvard_deck.services import extensions as extensions_service

from extension_test_support import enable_module

REPO_EXTENSIONS_DIR = Path(__file__).resolve().parents[2] / "extensions"
_TOKEN_ID = "root@pam!lattice"
_TOKEN_SECRET = "test-secret-uuid"
_EXPECTED_AUTH = f"PVEAPIToken={_TOKEN_ID}={_TOKEN_SECRET}"


def _read_watch_state(state_file):
    """Zustandsdatei des Wächters als flaches Dict mit lesbaren Schlüsseln (`<Verbindung>--<Job>--<VMID>`, `age:...`)."""
    data = json.loads(state_file.read_text(encoding="utf-8"))
    assert data["version"] == 2
    flat = {f"{e['connection']}--{e['job_id']}--{e['vmid']}": e["state"] for e in data["jobs"]}
    flat.update({f"age:{e['connection']}--{e['vmid']}": e["state"] for e in data["age"]})
    return flat


@pytest.fixture
def ext_backups_src(monkeypatch):
    monkeypatch.syspath_prepend(str(REPO_EXTENSIONS_DIR / "backups" / "src"))


@pytest.fixture(autouse=True)
def _cleanup_sys_path():
    before = list(sys.path)
    yield
    sys.path[:] = before
    for name in list(sys.modules):
        if name.startswith(("nodvard_deck_ext_", "lattice_ext_")):
            del sys.modules[name]


def _build_mock_backup_app() -> tuple[FastAPI, dict]:
    """Realistisch genug: `id`/`vmid`/`storage`/`schedule`/`enabled` fuer Jobs
    (`/cluster/backup`), `type`/`id`/`node`/`status`/`starttime`/`endtime` fuer
    Tasks (`/cluster/tasks`, kein server-seitiger Typ-Filter -- genau wie die echte
    Proxmox-API), `POST /nodes/{node}/vzdump` legt einen neuen erfolgreichen Task an."""
    state = {
        "jobs": [
            {"id": "backup-nextcloud", "vmid": "100", "storage": "backup-pve1", "schedule": "*-*-* 02:30,22:30", "enabled": 1, "node": "pve2",
             "prune-backups": "keep-last=3,keep-weekly=2", "mode": "snapshot", "digest": "d1"},
            {"id": "backup-zabbix", "vmid": "102", "storage": "backup-pve1", "schedule": "*-*-* 22:30", "enabled": 1, "node": "pve2"},
        ],
        "tasks": [
            # VM 100: Schreibfehler mit Broken Pipe.
            {"upid": "UPID:pve2:1", "node": "pve2", "type": "vzdump", "id": "100", "status": "vma_queue_write: write error - Broken pipe", "starttime": 1000, "endtime": 3280},
            # VM 102: gesund.
            {"upid": "UPID:pve2:2", "node": "pve2", "type": "vzdump", "id": "102", "status": "OK", "starttime": 2000, "endtime": 2300},
        ],
        "vzdump_calls": [],
        # Andere Tasks, die sich im Ringpuffer von /cluster/tasks vordraengeln
        # (vncproxy, qmstart ...) -- nur dort sichtbar, nicht im vzdump-Index.
        "ring_noise": [],
        # Backup-Speicher und -Dateien in der Form der echten API (backup-pve1 + backup-pi
        # sind NFS = shared, `local` ist knotenlokal).
        "backup_storages": [
            {"storage": "backup-pve1", "shared": 1, "active": 1},
            {"storage": "backup-pi", "shared": 1, "active": 1},
            {"storage": "local", "shared": 0, "active": 1},
            {"storage": "alt-offline", "shared": 1, "active": 0},
        ],
        "backup_files": {
            "backup-pve1": [
                {"volid": "backup-pve1:backup/vzdump-qemu-102-a.vma.zst", "vmid": 102, "subtype": "qemu", "ctime": 1000, "size": 3_800_000_000},
                {"volid": "backup-pve1:backup/vzdump-qemu-102-b.vma.zst", "vmid": 102, "subtype": "qemu", "ctime": 3000, "size": 3_900_000_000},
            ],
            "backup-pi": [
                # LXC 104 auf pve1 -- sichtbar ueber die pve2-Verbindung.
                {"volid": "backup-pi:backup/vzdump-lxc-104-alt.tar.zst", "vmid": 104, "subtype": "lxc", "ctime": 500, "size": 700_000_000},
                {"volid": "backup-pi:backup/vzdump-qemu-102-c.vma.zst", "vmid": 102, "subtype": "qemu", "ctime": 2000, "size": 3_850_000_000},
                # VMID 100 als CONTAINER -- auf "primary" ist 100 eine VM: nicht deren Backup.
                {"volid": "backup-pi:backup/vzdump-lxc-100-x.tar.zst", "vmid": 100, "subtype": "lxc", "ctime": 700, "size": 100_000_000},
            ],
            "local": [
                # Gast gibt es nirgends (mehr) -> verwaist.
                {"volid": "local:backup/vzdump-qemu-999-old.vma.zst", "vmid": 999, "ctime": 100, "size": 5_000_000_000},
            ],
        },
        # Proxmox' eigene Auswertung "von keinem Job erfasst" -- Form wie die echte API.
        "not_backed_up": [],
        # /cluster/resources?type=vm -- nur fuer Jobs ohne VMID-Liste (all/pool).
        "resources": [
            {"vmid": 100, "node": "pve2", "type": "qemu", "name": "docker"},
            {"vmid": 102, "node": "pve2", "type": "qemu", "name": "Zabbix"},
            {"vmid": 103, "node": "pve2", "type": "qemu", "name": "ki-server", "pool": "kritisch"},
            {"vmid": 104, "node": "pve1", "type": "lxc", "name": "Teleport", "pool": "kritisch"},
        ],
    }
    app = FastAPI()

    @app.exception_handler(HTTPException)
    async def _proxmox_error(request: Request, exc: HTTPException) -> JSONResponse:
        """So meldet Proxmox einen Fehler: `{"data": null, "message": "<Grund>"}` (nicht FastAPIs `detail`)."""
        return JSONResponse({"data": None, "message": exc.detail}, status_code=exc.status_code)

    @app.middleware("http")
    async def _forced_answer(request: Request, call_next):
        """Tests setzen `state["forced"]`, um jede Anfrage mit einer festen Antwort zu beantworten
        (Weiterleitung, HTML statt JSON). `state["forced_hits"]` zaehlt die Anfragen, die ankamen."""
        forced = state.get("forced")
        if forced is None:
            return await call_next(request)
        state.setdefault("forced_hits", []).append(request.url.path)
        return Response(content=forced.get("body", ""), status_code=forced["status"], headers=forced.get("headers"),
                        media_type=forced.get("media_type"))


    def _check_auth(authorization: str | None = Header(default=None)) -> None:
        if authorization != _EXPECTED_AUTH:
            raise HTTPException(status_code=401, detail="Ungueltiges PVEAPIToken.")

    @app.get("/api2/json/cluster/backup")
    async def list_jobs(_: None = Depends(_check_auth)) -> dict:
        return {"data": state["jobs"]}

    @app.get("/api2/json/cluster/backup/{job_id}")
    async def get_job(job_id: str, _: None = Depends(_check_auth)) -> dict:
        job = next((j for j in state["jobs"] if j["id"] == job_id), None)
        if job is None:
            raise HTTPException(status_code=500, detail=f"job '{job_id}' does not exist")
        return {"data": job}

    @app.post("/api2/json/cluster/backup")
    async def create_job(request: Request, _: None = Depends(_check_auth)) -> dict:
        state.setdefault("job_creates", []).append(await request.json())
        return {"data": None}

    @app.put("/api2/json/cluster/backup/{job_id}")
    async def update_job(job_id: str, request: Request, _: None = Depends(_check_auth)) -> dict:
        params = await request.json()
        job = next(j for j in state["jobs"] if j["id"] == job_id)
        if params.get("digest") and params["digest"] != job.get("digest"):
            raise HTTPException(status_code=500, detail="detected modified configuration - file changed by other user?")
        state.setdefault("job_updates", []).append((job_id, params))
        for key in str(params.get("delete") or "").split(","):
            job.pop(key, None)
        job.update({k: v for k, v in params.items() if k not in ("delete", "digest")})
        job["digest"] = job.get("digest", "") + "+"
        return {"data": None}

    @app.get("/api2/json/nodes/{node}/storage")
    async def node_storages(node: str, request: Request, _: None = Depends(_check_auth)) -> dict:
        assert request.query_params.get("content") == "backup"
        return {"data": state["backup_storages"]}

    @app.get("/api2/json/nodes/{node}/storage/{storage}/content")
    async def storage_content(node: str, storage: str, request: Request, _: None = Depends(_check_auth)) -> dict:
        assert request.query_params.get("content") == "backup"
        state.setdefault("content_calls", []).append((node, storage))
        return {"data": state["backup_files"].get(storage, [])}

    @app.get("/api2/json/cluster/backup-info/not-backed-up")
    async def not_backed_up(_: None = Depends(_check_auth)) -> dict:
        return {"data": state["not_backed_up"]}

    @app.get("/api2/json/cluster/resources")
    async def resources(request: Request, _: None = Depends(_check_auth)) -> dict:
        assert request.query_params.get("type") == "vm"
        return {"data": state["resources"]}

    @app.get("/api2/json/nodes/{node}/{kind}/{vmid}/config")
    async def guest_config(node: str, kind: str, vmid: str, _: None = Depends(_check_auth)) -> dict:
        config = state.get("configs", {}).get((kind, vmid))
        if config is None:
            raise HTTPException(status_code=500, detail=f"Configuration file '{kind}/{vmid}.conf' does not exist")
        return {"data": config}

    @app.get("/api2/json/nodes")
    async def list_nodes(_: None = Depends(_check_auth)) -> dict:
        names = sorted({t["node"] for t in state["tasks"]} | {j["node"] for j in state["jobs"] if j.get("node")})
        return {"data": [{"node": n, "status": "online"} for n in names]}

    @app.get("/api2/json/nodes/{node}/tasks")
    async def node_tasks(node: str, request: Request, _: None = Depends(_check_auth)) -> dict:
        """Wie die echte API: voller Task-Index des Knotens, serverseitig nach
        `typefilter` gefiltert, neueste zuerst; `source=archive` (Default) zeigt nur
        abgeschlossene Tasks."""
        params = request.query_params
        if status := state.get("task_node_errors", {}).get(node):
            raise HTTPException(status_code=status, detail="Task list unavailable")
        rows = [t for t in state["tasks"] if t["node"] == node]
        if params.get("typefilter"):
            rows = [t for t in rows if t["type"] == params["typefilter"]]
        if params.get("source", "archive") == "archive":
            rows = [t for t in rows if "endtime" in t]
        elif params.get("source") == "active":
            rows = [t for t in rows if "endtime" not in t]
        rows.sort(key=lambda t: t.get("starttime", 0), reverse=True)
        start = int(params.get("start", 0))
        limit = min(int(params.get("limit", 50)), state.get("task_page_size", 500))
        state.setdefault("task_reads", []).append((node, start, limit))
        if start and state.get("task_page_error"):
            state.setdefault("task_page_errors", []).append(start)
            raise HTTPException(status_code=500, detail="Task archive unavailable")
        if start:
            rows = state.get("task_archive_rows", rows)
        return {"data": rows[start:start + limit], "total": len(rows)}

    @app.get("/api2/json/nodes/{node}/tasks/{upid}/log")
    async def task_log(node: str, upid: str, request: Request, _: None = Depends(_check_auth)) -> dict:
        """Aufgabenprotokoll wie die echte API (`[{"n", "t"}]`). `state["logs"][upid]`: die Zeilen (fehlt er: leer),
        `state["log_status"]`: eine feste Fehlerantwort (z. B. 403 ohne `Sys.Audit`). `state["log_reads"]` zaehlt mit."""
        state.setdefault("log_reads", []).append((node, upid, request.query_params.get("limit")))
        if state.get("log_status"):
            raise HTTPException(status_code=state["log_status"], detail="Permission check failed (/nodes/pve2, Sys.Audit)")
        lines = state.setdefault("logs", {}).get(upid, [])
        start = int(request.query_params.get("start", 0))
        limit = int(request.query_params.get("limit", 50))
        state.setdefault("log_starts", []).append(start)
        if start and state.get("log_page_error"):
            raise HTTPException(status_code=500, detail="Log page unavailable")
        return {
            "data": [{"n": i + 1, "t": line} for i, line in enumerate(lines[start:start + limit], start)],
            "total": len(lines),
        }

    @app.get("/api2/json/cluster/tasks")
    async def list_tasks(request: Request, _: None = Depends(_check_auth)) -> dict:
        # Live gegen einen echten Proxmox-Knoten gefunden: die echte
        # Proxmox-VE-9.2-API lehnt JEDEN Query-Parameter auf diesem Endpunkt ab
        # ("limit": "property is not defined in schema"). Ein bisher grosszuegiger
        # Mock, der `limit` klaglos schluckte, haette diesen Bug nie gezeigt --
        # deshalb hier bewusst strikt wie das echte Verhalten.
        if request.query_params:
            raise HTTPException(
                status_code=400,
                detail={"message": "Parameter verification failed.\n", "errors": {k: "property is not defined in schema" for k in request.query_params}},
            )
        # Ringpuffer wie echt: nur die letzten 25 Tasks, beliebigen Typs.
        return {"data": (state["tasks"] + state["ring_noise"])[-25:]}

    @app.post("/api2/json/nodes/{node}/vzdump")
    async def run_vzdump(node: str, request: Request, _: None = Depends(_check_auth)) -> dict:
        upid = f"UPID:{node}:new"
        state["vzdump_calls"].append({"node": node})
        state.setdefault("vzdump_params", []).append(
            {k: v[0] for k, v in urllib.parse.parse_qs((await request.body()).decode()).items()}
        )
        state["tasks"].append({"upid": upid, "node": node, "type": "vzdump", "id": "100", "status": "OK", "starttime": 9000, "endtime": 9300})
        return {"data": upid}

    return app, state


@pytest_asyncio.fixture
async def mock_backup_api():
    app, state = _build_mock_backup_app()

    sock = socket.socket(socket.AF_INET, socket.SOCK_STREAM)
    sock.bind(("127.0.0.1", 0))
    port = sock.getsockname()[1]
    sock.close()

    config = uvicorn.Config(app, host="127.0.0.1", port=port, log_level="warning", lifespan="off")
    server = uvicorn.Server(config)
    serve_task = asyncio.ensure_future(server.serve())
    for _ in range(200):
        if server.started:
            break
        await asyncio.sleep(0.01)

    try:
        yield f"http://127.0.0.1:{port}", state
    finally:
        server.should_exit = True
        await serve_task


async def _bootstrap_owner(client, username="owner1", password="correct-horse-battery"):
    await client.post("/api/v1/auth/bootstrap", json={"username": username, "password": password, "setup_code": "TEST-CODE-2345"})
    login = await client.post("/api/v1/auth/login", json={"username": username, "password": password})
    assert login.status_code == 200, login.text
    return login.json()["access_token"]


def _auth_header(token: str) -> dict:
    return {"Authorization": f"Bearer {token}"}


async def _setup_backups(client, db_session, test_settings, base_url: str, *, name: str = "primary") -> str:
    """Ein-Verbindungs-Fall -- siehe `_setup_backups_connections()` fuer mehrere
    gleichzeitige Verbindungen."""
    return await _setup_backups_connections(
        client, db_session, test_settings, [{"name": name, "base_url": base_url, "token_id": _TOKEN_ID}]
    )


async def _setup_backups_connections(client, db_session, test_settings, connections: list[dict]) -> str:
    test_settings.extensions_dir = REPO_EXTENSIONS_DIR
    await extensions_service.discover_and_sync(db_session, test_settings)

    token = await _bootstrap_owner(client)
    enabled = await enable_module(client, "/api/v1/extensions/backups/enable", headers=_auth_header(token))
    assert enabled.status_code == 200, enabled.text

    record = await db_session.get(ExtensionRecord, "backups")
    record.settings = {"connections": connections}
    await db_session.flush()

    for conn in connections:
        token_resp = await client.post(
            f"/api/v1/ext/backups/connections/{conn['name']}/token",
            json={"value": _TOKEN_SECRET}, headers=_auth_header(token),
        )
        assert token_resp.status_code == 204, token_resp.text
    return token


@pytest.mark.asyncio
async def test_list_jobs_shows_the_real_original_finding_structured_not_as_prose(
    client, db_session, test_settings, mock_backup_api
):
    """Der Kernfall dieser Extension: VM 100 hat einen fehlgeschlagenen
    Lauf (Broken Pipe), VM 102 einen erfolgreichen -- beide muessen als
    klar unterscheidbare, strukturierte Datensaetze erscheinen."""
    base_url, _state = mock_backup_api
    token = await _setup_backups(client, db_session, test_settings, base_url)

    res = await client.get("/api/v1/ext/backups/jobs", headers=_auth_header(token))
    assert res.status_code == 200, res.text
    by_vmid = {j["vmid"]: j for j in res.json()}

    assert by_vmid["100"]["last_status"] == "failed"
    assert by_vmid["100"]["storage"] == "backup-pve1"
    assert by_vmid["102"]["last_status"] == "ok"


@pytest.mark.asyncio
@pytest.mark.parametrize("unreachable", [False, True])
async def test_demo_jobs_keep_configured_backup_results(client, db_session, test_settings, mock_backup_api, unreachable):
    from nodvard_deck.core.demo_seed import seed_demo_data

    await seed_demo_data(db_session)
    base_url, state = mock_backup_api
    token = await _setup_backups(client, db_session, test_settings, base_url)
    if unreachable:
        state["forced"] = {"status": 503, "body": "unavailable", "media_type": "text/plain"}
    response = await client.get("/api/v1/ext/backups/jobs", headers=_auth_header(token))
    assert response.status_code == 200, response.text
    real = [row for row in response.json() if row["connection"] == "primary"]
    if unreachable:
        assert len(real) == 1
        assert real[0]["last_status"] == "unreachable"
    else:
        assert {row["vmid"]: row["last_status"] for row in real} == {"100": "failed", "102": "ok"}


@pytest.mark.asyncio
async def test_job_history_returns_all_matching_tasks_newest_first(client, db_session, test_settings, mock_backup_api):
    base_url, state = mock_backup_api
    token = await _setup_backups(client, db_session, test_settings, base_url)
    headers = _auth_header(token)

    jobs = (await client.get("/api/v1/ext/backups/jobs", headers=headers)).json()
    job_ref = next(j["job_ref"] for j in jobs if j["vmid"] == "100")

    # Zweiter, aelterer Task fuer dieselbe VMID, damit "newest first" pruefbar ist.
    state["tasks"].insert(0, {"upid": "UPID:pve2:0", "node": "pve2", "type": "vzdump", "id": "100", "status": "OK", "starttime": 500, "endtime": 600})

    history = await client.get(f"/api/v1/ext/backups/jobs/{job_ref}/history", headers=headers)
    assert history.status_code == 200, history.text
    body = history.json()
    assert [h["started_at"] for h in body] == [1000, 500]
    assert body[0]["status"] == "failed"
    assert body[1]["status"] == "ok"


@pytest.mark.asyncio
async def test_retry_proposes_through_the_gate_and_reaches_the_real_mock(
    client, db_session, test_settings, mock_backup_api
):
    base_url, state = mock_backup_api
    token = await _setup_backups(client, db_session, test_settings, base_url)
    headers = _auth_header(token)

    jobs = (await client.get("/api/v1/ext/backups/jobs", headers=headers)).json()
    job_ref = next(j["job_ref"] for j in jobs if j["vmid"] == "100")

    retry = await client.post(f"/api/v1/ext/backups/jobs/{job_ref}/retry", headers=headers)
    assert retry.status_code == 200, retry.text
    body = retry.json()
    assert body["status"] == "proposed"  # autonomy.mode=propose ist der Default
    # "risk" steht mit drin, damit BackupsPage.tsx bei
    # status="proposed" pruefen kann, ob der Nutzer actions.approve:<risk> hat,
    # bevor sie automatisch nachbestaetigt.
    assert body["risk"] == "medium"

    action_id = body["action_id"]
    approve = await client.post(f"/api/v1/actions/{action_id}/approve", headers=headers)
    assert approve.status_code == 200, approve.text
    assert approve.json()["status"] == "succeeded"
    assert state["vzdump_calls"] == [{"node": "pve2"}]


@pytest.mark.asyncio
async def test_retry_rejects_guest_from_another_job(client, db_session, test_settings, mock_backup_api):
    base_url, state = mock_backup_api
    token = await _setup_backups(client, db_session, test_settings, base_url)

    retry = await client.post(
        "/api/v1/ext/backups/jobs/primary--backup-nextcloud--102/retry", headers=_auth_header(token)
    )

    assert retry.status_code == 400, retry.text
    assert "gehört nicht zum Backup-Job" in retry.json()["detail"]
    assert state["vzdump_calls"] == []


@pytest.mark.asyncio
async def test_retry_allows_guest_subset_of_group_job(client, db_session, test_settings, mock_backup_api):
    base_url, state = mock_backup_api
    state["jobs"][0]["vmid"] = "100,102"
    token = await _setup_backups(client, db_session, test_settings, base_url)
    headers = _auth_header(token)

    retry = await client.post(
        "/api/v1/ext/backups/jobs/primary--backup-nextcloud--102/retry", headers=headers
    )
    approved = await client.post(f"/api/v1/actions/{retry.json()['action_id']}/approve", headers=headers)

    assert approved.json()["status"] == "succeeded", approved.text
    assert state["vzdump_params"] == [{
        "vmid": "102", "storage": "backup-pve1", "mode": "snapshot",
        "prune-backups": "keep-last=3,keep-weekly=2",
    }]


@pytest.mark.asyncio
async def test_retry_job_without_vmid_uses_only_its_resolved_guests(
    client, db_session, test_settings, mock_backup_api
):
    base_url, state = mock_backup_api
    state["jobs"][0].update({"vmid": "", "pool": "kritisch"})
    token = await _setup_backups(client, db_session, test_settings, base_url)
    headers = _auth_header(token)

    allowed = await client.post(
        "/api/v1/ext/backups/jobs/primary--backup-nextcloud--103/retry", headers=headers
    )
    foreign = await client.post(
        "/api/v1/ext/backups/jobs/primary--backup-nextcloud--100/retry", headers=headers
    )

    assert allowed.status_code == 200, allowed.text
    assert foreign.status_code == 400, foreign.text


async def _propose_retry(client, headers, job_ref: str) -> str:
    retry = await client.post(f"/api/v1/ext/backups/jobs/{job_ref}/retry", headers=headers)
    assert retry.status_code == 200, retry.text
    return retry.json()["action_id"]


@pytest.mark.asyncio
async def test_retry_is_refused_when_the_job_no_longer_covers_the_guest(
    client, db_session, test_settings, mock_backup_api
):
    base_url, state = mock_backup_api
    token = await _setup_backups(client, db_session, test_settings, base_url)
    headers = _auth_header(token)
    action_id = await _propose_retry(client, headers, "primary--backup-nextcloud--100")

    state["jobs"][0]["vmid"] = "102"
    refused = (await client.post(f"/api/v1/actions/{action_id}/approve", headers=headers)).json()

    assert refused["status"] == "failed", refused
    assert "gehört nicht mehr zum Backup-Job" in refused["result"]["error"]
    assert state["vzdump_calls"] == []


@pytest.mark.asyncio
async def test_retry_is_refused_when_the_guest_left_the_pool_of_the_job(
    client, db_session, test_settings, mock_backup_api
):
    base_url, state = mock_backup_api
    state["jobs"][0].update({"vmid": "", "pool": "kritisch"})
    token = await _setup_backups(client, db_session, test_settings, base_url)
    headers = _auth_header(token)
    action_id = await _propose_retry(client, headers, "primary--backup-nextcloud--103")

    state["resources"][2].pop("pool")
    refused = (await client.post(f"/api/v1/actions/{action_id}/approve", headers=headers)).json()

    assert refused["status"] == "failed", refused
    assert state["vzdump_calls"] == []


@pytest.mark.asyncio
async def test_retry_is_refused_when_the_guest_got_excluded_from_an_all_job(
    client, db_session, test_settings, mock_backup_api
):
    base_url, state = mock_backup_api
    state["jobs"][0].update({"vmid": "", "all": 1})
    token = await _setup_backups(client, db_session, test_settings, base_url)
    headers = _auth_header(token)
    action_id = await _propose_retry(client, headers, "primary--backup-nextcloud--102")

    state["jobs"][0]["exclude"] = "102"
    refused = (await client.post(f"/api/v1/actions/{action_id}/approve", headers=headers)).json()

    assert refused["status"] == "failed", refused
    assert state["vzdump_calls"] == []


@pytest.mark.asyncio
async def test_retry_of_a_pool_job_runs_while_the_guest_stays_in_the_pool(
    client, db_session, test_settings, mock_backup_api
):
    base_url, state = mock_backup_api
    state["jobs"][0].update({"vmid": "", "pool": "kritisch"})
    token = await _setup_backups(client, db_session, test_settings, base_url)
    headers = _auth_header(token)
    action_id = await _propose_retry(client, headers, "primary--backup-nextcloud--103")

    approved = (await client.post(f"/api/v1/actions/{action_id}/approve", headers=headers)).json()

    assert approved["status"] == "succeeded", approved
    assert [p["vmid"] for p in state["vzdump_params"]] == ["103"]


async def _retry_and_approve(client, headers, job_ref: str) -> dict:
    retry = await client.post(f"/api/v1/ext/backups/jobs/{job_ref}/retry", headers=headers)
    assert retry.status_code == 200, retry.text
    approve = await client.post(f"/api/v1/actions/{retry.json()['action_id']}/approve", headers=headers)
    assert approve.status_code == 200, approve.text
    return approve.json()


@pytest.mark.asyncio
async def test_retry_takes_over_the_retention_and_settings_of_the_job(client, db_session, test_settings, mock_backup_api):
    """Ohne die Aufbewahrung des Jobs raeumt Proxmox nach der Regel des Speichers auf und
    loescht womoeglich Sicherungen, die der Job behalten haette."""
    base_url, state = mock_backup_api
    state["jobs"][0].update({"compress": "zstd", "notes-template": "{{guestname}}", "prune-backups": {"keep-daily": "7", "keep-weekly": "4"}})
    token = await _setup_backups(client, db_session, test_settings, base_url)
    headers = _auth_header(token)
    jobs = (await client.get("/api/v1/ext/backups/jobs", headers=headers)).json()
    job_ref = next(j["job_ref"] for j in jobs if j["vmid"] == "100")

    retry = await client.post(f"/api/v1/ext/backups/jobs/{job_ref}/retry", headers=headers)
    action = (await client.get(f"/api/v1/actions/{retry.json()['action_id']}", headers=headers)).json()
    assert "Aufbewahrung des Jobs" in action["reason"]
    approved = (await client.post(f"/api/v1/actions/{retry.json()['action_id']}/approve", headers=headers)).json()
    assert approved["status"] == "succeeded", approved
    assert state["vzdump_params"] == [{
        "vmid": "100", "storage": "backup-pve1", "mode": "snapshot", "compress": "zstd",
        "notes-template": "{{guestname}}", "prune-backups": "keep-daily=7,keep-weekly=4",
    }]


@pytest.mark.asyncio
async def test_retry_of_a_job_without_own_retention_cleans_nothing_up(client, db_session, test_settings, mock_backup_api):
    base_url, state = mock_backup_api
    state["jobs"] = [{"id": "backup-zabbix", "vmid": "102", "storage": "backup-pve1", "schedule": "22:30", "enabled": 1, "node": "pve2"}]
    token = await _setup_backups(client, db_session, test_settings, base_url)
    headers = _auth_header(token)
    jobs = (await client.get("/api/v1/ext/backups/jobs", headers=headers)).json()
    approved = await _retry_and_approve(client, headers, jobs[0]["job_ref"])
    assert approved["status"] == "succeeded", approved
    assert state["vzdump_params"] == [{"vmid": "102", "storage": "backup-pve1", "prune-backups": "keep-all=1"}]


@pytest.mark.asyncio
async def test_retry_is_refused_when_the_job_changed_between_proposal_and_approval(client, db_session, test_settings, mock_backup_api):
    """Freigegeben wurde "es wird nichts aufgeraeumt". Bekommt der Job danach eine Aufbewahrung,
    darf der Nachlauf nicht mit Aufraeumen starten."""
    base_url, state = mock_backup_api
    token = await _setup_backups(client, db_session, test_settings, base_url)
    headers = _auth_header(token)
    jobs = (await client.get("/api/v1/ext/backups/jobs", headers=headers)).json()
    job_ref = next(j["job_ref"] for j in jobs if j["vmid"] == "100")
    state["jobs"][0].pop("prune-backups", None)
    retry = await client.post(f"/api/v1/ext/backups/jobs/{job_ref}/retry", headers=headers)
    action = (await client.get(f"/api/v1/actions/{retry.json()['action_id']}", headers=headers)).json()
    assert "nichts aufgeräumt" in action["reason"]
    assert action["payload"]["options"]["prune-backups"] == "keep-all=1"

    state["jobs"][0]["prune-backups"] = "keep-last=9"  # zwischen Vorschlag und Freigabe geaendert
    refused = (await client.post(f"/api/v1/actions/{retry.json()['action_id']}/approve", headers=headers)).json()
    assert refused["status"] == "failed", refused
    assert "seit dem Vorschlag geändert" in refused["result"]["error"]
    assert "nichts gestartet" in refused["result"]["error"]
    assert state["vzdump_calls"] == []


@pytest.mark.asyncio
async def test_retry_is_refused_when_the_job_is_gone_when_the_action_runs(client, db_session, test_settings, mock_backup_api):
    """Ein geloeschter Job darf nicht still mit Standardwerten (unkomprimiert, ohne Notizen) laufen."""
    base_url, state = mock_backup_api
    token = await _setup_backups(client, db_session, test_settings, base_url)
    headers = _auth_header(token)
    jobs = (await client.get("/api/v1/ext/backups/jobs", headers=headers)).json()
    job_ref = next(j["job_ref"] for j in jobs if j["vmid"] == "100")
    retry = await client.post(f"/api/v1/ext/backups/jobs/{job_ref}/retry", headers=headers)
    assert retry.json()["status"] == "proposed"

    state["jobs"].clear()
    refused = (await client.post(f"/api/v1/actions/{retry.json()['action_id']}/approve", headers=headers)).json()
    assert refused["status"] == "failed", refused
    assert "nicht lesbar" in refused["result"]["error"]
    assert state["vzdump_calls"] == []


@pytest.mark.asyncio
async def test_retry_runs_with_the_approved_options_when_the_job_is_unchanged(client, db_session, test_settings, mock_backup_api):
    """Nur der Zeitplan ist nicht Teil des Laufs: eine Aenderung daran ist kein Grund abzulehnen."""
    base_url, state = mock_backup_api
    state["jobs"][0].update({"compress": "zstd", "prune-backups": {"keep-last": "3"}})
    token = await _setup_backups(client, db_session, test_settings, base_url)
    headers = _auth_header(token)
    jobs = (await client.get("/api/v1/ext/backups/jobs", headers=headers)).json()
    job_ref = next(j["job_ref"] for j in jobs if j["vmid"] == "100")
    retry = await client.post(f"/api/v1/ext/backups/jobs/{job_ref}/retry", headers=headers)
    state["jobs"][0]["schedule"] = "04:00"
    approved = (await client.post(f"/api/v1/actions/{retry.json()['action_id']}/approve", headers=headers)).json()
    assert approved["status"] == "succeeded", approved
    assert state["vzdump_params"][0]["prune-backups"] == "keep-last=3"
    assert state["vzdump_params"][0]["compress"] == "zstd"


def _executor_with_fake_http(job: dict | None, calls: list, post_status: int = 200):
    """Executor gegen einen echten Connector, dessen HTTP-Schicht nur mitschreibt."""
    sys.path.insert(0, str(REPO_EXTENSIONS_DIR / "backups" / "src"))
    from nodvard_deck_ext_backups.capabilities import BackupActionExecutor
    from nodvard_deck_ext_backups.connector import ProxmoxBackupConnector

    class _Response:
        def __init__(self, data, status_code=200):
            self._data = data
            self.status_code = status_code
            self.text = "" if status_code < 400 else '{"data":null}'

        def json(self):
            return {"data": self._data}

    class _Http:
        async def request(self, method, url, **kwargs):
            calls.append((method, url.split("/api2/json")[1], kwargs.get("data") or kwargs.get("json")))
            return _Response(job) if method == "GET" else _Response("UPID:x", post_status)

    connector = ProxmoxBackupConnector(type("C", (), {"http": _Http()})(), base_url="http://x", token_id="a", token_secret="b")

    async def factory():
        return {"primary": connector}

    return BackupActionExecutor(factory)


@pytest.mark.asyncio
async def test_old_retry_proposal_without_job_reference_never_cleans_up():
    """Ein Vorschlag aus einer aelteren Version hat keinen Job im Payload: er laeuft mit
    `keep-all=1`, nicht mit der Regel des Speichers."""
    from nodvard_sdk import Actor, Risk
    from nodvard_sdk.actions import ActionRequest

    calls: list = []
    executor = _executor_with_fake_http(None, calls)
    req = ActionRequest(
        action_type="backup.run", payload={"connection": "primary", "node": "pve2", "vmid": "100", "storage": "backup-pve1"},
        risk=Risk.MEDIUM, proposed_by=Actor.extension("backups"), reason="alt",
    )
    assert (await executor.execute(req)).success
    assert calls == [("POST", "/nodes/pve2/vzdump", {"vmid": "100", "storage": "backup-pve1", "prune-backups": "keep-all=1"})]


@pytest.mark.asyncio
async def test_retry_with_job_but_unreadable_job_or_missing_options_starts_nothing():
    from nodvard_sdk import Actor, Risk
    from nodvard_sdk.actions import ActionRequest

    def request(**payload):
        return ActionRequest(
            action_type="backup.run",
            payload={"connection": "primary", "node": "pve2", "vmid": "100", "storage": "s", "job_id": "j", **payload},
            risk=Risk.MEDIUM, proposed_by=Actor.extension("backups"), reason="x",
        )

    calls: list = []
    unreadable = await _executor_with_fake_http(None, calls).execute(request(options={"storage": "s", "prune-backups": "keep-all=1"}))
    assert not unreadable.success and "nicht lesbar" in unreadable.error
    assert all(method == "GET" for method, _path, _data in calls)

    calls = []
    job = {"id": "j", "storage": "s", "prune-backups": "keep-last=1"}
    without_options = await _executor_with_fake_http(job, calls).execute(request())
    assert not without_options.success and "bitte neu vorschlagen" in without_options.error
    assert all(method == "GET" for method, _path, _data in calls)


@pytest.mark.asyncio
async def test_retry_never_sends_tmpdir_because_proxmox_takes_it_only_from_root():
    """`tmpdir` nimmt Proxmox nur von `root@pam` an, nie von einem API-Token: mitgeschickt
    scheiterte jeder Nachlauf eines Jobs mit eigenem Temp-Ordner."""
    from nodvard_sdk import Actor, Risk
    from nodvard_sdk.actions import ActionRequest

    calls: list = []
    job = {"id": "j", "vmid": "100", "storage": "s", "tmpdir": "/mnt/tmp", "compress": "zstd", "prune-backups": "keep-last=2"}
    executor = _executor_with_fake_http(job, calls)
    from nodvard_deck_ext_backups.job_edit import vzdump_options

    assert "tmpdir" not in vzdump_options(job)
    req = ActionRequest(
        action_type="backup.run",
        payload={"connection": "primary", "node": "pve2", "vmid": "100", "storage": "s", "job_id": "j", "options": vzdump_options(job)},
        risk=Risk.MEDIUM, proposed_by=Actor.extension("backups"), reason="x",
    )
    assert (await executor.execute(req)).success
    assert calls[-1] == ("POST", "/nodes/pve2/vzdump", {"vmid": "100", "storage": "s", "compress": "zstd", "prune-backups": "keep-last=2"})


@pytest.mark.asyncio
async def test_retry_explains_which_proxmox_rights_are_missing_on_403():
    """Die Aufbewahrung geht immer mit, dafuer verlangt Proxmox `Datastore.Allocate` auf dem Speicher.
    Ein 403 nennt das, statt nur "HTTP 403" zu zeigen."""
    from nodvard_sdk import Actor, Risk
    from nodvard_sdk.actions import ActionRequest

    calls: list = []
    executor = _executor_with_fake_http(None, calls, post_status=403)
    req = ActionRequest(
        action_type="backup.run", payload={"connection": "primary", "node": "pve2", "vmid": "100", "storage": "s"},
        risk=Risk.MEDIUM, proposed_by=Actor.extension("backups"), reason="x",
    )
    result = await executor.execute(req)
    assert not result.success
    assert "Datastore.Allocate" in result.error and "nichts gestartet" in result.error
    assert "HTTP 403" in result.error


def test_same_run_options_ignores_number_or_text_and_whitespace():
    sys.path.insert(0, str(REPO_EXTENSIONS_DIR / "backups" / "src"))
    from nodvard_deck_ext_backups.job_edit import same_run_options

    assert same_run_options({"remove": 0, "bwlimit": "100", "mode": "stop "}, {"remove": "0", "bwlimit": 100, "mode": "stop"})
    assert not same_run_options({"prune-backups": "keep-all=1"}, {"prune-backups": "keep-last=9"})
    assert not same_run_options({"storage": "s"}, {"storage": "s", "compress": "zstd"})
    assert not same_run_options(None, {"storage": "s"})


def test_run_retention_picks_the_jobs_rule_and_falls_back_to_keep_all():
    sys.path.insert(0, str(REPO_EXTENSIONS_DIR / "backups" / "src"))
    from nodvard_deck_ext_backups.job_edit import run_retention, vzdump_options

    assert run_retention({"prune-backups": "keep-last=3,keep-weekly=2"}) == {"prune-backups": "keep-last=3,keep-weekly=2"}
    assert run_retention({"prune-backups": {"keep-hourly": "24", "keep-daily": "7"}}) == {"prune-backups": "keep-hourly=24,keep-daily=7"}
    assert run_retention({"prune-backups": "keep-all=1"}) == {"prune-backups": "keep-all=1"}
    assert run_retention({"maxfiles": 4}) == {"maxfiles": "4"}
    for unknown in ({}, None, {"prune-backups": "kaputt"}, {"prune-backups": ""}, {"maxfiles": 0}):
        assert run_retention(unknown) == {"prune-backups": "keep-all=1"}
    options = vzdump_options({"storage": "s", "mode": "stop", "id": "x", "schedule": "02:00", "prune-backups": "keep-last=2", "fleecing": {"enabled": 1}})
    assert options == {"storage": "s", "mode": "stop", "prune-backups": "keep-last=2"}


def test_retry_of_a_job_that_never_prunes_does_not_prune_either():
    """`remove=0` am Job heisst: nie aufraeumen. Ohne den Schluessel gilt in Proxmox `remove=1`,
    der Nachlauf haette dann nach `prune-backups` geloescht."""
    sys.path.insert(0, str(REPO_EXTENSIONS_DIR / "backups" / "src"))
    from nodvard_deck_ext_backups.job_edit import retention_note, vzdump_options

    options = vzdump_options({"storage": "s", "prune-backups": "keep-last=1", "remove": 0})
    assert options["remove"] == 0
    assert retention_note(options) == "Es wird nichts aufgeräumt."
    cleaning = retention_note(vzdump_options({"prune-backups": "keep-last=1"}))
    assert cleaning.startswith("Aufgeräumt wird nach der Aufbewahrung des Jobs")
    assert "auch manuelle und die anderer Jobs" in cleaning


@pytest.mark.asyncio
async def test_retry_passes_remove_0_of_the_job_to_proxmox():
    from nodvard_sdk import Actor, Risk
    from nodvard_sdk.actions import ActionRequest

    calls: list = []
    job = {"id": "j", "vmid": "100", "storage": "s", "prune-backups": "keep-last=1", "remove": 0}
    executor = _executor_with_fake_http(job, calls)
    from nodvard_deck_ext_backups.job_edit import vzdump_options

    req = ActionRequest(
        action_type="backup.run",
        payload={"connection": "primary", "node": "pve2", "vmid": "100", "storage": "s", "job_id": "j", "options": vzdump_options(job)},
        risk=Risk.MEDIUM, proposed_by=Actor.extension("backups"), reason="x",
    )
    assert (await executor.execute(req)).success
    assert calls[-1] == ("POST", "/nodes/pve2/vzdump", {"vmid": "100", "storage": "s", "remove": 0, "prune-backups": "keep-last=1"})


@pytest.mark.asyncio
async def test_job_edit_is_refused_when_the_job_changed_since_the_proposal(client, db_session, test_settings, mock_backup_api):
    """Zwei offene Vorschlaege (3 -> 5 und 3 -> 20), in umgekehrter Reihenfolge bestaetigt:
    der zweite wuerde von 20 auf 5 senken, war aber nur als "mittel" freigegeben."""
    base_url, state = mock_backup_api
    token = await _setup_backups(client, db_session, test_settings, base_url)
    headers = _auth_header(token)
    jobs = (await client.get("/api/v1/ext/backups/jobs", headers=headers)).json()
    job_ref = next(j["job_ref"] for j in jobs if j["vmid"] == "100")
    first = (await client.post(f"/api/v1/ext/backups/jobs/{job_ref}/edit", json={"changes": {"keep-last": 5}}, headers=headers)).json()
    second = (await client.post(f"/api/v1/ext/backups/jobs/{job_ref}/edit", json={"changes": {"keep-last": 20}}, headers=headers)).json()
    assert (first["risk"], second["risk"]) == ("medium", "medium")

    done = (await client.post(f"/api/v1/actions/{second['action_id']}/approve", headers=headers)).json()
    assert done["status"] == "succeeded", done
    refused = (await client.post(f"/api/v1/actions/{first['action_id']}/approve", headers=headers)).json()
    assert refused["status"] == "failed", refused
    assert "seit dem Vorschlag geändert" in refused["result"]["error"]
    assert state["jobs"][0]["prune-backups"] == "keep-last=20,keep-weekly=2"
    assert len(state["job_updates"]) == 1


@pytest.mark.asyncio
async def test_job_edit_proposal_without_snapshot_is_refused_when_it_would_delete():
    """Ein aelterer Vorschlag ohne Stand im Payload: loescht die Aenderung inzwischen Sicherungen,
    gilt sie nur mit hohem Risiko."""
    from nodvard_sdk import Actor, Risk
    from nodvard_sdk.actions import ActionRequest

    calls: list = []
    executor = _executor_with_fake_http({"id": "j", "prune-backups": "keep-last=20", "digest": "d"}, calls)

    def request(risk):
        return ActionRequest(
            action_type="backup.job_update", payload={"connection": "primary", "job_id": "j", "changes": {"keep-last": 5}},
            risk=risk, proposed_by=Actor.extension("backups"), reason="alt",
        )

    result = await executor.execute(request(Risk.MEDIUM))
    assert not result.success and "hohem Risiko" in result.error
    assert all(method == "GET" for method, _path, _data in calls), "nichts darf geschrieben werden"
    assert (await executor.execute(request(Risk.HIGH))).success
    assert (await executor.execute(request(Risk.CRITICAL))).success


@pytest.mark.asyncio
async def test_job_edit_goes_through_the_gate_and_less_retention_is_high_risk(
    client, db_session, test_settings, mock_backup_api
):
    """Backup-Jobs bearbeiten. Zeitplan aendern = mittel; weniger
    aufbewahren = HOCH (Proxmox loescht beim naechsten Lauf). digest wird mitgeschickt."""
    base_url, state = mock_backup_api
    token = await _setup_backups(client, db_session, test_settings, base_url)
    headers = _auth_header(token)
    jobs = (await client.get("/api/v1/ext/backups/jobs", headers=headers)).json()
    job_ref = next(j["job_ref"] for j in jobs if j["vmid"] == "100")

    config = (await client.get(f"/api/v1/ext/backups/jobs/{job_ref}/config", headers=headers)).json()
    assert config == {
        "job_id": "backup-nextcloud", "schedule": "*-*-* 02:30,22:30", "enabled": True, "storage": "backup-pve1",
        "mode": "snapshot", "keep-last": 3, "keep-daily": 0, "keep-weekly": 2, "keep-monthly": 0, "keep-yearly": 0,
    }

    r = await client.post(f"/api/v1/ext/backups/jobs/{job_ref}/edit", json={"changes": {"schedule": "sun 03:00", "keep-monthly": 6}}, headers=headers)
    assert r.status_code == 200, r.text
    proposed = r.json()
    assert (proposed["status"], proposed["risk"]) == ("proposed", "medium")
    assert "job_updates" not in state, "vor der Freigabe darf nichts geschrieben sein"
    reason = (await client.get(f"/api/v1/actions/{proposed['action_id']}", headers=headers)).json()["reason"]
    assert "über die Seite „Proxmox-Backups“ geändert" in reason
    approved = (await client.post(f"/api/v1/actions/{proposed['action_id']}/approve", headers=headers)).json()
    assert approved["status"] == "succeeded", approved
    assert state["job_updates"] == [("backup-nextcloud", {"schedule": "sun 03:00", "prune-backups": "keep-last=3,keep-weekly=2,keep-monthly=6", "digest": "d1"})]
    assert approved["result"]["output"] == "Geändert: Zeitplan *-*-* 02:30,22:30 → sun 03:00, Monatliche – → 6."

    shrink = (await client.post(f"/api/v1/ext/backups/jobs/{job_ref}/edit", json={"changes": {"keep-last": 1}}, headers=headers)).json()
    assert shrink["risk"] == "high"

    for bad in ({"notes-template": "x"}, {"schedule": "02:30; rm -rf /"}, {"keep-last": -1}, {"storage": "../etc"}):
        r = await client.post(f"/api/v1/ext/backups/jobs/{job_ref}/edit", json={"changes": bad}, headers=headers)
        assert r.status_code == 422, bad
    assert (await client.get("/api/v1/ext/backups/jobs/pve2--gibtsnicht--1/config", headers=headers)).status_code == 404


def test_job_edit_reads_the_retention_object_and_keeps_the_other_rules():
    """Proxmox liefert `prune-backups` als Objekt ({"keep-daily": "7", ...}).
    Vorher las parse_prune() daraus ueberall 0 -- "Letzte behalten: 2" schickte dann
    nur noch keep-last=2, taegliche/woechentliche Regeln verschwanden still, als MITTEL."""
    sys.path.insert(0, str(REPO_EXTENSIONS_DIR / "backups" / "src"))
    from nodvard_deck_ext_backups.job_edit import (
        JobEditError,
        build_job_update,
        current_values,
        parse_prune,
    )

    job = {"id": "j", "schedule": "02:00", "prune-backups": {"keep-daily": "7", "keep-weekly": "4"}, "digest": "d"}
    values = current_values(job)
    assert (values["keep-last"], values["keep-daily"], values["keep-weekly"], values["keep-monthly"]) == (0, 7, 4, 0)
    assert "keep-all" not in values

    params, _diff, destructive = build_job_update(job, {"keep-last": 2})
    assert params == {"prune-backups": "keep-last=2,keep-daily=7,keep-weekly=4", "digest": "d"}
    assert destructive is False  # eine Regel mehr behaelt mehr, nicht weniger

    _params, _diff, destructive = build_job_update(job, {"keep-daily": 3})
    assert destructive is True

    # Die Textform gibt es weiterhin.
    assert parse_prune("keep-last=3, keep-daily=7") == {"keep-last": 3, "keep-daily": 7}

    # Stuendliche Regel ist in Nodvard Deck nicht editierbar -- sie darf aber auch nicht verschwinden.
    params, _diff, _destructive = build_job_update({"prune-backups": {"keep-hourly": "24", "keep-daily": "7"}}, {"keep-weekly": 2})
    assert params["prune-backups"] == "keep-hourly=24,keep-daily=7,keep-weekly=2"

    # "Alle behalten": Aufbewahrung nur in Proxmox aenderbar, anderes schon.
    keep_all = {"schedule": "02:00", "prune-backups": {"keep-all": "1"}}
    assert current_values(keep_all)["keep-all"] is True
    with pytest.raises(JobEditError, match="alle Sicherungen"):
        build_job_update(keep_all, {"keep-last": 2})
    params, _diff, _destructive = build_job_update(keep_all, {"schedule": "03:00"})
    assert params == {"schedule": "03:00"}

    # Ohne eigene Regel galt die (unbekannte) des Speichers -- eine eigene Regel kann weniger behalten.
    _params, _diff, destructive = build_job_update({"schedule": "02:00"}, {"keep-last": 2})
    assert destructive is True


@pytest.mark.asyncio
async def test_job_edit_with_retention_object_through_the_gate(client, db_session, test_settings, mock_backup_api):
    """Retention-Objekt ueber die echte Route: Formular zeigt 7/4, weniger Taegliche ist HOCH."""
    base_url, state = mock_backup_api
    state["jobs"][0]["prune-backups"] = {"keep-daily": "7", "keep-weekly": "4"}
    token = await _setup_backups(client, db_session, test_settings, base_url)
    headers = _auth_header(token)
    job_ref = next(j["job_ref"] for j in (await client.get("/api/v1/ext/backups/jobs", headers=headers)).json() if j["vmid"] == "100")

    config = (await client.get(f"/api/v1/ext/backups/jobs/{job_ref}/config", headers=headers)).json()
    assert (config["keep-last"], config["keep-daily"], config["keep-weekly"]) == (0, 7, 4)

    shrink = (await client.post(f"/api/v1/ext/backups/jobs/{job_ref}/edit", json={"changes": {"keep-daily": 2}}, headers=headers)).json()
    assert shrink["risk"] == "high"

    more = (await client.post(f"/api/v1/ext/backups/jobs/{job_ref}/edit", json={"changes": {"keep-last": 2}}, headers=headers)).json()
    assert more["risk"] == "medium"
    approved = (await client.post(f"/api/v1/actions/{more['action_id']}/approve", headers=headers)).json()
    assert approved["status"] == "succeeded", approved
    assert state["job_updates"][-1] == ("backup-nextcloud", {"prune-backups": "keep-last=2,keep-daily=7,keep-weekly=4", "digest": "d1"})


@pytest.mark.asyncio
async def test_create_job_rejects_demo_guest(client, db_session, test_settings, mock_backup_api):
    base_url, state = mock_backup_api
    token = await _setup_backups(client, db_session, test_settings, base_url)
    from nodvard_deck_ext_backups import demo

    connection, vmid = demo.UNPROTECTED_GUEST
    response = await client.post(
        f"/api/v1/ext/backups/unprotected/{connection}/{vmid}/job", headers=_auth_header(token),
        json={"values": {"schedule": "daily", "storage": "backup-pve1", "keep-last": 3}},
    )
    assert response.status_code == 404, response.text
    assert response.json()["detail"] == "Beispieldaten können nur angesehen werden."
    assert "job_creates" not in state


@pytest.mark.asyncio
async def test_create_job_for_an_unprotected_guest_through_the_gate(client, db_session, test_settings, mock_backup_api):
    base_url, state = mock_backup_api
    token = await _setup_backups(client, db_session, test_settings, base_url)
    headers = _auth_header(token)
    connection = (await client.get("/api/v1/ext/backups/jobs", headers=headers)).json()[0]["connection"]
    values = {"schedule": "sun 02:00", "storage": "backup-pve1", "keep-last": 3}
    r = await client.post(f"/api/v1/ext/backups/unprotected/{connection}/104/job", json={"values": values}, headers=headers)
    assert r.status_code == 200, r.text
    assert (r.json()["status"], r.json()["risk"]) == ("proposed", "high")
    assert "job_creates" not in state
    # D-15: vorgeschlagen hat der klickende Nutzer, nicht "die Extension".
    proposed = (await client.get(f"/api/v1/actions/{r.json()['action_id']}", headers=headers)).json()
    assert (proposed["proposed_by_type"], proposed["ext_id"]) == ("user", "backups")
    assert "über die Seite „Proxmox-Backups“ angelegt" in proposed["reason"]
    approved = (await client.post(f"/api/v1/actions/{r.json()['action_id']}/approve", headers=headers)).json()
    assert approved["status"] == "succeeded", approved
    assert state["job_creates"] == [{"schedule": "sun 02:00", "storage": "backup-pve1", "prune-backups": "keep-last=3", "vmid": "104"}]
    assert approved["result"]["output"] == "Backup-Job für VMID 104 angelegt: sun 02:00 auf backup-pve1, behält 3× letzte behalten."

    for bad_vmid, bad_values in (("104", {"storage": "backup-pve1"}), ("1;2", values), ("104", {**values, "notes-template": "x"})):
        bad = await client.post(f"/api/v1/ext/backups/unprotected/{connection}/{bad_vmid}/job", json={"values": bad_values}, headers=headers)
        assert bad.status_code == 422, (bad_vmid, bad_values)
    assert (await client.post("/api/v1/ext/backups/unprotected/gibtsnicht/104/job", json={"values": values}, headers=headers)).status_code == 404


@pytest.mark.asyncio
@pytest.mark.parametrize("retention", [{}, {"keep-last": 0}, {"keep-last": 1}, {"keep-daily": 7}])
async def test_create_job_with_retention_requires_high_risk(
    client, db_session, test_settings, mock_backup_api, retention,
):
    base_url, state = mock_backup_api
    token = await _setup_backups(client, db_session, test_settings, base_url)
    headers = _auth_header(token)
    registered = get_extension_runtime().actions.get("backup.job_create")
    assert registered is not None and registered[1].default_risk.value == "high"
    response = await client.post(
        "/api/v1/ext/backups/unprotected/primary/104/job", headers=headers,
        json={"values": {"schedule": "daily", "storage": "backup-pve1", **retention}},
    )
    assert response.status_code == 200, response.text
    assert (response.json()["status"], response.json()["risk"]) == ("proposed", "high")
    action = (await client.get(f"/api/v1/actions/{response.json()['action_id']}", headers=headers)).json()
    assert "vorhandene Sicherungen" in action["reason"]
    assert "job_creates" not in state


@pytest.mark.asyncio
@pytest.mark.parametrize("retention", [{}, {"keep-last": 1}])
async def test_job_create_executor_rejects_an_old_low_risk_approval(retention):
    from nodvard_sdk import Actor, Risk
    from nodvard_sdk.actions import ActionRequest

    calls: list = []
    executor = _executor_with_fake_http(None, calls)
    request = ActionRequest(
        action_type="backup.job_create",
        payload={"connection": "primary", "vmid": "104", "values": {
            "schedule": "daily", "storage": "backup-pve1", **retention,
        }},
        risk=Risk.LOW, proposed_by=Actor.extension("backups"), reason="Sicherung anlegen",
    )
    result = await executor.execute(request)
    assert not result.success and "hohem Risiko" in result.error
    assert calls == []
    for risk in (Risk.HIGH, Risk.CRITICAL):
        assert (await executor.execute(request.model_copy(update={"risk": risk}))).success
    assert [method for method, _path, _data in calls] == ["POST", "POST"]


@pytest.mark.asyncio
@pytest.mark.parametrize(("path", "payload", "risk"), [
    ("jobs/{job_ref}/edit", {"changes": {"schedule": "sun 03:00"}}, "medium"),
    ("unprotected/primary/104/job", {"values": {
        "schedule": "sun 02:00", "storage": "backup-pve1", "keep-last": 3,
    }}, "high"),
])
async def test_job_configuration_uses_settings_write(client, db_session, test_settings, mock_backup_api, path, payload, risk):
    from nodvard_deck.core import security
    from nodvard_deck.models import Role, RolePermission, User

    base_url, state = mock_backup_api
    owner_token = await _setup_backups(client, db_session, test_settings, base_url)
    jobs = (await client.get("/api/v1/ext/backups/jobs", headers=_auth_header(owner_token))).json()
    job_ref = next(job["job_ref"] for job in jobs if job["vmid"] == "100")
    db_session.add(User(username="backup-editor", password_hash=security.hash_password("editor-password"), roles=[
        Role(name="backup-editors", permissions=[RolePermission(permission="settings.write")]),
    ]))
    await db_session.commit()
    login = await client.post("/api/v1/auth/login", json={"username": "backup-editor", "password": "editor-password"})
    assert login.status_code == 200, login.text

    response = await client.post(
        f"/api/v1/ext/backups/{path.format(job_ref=job_ref)}",
        headers=_auth_header(login.json()["access_token"]), json=payload,
    )
    assert response.status_code == 200, response.text
    assert (response.json()["status"], response.json()["risk"]) == ("proposed", risk)
    assert "job_updates" not in state and "job_creates" not in state


@pytest.mark.asyncio
async def test_retry_unknown_job_ref_returns_404(client, db_session, test_settings, mock_backup_api):
    base_url, _state = mock_backup_api
    token = await _setup_backups(client, db_session, test_settings, base_url)

    res = await client.post("/api/v1/ext/backups/jobs/primary--does-not-exist--999/retry", headers=_auth_header(token))
    assert res.status_code == 404


@pytest.mark.asyncio
async def test_job_without_any_task_history_shows_unknown_not_a_crash(client, db_session, test_settings, mock_backup_api):
    """Ein Job, der noch NIE gelaufen ist, darf nicht wie ein fehlgeschlagener
    aussehen -- das waere eine falsche Alarmierung."""
    base_url, state = mock_backup_api
    state["jobs"].append({"id": "backup-new", "vmid": "999", "storage": "backup-pve1", "schedule": "*-*-* 03:00", "enabled": 1, "node": "pve2"})
    token = await _setup_backups(client, db_session, test_settings, base_url)

    res = await client.get("/api/v1/ext/backups/jobs", headers=_auth_header(token))
    by_vmid = {j["vmid"]: j for j in res.json()}
    assert by_vmid["999"]["last_status"] == "unknown"
    assert by_vmid["999"]["last_run_at"] is None


@pytest.mark.asyncio
async def test_widget_data_endpoint_returns_the_wrapped_envelope(client, db_session, test_settings, mock_backup_api):
    base_url, _state = mock_backup_api
    token = await _setup_backups(client, db_session, test_settings, base_url)

    res = await client.get("/api/v1/ext/backups/widgets/summary", headers=_auth_header(token))
    assert res.status_code == 200, res.text
    body = res.json()
    assert "data" in body and "meta" in body
    assert len(body["data"]) == 2
    # Angezeigt wird ein deutsches Wort, die Farbe haengt weiter am
    # Maschinenwert -- "ok"/"failed" standen vorher roh auf dem Dashboard.
    labels = {"ok": "erfolgreich", "failed": "fehlgeschlagen", "running": "läuft", "unknown": "unbekannt"}
    for job in body["data"]:
        assert job["last_status_label"] == labels[job["last_status"]]
    widgets = (await client.get("/api/v1/widgets", headers=_auth_header(token))).json()
    spec = next(w for w in widgets if w["ext_id"] == "backups")
    assert spec["view"]["item"]["badge"] == {"text": "{{ last_status_label }}", "tone": "{{ tone }}"}
    assert {job["last_status"]: job["tone"] for job in body["data"]} == {"failed": "danger", "ok": "good"}


@pytest.mark.asyncio
@pytest.mark.parametrize("connected", [False, True])
async def test_empty_backups_have_no_success_badge(client, db_session, test_settings, mock_backup_api, connected):
    from nodvard_deck.api.v1 import overview as overview_api

    base_url, state = mock_backup_api
    state["jobs"] = []
    connections = [{"name": "primary", "base_url": base_url, "token_id": _TOKEN_ID}] if connected else []
    token = await _setup_backups_connections(client, db_session, test_settings, connections)
    headers = _auth_header(token)

    jobs = await client.get("/api/v1/ext/backups/jobs", headers=headers)
    assert jobs.status_code == 200, jobs.text
    assert jobs.json() == []
    widget = await client.get("/api/v1/ext/backups/widgets/summary", headers=headers)
    assert widget.status_code == 200, widget.text
    assert widget.json()["data"] == []

    overview_api.reset_cache()
    try:
        overview = await client.get("/api/v1/overview", headers=headers)
        assert overview.status_code == 200, overview.text
        assert overview.json()["backups"] == {
            "total": 0, "ok": 0, "failed": 0, "running": 0, "unknown": 0,
            "failed_names": [], "unreachable_names": [], "coverage_notes": [],
        }
    finally:
        overview_api.reset_cache()

    widgets = (await client.get("/api/v1/widgets", headers=headers)).json()
    spec = next(w for w in widgets if w["ext_id"] == "backups")
    assert spec["view"]["empty_text"] == "Keine Sicherungsjobs gefunden"


@pytest.mark.asyncio
async def test_health_does_not_hide_one_broken_connection_behind_a_working_one(
    client, db_session, test_settings, mock_backup_api
):
    """Korrektur an der ersten Multi-Instanz-Fassung: `healthy=True`, sobald
    IRGENDEINE Verbindung erreichbar war, verdeckte einen echten Teilausfall hinter
    dem Erfolg der anderen. Beweist die Schaerfung: EINE kaputte von ZWEI
    Verbindungen macht die gesamte Extension `healthy=False`, UND `details` zeigt
    fuer jede Verbindung einzeln und explizit, welche es war."""
    sock = socket.socket(socket.AF_INET, socket.SOCK_STREAM)
    sock.bind(("127.0.0.1", 0))
    dead_port = sock.getsockname()[1]
    sock.close()

    base_url, _state = mock_backup_api
    await _setup_backups_connections(
        client, db_session, test_settings,
        [
            {"name": "pve2", "base_url": base_url, "token_id": _TOKEN_ID},
            {"name": "pve1", "base_url": f"http://127.0.0.1:{dead_port}", "token_id": _TOKEN_ID},
        ],
    )

    runtime = get_extension_runtime()
    loaded = runtime.loaded["backups"]
    report = await loaded.instance.health(loaded.ctx)

    assert report.healthy is False  # nicht "True, weil pve2 ja laeuft"
    assert report.details["pve2"]["healthy"] is True
    assert report.details["pve1"]["healthy"] is False
    assert "pve1" in report.message
    assert "pve2" in report.message  # auch der funktionierende Teil bleibt sichtbar


@pytest.mark.asyncio
async def test_widget_and_jobs_endpoints_degrade_cleanly_instead_of_500_on_api_error(
    client, db_session, test_settings
):
    """Live gegen einen echten Proxmox-Knoten gefunden: `ProxmoxBackupApiError`
    fehlte in VIER `except (RuntimeError, NodvardError)`-Klauseln in __init__.py -- ein
    echter Proxmox-API-Fehler (hier: unerreichbar, im echten Fund ein abgelehnter
    Query-Parameter) lief als roher 500 durch statt sauber behandelt zu werden.
    Statt einer leeren Liste ("Keine Backup-Jobs konfiguriert") bzw. 409
    zeigen `/widgets/summary` und `/jobs` jetzt eine Zeile "nicht erreichbar" je
    toter Verbindung -- weiterhin nie ein 500 mit Traceback."""
    import socket

    sock = socket.socket(socket.AF_INET, socket.SOCK_STREAM)
    sock.bind(("127.0.0.1", 0))
    dead_port = sock.getsockname()[1]
    sock.close()

    token = await _setup_backups(client, db_session, test_settings, f"http://127.0.0.1:{dead_port}")

    widget = await client.get("/api/v1/ext/backups/widgets/summary", headers=_auth_header(token))
    assert widget.status_code == 200, widget.text
    [row] = widget.json()["data"]
    assert (row["connection"], row["job_ref"], row["last_status_label"], row["tone"]) == ("primary", "", "nicht erreichbar", "danger")

    jobs = await client.get("/api/v1/ext/backups/jobs", headers=_auth_header(token))
    assert jobs.status_code == 200, jobs.text
    [row] = jobs.json()
    assert (row["connection"], row["last_status"]) == ("primary", "unreachable")
    assert "/cluster/backup" in row["error"]


@pytest.mark.asyncio
async def test_one_unreachable_connection_does_not_hide_the_other_jobs_or_stop_the_watch(
    client, db_session, test_settings, mock_backup_api
):
    """pve1 aus, und das Backup von VM 100 auf pve2 schlaegt fehl (Broken
    Pipe). Vorher: Seite "HTTP 409", Kachel "Keine
    Backup-Jobs konfiguriert", Waechter stuerzte ab -- keine Meldung. Jetzt bleiben
    Jobs von pve2 sichtbar, pve1 steht als "nicht erreichbar" da, und der Waechter meldet
    den Fehlschlag, ohne die bereits gemeldeten Fehlschlaege von pve1 zu vergessen."""
    import json as _json

    sock = socket.socket(socket.AF_INET, socket.SOCK_STREAM)
    sock.bind(("127.0.0.1", 0))
    dead_port = sock.getsockname()[1]
    sock.close()

    base_url, state = mock_backup_api
    token = await _setup_backups_connections(
        client, db_session, test_settings,
        [
            {"name": "pve1", "base_url": f"http://127.0.0.1:{dead_port}", "token_id": _TOKEN_ID},
            {"name": "primary", "base_url": base_url, "token_id": _TOKEN_ID},
        ],
    )
    _make_recent(state)
    headers = _auth_header(token)

    res = await client.get("/api/v1/ext/backups/jobs", headers=headers)
    assert res.status_code == 200, res.text
    rows = res.json()
    real = {j["vmid"]: j for j in rows if j["connection"] == "primary"}
    assert (real["100"]["last_status"], real["102"]["last_status"]) == ("failed", "ok")
    [dead] = [j for j in rows if j["connection"] == "pve1"]
    assert (dead["job_ref"], dead["last_status"]) == ("", "unreachable")

    widget = (await client.get("/api/v1/ext/backups/widgets/summary", headers=headers)).json()["data"]
    assert (widget[0]["connection"], widget[0]["last_status_label"], widget[0]["tone"]) == ("pve1", "nicht erreichbar", "danger")
    assert {r["vmid"] for r in widget if r["connection"] == "primary"} == {"100", "102"}

    # Ein frueher gemeldeter Fehlschlag auf pve1 darf nicht vergessen werden, nur weil
    # pve1 gerade nicht antwortet -- sonst kaeme die Meldung beim naechsten Lauf erneut.
    state_file = Path(str(get_extension_runtime().loaded["backups"].ctx.data_dir)) / "watch-state.json"
    state_file.parent.mkdir(parents=True, exist_ok=True)
    state_file.write_text(_json.dumps({"pve1--backup-x--104": 500, "primary--weg--999": 1}), encoding="utf-8")

    result = await _run_backup_watch()
    assert result == {"checked": 2, "notified": 1}
    notes = await _backup_notifications(db_session)
    assert [n[0] for n in notes] == ["critical"]
    assert notes[0][1].startswith("Backup fehlgeschlagen: ")
    alerted = _read_watch_state(state_file)
    assert set(alerted) == {"pve1--backup-x--104", f"primary--{real['100']['job_id']}--100"}  # der verschwundene pve2-Job ist vergessen


@pytest.mark.asyncio
async def test_lists_and_retries_jobs_across_two_simultaneous_connections_with_colliding_ids(
    client, db_session, test_settings, mock_backup_api
):
    """Mehrere Verbindungen: wie proxmoxs gleichnamiger Test -- ZWEI unabhaengige,
    gleichzeitig konfigurierte Backup-Verbindungen (zwei echte, getrennte Mock-
    Server), die BEIDE denselben Job-Namen und dieselbe VMID vergeben (real
    plausibel: derselbe Job-Name/dieselbe VMID auf pve2 UND pve1). Beweist: (1)
    `list_jobs()` zeigt beide Verbindungen mit unterscheidbarem `connection`-Feld UND
    eindeutigem `job_ref`, (2) ein Retry gegen die 'pve1'-Verbindung trifft wirklich
    den zweiten Mock, nicht den ersten."""
    base_url_a, state_a = mock_backup_api
    app_b, state_b = _build_mock_backup_app()

    sock = socket.socket(socket.AF_INET, socket.SOCK_STREAM)
    sock.bind(("127.0.0.1", 0))
    port_b = sock.getsockname()[1]
    sock.close()
    config_b = uvicorn.Config(app_b, host="127.0.0.1", port=port_b, log_level="warning", lifespan="off")
    server_b = uvicorn.Server(config_b)
    serve_task_b = asyncio.ensure_future(server_b.serve())
    for _ in range(200):
        if server_b.started:
            break
        await asyncio.sleep(0.01)

    try:
        base_url_b = f"http://127.0.0.1:{port_b}"
        token = await _setup_backups_connections(
            client, db_session, test_settings,
            [
                {"name": "pve2", "base_url": base_url_a, "token_id": _TOKEN_ID},
                {"name": "pve1", "base_url": base_url_b, "token_id": _TOKEN_ID},
            ],
        )
        headers = _auth_header(token)

        jobs = (await client.get("/api/v1/ext/backups/jobs", headers=headers)).json()
        assert len(jobs) == 4  # 2 Jobs je Verbindung, 2 Verbindungen
        job_refs = {j["job_ref"] for j in jobs}
        assert len(job_refs) == 4  # trotz identischer Job-IDs/VMIDs auf beiden Seiten eindeutig
        by_connection_and_vmid = {(j["connection"], j["vmid"]): j for j in jobs}
        assert by_connection_and_vmid[("pve2", "100")]["last_status"] == "failed"
        assert by_connection_and_vmid[("pve1", "100")]["last_status"] == "failed"

        mini_job_ref = by_connection_and_vmid[("pve1", "100")]["job_ref"]
        retry = await client.post(f"/api/v1/ext/backups/jobs/{mini_job_ref}/retry", headers=headers)
        assert retry.status_code == 200, retry.text
        action_id = retry.json()["action_id"]
        approve = await client.post(f"/api/v1/actions/{action_id}/approve", headers=headers)
        assert approve.status_code == 200, approve.text
        assert approve.json()["status"] == "succeeded"

        # Der Retry muss den ZWEITEN Mock (pve1) getroffen haben, nicht den ersten (pve2).
        assert state_b["vzdump_calls"] == [{"node": "pve2"}]
        assert state_a["vzdump_calls"] == []
    finally:
        server_b.should_exit = True
        await serve_task_b


@pytest.mark.asyncio
async def test_vm_name_is_enriched_from_a_discovered_proxmox_host(client, db_session, test_settings, mock_backup_api):
    """`ctx.hosts` kennt Proxmox nicht -- die Anreicherung ueber `provider_ref`
    (`qemu/<node>/<vmid>`) ist reine Bonus-Logik, kein harter Vertrag. Simuliert
    hier direkt ueber die DB (wie proxmoxs eigene Discovery es normalerweise
    schreiben wuerde), ohne die proxmox-Extension selbst mit aufzuziehen."""
    from nodvard_deck.models import Host

    base_url, _state = mock_backup_api
    token = await _setup_backups(client, db_session, test_settings, base_url)

    host = Host(name="docker", display_name="Docker-VM", address="10.0.0.85", provider_ext_id="proxmox", provider_ref="primary/qemu/pve2/100")
    db_session.add(host)
    await db_session.flush()

    res = await client.get("/api/v1/ext/backups/jobs", headers=_auth_header(token))
    by_vmid = {j["vmid"]: j for j in res.json()}
    assert by_vmid["100"]["name"] == "Docker-VM"
    assert by_vmid["100"]["host_id"] == host.id
    assert by_vmid["102"]["name"] == "VM 102"  # kein Host entdeckt -> Fallback auf die VMID


# Verbindungen ueber API/UI verwalten -- identisches Muster wie test_ext_proxmox.py, backups haelt eine
# eigene, unabhaengige Verbindungsliste (siehe connector.py-Docstring).


@pytest.mark.asyncio
async def test_connections_crud_full_round_trip(client, db_session, test_settings):
    test_settings.extensions_dir = REPO_EXTENSIONS_DIR
    await extensions_service.discover_and_sync(db_session, test_settings)
    token = await _bootstrap_owner(client)
    enabled = await enable_module(client, "/api/v1/extensions/backups/enable", headers=_auth_header(token))
    assert enabled.status_code == 200, enabled.text
    headers = _auth_header(token)

    empty = await client.get("/api/v1/ext/backups/connections", headers=headers)
    assert empty.status_code == 200, empty.text
    assert empty.json() == []

    created = await client.post(
        "/api/v1/ext/backups/connections",
        json={"name": "pve2", "base_url": "https://192.168.1.23:8006", "token_id": _TOKEN_ID},
        headers=headers,
    )
    assert created.status_code == 201, created.text
    body = created.json()
    assert body == {
        "name": "pve2", "base_url": "https://192.168.1.23:8006", "token_id": _TOKEN_ID,
        "tls_insecure_skip_verify": False, "enabled": True, "has_token": False,
        "tls_fingerprint_sha256": None, "tls_fingerprint_invalid": False,
    }

    token_resp = await client.post(
        "/api/v1/ext/backups/connections/pve2/token", json={"value": _TOKEN_SECRET}, headers=headers,
    )
    assert token_resp.status_code == 204, token_resp.text
    after_token = await client.get("/api/v1/ext/backups/connections", headers=headers)
    assert after_token.json()[0]["has_token"] is True

    # Mit Token schaltet die Route die Zertifikatsprüfung nicht ab, das geht nur im Kern mit Passwort.
    refused = await client.put(
        "/api/v1/ext/backups/connections/pve2", json={"tls_insecure_skip_verify": True}, headers=headers,
    )
    assert refused.status_code == 409, refused.text
    updated = await client.put("/api/v1/ext/backups/connections/pve2", json={"enabled": False}, headers=headers)
    assert updated.status_code == 200, updated.text
    assert updated.json()["enabled"] is False
    assert updated.json()["tls_insecure_skip_verify"] is False
    assert updated.json()["base_url"] == "https://192.168.1.23:8006"  # unverändert, nur ein Feld gepatcht

    deleted = await client.delete("/api/v1/ext/backups/connections/pve2", headers=headers)
    assert deleted.status_code == 204, deleted.text
    after_delete = await client.get("/api/v1/ext/backups/connections", headers=headers)
    assert after_delete.json() == []


@pytest.mark.asyncio
async def test_add_connection_rejects_duplicate_name(client, db_session, test_settings):
    test_settings.extensions_dir = REPO_EXTENSIONS_DIR
    await extensions_service.discover_and_sync(db_session, test_settings)
    token = await _bootstrap_owner(client)
    await enable_module(client, "/api/v1/extensions/backups/enable", headers=_auth_header(token))
    headers = _auth_header(token)
    payload = {"name": "pve1", "base_url": "https://192.168.1.63:8006", "token_id": _TOKEN_ID}

    first = await client.post("/api/v1/ext/backups/connections", json=payload, headers=headers)
    assert first.status_code == 201, first.text
    second = await client.post("/api/v1/ext/backups/connections", json=payload, headers=headers)
    assert second.status_code == 409, second.text


@pytest.mark.asyncio
async def test_token_ersetzen_ueber_einstellungs_endpunkt(client, db_session, test_settings):
    """"Token setzen" lieferte beim zweiten Mal 409: `POST .../connections/{name}/token`
    legt nur an (`ctx.secrets` kennt kein Ersetzen). Die Oberflaeche nimmt deshalb
    `PUT /extensions/backups/secrets`, das anlegt ODER ersetzt."""
    test_settings.extensions_dir = REPO_EXTENSIONS_DIR
    await extensions_service.discover_and_sync(db_session, test_settings)
    token = await _bootstrap_owner(client)
    headers = _auth_header(token)
    await enable_module(client, "/api/v1/extensions/backups/enable", headers=headers)
    payload = {"name": "pve1", "base_url": "https://192.168.1.63:8006", "token_id": _TOKEN_ID}
    assert (await client.post("/api/v1/ext/backups/connections", json=payload, headers=headers)).status_code == 201

    first = await client.post("/api/v1/ext/backups/connections/pve1/token", json={"value": "erst-geheim"}, headers=headers)
    assert first.status_code == 204, first.text
    # Der alte Weg bleibt, wie er war (Kompatibilitaet): ein zweites Anlegen ist ein Konflikt.
    second = await client.post("/api/v1/ext/backups/connections/pve1/token", json={"value": "zweit-geheim"}, headers=headers)
    assert second.status_code == 409, second.text

    body = {"label": "backups-token:pve1", "value": "zweit-geheim"}
    # Ein gespeichertes Token ersetzt der Kern nur mit dem Passwort (wie auf der Seite Tresor).
    refused = await client.put("/api/v1/extensions/backups/secrets", json=body, headers=headers)
    assert refused.status_code == 403 and refused.json()["code"] == "confirm_required", refused.text
    body["current_password"] = "correct-horse-battery"
    replaced = await client.put("/api/v1/extensions/backups/secrets", json=body, headers=headers)
    assert replaced.status_code == 204, replaced.text
    listed = await client.get("/api/v1/ext/backups/connections", headers=headers)
    assert listed.json()[0]["has_token"] is True
    assert "geheim" not in listed.text


@pytest.mark.asyncio
async def test_a_replaced_token_is_used_at_once_without_a_hook(client, db_session, test_settings, mock_backup_api):
    base_url, _state = mock_backup_api
    headers = _auth_header(await _setup_backups(client, db_session, test_settings, base_url))
    loaded = get_extension_runtime().loaded["backups"]

    async def replace(value: str) -> list[dict]:
        body = {"label": "backups-token:primary", "value": value, "current_password": "correct-horse-battery"}
        assert (await client.put("/api/v1/extensions/backups/secrets", json=body, headers=headers)).status_code == 204
        return (await client.get("/api/v1/ext/backups/widgets/summary", headers=headers)).json()["data"]

    rows = await replace("falsch-0000")
    assert [r["last_status"] for r in rows] == ["unreachable"] and "HTTP 401" in rows[0]["error"]
    assert (await loaded.instance.health(loaded.ctx)).healthy is False
    rows = await replace(_TOKEN_SECRET)
    assert {r["vmid"] for r in rows} == {"100", "102"}
    assert (await loaded.instance.health(loaded.ctx)).healthy is True


@pytest.mark.asyncio
async def test_no_token_is_taken_while_two_connections_share_the_name(client, db_session, test_settings):
    test_settings.extensions_dir = REPO_EXTENSIONS_DIR
    await extensions_service.discover_and_sync(db_session, test_settings)
    headers = _auth_header(await _bootstrap_owner(client))
    await enable_module(client, "/api/v1/extensions/backups/enable", headers=headers)
    twice = [{"name": "pve1", "base_url": url, "token_id": _TOKEN_ID} for url in ("https://eins.test:8006", "https://zwei.test:8006")]
    saved = await client.put("/api/v1/extensions/backups/settings", json={"values": {"connections": twice}}, headers=headers)
    assert saved.status_code == 200, saved.text

    refused = await client.post("/api/v1/ext/backups/connections/pve1/token", json={"value": "geheim"}, headers=headers)
    assert refused.status_code == 409 and "mehrfach" in refused.json()["detail"], refused.text
    assert "geheim" not in refused.text


@pytest.mark.asyncio
async def test_update_and_delete_unknown_connection_return_404(client, db_session, test_settings):
    test_settings.extensions_dir = REPO_EXTENSIONS_DIR
    await extensions_service.discover_and_sync(db_session, test_settings)
    token = await _bootstrap_owner(client)
    await enable_module(client, "/api/v1/extensions/backups/enable", headers=_auth_header(token))
    headers = _auth_header(token)

    update = await client.put("/api/v1/ext/backups/connections/ghost", json={"enabled": False}, headers=headers)
    assert update.status_code == 404
    delete = await client.delete("/api/v1/ext/backups/connections/ghost", headers=headers)
    assert delete.status_code == 404


@pytest.mark.asyncio
async def test_disabling_a_connection_removes_it_from_health_without_losing_its_token(
    client, db_session, test_settings, mock_backup_api
):
    base_url, _state = mock_backup_api
    token = await _setup_backups_connections(
        client, db_session, test_settings, [{"name": "primary", "base_url": base_url, "token_id": _TOKEN_ID}],
    )
    headers = _auth_header(token)
    runtime = get_extension_runtime()
    loaded = runtime.loaded["backups"]

    report_enabled = await loaded.instance.health(loaded.ctx)
    assert report_enabled.healthy is True

    disabled = await client.put("/api/v1/ext/backups/connections/primary", json={"enabled": False}, headers=headers)
    assert disabled.status_code == 200, disabled.text
    assert disabled.json()["has_token"] is True

    report_disabled = await loaded.instance.health(loaded.ctx)
    assert report_disabled.healthy is False
    assert report_disabled.message == "Keine Verbindung konfiguriert."

    re_enabled = await client.put("/api/v1/ext/backups/connections/primary", json={"enabled": True}, headers=headers)
    assert re_enabled.status_code == 200, re_enabled.text
    report_re_enabled = await loaded.instance.health(loaded.ctx)
    assert report_re_enabled.healthy is True


@pytest.mark.asyncio
async def test_status_survives_a_task_ring_buffer_full_of_console_sessions(
    client, db_session, test_settings, mock_backup_api
):
    """Live gefunden: `/cluster/tasks` ist ein Ringpuffer der
    letzten ~25 Tasks -- nach ein paar Konsolen-Oeffnungen (vncproxy) war kein
    vzdump mehr darin, ein gesundes Backup stand auf "unbekannt". Der Status muss
    aus dem vollstaendigen Task-Verlauf des Knotens kommen."""
    base_url, state = mock_backup_api
    state["ring_noise"] = [
        {"upid": f"UPID:pve2:vnc{i}", "node": "pve2", "type": "vncproxy", "id": "110", "status": "OK", "starttime": 5000 + i, "endtime": 5001 + i}
        for i in range(30)
    ]
    token = await _setup_backups(client, db_session, test_settings, base_url)

    jobs = (await client.get("/api/v1/ext/backups/jobs", headers=_auth_header(token))).json()
    by_vmid = {j["vmid"]: j for j in jobs}
    assert by_vmid["102"]["last_status"] == "ok"
    assert by_vmid["100"]["last_status"] == "failed"


@pytest.mark.asyncio
async def test_a_running_backup_is_reported_as_running(client, db_session, test_settings, mock_backup_api):
    base_url, state = mock_backup_api
    state["tasks"].append({"upid": "UPID:pve2:run", "node": "pve2", "type": "vzdump", "id": "102", "starttime": 99999})
    token = await _setup_backups(client, db_session, test_settings, base_url)

    jobs = (await client.get("/api/v1/ext/backups/jobs", headers=_auth_header(token))).json()
    assert {j["vmid"]: j["last_status"] for j in jobs}["102"] == "running"


@pytest.mark.asyncio
async def test_widget_offers_retry_only_after_a_failure(client, db_session, test_settings, mock_backup_api):
    """"Erneut versuchen" stand vorher an jedem Job, auch an erfolgreichen. Jetzt:
    nur nach einem Fehlschlag; sonst "Jetzt sichern"; waehrend eines Laufs keiner."""
    base_url, _state = mock_backup_api
    token = await _setup_backups(client, db_session, test_settings, base_url)

    rows = (await client.get("/api/v1/ext/backups/widgets/summary", headers=_auth_header(token))).json()["data"]
    flags = {r["last_status"]: (r["can_retry"], r["can_backup_now"]) for r in rows}
    assert flags["failed"] == (True, False)
    assert flags["ok"] == (False, True)

    widgets = (await client.get("/api/v1/widgets", headers=_auth_header(token))).json()
    spec = next(w for w in widgets if w["ext_id"] == "backups")
    labels = {a["id"]: a["label"] for a in spec["view"]["item"]["actions"]}
    assert labels == {"retry": "Erneut versuchen", "backup_now": "Jetzt sichern"}


# ---------------------------------------------------------------------------
# Backup-Abdeckung: was NICHT gesichert wird
# ---------------------------------------------------------------------------


@pytest.mark.asyncio
async def test_guests_without_any_backup_job_are_listed_and_lead_the_widget(client, db_session, test_settings, mock_backup_api):
    base_url, state = mock_backup_api
    state["not_backed_up"] = [
        {"vmid": 110, "name": "game-win", "type": "qemu"},
        {"vmid": 104, "name": "Teleport", "type": "lxc"},
    ]
    token = await _setup_backups(client, db_session, test_settings, base_url)

    r = await client.get("/api/v1/ext/backups/unprotected", headers=_auth_header(token))
    assert r.status_code == 200, r.text
    body = r.json()
    assert body["errors"] == []
    assert [(g["vmid"], g["name"], g["kind"]) for g in body["guests"]] == [("104", "Teleport", "Container"), ("110", "game-win", "VM")]

    rows = (await client.get("/api/v1/ext/backups/widgets/summary", headers=_auth_header(token))).json()["data"]
    assert [r["name"] for r in rows[:2]] == ["Teleport", "game-win"], "ungesicherte Gaeste zuerst"
    assert (rows[0]["last_status_label"], rows[0]["tone"], rows[0]["job_ref"], rows[0]["storage"]) == ("kein Backup-Job", "warn", "", "kein Backup-Job")
    assert len(rows) == 4
    widgets = (await client.get("/api/v1/widgets", headers=_auth_header(token))).json()
    spec = next(w for w in widgets if w["ext_id"] == "backups")
    # Kein Sicherungs-Knopf fuer Zeilen ohne Job.
    assert [a["show_if"] for a in spec["view"]["item"]["actions"]] == ["{{ can_retry }}", "{{ can_backup_now }}"]
    assert all(r["can_retry"] is False and r["can_backup_now"] is False for r in rows[:2])
    assert (await client.get("/api/v1/ext/backups/unprotected")).status_code == 401


@pytest.mark.asyncio
async def test_jobs_for_all_guests_or_a_pool_are_expanded_not_silently_dropped(client, db_session, test_settings, mock_backup_api):
    """Vorher: `vmid` fehlt bei "alle Gaeste"/Pool-Jobs -> der Job ergab KEINE Zeile."""
    base_url, state = mock_backup_api
    state["jobs"] = [
        {"id": "backup-all-pve2", "all": 1, "exclude": "102", "node": "pve2", "storage": "backup-pi", "schedule": "sun 01:00", "enabled": 1},
        {"id": "backup-pool", "pool": "kritisch", "storage": "backup-pve1", "schedule": "daily", "enabled": 1},
    ]
    token = await _setup_backups(client, db_session, test_settings, base_url)

    jobs = (await client.get("/api/v1/ext/backups/jobs", headers=_auth_header(token))).json()
    by_job = {}
    for row in jobs:
        by_job.setdefault(row["job_id"], []).append(row["vmid"])
    # all + exclude 102 + nur Knoten "pve2": 100 und 103, nicht 104 (pve1).
    assert by_job == {"backup-all-pve2": ["100", "103"], "backup-pool": ["103", "104"]}
    assert next(r for r in jobs if r["vmid"] == "100")["last_status"] == "failed"


@pytest.mark.asyncio
async def test_unprotected_reports_a_broken_connection_instead_of_hiding_it(client, db_session, test_settings, mock_backup_api):
    base_url, state = mock_backup_api
    state["not_backed_up"] = [{"vmid": 110, "name": "game-win", "type": "qemu"}]
    sock = socket.socket(socket.AF_INET, socket.SOCK_STREAM)
    sock.bind(("127.0.0.1", 0))
    dead_port = sock.getsockname()[1]
    sock.close()
    token = await _setup_backups_connections(client, db_session, test_settings, [
        {"name": "pve2", "base_url": base_url, "token_id": _TOKEN_ID},
        {"name": "kaputt", "base_url": f"http://127.0.0.1:{dead_port}", "token_id": _TOKEN_ID},
    ])

    body = (await client.get("/api/v1/ext/backups/unprotected", headers=_auth_header(token))).json()
    assert [g["connection"] for g in body["guests"]] == ["pve2"]
    assert [e["connection"] for e in body["errors"]] == ["kaputt"]


# ---------------------------------------------------------------------------
# Backup-Waechter: Fehlschlag einmal melden, Erholung einmal melden
# ---------------------------------------------------------------------------


_FRESH = int(time.time()) - 86400
"""Gestern. Der Mock steht in den 1970ern; fuer die Waechter-Tests, die nur Fehlschlaege pruefen, ruecken
`_make_recent` und die Zeiten unten alles auf "gestern", damit die Meldung "Backup zu alt" nicht dazukommt."""


def _make_recent(state) -> None:
    for task in state["tasks"]:
        for field in ("starttime", "endtime"):
            if field in task:
                task[field] += _FRESH
    for files in state["backup_files"].values():
        for row in files:
            row["ctime"] += _FRESH


async def _run_backup_watch() -> dict:
    handler = get_extension_runtime().scheduler.get("backups", "watch")
    assert handler is not None
    return await handler()


async def _backup_notifications(db_session) -> list[tuple[str, str]]:
    from nodvard_deck.models import Notification as NotificationRow

    rows = (await db_session.execute(
        select(NotificationRow).where(NotificationRow.source_ext_id == "backups").order_by(NotificationRow.ts)
    )).scalars().all()
    return [(r.severity, r.title) for r in rows]


@pytest.mark.asyncio
async def test_backup_watch_reports_a_failure_once_and_the_recovery_once(client, db_session, test_settings, mock_backup_api):
    base_url, state = mock_backup_api
    await _setup_backups(client, db_session, test_settings, base_url)
    _make_recent(state)

    # Ausgangslage im Mock: VM100 zuletzt fehlgeschlagen (Broken pipe), VM102 ok.
    assert (await _run_backup_watch())["notified"] == 1
    assert (await _run_backup_watch())["notified"] == 0, "derselbe Fehlschlag wird nicht erneut gemeldet"

    # Ein laufender Wiederholungsversuch ist noch kein "wieder in Ordnung".
    state["tasks"].append({"upid": "UPID:pve2:3", "node": "pve2", "type": "vzdump", "id": "100", "starttime": _FRESH + 5000})
    assert (await _run_backup_watch())["notified"] == 0

    state["tasks"][-1].update({"status": "OK", "endtime": _FRESH + 5300})
    assert (await _run_backup_watch())["notified"] == 1

    notes = await _backup_notifications(db_session)
    assert [n[0] for n in notes] == ["critical", "info"]
    assert notes[0][1].startswith("Backup fehlgeschlagen: ")
    assert notes[1][1].startswith("Backup wieder erfolgreich: ")


# ---------------------------------------------------------------------------
# Wartungsfenster: stumme Meldung nach dem Fenster einmal nachholen (PR #41, bekannte Grenze)
# ---------------------------------------------------------------------------


class _RecordingChannel:
    channel_id = "test-kanal"
    label = "Test-Kanal"

    def __init__(self) -> None:
        self.received: list = []

    async def send(self, notification) -> None:
        self.received.append(notification)

    async def test(self):
        raise NotImplementedError


def _window(host_ids, *, minutes_ago: int) -> list[dict]:
    """Fenster von 60 Minuten: Start vor 5 Minuten läuft gerade, vor 90 Minuten ist es schon vorbei."""
    from window_helpers import window

    return [window(host_ids, minutes_ago=minutes_ago)]


async def _backup_window_setup(client, db_session, test_settings, base_url, state) -> tuple[str, _RecordingChannel]:
    """Backups-Verbindung, VM 100 als entdeckter Host (Meldungen tragen dessen ID), ein
    Test-Kanal und ein laufendes Wartungsfenster fuer genau diesen Host."""
    from nodvard_sdk.capabilities import NotificationChannel

    from nodvard_deck.models import Host
    from nodvard_deck.services import settings as settings_service

    await _setup_backups(client, db_session, test_settings, base_url)
    _make_recent(state)
    host = Host(name="docker", display_name="Docker-VM", address="10.0.0.85", provider_ext_id="proxmox", provider_ref="primary/qemu/pve2/100")
    db_session.add(host)
    await db_session.flush()
    channel = _RecordingChannel()
    get_extension_runtime().capabilities.provide("test-ext", NotificationChannel, channel)
    await settings_service.set_global(db_session, "maintenance.windows", _window([host.id], minutes_ago=5))
    return host.id, channel


async def _end_window(db_session, host_id: str) -> None:
    from nodvard_deck.services import settings as settings_service

    await settings_service.set_global(db_session, "maintenance.windows", _window([host_id], minutes_ago=90))


async def _backup_deliveries(db_session) -> list[tuple[str, str]]:
    from nodvard_deck.models import Notification as NotificationRow
    from nodvard_deck.models import NotificationDelivery

    rows = (await db_session.execute(
        select(NotificationRow.title, NotificationDelivery.status)
        .join(NotificationDelivery, NotificationDelivery.notification_id == NotificationRow.id)
        .where(NotificationRow.source_ext_id == "backups").order_by(NotificationRow.ts, NotificationDelivery.id)
    )).all()
    return [(title, status) for title, status in rows]


@pytest.mark.asyncio
async def test_backup_failure_in_the_window_is_announced_once_after_it_if_still_failed(
    client, db_session, test_settings, mock_backup_api, window_clock
):
    """Das Backup laeuft nachts im Fenster und schlaegt fehl: im Fenster ein stummer
    Eintrag (auch bei vielen Pruefungen), danach genau eine hoerbare Meldung."""
    base_url, state = mock_backup_api
    host_id, channel = await _backup_window_setup(client, db_session, test_settings, base_url, state)

    for _ in range(4):
        await _run_backup_watch()
    assert channel.received == []
    assert await _backup_deliveries(db_session) == [("Backup fehlgeschlagen: Docker-VM", "suppressed")]

    await _end_window(db_session, host_id)
    assert (await _run_backup_watch())["notified"] == 1
    for _ in range(3):
        assert (await _run_backup_watch())["notified"] == 0, "nach dem Fenster genau einmal"
    assert [n.title for n in channel.received] == ["Backup fehlgeschlagen: Docker-VM (seit dem Wartungsfenster)"]
    assert "Wartungsfenster" in channel.received[0].body
    assert "Seite „Proxmox-Backups“" in channel.received[0].body
    assert channel.received[0].payload == {"notification_type": "backups.failed", "host_id": host_id}

    state["tasks"].append({"upid": "UPID:pve2:3", "node": "pve2", "type": "vzdump", "id": "100", "status": "OK", "starttime": _FRESH + 5000, "endtime": _FRESH + 5300})
    await _run_backup_watch()
    assert [(n.title, n.payload) for n in channel.received][1:] == [("Backup wieder erfolgreich: Docker-VM", {"notification_type": "backups.recovered", "host_id": host_id})]


@pytest.mark.asyncio
async def test_backup_retried_successfully_in_the_window_brings_no_push_afterwards(
    client, db_session, test_settings, mock_backup_api, window_clock
):
    """Fehlschlag und erfolgreicher Wiederholungsversuch beide im Fenster: nur Verlauf,
    kein Push -- auch die Entwarnung nicht (sie gehoert jetzt ebenfalls zum Host)."""
    base_url, state = mock_backup_api
    host_id, channel = await _backup_window_setup(client, db_session, test_settings, base_url, state)

    await _run_backup_watch()
    state["tasks"].append({"upid": "UPID:pve2:3", "node": "pve2", "type": "vzdump", "id": "100", "status": "OK", "starttime": _FRESH + 5000, "endtime": _FRESH + 5300})
    await _run_backup_watch()
    await _end_window(db_session, host_id)
    for _ in range(3):
        assert (await _run_backup_watch())["notified"] == 0
    assert channel.received == []
    assert await _backup_deliveries(db_session) == [
        ("Backup fehlgeschlagen: Docker-VM", "suppressed"),
        ("Backup wieder erfolgreich: Docker-VM", "suppressed"),
    ]


async def _start_window(db_session, host_id: str) -> None:
    from nodvard_deck.services import settings as settings_service

    await settings_service.set_global(db_session, "maintenance.windows", _window([host_id], minutes_ago=5))


_OK_TASK = {"upid": "UPID:pve2:3", "node": "pve2", "type": "vzdump", "id": "100", "status": "OK", "starttime": _FRESH + 5000, "endtime": _FRESH + 5300}


@pytest.mark.asyncio
async def test_backup_all_clear_for_a_heard_failure_comes_after_the_window(
    client, db_session, test_settings, mock_backup_api, window_clock
):
    """Aus dem Review: der Fehlschlag kam hoerbar (kein Fenster), der erfolgreiche Lauf
    faellt ins Fenster. Im Fenster bleibt die Entwarnung still, danach kommt sie genau
    einmal -- sonst bliebe der gehoerte Alarm auf dem Handy offen."""
    base_url, state = mock_backup_api
    host_id, channel = await _backup_window_setup(client, db_session, test_settings, base_url, state)
    await _end_window(db_session, host_id)
    assert (await _run_backup_watch())["notified"] == 1
    assert [n.title for n in channel.received] == ["Backup fehlgeschlagen: Docker-VM"]

    await _start_window(db_session, host_id)
    state["tasks"].append(dict(_OK_TASK))
    assert (await _run_backup_watch())["notified"] == 1  # die stumme Entwarnung im Verlauf
    for _ in range(2):
        assert (await _run_backup_watch())["notified"] == 0, "im Fenster keine weitere Meldung"
    assert len(channel.received) == 1

    await _end_window(db_session, host_id)
    assert (await _run_backup_watch())["notified"] == 1
    for _ in range(2):
        assert (await _run_backup_watch())["notified"] == 0, "nach dem Fenster genau einmal"
    assert [(n.title, n.payload) for n in channel.received][1:] == [
        ("Backup wieder erfolgreich: Docker-VM (im Wartungsfenster)", {"notification_type": "backups.recovered", "host_id": host_id}),
    ]
    assert await _backup_deliveries(db_session) == [
        ("Backup fehlgeschlagen: Docker-VM", "sent"),
        ("Backup wieder erfolgreich: Docker-VM", "suppressed"),
        ("Backup wieder erfolgreich: Docker-VM (im Wartungsfenster)", "sent"),
    ]


@pytest.mark.asyncio
async def test_backup_push_from_after_the_window_is_closed_by_the_next_nights_success(
    client, db_session, test_settings, mock_backup_api, window_clock
):
    """Der Ablauf, den die Nachmeldung selbst erzeugt: Fehlschlag im Fenster (still), nach
    dem Fenster hoerbar nachgemeldet, der naechste nachtliche Lauf gelingt wieder im Fenster.
    Die Entwarnung kommt danach -- der Push bleibt nicht offen."""
    base_url, state = mock_backup_api
    host_id, channel = await _backup_window_setup(client, db_session, test_settings, base_url, state)
    await _run_backup_watch()
    await _end_window(db_session, host_id)
    await _run_backup_watch()

    await _start_window(db_session, host_id)
    state["tasks"].append(dict(_OK_TASK))
    await _run_backup_watch()
    await _end_window(db_session, host_id)
    await _run_backup_watch()
    await _run_backup_watch()
    assert [n.title for n in channel.received] == [
        "Backup fehlgeschlagen: Docker-VM (seit dem Wartungsfenster)",
        "Backup wieder erfolgreich: Docker-VM (im Wartungsfenster)",
    ]


@pytest.mark.asyncio
async def test_backup_pending_all_clear_is_dropped_when_the_job_fails_again(
    client, db_session, test_settings, mock_backup_api, window_clock
):
    base_url, state = mock_backup_api
    host_id, channel = await _backup_window_setup(client, db_session, test_settings, base_url, state)
    await _end_window(db_session, host_id)
    await _run_backup_watch()
    await _start_window(db_session, host_id)
    state["tasks"].append(dict(_OK_TASK))
    await _run_backup_watch()
    state["tasks"].append({**_OK_TASK, "upid": "UPID:pve2:4", "status": "job errors", "starttime": _FRESH + 6000, "endtime": _FRESH + 6300})
    await _run_backup_watch()  # neuer Fehlschlag, still im Fenster
    await _end_window(db_session, host_id)
    await _run_backup_watch()
    await _run_backup_watch()
    assert [n.title for n in channel.received] == [
        "Backup fehlgeschlagen: Docker-VM",
        "Backup fehlgeschlagen: Docker-VM (seit dem Wartungsfenster)",
    ]


@pytest.mark.asyncio
async def test_backup_watch_runs_against_an_older_core_without_the_new_answers(
    client, db_session, test_settings, mock_backup_api, monkeypatch, window_clock
):
    """Aelterer Kern: `send()` liefert nichts, `would_suppress()` gibt es nicht. Kein
    Absturz, der Waechter laeuft wie vor der Nachmeldung."""
    from nodvard_deck.ext.context import NotifyHandle

    real_send = NotifyHandle.send

    async def old_send(self, notification, *, raise_on_failure=False):
        await real_send(self, notification, raise_on_failure=raise_on_failure)

    monkeypatch.setattr(NotifyHandle, "send", old_send)
    monkeypatch.delattr(NotifyHandle, "would_suppress")

    base_url, state = mock_backup_api
    host_id, channel = await _backup_window_setup(client, db_session, test_settings, base_url, state)
    for _ in range(2):
        await _run_backup_watch()
    state["tasks"].append(dict(_OK_TASK))
    assert (await _run_backup_watch())["notified"] == 1
    assert await _backup_deliveries(db_session) == [
        ("Backup fehlgeschlagen: Docker-VM", "suppressed"), ("Backup wieder erfolgreich: Docker-VM", "suppressed"),
    ]


# ---------------------------------------------------------------------------
# Backup-Waechter: "Backup zu alt" (juengste erfolgreiche Sicherung aelter als N Tage)
# ---------------------------------------------------------------------------

DAY = 86400


def _vzdump(number: int, vmid: int, *, ago: float, ok: bool = True, node: str = "pve2") -> dict:
    """Ein VZDump-Lauf, der vor `ago` Sekunden begann und 5 Minuten dauerte."""
    start = int(time.time() - ago)
    return {
        "upid": f"UPID:{node}:{number}", "node": node, "type": "vzdump", "id": str(vmid),
        "status": "OK" if ok else "vma_queue_write: write error - Broken pipe", "starttime": start, "endtime": start + 300,
    }


async def _age_setup(client, db_session, test_settings, mock_backup_api, *, settings: dict | None = None):
    """Beide VMs (100 "Docker-VM", 102 "Monitoring-VM") sind als Hosts entdeckt und frisch gesichert, keine Dateien
    auf den Speichern. -> (Mock-Zustand, {VMID: Host-ID})."""
    from nodvard_deck.models import Host

    base_url, state = mock_backup_api
    await _setup_backups(client, db_session, test_settings, base_url)
    if settings:
        record = await db_session.get(ExtensionRecord, "backups")
        record.settings = {**record.settings, **settings}
        await db_session.flush()
    state["tasks"] = [_vzdump(1, 100, ago=3600), _vzdump(2, 102, ago=7200)]
    state["backup_files"] = {}
    host_ids = {}
    for vmid, name in (("100", "Docker-VM"), ("102", "Monitoring-VM")):
        host = Host(name=f"vm-{vmid}", display_name=name, address=f"192.168.2.{vmid}", provider_ext_id="proxmox", provider_ref=f"primary/qemu/pve2/{vmid}")
        db_session.add(host)
        await db_session.flush()
        host_ids[vmid] = host.id
    return state, host_ids


async def _backup_payloads(db_session) -> dict[str, dict]:
    from nodvard_deck.models import Notification as NotificationRow

    rows = (await db_session.execute(
        select(NotificationRow).where(NotificationRow.source_ext_id == "backups").order_by(NotificationRow.ts)
    )).scalars().all()
    return {r.title: r.payload for r in rows}


@pytest.mark.asyncio
async def test_backup_age_reports_an_old_backup_once_and_the_recovery_with_a_new_one(client, db_session, test_settings, mock_backup_api):
    from nodvard_deck.models import Notification as NotificationRow

    state, host_ids = await _age_setup(client, db_session, test_settings, mock_backup_api)
    assert (await _run_backup_watch())["notified"] == 0, "frische Sicherungen melden nichts"

    state["tasks"][1] = _vzdump(2, 102, ago=4 * DAY)
    assert (await _run_backup_watch())["notified"] == 1
    for _ in range(3):
        assert (await _run_backup_watch())["notified"] == 0, "derselbe Zustand wird nicht erneut gemeldet"
    assert await _backup_notifications(db_session) == [("warning", "Backup zu alt: Monitoring-VM")]
    assert (await _backup_payloads(db_session))["Backup zu alt: Monitoring-VM"] == {
        "notification_type": "backups.old",
        "host_id": host_ids["102"], "path": f"/ext/backups/backups?host={host_ids['102']}",
    }
    body = (await db_session.execute(select(NotificationRow.body).where(NotificationRow.title == "Backup zu alt: Monitoring-VM"))).scalar_one()
    assert "älter als 3 Tage" in body and "UTC" in body

    state["tasks"].append(_vzdump(3, 102, ago=60))
    assert (await _run_backup_watch())["notified"] == 1
    assert (await _run_backup_watch())["notified"] == 0
    assert await _backup_notifications(db_session) == [("warning", "Backup zu alt: Monitoring-VM"), ("info", "Backup wieder aktuell: Monitoring-VM")]
    state_file = Path(str(get_extension_runtime().loaded["backups"].ctx.data_dir)) / "watch-state.json"
    assert not [k for k in _read_watch_state(state_file) if k.startswith("age:")]


GRACE = 6 * 3600


@pytest.mark.asyncio
async def test_backup_age_limit_is_exact_in_days_plus_the_grace_period(client, db_session, test_settings, mock_backup_api, monkeypatch):
    """Frist = Tage + 6 Stunden Luft: bis auf die Sekunde genau noch in Ordnung, eine Sekunde mehr nicht."""
    state, _host_ids = await _age_setup(client, db_session, test_settings, mock_backup_api, settings={"backup_max_age_days": 2})
    watch_module = sys.modules["nodvard_deck_ext_backups.watch"]
    last = state["tasks"][1]["endtime"]  # VM 102; die Sicherung von VM 100 ist eine Stunde juenger

    for offset in (2 * DAY, 2 * DAY + GRACE - 1, 2 * DAY + GRACE):
        monkeypatch.setattr(watch_module, "_now", lambda offset=offset: last + offset)
        assert (await _run_backup_watch())["notified"] == 0, offset
    monkeypatch.setattr(watch_module, "_now", lambda: last + 2 * DAY + GRACE + 1)
    assert (await _run_backup_watch())["notified"] == 1
    assert await _backup_notifications(db_session) == [("warning", "Backup zu alt: Monitoring-VM")]


@pytest.mark.asyncio
async def test_backup_age_one_day_in_the_settings_counts_as_two_days(client, db_session, test_settings, mock_backup_api):
    """Ein gespeicherter Wert 1 (frueher erlaubt) gilt als 2, nicht als ungueltig (dann waeren es 3) und nicht als 1
    (dann gaebe es fast taeglich Alarm und Entwarnung)."""
    state, _host_ids = await _age_setup(client, db_session, test_settings, mock_backup_api, settings={"backup_max_age_days": 1})
    state["tasks"][1] = _vzdump(2, 102, ago=2 * DAY + 5 * 3600)
    assert (await _run_backup_watch())["notified"] == 0
    state["tasks"][1] = _vzdump(2, 102, ago=2 * DAY + 7 * 3600)
    assert (await _run_backup_watch())["notified"] == 1
    from nodvard_deck.models import Notification as NotificationRow

    body = (await db_session.execute(select(NotificationRow.body))).scalar_one()
    assert "älter als 2 Tage" in body


@pytest.mark.asyncio
async def test_backup_age_threshold_setting_is_used_and_invalid_values_fall_back_to_the_default(
    client, db_session, test_settings, mock_backup_api
):
    state, _host_ids = await _age_setup(client, db_session, test_settings, mock_backup_api, settings={"backup_max_age_days": 7})
    state["tasks"][1] = _vzdump(2, 102, ago=6.5 * DAY)
    assert (await _run_backup_watch())["notified"] == 0
    state["tasks"][1] = _vzdump(2, 102, ago=7.5 * DAY)
    assert (await _run_backup_watch())["notified"] == 1
    from nodvard_deck.models import Notification as NotificationRow

    body = (await db_session.execute(select(NotificationRow.body))).scalar_one()
    assert "älter als 7 Tage" in body


@pytest.mark.asyncio
@pytest.mark.parametrize("bad_value", ["abc", "5", 0, -3, 61, 100, 2.5, True, None, [], {"a": 1}])
async def test_backup_age_uses_the_default_for_an_invalid_setting(client, db_session, test_settings, mock_backup_api, bad_value):
    state, _host_ids = await _age_setup(client, db_session, test_settings, mock_backup_api, settings={"backup_max_age_days": bad_value})
    state["tasks"][1] = _vzdump(2, 102, ago=2.5 * DAY)
    assert (await _run_backup_watch())["notified"] == 0
    state["tasks"][1] = _vzdump(2, 102, ago=3.5 * DAY)
    assert (await _run_backup_watch())["notified"] == 1


@pytest.mark.asyncio
async def test_backup_age_counts_the_latest_success_not_the_latest_run(client, db_session, test_settings, mock_backup_api):
    """Der letzte Lauf kann fehlgeschlagen sein; entscheidend ist der letzte, der gelang."""
    state, _host_ids = await _age_setup(client, db_session, test_settings, mock_backup_api)
    state["tasks"] = [_vzdump(1, 100, ago=2 * DAY), _vzdump(2, 100, ago=600, ok=False), _vzdump(3, 102, ago=3600)]
    await _run_backup_watch()
    assert await _backup_notifications(db_session) == [("critical", "Backup fehlgeschlagen: Docker-VM")], "2 Tage sind nicht zu alt"


@pytest.mark.asyncio
async def test_backup_age_adds_nothing_while_a_failure_alarm_for_the_same_vm_is_open(client, db_session, test_settings, mock_backup_api):
    state, _host_ids = await _age_setup(client, db_session, test_settings, mock_backup_api)
    state["tasks"] = [_vzdump(1, 100, ago=5 * DAY), _vzdump(2, 100, ago=DAY, ok=False), _vzdump(3, 102, ago=3600)]
    assert (await _run_backup_watch())["notified"] == 1
    for _ in range(3):
        assert (await _run_backup_watch())["notified"] == 0
    assert await _backup_notifications(db_session) == [("critical", "Backup fehlgeschlagen: Docker-VM")]

    state["tasks"].append(_vzdump(4, 100, ago=60))
    assert (await _run_backup_watch())["notified"] == 1
    assert await _backup_notifications(db_session) == [
        ("critical", "Backup fehlgeschlagen: Docker-VM"), ("info", "Backup wieder erfolgreich: Docker-VM"),
    ]
    assert (await _run_backup_watch())["notified"] == 0


@pytest.mark.asyncio
async def test_backup_age_alarm_stays_open_and_recovers_next_to_a_later_failure(client, db_session, test_settings, mock_backup_api):
    state, _host_ids = await _age_setup(client, db_session, test_settings, mock_backup_api)
    state["tasks"] = [_vzdump(1, 100, ago=5 * DAY), _vzdump(2, 102, ago=3600)]
    assert (await _run_backup_watch())["notified"] == 1  # zu alt, noch kein Fehlschlag
    state["tasks"].append(_vzdump(3, 100, ago=600, ok=False))
    assert (await _run_backup_watch())["notified"] == 1  # jetzt auch der Fehlschlag
    assert (await _run_backup_watch())["notified"] == 0
    state["tasks"].append(_vzdump(4, 100, ago=60))
    assert (await _run_backup_watch())["notified"] == 2  # beides ist erledigt
    assert [t for _sev, t in await _backup_notifications(db_session)] == [
        "Backup zu alt: Docker-VM", "Backup fehlgeschlagen: Docker-VM",
        "Backup wieder erfolgreich: Docker-VM", "Backup wieder aktuell: Docker-VM",
    ]


@pytest.mark.asyncio
@pytest.mark.parametrize(
    ("skip", "expected"),
    [
        (["102"], []),
        ([" MONITORING-VM ", ""], []),
        (["primary/102"], []),
        (["103", "other/102", "docker-vm"], ["Backup zu alt: Monitoring-VM"]),
        ("102", ["Backup zu alt: Monitoring-VM"]),
    ],
)
async def test_backup_age_skip_list_takes_vmids_names_and_connection_vmid(
    client, db_session, test_settings, mock_backup_api, skip, expected
):
    state, _host_ids = await _age_setup(client, db_session, test_settings, mock_backup_api, settings={"backup_age_skip": skip})
    state["tasks"][1] = _vzdump(2, 102, ago=9 * DAY)
    await _run_backup_watch()
    assert [t for _sev, t in await _backup_notifications(db_session)] == expected


@pytest.mark.asyncio
async def test_backup_age_forgets_a_vm_that_moves_to_the_skip_list(client, db_session, test_settings, mock_backup_api):
    state, _host_ids = await _age_setup(client, db_session, test_settings, mock_backup_api)
    state["tasks"][1] = _vzdump(2, 102, ago=9 * DAY)
    await _run_backup_watch()
    state_file = Path(str(get_extension_runtime().loaded["backups"].ctx.data_dir)) / "watch-state.json"
    assert "age:primary--102" in _read_watch_state(state_file)
    record = await db_session.get(ExtensionRecord, "backups")
    record.settings = {**record.settings, "backup_age_skip": ["102"]}
    await db_session.flush()
    assert (await _run_backup_watch())["notified"] == 0
    assert "age:primary--102" not in _read_watch_state(state_file)


@pytest.mark.asyncio
async def test_backup_age_ignores_guests_without_job_and_without_backup_and_acknowledged_ones(
    client, db_session, test_settings, mock_backup_api
):
    state, _host_ids = await _age_setup(
        client, db_session, test_settings, mock_backup_api,
        settings={"acknowledged_unprotected": [{"connection": "primary", "vmid": "106", "note": "Test"}]},
    )
    state["not_backed_up"] = [
        {"vmid": 105, "name": "neue-vm", "type": "qemu"},  # ohne Job, ohne Sicherung
        {"vmid": 106, "name": "bewusst-ohne", "type": "qemu"},  # ohne Job, alte Sicherung, aber "bewusst ohne Backup"
    ]
    state["backup_files"] = {"backup-pve1": [
        {"volid": "backup-pve1:backup/vzdump-qemu-106-x.vma.zst", "vmid": 106, "subtype": "qemu", "ctime": int(time.time()) - 40 * DAY, "size": 1},
    ]}
    for _ in range(3):
        assert (await _run_backup_watch())["notified"] == 0
    assert await _backup_notifications(db_session) == []


@pytest.mark.asyncio
async def test_backup_age_watches_a_guest_whose_job_is_gone_but_has_backups_left(
    client, db_session, test_settings, mock_backup_api, monkeypatch
):
    state, _host_ids = await _age_setup(client, db_session, test_settings, mock_backup_api)
    state["jobs"] = [state["jobs"][0]]  # der Job von VM 102 ist geloescht
    state["tasks"] = [_vzdump(1, 100, ago=3600)]
    state["not_backed_up"] = [{"vmid": 102, "name": "Monitoring", "type": "qemu"}]
    old = int(time.time()) - 5 * DAY
    state["backup_files"] = {"backup-pve1": [
        {"volid": "backup-pve1:backup/vzdump-qemu-102-a.vma.zst", "vmid": 102, "subtype": "qemu", "ctime": old - DAY, "size": 1},
        {"volid": "backup-pve1:backup/vzdump-qemu-102-b.vma.zst", "vmid": 102, "subtype": "qemu", "ctime": old, "size": 1},
    ]}
    assert (await _run_backup_watch())["notified"] == 1
    assert (await _run_backup_watch())["notified"] == 0
    assert await _backup_notifications(db_session) == [("warning", "Backup zu alt: Monitoring-VM")]

    state["backup_files"]["backup-pve1"].append(
        {"volid": "backup-pve1:backup/vzdump-qemu-102-c.vma.zst", "vmid": 102, "subtype": "qemu", "ctime": int(time.time()) - 600, "size": 1}
    )
    # Die Speicher werden nur alle drei Stunden gelesen: die neue Datei zaehlt ab dem naechsten Lesen.
    monkeypatch.setattr(sys.modules["nodvard_deck_ext_backups.watch"], "_now", lambda: time.time() + 3 * 3600)
    assert (await _run_backup_watch())["notified"] == 1
    assert (await _backup_notifications(db_session))[-1] == ("info", "Backup wieder aktuell: Monitoring-VM")


@pytest.mark.asyncio
async def test_backup_age_takes_the_newer_of_run_history_and_files(client, db_session, test_settings, mock_backup_api):
    """Ein Lauf-Verlauf ohne Erfolg (oder zu kurz) und eine frische Datei auf dem Speicher: nichts zu melden."""
    state, _host_ids = await _age_setup(client, db_session, test_settings, mock_backup_api)
    state["tasks"][1] = _vzdump(2, 102, ago=9 * DAY)
    state["backup_files"] = {"backup-pve1": [
        {"volid": "backup-pve1:backup/vzdump-qemu-102-a.vma.zst", "vmid": 102, "subtype": "qemu", "ctime": int(time.time()) - 3600, "size": 1},
    ]}
    assert (await _run_backup_watch())["notified"] == 0


@pytest.mark.asyncio
async def test_backup_age_reports_a_disabled_job(client, db_session, test_settings, mock_backup_api):
    state, _host_ids = await _age_setup(client, db_session, test_settings, mock_backup_api)
    state["jobs"][1]["enabled"] = 0
    state["tasks"][1] = _vzdump(2, 102, ago=6 * DAY)
    assert (await _run_backup_watch())["notified"] == 1
    assert await _backup_notifications(db_session) == [("warning", "Backup zu alt: Monitoring-VM")]


def _age_state_keys() -> list[str]:
    state_file = Path(str(get_extension_runtime().loaded["backups"].ctx.data_dir)) / "watch-state.json"
    if not state_file.exists():
        return []
    return sorted(k for k in _read_watch_state(state_file) if k.startswith("age:"))


async def _body_of(db_session, title: str) -> str:
    from nodvard_deck.models import Notification as NotificationRow

    return (await db_session.execute(select(NotificationRow.body).where(NotificationRow.title == title))).scalar_one()


# --- Frist je VM aus dem Zeitplan des Jobs ---------------------------------


@pytest.mark.asyncio
async def test_backup_age_follows_the_schedule_of_a_weekly_job(client, db_session, test_settings, mock_backup_api):
    """Ein Job, der nur samstags laeuft, ist nach 5 Tagen nicht zu alt, auch wenn die Einstellung 3 sagt;
    die Meldung nennt die tatsaechliche Frist."""
    state, _host_ids = await _age_setup(client, db_session, test_settings, mock_backup_api, settings={"backup_max_age_days": 3})
    state["jobs"][1]["schedule"] = "sat 15:00"  # VM 102
    state["tasks"][1] = _vzdump(2, 102, ago=5 * DAY)
    for _ in range(2):
        assert (await _run_backup_watch())["notified"] == 0
    state["tasks"][1] = _vzdump(2, 102, ago=7 * DAY + 5 * 3600)
    assert (await _run_backup_watch())["notified"] == 0, "7 Tage plus die Luft von 6 Stunden"
    state["tasks"][1] = _vzdump(2, 102, ago=7 * DAY + 7 * 3600)
    assert (await _run_backup_watch())["notified"] == 1
    body = await _body_of(db_session, "Backup zu alt: Monitoring-VM")
    assert "älter als 7 Tage" in body and "3 Tage" not in body


@pytest.mark.asyncio
async def test_backup_age_never_goes_below_the_setting_for_a_frequent_job(client, db_session, test_settings, mock_backup_api):
    state, _host_ids = await _age_setup(client, db_session, test_settings, mock_backup_api, settings={"backup_max_age_days": 5})
    state["tasks"][1] = _vzdump(2, 102, ago=5 * DAY + 3600)  # der Job laeuft taeglich, die Einstellung gilt
    assert (await _run_backup_watch())["notified"] == 0
    state["tasks"][1] = _vzdump(2, 102, ago=5 * DAY + 7 * 3600)
    assert (await _run_backup_watch())["notified"] == 1
    assert "älter als 5 Tage" in await _body_of(db_session, "Backup zu alt: Monitoring-VM")


@pytest.mark.asyncio
async def test_backup_age_takes_the_shortest_gap_when_a_vm_has_two_jobs(client, db_session, test_settings, mock_backup_api):
    """Der haeufigste Job sichert die VM: taeglich plus woechentlich heisst taeglicher Abstand, also gilt die Einstellung."""
    state, _host_ids = await _age_setup(client, db_session, test_settings, mock_backup_api)
    state["jobs"].append({"id": "backup-weekly", "vmid": "102", "storage": "backup-pve1", "schedule": "sat 15:00", "enabled": 1, "node": "pve2"})
    state["tasks"][1] = _vzdump(2, 102, ago=5 * DAY)
    assert (await _run_backup_watch())["notified"] == 1
    assert "älter als 3 Tage" in await _body_of(db_session, "Backup zu alt: Monitoring-VM")


@pytest.mark.asyncio
async def test_backup_age_ignores_a_switched_off_job_when_it_takes_the_gap(client, db_session, test_settings, mock_backup_api):
    """Der abgeschaltete taegliche Job sichert nichts mehr: es zaehlt der woechentliche, 5 Tage sind in Ordnung."""
    state, _host_ids = await _age_setup(client, db_session, test_settings, mock_backup_api)
    state["jobs"][1]["enabled"] = 0
    state["jobs"].append({"id": "backup-weekly", "vmid": "102", "storage": "backup-pve1", "schedule": "sat 15:00", "enabled": 1, "node": "pve2"})
    state["tasks"][1] = _vzdump(2, 102, ago=5 * DAY)
    assert (await _run_backup_watch())["notified"] == 0


@pytest.mark.asyncio
async def test_backup_age_uses_only_the_setting_for_a_vm_with_only_a_switched_off_weekly_job(
    client, db_session, test_settings, mock_backup_api
):
    state, _host_ids = await _age_setup(client, db_session, test_settings, mock_backup_api)
    state["jobs"][1].update({"schedule": "sat 15:00", "enabled": 0})
    state["tasks"][1] = _vzdump(2, 102, ago=5 * DAY)
    assert (await _run_backup_watch())["notified"] == 1
    assert "älter als 3 Tage" in await _body_of(db_session, "Backup zu alt: Monitoring-VM")


@pytest.mark.asyncio
@pytest.mark.parametrize("second", [None, "sat 15:00"])
async def test_backup_age_uses_only_the_setting_when_a_schedule_cannot_be_read(
    client, db_session, test_settings, mock_backup_api, second
):
    """Kein Raten: ein Zeitplan, den wir nicht lesen, koennte der haeufigste sein -- auch neben einem lesbaren."""
    state, _host_ids = await _age_setup(client, db_session, test_settings, mock_backup_api)
    state["jobs"][1]["schedule"] = "irgendwann mal"
    if second:
        state["jobs"].append({"id": "backup-weekly", "vmid": "102", "storage": "backup-pve1", "schedule": second, "enabled": 1, "node": "pve2"})
    state["tasks"][1] = _vzdump(2, 102, ago=5 * DAY)
    assert (await _run_backup_watch())["notified"] == 1
    assert "älter als 3 Tage" in await _body_of(db_session, "Backup zu alt: Monitoring-VM")


# --- laufende Sicherung ------------------------------------------------------


def _running_vzdump(number: int, vmid: int, *, ago: float, node: str = "pve2") -> dict:
    """Ein VZDump-Lauf ohne Ende, der vor `ago` Sekunden begann."""
    return {"upid": f"UPID:{node}:{number}", "node": node, "type": "vzdump", "id": str(vmid), "starttime": int(time.time() - ago)}


@pytest.mark.asyncio
async def test_backup_age_waits_while_a_backup_of_the_vm_is_running(client, db_session, test_settings, mock_backup_api):
    state, _host_ids = await _age_setup(client, db_session, test_settings, mock_backup_api)
    state["tasks"] = [_vzdump(1, 100, ago=3600), _vzdump(2, 102, ago=5 * DAY), _running_vzdump(3, 102, ago=600)]
    for _ in range(3):
        assert (await _run_backup_watch())["notified"] == 0
    assert _age_state_keys() == []
    assert await _backup_notifications(db_session) == []

    state["tasks"][2].update({"status": "OK", "endtime": int(time.time()) - 60})
    assert (await _run_backup_watch())["notified"] == 0, "die Sicherung ist fertig und frisch"
    assert _age_state_keys() == []


@pytest.mark.asyncio
async def test_backup_age_keeps_an_open_alarm_while_a_backup_is_running_and_recovers_afterwards(
    client, db_session, test_settings, mock_backup_api
):
    state, _host_ids = await _age_setup(client, db_session, test_settings, mock_backup_api)
    state["tasks"] = [_vzdump(1, 100, ago=3600), _vzdump(2, 102, ago=5 * DAY)]
    assert (await _run_backup_watch())["notified"] == 1
    state["tasks"].append(_running_vzdump(3, 102, ago=600))
    for _ in range(2):
        assert (await _run_backup_watch())["notified"] == 0
        assert _age_state_keys() == ["age:primary--102"], "der Zustand bleibt stehen"
    state["tasks"][2].update({"status": "OK", "endtime": int(time.time()) - 60})
    assert (await _run_backup_watch())["notified"] == 1
    assert await _backup_notifications(db_session) == [("warning", "Backup zu alt: Monitoring-VM"), ("info", "Backup wieder aktuell: Monitoring-VM")]
    assert _age_state_keys() == []


@pytest.mark.asyncio
async def test_backup_age_does_not_wait_for_a_backup_that_seems_to_hang(client, db_session, test_settings, mock_backup_api):
    """Ein Lauf, der seit ueber einem Tag laeuft, haelt die Meldung nicht zurueck -- sonst wuerde ein haengender
    Lauf genau den Fehler verdecken, den der Waechter finden soll."""
    state, _host_ids = await _age_setup(client, db_session, test_settings, mock_backup_api)
    state["tasks"] = [_vzdump(1, 100, ago=3600), _vzdump(2, 102, ago=5 * DAY), _running_vzdump(3, 102, ago=2 * DAY)]
    assert (await _run_backup_watch())["notified"] == 1
    assert await _backup_notifications(db_session) == [("warning", "Backup zu alt: Monitoring-VM")]


async def _jobless_setup(client, db_session, test_settings, mock_backup_api, *, newest_ago: float):
    """VM 100 hat einen Job und ist frisch gesichert; VM 102 hat keinen Job, nur eine Sicherungsdatei, die vor `newest_ago`
    Sekunden entstand."""
    state, host_ids = await _age_setup(client, db_session, test_settings, mock_backup_api)
    state["jobs"] = [state["jobs"][0]]
    state["tasks"] = [_vzdump(1, 100, ago=3600)]
    state["not_backed_up"] = [{"vmid": 102, "name": "Monitoring", "type": "qemu"}]
    state["backup_files"] = {"backup-pve1": [
        {"volid": "backup-pve1:backup/vzdump-qemu-102-a.vma.zst", "vmid": 102, "subtype": "qemu", "ctime": int(time.time() - newest_ago), "size": 1},
    ]}
    return state, host_ids


@pytest.mark.asyncio
async def test_backup_age_waits_while_a_manual_backup_of_a_guest_without_job_is_running(
    client, db_session, test_settings, mock_backup_api
):
    state, _host_ids = await _jobless_setup(client, db_session, test_settings, mock_backup_api, newest_ago=5 * DAY)
    state["tasks"].append(_running_vzdump(2, 102, ago=600))
    for _ in range(2):
        assert (await _run_backup_watch())["notified"] == 0
    assert _age_state_keys() == []

    state["tasks"].pop()  # der Lauf ist vorbei, ohne dass eine neue Datei entstand
    assert (await _run_backup_watch())["notified"] == 1
    assert await _backup_notifications(db_session) == [("warning", "Backup zu alt: Monitoring-VM")]


@pytest.mark.asyncio
async def test_backup_age_reports_nothing_for_a_guest_without_job_if_running_backups_cannot_be_read(
    client, db_session, test_settings, mock_backup_api, monkeypatch
):
    await _jobless_setup(client, db_session, test_settings, mock_backup_api, newest_ago=5 * DAY)
    provider_class = sys.modules["nodvard_deck_ext_backups.capabilities"].ProxmoxBackupProvider

    async def broken(self):
        raise RuntimeError("Aufgaben kaputt")

    monkeypatch.setattr(provider_class, "running_backups", broken)
    for _ in range(2):
        assert (await _run_backup_watch())["notified"] == 0
    monkeypatch.undo()
    assert (await _run_backup_watch())["notified"] == 1


# --- Speicher nicht alle 15 Minuten lesen -------------------------------------


class _Clock:
    """Eine Uhr, die der Test vorstellt (ersetzt `watch._now`)."""

    def __init__(self) -> None:
        self.base = time.time()
        self.offset = 0.0

    def __call__(self) -> float:
        return self.base + self.offset


def _storage_reads(state) -> int:
    return len(state.get("content_calls", []))


@pytest.mark.asyncio
async def test_backup_watch_reads_the_storages_only_every_three_hours(client, db_session, test_settings, mock_backup_api, monkeypatch):
    state, _host_ids = await _jobless_setup(client, db_session, test_settings, mock_backup_api, newest_ago=3600)
    clock = _Clock()
    monkeypatch.setattr(sys.modules["nodvard_deck_ext_backups.watch"], "_now", clock)

    assert (await _run_backup_watch())["notified"] == 0
    reads = _storage_reads(state)
    assert reads > 0, "der Gast ohne Job braucht den Blick auf die Speicher"
    assert (await _run_backup_watch())["notified"] == 0
    clock.offset = 3 * 3600 - 1
    assert (await _run_backup_watch())["notified"] == 0
    assert _storage_reads(state) == reads, "zwei Laeufe hintereinander (und noch knapp vor drei Stunden): kein neues Lesen"

    clock.offset = 3 * 3600
    assert (await _run_backup_watch())["notified"] == 0
    assert _storage_reads(state) == 2 * reads, "nach drei Stunden wird neu gelesen"
    assert (await _run_backup_watch())["notified"] == 0
    assert _storage_reads(state) == 2 * reads


@pytest.mark.asyncio
async def test_backup_watch_does_not_remember_a_failed_or_incomplete_read_of_the_storages(
    client, db_session, test_settings, mock_backup_api, monkeypatch
):
    await _jobless_setup(client, db_session, test_settings, mock_backup_api, newest_ago=3600)
    provider_class = sys.modules["nodvard_deck_ext_backups.capabilities"].ProxmoxBackupProvider
    real_inventory = provider_class.inventory
    answers = ["raises", "with errors", "ok"]
    calls: list[str] = []

    async def inventory(self):
        step = answers.pop(0) if answers else "ok"
        calls.append(step)
        if step == "raises":
            raise RuntimeError("Speicher kaputt")
        result = await real_inventory(self)
        if step == "with errors":
            result["errors"] = [{"connection": "primary", "error": "ein Speicher war nicht lesbar"}]
        return result

    monkeypatch.setattr(provider_class, "inventory", inventory)
    for _ in range(5):
        await _run_backup_watch()
    assert calls == ["raises", "with errors", "ok"], "erst das fehlerfreie Ergebnis wird gemerkt"


@pytest.mark.asyncio
@pytest.mark.parametrize(("new_file", "notified"), [(True, 0), (False, 1)])
async def test_backup_age_reads_fresh_before_a_new_message_instead_of_trusting_the_cache(
    client, db_session, test_settings, mock_backup_api, monkeypatch, new_file, notified
):
    """Die Sicherung ist beim ersten Lesen noch knapp in Ordnung. Zwei Stunden spaeter wuerde der Zwischenspeicher "zu
    alt" sagen -- vor der Meldung wird neu gelesen: eine inzwischen entstandene Sicherung verhindert den Alarm."""
    state, _host_ids = await _jobless_setup(client, db_session, test_settings, mock_backup_api, newest_ago=3 * DAY + 5 * 3600)
    clock = _Clock()
    monkeypatch.setattr(sys.modules["nodvard_deck_ext_backups.watch"], "_now", clock)
    assert (await _run_backup_watch())["notified"] == 0
    reads = _storage_reads(state)

    if new_file:
        state["backup_files"]["backup-pve1"].append(
            {"volid": "backup-pve1:backup/vzdump-qemu-102-b.vma.zst", "vmid": 102, "subtype": "qemu", "ctime": int(time.time()) - 600, "size": 1}
        )
    clock.offset = 2 * 3600
    assert (await _run_backup_watch())["notified"] == notified
    assert _storage_reads(state) == 2 * reads


@pytest.mark.asyncio
async def test_backup_age_does_not_report_when_the_storages_could_not_be_read(
    client, db_session, test_settings, mock_backup_api, monkeypatch
):
    """Ohne den Blick auf die Speicher (Fehler bei der Abfrage) wird nichts als "zu alt" gemeldet und nichts vergessen;
    die Fehlschlag-Meldungen laufen unveraendert weiter."""
    state, _host_ids = await _age_setup(client, db_session, test_settings, mock_backup_api)
    provider_class = sys.modules["nodvard_deck_ext_backups.capabilities"].ProxmoxBackupProvider
    state["tasks"] = [_vzdump(1, 100, ago=3600, ok=False), _vzdump(2, 102, ago=9 * DAY)]

    async def broken(self):
        raise RuntimeError("Speicher kaputt")

    monkeypatch.setattr(provider_class, "inventory", broken)
    assert (await _run_backup_watch())["notified"] == 1  # nur der Fehlschlag von VM 100
    assert (await _run_backup_watch())["notified"] == 0

    async def with_errors(self):
        return {"guests": [], "orphans": [], "errors": [{"connection": "primary", "error": "lesen nicht moeglich"}]}

    monkeypatch.setattr(provider_class, "inventory", with_errors)
    assert (await _run_backup_watch())["notified"] == 0
    assert await _backup_notifications(db_session) == [("critical", "Backup fehlgeschlagen: Docker-VM")]

    monkeypatch.undo()
    assert (await _run_backup_watch())["notified"] == 1, "wieder lesbar: jetzt kommt die Meldung"
    assert (await _backup_notifications(db_session))[-1] == ("warning", "Backup zu alt: Monitoring-VM")


@pytest.mark.asyncio
async def test_backup_age_keeps_failure_alarms_working_if_the_check_itself_breaks(
    client, db_session, test_settings, mock_backup_api, monkeypatch
):
    state, _host_ids = await _age_setup(client, db_session, test_settings, mock_backup_api)
    state["tasks"] = [_vzdump(1, 100, ago=3600, ok=False), _vzdump(2, 102, ago=3600)]
    provider_class = sys.modules["nodvard_deck_ext_backups.capabilities"].ProxmoxBackupProvider

    async def broken(self):
        raise RuntimeError("kaputt")

    monkeypatch.setattr(provider_class, "unprotected", broken)
    assert (await _run_backup_watch())["notified"] == 1
    assert (await _run_backup_watch())["notified"] == 0
    assert await _backup_notifications(db_session) == [("critical", "Backup fehlgeschlagen: Docker-VM")]
    state_file = Path(str(get_extension_runtime().loaded["backups"].ctx.data_dir)) / "watch-state.json"
    assert any(k.endswith("--100") for k in _read_watch_state(state_file))


@pytest.mark.asyncio
async def test_backup_age_leaves_an_unreachable_connection_alone_and_keeps_its_state(client, db_session, test_settings, mock_backup_api):
    sock = socket.socket(socket.AF_INET, socket.SOCK_STREAM)
    sock.bind(("127.0.0.1", 0))
    dead_port = sock.getsockname()[1]
    sock.close()

    base_url, state = mock_backup_api
    await _setup_backups_connections(
        client, db_session, test_settings,
        [
            {"name": "pve1", "base_url": f"http://127.0.0.1:{dead_port}", "token_id": _TOKEN_ID},
            {"name": "primary", "base_url": base_url, "token_id": _TOKEN_ID},
        ],
    )
    state["tasks"] = [_vzdump(1, 100, ago=3600), _vzdump(2, 102, ago=3600)]
    state["backup_files"] = {}
    state_file = Path(str(get_extension_runtime().loaded["backups"].ctx.data_dir)) / "watch-state.json"
    state_file.parent.mkdir(parents=True, exist_ok=True)
    state_file.write_text(json.dumps({"age:pve1--104": 500, "age:primary--999": 500, "pve1--backup-x--104": 500}), encoding="utf-8")
    assert (await _run_backup_watch())["notified"] == 0
    assert set(_read_watch_state(state_file)) == {"age:pve1--104", "pve1--backup-x--104"}, (
        "die nicht erreichbare Verbindung behaelt ihren Zustand, die verschwundene VM auf der erreichbaren verliert ihn"
    )


@pytest.mark.asyncio
async def test_watch_state_with_old_keys_survives_the_new_reference_format(client, db_session, test_settings, mock_backup_api):
    base_url, state = mock_backup_api
    token = await _setup_backups(client, db_session, test_settings, base_url, name="pve--west")
    state["tasks"] = [_vzdump(1, 100, ago=3600), _vzdump(2, 102, ago=7200)]
    state["backup_files"] = {}
    headers = _auth_header(token)
    jobs = (await client.get("/api/v1/ext/backups/jobs", headers=headers)).json()
    job = next(j for j in jobs if j["vmid"] == "100")
    old_job_key = f"pve--west--{job['job_id']}--100"
    assert job["job_ref"] != old_job_key
    state_file = Path(str(get_extension_runtime().loaded["backups"].ctx.data_dir)) / "watch-state.json"
    state_file.parent.mkdir(parents=True, exist_ok=True)
    state_file.write_text(json.dumps({old_job_key: 500, "age:pve--west--100": 500}), encoding="utf-8")

    assert (await _run_backup_watch())["notified"] == 2, "beide offenen Alarme bekommen ihre Entwarnung"
    assert [severity for severity, _title in await _backup_notifications(db_session)] == ["info", "info"]
    assert _read_watch_state(state_file) == {}


@pytest.mark.asyncio
async def test_old_age_key_of_a_connection_without_jobs_gets_its_all_clear(client, db_session, test_settings, mock_backup_api):
    base_url, state = mock_backup_api
    token = await _setup_backups(client, db_session, test_settings, base_url, name="pve--west")
    from nodvard_deck.models import Host

    db_session.add(Host(name="vm-102", display_name="Monitoring-VM", address="192.168.2.102", provider_ext_id="proxmox", provider_ref="pve--west/qemu/pve2/102"))
    await db_session.flush()
    state["jobs"] = []
    state["tasks"] = [_vzdump(1, 999, ago=3600)]  # nur damit ein Knoten bekannt ist
    state["not_backed_up"] = [{"vmid": 102, "name": "Monitoring", "type": "qemu"}]
    state["backup_files"] = {"backup-pve1": [
        {"volid": "backup-pve1:backup/vzdump-qemu-102-a.vma.zst", "vmid": 102, "subtype": "qemu", "ctime": int(time.time()) - 600, "size": 1},
    ]}
    assert (await client.get("/api/v1/ext/backups/jobs", headers=_auth_header(token))).json() == []
    state_file = Path(str(get_extension_runtime().loaded["backups"].ctx.data_dir)) / "watch-state.json"
    state_file.parent.mkdir(parents=True, exist_ok=True)
    state_file.write_text(json.dumps({"age:pve--west--102": 500}), encoding="utf-8")

    assert (await _run_backup_watch())["notified"] == 1, "der offene Alarm wird entwarnt, auch ohne Job der Verbindung"
    assert [severity for severity, _title in await _backup_notifications(db_session)] == ["info"]
    assert _read_watch_state(state_file) == {}


@pytest.mark.asyncio
async def test_backup_age_message_in_the_window_comes_once_after_it_if_it_persists(
    client, db_session, test_settings, mock_backup_api, window_clock
):
    base_url, state = mock_backup_api
    host_id, channel = await _backup_window_setup(client, db_session, test_settings, base_url, state)
    state["tasks"] = [_vzdump(1, 100, ago=5 * DAY), _vzdump(2, 102, ago=3600)]
    for _ in range(4):
        await _run_backup_watch()
    assert channel.received == []
    assert await _backup_deliveries(db_session) == [("Backup zu alt: Docker-VM", "suppressed")], "ein stummer Eintrag, nicht einer je Pruefung"

    await _end_window(db_session, host_id)
    assert (await _run_backup_watch())["notified"] == 1
    for _ in range(3):
        assert (await _run_backup_watch())["notified"] == 0, "nach dem Fenster genau einmal"
    assert [n.title for n in channel.received] == ["Backup zu alt: Docker-VM (seit dem Wartungsfenster)"]
    assert "Wartungsfenster" in channel.received[0].body
    assert channel.received[0].payload["host_id"] == host_id

    state["tasks"].append(_vzdump(3, 100, ago=60))
    await _run_backup_watch()
    assert [n.title for n in channel.received][1:] == ["Backup wieder aktuell: Docker-VM"]


@pytest.mark.asyncio
async def test_backup_age_resolved_within_the_window_brings_no_push_afterwards(
    client, db_session, test_settings, mock_backup_api, window_clock
):
    base_url, state = mock_backup_api
    host_id, channel = await _backup_window_setup(client, db_session, test_settings, base_url, state)
    state["tasks"] = [_vzdump(1, 100, ago=5 * DAY), _vzdump(2, 102, ago=3600)]
    await _run_backup_watch()
    state["tasks"].append(_vzdump(3, 100, ago=60))
    await _run_backup_watch()
    await _end_window(db_session, host_id)
    for _ in range(3):
        assert (await _run_backup_watch())["notified"] == 0
    assert channel.received == []
    assert await _backup_deliveries(db_session) == [("Backup zu alt: Docker-VM", "suppressed"), ("Backup wieder aktuell: Docker-VM", "suppressed")]


@pytest.mark.asyncio
async def test_backup_age_all_clear_for_a_heard_message_comes_after_the_window(
    client, db_session, test_settings, mock_backup_api, window_clock
):
    base_url, state = mock_backup_api
    host_id, channel = await _backup_window_setup(client, db_session, test_settings, base_url, state)
    await _end_window(db_session, host_id)
    state["tasks"] = [_vzdump(1, 100, ago=5 * DAY), _vzdump(2, 102, ago=3600)]
    assert (await _run_backup_watch())["notified"] == 1
    assert [n.title for n in channel.received] == ["Backup zu alt: Docker-VM"]

    await _start_window(db_session, host_id)
    state["tasks"].append(_vzdump(3, 100, ago=60))
    assert (await _run_backup_watch())["notified"] == 1  # die stumme Entwarnung im Verlauf
    for _ in range(2):
        assert (await _run_backup_watch())["notified"] == 0, "im Fenster keine weitere Meldung"
    assert len(channel.received) == 1

    await _end_window(db_session, host_id)
    assert (await _run_backup_watch())["notified"] == 1
    assert (await _run_backup_watch())["notified"] == 0, "nach dem Fenster genau einmal"
    assert [(n.title, n.payload["host_id"]) for n in channel.received][1:] == [("Backup wieder aktuell: Docker-VM (im Wartungsfenster)", host_id)]
    assert await _backup_deliveries(db_session) == [
        ("Backup zu alt: Docker-VM", "sent"),
        ("Backup wieder aktuell: Docker-VM", "suppressed"),
        ("Backup wieder aktuell: Docker-VM (im Wartungsfenster)", "sent"),
    ]


def test_backup_age_helpers():
    sys.path.insert(0, str(REPO_EXTENSIONS_DIR / "backups" / "src"))
    from nodvard_deck_ext_backups.watch import _is_skipped, _setting_int, _skip_names

    assert [_setting_int(v, 3, 1, 60) for v in (1, 60, 7.0, 0, 61, "7", None, True, 2.5, float("inf"), float("nan"))] == [1, 60, 7, 3, 3, 3, 3, 3, 3, 3, 3]
    assert _skip_names(["Monitor", " monitor ", "", 5, None]) == {"monitor"} and _skip_names("monitor") == set()
    assert _is_skipped({"102"}, "pve1", "102", "x") and _is_skipped({"pve1/102"}, "pve1", "102", "x")
    assert _is_skipped({"monitor"}, "pve1", "102", " Monitor ") and not _is_skipped({"pve2/102"}, "pve1", "102", "x")


# ---------------------------------------------------------------------------
# Backup-Details: naechster Lauf, Aufbewahrung, was tatsaechlich auf den Speichern liegt
# ---------------------------------------------------------------------------


@pytest.mark.asyncio
async def test_jobs_show_next_run_and_retention_from_the_job_definition(client, db_session, test_settings, mock_backup_api):
    base_url, state = mock_backup_api
    state["jobs"][1].update({"next-run": 1790281800, "prune-backups": {"keep-last": "3"}})
    state["jobs"][0].update({"prune-backups": "keep-daily=7,keep-weekly=4"})
    token = await _setup_backups(client, db_session, test_settings, base_url)

    jobs = {j["vmid"]: j for j in (await client.get("/api/v1/ext/backups/jobs", headers=_auth_header(token))).json()}
    assert (jobs["102"]["next_run_at"], jobs["102"]["retention"]) == (1790281800, "letzte 3")
    assert (jobs["100"]["next_run_at"], jobs["100"]["retention"]) == (None, "7 tägl., 4 wöchentl.")


@pytest.mark.asyncio
async def test_inventory_attributes_files_by_vmid_and_type_across_connections(client, db_session, test_settings, mock_backup_api):
    """Live gefunden: Backup-Speicher sind geteilt, VMIDs nur je Instanz eindeutig --
    VMID 100 ist auf pve2 eine VM, auf pve1 ein Container. Zuordnung ueber VMID + Typ."""
    from nodvard_deck.models import Host

    base_url, state = mock_backup_api
    token = await _setup_backups(client, db_session, test_settings, base_url)
    for name, ref in [("Zabbix", "primary/qemu/pve2/102"), ("docker", "primary/qemu/pve2/100"),
                      ("Teleport", "pve1/lxc/pve1/104"), ("docker-lxc", "pve1/lxc/pve1/100")]:
        db_session.add(Host(name=name, display_name=name, address="10.0.0.1", provider_ext_id="proxmox", provider_ref=ref))
    await db_session.flush()

    r = await client.get("/api/v1/ext/backups/inventory", headers=_auth_header(token))
    assert r.status_code == 200, r.text
    body = r.json()
    assert body["errors"] == []
    by_key = {(g["connection"], g["vmid"]): g for g in body["guests"]}
    zabbix = by_key[("primary", "102")]
    assert (zabbix["count"], zabbix["newest_at"], zabbix["oldest_at"], zabbix["total_size"]) == (3, 3000, 1000, 11_550_000_000)
    assert zabbix["storages"] == ["backup-pi", "backup-pve1"]
    # Ueber "primary" gelesen, gehoert aber dem Container von pve1 -> dort einsortiert.
    assert (by_key[("pve1", "104")]["count"], by_key[("pve1", "104")]["newest_at"]) == (1, 500)
    assert by_key[("pve1", "100")]["count"] == 1, "lxc-100 ist docker-lxc, nicht die VM docker"
    assert ("primary", "100") not in by_key
    assert [(o["connection"], o["vmid"], o["kind"], o["total_size"]) for o in body["orphans"]] == [("primary", "999", "qemu", 5_000_000_000)]
    # Inaktiver Speicher wird nicht angefasst; gemeinsame Speicher nur einmal gelesen.
    assert "alt-offline" not in {c[1] for c in state["content_calls"]}
    assert sorted(c[1] for c in state["content_calls"]) == ["backup-pi", "backup-pve1", "local"]
    assert (await client.get("/api/v1/ext/backups/inventory")).status_code == 401


def test_retention_label_handles_object_string_and_keep_all():
    sys.path.insert(0, str(REPO_EXTENSIONS_DIR / "backups" / "src"))
    from nodvard_deck_ext_backups.inventory import retention_label

    assert retention_label({"keep-last": "3"}) == "letzte 3"
    assert retention_label("keep-last=2,keep-monthly=1") == "letzte 2, 1 monatl."
    assert retention_label({"keep-all": 1}) == "alle behalten"
    assert retention_label(None) is None


# ---------------------------------------------------------------------------
# "Bewusst ohne Backup": eine bewusste Entscheidung warnt nicht mehr
# ---------------------------------------------------------------------------


@pytest.mark.asyncio
async def test_acknowledged_unprotected_guest_stays_listed_but_leaves_the_widget(client, db_session, test_settings, mock_backup_api):
    base_url, state = mock_backup_api
    state["not_backed_up"] = [
        {"vmid": 100, "name": "docker", "type": "qemu"},
        {"vmid": 110, "name": "game-win", "type": "qemu"},
    ]
    token = await _setup_backups(client, db_session, test_settings, base_url)
    headers = _auth_header(token)

    r = await client.put(
        "/api/v1/ext/backups/unprotected/primary/100/acknowledged",
        json={"note": "  Nextcloud: Risiko bewusst akzeptiert  "}, headers=headers,
    )
    assert r.status_code == 204, r.text

    guests = {g["vmid"]: g for g in (await client.get("/api/v1/ext/backups/unprotected", headers=headers)).json()["guests"]}
    assert (guests["100"]["acknowledged"], guests["100"]["note"]) == (True, "Nextcloud: Risiko bewusst akzeptiert")
    assert (guests["110"]["acknowledged"], guests["110"]["note"]) == (False, None)
    widget_names = [row["name"] for row in (await client.get("/api/v1/ext/backups/widgets/summary", headers=headers)).json()["data"]]
    assert "game-win" in widget_names and "docker" not in widget_names

    # Nochmal bestaetigen ersetzt die Notiz statt einen Doppeleintrag anzulegen.
    await client.put("/api/v1/ext/backups/unprotected/primary/100/acknowledged", json={"note": "neu"}, headers=headers)
    record = await db_session.get(ExtensionRecord, "backups")
    await db_session.refresh(record)
    assert record.settings["acknowledged_unprotected"] == [{"connection": "primary", "vmid": "100", "note": "neu"}]

    assert (await client.delete("/api/v1/ext/backups/unprotected/primary/100/acknowledged", headers=headers)).status_code == 204
    guests = {g["vmid"]: g for g in (await client.get("/api/v1/ext/backups/unprotected", headers=headers)).json()["guests"]}
    assert guests["100"]["acknowledged"] is False

    assert (await client.put("/api/v1/ext/backups/unprotected/primary/abc/acknowledged", json={}, headers=headers)).status_code == 422
    assert (await client.put("/api/v1/ext/backups/unprotected/primary/100/acknowledged", json={})).status_code == 401


@pytest.mark.asyncio
async def test_a_job_for_several_guests_counts_its_run_for_each_guest(client, db_session, test_settings, mock_backup_api):
    """Ein Container stand auf "nie gelaufen", obwohl gesichert -- Proxmox fuehrt
    einen Job fuer mehrere Gaeste als EINE Aufgabe ohne Gast-ID. Die zaehlt jetzt fuer
    jeden Gast des Jobs, aber nicht fuer Gaeste anderer Jobs oder anderer Knoten."""
    base_url, state = mock_backup_api
    state["jobs"].append({"id": "group-pve1", "vmid": "200,204", "storage": "backup-pi", "schedule": "01:30", "enabled": 1, "node": "pve1"})
    state["tasks"] += [
        {"upid": "UPID:pve1:9", "node": "pve1", "type": "vzdump", "id": "", "status": "OK", "starttime": 5000, "endtime": 5600},
        {"upid": "UPID:other:9", "node": "other", "type": "vzdump", "id": "", "status": "job errors", "starttime": 6000, "endtime": 6100},
    ]
    token = await _setup_backups(client, db_session, test_settings, base_url)
    headers = _auth_header(token)
    rows = {j["vmid"]: j for j in (await client.get("/api/v1/ext/backups/jobs", headers=headers)).json()}
    assert (rows["200"]["last_status"], rows["200"]["last_run_at"]) == ("ok", 5000)
    assert (rows["204"]["last_status"], rows["204"]["last_run_at"]) == ("ok", 5000)
    assert rows["102"]["last_run_at"] == 2000, "Einzel-Jobs bleiben bei ihren eigenen Laeufen"
    history = (await client.get(f"/api/v1/ext/backups/jobs/{rows['200']['job_ref']}/history", headers=headers)).json()
    assert [h["upid"] for h in history] == ["UPID:pve1:9"]


@pytest.mark.asyncio
@pytest.mark.parametrize("lines, status", [
    ([], "job_error"),
    (["ERROR: Backup of VM 100 failed - write error - Broken pipe"], "failed"),
])
async def test_retry_of_a_group_job_without_node_uses_the_guests_node(
    client, db_session, test_settings, mock_backup_api, lines, status,
):
    """Wiederholungen nutzen den Gastknoten, sonst den Knoten des Sammellaufs."""
    base_url, state = mock_backup_api
    upid = "UPID:pve2:0001A2B4:00C0FFEF:6703F1A1:vzdump::root@pam:"
    state["jobs"] = [{"id": "backup-multi", "vmid": "100,104,300", "storage": "backup-pi", "schedule": "01:30", "enabled": 1}]
    state["tasks"] = [{"upid": upid, "node": "pve2", "type": "vzdump", "id": "", "status": "job errors", "starttime": 5000, "endtime": 5600}]
    state["logs"] = {upid: lines}
    token = await _setup_backups(client, db_session, test_settings, base_url)
    headers = _auth_header(token)
    rows = {j["vmid"]: j for j in (await client.get("/api/v1/ext/backups/jobs", headers=headers)).json()}
    assert (rows["100"]["last_status"], rows["100"]["node"]) == (status, "pve2")
    assert rows["104"]["last_status"] == rows["300"]["last_status"] == "job_error"

    # Gast 104 liegt auf pve1, für den unbekannten Gast 300 zählt der letzte Sammellauf.
    for vmid in ("100", "104", "300"):
        retry = await client.post(f"/api/v1/ext/backups/jobs/{rows[vmid]['job_ref']}/retry", headers=headers)
        assert retry.status_code == 200, retry.text
        approve = await client.post(f"/api/v1/actions/{retry.json()['action_id']}/approve", headers=headers)
        assert approve.json()["status"] == "succeeded", approve.text
    assert state["vzdump_calls"] == [{"node": "pve2"}, {"node": "pve1"}, {"node": "pve2"}]
    assert [params["vmid"] for params in state["vzdump_params"]] == ["100", "104", "300"]


@pytest.mark.asyncio
async def test_history_of_an_all_guests_job_shows_its_runs(client, db_session, test_settings, mock_backup_api):
    """Bei "alle Gaeste"-Jobs zeigte die Zeile "erfolgreich", der aufgeklappte
    Verlauf aber keinen Lauf -- die Historie kannte die Gaeste des Jobs nicht."""
    base_url, state = mock_backup_api
    state["jobs"] = [{"id": "backup-all-pve2", "all": 1, "node": "pve2", "storage": "backup-pi", "schedule": "sun 01:00", "enabled": 1}]
    state["tasks"] = [{"upid": "UPID:pve2:8", "node": "pve2", "type": "vzdump", "id": "", "status": "OK", "starttime": 5000, "endtime": 5600}]
    token = await _setup_backups(client, db_session, test_settings, base_url)
    headers = _auth_header(token)
    rows = {j["vmid"]: j for j in (await client.get("/api/v1/ext/backups/jobs", headers=headers)).json()}
    assert sorted(rows) == ["100", "102", "103"]
    assert rows["100"]["last_status"] == "ok"
    history = await client.get(f"/api/v1/ext/backups/jobs/{rows['100']['job_ref']}/history", headers=headers)
    assert history.status_code == 200, history.text
    assert [h["upid"] for h in history.json()] == ["UPID:pve2:8"]



_GB = 1024**3


def _space_state(state: dict, *, nextcloud_disk_backup: bool = True) -> None:
    """VM 100 mit grosser Datenplatte, auf dem geteilten
    Backup-Speicher nur noch 146 GB frei."""
    state["backup_storages"][1].update({"avail": 146 * _GB, "total": 234 * _GB})
    data_disk = "local-lvm:vm-100-disk-1,size=500G" + ("" if nextcloud_disk_backup else ",backup=0")
    state["configs"] = {
        ("qemu", "100"): {
            "scsi0": "local-lvm:vm-100-disk-0,iothread=1,size=32G",
            "scsi1": data_disk,
            "ide2": "local:iso/debian.iso,media=cdrom,size=600M",
            "memory": "8192",
        },
    }


@pytest.mark.asyncio
async def test_create_job_warns_when_the_guest_does_not_fit_on_the_storage(client, db_session, test_settings, mock_backup_api):
    base_url, state = mock_backup_api
    _space_state(state)
    token = await _setup_backups(client, db_session, test_settings, base_url)
    headers = _auth_header(token)
    connection = (await client.get("/api/v1/ext/backups/jobs", headers=headers)).json()[0]["connection"]
    values = {"schedule": "sun 02:00", "storage": "backup-pi", "keep-last": 2}

    r = await client.post(f"/api/v1/ext/backups/unprotected/{connection}/100/job", json={"values": values}, headers=headers)
    assert r.status_code == 409, r.text
    warning = r.json()["space_warning"]
    assert (warning["guest_bytes"], warning["avail_bytes"]) == (532 * _GB, 146 * _GB)
    assert r.json()["detail"].startswith("'docker' hat bis zu 532 GB zu sichern, auf Speicher 'backup-pi' sind aber nur noch 146 GB frei.")
    assert (await client.get("/api/v1/actions", headers=headers)).json() == [], "ohne 'trotzdem' kein Vorschlag"

    forced = await client.post(
        f"/api/v1/ext/backups/unprotected/{connection}/100/job", json={"values": values, "ignore_space": True}, headers=headers
    )
    assert forced.status_code == 200, forced.text
    assert forced.json()["status"] == "proposed"

    # Anderer Speicher ohne bekannte Groesse (backup-pve1 meldet kein `avail`): keine Warnung.
    other = await client.post(
        f"/api/v1/ext/backups/unprotected/{connection}/100/job", json={"values": {**values, "storage": "backup-pve1"}}, headers=headers
    )
    assert other.status_code == 200, other.text


@pytest.mark.asyncio
async def test_disk_excluded_from_backup_does_not_count(client, db_session, test_settings, mock_backup_api):
    """Der empfohlene Weg fuer VM 100: die grosse Datenplatte in Proxmox mit backup=0
    ausnehmen -- dann passt das System-Backup (32 GB) und es kommt keine Warnung."""
    base_url, state = mock_backup_api
    _space_state(state, nextcloud_disk_backup=False)
    token = await _setup_backups(client, db_session, test_settings, base_url)
    headers = _auth_header(token)
    connection = (await client.get("/api/v1/ext/backups/jobs", headers=headers)).json()[0]["connection"]

    r = await client.post(
        f"/api/v1/ext/backups/unprotected/{connection}/100/job",
        json={"values": {"schedule": "sun 02:00", "storage": "backup-pi"}}, headers=headers,
    )
    assert r.status_code == 200, r.text


@pytest.mark.asyncio
async def test_retry_warns_when_the_guest_does_not_fit_on_the_storage(client, db_session, test_settings, mock_backup_api):
    base_url, state = mock_backup_api
    _space_state(state)
    state["jobs"][0]["storage"] = "backup-pi"
    token = await _setup_backups(client, db_session, test_settings, base_url)
    headers = _auth_header(token)
    job_ref = next(j["job_ref"] for j in (await client.get("/api/v1/ext/backups/jobs", headers=headers)).json() if j["vmid"] == "100")

    r = await client.post(f"/api/v1/ext/backups/jobs/{job_ref}/retry", headers=headers)
    assert r.status_code == 409, r.text
    assert "space_warning" in r.json()

    forced = await client.post(f"/api/v1/ext/backups/jobs/{job_ref}/retry", json={"ignore_space": True}, headers=headers)
    assert forced.status_code == 200, forced.text
    assert forced.json()["status"] == "proposed"


def test_backed_up_disk_bytes_counts_only_what_vzdump_saves():
    sys.path.insert(0, str(REPO_EXTENSIONS_DIR / "backups" / "src"))
    from nodvard_deck_ext_backups.space import backed_up_disk_bytes

    assert backed_up_disk_bytes("qemu", {
        "scsi0": "local-lvm:vm-1-disk-0,size=32G",
        "virtio1": "local-lvm:vm-1-disk-1,size=1T,backup=0",
        "efidisk0": "local-lvm:vm-1-disk-2,efitype=4m,size=4M",
        "ide2": "none,media=cdrom",
        "net0": "virtio=AA:BB,bridge=vmbr0",
    }) == 32 * _GB + 4 * 1024**2
    # Container: rootfs immer, Mountpoints nur mit backup=1.
    assert backed_up_disk_bytes("lxc", {
        "rootfs": "local-lvm:vm-2-disk-0,size=8G",
        "mp0": "local-lvm:vm-2-disk-1,mp=/data,size=100G",
        "mp1": "local-lvm:vm-2-disk-2,mp=/db,backup=1,size=2G",
    }) == 10 * _GB
    assert backed_up_disk_bytes("qemu", {"memory": "2048"}) is None


def test_backed_up_disk_bytes_counts_nvme_disks(ext_backups_src):
    from nodvard_deck_ext_backups.space import backed_up_disk_bytes

    assert backed_up_disk_bytes("qemu", {"nvme0": "local:vm-100-disk-0,size=64G"}) == 64 * 1024**3


@pytest.mark.asyncio
async def test_job_edit_warns_when_the_new_storage_is_too_small(client, db_session, test_settings, mock_backup_api):
    """Speicher eines bestehenden Jobs wechseln: alle Gaeste des Jobs muessen dort Platz haben."""
    base_url, state = mock_backup_api
    _space_state(state)
    token = await _setup_backups(client, db_session, test_settings, base_url)
    headers = _auth_header(token)
    job_ref = next(j["job_ref"] for j in (await client.get("/api/v1/ext/backups/jobs", headers=headers)).json() if j["vmid"] == "100")

    r = await client.post(f"/api/v1/ext/backups/jobs/{job_ref}/edit", json={"changes": {"storage": "backup-pi"}}, headers=headers)
    assert r.status_code == 409, r.text
    assert r.json()["space_warning"]["storage"] == "backup-pi"
    forced = await client.post(
        f"/api/v1/ext/backups/jobs/{job_ref}/edit", json={"changes": {"storage": "backup-pi"}, "ignore_space": True}, headers=headers
    )
    assert forced.status_code == 200, forced.text

    # Andere Aenderungen (Zeitplan) pruefen keinen Platz.
    same = await client.post(f"/api/v1/ext/backups/jobs/{job_ref}/edit", json={"changes": {"schedule": "sun 03:00"}}, headers=headers)
    assert same.status_code == 200, same.text


_UMLEITUNG = "Der Server hat die Verbindung auf eine andere Adresse umgeleitet"


@pytest.mark.asyncio
@pytest.mark.parametrize("status_code", [301, 302, 307])
async def test_backups_redirect_gives_a_readable_german_error_and_is_not_followed(
    client, db_session, test_settings, mock_backup_api, status_code
):
    """Eine 3xx-Antwort (typisch: http:// statt https:// eingetragen) ergibt den deutschen Satz mit dem
    Statuscode. Die Adresse aus `Location` steht nicht darin, ihr wird nicht gefolgt, und der Rumpf
    (hier absichtlich gueltiges JSON) wird nicht als Antwort gelesen."""
    base_url, state = mock_backup_api
    token = await _setup_backups(client, db_session, test_settings, base_url)
    state["forced"] = {
        "status": status_code,
        # Dieselbe Adresse wie der Testserver: folgte der Client der Weiterleitung, kaeme `/andere-seite` an
        # und stuende in `forced_hits` (siehe die Gegenprobe unten).
        "headers": {"Location": f"{base_url}/andere-seite"},
        "body": '{"data": {"version": "8.1.3"}}',
        "media_type": "application/json",
    }
    r = await client.post("/api/v1/extensions/backups/test", headers=_auth_header(token))
    assert r.status_code == 200, r.text
    body = r.json()
    assert body["ok"] is False
    assert _UMLEITUNG in body["message"] and f"HTTP {status_code}" in body["message"]
    assert body["message"] == (
        f"Der Server hat die Verbindung auf eine andere Adresse umgeleitet (HTTP {status_code}). "
        "Solchen Umleitungen folgt Nodvard Deck aus Sicherheitsgründen nicht. "
        "Prüfe die eingetragene Adresse des Servers."
    )
    assert base_url not in r.text and "andere-seite" not in r.text
    assert "Traceback" not in r.text and "JSONDecodeError" not in r.text
    # Genau ein Aufruf je Anfrage: die Weiterleitung wurde nicht verfolgt.
    assert "/andere-seite" not in state["forced_hits"]
    assert state["forced_hits"] and all(path.startswith("/api2/json/") for path in state["forced_hits"])
    # Gegenprobe: ein Client, der Weiterleitungen folgt, haette die zweite Seite abgerufen und sie waere
    # in `forced_hits` aufgetaucht. Ohne diese Probe wuerde der Test auch ein Verfolgen der Weiterleitung uebersehen.
    import contextlib

    import httpx

    state["forced_hits"].clear()
    async with httpx.AsyncClient(follow_redirects=True, max_redirects=2, trust_env=False) as following:
        with contextlib.suppress(httpx.TooManyRedirects):  # der Testserver leitet jede Seite wieder um
            await following.get(f"{base_url}/api2/json/version")
    assert "/andere-seite" in state["forced_hits"]


@pytest.mark.asyncio
async def test_backups_answer_without_valid_json_gives_a_readable_error(client, db_session, test_settings, mock_backup_api):
    """Ein 200 mit HTML (z. B. die Anmeldeseite eines Proxys) ergibt einen lesbaren Satz statt eines Tracebacks."""
    base_url, state = mock_backup_api
    token = await _setup_backups(client, db_session, test_settings, base_url)
    state["forced"] = {"status": 200, "body": "<html><body>Anmelden</body></html>", "media_type": "text/html"}
    r = await client.post("/api/v1/extensions/backups/test", headers=_auth_header(token))
    assert r.status_code == 200, r.text
    body = r.json()
    assert body["ok"] is False
    assert body["message"] == "Die Antwort von Proxmox hat nicht das erwartete Format (HTTP 200). Stimmt die Adresse?"
    assert "Traceback" not in r.text and "JSONDecodeError" not in r.text and "Expecting value" not in r.text


_UMLEITUNG_OHNE_CODE = (
    "Der Server hat die Verbindung auf eine andere Adresse umgeleitet. "
    "Solchen Umleitungen folgt Nodvard Deck aus Sicherheitsgründen nicht. "
    "Prüfe die eingetragene Adresse des Servers."
)
_KAPUTTE_ANTWORT = (
    "Der Server hat die Verbindung abgebrochen oder eine fehlerhafte Antwort geschickt. "
    "Prüfe die Adresse in den Einstellungen (http:// oder https://, Port)."
)


@pytest.mark.asyncio
@pytest.mark.parametrize("answer", [*REDIRECT_ANSWERS, *BROKEN_ANSWERS])
async def test_backups_broken_answers_never_reach_the_test_or_the_pages(client, db_session, test_settings, answer):
    """Kaputte Antworten (der echte Parser zitiert Zeilen des Servers, auch `Location`) ergeben im Verbindungstest
    und in der Job-Liste einen festen Satz. "angreifer" steht nirgends."""
    answers = {**REDIRECT_ANSWERS, **BROKEN_ANSWERS}
    async with raw_http_server(answers[answer]) as base:
        token = await _setup_backups(client, db_session, test_settings, base)
        headers = _auth_header(token)
        tested = await client.post("/api/v1/extensions/backups/test", headers=headers)
        jobs = await client.get("/api/v1/ext/backups/jobs", headers=headers)
    for response in (tested, jobs):
        assert response.status_code == 200, response.text
        assert "angreifer" not in response.text.lower() and "bytearray" not in response.text
        assert "Technische Meldung" not in response.text and "Traceback" not in response.text
    assert tested.json()["message"] == (_UMLEITUNG_OHNE_CODE if answer in REDIRECT_ANSWERS else _KAPUTTE_ANTWORT)


@pytest.mark.asyncio
async def test_backups_error_reason_from_the_json_is_kept_but_no_raw_text(client, db_session, test_settings, mock_backup_api):
    base_url, state = mock_backup_api
    token = await _setup_backups(client, db_session, test_settings, base_url)
    headers = _auth_header(token)
    state["forced"] = {
        "status": 403,
        "body": '{"data": null, "message": "Permission check failed (/, Sys.Audit)"}',
        "media_type": "application/json",
    }
    rows = (await client.get("/api/v1/ext/backups/jobs", headers=headers)).json()
    assert rows[0]["last_status"] == "unreachable"
    assert "GET /cluster/backup -> HTTP 403: Dem Token fehlt ein Recht für diese Abfrage. Grund laut Proxmox: Permission check failed (/, Sys.Audit)." in str(rows[0])
    state["forced"] = {"status": 502, "body": "<html><h1>angreifer</h1></html>", "media_type": "text/html"}
    rows = (await client.get("/api/v1/ext/backups/jobs", headers=headers)).json()
    assert "angreifer" not in str(rows[0]) and "HTTP 502: Proxmox oder ein Proxy davor meldet einen Fehler." in str(rows[0])


def _backups_connector_answering(status_code: int, content: bytes, headers: dict | None = None):
    """Ein echter Connector, dessen HTTP-Schicht eine feste `httpx.Response` liefert."""
    import httpx

    sys.path.insert(0, str(REPO_EXTENSIONS_DIR / "backups" / "src"))
    from nodvard_deck_ext_backups.connector import ProxmoxBackupApiError, ProxmoxBackupConnector

    class _Http:
        async def request(self, method, url, **kwargs):
            return httpx.Response(status_code, content=content, headers=headers, request=httpx.Request(method, url))

    connector = ProxmoxBackupConnector(type("C", (), {"http": _Http()})(), base_url="https://x:8006", token_id="a@pve!t", token_secret="geheim-1234")
    return connector, ProxmoxBackupApiError


@pytest.mark.asyncio
@pytest.mark.parametrize("status_code", [300, 304, 308, 399])
async def test_backups_connector_every_3xx_is_a_readable_error(status_code):
    """Der ganze Bereich 300 bis 399 gilt als Weiterleitung, auch 304. Der Rumpf wird nicht gelesen,
    Location und Zugangsdaten stehen nicht im Text."""
    connector, error = _backups_connector_answering(
        status_code, b'{"data": {"version": "8.1.3"}}', {"Location": "https://192.168.2.99/andere-seite"}
    )
    with pytest.raises(error) as caught:
        await connector._request("GET", "/version")
    text = str(caught.value)
    assert text.startswith(f"Der Server hat die Verbindung auf eine andere Adresse umgeleitet (HTTP {status_code}).")
    assert "andere-seite" not in text and "geheim-1234" not in text and "PVEAPIToken" not in text


@pytest.mark.asyncio
@pytest.mark.parametrize("content", [b"", b"<html></html>", b"[1, 2]", b"null", b'"text"'])
async def test_backups_connector_2xx_without_json_object_is_a_readable_error(content):
    """Leerer Rumpf, HTML oder JSON, das kein Objekt ist: ein lesbarer Satz statt eines rohen Fehlers."""
    connector, error = _backups_connector_answering(200, content)
    with pytest.raises(error, match=r"^Die Antwort von Proxmox hat nicht das erwartete Format \(HTTP 200\)\. Stimmt die Adresse\?$"):
        await connector._request("DELETE", "/x")


@pytest.mark.asyncio
async def test_backups_connector_4xx_gives_a_fixed_sentence_and_normal_answers_pass():
    """4xx nennt Methode, Pfad, Status und einen festen Satz; der Antworttext (hier Klartext) steht nicht darin.
    `{"data": null}` ist ein Erfolg."""
    connector, error = _backups_connector_answering(403, b"Permission check failed")
    with pytest.raises(error, match=r"^GET /version -> HTTP 403: Dem Token fehlt ein Recht für diese Abfrage\.$"):
        await connector._request("GET", "/version")
    connector, _ = _backups_connector_answering(200, b'{"data": null}')
    assert await connector._request("DELETE", "/x") is None


@pytest.mark.asyncio
async def test_simple_old_job_ref_still_works(client, db_session, test_settings, mock_backup_api):
    base_url, state = mock_backup_api
    state["jobs"] = [{"id": "nightly", "vmid": "100", "storage": "backup-pve1", "schedule": "*-*-* 02:30", "enabled": 1, "node": "pve2"}]
    token = await _setup_backups_connections(client, db_session, test_settings, [
        {"name": "other", "base_url": base_url, "token_id": _TOKEN_ID},
        {"name": "pve", "base_url": base_url, "token_id": _TOKEN_ID},
    ])
    headers = _auth_header(token)

    res = await client.get("/api/v1/ext/backups/jobs/pve--nightly--100/config", headers=headers)
    assert res.status_code == 200, res.text
    assert res.json()["job_id"] == "nightly"
    history = await client.get("/api/v1/ext/backups/jobs/pve--nightly--100/history", headers=headers)
    assert history.status_code == 200, history.text


@pytest.mark.asyncio
async def test_old_job_ref_with_double_dash_in_connection_name_is_refused(
    client, db_session, test_settings, mock_backup_api
):
    base_url, state = mock_backup_api
    state["jobs"] = [{"id": "nightly", "vmid": "100", "storage": "backup-pve1", "schedule": "*-*-* 02:30", "enabled": 1, "node": "pve2"}]
    token = await _setup_backups_connections(client, db_session, test_settings, [
        {"name": "other", "base_url": base_url, "token_id": _TOKEN_ID},
        {"name": "pve--west", "base_url": base_url, "token_id": _TOKEN_ID},
    ])

    res = await client.get("/api/v1/ext/backups/jobs/pve--west--nightly--100/config", headers=_auth_header(token))
    assert res.status_code == 409, res.text


@pytest.mark.asyncio
async def test_old_job_ref_is_refused_after_the_other_connection_was_deleted(
    client, db_session, test_settings, mock_backup_api
):
    """Nur `pve--west` ist übrig: die Kennung `pve--west--nightly--100` darf nicht mehr als eindeutig gelten."""
    base_url, state = mock_backup_api
    state["jobs"] = [{"id": "nightly", "vmid": "100", "storage": "backup-pve1", "schedule": "*-*-* 02:30", "enabled": 1, "node": "pve2"}]
    token = await _setup_backups_connections(client, db_session, test_settings, [
        {"name": "pve--west", "base_url": base_url, "token_id": _TOKEN_ID},
    ])

    res = await _edit_old_ref(client, token)
    assert res.status_code == 409, res.text
    assert "neu laden" in res.json()["detail"]
    assert "job_updates" not in state


@pytest.mark.asyncio
async def test_old_job_ref_matching_two_jobs_is_refused_with_a_reload_hint(
    client, db_session, test_settings, mock_backup_api
):
    base_url, state = mock_backup_api
    state["jobs"] = [
        {"id": "nightly", "vmid": "100", "storage": "backup-pve1", "schedule": "*-*-* 02:30", "enabled": 1, "node": "pve2"},
        {"id": "west--nightly", "vmid": "100", "storage": "backup-pve1", "schedule": "*-*-* 03:30", "enabled": 1, "node": "pve2"},
    ]
    token = await _setup_backups_connections(client, db_session, test_settings, [
        {"name": "pve", "base_url": base_url, "token_id": _TOKEN_ID},
        {"name": "pve--west", "base_url": base_url, "token_id": _TOKEN_ID},
    ])
    headers = _auth_header(token)

    res = await client.post(
        "/api/v1/ext/backups/jobs/pve--west--nightly--100/edit", json={"changes": {"schedule": "sun 03:00"}}, headers=headers
    )
    assert res.status_code == 409, res.text
    assert "neu laden" in res.json()["detail"]
    assert "job_updates" not in state


@pytest.mark.asyncio
async def test_old_job_ref_matching_two_jobs_is_a_conflict_on_retry_too(
    client, db_session, test_settings, mock_backup_api
):
    base_url, state = mock_backup_api
    state["jobs"] = [
        {"id": "nightly", "vmid": "100", "storage": "backup-pve1", "schedule": "*-*-* 02:30", "enabled": 1, "node": "pve2"},
        {"id": "west--nightly", "vmid": "100", "storage": "backup-pve1", "schedule": "*-*-* 03:30", "enabled": 1, "node": "pve2"},
    ]
    token = await _setup_backups_connections(client, db_session, test_settings, [
        {"name": "pve", "base_url": base_url, "token_id": _TOKEN_ID},
        {"name": "pve--west", "base_url": base_url, "token_id": _TOKEN_ID},
    ])
    res = await client.post("/api/v1/ext/backups/jobs/pve--west--nightly--100/retry", json={}, headers=_auth_header(token))
    assert res.status_code == 409, res.text
    assert "neu laden" in res.json()["detail"]


async def _edit_old_ref(client, token, ref="pve--west--nightly--100"):
    return await client.post(
        f"/api/v1/ext/backups/jobs/{ref}/edit", json={"changes": {"schedule": "sun 03:00"}}, headers=_auth_header(token)
    )


@pytest.mark.asyncio
@pytest.mark.parametrize("second_job", [
    None,
    {"id": "west--nightly", "vmid": "200", "storage": "backup-pve1", "schedule": "*-*-* 03:30", "enabled": 1, "node": "pve2"},
])
async def test_old_job_ref_stays_ambiguous_when_the_other_job_is_gone_or_changed(
    client, db_session, test_settings, mock_backup_api, second_job
):
    """Gelöschter Job oder andere VM-Auswahl am zweiten Server ändert nichts: zwei mögliche Zerlegungen sind ein 409."""
    base_url, state = mock_backup_api
    state["jobs"] = [{"id": "nightly", "vmid": "100", "storage": "backup-pve1", "schedule": "*-*-* 02:30", "enabled": 1, "node": "pve2"}]
    if second_job:
        state["jobs"].append(second_job)
    token = await _setup_backups_connections(client, db_session, test_settings, [
        {"name": "pve", "base_url": base_url, "token_id": _TOKEN_ID},
        {"name": "pve--west", "base_url": base_url, "token_id": _TOKEN_ID},
    ])

    res = await _edit_old_ref(client, token)
    assert res.status_code == 409, res.text
    assert "job_updates" not in state


@pytest.mark.asyncio
async def test_old_job_ref_stays_ambiguous_with_a_disabled_connection(client, db_session, test_settings, mock_backup_api):
    base_url, state = mock_backup_api
    state["jobs"] = [{"id": "nightly", "vmid": "100", "storage": "backup-pve1", "schedule": "*-*-* 02:30", "enabled": 1, "node": "pve2"}]
    token = await _setup_backups_connections(client, db_session, test_settings, [
        {"name": "pve", "base_url": base_url, "token_id": _TOKEN_ID, "enabled": False},
        {"name": "pve--west", "base_url": base_url, "token_id": _TOKEN_ID},
    ])

    res = await _edit_old_ref(client, token)
    assert res.status_code == 409, res.text
    assert "job_updates" not in state


def test_split_legacy_job_ref_needs_exactly_one_reading(monkeypatch):
    monkeypatch.syspath_prepend(str(Path(__file__).resolve().parents[2] / "extensions" / "backups" / "src"))
    from nodvard_deck_ext_backups.capabilities import split_legacy_job_ref

    try:
        assert split_legacy_job_ref("a--b--100") == ("a", "b", "100")
        for ref in ("pve--west--nightly--100", "pve---nightly--100", "pve--y---100", "a--b--x", "--b--100", "a----100"):
            assert split_legacy_job_ref(ref) is None, ref
    finally:
        for name in list(sys.modules):
            if name.startswith("nodvard_deck_ext_backups"):
                del sys.modules[name]


@pytest.mark.asyncio
async def test_old_job_ref_with_one_connection_down_is_refused_not_redirected(
    client, db_session, test_settings, mock_backup_api
):
    base_url, state = mock_backup_api
    state["jobs"] = [{"id": "nightly", "vmid": "100", "storage": "backup-pve1", "schedule": "*-*-* 02:30", "enabled": 1, "node": "pve2"}]
    sock = socket.socket(socket.AF_INET, socket.SOCK_STREAM)
    sock.bind(("127.0.0.1", 0))
    closed_port = sock.getsockname()[1]
    sock.close()
    token = await _setup_backups_connections(client, db_session, test_settings, [
        {"name": "pve", "base_url": f"http://127.0.0.1:{closed_port}", "token_id": _TOKEN_ID},
        {"name": "pve--west", "base_url": base_url, "token_id": _TOKEN_ID},
    ])

    res = await client.post(
        "/api/v1/ext/backups/jobs/pve--west--nightly--100/edit",
        json={"changes": {"schedule": "sun 03:00"}}, headers=_auth_header(token),
    )
    assert res.status_code == 409, res.text
    assert "neu laden" in res.json()["detail"]
    assert "job_updates" not in state


def _watch_ctx():
    import logging
    from types import SimpleNamespace

    return SimpleNamespace(logger=logging.getLogger("test"))


def test_legacy_state_is_translated_once_and_ambiguous_keys_are_dropped(ext_backups_src, tmp_path):
    from nodvard_deck_ext_backups.capabilities import _job_ref
    from nodvard_deck_ext_backups.watch import _load_state, age_key

    rows = [
        {"connection": "~2d", "job_id": "nightly", "vmid": "100", "job_ref": _job_ref("~2d", "nightly", "100")},
        {"connection": "-", "job_id": "nightly", "vmid": "100", "job_ref": _job_ref("-", "nightly", "100")},
        {"connection": "a--b", "job_id": "c", "vmid": "1", "job_ref": _job_ref("a--b", "c", "1")},
        {"connection": "a", "job_id": "b--c", "vmid": "1", "job_ref": _job_ref("a", "b--c", "1")},
        {"connection": "gone", "job_id": "", "vmid": "", "job_ref": "", "last_status": "unreachable"},
    ]
    path = tmp_path / "watch-state.json"
    path.write_text(json.dumps({
        "~2d--nightly--100": 1, "---nightly--100": 2, "a--b--c--1": 3, "age:~2d--100": 4, "age:---100": 5,
        "gone--old--7": 6,
    }), encoding="utf-8")

    state = _load_state(_watch_ctx(), path, rows)

    assert state[_job_ref("~2d", "nightly", "100")] == 1
    assert state[_job_ref("-", "nightly", "100")] == 2
    assert state[_job_ref("gone", "old", "7")] == 6, "Zustand einer nicht erreichbaren Verbindung bleibt"
    assert state[age_key("~2d", "100")] == 4
    assert state[age_key("-", "100")] == 5
    assert _job_ref("a--b", "c", "1") not in state and _job_ref("a", "b--c", "1") not in state, "mehrdeutig: verworfen"


def test_legacy_key_fitting_an_unreachable_connection_and_a_listed_job_is_dropped(ext_backups_src, tmp_path):
    from nodvard_deck_ext_backups.capabilities import _job_ref
    from nodvard_deck_ext_backups.watch import _load_state

    rows = [
        {"connection": "a", "job_id": "b--c", "vmid": "100", "job_ref": _job_ref("a", "b--c", "100"), "last_status": "ok"},
        {"connection": "a--b", "job_id": "", "vmid": "", "job_ref": "", "last_status": "unreachable"},
    ]
    path = tmp_path / "watch-state.json"
    path.write_text(json.dumps({"a--b--c--100": 7}), encoding="utf-8")

    state = _load_state(_watch_ctx(), path, rows)

    assert state == {}, "passt auf zwei Verbindungen: lieber verwerfen als dem falschen Job zuordnen"


def test_legacy_key_fitting_a_configured_connection_without_jobs_is_dropped(ext_backups_src, tmp_path):
    from nodvard_deck_ext_backups.capabilities import _job_ref
    from nodvard_deck_ext_backups.watch import _load_state

    rows = [
        {"connection": "a", "job_id": "b--c", "vmid": "100", "job_ref": _job_ref("a", "b--c", "100"), "last_status": "ok"},
    ]
    path = tmp_path / "watch-state.json"
    path.write_text(json.dumps({"a--b--c--100": 7}), encoding="utf-8")

    state = _load_state(_watch_ctx(), path, rows, configured=["a", "a--b"])

    assert state == {}, "die Verbindung a--b ohne Jobs macht die Zuordnung mehrdeutig"


def test_state_file_round_trips_with_a_version(ext_backups_src, tmp_path):
    from nodvard_deck_ext_backups.capabilities import _job_ref
    from nodvard_deck_ext_backups.watch import _from_entries, _to_entries, age_key

    state = {_job_ref("a--b", "c", "1"): 5, age_key("~x", "9"): {"ok_pending": True}}

    data = _to_entries(state)

    assert data["version"] == 2
    assert _from_entries(json.loads(json.dumps(data))) == state


@pytest.mark.asyncio
async def test_old_state_of_unreachable_tilde_connection_does_not_stop_the_watch(client, db_session, test_settings, mock_backup_api):
    import socket

    sock = socket.socket()
    sock.bind(("127.0.0.1", 0))
    dead_port = sock.getsockname()[1]
    sock.close()
    base_url, state = mock_backup_api
    await _setup_backups_connections(
        client, db_session, test_settings,
        [
            {"name": "~x", "base_url": f"http://127.0.0.1:{dead_port}", "token_id": _TOKEN_ID},
            {"name": "primary", "base_url": base_url, "token_id": _TOKEN_ID},
        ],
    )
    state["tasks"] = [_vzdump(1, 100, ago=3600)]
    state["backup_files"] = {}
    state_file = Path(str(get_extension_runtime().loaded["backups"].ctx.data_dir)) / "watch-state.json"
    state_file.parent.mkdir(parents=True, exist_ok=True)
    state_file.write_text(json.dumps({"~x--nightly--100": 500, "age:~x--104": 500, "kaputt": 1}), encoding="utf-8")

    await _run_backup_watch()
    kept = _read_watch_state(state_file)
    assert "~x--nightly--100" in kept, "der Zustand der nicht erreichbaren Verbindung bleibt liegen"
    assert "age:~x--104" in kept


@pytest.mark.asyncio
async def test_listed_refs_of_colliding_old_names_address_each_job_separately(
    client, db_session, test_settings, mock_backup_api
):
    base_url, state = mock_backup_api
    state["jobs"] = [
        {"id": "nightly", "vmid": "100", "storage": "backup-pve1", "schedule": "*-*-* 02:30", "enabled": 1, "node": "pve2"},
        {"id": "west--nightly", "vmid": "100", "storage": "backup-pve1", "schedule": "*-*-* 03:30", "enabled": 1, "node": "pve2"},
    ]
    token = await _setup_backups_connections(client, db_session, test_settings, [
        {"name": "pve", "base_url": base_url, "token_id": _TOKEN_ID},
        {"name": "pve--west", "base_url": base_url, "token_id": _TOKEN_ID},
    ])
    headers = _auth_header(token)

    listed = await client.get("/api/v1/ext/backups/jobs", headers=headers)
    assert listed.status_code == 200, listed.text
    refs = {(r["connection"], r["job_id"]): r["job_ref"] for r in listed.json() if r["vmid"] == "100"}
    assert refs[("pve", "west--nightly")] != refs[("pve--west", "nightly")]

    for (connection, job_id), ref in refs.items():
        res = await client.get(f"/api/v1/ext/backups/jobs/{ref}/config", headers=headers)
        assert res.status_code == 200, res.text
        assert res.json()["job_id"] == job_id
