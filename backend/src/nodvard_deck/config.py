"""Konfiguration aus Umgebung und `.env`: Die Variablen heißen `NODVARD_DECK_<FELD>`; die alten `LATTICE_<FELD>` werden nur
noch erkannt und gemeldet, nicht mehr gelesen."""

from __future__ import annotations

import contextlib
import functools
import json
import logging
import os
import zoneinfo
from pathlib import Path
from typing import Any

from pydantic import PrivateAttr, field_validator, model_validator
from pydantic_settings import (
    BaseSettings,
    DotEnvSettingsSource,
    EnvSettingsSource,
    PydanticBaseSettingsSource,
    SettingsConfigDict,
)

from . import image_info

_log = logging.getLogger("nodvard_deck.config")

ENV_PREFIX = "NODVARD_DECK_"
"""Präfix der Umgebungsvariablen (technischer Name des Dashboards: nodvard_deck)."""

LEGACY_ENV_PREFIX = "LATTICE_"
"""Alter Name, wird nicht mehr gelesen. Steht er noch da, gibt es einen Hinweis im Protokoll und für den Inhaber in der
Übersicht; bei Feldern aus `LEGACY_ENV_BLOCKING` startet Deck nicht."""

LEGACY_SESSION_PROTECTION = frozenset({"trusted_proxies", "cookie_secure"})

LEGACY_ENV_BLOCKING = frozenset({
    "data_dir", "database_url", "ext_data_dir", "master_key_path", "vault_keyring_path", "jwt_secret", "jwt_secret_path",
}) | LEGACY_SESSION_PROTECTION
"""Felder, bei denen ein übergangener alter Name Daten oder den Sitzungsschutz verändert. Steht nur der wirksame alte
Name da, startet Deck nicht."""

_warned_legacy: set[str] = set()
"""Alte Namen, über die schon gewarnt wurde (einmal je Prozess und Name)."""

_shadowed_legacy: set[str] = set()
"""Alte Namen, die durch einen wirksamen neuen Namen übersteuert werden; sie können einfach weg."""


def legacy_env_names() -> list[str]:
    """Die alten Namen (`LATTICE_<FELD>`), die dieser Prozess gesehen hat, sortiert; nur Namen, nie Werte."""
    return sorted(_warned_legacy)


def legacy_env_shadowed() -> set[str]:
    """Die alten Namen aus `legacy_env_names()`, neben denen schon der neue Name steht."""
    return _shadowed_legacy & _warned_legacy


def legacy_env_blocking() -> list[str]:
    """Noch wirksame alte Namen mit Datenbezug, sortiert; ist die Liste nicht leer, startet Deck nicht."""
    return [
        name for name in legacy_env_names()
        if name not in _shadowed_legacy and name.removeprefix(LEGACY_ENV_PREFIX).lower() in LEGACY_ENV_BLOCKING
    ]


def legacy_env_refusal(names: list[str]) -> str:
    """Deutscher Satz für Protokoll und Notseite: welche Zeilen umzubenennen sind (nur Namen, nie Werte)."""
    pairs = ", ".join(f"{name} in {ENV_PREFIX}{name.removeprefix(LEGACY_ENV_PREFIX)}" for name in names)
    return (
        "Nodvard Deck startet nicht, weil noch alte Einstellungsnamen gesetzt sind, die diese Version nicht mehr liest. "
        "Ohne sie könnten Daten, Schlüssel, Anmeldungen oder der Sitzungsschutz unbemerkt verändert werden. "
        f"Bitte in der Compose-Datei oder der .env umbenennen: {pairs}. Steht der neue Name schon da, gilt nur sein "
        "Wert: Trage dort den richtigen ein und lösche den alten. Danach neu starten."
    )


LOCAL_TIMEZONE = "Europe/Berlin"
"""Rückfall für die Ortszeit, wenn weder Einstellung noch Umgebung eine nennen. Die eingestellte Zone
(`core.timezone.get_timezone`) gilt für alles, was der Nutzer als Uhrzeit einstellt (Jobs, Wartungsfenster), damit "03:00"
im Zeitplan-Wähler überall dieselbe Uhrzeit meint. Auch die Spaltenvorgabe von `Job.timezone` (Bestands-Jobs tragen sie)."""


@functools.lru_cache(maxsize=1)
def known_timezones() -> frozenset[str]:
    """Alle Zonennamen, die `zoneinfo` kennt (Systemdaten oder das Paket `tzdata`)."""
    return frozenset(zoneinfo.available_timezones())


def _clean_zone(raw: str | None) -> str | None:
    """Gültiger Zonenname oder `None`; `TZ` darf mit ":" beginnen (POSIX-Schreibweise)."""
    if not raw:
        return None
    name = raw.strip().removeprefix(":")
    return name if name in known_timezones() else None


