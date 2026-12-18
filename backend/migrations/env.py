"""Alembic-Umgebung.

Zwei Abweichungen vom generierten Standard:

1. `sqlalchemy.url` kommt aus `nodvard_deck.config.Settings` (also derselben
   `NODVARD_DECK_DATABASE_URL`-Umgebungsvariable wie die Anwendung), nicht aus einem
   zweiten, separat gepflegten Wert in `alembic.ini`.
2. Die Engine ist async (aiosqlite/asyncpg per D-02) - Migrationen laufen ueber
   `run_sync`, dem von SQLAlchemy dokumentierten Muster fuer Alembic + Async-Engines.
"""

from __future__ import annotations

import ast
import asyncio
import re
from collections import Counter, defaultdict
from hashlib import sha256
from logging.config import fileConfig
from pathlib import Path
from urllib.parse import SplitResult, urlsplit

import sqlalchemy as sa
from alembic import context
from nodvard_deck.config import get_settings, legacy_env_blocking, legacy_env_refusal
from nodvard_deck.ext.discovery import scan_directory
from nodvard_deck.ext.tables import TABLE_OWNERS_KEY, UNRESOLVED_TABLE_OWNER
from nodvard_deck.migrate import RETIRED_PROXMOX_APPROVAL_REVISION
from nodvard_deck.models import Base, Setting
from sqlalchemy import inspect, pool, select
from sqlalchemy.engine import Connection
from sqlalchemy.ext.asyncio import async_engine_from_config

config = context.config

if config.config_file_name is not None:
    fileConfig(config.config_file_name)

target_metadata = Base.metadata

_FTS5_CREATE = re.compile(
    r'''^\s*CREATE\s+VIRTUAL\s+TABLE\s+((?:"[^"]+"|`[^`]+`|\[[^\]]+\]|[a-z0-9_]+)\s+USING\s+FTS5\s*\()''',
    re.IGNORECASE | re.ASCII,
)
_FTS5_SHADOW_SUFFIXES = ("config", "content", "data", "docsize", "idx")
_FTS5_TOKEN = re.compile(
    r"""(?P<comment>--[^\n]*|/\*[\s\S]*?\*/)|"(?:[^"]|"")*"|'(?:[^']|'')*'|`(?:[^`]|``)*`|\[[^\]]*\]|[\w$]+|[^\s]"""
)

_settings = get_settings()
if _blocked := legacy_env_blocking():
    raise RuntimeError(legacy_env_refusal(_blocked))
_settings.ensure_data_dir()  # sqlite muss das Zielverzeichnis vorfinden
config.set_main_option("sqlalchemy.url", _settings.database_url)


def _canonical_endpoint(url: SplitResult) -> str:
    userinfo, at, authority = url.netloc.rpartition("@")
    if authority.startswith("["):
        address, bracket, port = authority.partition("]")
        host, percent, zone = address.partition("%")
        authority = host.lower() + percent + zone + bracket + port
    else:
        host, colon, port = authority.partition(":")
        authority = host.lower() + colon + port
    return sha256(url._replace(netloc=userinfo + at + authority).geturl().encode()).hexdigest()


def _backfill_proxmox_guest_approvals(db: Connection) -> None:
    extensions = sa.table("extensions", sa.column("id"), sa.column("settings", sa.JSON))
    settings = db.scalar(sa.select(extensions.c.settings).where(extensions.c.id == "proxmox"))
    connections = settings.get("connections") if isinstance(settings, dict) else None
    if not isinstance(connections, list):
        return
    endpoints = {}
    for connection in connections:
        if not isinstance(connection, dict):
            continue
        name, url = connection.get("name"), connection.get("base_url")
        if not isinstance(name, str) or not name or not isinstance(url, str):
            continue
        url = url.rstrip("/")
        try:
            parsed = urlsplit(url)
            if not parsed.hostname:
                continue
            canonical = _canonical_endpoint(parsed)
        except ValueError:
            continue
        endpoints[name, sha256(url.encode()).hexdigest()] = canonical
    if not endpoints:
        return

    hosts = sa.table("hosts", sa.column("id"), sa.column("provider_ext_id"), sa.column("metadata", sa.JSON))
    rows = db.execute(sa.select(hosts.c.id, hosts.c.metadata).where(hosts.c.provider_ext_id == "proxmox")).all()
    for host_id, metadata in rows:
        if not isinstance(metadata, dict) or metadata.get("reachability_endpoint_canonical"):
            continue
        name, saved = metadata.get("connection"), metadata.get("reachability_endpoint")
        if not isinstance(name, str) or not isinstance(saved, str):
            continue
        if canonical := endpoints.get((name, saved)):
            db.execute(hosts.update().where(hosts.c.id == host_id).values(
                metadata={**metadata, "reachability_endpoint_canonical": canonical},
            ))


