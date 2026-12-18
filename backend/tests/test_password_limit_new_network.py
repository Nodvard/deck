"""Ein richtiges Passwort aus einem neuen Netz kommt trotz voller Passwortgrenze durch."""

import pytest
from nodvard_deck.core import login_limit

ATTACKERS = ("203.0.113.7", "203.0.113.8", "2001:db8:66::1", "2001:db8:67::1", "198.51.100.200", "198.51.100.201")


@pytest.fixture(autouse=True)
def clock(monkeypatch):
    login_limit.reset()
    now = [1000.0]
    monkeypatch.setattr(login_limit, "_now", lambda: now[0])
    yield now
    login_limit.reset()


def _try(ip: str, name: str = "demo") -> login_limit.Attempt:
    return login_limit.begin(ip, name, brake_name=True, password_login=True)


def _guess_from(nets, clock, rounds: int = 60) -> int:
    """Rät aus `nets`, so oft es die Grenzen zulassen; gibt die Zahl der gezählten Versuche zurück."""
    counted = 0
    for _ in range(rounds):
        for ip in nets:
            try:
                login_limit.failed(_try(ip))
                counted += 1
            except login_limit.Locked:
                pass
        clock[0] += 1
    return counted


def test_known_networks_lock_a_new_one_out_without_the_share(clock, monkeypatch):
    monkeypatch.setattr(login_limit, "MAX_PASSWORD_FAILURES_KNOWN_NETS", login_limit.MAX_PASSWORD_FAILURES_PER_NAME)
    _guess_from(ATTACKERS, clock)
    with pytest.raises(login_limit.Locked):
        _try("192.0.2.55")


def test_new_network_gets_in_while_known_networks_keep_guessing(clock):
    for _ in range(3):
        _guess_from(ATTACKERS, clock)
        owner = _try("192.0.2.55")
        login_limit.succeeded(owner)
        clock[0] += 300


def test_known_networks_fill_only_their_share(clock):
    assert _guess_from(ATTACKERS, clock) == len(ATTACKERS) + login_limit.MAX_PASSWORD_FAILURES_KNOWN_NETS
    with pytest.raises(login_limit.Locked):
        _try(ATTACKERS[0])


def test_new_network_counts_and_is_known_afterwards(clock):
    _guess_from(ATTACKERS, clock)
    login_limit.failed(_try("192.0.2.55"))
    clock[0] += login_limit.NAME_FIRST_WAIT_SECONDS
    with pytest.raises(login_limit.Locked):
        _try("192.0.2.55")


def test_total_limit_still_holds_for_new_networks(clock):
    _guess_from(ATTACKERS, clock)
    fresh = [f"192.0.2.{i}" for i in range(1, 40)]
    counted = _guess_from(fresh, clock, rounds=1)
    assert counted + len(ATTACKERS) + login_limit.MAX_PASSWORD_FAILURES_KNOWN_NETS == (
        login_limit.MAX_PASSWORD_FAILURES_PER_NAME
    )


def test_released_attempt_leaves_network_unknown(clock):
    _guess_from(ATTACKERS, clock)
    login_limit.release(_try("192.0.2.55"))
    login_limit.release(_try("192.0.2.55"))
    login_limit.succeeded(_try("192.0.2.55"))


@pytest.mark.parametrize("elapsed", [0, 1])
@pytest.mark.parametrize("had_failure", [False, True])
def test_overlapping_releases_keep_only_counting_attempts(clock, elapsed, had_failure):
    ip = "192.0.2.55"
    key = ("demo", login_limit.ip_bucket(ip))
    if had_failure:
        login_limit.failed(_plain(ip))
        clock[0] += 1

    first = _plain(ip)
    clock[0] += elapsed
    second = _plain(ip)

    login_limit.release(first)
    assert login_limit._password_net_known_until(key, clock[0]) is not None
    login_limit.release(second)
    assert (login_limit._password_net_known_until(key, clock[0]) is not None) == had_failure


