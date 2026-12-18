"""scripts/release.py: Bruchstuecke -> neue Version, Versionsnummern anheben.

Alle Tests laufen auf einer Kopie der echten Dateien in einem Temp-Ordner -- so wird
gleich mit geprueft, dass das Skript die echten Formate von pyproject.toml, package.json
und package-lock.json versteht.
"""

from __future__ import annotations

import importlib.util
import json
import shutil
import subprocess
import sys
import tomllib
from pathlib import Path
from zipfile import ZipFile

import pytest
from nodvard_deck import __version__, changelog

REPO_ROOT = Path(__file__).resolve().parents[2]

_spec = importlib.util.spec_from_file_location("nodvard_deck_release_script", REPO_ROOT / "scripts" / "release.py")
release = importlib.util.module_from_spec(_spec)
sys.modules["nodvard_deck_release_script"] = release  # dataclasses schlagen ihre Klasse hier nach
_spec.loader.exec_module(release)

BASE_VERSION = "0.4.0"

_COPIED = (
    "backend/src/nodvard_deck/version.py",
    "deploy/updater/nodvard_deck_updater/__init__.py",
    "deploy/nodvard-dock/compose.yml",
    "backend/pyproject.toml",
    "frontend/package.json",
    "frontend/package-lock.json",
    "deploy/pelican/Dockerfile",
    "deploy/pelican/egg-nodvard-deck.json",
    "docs/19-PELICAN.md",
    "docs/en/PELICAN.md",
)
# Ein Patch prüft, dass der Zweig `latest` nur der höchsten Version gibt.
_TOOLING = (".github/workflows/ci.yml", ".github/workflows/release.yml", "scripts/release_newest.py")


@pytest.fixture
def tree(tmp_path) -> release.Tree:
    root = tmp_path / "repo"
    for rel in _COPIED + _TOOLING:
        (root / rel).parent.mkdir(parents=True, exist_ok=True)
        shutil.copy(REPO_ROOT / rel, root / rel)
    shutil.copytree(REPO_ROOT / "backend/src/nodvard_deck/changelog/versions", root / "backend/src/nodvard_deck/changelog/versions")
    tree = release.Tree(root)
    # Die Tests gehen von Stand 0.4.0 aus: die Kopie wird dorthin zurueckgesetzt, damit sie
    # auch nach einem echten Release (0.5.0, ...) noch dasselbe pruefen.
    for path, text in release.bumped_files(tree, BASE_VERSION).items():
        release._write(path, text)
    for later in tree.versions_dir.glob("*.toml"):
        if release.parse_version(later.stem) > release.parse_version(BASE_VERSION):
            later.unlink()
    unreleased = root / "backend/src/nodvard_deck/changelog/unreleased"
    unreleased.mkdir(parents=True)
    (unreleased / "README.md").write_text("# Hinweis\n", encoding="utf-8")
    return tree


def _fragment(tree: release.Tree, name: str, body: str) -> Path:
    path = tree.unreleased_dir / f"{name}.toml"
    path.write_text(body, encoding="utf-8")
    return path


def _snapshot(tree: release.Tree) -> dict[str, bytes]:
    return {p.relative_to(tree.root).as_posix(): p.read_bytes() for p in tree.root.rglob("*") if p.is_file()}


TWO_FRAGMENTS = {
    "b-zweiter": '[[entries]]\nkind = "behoben"\ntext = "Zweiter."\nprs = [51]\n',
    "a-erster": '[[entries]]\nkind = "neu"\ntext = "Erster."\nprs = [50, 52]\n\n[[entries]]\nkind = "sicherheit"\ntext = "Dritter."\n',
}


def _with_fragments(tree: release.Tree) -> None:
    for name, body in TWO_FRAGMENTS.items():
        _fragment(tree, name, body)


def test_release_accepts_shipped_fragments(tree):
    _with_fragments(tree)
    for path in (changelog.CHANGELOG_DIR / "unreleased").glob("*.toml"):
        shutil.copy(path, tree.unreleased_dir / path.name)
    plan = release.plan_release(tree, "0.5.0")
    entries = tuple(entry for path in plan.fragments for entry in changelog.read_fragment(path))
    assert changelog.parse_release(tomllib.loads(plan.release_text)).entries == entries


