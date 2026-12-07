"""Der Wächter `scripts/check_secret_lookalikes.py`: nichts im Repository sieht für einen Geheimnis-Scanner echt aus.

Die Beispiele entstehen zur Laufzeit aus Teilen, damit diese Datei selbst sauber bleibt.
"""

from __future__ import annotations

import importlib.util
import io
import subprocess
import sys
from pathlib import Path

import pytest

REPO_ROOT = Path(__file__).resolve().parents[2]
SCRIPT = REPO_ROOT / "scripts" / "check_secret_lookalikes.py"

_spec = importlib.util.spec_from_file_location("check_secret_lookalikes_script", SCRIPT)
guard = importlib.util.module_from_spec(_spec)
sys.modules["check_secret_lookalikes_script"] = guard
_spec.loader.exec_module(guard)

KIND = "OPENSSH " + "PRIVATE KEY"
KEY_BLOCK = f"-----BEGIN {KIND}-----\nAAAA\n-----END {KIND}-----"


def rules(text: str) -> list[str]:
    return [f.rule for f in guard.check_text("x.py", text)]


def test_the_repository_has_no_secret_lookalikes():
    findings = guard.find_violations()
    assert not findings, "\n" + "\n".join(f"  {f}" for f in findings)


@pytest.mark.parametrize(
    ("text", "rule"),
    [
        ("Authorization: Bear" + "er abcdef0123456789abcdef0123", "Bearer-Wert"),
        ("authorization: bear" + "er abcdef0123456789", "Bearer-Wert"),
        ("Authorization: Bas" + "ic dXNlcjpwYXNzd29yZDEyMw==", "Basic-Anmeldung"),
        ("token = 'gh" + "p_" + "A1b2C3d4" * 5 + "'", "GitHub-Token"),
        ("github" + "_pat_" + "A1b2C3d4" * 4, "GitHub-Token"),
        ("glp" + "at-" + "a1b2c3d4" * 3, "GitLab-Token"),
        ("AKI" + "A" + "ABCDEFGH12345678", "AWS-Schlüssel"),
        ("xo" + "xb-" + "1234567890-abcdef", "Slack-Token"),
        ("https://discord" + ".com/api/webhooks/" + "1234/abcdef", "Discord-Webhook"),
        ("https://discord" + ".com/api/v10/webhooks/" + "1234/abcdef", "Discord-Webhook"),
        ("https://hooks.slack" + ".com/workflows/" + "T0123/A0456/789", "Slack-Token"),
        ("np" + "m_" + "a1B2c3D4e5" * 3 + "F6g7H8", "npm-Token"),
        ("s" + "k-" + "a1B2c3D4" * 3, "API-Schlüssel"),
        ("sk" + "_live_" + "a1B2c3D4e5", "API-Schlüssel"),
        ("AI" + "za" + "A" * 35, "Google-Schlüssel"),
        ("ey" + "JhbGciOi.ey" + "JzdWIiOi.c2lnbmF0dXJl", "JWT"),
        ("gAAA" + "AA" + "B" * 40, "Fernet-Token"),
        ("AGE-SECRET-" + "KEY-1" + "Q" * 58, "age-Schlüssel"),
        ("t" + "k_" + "a1b2c3d4" * 3, "ntfy-Token"),
        ("PVEAPI" + "Token=root@pam!x=" + "0123abcd-4567-89ab", "Proxmox-Token"),
        ("postgresql" + "://admin:" + "geheim@db/deck", "Adresse mit Passwort"),
        ("mongodb+srv" + "://u:" + "pw@cluster", "Adresse mit Passwort"),
        ("postgresql+asyncpg" + "://deck:" + "geheim@db/deck", "Adresse mit Passwort"),
        ("mysql+pymysql" + "://root:" + "geheim@db", "Adresse mit Passwort"),
        ("redis" + "://:" + "geheim@cache:6379", "Adresse mit Passwort"),
        ("mssql+pyodbc" + "://sa:" + "geheim@db/deck", "Adresse mit Passwort"),
        ("oracle+cx_oracle" + "://scott:" + "geheim@db", "Adresse mit Passwort"),
        ("https" + "://nutzer:" + "geheim@nas.example.org:5001", "Adresse mit Passwort"),
    ],
)
def test_forms_that_scanners_report_are_found(text, rule):
    assert rules(text) == [rule]