@pytest.mark.parametrize("two_factor", [False, True])
def test_success_forgets_the_network(clock, two_factor):
    ip = "192.0.2.55"
    login_limit.failed(_try(ip))
    login_limit.failed(_try(ip))
    clock[0] += login_limit.WINDOW_SECONDS

    attempt = _try(ip)
    if two_factor:
        login_limit.release(attempt)
        _fill_known(clock)
        with pytest.raises(login_limit.Locked):
            _try(ip)
        attempt = login_limit.begin(ip, "demo", mfa_id="mfa-test")
        assert login_limit.claim_success(attempt)
    login_limit.succeeded(attempt)

    if not two_factor:
        _fill_known(clock)
    login_limit.succeeded(_try(ip))


def test_networks_are_known_per_name_even_when_names_share_a_slot(clock, monkeypatch):
    monkeypatch.setattr(login_limit, "NAME_SLOTS", 1)
    monkeypatch.setattr(login_limit, "MAX_PASSWORD_FAILURES_KNOWN_NETS", 1)
    ip = "192.0.2.55"
    for _ in range(2):
        login_limit.failed(login_limit.begin(ip, "anderer", password_login=True))
    _fill_known(clock, known=1)
    with pytest.raises(login_limit.Locked):
        login_limit.begin(ip, "anderer", password_login=True)
    login_limit.succeeded(_plain(ip))
    with pytest.raises(login_limit.Locked):
        login_limit.begin(ip, "anderer", password_login=True)


@pytest.mark.parametrize("limit", ["known", "total"])
def test_password_limits_are_independent_when_names_share_a_slot(clock, monkeypatch, limit):
    monkeypatch.setattr(login_limit, "NAME_SLOTS", 1)
    ip = "192.0.2.55"
    for _ in range(2):
        login_limit.failed(login_limit.begin(ip, "anderer", password_login=True))
    clock[0] += login_limit.WINDOW_SECONDS

    nets = _fill_known(clock)
    if limit == "total":
        remaining = login_limit.MAX_PASSWORD_FAILURES_PER_NAME - login_limit.MAX_PASSWORD_FAILURES_KNOWN_NETS - len(nets)
        for i in range(remaining):
            login_limit.failed(_plain(f"198.51.100.{i + 1}"))

    with pytest.raises(login_limit.Locked):
        _plain(nets[0] if limit == "known" else ip)
    login_limit.succeeded(login_limit.begin(ip, "anderer", password_login=True))


def _plain(ip: str) -> login_limit.Attempt:
    return login_limit.begin(ip, "demo", password_login=True)


def _fill_known(clock, known: int = login_limit.MAX_PASSWORD_FAILURES_KNOWN_NETS, prefix: str = "70") -> list[str]:
    """Belegt `known` Plätze bekannter Netze: je Netz ein neuer, dann bis zu drei bekannte Versuche."""
    nets: list[str] = []
    while known > 0:
        ip = f"2001:db8:{prefix}:{len(nets):x}::1"
        nets.append(ip)
        login_limit.failed(_plain(ip))
        for _ in range(min(3, known)):
            login_limit.failed(_plain(ip))
            known -= 1
        clock[0] += 1
    return nets


def test_known_share_starts_a_reported_lock(clock):
    nets = _fill_known(clock, login_limit.MAX_PASSWORD_FAILURES_KNOWN_NETS - 1)
    assert login_limit.failed(_plain(nets[0])) == ["password"]
    with pytest.raises(login_limit.Locked):
        _plain(nets[1])
    login_limit.failed(_plain("192.0.2.55"))


def test_release_keeps_a_known_network_known(clock):
    login_limit.failed(_plain("192.0.2.55"))
    login_limit.release(_plain("192.0.2.55"))
    _fill_known(clock)
    with pytest.raises(login_limit.Locked):
        _plain("192.0.2.55")


def test_success_frees_its_place_in_the_known_share(clock):
    nets = _fill_known(clock, login_limit.MAX_PASSWORD_FAILURES_KNOWN_NETS - 2)
    login_limit.failed(_plain("192.0.2.55"))
    login_limit.failed(_plain("192.0.2.55"))
    login_limit.succeeded(_plain("192.0.2.55"))
    login_limit.failed(_plain(nets[-1]))
    with pytest.raises(login_limit.Locked):
        _plain(nets[-1])