_SHIPPED_FRAGMENT_AREAS = {
    "anmeldeschluessel-prozessgeheimnis": (None,),
    "app-link-datei-uebergabe": (None,),
    "bot-sicherheitspruefungen": ("gameserver", "gameserver"),
    "bots-aktivierung-loeschen": ("gameserver", "gameserver"),
    "bots-betrieb": ("gameserver", "gameserver", "gameserver"),
    "cloud-alte-namen-stufe2": (None, None),
    "cloud-bot-dateien": ("gameserver", "gameserver"),
    "cloud-bot-hosting-1": ("gameserver",),
    "cloud-bot-konsole": ("gameserver", "gameserver", "gameserver"),
    "cloud-docker-events": (None,),
    "cloud-docker-restart-policy": (None,),
    "cloud-gaeste-snapshot-update": ("shield", "shield"),
    "cloud-gaeste-ungeprueft": ("shield",),
    "cloud-guest-ops": ("proxmox",),
    "cloud-guests-lesend": ("shield",),
    "cloud-job-protokoll": (None,),
    "cloud-lxc-erkennung": ("deck",),
    "cloud-lxc-herkunft": (None,),
    "cloud-lxc-installer": (None,),
    "cloud-quarantaene-ab-werk-aus": ("shield",),
    "cloud-rest-erweiterung": (None,),
    "docker-images-plattenbelegung": (None,),
    "dock-notes-modulzuordnung": ("kern",),
    "fix-doku-0-14-nachzug": ("deck", "shield"),
    "grossmengen-waechter": (None, None),
    "guest-ops-freigabe": ("proxmox",),
    "guest-ops-mindeststufe": ("proxmox",),
    "lxc-knotenwerte": ("system",),
    "notseite-und-ssh-status": (None, "shield"),
    "pelican-abbild-mit-release": ("deck",),
    "pelican-updates-aus-deck": ("deck", "deck"),
    "serverstatus-pruefsummenbindung": ("kern",),
    "shield-freshclam-einmalig": ("shield", "shield", "shield"),
    "shield-loopback-tls-pruefung": ("shield", "shield"),
    "shield-ordner-direkt-ausnehmen": ("shield",),
    "update-freigabe-90-tage": ("deck",),
    "update-helfer-schluessel-einrichten": ("deck",),
    "wegfallmeldungen-push-anbieter": ("deck",),
}


@pytest.mark.parametrize("name, areas", _SHIPPED_FRAGMENT_AREAS.items())
def test_shipped_fragment_editions(tree, name, areas):
    source = changelog.CHANGELOG_DIR / "unreleased" / f"{name}.toml"
    if not source.is_file():
        pytest.skip("Bruchstück ist nicht mehr unveröffentlicht.")
    shutil.copy(source, tree.unreleased_dir / source.name)
    entries = changelog.read_fragment(source)
    assert len(entries) == len(areas)
    expected = tuple(
        entry for entry, area in zip(entries, areas)
        if area in (None, "kern", "docker", "stacks-git", "image-updates")
    )
    assert release.main(["0.5.0"], root=tree.root) == 0
    notes = (tree.release_notes_dir / "dock-0.5.0.md").read_text(encoding="utf-8")
    for entry in entries:
        assert (entry.text in notes) == (entry in expected), source.name
    assert changelog.load_changelog(tree.changelog_dir).versions[0].entries == entries
    dock = changelog.load_changelog(tree.changelog_dir, edition="dock")
    assert tuple(entry for version in dock.versions if version.version == "0.5.0" for entry in version.entries) == expected
    shutil.copy(source, tree.unreleased_dir / source.name)
    assert changelog.load_changelog(tree.changelog_dir).unreleased == entries
    assert changelog.load_changelog(tree.changelog_dir, edition="dock").unreleased == expected
    assert tuple(entry.bereich for entry in entries) == areas


def test_release_writes_version_file_bumps_everything_and_removes_fragments(tree, capsys):
    _with_fragments(tree)
    before = _snapshot(tree)

    assert release.main(["0.5.0", "--title", "Neuer Stand", "--date", "2026-10-02"], root=tree.root) == 0

    new_file = tree.versions_dir / "0.5.0.toml"
    parsed = changelog.read_release(new_file)
    assert (parsed.version, parsed.date, parsed.title) == ("0.5.0", "2026-10-02", "Neuer Stand")
    # Reihenfolge: nach Dateiname der Bruchstuecke, dann wie in der Datei.
    assert [(e.kind, e.text, e.prs) for e in parsed.entries] == [
        ("neu", "Erster.", (50, 52)),
        ("sicherheit", "Dritter.", ()),
        ("behoben", "Zweiter.", (51,)),
    ]
    # Bruchstuecke weg, README bleibt.
    assert sorted(p.name for p in tree.unreleased_dir.iterdir()) == ["README.md"]
    # Alle Versionsstellen zeigen die neue Nummer und stimmen wieder ueberein.
    assert release.current_version(tree) == "0.5.0"
    assert set(release.read_versions(tree).values()) == {"0.5.0"}
    assert "    image: ghcr.io/nodvard/dock:${NODVARD_DOCK_VERSION:-0.5.0}" in tree.dock_compose.read_text(encoding="utf-8").splitlines()
    loaded = changelog.load_changelog(tree.changelog_dir)
    assert [r.version for r in loaded.versions][:2] == ["0.5.0", "0.4.0"]
    assert loaded.unreleased == ()
    assert "3 Eintraege aus 2 Bruchstuecken, 0.4.0 -> 0.5.0" in capsys.readouterr().out

    # Sonst hat sich nichts veraendert: in den kopierten Dateien genau die Versionszeilen.
    after = _snapshot(tree)
    changed = {k for k in before if k in after and before[k] != after[k]}
    assert changed == set(_COPIED)
    for rel in _COPIED:
        old_lines, new_lines = before[rel].decode().splitlines(), after[rel].decode().splitlines()
        assert len(old_lines) == len(new_lines)
        diff = [(o, n) for o, n in zip(old_lines, new_lines) if o != n]
        assert diff, rel
        assert all("0.4.0" in o and "0.5.0" in n for o, n in diff), (rel, diff)
    assert set(after) - set(before) == {
        "backend/src/nodvard_deck/changelog/versions/0.5.0.toml",
        "docs/release-notes/dock-0.5.0.md",
    }


