"""HTTP-Helfer des Pi-hole-Clients, nur über `ctx.http` (nie ein eigener `httpx`-Client). Netzwerkfehler werden zu
festen deutschen Meldungen, Passwörter, Sitzungen und Tokens stehen nie darin. Bis auf diesen Kopf gleich mit
`transport.py` im Modul „Nginx Proxy Manager“ (ein Test hält beide gleich)."""

from __future__ import annotations

import socket
import ssl
from typing import Any, Protocol

import httpx
from nodvard_sdk.errors import NodvardError, TargetAddressBlocked

DEFAULT_TIMEOUT_S = 10.0


class HttpLike(Protocol):
    async def request(self, method: str, url: str, *, insecure_tls: bool = False, **kwargs: Any) -> Any: ...


class ServiceError(Exception):
    """Basis beider Clients; `state` ist der Maschinenwert für Seite und Kacheln (`unreachable`, `auth_failed`,
    `unsupported` oder `error`)."""

    state = "unreachable"


def _short(text: str, limit: int = 160) -> str:
    text = " ".join(text.split())
    return text if len(text) <= limit else text[: limit - 1] + "…"


# Die Schritte, in denen httpx eine Weiterleitung zusammenbaut (siehe `came_from_redirect`).
_REDIRECT_STEPS = frozenset(
    {"_build_redirect_request", "_redirect_url", "_redirect_method", "_redirect_headers", "_redirect_stream"}
)


def came_from_redirect(exc: BaseException) -> bool:
    """Ob `exc` beim Zusammenbauen einer Weiterleitung entstand.

    httpx baut sie auch ohne ihr zu folgen und scheitert an einem kaputten `Location`-Header (etwa ungültigem Punycode)."""
    # Erkannt an der Stelle im Traceback, ersatzweise am Wort "location". Beides wählt nur zwischen festen Sätzen:
    # der Text der Ausnahme selbst kommt nie in eine Meldung.
    tb = exc.__traceback__
    while tb is not None:
        if tb.tb_frame.f_code.co_name in _REDIRECT_STEPS:
            return True
        tb = tb.tb_next
    return "location" in str(exc).lower()


def own_url_ok(url: str) -> bool:
    try:
        _ = httpx.URL(url).host  # `.host` entschlüsselt Punycode und scheitert an einem kaputten Namen
    except (httpx.InvalidURL, ValueError):
        return False
    return True


def _protocol_text(exc: BaseException, service: str) -> str:
    if came_from_redirect(exc):
        return redirect_text(service)
    if isinstance(exc, httpx.LocalProtocolError):
        return f"Die Anfrage an {service} ließ sich nicht senden. Prüfe die Einstellungen."
    return (
        f"{service} hat die Verbindung abgebrochen oder eine fehlerhafte Antwort geschickt. "
        "Prüfe die Adresse in den Einstellungen (http:// oder https://, Port)."
    )


def unusable_exchange_text(exc: BaseException, url: str, service: str) -> str:
    """Fester Satz für `httpx.ProtocolError`, `httpx.InvalidURL` und `ValueError`, nie deren Text.

    h11 zitiert kaputte Antwortzeilen und den kaputten Header samt Wert, ungültiger Punycode Teile des fremden Namens."""
    if isinstance(exc, httpx.ProtocolError):
        return _protocol_text(exc, service)
    if not own_url_ok(url):
        return f"{service}: Die eingetragene Adresse ist ungültig. Bitte in den Einstellungen prüfen."
    if came_from_redirect(exc):
        return redirect_text(service)
    return f"Die Anfrage an {service} ließ sich nicht senden. Prüfe die Einstellungen."


_DNS_MARKERS = (
    "name or service not known", "getaddrinfo", "name resolution", "nodename nor servname", "no address associated"
)
_CERT_MARKERS = ("certificate_verify_failed", "certificate verify failed")
_BROKEN_OFF = (httpx.ReadError, httpx.WriteError, ConnectionResetError, ConnectionAbortedError, BrokenPipeError)


def _chain(exc: BaseException) -> list[BaseException]:
    out: list[BaseException] = []
    seen: set[int] = set()
    current: BaseException | None = exc
    while current is not None and id(current) not in seen and len(out) < 6:
        seen.add(id(current))
        out.append(current)
        current = current.__cause__ or current.__context__
    return out


def describe_transport_error(exc: BaseException, service: str) -> str:
    """Fester Satz zu einem Verbindungsfehler; der Text der Ausnahme wählt nur zwischen den Sätzen."""
    if isinstance(exc, (httpx.ProtocolError, httpx.DecodingError)):
        return _protocol_text(exc, service)
    if isinstance(exc, httpx.UnsupportedProtocol):
        return (
            f"{service}: Die eingetragene Adresse ist ungültig, sie muss mit http:// oder https:// beginnen. "
            "Bitte in den Einstellungen prüfen."
        )
    chain = _chain(exc)
    texts = [str(link).lower() for link in chain]
    if any(marker in text for text in texts for marker in _CERT_MARKERS):
        return (
            f"{service}: Das Zertifikat wurde nicht akzeptiert. Bei einem selbstsignierten Zertifikat in den "
            "Einstellungen „Selbstsigniertes Zertifikat erlauben“ einschalten."
        )
    if any(isinstance(link, ssl.SSLError) for link in chain) or any("[ssl" in text for text in texts):
        # Meist spricht der Port nur http und die Adresse sagt https (oder umgekehrt); der Satz nennt genau das.
        return _protocol_text(exc, service)
    if any(isinstance(link, (httpx.TimeoutException, TimeoutError)) for link in chain):
        return f"{service} antwortet nicht (Zeitüberschreitung). Prüfe Adresse und Port."
    if any(isinstance(link, socket.gaierror) for link in chain) or any(
        marker in text for text in texts for marker in _DNS_MARKERS
    ):
        return (
            f"Die Adresse von {service} ließ sich nicht auflösen (Namensauflösung fehlgeschlagen). "
            "Prüfe die Schreibweise der Adresse und das Netzwerk."
        )
    if any(isinstance(link, _BROKEN_OFF) for link in chain):
        # Die Gegenstelle hat aufgelegt, oft weil http:// auf einen https-Port geht (oder umgekehrt).
        return _protocol_text(exc, service)
    if any(isinstance(link, (httpx.NetworkError, OSError)) for link in chain):
        return (
            f"{service} ist nicht erreichbar (Verbindung abgelehnt oder kein Weg dorthin). "
            f"Läuft {service}, und stimmen Adresse und Port?"
        )
    return f"Die Verbindung zu {service} ist fehlgeschlagen ({type(exc).__name__})."


