"""Drosselung fehlgeschlagener Anmeldungen in gleitenden Zeitfenstern, bewusst im Speicher und vor der teuren
Argon2-Prüfung."""

from __future__ import annotations

import hmac
import ipaddress
import math
import secrets
import threading
import time
from collections import Counter, OrderedDict, deque
from collections.abc import Iterable
from dataclasses import dataclass
from heapq import nsmallest

WINDOW_SECONDS = 5 * 60
MAX_FAILURES_PER_USER = 10
"""Fehlversuche je (IP, Benutzername) im Fenster, danach 429."""
MAX_FAILURES_PER_IP = 30
"""Fehlversuche je IP über alle Benutzernamen im Fenster, danach 429; bremst das Durchprobieren vieler Namen."""
MAX_PASSWORD_FAILURES_PER_NAME = 30
"""Passwortversuche je Benutzername im Fenster aus fremden Netzen (`is_foreign`), alle Adressen zusammen, danach 429
für fremde Netze. Aus den `LOCAL_NETWORKS` zählt und gilt sie nicht, sonst sperrte jeder mit ein paar Adressen den
Besitzer auch im Heimnetz aus."""
MAX_PASSWORD_FAILURES_KNOWN_NETS = 20
"""So viele Plätze dürfen bekannte Netze belegen: mit einem Versuch im kurzen Fenster oder wiederholten
Fehlversuchen in 24 Stunden. Der Rest bleibt als Reserve für andere Netze frei."""
MAX_TRACKED_PASSWORD_ATTEMPTS = 120_000
"""Speichergrenze für laufende und fehlgeschlagene Passwortversuche aus fremden Netzen im kurzen Fenster."""
MAX_MFA_FAILURES = 5
"""Falsche 2FA-Codes je `mfa_token`, danach ist es verbraucht; sie zählen auch je IP und Benutzername, sonst ließe
sich mit immer neuen Token weiter raten."""
MFA_ENTRY_TTL_SECONDS = 60 * 60
"""So lange wird der Zähler je `mfa_token` aufgehoben, länger als jedes Token lebt."""
_MFA_KEY = secrets.token_bytes(32)
"""Zufälliger Prozessschlüssel für MFA-Zwischentoken im Speicher."""

MAX_MFA_FAILURES_PER_ACCOUNT = 10
"""Falsche 2FA-Codes je Konto im Fenster, egal von welcher IP, danach 429; sonst ließe sich der Code mit vielen
Adressen erraten."""
ACCOUNT_WINDOW_SECONDS = 15 * 60
MAX_MFA_FAILURES_PER_ACCOUNT_DAY = 20
"""Dasselbe über 24 Stunden; bremst auch langsames, über den Tag verteiltes Raten."""
ACCOUNT_DAY_SECONDS = 24 * 60 * 60
_ACCOUNT_LIMITS = (
    (MAX_MFA_FAILURES_PER_ACCOUNT, ACCOUNT_WINDOW_SECONDS),
    (MAX_MFA_FAILURES_PER_ACCOUNT_DAY, ACCOUNT_DAY_SECONDS),
)
NAME_FREE_FAILURES = 10
"""Ab so vielen Fehlversuchen für einen Benutzernamen aus fremden Netzen in `NAME_WINDOW_SECONDS`, alle Adressen
zusammen, bremst die Bremse je Benutzername: Jeder Versuch aus einem Netz wartet dann doppelt so lange wie der vorige
aus demselben Netz."""
NAME_FIRST_WAIT_SECONDS = 2
NAME_MAX_WAIT_SECONDS = 5 * 60
"""Länger wird die Wartezeit nicht: Die Bremse sperrt kein Konto, sie macht nur das Raten langsam."""
NAME_WINDOW_SECONDS = 24 * 60 * 60
_NAME_KEEP = 2 * NAME_FREE_FAILURES
"""So viele bestätigte Fehlversuche bleiben je Namensplatz gespeichert."""
_NAME_MAX_TRIES = 16
"""Mehr Versuche je Netz muss niemand zählen, die Wartezeit ist dann längst am Maximum."""
NAME_SLOTS = 4096
"""Die Namen teilen sich so viele Plätze: Der Speicher bleibt begrenzt, und es gibt nichts zu verdrängen, was die
Bremse für einen Namen zurücksetzen würde."""
NAME_NETWORKS = 8192
"""So viele (Platz, Netz) merkt sich die Bremse; offene Prüfungen schützen nur gültige Einträge vor Verdrängung."""
_PASSWORD_HISTORY_SHARDS = 32
_PASSWORD_OVERFLOW_SLOTS = 8192
_PROCESS_KEY = secrets.token_bytes(32)
"""Zufälliger Prozessschlüssel für Benutzernamen im Speicher, keine Passwörter."""
LOCAL_NETWORKS = tuple(
    ipaddress.ip_network(net)
    for net in (
        "127.0.0.0/8", "10.0.0.0/8", "172.16.0.0/12", "192.168.0.0/16", "169.254.0.0/16",
        # Gemeinsamer Adressraum, so kommen etwa Geräte über Tailscale an.
        "100.64.0.0/10",
        "::1/128", "fc00::/7", "fe80::/10",
    )
)
"""Netze, für die die Bremse je Benutzername nicht gilt: Heimnetz, Docker, VPN."""
MAX_SETUP_FAILURES = 100
"""Falsche Einrichtungscodes im Fenster über alle Adressen zusammen, danach 429; sonst raten viele Adressen
unbegrenzt. Aussperren kann das kein Konto, vor der Einrichtung gibt es keins."""
SETUP_WINDOW_SECONDS = 60 * 60
TOTP_STEP_SECONDS = 30
"""Länge eines TOTP-Zeitschritts (Standard, wie bei pyotp)."""
RESTORE_FUTURE_SECONDS = ACCOUNT_DAY_SECONDS
"""Fehlversuche bis so weit in der Zukunft zählen beim Wiederherstellen als gerade eben, weiter voraus nicht, sonst
sperrte eine falsch gehende Uhr jedes Konto einen Tag lang."""