def test_networks_become_new_again_after_a_day(clock):
    nets = _fill_known(clock)
    with pytest.raises(login_limit.Locked):
        _plain(nets[0])
    clock[0] += login_limit.NAME_WINDOW_SECONDS
    _fill_known(clock, prefix="71")
    login_limit.failed(_plain(nets[0]))


def test_remembered_networks_stay_bounded(monkeypatch):
    monkeypatch.setattr(login_limit, "NAME_NETWORKS", 4)
    for i in range(10):
        login_limit.failed(_plain(f"192.0.2.{i + 1}"))
    assert len(login_limit._password_nets) == 4


def test_full_history_admits_a_new_repeated_network(clock, monkeypatch):
    monkeypatch.setattr(login_limit, "NAME_NETWORKS", 1)
    for _ in range(2):
        older = login_limit.begin("192.0.2.56", "anderer", password_login=True)
        login_limit.failed(older)

    ip = "192.0.2.55"
    login_limit.failed(_plain(ip))
    latest = _plain(ip)
    login_limit.failed(latest)
    clock[0] += login_limit.WINDOW_SECONDS

    key = (latest.username, latest.bucket)
    assert login_limit._password_net_known_until(key, clock[0]) == latest.ts + login_limit.NAME_WINDOW_SECONDS
    older_key = (older.username, older.bucket)
    assert login_limit._password_net_known_until(older_key, clock[0]) == older.ts + login_limit.NAME_WINDOW_SECONDS
    login_limit.succeeded(_plain(ip))
    assert login_limit._password_net_known_until(key, clock[0]) is None


def test_shared_overflow_slot_keeps_the_latest_expiry(clock, monkeypatch):
    monkeypatch.setattr(login_limit, "NAME_NETWORKS", 1)
    monkeypatch.setattr(login_limit, "_password_overflow_slot", lambda _: 0)
    for _ in range(2):
        login_limit.failed(_plain("192.0.2.55"))
    for _ in range(2):
        login_limit.failed(_plain("192.0.2.56"))
    clock[0] += 1
    for _ in range(2):
        latest = _plain("192.0.2.57")
        login_limit.failed(latest)

    expiry = latest.ts + login_limit.NAME_WINDOW_SECONDS
    clock[0] = expiry - 1
    assert login_limit._password_net_known_until(("demo", "192.0.2.58"), clock[0]) == expiry
    login_limit.succeeded(_plain(latest.ip))
    key = ("demo", "192.0.2.56")
    assert login_limit._password_net_known_until(key, clock[0]) == expiry
    clock[0] = expiry
    assert login_limit._password_net_known_until(key, clock[0]) is None


@pytest.mark.parametrize(("failures", "other_failures"), [(1, 1), (2, 1), (2, 2)])
def test_full_history_keeps_a_network_out_of_the_reserve(clock, monkeypatch, failures, other_failures):
    monkeypatch.setattr(login_limit, "NAME_NETWORKS", 4)
    monkeypatch.setattr(login_limit, "_PASSWORD_HISTORY_SHARDS", 2)
    monkeypatch.setattr(login_limit, "_password_history_shard", lambda username: int(username != "demo"))
    monkeypatch.setattr(login_limit, "MAX_PASSWORD_FAILURES_KNOWN_NETS", 1)
    ip = "192.0.2.55"
    for _ in range(failures):
        login_limit.failed(_plain(ip))
    if failures == 2:
        clock[0] += login_limit.WINDOW_SECONDS
    _fill_known(clock, known=1)
    for i in range(4):
        for _ in range(other_failures):
            login_limit.failed(login_limit.begin(f"192.0.2.{i + 1}", f"name-{i}", password_login=True))

    with pytest.raises(login_limit.Locked):
        _plain(ip)
    login_limit.release(_plain("192.0.2.56"))
    assert len(login_limit._password_nets) <= login_limit.NAME_NETWORKS
    assert sum(map(len, login_limit._repeated_password_nets.values())) <= login_limit.NAME_NETWORKS

    login_limit.succeeded(login_limit.begin(ip, "demo", mfa_id="mfa-test"))
    login_limit.release(_plain(ip))