def test_pure_fix_round_and_default_date(tree):
    _fragment(tree, "fix", '[[entries]]\nkind = "behoben"\ntext = "Fehler."\n')
    assert release.main(["0.4.1"], root=tree.root) == 0
    parsed = changelog.read_release(tree.versions_dir / "0.4.1.toml")
    assert parsed.date == release.today()
    assert parsed.title is None
    assert "title" not in (tree.versions_dir / "0.4.1.toml").read_text(encoding="utf-8")


def test_dry_run_changes_nothing(tree, capsys):
    _with_fragments(tree)
    before = _snapshot(tree)
    assert release.main(["0.5.0", "--dry-run"], root=tree.root) == 0
    assert _snapshot(tree) == before
    assert "Wuerde anlegen" in capsys.readouterr().out


@pytest.mark.parametrize("version", ["0.4.0", "0.3.9", "0.4", "v0.5.0", "0.5.0-rc1", "1.2.3.4", "abc"])
def test_refuses_versions_that_are_not_greater_or_not_valid(tree, capsys, version):
    _with_fragments(tree)
    before = _snapshot(tree)
    assert release.main([version], root=tree.root) == 1
    assert _snapshot(tree) == before
    assert "Abgebrochen" in capsys.readouterr().err


def test_numeric_comparison_not_text(tree):
    """0.10.0 ist groesser als 0.4.0 (als Text waere es kleiner)."""
    _with_fragments(tree)
    assert release.main(["0.10.0"], root=tree.root) == 0
    assert release.current_version(tree) == "0.10.0"


def test_refuses_without_fragments(tree, capsys):
    (tree.unreleased_dir / "irgendwas.md").write_text("keine toml\n", encoding="utf-8")
    before = _snapshot(tree)
    assert release.main(["0.5.0"], root=tree.root) == 1
    assert _snapshot(tree) == before
    assert "keine Eintraege" in capsys.readouterr().err


def test_missing_unreleased_folder_is_refused_too(tree):
    shutil.rmtree(tree.unreleased_dir)
    assert release.main(["0.5.0"], root=tree.root) == 1


def test_invalid_fragment_stops_everything(tree, capsys):
    _with_fragments(tree)
    _fragment(tree, "c-kaputt", '[[entries]]\nkind = "kaputt"\ntext = "x"\n')
    before = _snapshot(tree)
    assert release.main(["0.5.0"], root=tree.root) == 1
    assert _snapshot(tree) == before  # auch die guten Bruchstuecke bleiben liegen
    err = capsys.readouterr().err
    assert "c-kaputt.toml" in err and "kind" in err


def test_refuses_when_version_numbers_are_out_of_step(tree, capsys):
    _with_fragments(tree)
    package = tree.package_json
    package.write_text(package.read_text(encoding="utf-8").replace('"version": "0.4.0"', '"version": "0.3.0"', 1), encoding="utf-8")
    before = _snapshot(tree)
    assert release.main(["0.5.0"], root=tree.root) == 1
    assert _snapshot(tree) == before
    err = capsys.readouterr().err
    assert "Gleichschritt" in err and "frontend/package.json: 0.3.0" in err


def test_update_helper_version_is_bumped_with_the_rest(tree):
    """Der Update-Helfer meldet dieselbe Nummer wie das Dashboard: das Release hebt auch seine Datei an."""
    _with_fragments(tree)
    assert 'nodvard_deck_updater/__init__.py' in " ".join(release.read_versions(tree))
    assert '__version__ = "0.4.0"' in tree.updater_init.read_text(encoding="utf-8")
    assert release.main(["0.5.0"], root=tree.root) == 0
    assert '__version__ = "0.5.0"' in tree.updater_init.read_text(encoding="utf-8")


def test_pelican_files_are_bumped_with_the_release(tree):
    _with_fragments(tree)
    assert release.main(["0.5.0"], root=tree.root) == 0
    dockerfile = tree.root / "deploy/pelican/Dockerfile"
    assert "ARG BASIS=ghcr.io/nodvard/deck:0.5.0\n" in dockerfile.read_text(encoding="utf-8")
    egg = json.loads((tree.root / "deploy/pelican/egg-nodvard-deck.json").read_text(encoding="utf-8"))
    assert egg["docker_images"] == {
        "Nodvard Deck stable für Pelican": "ghcr.io/nodvard/deck-pelican:stable",
        "Nodvard Deck 0.5.0 für Pelican": "ghcr.io/nodvard/deck-pelican:0.5.0",
    }
    for guide in ("docs/19-PELICAN.md", "docs/en/PELICAN.md"):
        assert "registry.example/nodvard-deck-pelican:0.5.0 .\n" in (tree.root / guide).read_text(encoding="utf-8")


