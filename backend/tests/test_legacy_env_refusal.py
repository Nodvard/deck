"""Alte Variablennamen mit Datenbezug: Deck startet nicht, statt still an der Vorgabe-Stelle weiterzumachen."""

from __future__ import annotations

import logging
import os
import sqlite3
from pathlib import Path

import pytest
from fastapi.testclient import TestClient
from nodvard_deck import admin, boot, config, migrate
from nodvard_deck.core import bootstate
from nodvard_deck.main import create_app

BLOCKING = sorted(config.LEGACY_ENV_BLOCKING)
DATA_BLOCKING = sorted(config.LEGACY_ENV_BLOCKING - config.LEGACY_SESSION_PROTECTION)
REPO = Path(__file__).resolve().parents[2]
NATIVE_PATH_FIELDS = ("database_url", "master_key_path", "vault_keyring_path", "jwt_secret_path")


@pytest.fixture(autouse=True)
def _clean_env(monkeypatch: pytest.MonkeyPatch, tmp_path: Path):
    for key in list(os.environ):
        if key.upper().startswith(("NODVARD_DECK_", "LATTICE_")):
            monkeypatch.delenv(key)
    monkeypatch.chdir(tmp_path)
    monkeypatch.setattr(config, "_settings", None)
    config._warned_legacy.clear()
    config._shadowed_legacy.clear()
    yield
    config._settings = None
    config._warned_legacy.clear()
    config._shadowed_legacy.clear()


def _old(field: str) -> str:
    return "LATTICE_" + field.upper()


def _real_install(tmp_path: Path) -> Path:
    real = tmp_path / "echt"
    real.mkdir()
    conn = sqlite3.connect(real / "lattice.db")
    conn.execute("CREATE TABLE users (name TEXT)")
    conn.execute("INSERT INTO users VALUES ('owner')")
    conn.commit()
    conn.close()
    return real


@pytest.fixture
def native_defaults(monkeypatch, tmp_path):
    service = (REPO / "deploy/native/nodvard-deck.service").read_text(encoding="utf-8")
    defaults = dict(
        line.removeprefix("Environment=").split("=", 1)
        for line in service.splitlines()
        if line.startswith("Environment=NODVARD_DECK_")
    )
    for name, value in defaults.items():
        monkeypatch.setenv(name, value)
    monkeypatch.setenv("NODVARD_DECK_DATA_DIR", str(tmp_path / "native-data"))
    return defaults


@pytest.mark.parametrize("field", NATIVE_PATH_FIELDS)
@pytest.mark.parametrize("old_dotenv", [False, True])
def test_native_path_defaults_do_not_hide_old_locations(field, old_dotenv, native_defaults, monkeypatch, tmp_path):
    old = (tmp_path / "bestand").as_posix()
    if field == "database_url":
        old = f"sqlite+aiosqlite:///{old}.db"
    if old_dotenv:
        (tmp_path / ".env").write_text(f"{_old(field)}={old}\n", encoding="utf-8")
    else:
        monkeypatch.setenv(_old(field), old)

    settings = config.get_settings()
    new = native_defaults["NODVARD_DECK_" + field.upper()]
    value = getattr(settings, field)
    assert value == (Path(new) if isinstance(value, Path) else new)
    assert config.legacy_env_blocking() == [_old(field)]
    assert config.legacy_env_shadowed() == set()


@pytest.mark.parametrize("field", NATIVE_PATH_FIELDS)
@pytest.mark.parametrize("old_dotenv", [False, True])
def test_matching_native_paths_allow_stale_lower_priority_values(field, old_dotenv, native_defaults, monkeypatch, tmp_path):
    new = native_defaults["NODVARD_DECK_" + field.upper()]
    if old_dotenv:
        (tmp_path / ".env").write_text(f"{_old(field)}={new}\n", encoding="utf-8")
    else:
        monkeypatch.setenv(_old(field), new)
        (tmp_path / ".env").write_text(f"{_old(field)}=/veraltet\n", encoding="utf-8")

    config.get_settings()
    assert config.legacy_env_blocking() == []
    assert config.legacy_env_shadowed() == {_old(field)}