def test_a_complete_private_key_is_found_but_not_the_header_alone():
    assert rules(f'pasted = "{KEY_BLOCK}"') == ["privater Schlüssel"]
    assert rules(f'pasted = """\n{KEY_BLOCK}\n"""') == ["privater Schlüssel"]
    assert rules(f'placeholder="-----BEGIN {KIND}-----"') == []


@pytest.mark.parametrize(
    "text",
    [
        'headers={"Authorization": f"Bear' + 'er {token}"}',
        "Bear" + "er kurz-0000",
        "postgres" + "://db/deck",
        "postgres" + "://u@db/x",
        'kind = "OPENSSH " + "PRIVATE KEY"',
        '"-----BEGIN OPENSSH " + "PRIVATE KEY-----"',
        "Basic Authentication mit Benutzer und Passwort",
        "Basic Authentifizierung mit Benutzer und Passwort",
        "volume = 'disk-usage-" + "sk-" + "a1b2c3d4e5f6g7h8i9j0'",
        "Fuer Postgres: postgresql+asyncpg" + "://<benutzer>:<passwort>@host/db",
        "PVEAPI" + "Token=lattice@pve!dashboard=HIER-DAS-GEHEIMNIS",
        "Bearer Authentifizierung mit Benutzer-Token",
        "postgresql" + "://deck:${DB_PASSWORD}@db/deck",
        "https" + "://nutzer:{passwort}@nas.example.org",
        "mysql" + "://root:%(pw)s@db",
        "http" + "://User:@Host:8443/",
        "npm_config_cache_directory_for_the_tests",
    ],
)
def test_composed_and_harmless_text_passes(text):
    assert rules(text) == []


def test_a_folder_is_searched_without_git(tmp_path):
    (tmp_path / "sub").mkdir()
    (tmp_path / "sub" / "leak.txt").write_text("x\n" + "AGE-SECRET-" + "KEY-1" + "Q" * 58 + "\n", encoding="utf-8")
    (tmp_path / ".git").mkdir()
    (tmp_path / ".git" / "leak.txt").write_text("redis" + "://:" + "geheim@cache\n", encoding="utf-8")
    assert guard.main([str(tmp_path)]) == 1
    findings = guard.find_violations(tmp_path, tracked=False)
    assert [(Path(f.path).as_posix(), f.line, f.rule) for f in findings] == [("sub/leak.txt", 2, "age-Schlüssel")]


def test_the_script_reports_findings_and_fails(tmp_path):
    subprocess.run(["git", "init", "-q", str(tmp_path)], check=True)
    (tmp_path / "leak.py").write_text("x = 'postgresql" + "://admin:" + "geheim@db/deck'\n", encoding="utf-8")
    subprocess.run(["git", "-C", str(tmp_path), "add", "leak.py"], check=True)
    findings = guard.find_violations(tmp_path)
    assert [(f.path, f.line, f.rule) for f in findings] == [("leak.py", 1, "Adresse mit Passwort")]


def test_findings_with_special_characters_print_on_a_windows_console(tmp_path, monkeypatch):
    (tmp_path / "Ablauf →.md").write_text("redis" + "://:" + "geheim@cache\n", encoding="utf-8")
    console = io.TextIOWrapper(io.BytesIO(), encoding="cp1252")
    monkeypatch.setattr(sys, "stdout", console)
    assert guard.main([str(tmp_path)]) == 1
    console.flush()
    assert b"Ablauf ?.md:1: Adresse mit Passwort\n" in console.buffer.getvalue().replace(b"\r\n", b"\n")


@pytest.mark.parametrize("name", [".env.example", "deploy/.env.deploy.example"])
def test_export_checks_contents_of_allowed_env_templates(tmp_path, name):
    target = tmp_path / name
    target.parent.mkdir(parents=True, exist_ok=True)
    target.write_text("gh" + "p_" + "A1b2C3d4" * 5, encoding="utf-8")

    findings = guard.find_export_violations(tmp_path, r"(?!)", r"(?!)", r"(^|/)\.env(?:\.[^/]+)?$")

    assert [(f.path, f.line, f.rule) for f in findings] == [(name, 1, "GitHub-Token")]


