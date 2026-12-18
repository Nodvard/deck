"""Waechter-Vorlagen (watch_templates.py): Upload-Ordner auf den Servern finden (nur lesend) und mit einem Klick zum
Echtzeit-Waechter hinzufuegen."""

from __future__ import annotations

import subprocess
import sys
from base64 import b64encode
from pathlib import Path
from types import SimpleNamespace

import httpx
import pytest
from exec_gate_helpers import ReadingExec
from fastapi import FastAPI
from nodvard_sdk import Actor

EXT_SRC = Path(__file__).resolve().parents[2] / "extensions" / "shield" / "src"


@pytest.fixture
def wt(monkeypatch):
    monkeypatch.syspath_prepend(str(EXT_SRC))
    from nodvard_deck_ext_shield import watch_templates

    yield watch_templates
    for name in list(sys.modules):
        if name.startswith("nodvard_deck_ext_shield"):
            del sys.modules[name]


OUTPUT = """@@samba
[global]
   path = /srv/global-gilt-nicht
[familie]
   path = /srv/samba/familie
[home]
   Path = /home/%U
[wurzel]
   path = /
[leer]
   path = "/srv/samba/mit leer"
[printers]
   path = /var/spool/samba
[alt]
   directory = /srv/alt
@@nfs
/srv/nfs/backup 10.0.0.0/24(rw,sync)
/srv/samba/familie *(ro)
"/srv/nfs/mit leer" 10.0.0.1(rw)
/srv/nfs/oct\\040space *(ro)
@@nextcloud
/var/www/nextcloud-data
/var/lib/docker/volumes/nextcloud_data/_data/data
/srv/../etc
@@end
"""


def test_detection_with_shell_control_sequences(wt):
    output = "Willkommen\n\x1b[0m" + OUTPUT.replace("@@end", "\x1b[0m@@end")
    assert wt.parse_detection(output) == wt.parse_detection(OUTPUT)


def test_detection_does_not_rewrite_paths_with_control_sequences(wt):
    output = (
        "\x1b[0m@@samba\n[share]\npath = /srv/sam\x1b[0mba\n"
        "@@nfs\n/srv/n\x1b[0mfs *(rw)\n"
        "@@nextcloud\n/srv/next\x1b[0mcloud\n/srv/normal\n\x1b[0m@@end\n"
    )
    assert wt.parse_detection(output) == ([("nextcloud", "/srv/normal")], True)


@pytest.mark.asyncio
async def test_detection_omits_invalid_utf8_and_keeps_a_literal_replacement_character(wt):
    output = b"@@nextcloud\n/srv/daten-\xff\n/srv/daten-\xef\xbf\xbd\n/srv/g\xc3\xbcltig\n@@end\n"
    ctx = _ctx({}, {"h1": output})
    result = await wt.find_templates(ctx, _Defender([_host("h1", "nas")]))
    assert result["errors"] == []
    assert [entry["path"] for entry in result["suggestions"]] == ["/srv/daten-\ufffd", "/srv/gültig"]


@pytest.mark.asyncio
async def test_nfs_octal_escapes_are_decoded_as_utf8_bytes(wt):
    output = rb"""@@nfs
/srv/ungueltig-\233 *(ro)
/srv/g\303\274ltig *(rw)
/srv/ausserhalb-\400 *(ro)
/srv/steuerzeichen\015 *(ro)
/srv/leerzeichen\040 *(ro)
@@end
"""
    ctx = _ctx({}, {"h1": output})
    result = await wt.find_templates(ctx, _Defender([_host("h1", "nas")]))
    assert result["errors"] == []
    assert [entry["path"] for entry in result["suggestions"]] == ["/srv/gültig"]


def test_detection_output_becomes_clean_folders_per_kind(wt):
    found, complete = wt.parse_detection(OUTPUT)
    assert complete
    assert found == [
        ("samba", "/srv/samba/familie"),
        ("samba", "/srv/samba/mit leer"),
        ("samba", "/srv/alt"),
        ("nfs", "/srv/nfs/backup"),
        ("nfs", "/srv/samba/familie"),
        ("nfs", "/srv/nfs/mit leer"),
        ("nfs", "/srv/nfs/oct space"),
        ("nextcloud", "/var/www/nextcloud-data"),
        ("nextcloud", "/var/lib/docker/volumes/nextcloud_data/_data/data"),
    ]
    assert wt.parse_detection("/vor/dem/ersten/marker\n@@unbekannt\n/srv/x\n@@end\n") == ([], True)