def test_repeated_history_uses_free_capacity_across_groups(clock, monkeypatch):
    monkeypatch.setattr(login_limit, "NAME_NETWORKS", 4)
    monkeypatch.setattr(login_limit, "_PASSWORD_HISTORY_SHARDS", 2)
    monkeypatch.setattr(login_limit, "_password_history_shard", lambda _: 0)
    monkeypatch.setattr(login_limit, "MAX_PASSWORD_FAILURES_KNOWN_NETS", 1)
    ip = "192.0.2.55"
    for _ in range(2):
        login_limit.failed(_plain(ip))
    clock[0] += login_limit.WINDOW_SECONDS
    _fill_known(clock, known=1)
    for _ in range(2):
        login_limit.failed(login_limit.begin("192.0.2.56", "anderer", password_login=True))

    with pytest.raises(login_limit.Locked):
        _plain(ip)
    assert len(login_limit._repeated_password_nets[0]) == 3
    login_limit.release(_plain("192.0.2.57"))


def test_reclaiming_a_repeated_network_keeps_its_live_failure(clock, monkeypatch):
    monkeypatch.setattr(login_limit, "NAME_NETWORKS", 1)
    monkeypatch.setattr(login_limit, "MAX_PASSWORD_FAILURES_KNOWN_NETS", 1)
    ip = "192.0.2.55"
    first = _plain(ip)
    login_limit.failed(first)
    clock[0] += 2 * login_limit.WINDOW_SECONDS
    login_limit.failed(_plain(ip))

    clock[0] = first.ts + login_limit.NAME_WINDOW_SECONDS
    for _ in range(2):
        login_limit.failed(login_limit.begin("192.0.2.56", "anderer", password_login=True))
    login_limit.succeeded(login_limit.begin("192.0.2.56", "anderer"))

    login_limit.failed(_plain(ip))
    clock[0] += login_limit.WINDOW_SECONDS
    pending = _plain("192.0.2.57")
    known = _plain(pending.ip)
    with pytest.raises(login_limit.Locked):
        _plain(ip)
    login_limit.release(known)
    login_limit.release(pending)


def test_single_failure_eviction_uses_the_time_of_a_reclaimed_failure(clock, monkeypatch):
    monkeypatch.setattr(login_limit, "NAME_NETWORKS", 2)
    monkeypatch.setattr(login_limit, "_PASSWORD_HISTORY_SHARDS", 1)
    old_ip = "192.0.2.55"
    first = _plain(old_ip)
    login_limit.failed(first)
    clock[0] += 2 * login_limit.WINDOW_SECONDS
    last = _plain(old_ip)
    login_limit.failed(last)

    clock[0] = first.ts + login_limit.NAME_WINDOW_SECONDS
    for _ in range(2):
        login_limit.failed(_plain("192.0.2.56"))
    recent = _plain("192.0.2.57")
    login_limit.failed(recent)
    for _ in range(2):
        login_limit.failed(_plain("192.0.2.58"))
    old_key = (last.username, last.bucket)
    assert login_limit._password_nets[old_key] == (last.ts,)

    clock[0] = last.ts + login_limit.NAME_WINDOW_SECONDS
    newest = _plain("192.0.2.59")
    login_limit.failed(newest)

    assert login_limit._password_nets == {
        (recent.username, recent.bucket): (recent.ts,),
        (newest.username, newest.bucket): (newest.ts,),
    }


def test_releasing_a_new_network_keeps_the_name_brake_at_capacity(clock, monkeypatch):
    monkeypatch.setattr(login_limit, "NAME_NETWORKS", 1)
    monkeypatch.setattr(login_limit, "NAME_FREE_FAILURES", 1)
    ip = "192.0.2.55"
    login_limit.failed(_try(ip))

    login_limit.release(_try("192.0.2.56"))

    with pytest.raises(login_limit.Locked) as exc:
        _try(ip)
    assert exc.value.retry_after == login_limit.NAME_FIRST_WAIT_SECONDS