@pytest.mark.parametrize("tag", ["0.4.0", "${NODVARD_DOCK_VERSION:-0.4.0}", "latest"])
def test_dock_and_pelican_versions_are_bumped_together(tree, tag):
    source = release._read(tree.dock_compose).replace(
        "dock:${NODVARD_DOCK_VERSION:-0.4.0}", f"dock:{tag} # Abbild",
    ).replace("\r\n", "\n").replace("\n", "\r\n")
    release._write(tree.dock_compose, source)
    assert release.current_version(tree) == BASE_VERSION

    bumped = release.bumped_files(tree, "0.5.0")
    new_tag = "0.5.0" if tag == BASE_VERSION else "${NODVARD_DOCK_VERSION:-0.5.0}"
    assert bumped[tree.dock_compose] == source.replace(f"dock:{tag}", f"dock:{new_tag}").replace(
        "/deck/v0.4.0/deploy/", "/deck/v0.5.0/deploy/",
    )
    assert "ARG BASIS=ghcr.io/nodvard/deck:0.5.0" in bumped[tree.root / "deploy/pelican/Dockerfile"]
    for path, text in bumped.items():
        release._write(path, text)
    assert set(release.read_versions(tree).values()) == {"0.5.0"}


@pytest.mark.parametrize("path, old, new", [
    ("deploy/pelican/Dockerfile", "deck:0.4.0", "deck:0.3.0"),
    ("deploy/pelican/egg-nodvard-deck.json", "Deck 0.4.0 für Pelican", "Deck 0.3.0 für Pelican"),
    ("deploy/pelican/egg-nodvard-deck.json", "deck-pelican:0.4.0", "deck-pelican:0.3.0"),
    ("docs/19-PELICAN.md", "deck-pelican:0.4.0", "deck-pelican:0.3.0"),
    ("docs/en/PELICAN.md", "deck-pelican:0.4.0", "deck-pelican:0.3.0"),
])
def test_refuses_when_pelican_version_is_out_of_step(tree, capsys, path, old, new):
    _with_fragments(tree)
    target = tree.root / path
    release._write(target, release._read(target).replace(old, new, 1))
    before = _snapshot(tree)
    assert release.main(["0.5.0"], root=tree.root) == 1
    assert _snapshot(tree) == before
    err = capsys.readouterr().err
    assert "Gleichschritt" in err and path in err and "0.3.0" in err


@pytest.mark.parametrize("path", ["deploy/pelican/Dockerfile", "deploy/pelican/egg-nodvard-deck.json"])
def test_release_rejects_an_incomplete_pelican_deployment(tree, capsys, path):
    _with_fragments(tree)
    (tree.root / path).unlink()
    before = _snapshot(tree)
    assert release.main(["0.5.0"], root=tree.root) == 1
    assert _snapshot(tree) == before
    assert str(tree.root / path) in capsys.readouterr().err


def test_refuses_when_update_helper_version_is_out_of_step(tree, capsys):
    """Von Hand geaendert oder vergessen: ohne den Gleichschritt gibt es kein Release."""
    _with_fragments(tree)
    init = tree.updater_init
    init.write_text(init.read_text(encoding="utf-8").replace('__version__ = "0.4.0"', '__version__ = "0.7.0"', 1),
                    encoding="utf-8")
    before = _snapshot(tree)
    assert release.main(["0.5.0"], root=tree.root) == 1
    assert _snapshot(tree) == before
    err = capsys.readouterr().err
    assert "Gleichschritt" in err and "nodvard_deck_updater/__init__.py: 0.7.0" in err


def test_release_bumps_the_dock_installation_tag(tree):
    _with_fragments(tree)
    compose = tree.root / "deploy/nodvard-dock/compose.yml"
    assert release.main(["0.5.0"], root=tree.root) == 0
    assert "image: ghcr.io/nodvard/dock:${NODVARD_DOCK_VERSION:-0.5.0}" in compose.read_text(encoding="utf-8")


@pytest.fixture
def historical_dock_tree(tmp_path):
    # Versionsdateien aus af4e9880a; Workflows und Dock-Tests aus 08c27b25b.
    root = tmp_path / "dock-0.12"
    with ZipFile(Path(__file__).parent / "fixtures/dock_release/v0.12.0.zip") as archive:
        archive.extractall(root)
    return release.Tree(root)


def test_historical_dock_release_reads_versions_without_pelican(historical_dock_tree):
    assert not (historical_dock_tree.root / "deploy/pelican").exists()
    assert set(release.read_versions(historical_dock_tree).values()) == {"0.12.0"}