class _LegacyNameCollector:
    """Sammelt die Namen (nie Werte) alter Variablen aus Umgebung und `.env`."""

    def __init__(self) -> None:
        self.names: list[str] = []

    def add(self, names: list[str]) -> None:
        self.names.extend(n for n in names if n not in self.names)


class _LegacyEnvSource(EnvSettingsSource):
    """Merkt sich, welche `LATTICE_*` in der Prozess-Umgebung stehen, und liefert keine Werte."""

    def __init__(self, settings_cls: type[BaseSettings], collector: _LegacyNameCollector) -> None:
        super().__init__(settings_cls, env_prefix=LEGACY_ENV_PREFIX)
        self._collector = collector

    def __call__(self) -> dict[str, Any]:
        self._collector.add(_present_names(self))
        return {}


class _LegacyDotEnvSource(DotEnvSettingsSource):
    """Wie `_LegacyEnvSource`, aber aus der `.env`-Datei."""

    def __init__(
        self,
        settings_cls: type[BaseSettings],
        collector: _LegacyNameCollector,
        like: DotEnvSettingsSource,
    ) -> None:
        # Dieselbe Datei wie die Neu-Quelle (auch wenn sie per `Settings(_env_file=...)` kommt).
        super().__init__(
            settings_cls,
            env_file=like.env_file,
            env_file_encoding=like.env_file_encoding,
            env_prefix=LEGACY_ENV_PREFIX,
        )
        self._collector = collector

    def __call__(self) -> dict[str, Any]:
        self._collector.add(_present_names(self))
        return {}


def _present_names(source: EnvSettingsSource) -> list[str]:
    """Namen (in der Schreibweise `LATTICE_<FELD>`) der Felder, die in der Quelle stehen."""
    return [
        f"{LEGACY_ENV_PREFIX}{field}".upper()
        for field in Settings.model_fields
        if f"{LEGACY_ENV_PREFIX}{field}".lower() in source.env_vars
    ]


_EMPTY_MEANS_UNSET = ("build", "image", "ssh_confirm_new_host_keys", "trusted_proxies")
"""Felder, bei denen eine leere Variable als nicht gesetzt gilt: Dann greift die nächste Quelle und danach die Datei im
Image (`image_info`). Bei `ssh_confirm_new_host_keys` und `trusted_proxies` heißt das: keine Übersteuerung, es gilt die
gespeicherte Einstellung."""


_NATIVE_PATH_DEFAULTS = {
    "database_url": "sqlite+aiosqlite:////var/lib/nodvard-deck/lattice.db",
    "master_key_path": "/var/lib/nodvard-deck/master.key",
    "vault_keyring_path": "/var/lib/nodvard-deck/vault_keyring.json",
    "jwt_secret_path": "/var/lib/nodvard-deck/jwt_secret.key",
}
"""Automatische Datenbank- und Schlüsselpfade aus `deploy/native/nodvard-deck.service`."""


class _SkipEmpty(PydanticBaseSettingsSource):
    """Hülle um eine Quelle: lässt leere Werte der Felder aus `_EMPTY_MEANS_UNSET` weg."""

    def __init__(self, inner: PydanticBaseSettingsSource) -> None:
        super().__init__(inner.settings_cls)
        self._inner = inner

    def _set_current_state(self, state: dict[str, Any]) -> None:
        super()._set_current_state(state)
        self._inner._set_current_state(state)

    def _set_settings_sources_data(self, states: dict[str, dict[str, Any]]) -> None:
        super()._set_settings_sources_data(states)
        self._inner._set_settings_sources_data(states)

    def get_field_value(self, field: Any, field_name: str) -> tuple[Any, str, bool]:  # pragma: no cover
        return self._inner.get_field_value(field, field_name)

    def __call__(self) -> dict[str, Any]:
        data = self._inner()
        for name in _EMPTY_MEANS_UNSET:
            value = data.get(name)
            if isinstance(value, str) and not value.strip():
                del data[name]
        return data


def _first_value(key: str, sources: tuple[EnvSettingsSource, ...], *, skip_empty: bool) -> str | None:
    for source in sources:
        value = source.env_vars.get(key)
        if isinstance(value, str) and (not skip_empty or value.strip()):
            return value
    return None


def _set_under_new_name(
    name: str, sources: tuple[EnvSettingsSource, ...], old_sources: tuple[EnvSettingsSource, ...] = (),
) -> bool:
    field = name.removeprefix(LEGACY_ENV_PREFIX).lower()
    # Nur `_SkipEmpty` lässt leere Werte zugunsten einer nachrangigen Quelle weg.
    new = _first_value(
        f"{ENV_PREFIX}{field}".lower(), sources,
        skip_empty=field in _EMPTY_MEANS_UNSET,
    )
    if new is None:
        return False
    if field not in LEGACY_ENV_BLOCKING:
        return True
    if not new.strip():
        return False
    # Startskript und systemd setzen Pfade automatisch; das belegt keinen bewussten Ortswechsel.
    if (field == "data_dir" or new.strip() == _NATIVE_PATH_DEFAULTS.get(field)) and _first_value(
        f"{ENV_PREFIX}{field}".lower(), sources[:1], skip_empty=False,
    ) is not None:
        old = _first_value(name.lower(), old_sources, skip_empty=False)
        if old is not None and old.strip() not in ("", new.strip()):
            return False
    for index, old_source in enumerate(old_sources):
        old = _first_value(name.lower(), (old_source,), skip_empty=False)
        if old is not None and old.strip() != new.strip() and _first_value(
            f"{ENV_PREFIX}{field}".lower(), sources[:index + 1], skip_empty=True
        ) is None:
            return False
    return True