@pytest.mark.parametrize("capacity", [1, 2])
def test_open_attempt_keeps_the_name_brake_at_capacity(clock, monkeypatch, capacity):
    monkeypatch.setattr(login_limit, "NAME_NETWORKS", capacity)
    monkeypatch.setattr(login_limit, "NAME_FREE_FAILURES", 1)
    ip = "192.0.2.55"
    first = _try(ip)
    login_limit.failed(first)
    if capacity == 2:
        clock[0] += 1
        login_limit.failed(_try("192.0.2.56"))
    clock[0] = first.ts + login_limit.NAME_FIRST_WAIT_SECONDS

    pending = _try(ip)
    login_limit.failed(_try("192.0.2.57"))
    login_limit.failed(pending)

    with pytest.raises(login_limit.Locked) as exc:
        _try(ip)
    assert exc.value.retry_after == login_limit.name_wait(2)
    assert len(login_limit._name_nets) == capacity
    if capacity == 2:
        login_limit.release(_try("192.0.2.56"))
        with pytest.raises(login_limit.Locked):
            _try("192.0.2.57")


def test_open_attempt_does_not_protect_expired_name_history(clock, monkeypatch):
    monkeypatch.setattr(login_limit, "NAME_NETWORKS", 2)
    first = _try("192.0.2.55")
    login_limit.failed(first)
    clock[0] += login_limit.NAME_WINDOW_SECONDS - 1
    recent = _try("192.0.2.56")
    login_limit.failed(recent)

    clock[0] += 1
    pending = _try(first.ip)
    newest = _try("192.0.2.57")
    login_limit.failed(newest)

    slot = login_limit._name_slot(first.username)
    assert login_limit._pending_name_nets[slot, pending.bucket] == 1
    assert login_limit._name_nets == {
        (slot, recent.bucket): (recent.ts, 1),
        (slot, newest.bucket): (newest.ts, 1),
    }


def test_late_completion_does_not_hide_expired_name_history(clock, monkeypatch):
    monkeypatch.setattr(login_limit, "NAME_NETWORKS", 2)
    monkeypatch.setattr(login_limit, "NAME_FREE_FAILURES", 1)
    older = _try("192.0.2.55")
    clock[0] += 1
    recent = _try("192.0.2.56")
    login_limit.failed(recent)
    login_limit.failed(older)

    clock[0] = older.ts + login_limit.NAME_WINDOW_SECONDS
    login_limit.failed(_try("192.0.2.57"))
    login_limit.failed(_try(recent.ip))
    with pytest.raises(login_limit.Locked) as exc:
        _try(recent.ip)
    assert exc.value.retry_after == login_limit.name_wait(2)


@pytest.mark.parametrize("expires", [False, True])
def test_name_brake_entry_can_be_replaced_after_open_attempt_ends(clock, monkeypatch, expires):
    monkeypatch.setattr(login_limit, "NAME_NETWORKS", 1)
    monkeypatch.setattr(login_limit, "NAME_FREE_FAILURES", 1)
    ip = "192.0.2.55"
    login_limit.failed(_try(ip))
    clock[0] += login_limit.NAME_FIRST_WAIT_SECONDS
    pending = _try(ip)
    other = _try("192.0.2.56")

    if expires:
        clock[0] += login_limit.WINDOW_SECONDS
    else:
        login_limit.release(pending)
    login_limit.failed(other)
    login_limit.failed(_try(ip))

    with pytest.raises(login_limit.Locked) as exc:
        _try(ip)
    assert exc.value.retry_after == login_limit.NAME_FIRST_WAIT_SECONDS