def test_a_cut_off_answer_is_marked_incomplete(wt):
    found, complete = wt.parse_detection("@@samba\n[a]\npath = /srv/a\n@@nfs\n")
    assert found == [("samba", "/srv/a")] and complete is False


def test_a_broken_quoted_export_line_suggests_nothing(wt):
    assert wt.parse_detection('@@nfs\n"/srv/halb 10.0.0.1(rw)\n@@end\n') == ([], True)


@pytest.mark.parametrize(("raw", "expected"), [
    ("/srv/share/", "/srv/share"),
    ("  /srv//share  ", "/srv/share"),
    ("relativ/pfad", None),
    ("/home/%U", None),
    ("/", None),
    ("/etc", None),
    ("/var/lib/docker", None),
    ("/srv/../etc", None),
    ("/srv/a\tb", None),
    ("/proc/1", None),
    ("/sys/kernel", None),
    ("/run/user/1000", None),
    ("/boot/efi", None),
    ("/devel", "/devel"),
])
def test_clean_path(wt, raw, expected):
    assert wt.clean_path(raw) == expected


def test_covered_by_finds_the_folder_itself_or_a_parent(wt):
    watched = ["/home", "/srv/samba/familie/", "/opt"]
    assert wt.covered_by("/home/nico/Downloads", watched) == "/home"
    assert wt.covered_by("/srv/samba/familie", watched) == "/srv/samba/familie"
    assert wt.covered_by("/srv/samba/familie2", watched) is None
    assert wt.covered_by("/homes", watched) is None


def test_the_detection_only_reads(wt):
    script = wt.DETECT_SCRIPT
    for forbidden in (" rm ", "mv ", "tee ", "chmod", "chown", "> /", ">/", ">>", "sed -i", "dd "):
        assert forbidden not in script.replace("2>/dev/null", ""), forbidden
    assert 'U=$(id -u 2>/dev/null)' in wt.detect_command()
    assert 'if [ "$U" = 0 ]' in wt.detect_command()
    assert "sudo -n" in wt.detect_command() and "exit 126" not in wt.detect_command()  # ohne root: als normaler Benutzer


def _run_detection(wt, tmp_path: Path, files: dict[str, str]) -> str:
    script = "id() { echo 0; }\n" + wt.detect_command()
    for real in ("/etc/samba/smb.conf", "/etc/exports", "/var/www/nextcloud/config/config.php",
                 "/var/www/html/nextcloud/config/config.php", "/var/www/html/config/config.php", "/var/lib/docker/volumes"):
        script = script.replace(real, str(tmp_path / real.lstrip("/")))
    for rel, content in files.items():
        target = tmp_path / rel.lstrip("/")
        if content == "<dir>":
            target.mkdir(parents=True, exist_ok=True)
        else:
            target.parent.mkdir(parents=True, exist_ok=True)
            target.write_text(content)
    return subprocess.run(["sh", "-c", script], capture_output=True, text=True, timeout=20, check=True).stdout


@pytest.mark.skipif(sys.platform == "win32", reason="braucht eine POSIX-Shell")
def test_the_script_reads_real_files_correctly(wt, tmp_path):
    vol = "/var/lib/docker/volumes"
    out = _run_detection(wt, tmp_path, {
        "/etc/samba/smb.conf": (
            "[global]\n  workgroup = WG\n; path = /auskommentiert\n# path = /auch\n"
            "[Daten]\n\tPath = /srv/daten\n[printers]\n  path = /var/spool/samba\n[alt]\n directory=/srv/alt\n"
        ),
        "/etc/exports": '# Kommentar\n\n/srv/nfs 10.0.0.0/24(rw)\n"/srv/nfs/mit leer" *(ro)\n/srv/oct\\040x *(ro)\n',
        "/var/www/nextcloud/config/config.php": (
            "<?php\n$CONFIG = array (\n  // 'datadirectory' => '/alt',\n  'datadirectory' => '/mnt/ncdata',\n);\n"
        ),
        f"{vol}/nextcloud_html/_data/data/appdata_oc1": "<dir>",
        f"{vol}/nextcloud_aio_nextcloud_data/_data/appdata_oc2": "<dir>",
        f"{vol}/nextcloud_leer/_data/data": "<dir>",
        f"{vol}/anderes/_data/appdata_x": "<dir>",
    })
    found, complete = wt._parse_ssh_detection(out)
    assert complete
    volumes = str(tmp_path / vol.lstrip("/"))
    assert found == [
        ("samba", "/srv/daten"),
        ("samba", "/srv/alt"),
        ("nfs", "/srv/nfs"),
        ("nfs", "/srv/nfs/mit leer"),
        ("nfs", "/srv/oct x"),
        ("nextcloud", "/mnt/ncdata"),
        ("nextcloud", f"{volumes}/nextcloud_aio_nextcloud_data/_data"),
        ("nextcloud", f"{volumes}/nextcloud_html/_data/data"),
    ]


