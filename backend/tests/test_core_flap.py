"""Generalisiertes Anti-Flapping (docs/03-DATA-MODEL.md §5): 1:1-Schwellenwerte aus dem
Vorgaengersystem (RESTART_HISTORY/MAX_RESTARTS/FLAP_WINDOW_SECONDS)."""

from __future__ import annotations

import asyncio

import pytest

from nodvard_deck.core import flap
from nodvard_deck.models import ActionFlapHistory, Host


def test_fingerprint_is_stable_regardless_of_payload_key_order():
    a = flap.fingerprint("host-1", "shell.exec", {"command": "true", "timeout": 5})
    b = flap.fingerprint("host-1", "shell.exec", {"timeout": 5, "command": "true"})
    assert a == b


def test_fingerprint_differs_for_different_hosts_types_or_payloads():
    base = flap.fingerprint("host-1", "shell.exec", {"command": "true"})
    assert base != flap.fingerprint("host-2", "shell.exec", {"command": "true"})
    assert base != flap.fingerprint("host-1", "docker.restart", {"command": "true"})
    assert base != flap.fingerprint("host-1", "shell.exec", {"command": "false"})


@pytest.mark.asyncio
@pytest.mark.parametrize("os_family,first,second", [
    ("linux", "systemctl restart database", "systemctl  restart database"),
    ("linux", "systemctl restart database", " systemctl\trestart  database "),
    ("linux", "printf '%s' '$('", "printf  '%s'  '$(' "),
    ("linux", r'printf "%s" "\${name}"', r'printf  "%s" "\${name}"'),
    ("linux", r'printf "%s" "\`"', r'printf  "%s" "\`"'),
    ("linux", 'printf "%s" "<("', 'printf  "%s"  "<("'),
    ("other", "printf %s fertig", "printf  %s fertig"),
    ("linux", "printf %s $'fertig'", "printf  %s $'fertig'"),
    ("linux", r"printf %s $'a\'  b $('", r"printf  %s $'a\'  b $('"),
    ("linux", r"printf %s $$'a\' fertig", r"printf %s $$'a\'  fertig"),
])
async def test_command_spacing_shares_the_flap_limit(db_session, os_family, first, second):
    from nodvard_deck.core import gate
    from nodvard_sdk import ActionRequest, Actor

    host = Host(name="test-host", address="host.example", os_family=os_family)
    db_session.add(host)
    await db_session.flush()
    attempts = [(first, "autonomy:propose")] * flap.MAX_COUNT + [(second, "flap_limit")]
    for text, rule in attempts:
        decision = await gate.propose(
            db_session, ext_id="terminal", command_field="command",
            request=ActionRequest(
                action_type="shell.exec", payload={"command": text}, host_ref=host.id,
                proposed_by=Actor.extension("terminal"), reason="Befehl ausführen",
            ),
        )
        assert decision.rule == rule


@pytest.mark.asyncio
async def test_command_spacing_keeps_separate_limits_on_windows(db_session):
    from nodvard_deck.core import gate
    from nodvard_sdk import ActionRequest, Actor

    host = Host(name="test-host", address="host.example", os_family="windows")
    db_session.add(host)
    await db_session.flush()
    attempts = [("echo a b", "autonomy:propose")] * flap.MAX_COUNT
    attempts.extend([
        ("echo a b", "flap_limit"),
        ("echo a  b", "autonomy:propose"),
    ])
    for command, rule in attempts:
        decision = await gate.propose(
            db_session, ext_id="terminal", command_field="command",
            request=ActionRequest(
                action_type="shell.exec", payload={"command": command}, host_ref=host.id,
                proposed_by=Actor.extension("terminal"), reason="Befehl ausführen",
            ),
        )
        assert decision.rule == rule, command


@pytest.mark.parametrize("first,second", [
    ("printf 'a  b'", "printf 'a b'"),
    ('printf "a  b"', 'printf "a b"'),
    (r"printf %s $'a\'  b'", r"printf %s $'a\' b'"),
    ("[[ $'a  b' =~ (a  b) ]]", "[[ $'a  b' =~ (a b) ]]"),
    (r"printf a\ \ b", r"printf a\ b"),
    ("printf a\\  b", "printf a\\ b"),
    ("printf a\\ ", "printf a\\"),
    ("printf 'a\n'", "printf 'a'"),
    ("echo a\necho b", "echo a echo b"),
    ("cat <<EOF\na  b\nEOF", "cat <<EOF\na b\nEOF"),
    ('''printf '%s' "$(printf '%s' "a  b")"''', '''printf '%s' "$(printf '%s' "a b")"'''),
])
def test_command_fingerprint_keeps_meaningful_spacing(first, second):
    assert flap.fingerprint("host-1", "shell.exec", {"command": first}, command_field="command", posix_shell=True) != (
        flap.fingerprint("host-1", "shell.exec", {"command": second}, command_field="command", posix_shell=True)
    )