def test_export_output_masks_secret_paths_and_omits_raw_lines(tmp_path, capsys):
    fake_name = "gh" + "p_" + "A1b2C3d4" * 5
    fake_value = "glp" + "at-" + "B2c3D4e5" * 4
    secret_dir = tmp_path / "docs" / fake_name
    secret_dir.mkdir(parents=True)
    (secret_dir / "notizen.key").write_text("harmlos", encoding="utf-8")
    (tmp_path / "notizen.bin").write_bytes(f"Grüße\nPrivater Text {fake_value}\n".encode("utf-16-le"))

    assert guard.main(["--export", str(tmp_path), r"(?!)", r"(?!)", r"\.key$"]) == 1
    output, errors = capsys.readouterr()
    assert all(value not in output and value not in errors for value in (fake_name, fake_value, "Privater Text"))
    assert "docs/[verdeckt]:0: Mögliche Geheimnisse" in output
    assert "docs/[verdeckt]/notizen.key:0: Verbotene Dateien" in output
    assert "notizen.bin:2: GitLab-Token" in output


def test_export_output_masks_secrets_spanning_path_components(tmp_path, capsys):
    identifier = "1234567890"
    fake_value = "Beispielwert"
    target = tmp_path / ("discord" + ".com") / "api" / "webhooks" / identifier / fake_value
    target.parent.mkdir(parents=True)
    target.write_text("harmlos", encoding="utf-8")

    assert guard.main(["--export", str(tmp_path), r"(?!)", r"(?!)", r"(?!)"]) == 1
    output = capsys.readouterr().out
    assert identifier not in output and fake_value not in output
    assert "[verdeckt]:0: Mögliche Geheimnisse" in output


@pytest.mark.parametrize("encoding", ["utf-16-le", "utf-16-be"])
def test_export_decodes_utf16_text_at_unaligned_offsets(encoding):
    text = "Grüße aus dem Archiv"
    data = b"\x01" + text.encode(encoding)

    assert text in guard.export_texts(data)


@pytest.mark.parametrize("encoding", ["utf-32-le", "utf-32-be"])
@pytest.mark.parametrize("offset", [1, 2, 3])
def test_export_finds_utf32_text_at_unaligned_offsets(tmp_path, encoding, offset):
    target = tmp_path / "notizen.bin"
    target.write_bytes(b"\xff" * offset + "\nSuchbegriff\n".encode(encoding) + b"\xff")

    findings = guard.find_export_violations(tmp_path, r"\bSuchbegriff\b", r"(?!)", r"(?!)")

    assert any((f.path, f.line, f.rule) == (target.name, 2, "Persönliche Daten") for f in findings)


@pytest.mark.parametrize("operation", ["lstat", "read_bytes", "iterdir"])
def test_export_rejects_unreadable_paths(tmp_path, monkeypatch, capsys, operation):
    target = tmp_path / "notizen"
    if operation == "iterdir":
        target.mkdir()
    else:
        target.write_text("harmlos", encoding="utf-8")
    original = getattr(Path, operation)

    def denied(path, *args, **kwargs):
        if path == target:
            raise PermissionError(f"Zugriff verweigert: {target}")
        return original(path, *args, **kwargs)

    monkeypatch.setattr(Path, operation, denied)
    assert guard.main(["--export", str(tmp_path), r"(?!)", r"(?!)", r"(?!)"]) == 1
    output, errors = capsys.readouterr()
    assert "notizen:0: Nicht lesbar" in output
    assert str(target) not in output
    assert errors == ""


def test_export_keeps_the_license_exception_limited_to_tool_hints(tmp_path):
    target = tmp_path / "THIRD_PARTY_LICENSES"
    target.write_text("Werkzeughinweis\nPersönliche Daten\n" + "gh" + "p_" + "A1b2C3d4" * 5, encoding="utf-8")
    findings = guard.find_export_violations(tmp_path, "Persönliche Daten", "Werkzeughinweis", r"(?!)")
    assert {f.rule for f in findings} == {"Persönliche Daten", "GitHub-Token"}