def test_historical_dock_patch_downloads_the_tagged_compose(historical_dock_tree):
    compose = historical_dock_tree.dock_compose
    source = compose.read_text(encoding="utf-8")
    assert "https://raw.githubusercontent.com/nodvard/deck/main/deploy/nodvard-dock/compose.yml" in source
    result = release.bumped_files(historical_dock_tree, "0.12.1")[compose]
    assert "https://raw.githubusercontent.com/nodvard/deck/v0.12.1/deploy/nodvard-dock/compose.yml" in result
    assert "https://raw.githubusercontent.com/nodvard/deck/main/" not in result


@pytest.mark.skipif(shutil.which("git") is None, reason="Git wird zum Anwenden des Patches gebraucht")
def test_dock_ci_backport_updates_the_historical_assertions(historical_dock_tree, monkeypatch):
    import runpy
    from nodvard_deck import version

    pytest.importorskip("yaml")
    root = historical_dock_tree.root
    with pytest.raises(release.ReleaseError, match="Dock-CI"):
        release._check_dock_ci_for_migration(historical_dock_tree)
    subprocess.run(["git", "init", "--quiet"], cwd=root, check=True)
    result = subprocess.run(
        ["git", "apply", str(REPO_ROOT / "scripts/dock-version-ci.patch")],
        cwd=root, capture_output=True, text=True, check=False,
    )
    assert result.returncode == 0, result.stderr
    release._check_dock_ci_for_migration(historical_dock_tree)
    for path, text in release.bumped_files(historical_dock_tree, "0.12.1").items():
        release._write(path, text)
    monkeypatch.setattr(version, "__version__", "0.12.1")
    tests = runpy.run_path(str(root / "backend/tests/test_release_workflow.py"))
    tests["test_dock_image_name_sits_next_to_the_dashboard_name"]()
    tests["test_dock_image_is_the_dashboard_dockerfile_with_only_the_docker_module"]()
    deploy = runpy.run_path(str(root / "backend/tests/test_deploy_dock.py"))
    deploy["test_one_service_from_the_published_image"]()
    deploy["test_ci_job_starts_the_image_of_this_file"]()
    deploy["test_header_explains_the_three_steps"]()


@pytest.mark.parametrize("ci_state", ["alte-ci", "teilweise-angepasste-ci", "angepasste-ci", "fester-ci-tag", "compose-ci"])
def test_patch_migrates_the_dock_image_line_from_0_12_0(tree, capsys, ci_state):
    for path, text in release.bumped_files(tree, "0.12.0").items():
        release._write(path, text)
    shutil.copy(changelog.CHANGELOG_DIR / "versions" / "0.12.0.toml", tree.versions_dir)
    compose = tree.dock_compose.read_bytes().replace(
        b"image: ghcr.io/nodvard/dock:${NODVARD_DOCK_VERSION:-0.12.0}", b"image: ghcr.io/nodvard/dock:latest"
    )
    assert b"image: ghcr.io/nodvard/dock:latest" in compose
    tree.dock_compose.write_bytes(compose)
    _fragment(tree, "fix", '[[entries]]\nkind = "behoben"\ntext = "Fehler im Patch-Zweig."\n')

    ci = tree.root / ".github/workflows/ci.yml"
    workflow = ci.read_text(encoding="utf-8")
    resolved_tag = '-t "$image"'
    build_tag = '-t "ghcr.io/nodvard/dock:$NODVARD_DOCK_VERSION"'
    assert resolved_tag in workflow
    if ci_state != "compose-ci":
        workflow = workflow.replace(resolved_tag, build_tag)
        ci.write_text(workflow, encoding="utf-8")
    if ci_state in ("alte-ci", "teilweise-angepasste-ci"):
        workflow = workflow.replace(build_tag, "-t ghcr.io/nodvard/dock:latest")
        if ci_state == "alte-ci":
            workflow = workflow.replace("    env:\n      NODVARD_DOCK_VERSION: ci\n", "", 1)
            workflow = workflow.replace("docker compose up -d --pull never", "docker compose up -d", 1)
        ci.write_text(workflow, encoding="utf-8")
        before = _snapshot(tree)
        assert release.main(["0.12.1"], root=tree.root) == 1
        assert _snapshot(tree) == before
        assert "Dock-CI" in capsys.readouterr().err
        return

    if ci_state == "fester-ci-tag":
        ci.write_text(workflow.replace(build_tag, "-t ghcr.io/nodvard/dock:ci"), encoding="utf-8")
    assert release.main(["0.12.1"], root=tree.root) == 0, capsys.readouterr().err
    assert release.current_version(tree) == "0.12.1"
    assert tree.dock_compose.read_bytes() == compose.replace(
        b"image: ghcr.io/nodvard/dock:latest", b"image: ghcr.io/nodvard/dock:${NODVARD_DOCK_VERSION:-0.12.1}"
    ).replace(b"/deck/v0.12.0/deploy/", b"/deck/v0.12.1/deploy/")


def test_refuses_when_newest_version_file_disagrees(tree):
    _with_fragments(tree)
    stale = tree.versions_dir / "0.4.0.toml"
    stale.rename(tree.versions_dir / "0.3.5.toml")
    stale = tree.versions_dir / "0.3.5.toml"
    stale.write_text(stale.read_text(encoding="utf-8").replace('version = "0.4.0"', 'version = "0.3.5"', 1), encoding="utf-8")
    assert release.main(["0.5.0"], root=tree.root) == 1