@pytest.mark.skipif(sys.platform == "win32", reason="braucht eine POSIX-Shell")
def test_the_script_without_samba_nfs_or_nextcloud_says_nothing_but_finishes(wt, tmp_path):
    assert wt._parse_ssh_detection(_run_detection(wt, tmp_path, {})) == ([], True)


class _Settings:
    def __init__(self, value: dict) -> None:
        self.value = value

    async def get(self) -> dict:
        return dict(self.value)

    async def set(self, value: dict) -> None:
        self.value = dict(value)


def _host(host_id: str, name: str) -> SimpleNamespace:
    return SimpleNamespace(id=host_id, name=name, display_name=None)


def _ctx(settings: dict, outputs: dict[str, str | bytes | Exception], *, stdout_limit: int | None = None) -> SimpleNamespace:
    calls: list[str] = []
    audit: list[dict] = []

    async def run(host, command, timeout_s=60):
        calls.append(command)
        result = outputs[host.id]
        if isinstance(result, Exception):
            raise result
        raw = result.encode("utf-8") if isinstance(result, str) else result
        stdout = f"Willkommen\n@@templates={b64encode(raw).decode('ascii')}\n"
        return SimpleNamespace(exit_code=0, stdout=stdout[:stdout_limit], stderr="", duration_ms=1)

    async def log(**kwargs):
        audit.append(kwargs)

    return SimpleNamespace(
        settings=_Settings(settings), exec=ReadingExec(ext_id="shield", run=run), calls=calls, audit_entries=audit,
        audit=SimpleNamespace(log=log), api=SimpleNamespace(current_actor=lambda: Actor.user("u1", "nico")),
    )


class _Defender:
    def __init__(self, hosts) -> None:
        self._hosts = hosts

    async def target_hosts(self):
        return self._hosts


@pytest.mark.asyncio
async def test_find_templates_merges_servers_and_names_the_unreachable(wt):
    ctx = _ctx({"watch_paths": ["/home", "/srv/nfs"]}, {
        "h1": OUTPUT,
        "h2": "@@samba\n[f]\npath = /srv/samba/familie\n@@nfs\n@@nextcloud\n@@end\n",
        "h3": OSError("weg"),
    })
    result = await wt.find_templates(ctx, _Defender([_host("h1", "nas"), _host("h2", "pi"), _host("h3", "aus")]))
    by_path = {s["path"]: s for s in result["suggestions"]}
    assert by_path["/srv/samba/familie"]["hosts"] == ["nas", "pi"]
    assert by_path["/srv/samba/familie"]["kinds"] == ["samba", "nfs"]
    assert by_path["/srv/nfs/backup"]["covered_by"] == "/srv/nfs"
    covered = [s["covered_by"] is not None for s in result["suggestions"]]
    assert covered == sorted(covered) and covered[-1], "schon ueberwachte stehen hinten"
    assert result["errors"] == ["aus: keine Antwort (nicht erreichbar, kein Zugang oder Zeitlimit), dort wurde nicht gesucht."]
    assert result["watch_paths"] == ["/home", "/srv/nfs"]
    assert all(c == wt.detect_command() for c in ctx.calls)


@pytest.mark.asyncio
async def test_without_own_setting_the_defaults_count(wt):
    ctx = _ctx({}, {"h1": "@@samba\n[f]\npath = /home/familie\n@@end\n"})
    result = await wt.find_templates(ctx, _Defender([_host("h1", "nas")]))
    assert result["suggestions"][0]["covered_by"] == "/home"
    assert result["watch_paths"] == wt.av.WATCH_PATHS