def run_migrations_offline() -> None:
    url = config.get_main_option("sqlalchemy.url")
    context.configure(
        url=url,
        target_metadata=target_metadata,
        literal_binds=True,
        dialect_opts={"paramstyle": "named"},
    )
    with context.begin_transaction():
        context.run_migrations()


def _fts5_definition(sql: str) -> str | None:
    match = _FTS5_CREATE.match(sql)
    if match is None:
        return None
    # SQLite vereinheitlicht den CREATE-Kopf und lässt das abschließende Semikolon weg.
    return sql[match.start(1):].rstrip().removesuffix(";").rstrip()


def _fts5_shadow_suffixes(definition: str) -> set[str]:
    tokens = [match[0] for match in _FTS5_TOKEN.finditer(definition) if match["comment"] is None]
    suffixes = set(_FTS5_SHADOW_SUFFIXES)
    columnsize = "1"
    for i, token in enumerate(tokens):
        if token != "=" or i == 0 or i + 1 == len(tokens):
            continue
        option = tokens[i - 1].strip("'\"`[]").lower()
        if option == "content":
            suffixes.discard("content")
        elif option == "columnsize":
            # Bei mehrfacher Angabe verwendet FTS5 den letzten Wert.
            columnsize = tokens[i + 1].strip("'\"`[]")
    if columnsize == "0":
        suffixes.discard("docsize")
    return suffixes


def _existing_fts5_tables(connection: Connection) -> dict[str, set[str]]:
    if connection.dialect.name != "sqlite":
        return {}
    rows = connection.exec_driver_sql(
        "SELECT name, sql FROM main.sqlite_master WHERE type = 'table' AND sql LIKE 'CREATE VIRTUAL TABLE %'"
    )
    definitions = {name: definition for name, sql in rows if (definition := _fts5_definition(sql)) is not None}
    if not definitions:
        return {}

    table_list = connection.exec_driver_sql("PRAGMA main.table_list")
    if not table_list.returns_rows:
        return {}
    types = {row.name: row.type for row in table_list}
    tables = {}
    for name, definition in definitions.items():
        if types.get(name) != "virtual":
            continue
        # SQLite meldet auch eine fremde Tabelle mit passendem Suffix als Schattentabelle.
        tables[definition] = {name} | {
            shadow for suffix in _fts5_shadow_suffixes(definition)
            if types.get(shadow := f"{name}_{suffix}") == "shadow"
        }
    return tables


def _declared_tables(path: Path, fts5_tables: dict[str, set[str]]) -> set[str]:
    """Liest direkte Tabellenanlagen mit festem Namen aus der Upgrade-Funktion."""
    tree = ast.parse(path.read_bytes())
    upgrade = next(
        (node for node in tree.body if isinstance(node, ast.FunctionDef) and node.name == "upgrade"),
        None,
    )
    if upgrade is None:
        return set()

    writes = Counter(
        node.id for node in ast.walk(tree) if isinstance(node, ast.Name) and isinstance(node.ctx, (ast.Store, ast.Del))
    )
    constants = {}
    for statement in tree.body:
        match statement:
            case ast.Assign(targets=[ast.Name(id=name)], value=ast.Constant(value=str() as value)) if writes[name] == 1:
                constants[name] = value

    tables = set()
    for statement in upgrade.body:
        match statement:
            case ast.Expr(value=ast.Call(
                func=ast.Attribute(value=ast.Name(id="op"), attr="create_table"),
                args=[table, *_], keywords=keywords,
            )) if all(keyword.arg not in (None, "if_not_exists") for keyword in keywords):
                match table:
                    case ast.Constant(value=str() as name):
                        tables.add(name)
                    case ast.Name(id=name) if name in constants:
                        tables.add(constants[name])
            case ast.Expr(value=ast.Call(
                func=ast.Attribute(value=ast.Name(id="op"), attr="execute"),
                args=[sql], keywords=[],
            )):
                match sql:
                    case ast.Constant(value=str() as statement_sql):
                        pass
                    case ast.Name(id=name) if name in constants:
                        statement_sql = constants[name]
                    case _:
                        continue
                if (definition := _fts5_definition(statement_sql)) is not None:
                    tables.update(fts5_tables.get(definition, ()))
    return tables