@pytest.mark.parametrize("old_dotenv", [False, True])
def test_boot_refuses_native_defaults_with_an_old_database(old_dotenv, native_defaults, monkeypatch, tmp_path):
    real = _real_install(tmp_path)
    database = real / "bestand.db"
    (real / "lattice.db").rename(database)
    before = database.read_bytes()
    old = f"sqlite+aiosqlite:///{database.as_posix()}"
    if old_dotenv:
        (tmp_path / ".env").write_text(f"LATTICE_DATABASE_URL={old}\n", encoding="utf-8")
    else:
        monkeypatch.setenv("LATTICE_DATABASE_URL", old)
    calls: list[str] = []
    monkeypatch.setattr(boot, "_boot", lambda settings: calls.append("boot"))
    monkeypatch.setattr(boot, "LOCK_WAIT_S", 0)

    assert boot.main() == boot.EXIT_FAILED
    assert calls == []
    data_dir = tmp_path / "native-data"
    assert [p.name for p in data_dir.iterdir()] == [".boot"]
    failure = bootstate.read_state(data_dir)["failure"]
    assert failure["kind"] == "old_env_names"
    assert "LATTICE_DATABASE_URL in NODVARD_DECK_DATABASE_URL" in failure["reason"]
    assert old not in failure["reason"]
    assert database.read_bytes() == before
    with sqlite3.connect(database) as conn:
        assert conn.execute("SELECT name FROM users").fetchall() == [("owner",)]


@pytest.mark.parametrize("field", BLOCKING)
def test_each_data_field_blocks(field, monkeypatch):
    monkeypatch.setenv(_old(field), "/irgendwo")
    config.get_settings()
    assert config.legacy_env_blocking() == [_old(field)]


@pytest.mark.parametrize("field", BLOCKING)
def test_old_name_in_the_env_file_blocks_as_well(field, tmp_path):
    (tmp_path / ".env").write_text(f"{_old(field)}=/irgendwo\n", encoding="utf-8")
    config.get_settings()
    assert config.legacy_env_blocking() == [_old(field)]


@pytest.mark.parametrize("field", DATA_BLOCKING)
def test_new_name_with_the_same_value_does_not_block(field, monkeypatch):
    monkeypatch.setenv(_old(field), "/app/data")
    monkeypatch.setenv("NODVARD_DECK_" + field.upper(), "/app/data")
    config.get_settings()
    assert config.legacy_env_blocking() == []
    assert config.legacy_env_names() == [_old(field)]


@pytest.mark.parametrize("field", ["data_dir"])
def test_new_name_with_another_value_blocks(field, monkeypatch):
    # Wie im Image: dort steht NODVARD_DECK_DATA_DIR fest, der eigene Pfad unter dem alten Namen ginge verloren.
    monkeypatch.setenv(_old(field), "/mnt/deck")
    monkeypatch.setenv("NODVARD_DECK_" + field.upper(), "/app/data")
    config.get_settings()
    assert config.legacy_env_blocking() == [_old(field)]


@pytest.mark.parametrize("field", DATA_BLOCKING)
@pytest.mark.parametrize("old_dotenv", [False, True])
def test_same_new_dotenv_value_as_old_process_value_does_not_block(field, old_dotenv, monkeypatch, tmp_path):
    monkeypatch.setenv(_old(field), "/app/data")
    lines = f"NODVARD_DECK_{field.upper()}=/app/data\n"
    if old_dotenv:
        lines += f"{_old(field)}=/mnt/deck\n"
    (tmp_path / ".env").write_text(lines, encoding="utf-8")
    settings = config.get_settings()
    value = getattr(settings, field)
    assert value == (Path("/app/data") if isinstance(value, Path) else "/app/data")
    assert config.legacy_env_blocking() == []
    assert config.legacy_env_shadowed() == {_old(field)}


@pytest.mark.parametrize("field", sorted(set(DATA_BLOCKING) - {"data_dir"}))
def test_new_process_value_shadows_old_process_value(field, monkeypatch):
    monkeypatch.setenv(_old(field), "/mnt/deck")
    monkeypatch.setenv("NODVARD_DECK_" + field.upper(), "/app/data")
    config.get_settings()
    assert config.legacy_env_blocking() == []


def test_new_dotenv_value_shadows_old_dotenv_value(tmp_path):
    (tmp_path / ".env").write_text(
        "NODVARD_DECK_DATA_DIR=/app/data\nLATTICE_DATA_DIR=/mnt/deck\n", encoding="utf-8"
    )
    config.get_settings()
    assert config.legacy_env_blocking() == []