def test_refuses_invalid_date_and_title(tree):
    _with_fragments(tree)
    before = _snapshot(tree)
    assert release.main(["0.5.0", "--date", "2.10.2026"], root=tree.root) == 1
    assert release.main(["0.5.0", "--title", "x" * 101], root=tree.root) == 1
    assert _snapshot(tree) == before


def test_other_versions_in_pyproject_and_lock_are_left_alone(tree):
    """Nur [project].version und die zwei Wurzel-Eintraege des Lockfiles -- nicht die
    Versionen der Abhaengigkeiten (im Lockfile stehen hunderte)."""
    _with_fragments(tree)
    lock_before = tree.package_lock.read_text(encoding="utf-8")
    assert release.main(["0.5.0"], root=tree.root) == 0
    lock_after = tree.package_lock.read_text(encoding="utf-8")
    assert lock_after.count('"version"') == lock_before.count('"version"')
    assert lock_after.count('"version": "0.5.0"') == 2
    assert lock_before.count('"version": "0.4.0"') == 2


def test_rendered_file_survives_special_characters(tree):
    text = 'Anführungszeichen "so", Backslash \\ und „Umlaute“ äöü ß.'
    entry = changelog.Entry("neu", text, (1,))
    rendered = release.render_release("0.5.0", "2026-10-02", 'Titel "mit" Zeichen', [entry])
    parsed = changelog.parse_release(tomllib.loads(rendered))
    assert parsed.entries == (entry,)
    assert parsed.title == 'Titel "mit" Zeichen'


def test_files_keep_their_line_endings(tree):
    """Windows-Zeilenenden (CRLF) bleiben erhalten -- das Skript liest und schreibt Bytes."""
    _with_fragments(tree)
    path = tree.version_py
    path.write_bytes(b'__version__ = "0.4.0"\r\n')
    assert release.main(["0.5.0"], root=tree.root) == 0
    assert path.read_bytes() == b'__version__ = "0.5.0"\r\n'


def test_the_real_repository_passes_the_sync_check():
    """Auf den echten Dateien: alle Stellen im Gleichschritt, das Skript findet sie alle."""
    found = release.read_versions(release.Tree(REPO_ROOT))
    assert found == dict.fromkeys(
        (*_COPIED, "frontend/package-lock.json (packages)", "deploy/pelican/egg-nodvard-deck.json (Name)"),
        __version__,
    )
    assert release.current_version(release.Tree(REPO_ROOT)) == __version__


def test_a_patch_replaces_the_legacy_dock_image_tag(tree):
    compose = tree.dock_compose.read_text(encoding="utf-8")
    tree.dock_compose.write_text(compose.replace(f"dock:${{NODVARD_DOCK_VERSION:-{BASE_VERSION}}}", "dock:latest"), encoding="utf-8")
    _fragment(tree, "fix", '[[entries]]\nkind = "behoben"\ntext = "Fehler."\n')

    assert release.main(["0.4.1"], root=tree.root) == 0
    assert release.read_versions(tree)["deploy/nodvard-dock/compose.yml"] == "0.4.1"


def test_a_mismatched_fixed_dock_image_tag_stops_the_release(tree, capsys):
    compose = tree.dock_compose.read_text(encoding="utf-8")
    tree.dock_compose.write_text(compose.replace(f"dock:${{NODVARD_DOCK_VERSION:-{BASE_VERSION}}}", "dock:0.3.9"), encoding="utf-8")
    _fragment(tree, "fix", '[[entries]]\nkind = "behoben"\ntext = "Fehler."\n')
    before = _snapshot(tree)

    assert release.main(["0.4.1"], root=tree.root) == 1
    assert "deploy/nodvard-dock/compose.yml: 0.3.9" in capsys.readouterr().err
    assert _snapshot(tree) == before


def test_a_patch_takes_only_fixes_and_security(tree, capsys):
    _fragment(tree, "a-fix", '[[entries]]\nkind = "behoben"\ntext = "Fehler."\n')
    _fragment(tree, "b-neu", '[[entries]]\nkind = "neu"\ntext = "Neues."\n\n'
                             '[[entries]]\nkind = "verbessert"\ntext = "Besser."\n')
    before = _snapshot(tree)
    assert release.main(["0.4.1"], root=tree.root) == 1
    assert _snapshot(tree) == before
    err = capsys.readouterr().err
    assert "b-neu.toml (neu, verbessert)" in err and "a-fix" not in err
    # Dieselben Bruchstücke gehen als Funktionsversion durch.
    assert release.main(["0.5.0"], root=tree.root) == 0