_SWEEP_THRESHOLD = 1024
_UNKNOWN_IP = "unbekannt"

SCOPE_USER = "user"
SCOPE_IP = "ip"
SCOPE_ACCOUNT = "account"
SCOPE_NAME = "name"
SCOPE_PASSWORD = "password"
SCOPE_SETUP = "setup"
_SETUP_KEY = "einrichtung"


def _now() -> float:
    return time.monotonic()


def _wall_now() -> float:
    return time.time()


class Locked(Exception):
    """Zu viele Fehlversuche; `retry_after` Sekunden bis zum nächsten erlaubten Versuch."""

    def __init__(self, retry_after: int) -> None:
        super().__init__(lockout_message(retry_after))
        self.retry_after = retry_after


class MfaExhausted(Exception):
    """Dieses `mfa_token` hat schon `MAX_MFA_FAILURES` falsche Codes gesehen."""


class MfaTokenUsed(Exception):
    """Mit diesem `mfa_token` hat sich schon jemand angemeldet; es gilt nur einmal."""


def lockout_message(retry_after: int) -> str:
    minutes = max(1, math.ceil(retry_after / 60))
    unit = "Minute" if minutes == 1 else "Minuten"
    return f"Zu viele Fehlversuche. Bitte in {minutes} {unit} erneut versuchen."


IPV6_BUCKET_PREFIX = 64
"""IPv6-Adressen zählen je /64, denn ein Anschluss bekommt meist ein ganzes /64 und könnte sonst mit jeder Adresse
von vorn raten."""


def is_foreign(ip: str | None) -> bool:
    """Ob die Bremse je Benutzername für `ip` gilt: eine erkennbare Adresse außerhalb der `LOCAL_NETWORKS`."""
    # Ohne erkennbare Adresse (Unix-Socket) teilen sich alle Anfragen eine Wartezeit, wie hinter einem nicht
    # eingetragenen Proxy; dort würde die Bremse den Besitzer mit ausbremsen.
    try:
        addr = ipaddress.ip_address((ip or "").split("%", 1)[0])
    except ValueError:
        return False
    if isinstance(addr, ipaddress.IPv6Address) and addr.ipv4_mapped is not None:
        addr = addr.ipv4_mapped
    return not any(addr in net for net in LOCAL_NETWORKS)


def ip_bucket(ip: str | None) -> str:
    """Wofür die Grenzen je Adresse zählen: IPv4 je Adresse, IPv6 je /64, `::ffff:192.0.2.1` als IPv4."""
    if not ip:
        return _UNKNOWN_IP
    try:
        addr = ipaddress.ip_address(ip.split("%", 1)[0])
    except ValueError:
        return ip
    if isinstance(addr, ipaddress.IPv6Address):
        if addr.ipv4_mapped is not None:
            return str(addr.ipv4_mapped)
        return str(ipaddress.IPv6Network((addr, IPV6_BUCKET_PREFIX), strict=False))
    return str(addr)


@dataclass(eq=False)
class _PasswordReservation:
    """Eindeutiger Passwortplatz, auch bei gleichem Startzeitpunkt."""

    ts: float
    known: bool
    bucket: str
    failed: bool = False
    network_forgotten: bool = False


@dataclass(eq=False)
class Attempt:
    ip: str
    """Die echte Adresse (fürs Protokoll)."""
    username: str
    ts: float
    mfa_key: str | None = None
    account: str | None = None
    bucket: str = ""
    """Wofür gezählt wird (`ip_bucket`)."""
    address_bucket: str | None = None
    braked: bool = False
    """Zählt für die Bremse je Benutzername."""
    password_login: bool = False
    """Zählt für die Passwortgrenze über alle Adressen (nur aus fremden Netzen)."""
    setup: bool = False
    """Zählt für die Grenze falscher Einrichtungscodes über alle Adressen."""
    password_reservation: _PasswordReservation | None = None

    def __post_init__(self) -> None:
        if not self.bucket:
            self.bucket = ip_bucket(self.ip)


_PasswordNetKey = tuple[str, str]