def test_old_process_value_beats_new_dotenv_value(monkeypatch, tmp_path):
    monkeypatch.setenv("LATTICE_DATA_DIR", "/mnt/deck")
    (tmp_path / ".env").write_text("NODVARD_DECK_DATA_DIR=/app/data\n", encoding="utf-8")
    config.get_settings()
    assert config.legacy_env_blocking() == ["LATTICE_DATA_DIR"]


def test_process_data_folder_does_not_hide_another_old_dotenv_folder(monkeypatch, tmp_path):
    monkeypatch.setenv("NODVARD_DECK_DATA_DIR", "/app/data")
    (tmp_path / ".env").write_text("LATTICE_DATA_DIR=/mnt/deck\n", encoding="utf-8")
    config.get_settings()
    assert config.legacy_env_blocking() == ["LATTICE_DATA_DIR"]


def test_process_data_folder_uses_the_effective_old_value(monkeypatch, tmp_path):
    monkeypatch.setenv("NODVARD_DECK_DATA_DIR", "/app/data")
    monkeypatch.setenv("LATTICE_DATA_DIR", "/app/data")
    (tmp_path / ".env").write_text("LATTICE_DATA_DIR=/mnt/deck\n", encoding="utf-8")
    config.get_settings()
    assert config.legacy_env_blocking() == []
    assert config.legacy_env_shadowed() == {"LATTICE_DATA_DIR"}


def test_an_empty_old_name_next_to_the_new_one_does_not_block(monkeypatch):
    monkeypatch.setenv("LATTICE_DATA_DIR", "")
    monkeypatch.setenv("NODVARD_DECK_DATA_DIR", "/app/data")
    config.get_settings()
    assert config.legacy_env_blocking() == []


@pytest.mark.parametrize("field", DATA_BLOCKING)
@pytest.mark.parametrize("empty", ["", " "])
@pytest.mark.parametrize("old_dotenv", [False, True])
def test_empty_old_process_value_blocks_new_dotenv_value(field, empty, old_dotenv, monkeypatch, tmp_path):
    monkeypatch.setenv(_old(field), empty)
    lines = f"NODVARD_DECK_{field.upper()}=/srv/neue-module\n"
    if old_dotenv:
        lines += f"{_old(field)}=/srv/alte-module\n"
    (tmp_path / ".env").write_text(lines, encoding="utf-8")
    settings = config.get_settings()
    value = getattr(settings, field)
    assert value == (Path("/srv/neue-module") if isinstance(value, Path) else "/srv/neue-module")
    assert config.legacy_env_blocking() == [_old(field)]
    assert config.legacy_env_shadowed() == set()


def test_names_without_data_stay_shadowed_with_another_value(monkeypatch):
    monkeypatch.setenv("LATTICE_LOG_JSON", "true")
    monkeypatch.setenv("NODVARD_DECK_LOG_JSON", "false")
    config.get_settings()
    assert config.legacy_env_blocking() == []
    assert config.legacy_env_shadowed() == {"LATTICE_LOG_JSON"}


@pytest.mark.parametrize("source", ["env", "dotenv"])
@pytest.mark.parametrize("values", [
    {"LATTICE_TRUSTED_PROXIES": "172.18.0.5"},
    {"LATTICE_TRUSTED_PROXIES": "172.18.0.5", "LATTICE_COOKIE_SECURE": "true"},
    {"LATTICE_COOKIE_SECURE": "true"},
])
def test_old_session_protection_names_block(source, values, monkeypatch, tmp_path):
    if source == "env":
        for name, value in values.items():
            monkeypatch.setenv(name, value)
    else:
        (tmp_path / ".env").write_text(
            "".join(f"{name}={value}\n" for name, value in values.items()), encoding="utf-8",
        )
    config.get_settings()
    assert config.legacy_env_blocking() == sorted(values)


@pytest.mark.parametrize("field", ["trusted_proxies", "cookie_secure"])
def test_new_session_protection_name_in_the_same_source_prevents_refusal(field, monkeypatch):
    monkeypatch.setenv(_old(field), "alt")
    monkeypatch.setenv("NODVARD_DECK_" + field.upper(), "true" if field == "cookie_secure" else "172.18.0.6")
    config.get_settings()
    assert config.legacy_env_blocking() == []