def _session_protection_is_overridden(
    name: str, new_sources: tuple[EnvSettingsSource, ...], old_sources: tuple[EnvSettingsSource, ...],
) -> bool:
    field = name.removeprefix(LEGACY_ENV_PREFIX).lower()
    new_key = f"{ENV_PREFIX}{field}".lower()
    old_key = name.lower()
    for new_source, old_source in zip(new_sources, old_sources, strict=True):
        new = _first_value(new_key, (new_source,), skip_empty=True)
        old = _first_value(old_key, (old_source,), skip_empty=True)
        if new is not None or old is not None:
            return new is not None
    return field in _EMPTY_MEANS_UNSET


class _LegacyNameReporter(PydanticBaseSettingsSource):
    """Steht als letzte Quelle und liefert nichts; meldet nur einmalig die alten Namen. Die Meldung enthält ausschließlich
    Variablennamen, Werte (z. B. `JWT_SECRET`) dürfen nie im Log landen."""

    def __init__(
        self,
        settings_cls: type[BaseSettings],
        collector: _LegacyNameCollector,
        new: tuple[EnvSettingsSource, ...],
        old: tuple[EnvSettingsSource, ...],
    ) -> None:
        super().__init__(settings_cls)
        self._collector = collector
        self._new = new
        self._old = old

    def get_field_value(self, field: Any, field_name: str) -> tuple[Any, str, bool]:  # pragma: no cover
        return None, field_name, False

    def _shadowed(self, name: str) -> bool:
        if name.removeprefix(LEGACY_ENV_PREFIX).lower() in LEGACY_SESSION_PROTECTION:
            return _session_protection_is_overridden(name, self._new, self._old)
        return _set_under_new_name(name, self._new, self._old)

    def __call__(self) -> dict[str, Any]:
        new = [n for n in self._collector.names if n not in _warned_legacy]
        if new:
            _warned_legacy.update(new)
            _shadowed_legacy.update(name for name in new if self._shadowed(name))
            _log.warning(
                "Alte Umgebungsvariablen gefunden (werden nicht mehr gelesen, bitte auf %s<NAME> umbenennen): %s",
                ENV_PREFIX,
                ", ".join(sorted(new)),
            )
        return {}