def test_documentation_waits_for_the_next_feature_release(tree, capsys):
    _fragment(tree, "dock-doku", '[[entries]]\nkind = "dokumentation"\ntext = "Dock erklärt den ersten Start."\n')
    before = _snapshot(tree)
    assert release.main(["0.4.1"], root=tree.root) == 1
    assert _snapshot(tree) == before
    assert "dock-doku.toml (dokumentation)" in capsys.readouterr().err
    assert release.main(["0.5.0"], root=tree.root) == 0
    assert changelog.read_release(tree.versions_dir / "0.5.0.toml").entries == (
        changelog.Entry("dokumentation", "Dock erklärt den ersten Start.", ()),
    )
    assert not (tree.unreleased_dir / "dock-doku.toml").exists()


@pytest.mark.parametrize("version", ["0.5.1", "1.0.1"])
def test_a_patch_stays_in_the_line_of_the_current_version(tree, capsys, version):
    _fragment(tree, "fix", '[[entries]]\nkind = "sicherheit"\ntext = "Lücke."\n')
    before = _snapshot(tree)
    assert release.main([version], root=tree.root) == 1
    assert _snapshot(tree) == before
    assert "Reihe 0.4" in capsys.readouterr().err


@pytest.mark.parametrize("old", ["workflow", "script"])
def test_a_patch_needs_the_tooling_that_keeps_latest_on_the_newest_version(tree, capsys, old):
    workflow = tree.release_workflow
    current = workflow.read_text(encoding="utf-8")
    if old == "workflow":
        workflow.write_text(current.replace("scripts/release_newest.py", "scripts/anders.py"), encoding="utf-8")
    else:
        (tree.root / "scripts/release_newest.py").unlink()
    _fragment(tree, "fix", '[[entries]]\nkind = "behoben"\ntext = "Fehler."\n')
    before = _snapshot(tree)
    assert release.main(["0.4.1"], root=tree.root) == 1
    assert _snapshot(tree) == before
    assert "release_newest.py" in capsys.readouterr().err
    # Eine neue Reihe von main ist immer die höchste Version.
    assert release.main(["0.5.0", "--dry-run"], root=tree.root) == 0
    workflow.write_text(current, encoding="utf-8")
    shutil.copy(REPO_ROOT / "scripts/release_newest.py", tree.root / "scripts/release_newest.py")
    assert release.main(["0.4.1"], root=tree.root) == 0


def test_an_entry_already_released_is_refused(tree, capsys):
    released = changelog.read_release(tree.versions_dir / "0.4.0.toml").entries[0]
    _with_fragments(tree)
    text = release.toml_string(released.text)
    _fragment(tree, "c-schon-da", f'[[entries]]\nkind = "{released.kind}"\ntext = {text}\n')
    before = _snapshot(tree)
    assert release.main(["0.5.0"], root=tree.root) == 1
    assert _snapshot(tree) == before
    err = capsys.readouterr().err
    assert "c-schon-da.toml (schon in 0.4.0)" in err and "a-erster" not in err


def _replace_image_needs(workflow, needs, *, extra_job=""):
    original = workflow.read_text(encoding="utf-8")
    image = "  image:\n    needs: [shield-echtdaten, grossmengen]\n"
    assert original.count(image) == 1
    changed = original.replace(image, f"{extra_job}  image:\n{needs}", 1)
    assert changed != original
    workflow.write_text(changed, encoding="utf-8")


@pytest.mark.parametrize("old", ["workflow", "dependency", "other_job", "nested_key"])
def test_a_patch_needs_the_grossmengen_gate(tree, capsys, old):
    workflow = tree.release_workflow
    if old == "workflow":
        text = "jobs:\n  image:\n    steps:\n      - run: python3 scripts/release_newest.py\n"
        workflow.write_text(text, encoding="utf-8")
    else:
        invalid = {
            "dependency": "",
            "other_job": "    needs: [grossmengen-anders]\n",
            "nested_key": "    env:\n      needs: grossmengen\n",
        }
        _replace_image_needs(workflow, invalid[old])
    _fragment(tree, "fix", '[[entries]]\nkind = "behoben"\ntext = "Fehler."\n')
    before = _snapshot(tree)

    assert release.main(["0.4.1", "--dry-run"], root=tree.root) == 1
    assert "Großmengen" in capsys.readouterr().err
    assert _snapshot(tree) == before


@pytest.mark.parametrize("needs", [
    "    needs: [grossmengen]\n",
    "    needs: [anderer, 'grossmengen'] # Beide Jobs abwarten\n",
    "    needs:\n      - anderer\n      - grossmengen\n",
    "    needs: \"grossmengen\"\n",
])
def test_a_patch_accepts_job_dependencies(tree, needs):
    _replace_image_needs(
        tree.release_workflow, needs,
        extra_job="  anderer:\n    runs-on: ubuntu-latest\n    steps:\n      - run: 'true'\n\n",
    )
    _fragment(tree, "fix", '[[entries]]\nkind = "behoben"\ntext = "Fehler."\n')

    assert release.main(["0.4.1", "--dry-run"], root=tree.root) == 0