# Der Zustand gilt je Prozess (uvicorn läuft mit einem Worker) und ist nach einem Neustart weg, Ausnahme: die
# `restore_*`-Funktionen unten. Alle Funktionen sind synchron und ohne `await`; das Lock schützt zusätzlich vor Threads.
_lock = threading.Lock()
_by_user: dict[tuple[str, str], deque[float]] = {}
_by_ip: dict[str, deque[float]] = {}
_announced: set[tuple[str | int, ...]] = set()
"""Schlüssel, deren laufende Sperre schon gemeldet wurde (ein Audit-Eintrag je Sperre)."""
_mfa: dict[str, tuple[int, float]] = {}
"""Hash des `mfa_token` -> (falsche Codes, erster Versuch)."""
_by_account: dict[str, deque[float]] = {}
"""Konto -> Zeitpunkte der 2FA-Versuche (länger als `WINDOW_SECONDS` aufgehoben)."""
_by_name: dict[int, deque[float]] = {}
"""Platz des Benutzernamens (`_name_slot`) -> Zeitpunkte der bestätigten Fehlversuche (höchstens `_NAME_KEEP`)."""
_pending_by_name: dict[int, set[Attempt]] = {}
_pending_name_nets: Counter[tuple[int, str]] = Counter()
_name_attempts: OrderedDict[Attempt, int] = OrderedDict()
"""Dieselben offenen Versuche in Startreihenfolge, damit die ältesten zuerst verfallen."""
_by_password_name: dict[str, list[_PasswordReservation]] = {}
"""Normalisierter Benutzername -> offene und fehlgeschlagene Passwortversuche im kurzen Fenster."""
_password_attempts: OrderedDict[_PasswordReservation, str] = OrderedDict()
"""Dieselben Passwortversuche in Startreihenfolge, damit die ältesten zuerst verfallen."""
_password_announced: set[tuple[str, str]] = set()
_password_nets: dict[_PasswordNetKey, tuple[float, ...]] = {}
"""(Benutzername, Netz) -> ein bestätigter Fehlversuch; höchstens `NAME_NETWORKS` Einträge."""
_repeated_password_nets: dict[int, dict[_PasswordNetKey, tuple[float, ...]]] = {}
"""Zwei bestätigte Fehlversuche je (Benutzername, Netz), mit gemeinsamem Speicherlimit."""
_oldest_repeated_password_failure = math.inf
"""Untergrenze für den ersten Zeitstempel im Speicher, bis zur nächsten Bereinigung."""
_password_overflow: dict[int, tuple[_PasswordNetKey | None, float]] = {}
"""Bei voller Tageshistorie: Netzschlüssel und Ablaufzeit, bei Kollision nur die späteste Ablaufzeit."""
_by_setup: dict[str, deque[float]] = {}
"""`_SETUP_KEY` -> Zeitpunkte der Einrichtungscode-Versuche, unabhängig von der Adresse."""
_name_nets: dict[tuple[int, str], tuple[float, int]] = {}
"""(Platz, Netz) -> (letzter Versuch, Zahl der Versuche) aus diesem Netz; die Wartezeit hängt nur daran, damit Versuche
von anderswo niemanden aussperren."""
_mfa_used: dict[str, float] = {}
"""Hash des `mfa_token` -> Zeitpunkt, an dem damit eine Anmeldung gelungen ist."""
_totp_steps: dict[str, int] = {}
"""Konto -> letzter angenommener TOTP-Zeitschritt; nach einem Neustart gilt ein Code noch höchstens für sein
Zeitfenster erneut."""


def reset() -> None:
    """Vergisst alles (für Tests)."""
    global _oldest_repeated_password_failure
    with _lock:
        _by_user.clear()
        _by_ip.clear()
        _announced.clear()
        _mfa.clear()
        _by_account.clear()
        _by_name.clear()
        _pending_by_name.clear()
        _pending_name_nets.clear()
        _name_attempts.clear()
        _by_password_name.clear()
        _password_attempts.clear()
        _password_announced.clear()
        _password_nets.clear()
        _repeated_password_nets.clear()
        _oldest_repeated_password_failure = math.inf
        _password_overflow.clear()
        _by_setup.clear()
        _name_nets.clear()
        _mfa_used.clear()
        _totp_steps.clear()


def _pruned(store: dict, key, now: float, window: float = WINDOW_SECONDS) -> deque[float]:
    dq = store.get(key)
    if dq is None:
        return deque()
    cutoff = now - window
    while dq and dq[0] <= cutoff:
        dq.popleft()
    if not dq:
        del store[key]
    return dq


def _retry_after(dq: deque[float], limit: int, now: float) -> int:
    if len(dq) < limit:
        return 0
    return max(1, math.ceil(dq[len(dq) - limit] + WINDOW_SECONDS - now))


def _account_retry(dq: deque[float], now: float) -> int:
    return max(
        (_retry_after_window(dq, limit, window, now) for limit, window in _ACCOUNT_LIMITS),
        default=0,
    )


