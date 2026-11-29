"""`ctx.api.access_watch`: Recht beim Verbindungsaufbau und danach laufend."""
from __future__ import annotations

from types import SimpleNamespace

from fastapi import APIRouter, Depends
from nodvard_deck.ext.context import ApiHandle, _PermissionChecker


async def _login(client, db_session, name, role):
    from nodvard_deck.core import security
    from nodvard_deck.models import User
    from nodvard_deck.services import auth as auth_service

    roles = await auth_service.ensure_builtin_roles(db_session)
    user = User(username=name, password_hash=security.hash_password("whatever123"), is_active=True)
    user.roles.append(roles[role])
    db_session.add(user)
    await db_session.commit()
    login = await client.post("/api/v1/auth/login", json={"username": name, "password": "whatever123"})
    assert login.status_code == 200, login.text
    return user, roles, {"Authorization": f"Bearer {login.json()['access_token']}"}


def _mount(permission):
    from nodvard_deck.main import app

    api = ApiHandle(SimpleNamespace(), _PermissionChecker("test-ext", []))
    router = APIRouter(dependency_overrides_provider=app)
    kept = {}

    @router.get("/api/v1/access-watch-probe")
    async def probe(watch=Depends(api.access_watch(permission))):  # noqa: B008
        kept["watch"] = watch
        return {"reason": await watch.ended_reason()}

    app.router.routes[0:0] = router.routes
    return kept


async def test_access_watch_needs_login_and_the_permission(client, db_session):
    _mount("hosts.execute")
    assert (await client.get("/api/v1/access-watch-probe")).status_code == 401
    _, _, viewer = await _login(client, db_session, "betrachter", "viewer")
    assert (await client.get("/api/v1/access-watch-probe", headers=viewer)).status_code == 403
    _, _, operator = await _login(client, db_session, "bediener", "operator")
    allowed = await client.get("/api/v1/access-watch-probe", headers=operator)
    assert allowed.status_code == 200 and allowed.json() == {"reason": None}


async def test_access_watch_ends_when_only_a_weaker_permission_is_left(client, db_session):
    kept = _mount("hosts.execute")
    user, roles, operator = await _login(client, db_session, "bediener", "operator")
    assert (await client.get("/api/v1/access-watch-probe", headers=operator)).status_code == 200
    user.roles[:] = [roles["viewer"]]
    await db_session.commit()
    assert await kept["watch"].ended_reason() == "Dir wurde die Berechtigung dafür entzogen."
