"""Nodvard Shield: ein kaputter Zeitplan in den Einstellungen legt den Start nicht mehr lahm."""

from __future__ import annotations

import logging
import sys
from pathlib import Path
from types import SimpleNamespace
from unittest.mock import AsyncMock

import pytest
from nodvard_deck.core.cron import cron_trigger
from shield_test_helpers import FakeActions


@pytest.fixture
def defender_api(monkeypatch):
    monkeypatch.syspath_prepend(str(Path(__file__).resolve().parents[2] / "extensions" / "shield" / "src"))
    from nodvard_deck_ext_shield import defender_api

    yield defender_api
    for name in list(sys.modules):
        if name == "nodvard_deck_ext_shield" or name.startswith("nodvard_deck_ext_shield."):
            del sys.modules[name]


@pytest.fixture
def checks(defender_api):
    from nodvard_deck_ext_shield import checks

    return checks


@pytest.fixture
def reports(defender_api):
    from nodvard_deck_ext_shield import reports

    return reports


class _Settings:
    def __init__(self, values: dict) -> None:
        self._values = values

    async def get(self) -> dict:
        return dict(self._values)


class _Scheduler:
    def __init__(self) -> None:
        self.jobs: list = []

    def validate_schedule(self, schedule: str) -> None:
        cron_trigger(schedule)

    async def register_job(self, spec) -> None:
        if spec.enabled:
            cron_trigger(spec.schedule)  # wie der Kern: ein kaputter Zeitplan wirft hier
        self.jobs.append(spec)


class _Notify:
    def __init__(self) -> None:
        self.sent: list = []

    async def send(self, notification, **_kwargs) -> None:
        self.sent.append(notification)


class _Ctx:
    def __init__(self, values: dict) -> None:
        self.settings = _Settings(values)
        self.scheduler = _Scheduler()
        self.notify = _Notify()
        self.actions = FakeActions()


class _Updates:
    def schedule_catch_up(self) -> None:
        pass


@pytest.mark.asyncio
async def test_a_broken_schedule_from_the_settings_falls_back_to_the_default(caplog, defender_api):
    """Frueher warf `register_job()` beim ersten kaputten Zeitplan, `setup()` brach ab, und die ganze
    Erweiterung stand auf 'error' (keine Scans, kein Waechter, kein Executor)."""
    logging.getLogger(defender_api.LOGGER).disabled = False
    ctx = _Ctx({"quick_scan_cron": "@daily", "deep_scan_cron": "0 24 * * *", "audit_cron": "0 3 * * 0"})
    with caplog.at_level(logging.WARNING, logger=defender_api.LOGGER):
        await defender_api.register_jobs(ctx, object(), _Updates())

    by_id = {j.id: j for j in ctx.scheduler.jobs}
    assert by_id["defender-quick"].schedule == defender_api.DEFAULT_CRONS["quick"]
    assert by_id["defender-deep"].schedule == defender_api.DEFAULT_CRONS["deep"]
    assert by_id["defender-audit"].schedule == "0 3 * * 0"  # gueltig: bleibt
    assert len(by_id) == 7  # alle Jobs angemeldet (ohne Guard)
    assert [n.title for n in ctx.notify.sent] == [
        "Zeitplan „Virenschutz: Schnellscan“ ist ungültig",
        "Zeitplan „Virenschutz: Tiefenscan“ ist ungültig",
    ]
    assert "@daily" in ctx.notify.sent[0].body and defender_api.DEFAULT_CRONS["quick"] in ctx.notify.sent[0].body
    records = [r for r in caplog.records if "shield_job_schedule_invalid" in r.getMessage()]
    assert len(records) == 2 and all(r.exc_info is None for r in records)  # Warnung, kein Traceback


@pytest.mark.asyncio
async def test_a_disabled_job_with_a_broken_schedule_needs_no_fallback(defender_api):
    ctx = _Ctx({"quick_scan_cron": "@daily", "quick_scan_enabled": False})
    await defender_api.register_jobs(ctx, object(), _Updates())
    assert ctx.notify.sent == []
    assert {j.id for j in ctx.scheduler.jobs} >= {"defender-quick", "defender-deep"}