def _backfill_table_owners(
    connection: Connection, tables: set[str], owners: dict[str, str], prefixes_by_directory: dict[Path, tuple[str, ...]],
) -> None:
    missing = {table for table in tables - owners.keys() if table.startswith("ext_")}
    if not missing:
        return
    fts5_tables = _existing_fts5_tables(connection)
    migration = context.get_context()
    candidates: dict[str, set[str]] = defaultdict(set)
    for revision in migration.script.iterate_revisions(migration.get_current_heads(), "base"):
        path = Path(revision.path).resolve()
        prefixes = prefixes_by_directory.get(path.parents[2], ())
        if prefixes:
            for table in _declared_tables(path, fts5_tables) & missing:
                prefix = max((p for p in prefixes if table.startswith(p)), key=len, default=None)
                if prefix is not None:
                    candidates[table].add(prefix)
    owners.update({
        table: next(iter(prefixes)) if len(prefixes) == 1 else UNRESOLVED_TABLE_OWNER
        for table, prefixes in candidates.items()
    })


def do_run_migrations(connection: Connection) -> None:
    backfill = config.attributes.get("backfill_proxmox_guest_approvals")
    repo = Path(config.get_main_option("script_location")).resolve().parents[1]
    prefixes_by_directory = {
        ext.source_path.resolve(): ext.manifest.table_prefixes
        for ext in scan_directory(repo / "extensions") if ext.ok and ext.manifest is not None
    }

    with connection.begin():
        # SQLite muss auch DDL und die Herkunft der Tabellen gemeinsam zurückrollen können.
        if connection.dialect.name == "sqlite":
            connection.exec_driver_sql("BEGIN")
        tables = set(inspect(connection).get_table_names())
        if backfill and "alembic_version" in tables:
            # Die Gastfreigaben bleiben erhalten, die Revision hat kein eigenes Schema.
            version = sa.table("alembic_version", sa.column("version_num"))
            connection.execute(version.delete().where(version.c.version_num == RETIRED_PROXMOX_APPROVAL_REVISION))
        settings = Setting.__table__
        key = {"key": TABLE_OWNERS_KEY, "scope": "global", "user_id": ""}
        condition = (settings.c.key == key["key"]) & (settings.c.scope == key["scope"]) & (settings.c.user_id == key["user_id"])
        stored = connection.execute(select(settings.c.value).where(condition)).first() if "settings" in tables else None
        value = stored.value.get("value") if stored is not None and isinstance(stored.value, dict) else None
        owners = dict(value) if isinstance(value, dict) else {}
        previous_owners = owners.copy()

        def remember_tables(*, step, **_kwargs) -> None:
            nonlocal tables
            current = set(inspect(connection).get_table_names())
            for name in tables - current:
                owners.pop(name, None)
            if step.is_migration:
                revision = step.revision_map.get_revision(step.up_revision_id)
                directory = Path(revision.path).resolve().parents[2]
                prefixes = prefixes_by_directory.get(directory, ())
                for name in current - tables:
                    prefix = max((p for p in prefixes if name.startswith(p)), key=len, default=None)
                    if prefix is not None:
                        owners[name] = prefix
            tables = current

        context.configure(connection=connection, target_metadata=target_metadata, on_version_apply=remember_tables)
        context.run_migrations()
        _backfill_table_owners(connection, tables, owners, prefixes_by_directory)
        if owners != previous_owners and "settings" in tables:
            if stored is None:
                connection.execute(settings.insert().values(**key, value={"value": owners}))
            else:
                connection.execute(settings.update().where(condition).values(value={"value": owners}))
        if backfill:
            _backfill_proxmox_guest_approvals(connection)


async def run_migrations_online() -> None:
    connectable = async_engine_from_config(
        config.get_section(config.config_ini_section, {}),
        prefix="sqlalchemy.",
        poolclass=pool.NullPool,
    )

    async with connectable.connect() as connection:
        await connection.run_sync(do_run_migrations)

    await connectable.dispose()


if context.is_offline_mode():
    run_migrations_offline()
else:
    asyncio.run(run_migrations_online())