@pytest.mark.parametrize("grossmengen", [False, True])
@pytest.mark.parametrize("dock_ci", [False, True])
def test_a_patch_checks_grossmengen_and_dock_ci(tree, capsys, grossmengen, dock_ci):
    compose = tree.dock_compose.read_text(encoding="utf-8")
    tree.dock_compose.write_text(
        compose.replace(f"dock:${{NODVARD_DOCK_VERSION:-{BASE_VERSION}}}", "dock:latest"), encoding="utf-8",
    )
    if not grossmengen:
        _replace_image_needs(tree.release_workflow, "    needs: [shield-echtdaten]\n")
    if not dock_ci:
        (tree.root / ".github/workflows/ci.yml").unlink()
    _fragment(tree, "fix", '[[entries]]\nkind = "behoben"\ntext = "Fehler."\n')
    before = _snapshot(tree)

    assert release.main(["0.4.1", "--dry-run"], root=tree.root) == (0 if grossmengen and dock_ci else 1)
    assert _snapshot(tree) == before
    error = capsys.readouterr().err
    if not grossmengen:
        assert "Großmengen" in error
    elif not dock_ci:
        assert "Dock-CI" in error


def test_after_a_patch_from_the_release_branch_main_does_not_release_it_twice(tree, capsys):
    """Der Release-Commit des Patches kommt nach main; ein dort liegengebliebenes Bruchstück wird erkannt."""
    fix = '[[entries]]\nkind = "behoben"\ntext = "Fehler im Zweig."\n'
    _fragment(tree, "fix", fix)
    assert release.main(["0.4.1"], root=tree.root) == 0
    _fragment(tree, "fix", fix)
    _fragment(tree, "neu", '[[entries]]\nkind = "neu"\ntext = "Funktion."\n')
    assert release.main(["0.5.0"], root=tree.root) == 1
    assert "fix.toml (schon in 0.4.1)" in capsys.readouterr().err
    (tree.unreleased_dir / "fix.toml").unlink()
    assert release.main(["0.5.0"], root=tree.root) == 0
    assert [e.text for e in changelog.read_release(tree.versions_dir / "0.5.0.toml").entries] == ["Funktion."]


def test_release_generates_dock_notes_and_preserves_areas(tree, capsys):
    areas = (None, "kern", "docker", "stacks-git", "image-updates", "proxmox", "documents", "shield", "files")
    body = "".join(
        f'[[entries]]\nkind = "verbessert"\ntext = "Änderung {index}."\nprs = [{index + 1}]\n'
        + (f'bereich = "{area}"\n' if area else "")
        for index, area in enumerate(areas)
    )
    _fragment(tree, "bereiche", body)
    before = _snapshot(tree)
    assert release.main(["0.5.0", "--dry-run", "--title", "Neue Stacks", "--date", "2026-11-04"], root=tree.root) == 0
    assert _snapshot(tree) == before
    assert "docs/release-notes/dock-0.5.0.md" in capsys.readouterr().out
    assert release.main(["0.5.0", "--title", "Neue Stacks", "--date", "2026-11-04"], root=tree.root) == 0
    parsed = changelog.read_release(tree.versions_dir / "0.5.0.toml")
    assert tuple(entry.bereich for entry in parsed.entries) == areas
    assert parsed.entries == changelog.parse_entries(tomllib.loads(body)["entries"])
    notes = (tree.release_notes_dir / "dock-0.5.0.md").read_text(encoding="utf-8")
    assert notes == (
        "# Nodvard Dock 0.5.0\n\n2026-11-04\n\nNeue Stacks\n\n## Verbessert\n\n"
        + "".join(f"- Änderung {index}. #{index + 1}\n" for index in range(5))
    )
    dock = changelog.load_changelog(tree.changelog_dir, edition="dock")
    assert all(entry.text in notes for entry in dock.versions[0].entries)


def test_existing_dock_notes_stop_the_release_without_writing(tree, capsys):
    _with_fragments(tree)
    tree.release_notes_dir.mkdir(parents=True)
    (tree.release_notes_dir / "dock-0.5.0.md").write_text("Eigener Text.\n", encoding="utf-8")
    before = _snapshot(tree)
    assert release.main(["0.5.0"], root=tree.root) == 1
    assert _snapshot(tree) == before
    assert "Dock-Release-Notes bestehen bereits" in capsys.readouterr().err


def test_dock_notes_group_kinds_and_handle_a_deck_only_release():
    entries = (
        changelog.Entry("sicherheit", "Lücke geschlossen.", bereich="docker"),
        changelog.Entry("neu", "Neue Ansicht.", bereich="kern"),
        changelog.Entry("behoben", "Fehler behoben.", bereich="docker"),
    )
    notes = release.render_dock_notes(changelog.Release("0.5.0", "2026-11-04", None, entries))
    assert notes.index("## Neu") < notes.index("## Behoben") < notes.index("## Sicherheit")
    assert "## Verbessert" not in notes
    notes = release.render_dock_notes(changelog.Release(
        "0.5.0", "2026-11-04", None,
        (changelog.Entry("neu", "Neue Maschinen.", bereich="proxmox"),),
    ))
    assert notes == (
        "# Nodvard Dock 0.5.0\n\n2026-11-04\n\n"
        "Für Nodvard Dock gibt es in dieser Version keine eigenen Änderungen.\n"
    )