@pytest.mark.asyncio
async def test_suggestions_in_excluded_folders_are_marked_and_cannot_be_added(wt):
    ctx = _ctx({"exclude_paths": ["/srv/medien/*"]}, {"h1": "@@nfs\n/srv/medien/upload *(rw)\n/srv/anders *(rw)\n@@end\n"})
    result = await wt.find_templates(ctx, _Defender([_host("h1", "nas")]))
    assert [(s["path"], s["excluded_by"]) for s in result["suggestions"]] == [("/srv/anders", None), ("/srv/medien/upload", "/srv/medien")]
    async with await _client(wt, ctx) as client:
        r = await client.post("/defender/watch-paths", json={"path": "/srv/medien/upload"})
        assert r.status_code == 409 and "ausgenommenen Ordner (/srv/medien)" in r.json()["detail"]
    assert "watch_paths" not in ctx.settings.value and ctx.audit_entries == []


@pytest.mark.asyncio
async def test_a_cut_off_answer_is_named(wt):
    ctx = _ctx({}, {"h1": "@@samba\n[a]\npath = /srv/a\n"})
    result = await wt.find_templates(ctx, _Defender([_host("h1", "nas")]))
    assert result["errors"] == ["nas: Antwort unvollständig, dort fehlt vielleicht etwas."]
    assert result["suggestions"][0]["path"] == "/srv/a"


@pytest.mark.asyncio
@pytest.mark.parametrize("remainder", range(4))
async def test_cut_base64_keeps_only_complete_paths(wt, remainder):
    partial = b"@@nextcloud\n/srv/daten\n/srv/weit"
    output = partial + b"erer-ordner\n@@end\n"
    limit = len("Willkommen\n@@templates=") + len(b64encode(partial)) + remainder
    ctx = _ctx({}, {"h1": output}, stdout_limit=limit)

    result = await wt.find_templates(ctx, _Defender([_host("h1", "nas")]))

    assert result["errors"] == ["nas: Antwort unvollständig, dort fehlt vielleicht etwas."]
    assert [entry["path"] for entry in result["suggestions"]] == ["/srv/daten"]


@pytest.mark.asyncio
@pytest.mark.parametrize("path", ["/srv/a", "/srv/ab"])
async def test_cut_base64_preserves_newline_from_a_partial_group(wt, path):
    complete = f"@@nextcloud\n{path}\n".encode()
    output = complete + b"/srv/weiterer-ordner\n@@end\n"
    limit = len("Willkommen\n@@templates=") + len(b64encode(complete).rstrip(b"="))
    ctx = _ctx({}, {"h1": output}, stdout_limit=limit)

    result = await wt.find_templates(ctx, _Defender([_host("h1", "nas")]))

    assert result["errors"] == ["nas: Antwort unvollständig, dort fehlt vielleicht etwas."]
    assert [entry["path"] for entry in result["suggestions"]] == [path]


async def _client(wt, ctx) -> httpx.AsyncClient:
    app = FastAPI()
    read, change = wt.build_routers(ctx, _Defender([]))
    app.include_router(read)
    app.include_router(change)
    return httpx.AsyncClient(transport=httpx.ASGITransport(app=app), base_url="http://test")


@pytest.mark.asyncio
async def test_adding_a_folder_appends_it_once_and_writes_the_log(wt):
    ctx = _ctx({"realtime_enabled": True}, {})
    async with await _client(wt, ctx) as client:
        r = await client.post("/defender/watch-paths", json={"path": "/srv/samba/familie/"})
        assert r.status_code == 200, r.text
        assert r.json() == {"added": True, "covered_by": None, "watch_paths": [*wt.av.WATCH_PATHS, "/srv/samba/familie"]}
        assert ctx.settings.value["watch_paths"][-1] == "/srv/samba/familie"
        assert ctx.settings.value["realtime_enabled"] is True, "andere Einstellungen bleiben"
        assert ctx.audit_entries[0]["action"] == "shield.watch_path_added"
        assert ctx.audit_entries[0]["detail"] == {"path": "/srv/samba/familie"}

        again = await client.post("/defender/watch-paths", json={"path": "/srv/samba/familie/unter"})
        assert again.json()["added"] is False and again.json()["covered_by"] == "/srv/samba/familie"
        assert len(ctx.audit_entries) == 1

        for bad in ("relativ", "/etc", "/", "/home/%U", "/srv/../etc"):
            assert (await client.post("/defender/watch-paths", json={"path": bad})).status_code == 400, bad
        assert ctx.settings.value["watch_paths"].count("/srv/samba/familie") == 1