async def send(
    http: HttpLike,
    method: str,
    url: str,
    *,
    service: str,
    error_cls: type[ServiceError],
    insecure_tls: bool = False,
    timeout_s: float = DEFAULT_TIMEOUT_S,
    **kwargs: Any,
) -> Any:
    problem: str
    try:
        # `ctx.http` prüft das Ziel (`net.outbound`) und erlaubt die TLS-Ausnahme nur mit `net.outbound.insecure_tls`.
        return await http.request(method, url, insecure_tls=insecure_tls, timeout=timeout_s, **kwargs)
    except NodvardError as exc:
        if isinstance(exc, TargetAddressBlocked):
            # Gesperrte Zieladresse: Der Satz des Kerns nennt den Rat und höchstens den Rechnernamen.
            raise error_cls(f"{service}: {_short(str(exc))}") from exc
        # z. B. PermissionDenied von ctx.http (Ziel oder TLS-Ausnahme nicht erlaubt).
        raise error_cls(f"{service}: Verbindung vom Dashboard nicht erlaubt ({_short(str(exc))}).") from exc
    except (httpx.ProtocolError, httpx.InvalidURL, ValueError) as exc:
        # Kaputte Antwort, unbrauchbare Weiterleitung oder unbrauchbare eigene Adresse. `InvalidURL`
        # und die Punycode-Fehler (`ValueError`) wirft httpx außerhalb von `HTTPError`.
        problem = unusable_exchange_text(exc, url, service)
    except (httpx.HTTPError, OSError) as exc:
        raise error_cls(describe_transport_error(exc, service)) from exc
    # Außerhalb des `except`-Blocks: sonst hinge die Ausnahme von httpx (mit Teilen der fremden
    # Antwort im Text) als `__context__` an der Meldung, und wer die Ursachenkette abschreibt, trüge sie mit.
    raise error_cls(problem)


def json_body(response: Any) -> Any:
    try:
        return response.json()
    except (ValueError, RecursionError):
        # Kaputter oder absichtlich tief verschachtelter Körper: wie "kein JSON" behandeln.
        return None


def error_message(response: Any) -> str | None:
    """`{"error": {"message": "..."}}`: so melden Pi-hole v6 und Nginx Proxy Manager Fehler."""
    body = json_body(response)
    if isinstance(body, dict):
        err = body.get("error")
        if isinstance(err, dict) and err.get("message"):
            return _short(str(err["message"]), 200)
        if isinstance(err, str) and err:
            return _short(err, 200)
    return None


def redirect_text(service: str, status_code: int | None = None) -> str:
    """Fester Satz für jede Weiterleitung. Der `Location`-Header steht nirgends im Text, auch nicht als
    Adressvorschlag: ein Angreifer könnte sonst eine Adresse wählen, die der Nutzer in die Einstellungen übernimmt."""
    code = f" (HTTP {status_code})" if status_code else ""
    return (
        f"{service} leitet auf eine andere Adresse um{code}. "
        "Solchen Umleitungen folgt Nodvard Deck aus Sicherheitsgründen nicht. "
        "Meist ist http:// statt https:// eingetragen (oder umgekehrt), oder ein Proxy davor leitet um. "
        "Trage in den Einstellungen die endgültige Adresse ein."
    )


def redirect_message(response: Any, service: str) -> str | None:
    """Satz für eine 3xx-Antwort, sonst `None`. Eine Weiterleitung ist nie ein Erfolg: `ctx.http` folgt ihr
    bewusst nicht, sonst ginge das Passwort an ein Ziel, das niemand eingetragen hat."""
    if not 300 <= response.status_code < 400:
        return None
    return redirect_text(service, response.status_code)


def raise_if_redirect(response: Any, service: str, error_cls: type[ServiceError]) -> None:
    message = redirect_message(response, service)
    if message:
        raise error_cls(message)


def as_int(value: Any) -> int | None:
    if isinstance(value, bool) or value is None:
        return None
    if isinstance(value, int):
        return value
    if isinstance(value, float):
        return int(value)
    if isinstance(value, str) and value.strip().lstrip("-").isdigit():
        return int(value.strip())
    return None


def as_bool(value: Any) -> bool:
    """Ältere NPM-Versionen liefern 0/1 statt true/false."""
    if isinstance(value, str):
        return value.strip().lower() in ("1", "true", "yes", "on")
    return bool(value)