def test_lower_priority_new_name_does_not_hide_old_session_protection(monkeypatch, tmp_path):
    monkeypatch.setenv("LATTICE_TRUSTED_PROXIES", "172.18.0.5")
    (tmp_path / ".env").write_text("NODVARD_DECK_TRUSTED_PROXIES=172.18.0.6\n", encoding="utf-8")
    config.get_settings()
    assert config.legacy_env_blocking() == ["LATTICE_TRUSTED_PROXIES"]


@pytest.mark.parametrize("source", ["env", "dotenv", "both"])
@pytest.mark.parametrize("value", ["", "   "])
def test_empty_old_proxy_name_only_gives_a_hint(source, value, monkeypatch, tmp_path, caplog):
    if source in ("env", "both"):
        monkeypatch.setenv("LATTICE_TRUSTED_PROXIES", value)
    if source in ("dotenv", "both"):
        (tmp_path / ".env").write_text(f'LATTICE_TRUSTED_PROXIES="{value}"\n', encoding="utf-8")
    with caplog.at_level(logging.WARNING, logger="nodvard_deck.config"):
        settings = config.get_settings()
    assert config.legacy_env_blocking() == []
    assert settings.trusted_proxies is None
    assert config.legacy_env_names() == ["LATTICE_TRUSTED_PROXIES"]
    assert "LATTICE_TRUSTED_PROXIES" in caplog.text


@pytest.mark.parametrize("empty_source", ["env", "dotenv"])
@pytest.mark.parametrize("value", ["", "   "])
def test_empty_old_proxy_name_does_not_hide_another_old_value(empty_source, value, monkeypatch, tmp_path):
    env_value, dotenv_value = (value, "172.18.0.5") if empty_source == "env" else ("172.18.0.5", value)
    monkeypatch.setenv("LATTICE_TRUSTED_PROXIES", env_value)
    (tmp_path / ".env").write_text(f'LATTICE_TRUSTED_PROXIES="{dotenv_value}"\n', encoding="utf-8")
    config.get_settings()
    assert config.legacy_env_blocking() == ["LATTICE_TRUSTED_PROXIES"]


@pytest.mark.parametrize("field", sorted(config.LEGACY_ENV_BLOCKING - {"cookie_secure"}))
def test_an_empty_new_name_does_not_hide_the_old_one(field, monkeypatch):
    monkeypatch.setenv(_old(field), "/alt")
    monkeypatch.setenv("NODVARD_DECK_" + field.upper(), " ")
    config.get_settings()
    assert config.legacy_env_blocking() == [_old(field)]


@pytest.mark.parametrize("field", DATA_BLOCKING)
@pytest.mark.parametrize("empty", ["", " "])
def test_empty_new_process_value_blocks_despite_new_dotenv_value(field, empty, monkeypatch, tmp_path):
    monkeypatch.setenv("NODVARD_DECK_" + field.upper(), empty)
    (tmp_path / ".env").write_text(
        f"NODVARD_DECK_{field.upper()}=/app/data\n{_old(field)}=/mnt/deck\n", encoding="utf-8"
    )
    settings = config.get_settings()
    value = getattr(settings, field)
    assert value == (Path(empty) if isinstance(value, Path) else empty)
    assert config.legacy_env_blocking() == [_old(field)]
    assert config.legacy_env_shadowed() == set()


@pytest.fixture
def _keep_logging_setup():
    loggers = [logging.getLogger(), *(lg for lg in logging.root.manager.loggerDict.values() if isinstance(lg, logging.Logger))]
    saved = [(lg, lg.disabled, lg.level, lg.propagate, list(lg.handlers)) for lg in loggers]
    yield
    for lg, disabled, level, propagate, handlers in saved:
        lg.disabled, lg.propagate = disabled, propagate
        lg.setLevel(level)
        lg.handlers[:] = handlers