@pytest.mark.parametrize(("job_id", "kind"), [
    ("defender-quick", "quick"), ("defender-deep", "deep"), ("defender-watch", "watch"),
])
async def test_scan_job_checks_permissions(defender_api, job_id, kind):
    ctx = _Ctx({})
    hosts = [object()]
    defender = SimpleNamespace(target_hosts=AsyncMock(return_value=hosts), start_scans=AsyncMock(return_value=["s1"]))
    await defender_api.register_jobs(ctx, defender, _Updates())
    job = next(job for job in ctx.scheduler.jobs if job.id == job_id)
    assert await job.handler() == {"scans": ["s1"]}
    ctx.actions.check_permissions.assert_awaited_once_with(["hosts.execute"])
    defender.start_scans.assert_awaited_once_with(hosts, kind, paths=None, trigger="schedule", wait=True)


@pytest.mark.parametrize("job_id", ["defender-quick", "defender-deep", "defender-watch"])
async def test_scan_job_refuses_missing_permissions(defender_api, job_id):
    from fastapi import HTTPException

    ctx = _Ctx({})
    ctx.actions.check_permissions.side_effect = HTTPException(status_code=403, detail="hosts.execute")
    defender = SimpleNamespace(target_hosts=AsyncMock(), start_scans=AsyncMock())
    await defender_api.register_jobs(ctx, defender, _Updates())
    job = next(job for job in ctx.scheduler.jobs if job.id == job_id)

    with pytest.raises(HTTPException) as raised:
        await job.handler()

    assert raised.value.status_code == 403
    ctx.actions.check_permissions.assert_awaited_once_with(["hosts.execute"])
    defender.target_hosts.assert_not_awaited()
    defender.start_scans.assert_not_awaited()


@pytest.mark.asyncio
async def test_shield_jobs_require_extra_permissions_for_manual_runs(defender_api, checks, reports):
    ctx = _Ctx({"auto_updates_enabled": True})
    await defender_api.register_jobs(ctx, object(), _Updates(), guard=object())
    await checks.register_job(ctx, AsyncMock())
    await reports.register_job(ctx, AsyncMock())

    permissions = {job.id: job.manual_permission for job in ctx.scheduler.jobs}
    assert permissions == {
        "defender-quick": "soc.manage",
        "defender-deep": "soc.manage",
        "defender-watch": "soc.manage",
        "defender-briefing": "soc.manage",
        "defender-audit": "soc.manage",
        "defender-updates-check": "soc.manage",
        "defender-updates-auto": "soc.manage",
        "defender-guard": "soc.manage",
        "server-checks": "soc.manage",
        "weekly-report": "soc.manage",
    }
    assert {job.id for job in ctx.scheduler.jobs if job.manual_permissions == ("hosts.execute",)} == {
        "defender-quick", "defender-deep", "defender-watch", "defender-updates-auto",
    }


@pytest.mark.asyncio
async def test_auto_update_job_reports_a_refused_proposal(defender_api, monkeypatch):
    from fastapi import HTTPException
    from nodvard_sdk.errors import NodvardError

    class Updates(_Updates):
        async def auto_update(self, *, propose):
            return await propose(object(), "security")

    error = HTTPException(status_code=409, detail="Updates werden bereits ausgeführt.")
    propose = AsyncMock(side_effect=error)
    monkeypatch.setattr(defender_api.ActionCommands, "propose_available_upgrade", propose)
    ctx = _Ctx({"auto_updates_enabled": True})
    await defender_api.register_jobs(ctx, object(), Updates())
    job = next(job for job in ctx.scheduler.jobs if job.id == "defender-updates-auto")

    with pytest.raises(NodvardError, match="Updates werden bereits ausgeführt") as raised:
        await job.handler()

    assert raised.value.__cause__ is error
    propose.assert_awaited_once()