class Settings(BaseSettings):
    """Einstellungen aus der Umgebung. Das Branding steht bewusst als Laufzeitwert in der Tabelle `settings`, nicht hier."""

    model_config = SettingsConfigDict(env_prefix=ENV_PREFIX, env_file=".env", extra="ignore")

    @classmethod
    def settings_customise_sources(
        cls,
        settings_cls: type[BaseSettings],
        init_settings: PydanticBaseSettingsSource,
        env_settings: PydanticBaseSettingsSource,
        dotenv_settings: PydanticBaseSettingsSource,
        file_secret_settings: PydanticBaseSettingsSource,
    ) -> tuple[PydanticBaseSettingsSource, ...]:
        """Reihenfolge (vorne gewinnt): init, Umgebung, `.env`, Secrets. Die Quellen für die alten Namen liefern keine Werte,
        sie sammeln nur die Namen für Hinweis und Sperre."""
        assert isinstance(dotenv_settings, DotEnvSettingsSource)
        collector = _LegacyNameCollector()
        old_env = _LegacyEnvSource(settings_cls, collector)
        old_dotenv = _LegacyDotEnvSource(settings_cls, collector, dotenv_settings)
        return (
            init_settings,
            _SkipEmpty(env_settings),
            old_env,
            _SkipEmpty(dotenv_settings),
            old_dotenv,
            file_secret_settings,
            _LegacyNameReporter(settings_cls, collector, (env_settings, dotenv_settings), (old_env, old_dotenv)),
        )

    env: str = "prod"
    """NODVARD_DECK_ENV: `prod` (Standard) oder `dev`. Nur `dev` schaltet Hilfen für die Entwicklung ein (API-Doku ohne
    Anmeldung, `api_docs_public`); gesetzt wird es nur in der Entwicklung (`.env` aus `.env.example`, Tests)."""
    hosting: str = ""
    """NODVARD_DECK_HOSTING: `pelican` im Pelican-Abbild; ohne Vorgabe ebenso, wenn Wings `P_SERVER_UUID` oder der
    Pelican-Entrypoint `NODVARD_DECK_PELICAN=1` setzt."""

    @model_validator(mode="after")
    def _pelican_hosting(self) -> Settings:
        # Einrichtung und Updates (`pelican_updates.detected`) sollen denselben Betrieb erkennen.
        if not self.hosting and (os.environ.get("NODVARD_DECK_PELICAN") == "1" or os.environ.get("P_SERVER_UUID")):
            self.hosting = "pelican"
        return self

    log_json: bool = False
    csp_legacy: bool = False
    """Veraltet: NODVARD_DECK_CSP_LEGACY wird für bestehende Konfigurationen akzeptiert, aber mit Logwarnung ignoriert.
    Die Inhaltsrichtlinie bleibt strikt."""
    hsts: bool = True
    """NODVARD_DECK_HSTS: `false` lässt `Strict-Transport-Security` weg. HSTS gilt für den Rechnernamen samt allen
    Ports, also auch für andere Dienste, die dort nur über http laufen."""

    telemetry_url: str = ""
    """Empfänger-Basisadresse, z. B. https://telemetrie.example.invalid. Leer bedeutet kein Versand."""
    telemetry_privacy_ready: bool = False
    """Erst nach Veröffentlichung der Datenschutzerklärung freigeben."""
    telemetry_installation: str = "sonstiges"
    """Installationsart aus der festen Liste des Berichts, keine automatische Hardware-Erkennung."""
    telemetrie: str = "an"
    """`NODVARD_TELEMETRIE=aus` oder `NODVARD_DECK_TELEMETRIE=aus` sperrt den Versand."""

    data_dir: Path = Path("./data")
    """Alles Zustandsbehaftete lebt hier: Datenbank, Master-Key, Extension-Daten, Protokolle der Läufe."""

    frontend_dist: Path = Path("./frontend/dist")
    """Gebautes Frontend, relativ zum Arbeitsverzeichnis oder als absoluter Pfad."""

    updater_dir: Path = Path("/app/updater")
    """Kanal zum Update-Helfer (`core.updater_client`): ein eigenes Volume, das der Helfer einrichtet und das root gehört.
    Bewusst ein fester Pfad ohne Eintrag im Image: Fehlt der Ordner (Entwicklung, Tests, Installation ohne Helfer), gibt es
    keinen Helfer. Nur für Tests ändern."""

    database_url: str = "sqlite+aiosqlite:///./data/lattice.db"
    """SQLite ist die Vorgabe. `postgresql+asyncpg://...` ist vorgesehen (Regeln in docs/00-DECISIONS.md, D-02), aber
    ungetestet, und `asyncpg` ist nicht im Image."""

    master_key_path: Path = Path("./data/master.key")
    """Fernet-Schlüssel für den Secrets-Vault. Wird bei der Erstinbetriebnahme erzeugt (0600), nie in der Datenbank abgelegt."""

    vault_keyring_path: Path = Path("./data/vault_keyring.json")
    """Versionierte Schlüssel für Rotation ohne Big-Bang. Version 1 übernimmt beim ersten Zugriff unverändert den Wert aus
    `master_key_path`, vorhandene verschlüsselte Secrets bleiben so ohne Neuverschlüsselung lesbar (`load_keyring()` in
    core/vault.py)."""

    audit_retention_days: int = 90
    """Rückfall für den reservierten Schlüssel `audit.retention_days` (docs/03-DATA-MODEL.md §9): gilt nur, solange unter
    Einstellungen, System keine Aufbewahrungsdauer gesetzt ist (`services.audit.effective_retention_days`)."""

    timezone: str | None = None
    """NODVARD_DECK_TIMEZONE: Vorgabe für die Zeitzone aller Zeitpläne und Wartungsfenster (z. B. `Europe/Berlin`). Leer =
    `TZ` der Umgebung, sonst Europe/Berlin (`default_timezone`). Die Einstellung `system.timezone` gewinnt über diese Vorgabe."""

    jwt_secret: str | None = None
    """Überschreibt `jwt_secret_path`, wenn gesetzt, für Docker/K8s-Secret-Mounts (NODVARD_DECK_JWT_SECRET). Im Normalfall
    leer, dann greift die Datei."""

    jwt_secret_path: Path = Path("./data/jwt_secret.key")
    """Wie `master_key_path`: wird beim ersten Start erzeugt, wenn weder diese Datei noch `jwt_secret` existiert. Bewusst
    ein anderer Schlüssel als der Vault-Master-Key: JWT-Signatur und Secret-Verschlüsselung sind zwei unabhängige Zwecke,
    ein kompromittierter Schlüssel soll nicht den anderen mitkompromittieren."""

    access_token_ttl_seconds: int = 15 * 60
    refresh_token_ttl_days: int = 30
    mfa_token_ttl_seconds: int = 5 * 60
    """Kurzlebiges Zwischentoken zwischen Passwort-Login und TOTP-Bestätigung (POST /auth/login -> 202 mfa_required ->
    POST /auth/mfa)."""

    cookie_secure: bool | None = None
    """`Secure`-Flag am Refresh-Cookie. `None` (Standard) = automatisch: nur bei HTTPS, denn ein Browser verwirft ein
    Secure-Cookie über Klartext-HTTP still (z. B. env=prod unter http://...:8080 im Heimnetz). Hinter einem TLS-Proxy zählt
    dessen X-Forwarded-Proto, sobald er unter `system.trusted_proxies` steht; NODVARD_DECK_COOKIE_SECURE=1/0 erzwingt es."""

    setup_code: str | None = None
    """NODVARD_DECK_SETUP_CODE: Einrichtungscode vorgeben (mindestens 12 ASCII-Buchstaben oder Ziffern).
    Leer, zu kurz oder ein Beispielwert aus der Anleitung = zufälliger Code. Nur ohne Konto wirksam; danach ignoriert, mit Hinweis im Protokoll."""

    demo_mode: bool = False
    """NODVARD_DECK_DEMO_MODE=1 speist Fake-Daten statt echter Connectoren."""

    api_docs: bool | None = None
    """NODVARD_DECK_API_DOCS: ob die API-Doku (`/docs`, `/redoc`, `/openapi.json`) ohne Anmeldung ausgeliefert wird. Leer =
    nur mit `env=dev`, `1`/`0` erzwingt es. Angemeldete Admins (`system.read`) bekommen sie immer über
    `GET /api/v1/system/openapi.json`. Der Wert wird einmal beim Erzeugen der App gelesen (`main.create_app`)."""

    build: str | None = None
    """NODVARD_DECK_BUILD: Kennung des laufenden Builds. Ohne (nicht leere) Variable gilt die Version aus der Datei im Image
    (`image_info`, z. B. `0.6.0` oder `0.6.0-rc1`), sonst `None`. Angezeigt in `GET /app/changelog`, `GET /system/info` und im
    Manifest einer Sicherung. Update-Suche und Kopien vor Updates nehmen beim offiziellen Image die Version aus der Datei,
    nur ohne sie diese Angabe, und nur wenn sie gültig ist (`core.updates.running_version`)."""

    image: str | None = None
    """NODVARD_DECK_IMAGE: aus welchem Image der Container stammt, ohne Tag. Ohne (nicht leere) Variable gilt die Angabe aus
    der Datei im Image (`image_info`), sonst `None` = selbst gebaut. Nur daran erkennt die Update-Suche
    (`core.updates.is_official_image`) das offizielle Image."""

    edition: str | None = None
    """NODVARD_DECK_EDITION: welche Ausgabe läuft (`deck` oder `dock`, `nodvard_deck.edition`). Ohne (nicht leere) Variable
    gilt die Angabe aus der Datei im Image (`image_info`, Build-Argument `EDITION`), sonst `None` = Nodvard Deck."""

    image_info_path: Path = image_info.PATH
    """NODVARD_DECK_IMAGE_INFO_PATH: Datei mit Herkunft und Version (`image_info`), nur als absoluter Pfad. Im Image
    `/app/image-info.json`, bei einer Installation ohne Docker deren `install-info.json`."""

    install_kind: str | None = None
    """NODVARD_DECK_INSTALL_KIND: `image` (Docker) oder `native` (systemd ohne Docker). Ohne (nicht leere) Variable gilt
    `kind` aus der Datei (`image_info`), sonst `image`. Danach richten sich Befehle in Texten der Oberfläche."""

    instance_file: Path = Path("/etc/nodvard-deck/instance")
    """Kennungsdatei einer Installation ohne Docker, nur als absoluter Pfad. Gibt es sie auf einem Server, gilt er als
    Deck-Rechner, und passt ihre Kennung zu dieser Datei, als genau dieser. Module bekommen den Pfad über den Kontext."""

    @field_validator("build", "image", "edition", "install_kind", mode="before")
    @classmethod
    def _strip_or_none(cls, value: Any) -> Any:
        """Leerraum am Rand weg, leer = nicht gesetzt (nie `""`)."""
        if isinstance(value, str):
            return value.strip() or None
        return value

    @field_validator("instance_file", mode="before")
    @classmethod
    def _absolute_instance_file(cls, value: Any) -> Any:
        if isinstance(value, str):
            value = value.strip() or cls.model_fields["instance_file"].default
        if not str(value).replace("\\", "/").startswith("/"):
            raise ValueError("NODVARD_DECK_INSTANCE_FILE muss ein absoluter Pfad sein, zum Beispiel /etc/nodvard-deck/instance")
        return value

    @field_validator("install_kind")
    @classmethod
    def _known_install_kind(cls, value: str | None) -> str | None:
        if value is not None and value not in image_info.KINDS:
            raise ValueError(f"NODVARD_DECK_INSTALL_KIND kennt nur {' oder '.join(image_info.KINDS)}")
        return value

    @field_validator("image_info_path", mode="before")
    @classmethod
    def _absolute_image_info_path(cls, value: Any) -> Any:
        if isinstance(value, str):
            value = value.strip() or cls.model_fields["image_info_path"].default
        if not (Path(value).is_absolute() or str(value).replace("\\", "/").startswith("/")):
            raise ValueError("NODVARD_DECK_IMAGE_INFO_PATH muss ein absoluter Pfad sein, zum Beispiel /app/image-info.json")
        return value

    @model_validator(mode="after")
    def _image_info_fallback(self) -> Settings:
        """`image`, `build`, `edition` und `install_kind` ohne Variable aus der Datei (fehlt sie oder ist sie kaputt: `None`
        bzw. `image`)."""
        if self.image is None or self.build is None or self.edition is None or self.install_kind is None:
            info = image_info.read(self.image_info_path)
            if self.image is None:
                self.image = info.get("image")
            if self.build is None:
                self.build = info.get("version")
            if self.edition is None:
                self.edition = info.get("edition")
            if self.install_kind is None:
                self.install_kind = info.get("kind", image_info.IMAGE)
        return self

    extensions_dir: Path = Path("./extensions")
    """Wurzel für den Scan nach mitgelieferten und lokalen Extensions (docs/02 §1); alle Befehle laufen aus dem Repository-Root,
    der Pfad ist relativ dazu. Pip-installierte Extensions werden zusätzlich über Entry-Points entdeckt (ext/discovery.py)."""

    skip_pre_migrate_backup: bool = False
    """NODVARD_DECK_SKIP_PRE_MIGRATE_BACKUP=1: Notausgang. Ohne Wert legt `nodvard_deck.boot` vor jeder Migration eine Kopie
    der Datenbank an (`<Datenordner>/backups/vor-update/`) und migriert nie ohne sie. Mit dem Schalter entfällt die Kopie,
    z. B. wenn der Platz nie reicht; eine gescheiterte Migration hat dann keinen Rückweg."""

    max_body_bytes: int = 1024**2
    """NODVARD_DECK_MAX_BODY_BYTES: größter Anfragekörper einer normalen Anfrage (Standard 1 MiB). Darüber antwortet der Server
    sofort mit 413, ohne den Körper zu lesen, auch ohne Anmeldung. Routen mit bewusst großen Uploads (Sicherung, Dateien,
    Logo, Dokumente, Bilder) haben eigene, höhere Grenzen."""

    files_max_upload_bytes: int = 10 * 1024**3
    """NODVARD_DECK_FILES_MAX_UPLOAD_BYTES: größte Datei im Dateibrowser (Standard 10 GiB, 0 = keine Grenze). Der Upload geht
    als Strom direkt an die Quelle (SFTP, WebDAV) und landet nie ganz im Speicher; die Grenze wird am Kopf der Anfrage
    geprüft, bevor die Quelle das Ziel öffnet."""
    # Bei Uploads ohne Länge (chunked) zählt nur die Middleware mit, mindestens bis `max_body_bytes`; die Quelle hat das Ziel
    # beim Abbruch dann schon geöffnet (SFTP schreibt in eine Temp-Datei und lässt das Ziel unberührt).

    restore_max_upload_bytes: int = 64 * 1024**3
    """NODVARD_DECK_RESTORE_MAX_UPLOAD_BYTES: größte Sicherungsdatei beim Wiederherstellen (Standard 64 GiB), schon am Kopf
    der Anfrage geprüft, nicht erst nach dem Hochladen."""

    restore_max_unpacked_bytes: int = 128 * 1024**3
    """NODVARD_DECK_RESTORE_MAX_UNPACKED_BYTES: wie groß eine Sicherung entpackt werden darf (Standard 128 GiB, nie mehr als
    der freie Platz). Schutz vor Bomben."""

    restore_max_entries: int = 500_000
    """NODVARD_DECK_RESTORE_MAX_ENTRIES: wie viele Dateien und Ordner eine Sicherung höchstens enthalten darf."""

    ext_data_dir: Path = Path("./data/ext")
    """Wurzel für `ExtensionContext.data_dir`: je Extension ein Unterverzeichnis `<ext_data_dir>/<ext_id>/`
    (docs/02-EXTENSION-API.md §2). Ohne eigenen Wert gilt der Ort aus der Markierung `<data_dir>/ext-ort`; fehlt sie,
    bleibt ein vorhandener Bestand unter `./data/ext` dort, sonst gilt `<data_dir>/ext`."""

    _ext_data_moved_to: Path | None = PrivateAttr(default=None)
    _ext_data_choice: str | None = PrivateAttr(default=None)

    def model_post_init(self, context: Any, /) -> None:
        # Sonst läge der Ordner relativ zum Arbeitsordner, bei einer Installation ohne Docker also neben dem Programm.
        # Liegen die Moduldaten nur noch am alten Ort, bleiben sie dort, bis jemand sie umzieht.
        if "ext_data_dir" in self.model_fields_set:
            return
        new = self.data_dir / "ext"
        if _uses_legacy_ext_dir(new, self.data_dir):
            self.ext_data_dir = _LEGACY_EXT_DATA_DIR
            self._ext_data_moved_to = new
        else:
            self.ext_data_dir = new
        self._ext_data_choice = _EXT_PLACE_LEGACY if self._ext_data_moved_to else _EXT_PLACE_DATA_DIR

    def remember_ext_data_dir(self) -> None:
        """Hält den gewählten Ort der Moduldaten im Datenordner fest, solange dort noch keine gültige Markierung liegt."""
        if self._ext_data_choice is None or _read_ext_place(self.data_dir) is not None:
            return
        marker = self.data_dir / EXT_PLACE_MARKER
        tmp = marker.with_name(f".{EXT_PLACE_MARKER}.tmp")
        try:
            with open(tmp, "w", encoding="ascii") as fh:
                fh.write(self._ext_data_choice + "\n")
                fh.flush()
                os.fsync(fh.fileno())
            os.replace(tmp, marker)
        except OSError:
            with contextlib.suppress(OSError):
                os.unlink(tmp)
            raise

    def ext_data_dir_moved_to(self) -> Path | None:
        """Der neue Ort der Moduldaten, wenn sie noch am alten liegen, sonst `None`."""
        return self._ext_data_moved_to

    metrics_interval_s: int = 30
    """Takt des Verlaufs-Sammlers (core/metrics_history.py) für Hosts ohne eigene Historie beim Anbieter (z. B. den Pi per
    SSH). 0 schaltet ihn ab."""

    metrics_raw_retention_h: int = 48
    metrics_rollup_retention_d: int = 35

    ssh_connect_timeout_s: float = 10.0
    """Zeitlimit für den Verbindungsaufbau des gemeinsamen asyncssh-Layers (Terminal, Skripte, KI-Remediation)."""

    ssh_confirm_new_host_keys: bool | None = None
    """NODVARD_DECK_SSH_CONFIRM_NEW_HOST_KEYS: Übersteuerung für alle Server. `true`: Neue Server-Schlüssel werden nicht still
    gemerkt (TOFU, core/ssh.py), die Verbindung scheitert mit `HostKeyUnknown`, bis jemand den Fingerabdruck bestätigt hat;
    `false`: still merken. Nicht gesetzt gilt die gespeicherte Einstellung `ssh.confirm_new_host_keys`, ohne gespeicherten
    Wert an (`services.hosts.host_key_confirmation_required`)."""
    # Bereits gemerkte Schlüssel sind nie betroffen; "Schlüssel vergessen" verlangt immer Bestätigung.

    trusted_proxies: str | None = None
    """NODVARD_DECK_TRUSTED_PROXIES: Adressen oder Netze der Reverse-Proxys, deren `X-Forwarded-For` und `X-Forwarded-Proto`
    gelten (kommagetrennt, z. B. `192.0.2.10, 198.51.100.0/24`). Gesetzt gewinnt sie über die Einstellung
    `system.trusted_proxies` (dann nicht änderbar); ungültige Einträge werden mit Warnung übersprungen (`core.trusted_proxies`)."""

    public_url: str | None = None
    """NODVARD_DECK_PUBLIC_URL: Adresse, unter der die Server Nodvard Deck erreichen, nur Schema, Rechner und Port (z. B.
    `http://192.168.1.10:8080`). Sie kommt in den kurzen Einrichtungsbefehl (`services.setup_links`). Nicht gesetzt gilt
    die Adresse, unter der der Browser Deck gerade öffnet."""

    terminal_session_ttl_s: float = 30.0
    """Wie lange ein per `POST /terminal/sessions` erzeugtes, noch nicht per WebSocket eingelöstes Session-Ticket gültig
    bleibt (core/terminal_sessions.py)."""

    terminal_idle_timeout_s: float = 30 * 60
    """Eine Terminal-Sitzung ohne jede Eingabe und Ausgabe wird nach so vielen Sekunden beendet (`api/v1/terminal.py`).
    Solange ein Befehl noch Text liefert, läuft sie weiter. 0 = aus."""

    terminal_recheck_interval_s: float = 15.0
    """Wie oft eine offene Terminal-Sitzung prüfen lässt, ob Konto, Berechtigung und Anmeldung noch gelten
    (`services/session_guard.py`). Wer deaktiviert, abgemeldet oder ausgesperrt wird, verliert die Shell spätestens nach so
    vielen Sekunden."""

    @property
    def api_docs_public(self) -> bool:
        """Soll die API-Doku ohne Anmeldung erreichbar sein? Ein ausdrücklicher Wert gewinnt, sonst `env == "dev"`."""
        if self.api_docs is not None:
            return self.api_docs
        return self.env.strip().lower() == "dev"

    def ensure_data_dir(self) -> None:
        self.data_dir.mkdir(parents=True, exist_ok=True)

    def get_or_create_jwt_secret(self) -> str:
        """`jwt_secret` (Env-Var) gewinnt, wenn gesetzt; sonst Datei laden oder erzeugen. Wie
        `core.vault.load_or_create_master_key`, aber absichtlich nicht dieselbe Funktion (Text-Secret statt Fernet-Key)."""
        if self.jwt_secret:
            return self.jwt_secret

        self.jwt_secret_path.parent.mkdir(parents=True, exist_ok=True)
        if self.jwt_secret_path.exists():
            return self.jwt_secret_path.read_text(encoding="utf-8").strip()

        import secrets as _secrets

        value = _secrets.token_urlsafe(48)
        self.jwt_secret_path.write_text(value, encoding="utf-8")
        try:
            import os as _os

            _os.chmod(self.jwt_secret_path, 0o600)
        except OSError:
            pass
        return value