@pytest.mark.usefixtures("_keep_logging_setup")
def test_manual_alembic_run_refuses(monkeypatch, tmp_path):
    from alembic import command

    monkeypatch.setenv("LATTICE_DATABASE_URL", f"sqlite+aiosqlite:///{tmp_path / 'echt.db'}")
    cfg, _ = migrate.alembic_config("sqlite+aiosqlite:///./data/lattice.db", repo_root=REPO)
    with pytest.raises(RuntimeError, match="LATTICE_DATABASE_URL"):
        command.upgrade(cfg, "heads")
    assert not (tmp_path / "data").exists()


def test_old_names_without_data_only_give_a_hint(monkeypatch):
    for name in ("LATTICE_ENV", "LATTICE_TIMEZONE", "LATTICE_LOG_JSON", "LATTICE_SETUP_CODE"):
        monkeypatch.setenv(name, "x")
    config.get_settings()
    assert config.legacy_env_blocking() == []
    assert len(config.legacy_env_names()) == 4


def test_refusal_names_old_and_new_name_but_no_value(monkeypatch):
    secret = "Sehr-Geheim-Wert-77"
    monkeypatch.setenv("LATTICE_JWT_SECRET", secret)
    monkeypatch.setenv("LATTICE_DATA_DIR", "/srv/deck")
    config.get_settings()
    text = config.legacy_env_refusal(config.legacy_env_blocking())
    assert "LATTICE_DATA_DIR in NODVARD_DECK_DATA_DIR" in text
    assert "LATTICE_JWT_SECRET in NODVARD_DECK_JWT_SECRET" in text
    assert secret not in text and "/srv/deck" not in text


def test_boot_stops_before_it_touches_anything(monkeypatch, tmp_path):
    real = _real_install(tmp_path)
    before = (real / "lattice.db").read_bytes()
    monkeypatch.setenv("LATTICE_DATA_DIR", str(real))
    calls: list[str] = []
    monkeypatch.setattr(boot.migrate, "main", lambda: calls.append("migrate"))
    monkeypatch.setattr(boot, "LOCK_WAIT_S", 0)
    assert boot.main() == boot.EXIT_FAILED
    assert calls == []
    default = tmp_path / "data"
    assert [p.name for p in default.iterdir()] == [".boot"], "keine Datenbank und kein Merker an der Vorgabe-Stelle"
    assert not (default / "lattice.db").exists()
    failure = bootstate.read_state(default)["failure"]
    assert failure["kind"] == "old_env_names"
    assert "LATTICE_DATA_DIR in NODVARD_DECK_DATA_DIR" in failure["reason"]
    assert str(real) not in failure["reason"]
    assert sorted(p.name for p in real.iterdir()) == ["lattice.db"]
    assert (real / "lattice.db").read_bytes() == before


@pytest.mark.parametrize("old_dotenv", [False, True])
def test_boot_stops_when_the_image_sets_another_data_folder(old_dotenv, monkeypatch, tmp_path):
    real = _real_install(tmp_path)
    before = (real / "lattice.db").read_bytes()
    backups = real / "backups"
    backups.mkdir()
    backup = backups / "vor-update.db"
    backup.write_bytes(before)
    image_default = tmp_path / "app-data"
    monkeypatch.setenv("NODVARD_DECK_DATA_DIR", str(image_default))
    if old_dotenv:
        (tmp_path / ".env").write_text(f"LATTICE_DATA_DIR={real.as_posix()}\n", encoding="utf-8")
    else:
        monkeypatch.setenv("LATTICE_DATA_DIR", str(real))
    calls: list[str] = []
    monkeypatch.setattr(boot, "_boot", lambda settings: calls.append("boot"))
    monkeypatch.setattr(boot, "LOCK_WAIT_S", 0)

    assert boot.main() == boot.EXIT_FAILED
    assert calls == []
    assert config.legacy_env_blocking() == ["LATTICE_DATA_DIR"]
    assert config.legacy_env_shadowed() == set()
    assert [p.name for p in image_default.iterdir()] == [".boot"]
    failure = bootstate.read_state(image_default)["failure"]
    assert failure["kind"] == "old_env_names"
    assert "LATTICE_DATA_DIR in NODVARD_DECK_DATA_DIR" in failure["reason"]
    assert str(real) not in failure["reason"] and str(image_default) not in failure["reason"]
    assert (real / "lattice.db").read_bytes() == before
    assert backup.read_bytes() == before