def _retry_after_window(dq: deque[float], limit: int, window: float, now: float) -> int:
    if len(dq) < limit:
        return 0
    newest_limit = dq[len(dq) - limit]
    if newest_limit <= now - window:
        return 0
    return max(1, math.ceil(newest_limit + window - now))


def _name_hash(username: str) -> bytes:
    return hmac.digest(_PROCESS_KEY, username.encode("utf-8", errors="surrogatepass"), "sha256")


def _name_slot(username: str) -> int:
    return int.from_bytes(_name_hash(username), "big") % NAME_SLOTS


def _password_history_shard(username: str) -> int:
    return int.from_bytes(_name_hash(username)[:4], "big") % min(_PASSWORD_HISTORY_SHARDS, NAME_NETWORKS)


def _password_overflow_slot(key: _PasswordNetKey) -> int:
    return hash(key) % _PASSWORD_OVERFLOW_SLOTS


def name_wait(tries: int) -> int:
    """Wartezeit nach `tries` Versuchen aus einem Netz, gerechnet ab dem letzten, solange die Bremse für den Namen gilt."""
    if tries <= 0:
        return 0
    return min(NAME_MAX_WAIT_SECONDS, NAME_FIRST_WAIT_SECONDS * 2 ** (tries - 1))


def _name_net(key: tuple[int, str], now: float) -> tuple[float, int] | None:
    net = _name_nets.get(key)
    if net is not None and now - net[0] >= NAME_WINDOW_SECONDS:
        net = None
    slot, bucket = key
    pending = [attempt.ts for attempt in _pending_by_name.get(slot, ()) if attempt.bucket == bucket]
    if not pending:
        return net
    last, count = net or (pending[0], 0)
    return max(last, max(pending)), count + len(pending)


def _name_retry(count: int, net: tuple[float, int] | None, now: float) -> int:
    if count < NAME_FREE_FAILURES or net is None:
        return 0
    left = net[0] + name_wait(net[1]) - now
    return math.ceil(left) if left > 0 else 0


def _password_net_known_until(key: _PasswordNetKey, now: float) -> float | None:
    until = now
    username, bucket = key
    for entry in reversed(_by_password_name.get(username, ())):
        if entry.bucket == bucket and not entry.network_forgotten:
            until = max(until, entry.ts + WINDOW_SECONDS)
            break
    failures = _repeated_password_nets.get(_password_history_shard(username), {}).get(key)
    if failures is not None:
        until = max(until, failures[0] + NAME_WINDOW_SECONDS)
    overflow = _password_overflow.get(_password_overflow_slot(key))
    if overflow is not None and (overflow[0] is None or overflow[0] == key):
        until = max(until, overflow[1])
    return until if until > now else None


def _prune_password_attempts(now: float) -> None:
    cutoff = now - WINDOW_SECONDS
    while _password_attempts:
        oldest = next(iter(_password_attempts))
        if oldest.ts > cutoff:
            break
        _remove_password_attempt(oldest)


def _remove_password_attempt(reservation: _PasswordReservation) -> None:
    username = _password_attempts.pop(reservation, None)
    if username is None:
        return
    attempts = _by_password_name[username]
    attempts.remove(reservation)
    if not attempts:
        del _by_password_name[username]
        _password_announced.discard((username, "all"))
        _password_announced.discard((username, "known"))


def _reclaim_repeated_password_nets(cutoff: float) -> bool:
    """Gibt abgelaufene Tagesplätze frei und behält noch gültige einzelne Fehlversuche."""
    global _oldest_repeated_password_failure
    if cutoff < _oldest_repeated_password_failure:
        return False
    _oldest_repeated_password_failure = math.inf
    reclaimed = False
    for repeated in _repeated_password_nets.values():
        for key, (first, last) in list(repeated.items()):
            if first <= cutoff:
                del repeated[key]
                reclaimed = True
                if last > cutoff:
                    _password_nets[key] = (last,)
            else:
                _oldest_repeated_password_failure = min(_oldest_repeated_password_failure, first)
    return reclaimed


def _remember_password_failure(attempt: Attempt, now: float) -> None:
    global _oldest_repeated_password_failure
    cutoff = now - NAME_WINDOW_SECONDS
    if attempt.ts <= cutoff:
        return
    key = (attempt.username, attempt.bucket)
    shard = _password_history_shard(attempt.username)
    repeated = _repeated_password_nets.get(shard, {})
    previous = repeated.pop(key, ()) or _password_nets.pop(key, ())
    if not previous:
        previous = tuple(
            entry.ts for entry in _by_password_name.get(attempt.username, ())
            if entry is not attempt.password_reservation and entry.bucket == attempt.bucket
            and entry.failed and not entry.network_forgotten
        )
    failures = tuple(sorted(ts for ts in (*previous, attempt.ts) if ts > cutoff)[-2:])
    if len(failures) == 2 and (
        sum(map(len, _repeated_password_nets.values())) < NAME_NETWORKS or _reclaim_repeated_password_nets(cutoff)
    ):
        repeated[key] = failures
        _repeated_password_nets[shard] = repeated
        _oldest_repeated_password_failure = min(_oldest_repeated_password_failure, failures[0])
    else:
        if len(failures) == 2:
            # Bei einer Kollision gilt der ganze Platz als bekannt, bis beide Einträge abgelaufen sind.
            slot = _password_overflow_slot(key)
            old_key, old_until = _password_overflow.get(slot, (key, now))
            stored_key = key if old_until <= now or old_key == key else None
            _password_overflow[slot] = (stored_key, max(old_until, failures[0] + NAME_WINDOW_SECONDS))
        _password_nets[key] = failures[-1:]
    excess = len(_password_nets) - NAME_NETWORKS
    if excess > 0:
        for oldest in nsmallest(excess, _password_nets, key=_password_nets.__getitem__):
            del _password_nets[oldest]


