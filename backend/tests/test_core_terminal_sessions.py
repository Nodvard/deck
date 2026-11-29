"""Terminal-Tickets im Speicher: Aufräumen und Höchstzahl."""

from __future__ import annotations

import pytest

from nodvard_deck.core import terminal_sessions
from nodvard_deck.core.terminal_sessions import TerminalSessionLimitError, TerminalSessionRegistry


def _create(
    registry: TerminalSessionRegistry, ttl_s: float = 30.0, *,
    user_id: str = "u1", login_id: str | None = None, host_id: str = "h1",
):
    return registry.create(host_id=host_id, user_id=user_id, login_id=login_id, cols=80, rows=24, ttl_s=ttl_s)


def test_expired_tickets_are_dropped_on_next_create():
    registry = TerminalSessionRegistry()
    old = _create(registry)
    old.created_at -= 100
    fresh = _create(registry)
    assert registry.consume(old.session_id, ttl_s=1000) is None
    assert registry.consume(fresh.session_id, ttl_s=30) is fresh


def test_pending_tickets_stay_under_the_limit(monkeypatch):
    monkeypatch.setattr(terminal_sessions, "MAX_PENDING_TICKETS", 5)
    registry = TerminalSessionRegistry()
    tickets = [_create(registry, user_id=f"u{i}") for i in range(5)]
    with pytest.raises(TerminalSessionLimitError):
        _create(registry, user_id="new-user")
    assert len(registry._tickets) == 5
    for ticket in tickets:
        assert registry.consume(ticket.session_id, ttl_s=30) is ticket
    fresh = _create(registry, user_id="new-user")
    assert registry.consume(fresh.session_id, ttl_s=30) is fresh


def test_one_user_cannot_displace_another_users_ticket(monkeypatch):
    monkeypatch.setattr(terminal_sessions, "MAX_PENDING_TICKETS", 5)
    registry = TerminalSessionRegistry()
    admin = _create(registry, user_id="admin", login_id="admin-login")
    for i in range(20):
        try:
            _create(registry, user_id="operator", login_id=f"login-{i}", host_id=f"host-{i}")
        except TerminalSessionLimitError:
            pass
    assert registry.consume(admin.session_id, ttl_s=30) is admin


def test_user_limit_spans_logins_and_hosts():
    registry = TerminalSessionRegistry()
    tickets = [
        _create(registry, user_id="operator", login_id=f"login-{i}", host_id=f"host-{i}")
        for i in range(10)
    ]
    with pytest.raises(TerminalSessionLimitError):
        _create(registry, user_id="operator", login_id="another-login", host_id="another-host")
    admin = _create(registry, user_id="admin")
    assert registry.consume(admin.session_id, ttl_s=30) is admin
    for ticket in tickets:
        assert registry.consume(ticket.session_id, ttl_s=30) is ticket
    fresh = _create(registry, user_id="operator")
    assert registry.consume(fresh.session_id, ttl_s=30) is fresh


def test_expired_tickets_free_user_and_global_capacity(monkeypatch):
    monkeypatch.setattr(terminal_sessions, "MAX_PENDING_TICKETS", 10)
    registry = TerminalSessionRegistry()
    tickets = [_create(registry) for _ in range(10)]
    tickets[0].created_at -= 100
    fresh = _create(registry)
    assert registry.consume(tickets[0].session_id, ttl_s=1000) is None
    assert registry.consume(fresh.session_id, ttl_s=30) is fresh
    for ticket in tickets[1:]:
        assert registry.consume(ticket.session_id, ttl_s=30) is ticket


def test_fresh_ticket_is_redeemed_exactly_once():
    registry = TerminalSessionRegistry()
    ticket = _create(registry)
    assert registry.consume(ticket.session_id, ttl_s=30) is ticket
    assert registry.consume(ticket.session_id, ttl_s=30) is None