_settings: Settings | None = None


def default_timezone(settings: Settings | None = None) -> str:
    """Vorgabe der Zeitzone, solange `system.timezone` nicht gesetzt ist: `NODVARD_DECK_TIMEZONE`, sonst `TZ`, sonst
    `LOCAL_TIMEZONE`. Ein ungültiger Name wird mit Warnung übersprungen, nie zum Absturz."""
    settings = settings or get_settings()
    for source, raw in (("NODVARD_DECK_TIMEZONE", settings.timezone), ("TZ", os.environ.get("TZ"))):
        if not raw:
            continue
        name = _clean_zone(raw)
        if name:
            return name
        _log.warning("%s=%r ist keine bekannte Zeitzone und wird ignoriert.", source, raw)
    return LOCAL_TIMEZONE


def get_settings() -> Settings:
    """Gecachte Singleton-Instanz; Tests setzen das Modul-Attribut `_settings` direkt zurück (siehe tests/conftest.py)."""
    global _settings
    if _settings is None:
        _settings = Settings()
    return _settings


_LEGACY_EXT_DATA_DIR = Path("./data/ext")


EXT_PLACE_MARKER = "ext-ort"
_EXT_PLACE_LEGACY = "alt"
_EXT_PLACE_DATA_DIR = "neu"


