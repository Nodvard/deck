from __future__ import annotations

import logging
import sys
from pathlib import Path
from types import SimpleNamespace
from typing import Any

import pytest
from exec_gate_helpers import ReadingExec
from extension_test_support import enable_module
from nodvard_sdk import NotifyResult

REPO_EXTENSIONS_DIR = Path(__file__).resolve().parents[2] / "extensions"


@pytest.fixture
def system(monkeypatch):
    monkeypatch.syspath_prepend(str(REPO_EXTENSIONS_DIR / "system/src"))
    import nodvard_deck_ext_system

    yield nodvard_deck_ext_system
    for name in list(sys.modules):
        if name == "nodvard_deck_ext_system" or name.startswith("nodvard_deck_ext_system."):
            sys.modules.pop(name, None)


def _host(hid: str, name: str, *, status: str = "up", os_family: str = "linux", credential: bool = True, display: str | None = None) -> Any:
    return SimpleNamespace(id=hid, name=name, display_name=display or name, os_family=os_family, has_credential=credential, status=SimpleNamespace(value=status))


class FakeCtx:
    def __init__(self, tmp_path: Path, hosts: list[Any], outputs: dict[str, Any], settings: dict[str, Any] | None = None) -> None:
        self.data_dir = tmp_path
        self._hosts = hosts
        self.outputs = outputs  # host.id -> Text oder Exception
        self._settings = settings or {}
        self.sent: list[Any] = []
        self.suppressed = False  # Wartungsfenster laeuft
        self.send_error: Exception | None = None
        self.runs: list[tuple[str, str]] = []
        self.logger = logging.getLogger("test-system-warnung")
        ctx = self
        ctx.hosts = SimpleNamespace(list=ctx._list_hosts)
        ctx.settings = SimpleNamespace(get=ctx._get_settings)
        ctx.exec = ReadingExec(ext_id="system", run=ctx._run)
        ctx.notify = SimpleNamespace(send=ctx._send, would_suppress=ctx._would_suppress)

    async def _list_hosts(self, **_: Any) -> list[Any]:
        return self._hosts

    async def _get_settings(self) -> dict[str, Any]:
        return self._settings

    async def _run(self, host: Any, command: str, *, timeout_s: int = 60, **_: Any) -> Any:
        self.runs.append((host.id, command))
        out = self.outputs[host.id]
        if isinstance(out, Exception):
            raise out
        return SimpleNamespace(stdout=out, stderr="", exit_code=0)

    async def _send(self, notification: Any, **_: Any) -> Any:
        if self.send_error:
            raise self.send_error
        self.sent.append(notification)
        return NotifyResult(notification_id=str(len(self.sent)), suppressed=self.suppressed)

    async def _would_suppress(self, **_: Any) -> bool:
        return self.suppressed

    def titles(self) -> list[str]:
        return [n.title for n in self.sent]


async def _role_headers(client, db_session, role: str) -> dict:
    from nodvard_deck.core import security
    from nodvard_deck.models import User
    from nodvard_deck.services import auth as auth_service

    roles = await auth_service.ensure_builtin_roles(db_session)
    user = User(username=f"{role}1", password_hash=security.hash_password("whatever123"), is_active=True)
    user.roles.append(roles[role])
    db_session.add(user)
    await db_session.commit()
    login = await client.post("/api/v1/auth/login", json={"username": f"{role}1", "password": "whatever123"})
    assert login.status_code == 200, login.text
    return {"Authorization": f"Bearer {login.json()['access_token']}"}


@pytest.fixture
async def limit_api(client, db_session, test_settings, request, monkeypatch):
    from nodvard_deck.ext.runtime import get_extension_runtime
    from nodvard_deck.services import extensions as extensions_service
    from nodvard_deck.services import hosts as hosts_service

    host = await hosts_service.create_host(db_session, name="server-a", address="192.0.2.10")
    await db_session.commit()
    test_settings.extensions_dir = REPO_EXTENSIONS_DIR
    await extensions_service.discover_and_sync(db_session, test_settings)
    denied = getattr(request, "param", ())
    if denied:
        manifest = get_extension_runtime().discovered["system"].manifest
        monkeypatch.setattr(manifest, "permissions", [p for p in manifest.permissions if p not in denied])
    await client.post("/api/v1/auth/bootstrap", json={"username": "owner1", "password": "correct-horse-battery", "setup_code": "TEST-CODE-2345"})
    token = (await client.post("/api/v1/auth/login", json={"username": "owner1", "password": "correct-horse-battery"})).json()["access_token"]
    headers = {"Authorization": f"Bearer {token}"}
    enabled = await enable_module(client, "/api/v1/extensions/system/enable", headers=headers)
    assert enabled.status_code == 200, enabled.text
    return SimpleNamespace(host=host, headers=headers, url=f"/api/v1/ext/system/hosts/{host.id}/temp-limit")