def _remove_name_attempt(attempt: Attempt) -> None:
    slot = _name_attempts.pop(attempt, None)
    if slot is not None:
        pending = _pending_by_name[slot]
        pending.remove(attempt)
        if not pending:
            del _pending_by_name[slot]
        key = (slot, attempt.bucket)
        _pending_name_nets[key] -= 1
        if not _pending_name_nets[key]:
            del _pending_name_nets[key]


def _prune_name_attempts(now: float) -> None:
    while _name_attempts:
        oldest = next(iter(_name_attempts))
        if oldest.ts > now - WINDOW_SECONDS:
            break
        _remove_name_attempt(oldest)


def _sweep(now: float) -> None:
    for store in (_by_user, _by_ip):
        for key in list(store):
            _pruned(store, key, now)
    for key in list(_by_account):
        _pruned(_by_account, key, now, ACCOUNT_DAY_SECONDS)
    for key in list(_by_setup):
        _pruned(_by_setup, key, now, SETUP_WINDOW_SECONDS)
    for key, (_count, first) in list(_mfa.items()):
        if now - first > MFA_ENTRY_TTL_SECONDS:
            del _mfa[key]
    for key, used_at in list(_mfa_used.items()):
        if now - used_at > MFA_ENTRY_TTL_SECONDS:
            del _mfa_used[key]
    wall_step = int(time.time() // TOTP_STEP_SECONDS)
    for key, step in list(_totp_steps.items()):
        if step < wall_step - 10:
            del _totp_steps[key]
    _announced.intersection_update(
        {(SCOPE_USER, *k) for k in _by_user}
        | {(SCOPE_IP, k) for k in _by_ip}
        | {(SCOPE_ACCOUNT, k) for k in _by_account}
        | {(SCOPE_NAME, k) for k in _by_name}
        | {(SCOPE_SETUP, k) for k in _by_setup}
    )


def _mfa_key(mfa_token: str) -> str:
    return hmac.digest(_MFA_KEY, mfa_token.encode("utf-8", errors="surrogatepass"), "sha256").hex()


def begin(
    ip: str | None,
    username: str,
    *,
    mfa_token: str | None = None,
    account: str | None = None,
    brake_name: bool = False,
    password_login: bool = False,
    address: str | None = None,
    setup: bool = False,
) -> Attempt:
    """Vor der Passwort-/Code-Prüfung aufrufen: wirft `MfaTokenUsed`, `MfaExhausted` oder `Locked`, sonst zählt der
    Versuch sofort. `brake_name` nur bei der Anmeldung aus einem fremden Netz; `password_login` wirkt nur dort."""
    # `ip` ist `request.client.host`. Hinter einem Reverse-Proxy ist das die echte Adresse nur, wenn der Proxy unter
    # `system.trusted_proxies` steht (`api/proxy_headers.py`); sonst teilen sich alle Anfragen die Grenze je IP.
    ip = ip or _UNKNOWN_IP
    bucket = ip_bucket(ip)
    address_bucket = ip_bucket(address) if address is not None else None
    user_key = (bucket, username)
    # Die Grenze über alle Adressen gilt wie die Bremse je Name nur für fremde Netze: Raten aus dem Internet darf das
    # Konto nicht für das Heimnetz oder VPN sperren. Dort bleiben die Grenzen je Adresse.
    foreign = (brake_name or password_login) and is_foreign(ip)
    brake_name = brake_name and foreign
    password_login = password_login and foreign
    with _lock:
        now = _now()
        mfa_key = None
        if mfa_token is not None:
            mfa_key = _mfa_key(mfa_token)
            if mfa_key in _mfa_used:
                raise MfaTokenUsed()
            if _mfa.get(mfa_key, (0, now))[0] >= MAX_MFA_FAILURES:
                raise MfaExhausted()

        user_dq = _pruned(_by_user, user_key, now)
        ip_dq = _pruned(_by_ip, bucket, now)
        wait_user = _retry_after(user_dq, MAX_FAILURES_PER_USER, now)
        wait_ip = _retry_after(ip_dq, MAX_FAILURES_PER_IP, now)
        if address_bucket is not None and address_bucket != bucket:
            wait_address = _retry_after(_pruned(_by_ip, address_bucket, now), MAX_FAILURES_PER_IP, now)
            if not wait_address:
                _announced.discard((SCOPE_IP, address_bucket))
            wait_ip = max(wait_ip, wait_address)
        wait_account = 0
        if account is not None:
            account_dq = _pruned(_by_account, account, now, ACCOUNT_DAY_SECONDS)
            wait_account = _account_retry(account_dq, now)
            if not wait_account:
                _announced.discard((SCOPE_ACCOUNT, account))
        wait_name = 0
        wait_password = 0
        slot = _name_slot(username) if brake_name else 0
        password_key = (username, bucket) if password_login else None
        known_until = None
        if password_key is not None:
            _prune_password_attempts(now)
            attempts = _by_password_name.get(username, ())
            wait_password = _retry_after(deque(entry.ts for entry in attempts), MAX_PASSWORD_FAILURES_PER_NAME, now)
            wait_known = _retry_after(
                deque(entry.ts for entry in attempts if entry.known), MAX_PASSWORD_FAILURES_KNOWN_NETS, now
            )
            known_until = _password_net_known_until(password_key, now)
            if not wait_password:
                _password_announced.discard((username, "all"))
            if not wait_known:
                _password_announced.discard((username, "known"))
            if known_until is not None:
                wait_password = max(wait_password, min(wait_known, math.ceil(known_until - now)))
            # Bei voller Tabelle würden verdrängte Versuche die Passwortgrenzen einzelner Namen zurücksetzen.
            if len(_password_attempts) >= MAX_TRACKED_PASSWORD_ATTEMPTS:
                oldest = next(iter(_password_attempts))
                wait_password = max(wait_password, math.ceil(oldest.ts + WINDOW_SECONDS - now))
        wait_setup = 0
        if setup:
            setup_dq = _pruned(_by_setup, _SETUP_KEY, now, SETUP_WINDOW_SECONDS)
            wait_setup = _retry_after_window(setup_dq, MAX_SETUP_FAILURES, SETUP_WINDOW_SECONDS, now)
            if not wait_setup:
                _announced.discard((SCOPE_SETUP, _SETUP_KEY))
        if brake_name:
            _prune_name_attempts(now)
            name_dq = _pruned(_by_name, slot, now, NAME_WINDOW_SECONDS)
            net = _name_net((slot, bucket), now)
            name_count = len(name_dq) + len(_pending_by_name.get(slot, ()))
            wait_name = _name_retry(name_count, net, now)
            if len(_name_attempts) >= MAX_TRACKED_PASSWORD_ATTEMPTS:
                oldest = next(iter(_name_attempts))
                wait_name = max(wait_name, math.ceil(oldest.ts + WINDOW_SECONDS - now))
            if len(name_dq) < NAME_FREE_FAILURES:
                _announced.discard((SCOPE_NAME, slot))
        if not wait_user:
            _announced.discard((SCOPE_USER, *user_key))
        if not wait_ip:
            _announced.discard((SCOPE_IP, bucket))
        if wait_user or wait_ip or wait_account or wait_name or wait_password or wait_setup:
            raise Locked(max(wait_user, wait_ip, wait_account, wait_name, wait_password, wait_setup))

        # Schon beim Start zählen, nicht erst beim Scheitern: Sonst kämen viele gleichzeitige Anfragen alle an der
        # Prüfung vorbei, bevor der erste Fehlschlag eingetragen ist.
        _by_user.setdefault(user_key, deque()).append(now)
        _by_ip.setdefault(bucket, deque()).append(now)
        if address_bucket is not None and address_bucket != bucket:
            _by_ip.setdefault(address_bucket, deque()).append(now)
        password_reservation = None
        if password_key is not None:
            password_reservation = _PasswordReservation(ts=now, known=known_until is not None, bucket=bucket)
            _by_password_name.setdefault(username, []).append(password_reservation)
            _password_attempts[password_reservation] = username
        if account is not None:
            _by_account.setdefault(account, deque()).append(now)
        if setup:
            _by_setup.setdefault(_SETUP_KEY, deque()).append(now)
        if mfa_key is not None:
            _mfa.setdefault(mfa_key, (0, now))
        # `_by_name` ist durch `NAME_SLOTS` begrenzt und wird nur beim Zugriff aufgeräumt, sonst liefe das Aufräumen bei
        # vielen belegten Plätzen bei jedem Versuch, ohne etwas freizugeben.
        if len(_by_user) + len(_by_ip) + len(_mfa) + len(_by_account) + len(_mfa_used) > _SWEEP_THRESHOLD:
            _sweep(now)
        attempt = Attempt(
            ip=ip,
            username=username,
            ts=now,
            mfa_key=mfa_key,
            account=account,
            bucket=bucket,
            address_bucket=address_bucket,
            braked=brake_name,
            password_login=password_login,
            setup=setup,
            password_reservation=password_reservation,
        )
        if brake_name:
            _pending_by_name.setdefault(slot, set()).add(attempt)
            _pending_name_nets[slot, bucket] += 1
            _name_attempts[attempt] = slot
        return attempt


def failed(attempt: Attempt) -> list[str]:
    """Der (schon gezählte) Versuch war falsch; gibt die Bereiche zurück, deren Sperre genau jetzt beginnt (für den
    Audit-Eintrag)."""
    started: list[str] = []
    with _lock:
        now = _now()
        if attempt.mfa_key is not None:
            count, first = _mfa.get(attempt.mfa_key, (0, now))
            _mfa[attempt.mfa_key] = (count + 1, first)
        checks = (
            (SCOPE_USER, _by_user, (attempt.bucket, attempt.username), MAX_FAILURES_PER_USER),
            (SCOPE_IP, _by_ip, attempt.bucket, MAX_FAILURES_PER_IP),
        )
        if attempt.address_bucket is not None and attempt.address_bucket != attempt.bucket:
            checks += ((SCOPE_IP, _by_ip, attempt.address_bucket, MAX_FAILURES_PER_IP),)
        for scope, store, key, limit in checks:
            marker = (scope, *key) if isinstance(key, tuple) else (scope, key)
            if len(_pruned(store, key, now)) >= limit and marker not in _announced:
                _announced.add(marker)
                if scope not in started:  # Konto- und Adressgrenze sind beide „ip“: im Audit nur einmal nennen
                    started.append(scope)
        if attempt.account is not None:
            marker = (SCOPE_ACCOUNT, attempt.account)
            dq = _pruned(_by_account, attempt.account, now, ACCOUNT_DAY_SECONDS)
            if _account_retry(dq, now) and marker not in _announced:
                _announced.add(marker)
                started.append(SCOPE_ACCOUNT)
        if attempt.braked:
            _prune_name_attempts(now)
            _remove_name_attempt(attempt)
            slot = _name_slot(attempt.username)
            marker = (SCOPE_NAME, slot)
            dq = _pruned(_by_name, slot, now, NAME_WINDOW_SECONDS)
            cutoff = now - NAME_WINDOW_SECONDS
            if attempt.ts > cutoff:
                _by_name[slot] = dq = deque(sorted((*dq, attempt.ts))[-_NAME_KEEP:], maxlen=_NAME_KEEP)
                key = (slot, attempt.bucket)
                last, count = _name_nets.pop(key, (attempt.ts, 0))
                if last <= cutoff:
                    last, count = attempt.ts, 0
                _name_nets[key] = (max(last, attempt.ts), min(_NAME_MAX_TRIES, count + 1))
                if len(_name_nets) > NAME_NETWORKS:
                    evicted = next((net for net, (last, _) in _name_nets.items() if last <= cutoff), None)
                    if evicted is None:
                        evicted = next((net for net in _name_nets if net not in _pending_name_nets), key)
                    del _name_nets[evicted]
            if len(dq) >= NAME_FREE_FAILURES and marker not in _announced:
                _announced.add(marker)
                started.append(SCOPE_NAME)
        if attempt.setup:
            marker = (SCOPE_SETUP, _SETUP_KEY)
            dq = _pruned(_by_setup, _SETUP_KEY, now, SETUP_WINDOW_SECONDS)
            if len(dq) >= MAX_SETUP_FAILURES and marker not in _announced:
                _announced.add(marker)
                started.append(SCOPE_SETUP)
        reservation = attempt.password_reservation
        if reservation is not None:
            _prune_password_attempts(now)
            _remember_password_failure(attempt, now)
            reservation.failed = True
            confirmed = [entry for entry in _by_password_name.get(attempt.username, ()) if entry.failed]
            for kind, count, limit in (
                ("all", len(confirmed), MAX_PASSWORD_FAILURES_PER_NAME),
                ("known", sum(entry.known for entry in confirmed), MAX_PASSWORD_FAILURES_KNOWN_NETS),
            ):
                password_marker = (attempt.username, kind)
                if count >= limit and password_marker not in _password_announced:
                    _password_announced.add(password_marker)
                    if SCOPE_PASSWORD not in started:
                        started.append(SCOPE_PASSWORD)
    return started


def mfa_exhausted(attempt: Attempt) -> bool:
    with _lock:
        if attempt.mfa_key is None:
            return False
        return _mfa.get(attempt.mfa_key, (0, 0.0))[0] >= MAX_MFA_FAILURES


def _discard[T](dq: deque[T] | None, entry: T) -> None:
    if dq is None:
        return
    try:
        dq.remove(entry)
    except ValueError:
        pass


def release(attempt: Attempt) -> None:
    """Der Versuch zählt nicht (Passwort richtig, zweiter Faktor folgt), bisherige Fehlversuche bleiben aber stehen."""
    with _lock:
        _discard(_by_user.get((attempt.bucket, attempt.username)), attempt.ts)
        _discard(_by_ip.get(attempt.bucket), attempt.ts)
        if attempt.address_bucket is not None and attempt.address_bucket != attempt.bucket:
            _discard(_by_ip.get(attempt.address_bucket), attempt.ts)
        if attempt.account is not None:
            _discard(_by_account.get(attempt.account), attempt.ts)
        if attempt.setup:
            _discard(_by_setup.get(_SETUP_KEY), attempt.ts)
        if attempt.password_reservation is not None:
            _remove_password_attempt(attempt.password_reservation)
        if attempt.braked:
            _remove_name_attempt(attempt)


def succeeded(attempt: Attempt, *, password_bucket: str | None = None) -> None:
    """Schließt die Anmeldung ab und leert die Netz-Historie für das Netz des Passwortschritts."""
    if password_bucket is None:
        password_bucket = attempt.bucket
    with _lock:
        _by_user.pop((attempt.bucket, attempt.username), None)
        _announced.discard((SCOPE_USER, attempt.bucket, attempt.username))
        _discard(_by_ip.get(attempt.bucket), attempt.ts)
        if attempt.address_bucket is not None and attempt.address_bucket != attempt.bucket:
            _discard(_by_ip.get(attempt.address_bucket), attempt.ts)
        if attempt.account is not None:
            _discard(_by_account.get(attempt.account), attempt.ts)
        if attempt.setup:
            _discard(_by_setup.get(_SETUP_KEY), attempt.ts)
        slot = _name_slot(attempt.username)
        if attempt.password_reservation is not None:
            _remove_password_attempt(attempt.password_reservation)
        if attempt.braked:
            _remove_name_attempt(attempt)
        _name_nets.pop((slot, password_bucket), None)
        password_key = (attempt.username, password_bucket)
        _password_nets.pop(password_key, None)
        _repeated_password_nets.get(_password_history_shard(attempt.username), {}).pop(password_key, None)
        overflow_slot = _password_overflow_slot(password_key)
        overflow = _password_overflow.get(overflow_slot)
        if overflow is not None and overflow[0] == password_key:
            del _password_overflow[overflow_slot]
        for entry in _by_password_name.get(attempt.username, ()):
            if entry.bucket == password_bucket and entry.failed:
                entry.network_forgotten = True
        if attempt.mfa_key is not None:
            _mfa.pop(attempt.mfa_key, None)


def claim_success(attempt: Attempt, *, totp_step: int | None = None) -> bool:
    """Der zweite Faktor stimmt (vor dem Ausgeben der Anmeldung aufrufen); `False`, wenn der Code oder das
    `mfa_token` schon benutzt ist."""
    # Prüfen und Eintragen in einem Zug, damit zwei gleichzeitige Anfragen nicht beide durchkommen.
    with _lock:
        if attempt.mfa_key is not None and attempt.mfa_key in _mfa_used:
            return False
        if totp_step is not None and attempt.account is not None:
            if totp_step <= _totp_steps.get(attempt.account, -1):
                return False
            _totp_steps[attempt.account] = totp_step
        if attempt.mfa_key is not None:
            _mfa_used[attempt.mfa_key] = _now()
        return True


def remember_totp_step(account: str, step: int) -> None:
    """Ein Authenticator-Code wurde außerhalb von `claim_success` angenommen (Einrichtung), sein Zeitschritt gilt
    danach als benutzt."""
    with _lock:
        if step > _totp_steps.get(account, -1):
            _totp_steps[account] = step


def _restored(wall_times: Iterable[float], *, window: float, limit: int, now: float, now_wall: float) -> list[float]:
    ages = sorted(
        max(0.0, now_wall - ts)
        for ts in wall_times
        if now_wall - ts < window and ts - now_wall <= RESTORE_FUTURE_SECONDS
    )[:limit]
    return sorted(now - age for age in ages)


def _merge(store: dict, key, times: list[float]) -> None:
    if times:
        store[key] = deque(sorted([*store.get(key, ()), *times]))


def restore_account_failures(account: str, wall_times: Iterable[float], *, now_wall: float | None = None) -> int:
    """Trägt falsche 2FA-Codes aus dem Protokoll für die Grenze je Konto wieder ein, nur einmal beim Start aufrufen
    (sonst zählen sie doppelt)."""
    # Sonst finge die Grenze je Konto nach jedem Neustart von vorn an, und wer Sitzung und Passwort hat, könnte im
    # Wechsel raten und neu starten.
    with _lock:
        restored = _restored(
            wall_times,
            window=ACCOUNT_DAY_SECONDS,
            limit=MAX_MFA_FAILURES_PER_ACCOUNT_DAY,
            now=_now(),
            now_wall=_wall_now() if now_wall is None else now_wall,
        )
        _merge(_by_account, account, restored)
        return len(restored)


def restore_failures(ip: str, username: str, wall_times: Iterable[float], *, now_wall: float | None = None) -> int:
    """Wie `restore_account_failures`, für den Zähler je (`ip`, `username`) bei Zählern mit Pseudo-Namen
    (`RECOVERY_ATTEMPT_KEY`)."""
    with _lock:
        restored = _restored(
            wall_times,
            window=WINDOW_SECONDS,
            limit=MAX_FAILURES_PER_USER,
            now=_now(),
            now_wall=_wall_now() if now_wall is None else now_wall,
        )
        _merge(_by_user, (ip_bucket(ip), username), restored)
        return len(restored)