def _read_ext_place(data_dir: Path) -> str | None:
    try:
        with open(data_dir / EXT_PLACE_MARKER, "rb") as fh:
            raw = fh.read(16)
    except OSError:
        return None
    value = raw.decode("ascii", "replace").strip()
    return value if value in (_EXT_PLACE_LEGACY, _EXT_PLACE_DATA_DIR) else None


def _uses_legacy_ext_dir(new: Path, data_dir: Path) -> bool:
    if os.path.abspath(new) == os.path.abspath(_LEGACY_EXT_DATA_DIR):
        return False
    # Einmal gewählt bleibt der Ort, auch wenn eine Wiederherstellung ihn später leert.
    place = _read_ext_place(data_dir)
    if place is not None:
        return place == _EXT_PLACE_LEGACY
    # Eine unterbrochene Wiederherstellung hat den alten Ort womöglich schon geleert; ihr Rückweg braucht denselben Ort.
    journal_target = _restore_journal_ext_target(data_dir)
    if journal_target is not None:
        if journal_target == os.path.abspath(_LEGACY_EXT_DATA_DIR):
            return True
        if journal_target == os.path.abspath(new):
            return False
    return _has_entries(_LEGACY_EXT_DATA_DIR)


_RESTORE_JOURNAL = Path("restore") / "journal.json"
_RESTORE_JOURNAL_MAX_BYTES = 1024**2


def _restore_journal_ext_target(data_dir: Path) -> str | None:
    """Der Ort der Moduldaten im Journal einer offenen Wiederherstellung (`core/backup/restore.py`), sonst `None`."""
    try:
        with open(data_dir / _RESTORE_JOURNAL, "rb") as fh:
            raw = fh.read(_RESTORE_JOURNAL_MAX_BYTES + 1)
        journal = json.loads(raw) if len(raw) <= _RESTORE_JOURNAL_MAX_BYTES else None
    except (OSError, ValueError):
        return None
    plan = journal.get("plan") if isinstance(journal, dict) else None
    for item in plan if isinstance(plan, list) else []:
        if isinstance(item, dict) and item.get("name") == "ext" and isinstance(item.get("target"), str):
            return item["target"]
    return None


def _has_entries(path: Path) -> bool:
    try:
        with os.scandir(path) as entries:
            return next(entries, None) is not None
    except OSError:
        return False