@pytest.mark.parametrize("command", ["printf ok\n", "\n  printf ok\n \t\n"])
def test_command_fingerprint_ignores_blank_lines_around_simple_commands(command):
    kwargs = {"command_field": "command", "posix_shell": True}
    assert flap.fingerprint("host-1", "shell.exec", {"command": command}, **kwargs) == (
        flap.fingerprint("host-1", "shell.exec", {"command": "printf ok"}, **kwargs)
    )


def test_command_fingerprint_uses_the_declared_field():
    kwargs = {"command_field": "script", "posix_shell": True}
    assert flap.fingerprint("host-1", "script.run", {"script": " uptime ", "unused": 1}, **kwargs) == (
        flap.fingerprint("host-1", "script.run", {"script": "uptime"}, **kwargs)
    )
    assert flap.fingerprint("host-1", "vm.start", {"vmid": 1}) != (
        flap.fingerprint("host-1", "vm.start", {"vmid": 2})
    )


@pytest.mark.asyncio
async def test_scripts_with_masked_parameters_have_separate_limits(db_session):
    from nodvard_deck.core import gate
    from nodvard_sdk import ActionRequest, Actor

    attempts = [("first", "autonomy:propose")] * flap.MAX_COUNT
    attempts.extend([("first", "flap_limit"), ("second", "autonomy:propose")])
    for script_id, expected_rule in attempts:
        decision = await gate.propose(
            db_session, ext_id="scripts", command_field="command",
            request=ActionRequest(
                action_type="script.run", host_ref="host-1", proposed_by=Actor.extension("scripts"),
                reason="Skript ausführen",
                payload={"command": "demo ***", "script_id": script_id, "secret_params": ["value"], "params": {}},
            ),
        )
        assert decision.rule == expected_rule, script_id


@pytest.mark.asyncio
async def test_check_and_record_blocks_after_max_count_within_window(db_session):
    kwargs = dict(host_id="host-1", action_type="shell.exec", payload={"command": "uptime"})

    for _ in range(flap.MAX_COUNT):
        fp, blocked = await flap.check_and_record(db_session, **kwargs)
        assert blocked is False

    fp, blocked = await flap.check_and_record(db_session, **kwargs)
    assert blocked is True
    assert fp == flap.fingerprint("host-1", "shell.exec", {"command": "uptime"})


@pytest.mark.asyncio
async def test_concurrent_reservations_share_one_quota(file_db):
    from sqlalchemy import select

    workers = flap.MAX_COUNT + 2
    reads = asyncio.Barrier(workers)

    async def reserve():
        async with file_db.begin() as session:
            execute = session.execute

            async def synchronized_execute(statement, *args, **kwargs):
                result = await execute(statement, *args, **kwargs)
                if statement.is_select:
                    await reads.wait()
                return result

            session.execute = synchronized_execute
            _, blocked = await flap.check_and_record(
                session, host_id=None, action_type="example.refresh", payload={},
            )
            return blocked

    results = await asyncio.wait_for(asyncio.gather(*(reserve() for _ in range(workers))), timeout=10)
    assert results.count(False) == flap.MAX_COUNT
    async with file_db() as session:
        recorded = (await session.scalars(select(ActionFlapHistory.blocked))).all()
    assert sorted(recorded) == sorted(results)


@pytest.mark.asyncio
async def test_check_and_record_does_not_mix_different_fingerprints(db_session):
    for _ in range(flap.MAX_COUNT):
        _, blocked = await flap.check_and_record(
            db_session, host_id="host-1", action_type="shell.exec", payload={"command": "a"}
        )
        assert blocked is False

    # Anderer Fingerprint (anderer Befehl) -- eigenes, noch leeres Kontingent.
    _, blocked = await flap.check_and_record(
        db_session, host_id="host-1", action_type="shell.exec", payload={"command": "b"}
    )
    assert blocked is False


@pytest.mark.asyncio
async def test_a_blocked_attempt_does_not_itself_count_toward_the_limit_again(db_session):
    """Ein bereits blockierter Versuch wird als `blocked=True` aufgezeichnet, zaehlt
    aber nicht als weiterer 'erlaubter' Versuch fuer die naechste Pruefung -- die Zeile
    existiert nur zur Sichtbarkeit (`GET /audit` o.ae.), nicht um das Limit weiter
    aufzublaehen."""
    kwargs = dict(host_id="host-1", action_type="shell.exec", payload={"command": "x"})
    for _ in range(flap.MAX_COUNT + 2):
        await flap.check_and_record(db_session, **kwargs)

    from sqlalchemy import select

    rows = (await db_session.execute(select(ActionFlapHistory))).scalars().all()
    assert len(rows) == flap.MAX_COUNT + 2
    assert sum(1 for r in rows if r.blocked) == 2
