"""Ein Dokument, das vor dem Update unter ./data/ext lag, bleibt nach dem Update abrufbar."""

from __future__ import annotations

import sys
from pathlib import Path

import pytest
from nodvard_deck.services import extensions as extensions_service

from extension_test_support import enable_module

EXTENSIONS = Path(__file__).resolve().parents[2] / "extensions"
DOC_ID = "4d1c2b3a-0000-4000-8000-00000000abcd"
CONTENT = b"\x89PNG\r\n\x1a\n alte Rechnung"


@pytest.fixture(autouse=True)
def _documents_on_path(monkeypatch):
    monkeypatch.syspath_prepend(str(EXTENSIONS / "documents" / "src"))
    yield
    for name in list(sys.modules):
        if name.startswith("nodvard_deck_ext_"):
            del sys.modules[name]


@pytest.fixture
def workdir(tmp_path, monkeypatch):
    monkeypatch.delenv("NODVARD_DECK_DATA_DIR", raising=False)
    monkeypatch.delenv("NODVARD_DECK_EXT_DATA_DIR", raising=False)
    monkeypatch.chdir(tmp_path)
    old = tmp_path / "data" / "ext" / "documents" / "documents"
    old.mkdir(parents=True)
    (old / f"{DOC_ID}.png").write_bytes(CONTENT)
    return tmp_path


@pytest.fixture
def test_settings(workdir, request):
    from nodvard_deck.config import Settings

    data = workdir / "daten"
    new = data / "ext"
    new.mkdir(parents=True)
    if "." in request.param:
        (new / request.param).write_text("anders")
    else:
        (new / request.param).mkdir()
    return Settings(
        _env_file=None,
        env="dev",
        data_dir=data,
        database_url="sqlite+aiosqlite:///:memory:",
        master_key_path=data / "master.key",
        vault_keyring_path=data / "vault_keyring.json",
        jwt_secret_path=data / "jwt_secret.key",
        setup_code="TEST-CODE-2345",
        extensions_dir=EXTENSIONS,
        image_info_path=data / "image-info.json",
        updater_dir=data / "updater",
    )


@pytest.mark.parametrize("test_settings", ["leer", "abweichend.json"], indirect=True)
async def test_a_document_at_the_old_place_downloads_after_the_update(
    client, db_session, test_settings, workdir,
):
    from nodvard_deck_ext_documents.models import Base, Document

    new = workdir / "daten" / "ext"
    conn = await db_session.connection()
    await conn.run_sync(Base.metadata.create_all)
    db_session.add(Document(
        id=DOC_ID, filename=f"{DOC_ID}.png", original_filename="Rechnung.png", content_type="image/png",
        size_bytes=len(CONTENT), ocr_status="done",
    ))
    await db_session.commit()

    await extensions_service.discover_and_sync(db_session, test_settings)
    await client.post("/api/v1/auth/bootstrap", json={
        "username": "owner1", "password": "correct-horse-battery", "setup_code": "TEST-CODE-2345",
    })
    login = await client.post("/api/v1/auth/login", json={"username": "owner1", "password": "correct-horse-battery"})
    headers = {"Authorization": f"Bearer {login.json()['access_token']}"}
    enabled = await enable_module(client, "/api/v1/extensions/documents/enable", headers=headers)
    assert enabled.status_code == 200, enabled.text

    res = await client.get(f"/api/v1/ext/documents/documents/{DOC_ID}/download", headers=headers)
    assert res.status_code == 200, res.text
    assert res.content == CONTENT
    assert test_settings.ext_data_dir_moved_to() == workdir / "daten" / "ext"
    assert not (new / "documents").exists()