def test_new_process_data_folder_allows_start_tools_and_migration(monkeypatch, tmp_path):
    real = _real_install(tmp_path)
    monkeypatch.setenv("NODVARD_DECK_DATA_DIR", str(real))
    monkeypatch.setenv("LATTICE_DATA_DIR", str(real))
    monkeypatch.setenv("NODVARD_DECK_EXT_DATA_DIR", str(real / "ext"))
    monkeypatch.setenv("LATTICE_EXT_DATA_DIR", str(tmp_path / "alte-module"))
    monkeypatch.setenv("NODVARD_DECK_DATABASE_URL", f"sqlite+aiosqlite:///{real / 'lattice.db'}")
    calls: list[str] = []
    monkeypatch.setattr(boot, "_boot", lambda settings: calls.append("boot"))
    monkeypatch.setattr(boot, "LOCK_WAIT_S", 0)
    assert config.get_settings().data_dir == real
    assert config.legacy_env_blocking() == []
    assert boot.main() == boot.EXIT_OK
    assert calls == ["boot"]

    async def run_admin(args, settings):
        calls.append("admin")
        return []

    monkeypatch.setattr(admin, "drop_root_to_data_owner", lambda settings: None)
    monkeypatch.setattr(admin, "_run", run_admin)
    assert admin.main(["list-users"]) == 0
    assert calls[-1] == "admin"

    monkeypatch.setattr(migrate.command, "upgrade", lambda cfg, revision: calls.append("migrate"))
    migrate.upgrade_heads()
    assert calls[-1] == "migrate"


def test_boot_runs_with_the_new_name(monkeypatch, tmp_path):
    real = _real_install(tmp_path)
    monkeypatch.setenv("LATTICE_DATA_DIR", str(real))
    monkeypatch.setenv("NODVARD_DECK_DATA_DIR", str(real))
    monkeypatch.setenv("NODVARD_DECK_DATABASE_URL", f"sqlite+aiosqlite:///{real / 'lattice.db'}")
    monkeypatch.setattr(boot, "LOCK_WAIT_S", 0)
    assert config.get_settings().data_dir == real
    assert config.legacy_env_blocking() == []
    monkeypatch.setattr(boot, "_boot", lambda settings: None)
    assert boot.main() == boot.EXIT_OK


def test_app_does_not_start_and_creates_no_data_folder(monkeypatch, tmp_path):
    monkeypatch.setenv("LATTICE_DATABASE_URL", f"sqlite+aiosqlite:///{tmp_path / 'echt.db'}")
    app = create_app()
    with pytest.raises(RuntimeError, match="LATTICE_DATABASE_URL in NODVARD_DECK_DATABASE_URL"), TestClient(app):
        pass
    assert not (tmp_path / "data").exists()


@pytest.mark.parametrize("names", [
    {"LATTICE_TRUSTED_PROXIES": "172.18.0.5"},
    {"LATTICE_TRUSTED_PROXIES": "172.18.0.5", "LATTICE_COOKIE_SECURE": "true"},
    {"LATTICE_COOKIE_SECURE": "true"},
])
def test_app_refuses_old_session_protection_before_auth(names, monkeypatch, tmp_path):
    for name, value in names.items():
        monkeypatch.setenv(name, value)
    app = create_app()
    with pytest.raises(RuntimeError) as exc, TestClient(app):
        pass
    message = str(exc.value)
    for name in names:
        assert f"{name} in NODVARD_DECK_{name.removeprefix('LATTICE_')}" in message
    assert "172.18.0.5" not in message
    assert not (tmp_path / "data").exists()


def test_admin_command_refuses(monkeypatch, tmp_path, capsys):
    monkeypatch.setenv("LATTICE_DATABASE_URL", f"sqlite+aiosqlite:///{tmp_path / 'echt.db'}")
    assert admin.main(["list-users"]) == 1
    assert "LATTICE_DATABASE_URL in NODVARD_DECK_DATABASE_URL" in capsys.readouterr().err
    assert not (tmp_path / "data").exists()


def test_migration_refuses(monkeypatch, tmp_path):
    monkeypatch.setenv("LATTICE_MASTER_KEY_PATH", str(tmp_path / "master.key"))
    with pytest.raises(RuntimeError, match="LATTICE_MASTER_KEY_PATH"):
        migrate.upgrade_heads()
    assert not (tmp_path / "data").exists()
