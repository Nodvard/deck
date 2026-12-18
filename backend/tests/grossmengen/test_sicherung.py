from __future__ import annotations

import hashlib
import io
import json
import sqlite3
from contextlib import closing
from dataclasses import replace
from datetime import UTC, datetime
from pathlib import Path
from unittest.mock import Mock

from nodvard_deck import boot
from nodvard_deck.core.backup import container, restore, snapshot
from nodvard_deck.core.backup import format as fmt
from nodvard_deck.models import Host
from nodvard_deck.services.backups import sources_for
from nodvard_deck.version import __version__
from restore_helpers import REPO_ROOT, current_heads, fill_live, make_layout, settings_for


def _digest(path):
    return hashlib.sha256(path.read_bytes()).hexdigest()


def _database(path):
    with closing(sqlite3.connect(path)) as db:
        assert db.execute("PRAGMA integrity_check").fetchall() == [("ok",)]
        return list(db.iterdump())


async def test_grosses_backup_wiederherstellen(file_db, tmp_path, monkeypatch):
    monkeypatch.syspath_prepend(str(Path(__file__).resolve().parents[3] / "extensions/shield/src"))
    from nodvard_deck_ext_shield.models import Base, FindingRecord

    async with file_db() as db:
        connection = await db.connection()
        await connection.run_sync(Base.metadata.create_all)
        db.add_all([Host(id=f"h{i:03}", name=f"server-{i:03}", address=f"192.0.2.{i + 1}") for i in range(50)])
        db.add_all([Host(id=f"g{i:03}", name=f"gast-{i:03}", address="", kind="vm" if i % 2 == 0 else "lxc",
                         provider_ext_id="proxmox", provider_ref=f"test/qemu/pve/{i + 100}") for i in range(500)])
        db.add_all([FindingRecord(id=f"fund-{i:05}", host_id=f"h{i % 50:03}", host_name=f"server-{i % 50:03}",
                                  path=f"/daten/datei-{i:06}.txt", signature="Test.Signature", status="detected",
                                  detected_at=datetime(2026, 12, 1, tzinfo=UTC)) for i in range(5000)])
        await db.commit()

    source = replace(make_layout(tmp_path / "quelle"), db_path=tmp_path / "lattice-file.db")
    data = source.ext_dir / "grossmengen"
    files = data / "dateien"
    files.mkdir(parents=True)
    expected = {}
    for i in range(100_000):
        path = files / f"datei-{i:06}.txt"
        content = f"Inhalt {i}\n".encode()
        path.write_bytes(content)
        expected[path.relative_to(data).as_posix()] = hashlib.sha256(content).hexdigest()
    for name, count in (("container", 2000), ("pakete", 10_000), ("backup-verlauf", 10_000)):
        path = data / f"{name}.json"
        path.write_text(json.dumps([{"id": f"{name}-{i}", "host_id": f"h{i % 50:03}"} for i in range(count)]),
                        encoding="utf-8")
        expected[path.name] = _digest(path)

    heads = current_heads()
    with closing(sqlite3.connect(source.db_path)) as db, db:
        db.execute("CREATE TABLE alembic_version (version_num VARCHAR(32) PRIMARY KEY)")
        db.executemany("INSERT INTO alembic_version VALUES (?)", [(head,) for head in heads])
    before = _database(source.db_path)
    header = fmt.build_header(created_at=datetime(2026, 12, 1, tzinfo=UTC), app_version=__version__, mode="passwort")
    output = io.BytesIO()
    container.write_backup(output, header=header,
                           sources=sources_for(settings_for(source), include_runs=False),
                           tmp_dir=tmp_path, encrypt=container.encryptor_for_password("grossmengen-passwort", log_n=10),
                           build=None, instance_id="grossmengen", jwt_from_env=False, extensions_dir=None)
    upload = tmp_path / "grossmengen.ndbak"
    upload.write_bytes(output.getvalue())
    layout = make_layout(tmp_path / "ziel")
    fill_live(layout, sidecars=False)
    restore_id = restore.new_id()
    staged = restore.stage_backup(upload, "grossmengen-passwort",
                                  layout.restore_dir / restore_id / restore.STAGING_NAME, layout=layout,
                                  limits=snapshot.ExtractLimits(restore.DEFAULT_MAX_ENTRIES, 1024**3, 128 * 1024**2),
                                  known=set(heads), current_version=__version__, current_instance_id="grossmengen",
                                  has_accounts=True)
    assert staged.summary["hosts"] == 550
    assert set(staged.files) == {"db/lattice.db", *(f"files/ext/grossmengen/{name}" for name in expected)}
    restore.write_pending(layout, restore_id=restore_id, source="cli", actor={"label": "Großmengentest"},
                          sign_out_all=False, staged=staged)
    settings = settings_for(layout)
    monkeypatch.chdir(REPO_ROOT)
    monkeypatch.setattr(boot, "get_settings", lambda: settings)
    migration = Mock()
    monkeypatch.setattr(boot, "_run_migration", migration)
    assert boot.main() == boot.EXIT_OK
    migration.assert_called_once_with()
    result = restore.read_result(layout)
    assert result["ok"] is True and result["id"] == restore_id
    assert not restore.pending_exists(layout)
    assert _database(layout.db_path) == before
    root = layout.ext_dir / "grossmengen"
    actual = {path.relative_to(root).as_posix(): _digest(path) for path in root.rglob("*") if path.is_file()}
    assert actual == expected
    assert len(actual) == 100_003