@pytest.mark.parametrize("free_slot", ["expiry", "release", "success"])
def test_password_attempt_capacity_is_bounded(clock, monkeypatch, free_slot):
    monkeypatch.setattr(login_limit, "MAX_TRACKED_PASSWORD_ATTEMPTS", 2)
    first = _try("192.0.2.1", "eins")
    if free_slot == "expiry":
        login_limit.failed(first)
    clock[0] += 1
    _try("192.0.2.2", "zwei")

    with pytest.raises(login_limit.Locked) as exc:
        _try("192.0.2.3", "drei")
    assert exc.value.retry_after == login_limit.WINDOW_SECONDS - 1
    login_limit.succeeded(_try("127.0.0.1", "drei"))

    if free_slot == "expiry":
        clock[0] += exc.value.retry_after
    elif free_slot == "release":
        login_limit.release(first)
    else:
        login_limit.succeeded(first)
    _try("192.0.2.3", "drei")
    with pytest.raises(login_limit.Locked):
        _try("192.0.2.4", "vier")


@pytest.mark.parametrize("complete", [login_limit.failed, login_limit.release, login_limit.succeeded])
def test_total_lock_is_reported_once_after_known_share_fills(clock, complete):
    nets = _fill_known(clock, login_limit.MAX_PASSWORD_FAILURES_KNOWN_NETS - 1)
    assert login_limit.failed(_plain(nets[0])) == ["password"]
    assert login_limit.failed(_plain("192.0.2.55")) == []
    pending = _plain("192.0.2.56")
    last = _plain("192.0.2.57")
    with pytest.raises(login_limit.Locked):
        _plain("192.0.2.58")
    assert login_limit.failed(last) == []
    if complete is login_limit.failed:
        assert complete(pending) == ["password"]
    else:
        complete(pending)
        assert login_limit.failed(_plain("192.0.2.58")) == ["password"]
    with pytest.raises(login_limit.Locked):
        _plain("192.0.2.59")


@pytest.mark.parametrize("complete", [login_limit.failed, login_limit.release, login_limit.succeeded])
def test_known_share_lock_waits_for_confirmed_failures(clock, complete):
    nets = _fill_known(clock, login_limit.MAX_PASSWORD_FAILURES_KNOWN_NETS - 2)
    pending = _plain(nets[0])
    last = _plain(nets[1])
    with pytest.raises(login_limit.Locked):
        _plain(nets[2])
    assert login_limit.failed(last) == []
    if complete is login_limit.failed:
        assert complete(pending) == ["password"]
    else:
        complete(pending)
        assert login_limit.failed(_plain(nets[2])) == ["password"]
    assert login_limit.failed(_plain("192.0.2.55")) == []


@pytest.mark.parametrize(
    ("failure_ages", "pending_age", "wait"),
    [
        ((299,), None, 1),
        ((), 299, 1),
        ((login_limit.NAME_WINDOW_SECONDS - 1, 1000), None, 1),
        ((login_limit.NAME_WINDOW_SECONDS - 1, 298), None, 2),
        ((login_limit.NAME_WINDOW_SECONDS - 5, 299), None, 5),
        ((1001, 1000), None, 121),
    ],
)
def test_known_share_retry_ends_at_first_expiry(clock, failure_ages, pending_age, wait):
    ip = "192.0.2.55"
    now = clock[0] + login_limit.NAME_WINDOW_SECONDS
    for age in failure_ages:
        clock[0] = now - age
        login_limit.failed(_plain(ip))
    if pending_age is not None:
        clock[0] = now - pending_age
        _plain(ip)

    clock[0] = now - 179
    _fill_known(clock)
    clock[0] = now
    with pytest.raises(login_limit.Locked) as exc:
        _plain(ip)
    assert exc.value.retry_after == wait

    clock[0] += wait
    login_limit.succeeded(_plain(ip))


def test_known_network_expiry_cannot_shorten_total_lock(clock):
    ip = "192.0.2.55"
    now = clock[0] + login_limit.NAME_WINDOW_SECONDS - 1
    login_limit.failed(_plain(ip))
    clock[0] += 1
    login_limit.failed(_plain(ip))
    clock[0] = now - 179
    _fill_known(clock)
    for i in range(3):
        login_limit.failed(_plain(f"198.51.100.{i + 1}"))

    clock[0] = now
    with pytest.raises(login_limit.Locked) as exc:
        _plain(ip)
    assert exc.value.retry_after == 121

    clock[0] += 121
    login_limit.succeeded(_plain(ip))
