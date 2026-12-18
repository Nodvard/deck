"""`.github/workflows/release.yml`: Image bei jedem Tag `v*` bauen und nach ghcr.io schieben.

Kein Deploy, keine eigenen Geheimnisse: nur der automatisch vergebene `GITHUB_TOKEN`. Der Image-Name
steht ganz oben als Variable, weil die Organisation "nodvard" erst angelegt werden muss. Der zweite Job
`updater-image` baut danach das Image des Update-Helfers (deploy/updater) unter demselben Namen mit "-updater",
der dritte `dock-image` Nodvard Dock (nur das Modul docker). Die Tests lesen die YAML-Struktur und führen einzelne
Schritte lokal aus (kein Lauf bei GitHub).
"""

from __future__ import annotations

import hashlib
import json
from pathlib import Path

import pytest

ROOT = Path(__file__).resolve().parents[2]
WORKFLOWS = ROOT / ".github" / "workflows"
RELEASE = WORKFLOWS / "release.yml"


def _workflow() -> dict:
    yaml = pytest.importorskip("yaml")
    return yaml.safe_load(RELEASE.read_text(encoding="utf-8"))


def _steps() -> list[dict]:
    return _workflow()["jobs"]["image"]["steps"]


def _step(uses_prefix: str) -> dict:
    found = [s for s in _steps() if str(s.get("uses", "")).split("@")[0] == uses_prefix]
    assert len(found) == 1, f"genau ein Schritt mit {uses_prefix} erwartet"
    return found[0]


def test_runs_only_on_version_tags():
    # PyYAML liest den Schluessel `on` als True (YAML 1.1) -- beides zulassen.
    triggers = _workflow().get("on", _workflow().get(True))
    assert set(triggers) == {"push"}, "nur Tags, kein Pull-Request- oder Branch-Trigger"
    # Nur echte Versionsnummern (v1.2.3, v1.2.3-rc1): ein Tag wie `vtest` darf `latest` nicht ueberschreiben.
    assert triggers["push"] == {"tags": ["v[0-9]+.[0-9]+.[0-9]+*"]}


def test_image_name_is_a_variable_at_the_top():
    workflow = _workflow()
    assert workflow["env"]["IMAGE_NAME"] == "ghcr.io/nodvard/deck"
    assert _step("docker/metadata-action")["with"]["images"] == "${{ env.IMAGE_NAME }}"
    # Nirgends sonst fest eingetragen, sonst muesste man beim Umzug der Organisation suchen.
    assert RELEASE.read_text(encoding="utf-8").count("ghcr.io/nodvard/deck") == 1


def test_builds_both_architectures_with_qemu_and_buildx():
    _step("docker/setup-qemu-action")
    _step("docker/setup-buildx-action")
    build = _step("docker/build-push-action")["with"]
    assert build["platforms"] == "linux/amd64,linux/arm64"
    assert build["file"] == "deploy/Dockerfile"
    assert build["context"] == "."
    assert build["outputs"] == "type=image,name=${{ env.IMAGE_NAME }},push-by-digest=true,name-canonical=true,push=true"
    assert build["labels"] == "${{ steps.meta.outputs.labels }}"


def test_deck_tags_prereleases_at_the_built_digest():
    index, tag = _named("Versions-Tag setzen")
    assert index > _named("Bauen und veroeffentlichen")[0]
    assert tag["if"] == "${{ contains(github.ref_name, '-') }}"
    assert tag["env"] == {"DIGEST": "${{ steps.build.outputs.digest }}"}
    assert tag["run"] == 'docker buildx imagetools create --tag "$IMAGE_NAME:$VERSION" "$IMAGE_NAME@$DIGEST"'


def test_tags_are_version_major_minor_and_latest():
    versions = _registry_named("Versions-Tags setzen")
    latest = _registry_named("Latest und Helfer-Tag 1 setzen")
    assert 'docker buildx imagetools create --tag "$IMAGE_NAME:$VERSION" --tag "$IMAGE_NAME:${VERSION%.*}" "$IMAGE_NAME@$DECK_DIGEST"' in versions["run"].splitlines()
    assert 'docker buildx imagetools create --tag "$IMAGE_NAME:latest" "$IMAGE_NAME@$DECK_DIGEST"' in latest["run"].splitlines()
    assert latest["if"] == "${{ steps.newest.outputs.newest == 'true' }}"


def test_oci_labels_source_license_version():
    labels = _step("docker/metadata-action")["with"]["labels"]
    assert "org.opencontainers.image.source=" in labels
    assert "org.opencontainers.image.licenses=PolyForm-Noncommercial-1.0.0" in labels
    assert "org.opencontainers.image.version=" in labels


def test_login_uses_only_the_github_token_and_least_privilege():
    workflow = _workflow()
    job = workflow["jobs"]["image"]
    assert job["permissions"] == {"contents": "read", "packages": "write", "id-token": "write", "attestations": "write"}
    assert workflow.get("permissions", {}) in ({}, {"contents": "read"})
    login = _step("docker/login-action")["with"]
    assert login["registry"] == "ghcr.io"
    assert login["password"] == "${{ secrets.GITHUB_TOKEN }}"
    # Jeder Veröffentlichungsjob meldet sich einzeln mit dem GITHUB_TOKEN an.
    import re

    text = RELEASE.read_text(encoding="utf-8")
    # Jede Erwaehnung von `secrets` ausser `secrets.GITHUB_TOKEN`, auch `secrets['X']` und `toJSON(secrets)`.
    assert re.findall(r"\bsecrets\b(?!\.GITHUB_TOKEN\b)", text) == []
    read_only_jobs = {"shield-echtdaten", "grossmengen"}
    assert text.count("secrets.GITHUB_TOKEN") == len(workflow["jobs"]) - len(read_only_jobs)
    for name, other in workflow["jobs"].items():
        token_uses = json.dumps(other).count("secrets.GITHUB_TOKEN")
        if name in read_only_jobs:
            assert other.get("permissions", workflow.get("permissions")) == {"contents": "read"}
            assert token_uses == 0
            assert all(step.get("uses", "").split("@")[0] != "docker/login-action" for step in other["steps"])
            continue
        assert token_uses == 1, name
        if name == "helper-release":
            # Legt das GitHub-Release an: Schreibrecht aufs Repository, keins auf die Registry.
            assert other["permissions"] == {"contents": "write"}
            continue
        if name == "release-tags":
            assert other["permissions"] == {"contents": "read", "packages": "write"}
            continue
        assert other["permissions"] == {"contents": "read", "packages": "write", "id-token": "write", "attestations": "write"}, name
    for forbidden in ("ssh", "scp", "deploy_pi", "docker compose", "kubectl"):
        assert forbidden not in text.lower().replace("docker/", ""), forbidden


def test_existing_workflows_are_untouched_by_this_file():
    expected = {"ci.yml", "docs-links.yml", "release.yml", "shield-echtdaten.yml"}
    # Das Exportskript fehlt im öffentlichen Schnappschuss genau wie der interne Doku-Workflow.
    if (ROOT / "scripts" / "export_public.sh").is_file():
        expected.add("public-documentation.yml")
    assert {path.name for path in WORKFLOWS.glob("*.yml")} == expected


def test_shield_probe_runs_without_publication_permissions():
    jobs = _workflow()["jobs"]
    probe_steps = [
        (name, job, step) for name, job in jobs.items() for step in job.get("steps", [])
        if "scripts/shield_echtdaten_pruefen.py --json" in step.get("run", "")
    ]
    assert len(probe_steps) == 1
    name, job, probe_step = probe_steps[0]
    assert name != "image"
    assert job["permissions"] == {"contents": "read"}
    assert "if" not in jobs["image"]
    for level in (job, probe_step):
        assert "if" not in level
    assert "continue-on-error" not in probe_step
    checkout = next(step for step in job["steps"] if step.get("uses", "").startswith("actions/checkout@"))
    assert checkout["with"]["persist-credentials"] is False


def _shield_probe() -> tuple[dict, str]:
    job = _workflow()["jobs"]["shield-echtdaten"]
    run = next(step["run"] for step in job["steps"] if "scripts/shield_echtdaten_pruefen.py --json" in step.get("run", ""))
    return job, run


def test_shield_probe_only_warns_for_0_16_0_and_blocks_again_from_0_16_1():
    """Nico 18.12.: Im Release-Lauf von 0.16.0 ist die Echtdaten-Prüfung eine Warnung, ab 0.16.1 wieder Sperre.

    Hebt release.py die Version an, schlägt dieser Test fehl, bis `image` wieder auf den Job wartet."""
    from nodvard_deck.version import __version__

    job, run = _shield_probe()
    jobs = _workflow()["jobs"]
    needs = jobs["image"]["needs"]
    text = RELEASE.read_text(encoding="utf-8")
    if __version__ == "0.16.0":
        assert "Nur für 0.16.0 Warnung statt Sperre (Nico 18.12.), ab 0.16.1 wieder Sperre" in text
        assert job["continue-on-error"] is True
        assert needs == ["grossmengen"]
        assert "::warning" in run
        # Kein Image-Job und kein Release-Entwurf hängt am Ergebnis, weder über `needs` noch über eine Bedingung.
        for name, other in jobs.items():
            assert "shield-echtdaten" not in json.dumps(other.get("needs", [])), name
            assert "needs.shield-echtdaten" not in json.dumps(other), name
    else:
        assert "Warnung statt Sperre" not in text
        assert job.get("continue-on-error", False) is False
        assert set(needs) == {"shield-echtdaten", "grossmengen"}
        assert "::warning" not in run


@pytest.mark.parametrize("outcome", ["ok", "fehler", "abbruch"])
def test_shield_probe_step_keeps_the_report_and_warns_per_source(tmp_path, outcome):
    """Führt den Schritt mit nachgebildetem Prüfskript aus: Bericht im Protokoll, je fehlerhafter Quelle eine Warnung."""
    import os
    import shutil
    import subprocess
    import sys

    from nodvard_deck.version import __version__

    bash = shutil.which("bash")
    if bash is None:
        pytest.skip("braucht bash (wie der Runner von GitHub)")
    fails = outcome != "ok"
    report = {"ok": not fails, "sources": [
        {"source": "debian", "ok": not fails,
         "error": "SourceError: Die Debian-Sicherheitsdaten enthalten eine ungültige Korrekturversion." if fails else None},
        {"source": "rhel", "ok": not fails,
         "error": "SourceLimitError: erreicht 500001 XML-Knoten,\nGrenze 500000 XML-Knoten. 100 %" if fails else None},
        {"source": "fedora", "ok": True, "error": None},
    ]}
    output = "" if outcome == "abbruch" else json.dumps(report, ensure_ascii=False) + "\n"
    (tmp_path / "bericht.json").write_text(output, encoding="utf-8")
    bin_dir = tmp_path / "bin"
    bin_dir.mkdir()
    stub = bin_dir / "python"
    stub.write_text(
        "#!/bin/sh\n"
        'if [ "$1 $2" = "-m pip" ]; then exit 0; fi\n'
        'if [ "$1" = scripts/shield_echtdaten_pruefen.py ]; then cat "$BERICHT"; exit "$EXITCODE"; fi\n'
        f'exec "{sys.executable}" "$@"\n',
        encoding="utf-8",
    )
    stub.chmod(0o755)
    env = {
        **os.environ, "PATH": f"{bin_dir}{os.pathsep}{os.environ['PATH']}", "RUNNER_TEMP": str(tmp_path),
        "BERICHT": str(tmp_path / "bericht.json"), "EXITCODE": {"ok": "0", "fehler": "1", "abbruch": "2"}[outcome],
    }
    done = subprocess.run([bash, "-e", "-c", _shield_probe()[1]], cwd=tmp_path, env=env, capture_output=True,
                          text=True, encoding="utf-8", check=False)
    lines = done.stdout.splitlines()
    warnings = [line for line in lines if line.startswith("::warning")]
    if output:
        assert lines[0] == output.strip()
    else:
        assert all(line.startswith("::warning") for line in lines)
    if outcome == "ok":
        assert done.returncode == 0, done.stderr
        assert warnings == []
    elif __version__ != "0.16.0":
        assert done.returncode == int(env["EXITCODE"])
        assert warnings == []
    else:
        assert done.returncode == 0, done.stderr
        per_source = [
            ("::warning title=Shield-Echtdaten debian::SourceError: Die Debian-Sicherheitsdaten enthalten eine ungültige "
             "Korrekturversion."),
            ("::warning title=Shield-Echtdaten rhel::SourceLimitError: erreicht 500001 XML-Knoten, Grenze 500000 "
             "XML-Knoten. 100 %25"),
        ]
        summary = (
            f"::warning title=Shield-Echtdaten::Prüfung mit echten CVE-Daten fehlgeschlagen (Exitcode {env['EXITCODE']}). "
            "Nur für 0.16.0 Warnung statt Sperre, ab 0.16.1 wieder Sperre."
        )
        assert warnings == [*(per_source if outcome == "fehler" else []), summary]


def test_python_comes_from_setup_python_not_from_the_runner_image():
    """`python3.12` hing am System-Python von `ubuntu-latest`, ubuntu-26.04 hat keins mehr (Release 0.16.0).

    Wer `python` oder `pip` aufruft, richtet die Version vorher mit `actions/setup-python` ein. `python3` bleibt für
    kurze Hilfsaufrufe ohne feste Version erlaubt."""
    import re

    yaml = pytest.importorskip("yaml")
    command = re.compile(r"^\s*(?:sudo\b.*\s)?(?:python|pip)\s", re.MULTILINE)
    for path in sorted(WORKFLOWS.glob("*.yml")):
        for name, job in yaml.safe_load(path.read_text(encoding="utf-8"))["jobs"].items():
            setup = False
            for step in job.get("steps", []):
                where = f"{path.name}: {name}: {step.get('name') or step.get('run') or step.get('uses')}"
                setup = setup or str(step.get("uses", "")).split("@")[0] == "actions/setup-python"
                run = step.get("run", "")
                assert not re.search(r"\bpython3\.\d+", run), where
                assert setup or not command.search(run), where


def test_every_action_is_pinned_to_a_commit_sha_with_the_version_as_comment():
    import re

    lines = [line for line in RELEASE.read_text(encoding="utf-8").splitlines() if re.search(r"\buses:", line)]
    assert len(lines) >= 6
    for line in lines:
        assert re.search(r"uses: [\w./-]+@[0-9a-f]{40}  # v\d+\.\d+\.\d+$", line), f"nicht auf eine Commit-SHA festgelegt: {line.strip()}"


def test_build_args_name_version_and_official_image():
    build = _step("docker/build-push-action")["with"]
    args = dict(line.split("=", 1) for line in build["build-args"].strip().splitlines())
    assert args == {"VERSION": "${{ env.VERSION }}", "IMAGE": "${{ env.IMAGE_NAME }}", "APT_REFRESH": "${{ github.run_id }}"}


def test_every_release_fetches_the_debian_packages_fresh():
    text = (ROOT / "deploy" / "Dockerfile").read_text(encoding="utf-8")
    runtime = text[text.index("AS runtime"):]
    apt_run = runtime.rindex("\nRUN ", 0, runtime.index("apt-get update"))
    # Direkt davor: Ein neuer Wert baut sonst auch die Schritte dazwischen neu.
    assert runtime[:apt_run].endswith('\nARG APT_REFRESH=""')


def test_the_upgrade_step_uses_apt_refresh():
    # BuildKit nimmt den Wert erst in den Cache-Schlüssel, wenn der Befehl ihn liest.
    text = (ROOT / "deploy" / "Dockerfile").read_text(encoding="utf-8")
    runtime = text[text.index("AS runtime"):]
    apt_run = runtime.rindex("\nRUN ", 0, runtime.index("apt-get update"))
    command, _, _rest = runtime[apt_run + 1:].partition("\nRUN ")
    code = " ".join(part.split("#", 1)[0] for part in command.splitlines())
    assert "${APT_REFRESH}" in code or "$APT_REFRESH" in code


def test_runtime_pins_current_base_and_upgrades_kerberos_after_ocr_install():
    text = (ROOT / "deploy" / "Dockerfile").read_text(encoding="utf-8")
    runtime = text[text.index("AS runtime"):]
    assert text.count("python:3.12-slim@sha256:") == 1
    assert runtime.index("tesseract-ocr tesseract-ocr-deu") < runtime.index("apt-get install --only-upgrade")
    start = runtime.index("apt-get install --only-upgrade")
    upgrade = runtime[start:runtime.index("rm -rf /var/lib/apt/lists", start)]
    assert set(upgrade.split()) >= {
        "libgssapi-krb5-2",
        "libk5crypto3",
        "libkrb5-3",
        "libkrb5support0",
    }


def test_dockerfile_writes_the_build_args_into_a_file_not_the_environment():
    """Herkunft und Version stehen in einer Datei im Image (`nodvard_deck.image_info`), nicht in einer ENV: Die
    ENV eines Images wandert in die Einstellungen jedes Containers und kaeme beim Neuanlegen mit neuem Image mit."""
    import re

    from nodvard_deck import image_info

    text = (ROOT / "deploy" / "Dockerfile").read_text(encoding="utf-8")
    runtime = text[text.index("AS runtime"):]
    assert re.search(r'^ARG VERSION=""$', runtime, re.MULTILINE)
    assert re.search(r'^ARG IMAGE=""$', runtime, re.MULTILINE)
    assert re.search(r'^ARG EDITION=""$', runtime, re.MULTILINE)
    run = f"RUN python -m nodvard_deck.image_info {image_info.PATH.as_posix()}"
    assert re.search(rf"^{re.escape(run)}$", runtime, re.MULTILINE)
    assert runtime.index(run) > runtime.index("ARG EDITION") > runtime.index("ARG IMAGE") > runtime.index("ARG VERSION")
    code = "\n".join(line for line in text.splitlines() if not line.lstrip().startswith("#"))
    assert "NODVARD_DECK_IMAGE" not in code and "NODVARD_DECK_BUILD" not in code and "LATTICE_BUILD" not in code
    # Erst nach den Paketen, sonst baut jede neue Version alles neu.
    assert runtime.index("ARG VERSION") > runtime.index("pip install --no-cache-dir -c constraints.txt ./backend")


def test_official_image_constant_matches_the_workflow():
    from nodvard_deck.core import updates

    assert _workflow()["env"]["IMAGE_NAME"] == updates.OFFICIAL_IMAGE


def _named(name: str) -> tuple[int, dict]:
    found = [(i, s) for i, s in enumerate(_steps()) if s.get("name") == name]
    assert len(found) == 1, f"genau ein Schritt {name!r} erwartet"
    return found[0]


def test_the_grant_guide_names_the_build_step_that_prints_the_digest():
    _, build = _named("Bauen und veroeffentlichen")
    assert build["uses"].split("@")[0] == "docker/build-push-action"
    guide_path = ROOT / "docs" / "VEROEFFENTLICHEN.md"
    if not guide_path.exists():
        pytest.skip("Die Anleitung fehlt im öffentlichen Export (.gitattributes, export-ignore).")
    guide = " ".join(guide_path.read_text(encoding="utf-8").split())
    assert "Job `image`, Schritt „Bauen und veroeffentlichen“" in guide


def test_tag_must_match_version_py_before_anything_is_built():
    """Sonst entsteht ein Image `:0.6.0`, dessen Code `0.5.0` sagt -- es meldete dauerhaft ein Update auf sich selbst."""
    tag_index, _ = _named("Version aus dem Tag")
    guard_index, guard = _named("Tag passt zu version.py")
    build_index = next(i for i, s in enumerate(_steps()) if str(s.get("uses", "")).startswith("docker/build-push-action@"))
    assert tag_index < guard_index < build_index
    run = guard["run"]
    assert "${VERSION%%-*}" in run and "backend/src/nodvard_deck/version.py" in run and "exit 1" in run
    assert "base >= code" in run, "eine Vorabversion darf die kommende Version nennen, nie eine aeltere"
    assert "${{" not in run, "VERSION nur ueber die Umgebung, nie in den Befehl eingesetzt"


@pytest.mark.parametrize("suffix", ["", "-rc1", "-rc.2", "-x-y"])
def test_tag_guard_accepts_the_code_version_and_its_prereleases(suffix):
    from nodvard_deck.version import __version__

    done = _run_guard(__version__ + suffix)
    assert done.returncode == 0, done.stderr


@pytest.mark.parametrize("tag", ["-rc1", "-rc.2", "-beta"])
def test_tag_guard_accepts_a_prerelease_of_an_upcoming_version(tag):
    """Der rc kommt vor `release.py`: version.py ist noch die alte, das Tag nennt schon die kommende."""
    from nodvard_deck.version import __version__

    major, minor, patch = (int(p) for p in __version__.split("."))
    for upcoming in (f"{major}.{minor}.{patch + 1}", f"{major}.{minor + 1}.0", f"{major + 1}.0.0"):
        done = _run_guard(upcoming + tag)
        assert done.returncode == 0, (upcoming, done.stderr)


@pytest.mark.parametrize("tag", ["9.9.9", "0.0.0", "", "9.9.9.9", "x"])
def test_tag_guard_stops_on_a_mismatch_of_a_final_version(tag):
    """Eine fertige Version muss genau version.py sein, auch eine groessere (release.py laeuft vor dem Tag)."""
    from nodvard_deck.version import __version__

    assert tag != __version__
    done = _run_guard(tag)
    assert done.returncode == 1
    assert "passt nicht" in done.stderr


@pytest.mark.parametrize("tag", ["0.0.0-rc1", "0.0.1-beta", "9.9.9.9-rc1", "x-rc1", "1-rc1", "-rc1", "9.9.9-rc1+b1", "9.9.9-rc_1", "9.9.9-", "09.9.9-rc1"])
def test_tag_guard_stops_on_a_prerelease_of_an_older_or_malformed_version(tag):
    done = _run_guard(tag)
    assert done.returncode == 1
    assert "passt nicht" in done.stderr


def _run_guard(version: str):
    import os
    import shutil
    import subprocess

    bash = shutil.which("bash")
    if bash is None or shutil.which("python3") is None:
        pytest.skip("braucht bash und python3 (wie der Runner von GitHub)")
    _, guard = _named("Tag passt zu version.py")
    env = {**os.environ, "VERSION": version}
    return subprocess.run([bash, "-eo", "pipefail", "-c", guard["run"]], cwd=ROOT, env=env, capture_output=True, text=True, check=False)


def _registry_job() -> dict:
    return _workflow()["jobs"]["release-tags"]


def _registry_named(name: str) -> dict:
    return next(s for s in _registry_job()["steps"] if s.get("name") == name)


def test_newest_version_is_decided_after_the_tag_guard_and_before_latest():
    guard_index, _ = _named("Tag passt zu version.py")
    meta_index = next(i for i, s in enumerate(_steps()) if str(s.get("uses", "")).startswith("docker/metadata-action@"))
    assert guard_index < meta_index
    job = _registry_job()
    assert "image" in job["needs"]
    newest = _registry_named("Höchste fertige Version")
    latest = _registry_named("Latest und Helfer-Tag 1 setzen")
    assert job["steps"].index(newest) < job["steps"].index(latest)
    assert newest["id"] == "newest"
    assert "${{" not in newest["run"], "VERSION nur über die Umgebung, nie in den Befehl eingesetzt"
    assert "if" not in newest and "continue-on-error" not in newest, "ohne Ergebnis darf der Lauf nicht weitergehen"
    assert _workflow()["jobs"]["image"]["outputs"] == {
        "digest": "${{ steps.build.outputs.digest }}",
        "kinds_annotation": "${{ steps.kinds.outputs.annotation }}",
        "pelican": "${{ steps.pelican.outputs.enabled }}",
    }


def _run_newest(tmp_path: Path, version: str, tags: list[str], *, git_exit: int = 0):
    """Führt den Schritt wie der Runner aus, mit einem `git`, das die Tags wie `git ls-remote` ausgibt."""
    import os
    import shutil
    import subprocess

    bash = shutil.which("bash")
    if bash is None or shutil.which("python3") is None:
        pytest.skip("braucht bash und python3 (wie der Runner von GitHub)")
    output = tmp_path / "output"
    output.write_text("", encoding="utf-8")
    step = _registry_named("Höchste fertige Version")
    listing = "\n".join(f"{'a' * 40}\trefs/tags/v{tag}" for tag in tags)
    env = {**os.environ, "VERSION": version, "GITHUB_OUTPUT": output.as_posix(),
           "REMOTE_TAGS": listing, "GIT_EXIT": str(git_exit)}
    git = 'git() { printf "%s\\n" "$REMOTE_TAGS"; return "$GIT_EXIT"; }\n'
    # Ohne `shell:` startet der Runner `bash -e {0}`, pipefail nur bei `shell: bash`.
    flags = ["-eo", "pipefail"] if step.get("shell") == "bash" else ["-e"]
    done = subprocess.run([bash, *flags, "-c", git + step["run"]], cwd=ROOT, env=env, capture_output=True, text=True,
                          check=False)
    return done, output.read_text(encoding="utf-8")


@pytest.mark.parametrize(
    ("version", "tags", "newest"),
    [
        ("0.13.0", ["0.12.0", "0.12.1", "0.13.0"], "true"),
        ("0.12.2", ["0.12.0", "0.12.1", "0.13.0", "0.12.2"], "false"),
        ("0.12.2", ["0.12.1", "0.13.0-rc1", "0.12.2"], "true"),
        ("0.13.0-rc1", ["0.12.1", "0.13.0-rc1"], "false"),
    ],
    ids=["hoechste", "patch-einer-aelteren-reihe", "nur-ein-rc-darueber", "vorabversion"],
)
def test_newest_step_writes_the_output(tmp_path, version, tags, newest):
    done, output = _run_newest(tmp_path, version, tags)
    assert done.returncode == 0, done.stderr
    assert output == f"newest={newest}\n"


@pytest.mark.parametrize("tags", [[], ["0.12.1", "0.13.0"]], ids=["ohne-ausgabe", "liste-dann-fehler"])
def test_newest_step_stops_when_git_fails(tmp_path, tags):
    done, output = _run_newest(tmp_path, "0.13.0", tags, git_exit=128)
    assert done.returncode != 0
    assert output == ""


def test_kinds_are_read_after_the_tag_guard_and_annotate_only_the_dashboard_image():
    guard_index, _ = _named("Tag passt zu version.py")
    kinds_index, kinds = _named("Arten der Änderungen")
    build_index = next(
        i for i, s in enumerate(_steps()) if str(s.get("uses", "")).startswith("docker/build-push-action@")
    )
    assert guard_index < kinds_index < build_index
    assert kinds["id"] == "kinds"
    assert "${{" not in kinds["run"], "VERSION nur über die Umgebung, nie in den Befehl eingesetzt"
    assert "if" not in kinds and "continue-on-error" not in kinds, "ohne Versionsdatei darf nichts gebaut werden"
    assert _step("docker/build-push-action")["with"]["annotations"] == "${{ steps.kinds.outputs.annotation }}"


def _run_kinds(tmp_path: Path, version: str):
    import os
    import shutil
    import subprocess

    bash = shutil.which("bash")
    if bash is None or shutil.which("python3") is None:
        pytest.skip("braucht bash und python3 (wie der Runner von GitHub)")
    output = tmp_path / "output"
    output.write_text("", encoding="utf-8")
    _, step = _named("Arten der Änderungen")
    env = {**os.environ, "VERSION": version, "GITHUB_OUTPUT": str(output)}
    done = subprocess.run(
        [bash, "-e", "-c", step["run"]], cwd=ROOT, env=env, capture_output=True, text=True, check=False,
    )
    return done, output.read_text(encoding="utf-8")


def test_kinds_step_writes_the_annotation_of_a_released_version(tmp_path):
    from nodvard_deck.changelog import load_changelog

    release = load_changelog().versions[0]
    done, output = _run_kinds(tmp_path, release.version)
    assert done.returncode == 0, done.stderr
    assert output.startswith("annotation=index:io.nodvard.deck.release.kinds=") and output.endswith("\n")


def test_kinds_step_leaves_a_prerelease_without_annotation(tmp_path):
    done, output = _run_kinds(tmp_path, "9.9.9-rc1")
    assert done.returncode == 0, done.stderr
    assert output == "annotation=\n"


def test_kinds_step_stops_without_the_changelog_of_the_version(tmp_path):
    done, output = _run_kinds(tmp_path, "9.9.9")
    assert done.returncode != 0
    assert output == "" and "9.9.9.toml fehlt" in done.stderr


# ---------------------------------------------------------------------------
# Job `updater-image`: das Image des Update-Helfers (deploy/updater)
# ---------------------------------------------------------------------------


def _updater_steps() -> list[dict]:
    return _workflow()["jobs"]["updater-image"]["steps"]


def _updater_step(uses_prefix: str) -> tuple[int, dict]:
    found = [(i, s) for i, s in enumerate(_updater_steps()) if str(s.get("uses", "")).split("@")[0] == uses_prefix]
    assert len(found) == 1, f"genau ein Schritt mit {uses_prefix} erwartet"
    return found[0]


def _updater_named(name: str) -> tuple[int, dict]:
    found = [(i, s) for i, s in enumerate(_updater_steps()) if s.get("name") == name]
    assert len(found) == 1, f"genau ein Schritt {name!r} erwartet"
    return found[0]


def test_jobs_build_the_images_prepare_the_release_and_tag_images():
    assert list(_workflow()["jobs"]) == [
        "shield-echtdaten", "grossmengen", "image", "pelican-image", "updater-image", "dock-image",
        "helper-release", "release-tags",
    ]


def _pelican_step(uses_prefix: str) -> dict:
    steps = _workflow()["jobs"]["pelican-image"]["steps"]
    found = [s for s in steps if str(s.get("uses", "")).split("@")[0] == uses_prefix]
    assert len(found) == 1, f"genau ein Schritt mit {uses_prefix} erwartet"
    return found[0]


def test_pelican_build_uses_the_dashboard_digest_for_both_architectures():
    workflow = _workflow()
    job = workflow["jobs"]["pelican-image"]
    assert job["needs"] == "image"
    assert set(job) == {"needs", "if", "runs-on", "permissions", "outputs", "steps"}
    assert job["if"] == "${{ needs.image.outputs.pelican == 'true' }}"
    assert workflow["jobs"]["image"]["outputs"]["digest"] == "${{ steps.build.outputs.digest }}"
    _pelican_step("actions/checkout")
    _pelican_step("docker/setup-qemu-action")
    _pelican_step("docker/setup-buildx-action")
    build = _pelican_step("docker/build-push-action")
    assert build["id"] == "build"
    assert build["with"] == {
        "context": ".",
        "file": "deploy/pelican/Dockerfile",
        "platforms": "linux/amd64,linux/arm64",
        "sbom": True,
        "provenance": "mode=max",
        "outputs": "type=image,name=${{ env.IMAGE_NAME }}-pelican,push-by-digest=true,name-canonical=true,push=true",
        "labels": "${{ steps.meta.outputs.labels }}",
        "annotations": (
            "${{ needs.image.outputs.kinds_annotation }}\n"
            "index:org.opencontainers.image.version=${{ env.VERSION }}\n"
        ),
        "build-args": "BASIS=${{ env.IMAGE_NAME }}@${{ needs.image.outputs.digest }}\n",
    }
    version = next(s for s in job["steps"] if s.get("name") == "Version aus dem Tag")
    assert version["env"] == {"REF_NAME": "${{ github.ref_name }}"}
    assert version["run"] == next(s for s in _steps() if s.get("name") == "Version aus dem Tag")["run"]
    assert job["steps"].index(version) < job["steps"].index(build)
    assert _pelican_step("docker/login-action")["with"] == {
        "registry": "ghcr.io", "username": "${{ github.actor }}", "password": "${{ secrets.GITHUB_TOKEN }}",
    }


@pytest.mark.parametrize("has_dockerfile", [True, False])
def test_pelican_availability_comes_from_the_tagged_tree(tmp_path, has_dockerfile):
    import os
    import shutil
    import subprocess

    bash = shutil.which("bash")
    if bash is None:
        pytest.skip("braucht bash")
    if has_dockerfile:
        dockerfile = tmp_path / "deploy/pelican/Dockerfile"
        dockerfile.parent.mkdir(parents=True)
        shutil.copy(ROOT / "deploy/pelican/Dockerfile", dockerfile)
    checkout = _step("actions/checkout")
    index, step = _named("Pelican-Abbild im Quellcode prüfen")
    assert _steps().index(checkout) < index
    assert step["id"] == "pelican"
    output = tmp_path / "output"
    subprocess.run([bash, "-eo", "pipefail", "-c", step["run"]], cwd=tmp_path,
                   env={**os.environ, "GITHUB_OUTPUT": output.as_posix()}, check=True)
    assert output.read_text(encoding="utf-8") == f"enabled={str(has_dockerfile).lower()}\n"


def test_pelican_tags_and_labels_use_the_release_version():
    meta = _pelican_step("docker/metadata-action")["with"]
    assert meta["images"] == "${{ env.IMAGE_NAME }}-pelican"
    steps = _workflow()["jobs"]["pelican-image"]["steps"]
    tag = steps[-1]
    assert tag["name"] == "Versions-Tag setzen"
    assert tag["if"] == "${{ contains(github.ref_name, '-') }}"
    assert tag["env"] == {"IMAGE": "${{ env.IMAGE_NAME }}-pelican", "DIGEST": "${{ steps.build.outputs.digest }}"}
    assert tag["run"] == 'docker buildx imagetools create --tag "$IMAGE:$VERSION" "$IMAGE@$DIGEST"'
    assert set(meta["labels"].splitlines()) == {
        "org.opencontainers.image.title=Nodvard Deck für Pelican",
        "org.opencontainers.image.source=${{ github.server_url }}/${{ github.repository }}",
        "org.opencontainers.image.licenses=PolyForm-Noncommercial-1.0.0",
        "org.opencontainers.image.version=${{ env.VERSION }}",
    }


def test_pelican_build_never_sets_stable():
    assert "stable" not in json.dumps(_workflow()["jobs"]["pelican-image"])


def test_pelican_index_has_the_release_kinds_and_version():
    jobs = _workflow()["jobs"]
    build = next(step for step in jobs["pelican-image"]["steps"] if step.get("id") == "build")
    assert jobs["image"]["outputs"]["kinds_annotation"] == "${{ steps.kinds.outputs.annotation }}"
    assert build["with"]["annotations"].splitlines() == [
        "${{ needs.image.outputs.kinds_annotation }}",
        "index:org.opencontainers.image.version=${{ env.VERSION }}",
    ]


def test_helper_image_waits_for_the_dashboard_image():
    """Erst wenn das Dashboard-Image gebaut ist (der Schritt "Tag passt zu version.py" also durch ist), entsteht der
    Helfer zum selben Tag. Ein abgelehntes Tag bringt so auch keinen Helfer."""
    assert _workflow()["jobs"]["updater-image"]["needs"] == "image"


def test_helper_image_is_built_from_deploy_updater_for_both_architectures():
    _updater_step("docker/setup-qemu-action")
    _updater_step("docker/setup-buildx-action")
    _, build = _updater_step("docker/build-push-action")
    args = build["with"]
    assert build["id"] == "build"
    assert args["file"] == "deploy/updater/Dockerfile"
    assert args["context"] == "."
    assert args["platforms"] == "linux/amd64,linux/arm64"
    assert args["outputs"] == "type=image,name=${{ env.IMAGE_NAME }}-updater,push-by-digest=true,name-canonical=true,push=true"
    assert args["labels"] == "${{ steps.meta.outputs.labels }}"
    assert dict(line.split("=", 1) for line in args["build-args"].strip().splitlines()) == {"VERSION": "${{ env.VERSION }}"}
    # Kein gemeinsamer Build-Cache mit dem Dashboard-Image (und keiner, der in ein Image mit Docker-Zugriff wandert).
    assert "cache-from" not in args and "cache-to" not in args


def test_helper_image_name_follows_the_dashboard_image_name():
    """Nur `IMAGE_NAME` + "-updater": zieht die Organisation um, aendert sich beides an einer Stelle."""
    _, meta = _updater_step("docker/metadata-action")
    assert meta["with"]["images"] == "${{ env.IMAGE_NAME }}-updater"
    assert "deck-updater" not in RELEASE.read_text(encoding="utf-8")


def test_helper_image_labels():
    _, meta = _updater_step("docker/metadata-action")
    args = meta["with"]
    labels = args["labels"]
    for label in ("org.opencontainers.image.title=", "org.opencontainers.image.source=", "org.opencontainers.image.version=${{ env.VERSION }}",
                  "org.opencontainers.image.licenses=PolyForm-Noncommercial-1.0.0"):
        assert label in labels, label


def test_helper_version_comes_from_the_tag_like_for_the_dashboard():
    _, step = _updater_named("Version aus dem Tag")
    _, dashboard = _named("Version aus dem Tag")
    assert step == dashboard


def test_helper_login_only_with_the_github_token():
    _, login = _updater_step("docker/login-action")
    assert login["with"] == {"registry": "ghcr.io", "username": "${{ github.actor }}", "password": "${{ secrets.GITHUB_TOKEN }}"}


def test_helper_actions_are_the_same_pinned_commits_as_for_the_dashboard():
    dashboard = {str(s["uses"]).split("@")[0]: s["uses"] for s in _steps() if "uses" in s}
    for step in _updater_steps():
        if "uses" in step:
            assert step["uses"] == dashboard[str(step["uses"]).split("@")[0]], step["uses"]


def test_helper_selftest_runs_on_the_published_digest_for_both_platforms():
    build_index, _ = _updater_step("docker/build-push-action")
    test_index, step = _updater_named("Selbsttest am Digest (amd64 und arm64)")
    assert test_index > build_index
    assert step["env"] == {"IMAGE": "${{ env.IMAGE_NAME }}-updater", "DIGEST": "${{ steps.build.outputs.digest }}"}
    run = step["run"]
    assert "${{" not in run, "Image und Digest nur ueber die Umgebung, nie in den Befehl eingesetzt"
    assert "linux/amd64 linux/arm64" in run and '--platform "$platform"' in run
    pids = _helper_compose()["services"]["updater"]["pids_limit"]
    for flag in ("--network none", "--read-only", "--cap-drop ALL", "--security-opt no-new-privileges", f"--pids-limit {pids}"):
        assert flag in run, flag
    assert '"$IMAGE@$DIGEST" --selftest' in run


def _helper_compose() -> dict:
    yaml = pytest.importorskip("yaml")
    return yaml.safe_load((ROOT / "deploy" / "compose.standalone-mit-helfer.yml").read_text(encoding="utf-8"))


def test_helper_selftest_cannot_be_skipped_or_ignored():
    """Sonst wanderte `:1` (das nimmt die Compose-Datei) auch nach einem gescheiterten oder uebersprungenen Selbsttest:
    kein `if`, kein `continue-on-error`, kein `|| true` am Selbsttest, kein `continue-on-error` an irgendeinem Schritt,
    und auf Job-Ebene nur die bekannten Schluessel."""
    job = _workflow()["jobs"]["updater-image"]
    assert set(job) == {"needs", "runs-on", "permissions", "outputs", "steps"}, sorted(job)
    _, selftest = _updater_named("Selbsttest am Digest (amd64 und arm64)")
    assert set(selftest) == {"name", "env", "run"}, sorted(selftest)
    assert "||" not in selftest["run"] and "set +e" not in selftest["run"]
    for step in _updater_steps():
        assert "continue-on-error" not in step, step
        if "if" in step:
            assert step.get("name") == "Versions-Tag setzen", step


def test_helper_prerelease_tag_moves_only_after_the_selftest():
    test_index, _ = _updater_named("Selbsttest am Digest (amd64 und arm64)")
    tag_index, step = _updater_named("Versions-Tag setzen")
    assert tag_index == test_index + 1 == len(_updater_steps()) - 1
    assert step["if"] == "${{ contains(github.ref_name, '-') }}"
    assert step["env"] == {"IMAGE": "${{ env.IMAGE_NAME }}-updater", "DIGEST": "${{ steps.build.outputs.digest }}"}
    assert step["run"] == 'docker buildx imagetools create --tag "$IMAGE:$VERSION" "$IMAGE@$DIGEST"'


def test_helper_tag_1_moves_only_after_the_selftest_and_only_for_the_newest_version():
    assert "updater-image" in _registry_job()["needs"]
    versions = _registry_named("Versions-Tags setzen")
    latest = _registry_named("Latest und Helfer-Tag 1 setzen")
    assert versions["env"]["UPDATER_DIGEST"] == latest["env"]["UPDATER_DIGEST"] == "${{ needs.updater-image.outputs.digest }}"
    assert 'docker buildx imagetools create --tag "$IMAGE_NAME-updater:$VERSION" "$IMAGE_NAME-updater@$UPDATER_DIGEST"' in versions["run"].splitlines()
    assert 'docker buildx imagetools create --tag "$IMAGE_NAME-updater:1" "$IMAGE_NAME-updater@$UPDATER_DIGEST"' in latest["run"].splitlines()
    assert latest["if"] == "${{ steps.newest.outputs.newest == 'true' }}"


# ---------------------------------------------------------------------------
# Job `updater-image`: das Tag passt zur Version des Helfers
# ---------------------------------------------------------------------------

HELPER_INIT = Path("deploy") / "updater" / "nodvard_deck_updater" / "__init__.py"


def _helper_version() -> str:
    import ast

    tree = ast.parse((ROOT / HELPER_INIT).read_text(encoding="utf-8"))
    found = [n.value.value for n in tree.body if isinstance(n, ast.Assign) and isinstance(n.value, ast.Constant)
             and [getattr(t, "id", None) for t in n.targets] == ["__version__"]]
    assert len(found) == 1
    return found[0]


def _run_helper_guard(version: str, cwd: Path = ROOT):
    import os
    import shutil
    import subprocess

    bash = shutil.which("bash")
    if bash is None or shutil.which("python3") is None:
        pytest.skip("braucht bash und python3 (wie der Runner von GitHub)")
    _, guard = _updater_named("Tag passt zur Version des Helfers")
    env = {**os.environ, "VERSION": version}
    return subprocess.run([bash, "-eo", "pipefail", "-c", guard["run"]], cwd=cwd, env=env, capture_output=True, text=True,
                          check=False)


def test_helper_tag_must_match_the_helper_version_before_anything_is_built():
    """Sonst entstuende ein Helfer-Image `:0.7.0`, dessen Status eine andere Version meldet (`helper_version`)."""
    tag_index, _ = _updater_named("Version aus dem Tag")
    guard_index, guard = _updater_named("Tag passt zur Version des Helfers")
    build_index, _ = _updater_step("docker/build-push-action")
    assert tag_index < guard_index < build_index
    assert set(guard) == {"name", "run"}, "kein if, kein continue-on-error"
    run = guard["run"]
    assert "${VERSION%%-*}" in run and HELPER_INIT.as_posix() in run and "exit 1" in run
    assert "base >= code" in run, "eine Vorabversion darf die kommende Version nennen, nie eine aeltere"
    assert "${{" not in run, "VERSION nur ueber die Umgebung, nie in den Befehl eingesetzt"


@pytest.mark.parametrize("suffix", ["", "-rc1", "-rc.2", "-x-y"])
def test_helper_guard_accepts_the_helper_version_and_its_prereleases(suffix):
    done = _run_helper_guard(_helper_version() + suffix)
    assert done.returncode == 0, done.stderr


@pytest.mark.parametrize("tag", ["-rc1", "-beta"])
def test_helper_guard_accepts_a_prerelease_of_an_upcoming_version(tag):
    major, minor, patch = (int(p) for p in _helper_version().split("."))
    for upcoming in (f"{major}.{minor}.{patch + 1}", f"{major}.{minor + 1}.0", f"{major + 1}.0.0"):
        done = _run_helper_guard(upcoming + tag)
        assert done.returncode == 0, (upcoming, done.stderr)


@pytest.mark.parametrize("tag", ["9.9.9", "0.0.0", "", "x", "0.0.0-rc1", "9.9.9-rc1+b1", "09.9.9-rc1"])
def test_helper_guard_stops_on_a_mismatch(tag):
    done = _run_helper_guard(tag)
    assert done.returncode == 1
    assert "passt nicht zur Version des Update-Helfers" in done.stderr


def test_helper_guard_stops_when_the_helper_was_not_raised_with_the_dashboard(tmp_path):
    """Der eigentliche Fall: version.py ist schon angehoben, der Helfer nicht (von Hand geaendert, Merge verloren). Das
    Dashboard-Image ist dann durch, der Helfer zum selben Tag darf trotzdem nicht entstehen."""
    from nodvard_deck.version import __version__

    major, minor, patch = (int(p) for p in __version__.split("."))
    older = f"{major}.{minor}.{patch - 1}" if patch else f"{major}.{max(minor - 1, 0)}.9"
    init = tmp_path / HELPER_INIT
    init.parent.mkdir(parents=True)
    init.write_text(f'"""Helfer."""\n\n__version__ = "{older}"\n"""Version."""\n', encoding="utf-8")
    done = _run_helper_guard(__version__, cwd=tmp_path)
    assert done.returncode == 1 and older in done.stderr
    init.write_text('"""Ohne Version."""\n', encoding="utf-8")
    done = _run_helper_guard(__version__, cwd=tmp_path)
    assert done.returncode == 1


def test_helper_version_is_the_dashboard_version():
    """`scripts/release.py` hebt beide gemeinsam an; die Wache prueft also dasselbe wie die im Job `image`."""
    from nodvard_deck.version import __version__

    assert _helper_version() == __version__


# ---------------------------------------------------------------------------
# Job `helper-release`: Entwurf des GitHub-Releases mit der Compose-Datei, die den Helfer per Digest nennt
# ---------------------------------------------------------------------------

DIGEST = "sha256:" + "ab" * 32
COMPOSE = "compose.standalone-mit-helfer.yml"
INSTALLER = "install-proxmox-lxc.sh"
DOCK_ASSET = "compose.nodvard-dock.yml"
GH_STEP = "Entwurf anlegen oder Release ergänzen"


def _release_job() -> dict:
    return _workflow()["jobs"]["helper-release"]


def _release_named(name: str) -> dict:
    found = [s for s in _release_job()["steps"] if s.get("name") == name]
    assert len(found) == 1, f"genau ein Schritt {name!r} erwartet"
    return found[0]


def test_helper_digest_is_an_output_of_the_helper_job():
    assert _workflow()["jobs"]["updater-image"]["outputs"] == {"digest": "${{ steps.build.outputs.digest }}"}


def test_release_follows_the_image_checks_only_for_final_versions_with_least_privilege():
    job = _release_job()
    assert set(job) == {"needs", "if", "runs-on", "concurrency", "permissions", "steps"}, sorted(job)
    assert job["needs"] == ["image", "pelican-image", "updater-image", "dock-image"]
    assert job["if"] == (
        "${{ !cancelled() && !contains(github.ref_name, '-') "
        "&& needs.image.result == 'success' && needs.updater-image.result == 'success' && needs.dock-image.result == 'success' "
        "&& (needs.pelican-image.result == 'success' || (needs.image.outputs.pelican == 'false' "
        "&& needs.pelican-image.result == 'skipped')) }}"
    )
    assert job["concurrency"] == {"group": "release-assets-${{ github.ref }}", "cancel-in-progress": False}
    assert job["permissions"] == {"contents": "write"}
    checkout = job["steps"][0]
    assert str(checkout["uses"]).split("@")[0] == "actions/checkout"
    assert checkout["with"] == {"persist-credentials": False}, "kein Token mit Schreibrecht in der Arbeitskopie"
    download = _release_named("Bausteinlisten holen")
    assert [s for s in job["steps"] if "uses" in s] == [checkout, download]
    assert download["uses"] == "actions/download-artifact@d3f86a106a0bac45b974a628896c90dbdf5c8093"
    assert download["with"] == {"pattern": "release-sbom-*", "merge-multiple": True, "path": "${{ runner.temp }}/sbom"}
    for step in job["steps"]:
        assert "continue-on-error" not in step and "if" not in step, step


def test_release_files_get_the_published_digest_only_through_the_environment():
    step = _release_named("Dateien fürs Release")
    assert step["env"] == {
        "IMAGE": "${{ env.IMAGE_NAME }}-updater", "DIGEST": "${{ needs.updater-image.outputs.digest }}",
        "DECK_IMAGE": "${{ env.IMAGE_NAME }}", "DECK_DIGEST": "${{ needs.image.outputs.digest }}",
        "DOCK_IMAGE": "${{ env.DOCK_IMAGE_NAME }}", "DOCK_DIGEST": "${{ needs.dock-image.outputs.digest }}",
        "PELICAN_IMAGE": "${{ env.IMAGE_NAME }}-pelican", "PELICAN_DIGEST": "${{ needs.pelican-image.outputs.digest }}",
        "PELICAN_RESULT": "${{ needs.pelican-image.result }}",
        "REPOSITORY": "${{ github.repository }}",
    }
    assert "${{" not in step["run"]
    assert "\npython3 scripts/release_helper_assets.py files " in step["run"]


def test_only_the_gh_step_sees_the_token():
    step = _release_named(GH_STEP)
    assert step["env"] == {"GH_TOKEN": "${{ secrets.GITHUB_TOKEN }}", "GH_REPO": "${{ github.repository }}", "TAG": "${{ github.ref_name }}"}
    assert "${{" not in step["run"]
    others = [s for s in _release_job()["steps"] if s.get("name") != step["name"]]
    assert all("GH_TOKEN" not in str(s) and "secrets" not in str(s) for s in others)


def _gh_flags(job: dict) -> list[tuple[str, list[str]]]:
    import re
    import shlex

    return [
        (command, [token for token in shlex.split(rest) if token.startswith("-")])
        for step in job["steps"]
        for command, rest in re.findall(r"\bgh release (\w+) ([^\n;|&]*)", step.get("run", ""))
    ]


def test_the_release_job_never_publishes_and_never_sets_latest():
    import re

    job = _release_job()
    text = json.dumps(job, ensure_ascii=False)
    assert re.findall(r"draft\W{0,4}(?:false|0|f)\b|--latest|make_latest|\bgh api\b", text, re.IGNORECASE) == []
    assert _gh_flags(job) == [
        ("view", ["--json"]),
        ("upload", ["--clobber"]),
        ("edit", ["--notes-file"]),
        ("upload", []),
        ("create", ["--draft", "--verify-tag", "--title", "--notes-file"]),
    ]


# Ersatz für `gh` mit einem Release als Zustand, nach den Regeln von gh: `create` ohne `--draft` veröffentlicht, `edit`
# ändert nur, was als Schalter dasteht, `view`, `upload` und `edit` finden auch Entwürfe.
FAKE_GH = '''\
import json
import sys
from pathlib import Path

state, args = Path(sys.argv[1]), sys.argv[2:]
with (state / "calls.jsonl").open("a", encoding="utf-8") as log:
    log.write(json.dumps(args) + "\\n")
switches, values = {"--draft", "--latest", "--prerelease", "--verify-tag", "--clobber"}, {"--title", "--notes-file", "--json"}
flags, positional = {}, []
rest = iter(args[2:])
for arg in rest:
    name, eq, value = arg.partition("=")
    if name in switches:
        # Wie strconv.ParseBool in gh: alles andere ist ein Fehler.
        if not eq or value.lower() in ("1", "t", "true"):
            flags[name] = True
        elif value.lower() in ("0", "f", "false"):
            flags[name] = False
        else:
            sys.exit(f"invalid argument {value!r} for {name}")
    elif name in values:
        flags[name] = value if eq else next(rest)
    elif arg.startswith("-"):
        sys.exit(f"unknown flag: {arg}")
    else:
        positional.append(arg)
saved = state / "release.json"
release = json.loads(saved.read_text(encoding="utf-8")) if saved.exists() else None
command = args[1] if args[:1] == ["release"] else None
if command == "view" and (state / "view-error").exists():
    sys.exit((state / "view-error").read_text(encoding="utf-8"))
if command == "create":
    if release is not None:
        sys.exit("a release with the same tag name already exists")
    release = {"tag": positional[0], "draft": flags.get("--draft", False), "latest": flags.get("--latest"),
               "prerelease": flags.get("--prerelease", False), "title": flags.get("--title", ""), "body": "", "assets": {}}
elif command not in ("view", "upload", "edit"):
    sys.exit(f"not faked: {args}")
elif release is None or release["tag"] != positional[0]:
    sys.exit("release not found")
elif command == "view":
    fields = {"body": release["body"],
              "assets": [{"name": name} for name in release["assets"]]}
    print(json.dumps({key: fields[key] for key in flags["--json"].split(",")}))
    if (state / "publish-on-view").exists():
        release["draft"] = False
        saved.write_text(json.dumps(release), encoding="utf-8")
    sys.exit(0)
elif command == "edit":
    if (state / "edit-error").exists():
        sys.exit("HTTP 502: Bad Gateway")
    for flag, key in (("--draft", "draft"), ("--latest", "latest"), ("--prerelease", "prerelease"), ("--title", "title")):
        if flag in flags:
            release[key] = flags[flag]
if "--notes-file" in flags:
    release["body"] = Path(flags["--notes-file"]).read_bytes().decode("utf-8")
for path in positional[1:]:
    if command == "upload" and Path(path).name in release["assets"] and not flags.get("--clobber"):
        sys.exit("asset under the same name already exists")
    release["assets"][Path(path).name] = Path(path).read_text(encoding="utf-8")
saved.write_text(json.dumps(release), encoding="utf-8")
'''


def _fake_gh(tmp_path: Path, release: dict | None, view_error: str | None, fail_edit: bool,
             publish_on_view: bool) -> tuple[Path, Path]:
    import sys

    state = tmp_path / "github"
    state.mkdir()
    if release is not None:
        (state / "release.json").write_text(json.dumps(release), encoding="utf-8")
    if view_error is not None:
        (state / "view-error").write_text(view_error, encoding="utf-8")
    if fail_edit:
        (state / "edit-error").touch()
    if publish_on_view:
        (state / "publish-on-view").touch()
    (tmp_path / "fake_gh.py").write_text(FAKE_GH, encoding="utf-8")
    bin_dir = tmp_path / "bin"
    bin_dir.mkdir()
    (bin_dir / "gh").write_text(f'#!/bin/sh\nexec "{sys.executable}" -I "{tmp_path / "fake_gh.py"}" "{state}" "$@"\n', encoding="utf-8")
    (bin_dir / "gh").chmod(0o755)
    return bin_dir, state


def _sbom_assets(*, pelican: bool = True) -> dict[str, str]:
    images = ("deck", "dock", "updater", "pelican") if pelican else ("deck", "dock", "updater")
    return {f"{name}{suffix}": json.dumps({"image": name, "file": suffix})
            for name in images
            for suffix in ("-linux-amd64.spdx.json", "-linux-amd64.cdx.json", "-linux-arm64.spdx.json",
                           "-linux-arm64.cdx.json", ".sigstore.json")}


def _run_release(tmp_path: Path, release: dict | None = None, digest: str = DIGEST, *, version: str | None = None,
                 view_error: str | None = None, files_out: list | None = None, missing_asset: str | None = None,
                 fail_edit: bool = False, dock_digest: str = "sha256:" + "34" * 32,
                 deck_digest: str = "sha256:" + "12" * 32, remote_tags: tuple[str, ...] | None = None,
                 publish_on_view: bool = False, pelican: bool = True, pelican_digest: str = "sha256:" + "ef" * 32):
    """Führt die Release-Schritte in Bash aus und gibt Aufrufe und Zustand zurück."""
    import os
    import shutil
    import subprocess

    from nodvard_deck.version import __version__

    bash = shutil.which("bash")
    if bash is None or shutil.which("python3") is None:
        pytest.skip("braucht bash und python3 (wie der Runner von GitHub)")
    version = version or __version__
    bin_dir, state = _fake_gh(tmp_path, release and {"tag": f"v{version}", **release}, view_error, fail_edit, publish_on_view)
    runner_temp = tmp_path / "runner"
    runner_temp.mkdir()
    sbom = runner_temp / "sbom"
    sbom.mkdir()
    for name, content in _sbom_assets(pelican=pelican).items():
        if name != missing_asset:
            (sbom / name).write_text(content, encoding="utf-8")
    image = _workflow()["env"]["IMAGE_NAME"] + "-updater"
    env = {**os.environ, "VERSION": version, "IMAGE": image, "DIGEST": digest, "RUNNER_TEMP": runner_temp.as_posix(),
           "DECK_IMAGE": _workflow()["env"]["IMAGE_NAME"], "DECK_DIGEST": deck_digest,
           "DOCK_IMAGE": _workflow()["env"]["DOCK_IMAGE_NAME"], "DOCK_DIGEST": dock_digest,
           "PELICAN_IMAGE": _workflow()["env"]["IMAGE_NAME"] + "-pelican", "PELICAN_DIGEST": pelican_digest if pelican else "",
           "PELICAN_RESULT": "success" if pelican else "skipped",
           "REPOSITORY": "nodvard/deck", "PATH": f"{bin_dir}{os.pathsep}{os.environ['PATH']}"}
    gh_env = {**env, "GH_TOKEN": "x", "GH_REPO": "nodvard/deck", "TAG": f"v{version}"}

    def run(commands, step_env):
        return subprocess.run([bash, "-eo", "pipefail", "-c", commands], cwd=ROOT, env=step_env,
                              capture_output=True, text=True, timeout=30, check=False)

    done = run(_release_named("Dateien fürs Release")["run"], env)
    if files_out is not None:
        files_out.append(done)
    if done.returncode == 0:
        done = run(_release_named(GH_STEP)["run"], gh_env)
    if remote_tags is not None and (done.returncode == 0 or "helper-release" not in _registry_job()["needs"]):
        tagged = _run_registry_tags(run, env, remote_tags)
        if done.returncode == 0:
            done = tagged
    log, saved = state / "calls.jsonl", state / "release.json"
    calls = [json.loads(line) for line in log.read_text(encoding="utf-8").splitlines()] if log.exists() else []
    after = json.loads(saved.read_text(encoding="utf-8")) if saved.exists() else None
    return done, calls, after, runner_temp


def _run_registry_tags(run, env, remote_tags):
    stubs = '''\
docker() { printf '%s\\n' "$*" >> "$RUNNER_TEMP/registry-tags"; }
git() { printf '%s\\n' "$REMOTE_TAGS"; }
'''
    scripts = [
        stubs,
        _registry_named("Versions-Tags setzen")["run"],
        _registry_named("Höchste fertige Version")["run"],
        'if grep -Fxq "newest=true" "$GITHUB_OUTPUT"; then',
        _registry_named("Latest und Helfer-Tag 1 setzen")["run"],
        "fi",
    ]
    return run("\n".join(scripts), {
        **env, **_workflow()["env"], "UPDATER_DIGEST": env["DIGEST"],
        "GITHUB_OUTPUT": env["RUNNER_TEMP"] + "/newest",
        "REMOTE_TAGS": "\n".join(f"{'a' * 40}\trefs/tags/{tag}" for tag in remote_tags),
    })


def _old_section() -> str:
    return "<!-- nodvard-helper-digest -->\n## Update-Helfer / Update helper\n\nsha256:" + "cd" * 32 + "\n<!-- /nodvard-helper-digest -->"


def _assert_installer_digest(out: Path, release: dict) -> None:
    digest = hashlib.sha256((out / INSTALLER).read_bytes()).hexdigest()
    version = release["tag"].removeprefix("v")
    assert f"SHA256 von `{INSTALLER}` für Version {version}:\n\n`{digest}`" in release["body"].replace("\r\n", "\n")


def test_a_new_release_is_only_a_draft_with_the_text_the_pinned_file_and_the_digest(tmp_path):
    done, calls, release, runner_temp = _run_release(tmp_path, version="0.11.0")
    assert done.returncode == 0, done.stderr
    assert [c[:2] for c in calls] == [["release", "view"], ["release", "create"]]
    out = runner_temp / "release"
    image = _workflow()["env"]["IMAGE_NAME"] + "-updater"
    pinned = (out / COMPOSE).read_text(encoding="utf-8")
    assert f"image: {image}@{DIGEST}" in pinned and f"image: {image}:1" not in pinned
    dock = release["assets"][DOCK_ASSET]
    yaml = pytest.importorskip("yaml")
    dock_source = yaml.safe_load(dock)["services"]["nodvard-dock"]["image"]
    assert dock_source == "ghcr.io/nodvard/dock@sha256:" + "34" * 32
    assert f"| dock | `{dock_source}` |" in release["body"]
    assert release == {
        "tag": "v0.11.0", "draft": True, "latest": None, "prerelease": False,
        "title": (out / "release-title.txt").read_text(encoding="utf-8").strip(),
        "body": (out / "release-notes.md").read_bytes().decode("utf-8"),
        "assets": {COMPOSE: pinned, INSTALLER: (out / INSTALLER).read_text(encoding="utf-8"),
                   DOCK_ASSET: (out / DOCK_ASSET).read_text(encoding="utf-8"), **_sbom_assets()},
    }
    _assert_installer_digest(out, release)
    assert f"| pelican | `ghcr.io/nodvard/deck-pelican@sha256:{'ef' * 32}` |" in release["body"]
    assert release["title"].startswith("Nodvard Deck 0.11.0 – ")
    assert release["body"].splitlines()[0] == "*English version: [below](#english).*"
    assert f"`{image}@{DIGEST}`" in release["body"]
    for name, sha in (("deck", "12" * 32), ("dock", "34" * 32), ("deck-updater", "ab" * 32)):
        source = f"ghcr.io/nodvard/{name}@sha256:{sha}"
        assert f"`{source}`" in release["body"]
        assert f"gh attestation verify oci://{source}" in release["body"]
    assert release["body"].count("<!-- nodvard-helper-digest -->") == 1
    assert release["body"].count("<!-- /nodvard-helper-digest -->") == 1
    assert "::notice::Entwurf für v0.11.0 angelegt." in done.stdout


def test_an_existing_draft_keeps_title_status_and_text_around_the_section(tmp_path):
    body = f"Von Hand geschrieben.\r\n\r\n{_old_section()}\r\n\r\nDarunter auch.\r\n"
    draft = {"draft": True, "latest": None, "prerelease": False, "title": "Von Hand", "body": body, "assets": {}}
    done, calls, release, runner_temp = _run_release(tmp_path, draft, version="0.11.0")
    assert done.returncode == 0, done.stderr
    assert [c[:2] for c in calls] == [["release", "view"], ["release", "upload"], ["release", "edit"], ["release", "upload"]]
    assert Path(calls[-1][-1]).name == DOCK_ASSET and "--clobber" not in calls[-1]
    out = runner_temp / "release"
    section = (out / "helper-digest.md").read_text(encoding="utf-8").rstrip("\n")
    assert release == {
        **draft, "tag": "v0.11.0",
        "body": f"Von Hand geschrieben.\r\n\r\n{section}\r\n\r\nDarunter auch.\r\n",
        "assets": {
            COMPOSE: (out / COMPOSE).read_text(encoding="utf-8"),
            INSTALLER: (out / INSTALLER).read_text(encoding="utf-8"),
            DOCK_ASSET: (out / DOCK_ASSET).read_text(encoding="utf-8"),
            **_sbom_assets(),
        },
    }
    _assert_installer_digest(out, release)
    assert "::notice::v0.11.0 ergänzt" in done.stdout


def test_a_published_release_stays_published_and_gets_the_new_file(tmp_path):
    published = {"draft": False, "latest": True, "prerelease": False, "title": "Schon draußen", "body": "Von Hand.",
                 "assets": {COMPOSE: "alt\n", INSTALLER: "alt\n"}}
    done, _, release, runner_temp = _run_release(tmp_path, published)
    assert done.returncode == 0, done.stderr
    out = runner_temp / "release"
    assert release == {
        **published, "tag": release["tag"],
        "body": "Von Hand.\n\n" + (out / "helper-digest.md").read_text(encoding="utf-8"),
        "assets": {
            COMPOSE: (out / COMPOSE).read_text(encoding="utf-8"),
            INSTALLER: (out / INSTALLER).read_text(encoding="utf-8"),
            DOCK_ASSET: (out / DOCK_ASSET).read_text(encoding="utf-8"),
            **_sbom_assets(),
        },
    }
    _assert_installer_digest(out, release)


@pytest.mark.parametrize("has_digest", [True, False], ids=["anderer-digest", "anhang-ohne-digest"])
def test_a_release_rerun_cannot_replace_the_published_dock_digest(tmp_path, has_digest):
    first, rerun = tmp_path / "first", tmp_path / "rerun"
    first.mkdir()
    rerun.mkdir()
    done, _, published, _ = _run_release(first)
    assert done.returncode == 0, done.stderr
    published["draft"] = False
    if not has_digest:
        published["body"] = "Von Hand."
    done, calls, release, _ = _run_release(rerun, published, dock_digest="sha256:" + "56" * 32)
    assert release == published
    assert [c[:2] for c in calls] == [["release", "view"]]
    assert done.returncode == 1 and "Dock-Digest" in done.stderr


@pytest.mark.parametrize("draft", [True, False], ids=["entwurf", "veröffentlicht"])
def test_a_rejected_rerun_does_not_move_any_image_tags(tmp_path, draft):
    first, rerun = tmp_path / "first", tmp_path / "rerun"
    first.mkdir()
    rerun.mkdir()
    version = "0.12.2"
    remote_tags = (f"v{version}",)
    done, _, previous, first_runner = _run_release(first, version=version, remote_tags=remote_tags)
    assert done.returncode == 0, done.stderr
    assert _registry_calls(first_runner) == [
        ["--tag", "ghcr.io/nodvard/deck:0.12.2", "--tag", "ghcr.io/nodvard/deck:0.12", "ghcr.io/nodvard/deck@sha256:" + "12" * 32],
        ["--tag", "ghcr.io/nodvard/deck-pelican:0.12.2", "--tag", "ghcr.io/nodvard/deck-pelican:0.12", "ghcr.io/nodvard/deck-pelican@sha256:" + "ef" * 32],
        ["--tag", "ghcr.io/nodvard/deck-updater:0.12.2", f"ghcr.io/nodvard/deck-updater@{DIGEST}"],
        ["--tag", "ghcr.io/nodvard/dock:0.12.2", "ghcr.io/nodvard/dock@sha256:" + "34" * 32],
        ["--tag", "ghcr.io/nodvard/deck:latest", "ghcr.io/nodvard/deck@sha256:" + "12" * 32],
        ["--tag", "ghcr.io/nodvard/deck-updater:1", f"ghcr.io/nodvard/deck-updater@{DIGEST}"],
        ["--tag", "ghcr.io/nodvard/dock:latest", "ghcr.io/nodvard/dock@sha256:" + "34" * 32],
    ]
    previous["draft"] = draft
    done, calls, release, runner_temp = _run_release(
        rerun, previous, version=version, remote_tags=remote_tags, digest="sha256:" + "78" * 32,
        dock_digest="sha256:" + "56" * 32, deck_digest="sha256:" + "90" * 32, pelican_digest="sha256:" + "bc" * 32,
    )
    assert done.returncode == 1 and "Dock-Digest" in done.stderr
    assert not (runner_temp / "registry-tags").exists()
    assert [c[:2] for c in calls] == [["release", "view"]]
    assert release == previous


def test_a_release_without_pelican_uses_only_the_other_images(tmp_path):
    done, _, release, runner_temp = _run_release(tmp_path, pelican=False, version="0.11.0", remote_tags=("v0.11.0",))
    assert done.returncode == 0, done.stderr
    assert set(release["assets"]) == {COMPOSE, INSTALLER, DOCK_ASSET, *_sbom_assets(pelican=False)}
    assert "pelican" not in release["body"]
    assert len(_registry_calls(runner_temp)) == 6
    assert all("pelican" not in arg for call in _registry_calls(runner_temp) for arg in call)


def test_a_missing_pelican_digest_after_build_stops_the_release(tmp_path):
    done, calls, release, _ = _run_release(tmp_path, pelican_digest="")
    assert done.returncode == 1 and "Für pelican fehlen Image oder Digest" in done.stderr
    assert calls == [] and release is None


def _registry_calls(runner_temp):
    return [line.split()[3:] for line in (runner_temp / "registry-tags").read_text(encoding="utf-8").splitlines()]


def test_an_older_run_finishing_late_only_sets_its_version_tags(tmp_path):
    newer, older = tmp_path / "newer", tmp_path / "older"
    newer.mkdir()
    older.mkdir()
    remote_tags = ("v0.12.2", "v0.13.0")
    done, _, _, newer_runner = _run_release(newer, version="0.13.0", remote_tags=remote_tags)
    assert done.returncode == 0, done.stderr
    assert any("ghcr.io/nodvard/dock:latest" in call for call in _registry_calls(newer_runner))
    done, _, _, older_runner = _run_release(older, version="0.12.2", remote_tags=remote_tags)
    assert done.returncode == 0, done.stderr
    assert {call[1] for call in _registry_calls(older_runner)} == {
        "ghcr.io/nodvard/deck:0.12.2", "ghcr.io/nodvard/deck-pelican:0.12.2",
        "ghcr.io/nodvard/deck-updater:0.12.2", "ghcr.io/nodvard/dock:0.12.2",
    }


@pytest.mark.parametrize("same_digest", [False, True], ids=["anderer-digest", "gleicher-digest"])
def test_publishing_a_draft_during_a_rerun_preserves_the_dock_attachment(tmp_path, same_digest):
    first, rerun = tmp_path / "first", tmp_path / "rerun"
    first.mkdir()
    rerun.mkdir()
    done, _, draft, _ = _run_release(first)
    assert done.returncode == 0, done.stderr
    dock_digest = "sha256:" + ("34" if same_digest else "56") * 32
    done, calls, release, _ = _run_release(rerun, draft, fail_edit=True, dock_digest=dock_digest, publish_on_view=True)
    assert not release["draft"] and release["body"] == draft["body"]
    assert release["assets"][DOCK_ASSET] == draft["assets"][DOCK_ASSET]
    assert all(Path(arg).name != DOCK_ASSET for call in calls for arg in call)
    if same_digest:
        assert [c[:2] for c in calls] == [["release", "view"], ["release", "upload"], ["release", "edit"]]
        assert "HTTP 502" in done.stderr
    else:
        assert [c[:2] for c in calls] == [["release", "view"]]
        assert "Dock-Digest" in done.stderr
    assert done.returncode != 0


def test_a_published_release_can_be_updated_with_the_same_dock_digest(tmp_path):
    first, rerun = tmp_path / "first", tmp_path / "rerun"
    first.mkdir()
    rerun.mkdir()
    done, _, published, _ = _run_release(first)
    assert done.returncode == 0, done.stderr
    published["draft"] = False
    done, calls, release, _ = _run_release(rerun, published, digest="sha256:" + "cd" * 32)
    assert done.returncode == 0, done.stderr
    assert [c[:2] for c in calls] == [["release", "view"], ["release", "upload"], ["release", "edit"]]
    assert release["draft"] is False and release["body"] != published["body"]
    assert release["assets"][DOCK_ASSET] == published["assets"][DOCK_ASSET]


@pytest.mark.parametrize("body", [
    "Oben.\n\n<!-- nodvard-helper-digest -->\nalt\n\nVon Hand darunter.\n",
    f"Oben.\n\n{_old_section()}\n\n{_old_section()}\n",
], ids=["ohne-ende", "doppelt"])
def test_a_broken_section_in_a_draft_changes_nothing(tmp_path, body):
    draft = {"draft": True, "latest": None, "prerelease": False, "title": "Von Hand", "body": body, "assets": {}}
    done, calls, release, _ = _run_release(tmp_path, draft)
    assert done.returncode == 1 and "nicht genau einmal vollständig" in done.stderr
    assert [c[:2] for c in calls] == [["release", "view"]]
    assert release == {**draft, "tag": release["tag"]}


def test_another_error_when_looking_up_the_release_stops_the_job(tmp_path):
    done, calls, release, _ = _run_release(tmp_path, view_error="HTTP 502: Bad Gateway")
    assert done.returncode == 1 and "HTTP 502" in done.stderr
    assert [c[:2] for c in calls] == [["release", "view"]] and release is None


@pytest.mark.parametrize(("version", "warned"), [("0.11.0", False), ("99.0.0", True)])
def test_a_missing_release_text_gives_a_warning(tmp_path, version, warned):
    assert (ROOT / "docs" / "release-notes" / "0.11.0.md").is_file()
    files: list = []
    done, _, _, _ = _run_release(tmp_path, version=version, files_out=files)
    assert done.returncode == 0, done.stderr
    assert ("::warning::docs/release-notes/99.0.0.md fehlt" in files[0].stdout) == warned


def test_a_bad_digest_stops_before_anything_reaches_github(tmp_path):
    done, calls, release, runner_temp = _run_release(tmp_path, digest="")
    assert done.returncode == 1 and "Kein Digest" in done.stderr
    assert calls == [] and release is None and not (runner_temp / "release").exists()


@pytest.mark.parametrize("missing", list(_sbom_assets()))
def test_missing_sbom_or_attestation_stops_before_github(tmp_path, missing):
    done, calls, release, _ = _run_release(tmp_path, missing_asset=missing)
    assert done.returncode != 0
    assert calls == [] and release is None


@pytest.mark.parametrize(("job_name", "name", "image"), [
    ("image", "deck", "${{ env.IMAGE_NAME }}"),
    ("dock-image", "dock", "${{ env.DOCK_IMAGE_NAME }}"),
    ("updater-image", "updater", "${{ env.IMAGE_NAME }}-updater"),
    ("pelican-image", "pelican", "${{ env.IMAGE_NAME }}-pelican"),
])
def test_all_images_publish_sbom_and_signed_provenance(job_name, name, image):
    job = _workflow()["jobs"][job_name]
    steps = job["steps"]
    build = next(s for s in steps if s.get("id") == "build")
    assert build["with"]["sbom"] is True
    assert build["with"]["provenance"] == "mode=max"
    assert job["outputs"]["digest"] == "${{ steps.build.outputs.digest }}"
    attest = next(s for s in steps if s.get("id") == "attest")
    assert attest["uses"].split("@")[0] == "actions/attest-build-provenance"
    assert attest["with"] == {"subject-name": image, "subject-digest": "${{ steps.build.outputs.digest }}",
                              "push-to-registry": True}
    syft = next(s for s in steps if s.get("id") == "syft")
    assert syft["uses"].split("@")[0] == "anchore/sbom-action/download-syft"
    assert syft["with"] == {"syft-version": "v1.33.0"}
    scan = next(s for s in steps if s.get("name") == "Bausteinlisten erzeugen")
    assert scan["env"] == {"IMAGE": image, "DIGEST": "${{ steps.build.outputs.digest }}",
                           "SYFT": "${{ steps.syft.outputs.cmd }}", "BUNDLE": "${{ steps.attest.outputs.bundle-path }}"}
    assert "${{" not in scan["run"]
    upload = next(s for s in steps if s.get("name") == "Bausteinlisten ablegen")
    assert upload["uses"].split("@")[0] == "actions/upload-artifact"
    assert upload["with"] == {"name": f"release-sbom-{name}", "path": "${{ runner.temp }}/sbom/*",
                              "if-no-files-found": "error", "overwrite": True}
    assert steps.index(build) < steps.index(attest) < steps.index(scan) < steps.index(upload)
    for step in (build, attest, syft, scan, upload):
        assert "if" not in step and "continue-on-error" not in step


def _run_sbom(tmp_path: Path, job_name: str, fail: bool):
    import os
    import shutil
    import subprocess
    import sys

    bash = shutil.which("bash")
    if bash is None:
        pytest.skip("braucht bash wie der Runner von GitHub")
    fake = tmp_path / "syft.py"
    fake.write_text('''\
import json
import sys
from pathlib import Path

args = sys.argv[1:]
with Path(__file__).with_suffix(".jsonl").open("a") as log:
    log.write(json.dumps(args) + "\\n")
if Path(__file__).with_suffix(".fail").exists():
    sys.exit(2)
for i, arg in enumerate(args):
    if arg == "-o":
        fmt, path = args[i + 1].split("=", 1)
        Path(path).write_text(json.dumps({"format": fmt, "source": args[0]}))
''', encoding="utf-8")
    syft = tmp_path / "syft"
    syft.write_text(f'#!/bin/sh\nexec "{sys.executable}" "{fake}" "$@"\n', encoding="utf-8")
    syft.chmod(0o755)
    if fail:
        fake.with_suffix(".fail").touch()
    bundle = tmp_path / "bundle.json"
    bundle.write_text('{"signed":true}', encoding="utf-8")
    env = {**os.environ, "IMAGE": "ghcr.io/nodvard/test", "DIGEST": DIGEST, "SYFT": str(syft),
           "BUNDLE": str(bundle), "RUNNER_TEMP": str(tmp_path)}
    step = next(s for s in _workflow()["jobs"][job_name]["steps"] if s.get("name") == "Bausteinlisten erzeugen")
    done = subprocess.run([bash, "-eo", "pipefail", "-c", step["run"]], env=env, cwd=ROOT,
                          capture_output=True, text=True, check=False)
    calls = [json.loads(line) for line in fake.with_suffix(".jsonl").read_text().splitlines()]
    return done, calls


@pytest.mark.parametrize(("job_name", "name"), [
    ("image", "deck"), ("dock-image", "dock"), ("updater-image", "updater"), ("pelican-image", "pelican"),
])
def test_sboms_scan_the_published_digest_for_each_platform(tmp_path, job_name, name):
    done, calls = _run_sbom(tmp_path, job_name, False)
    assert done.returncode == 0, done.stderr
    assert len(calls) == 2
    for args, arch in zip(calls, ("amd64", "arm64"), strict=True):
        assert args == [f"registry:ghcr.io/nodvard/test@{DIGEST}", "--platform", f"linux/{arch}",
                        "-o", f"spdx-json={tmp_path}/sbom/{name}-linux-{arch}.spdx.json",
                        "-o", f"cyclonedx-json={tmp_path}/sbom/{name}-linux-{arch}.cdx.json"]
    out = tmp_path / "sbom"
    assert {p.name for p in out.iterdir()} == {n for n in _sbom_assets() if n.startswith(name + ".") or n.startswith(name + "-")}
    assert (out / f"{name}.sigstore.json").read_text() == '{"signed":true}'


@pytest.mark.parametrize("job_name", ["image", "dock-image", "updater-image", "pelican-image"])
def test_a_failed_sbom_scan_stops_the_step(tmp_path, job_name):
    done, calls = _run_sbom(tmp_path, job_name, True)
    assert done.returncode == 2 and len(calls) == 1
    assert list((tmp_path / "sbom").iterdir()) == []


def test_sbom_user_guides_are_linked_and_cover_formats_digests_and_provenance():
    index = (ROOT / "docs" / "README.md").read_text(encoding="utf-8")
    for path in ("BAUSTEINLISTE.md", "en/SBOM.md"):
        assert f"]({path})" in index
        text = (ROOT / "docs" / path).read_text(encoding="utf-8")
        for command in ("docker buildx imagetools inspect", "gh attestation verify", "--source-ref refs/tags/"):
            assert command in text
        for value in ("SPDX", "CycloneDX", "packages", "components", "amd64", "arm64", ".SBOM", ".Provenance"):
            assert value in text
        for image in ("deck", "dock", "deck-updater", "deck-pelican"):
            assert f"ghcr.io/nodvard/{image}" in text


def test_publishing_guide_explains_the_optional_attestation_check():
    path = ROOT / "docs" / "VEROEFFENTLICHEN.md"
    if not path.is_file():
        pytest.skip("interne Release-Anleitung fehlt im öffentlichen Repository")
    guide = path.read_text(encoding="utf-8")
    assert "## Bausteinliste und Herkunft prüfen" in guide
    assert "--verify-attestation" in guide and "](BAUSTEINLISTE.md)" in guide


def test_debian_sources_are_archived_before_each_version_tag():
    jobs = _workflow()["jobs"]
    for name in ("image", "dock-image", "updater-image"):
        steps = jobs[name]["steps"]
        build = next(s for s in steps if s.get("id") == "build")
        tag = next(s for s in steps if s.get("name") == "Versions-Tag setzen")
        archive = [s for s in steps if "scripts/release_debian_sources.py" in s.get("run", "")]
        assert len(archive) == 1, name
        step = archive[0]
        assert steps.index(build) < steps.index(step) < steps.index(tag)
        assert "if" not in step and "continue-on-error" not in step
        assert step["env"] == {"IMAGE": build["with"]["outputs"].split("name=")[1].split(",")[0],
                               "DIGEST": "${{ steps.build.outputs.digest }}"}
        assert 'python3 scripts/release_debian_sources.py "$IMAGE" "$DIGEST"' in step["run"]
        assert step["run"].endswith(' "$RUNNER_TEMP/debian-sources.txt"')
        proof = steps[steps.index(step) + 1]
        assert proof.get("uses") == next(s["uses"] for s in steps if s.get("id") == "attest")
        assert proof["with"] == {"subject-path": "${{ runner.temp }}/debian-sources.txt"}
        assert "if" not in proof and "continue-on-error" not in proof
        assert steps.index(proof) < steps.index(tag)


def test_debian_sources_changelog_entry():
    import tomllib

    changelog = ROOT / "backend/src/nodvard_deck/changelog"
    entries = [entry for folder in ("unreleased", "versions") for path in (changelog / folder).glob("*.toml")
               for entry in tomllib.loads(path.read_text(encoding="utf-8"))["entries"]]
    assert any(e["kind"] == "dokumentation" and "Debian" in e["text"] and "Quelltext" in e["text"] for e in entries)


def test_sbom_changelog_entry_is_a_security_change():
    import tomllib

    changelog = ROOT / "backend/src/nodvard_deck/changelog"
    entries = [entry for folder in ("unreleased", "versions") for path in (changelog / folder).glob("*.toml")
               for entry in tomllib.loads(path.read_text(encoding="utf-8"))["entries"]]
    assert any(entry["kind"] == "sicherheit" and "Bausteinlisten" in entry["text"] and "Herkunft" in entry["text"]
               for entry in entries)


# ---------------------------------------------------------------------------
# Job `dock-image`: Nodvard Dock, das Dashboard nur mit dem Modul docker
# ---------------------------------------------------------------------------

DOCK_COMPOSE = ROOT / "deploy" / "nodvard-dock" / "compose.yml"


def _dock_job() -> dict:
    return _workflow()["jobs"]["dock-image"]


def _dock_step(uses_prefix: str) -> tuple[int, dict]:
    found = [(i, s) for i, s in enumerate(_dock_job()["steps"]) if str(s.get("uses", "")).split("@")[0] == uses_prefix]
    assert len(found) == 1, f"genau ein Schritt mit {uses_prefix} erwartet"
    return found[0]


def _dock_named(name: str) -> tuple[int, dict]:
    found = [(i, s) for i, s in enumerate(_dock_job()["steps"]) if s.get("name") == name]
    assert len(found) == 1, f"genau ein Schritt {name!r} erwartet"
    return found[0]


def test_dock_image_name_sits_next_to_the_dashboard_name():
    from nodvard_deck.version import __version__

    yaml = pytest.importorskip("yaml")
    env = _workflow()["env"]
    assert env["DOCK_IMAGE_NAME"] == "ghcr.io/nodvard/dock"
    assert env["DOCK_IMAGE_NAME"].rsplit("/", 1)[0] == env["IMAGE_NAME"].rsplit("/", 1)[0]
    assert RELEASE.read_text(encoding="utf-8").count("ghcr.io/nodvard/dock") == 1
    _, meta = _dock_step("docker/metadata-action")
    assert meta["with"]["images"] == "${{ env.DOCK_IMAGE_NAME }}"
    compose = yaml.safe_load(DOCK_COMPOSE.read_text(encoding="utf-8"))
    assert compose["services"]["nodvard-dock"]["image"] == (
        f"{env['DOCK_IMAGE_NAME']}:${{NODVARD_DOCK_VERSION:-{__version__}}}"
    )


def test_dock_image_waits_for_the_dashboard_image():
    # Ein Tag, das "Tag passt zu version.py" ablehnt, bringt so auch kein Dock-Image.
    job = _dock_job()
    assert job["needs"] == "image"
    assert set(job) == {"needs", "runs-on", "permissions", "outputs", "steps"}, sorted(job)


def test_dock_prerelease_tag_points_to_the_checked_digest():
    _, build = _dock_step("docker/build-push-action")
    assert "tags" not in build["with"]
    assert build["with"]["outputs"].split(",") == [
        "type=image", "name=${{ env.DOCK_IMAGE_NAME }}", "push-by-digest=true", "name-canonical=true", "push=true",
    ]
    check_index, _ = _dock_named("Prüfung am Digest (amd64 und arm64)")
    tag_index, tag = _dock_named("Versions-Tag setzen")
    assert check_index < tag_index
    assert tag["env"] == {"IMAGE": "${{ env.DOCK_IMAGE_NAME }}", "DIGEST": "${{ steps.build.outputs.digest }}"}
    assert tag["run"] == 'docker buildx imagetools create --tag "$IMAGE:$VERSION" "$IMAGE@$DIGEST"'
    assert tag["if"] == "${{ contains(github.ref_name, '-') }}"
    assert "continue-on-error" not in tag


def test_dock_image_is_the_dashboard_dockerfile_with_only_the_docker_module():
    _dock_step("docker/setup-qemu-action")
    _dock_step("docker/setup-buildx-action")
    _, build = _dock_step("docker/build-push-action")
    args = build["with"]
    assert build["id"] == "build"
    assert args["file"] == "deploy/Dockerfile"
    assert args["context"] == "."
    assert args["platforms"] == "linux/amd64,linux/arm64"
    assert args["outputs"] == "type=image,name=${{ env.DOCK_IMAGE_NAME }},push-by-digest=true,name-canonical=true,push=true"
    assert args["labels"] == "${{ steps.meta.outputs.labels }}"
    assert dict(line.split("=", 1) for line in args["build-args"].strip().splitlines()) == {
        "VERSION": "${{ env.VERSION }}",
        "IMAGE": "${{ env.DOCK_IMAGE_NAME }}",
        "EDITION": "dock",
        "NODVARD_DECK_EXTENSIONS": "docker",
        "APT_REFRESH": "${{ github.run_id }}",
    }


def test_dock_image_reads_the_dashboard_cache_but_writes_its_own():
    _, build = _dock_step("docker/build-push-action")
    dashboard = _step("docker/build-push-action")["with"]
    assert build["with"]["cache-from"].split() == [dashboard["cache-from"], "type=gha,scope=dock"]
    assert build["with"]["cache-to"] == "type=gha,scope=dock,mode=max"
    assert "scope=" not in dashboard["cache-to"]


def test_dock_labels():
    _, meta = _dock_step("docker/metadata-action")
    args = meta["with"]
    labels = args["labels"]
    for label in ("org.opencontainers.image.title=Nodvard Dock", "org.opencontainers.image.source=",
                  "org.opencontainers.image.version=${{ env.VERSION }}",
                  "org.opencontainers.image.licenses=PolyForm-Noncommercial-1.0.0"):
        assert label in labels, label


def test_dock_version_login_and_actions_as_for_the_dashboard():
    _, step = _dock_named("Version aus dem Tag")
    _, dashboard = _named("Version aus dem Tag")
    assert step == dashboard
    _, login = _dock_step("docker/login-action")
    assert login["with"] == {"registry": "ghcr.io", "username": "${{ github.actor }}", "password": "${{ secrets.GITHUB_TOKEN }}"}
    pinned = {str(s["uses"]).split("@")[0]: s["uses"] for s in _steps() if "uses" in s}
    for step in _dock_job()["steps"]:
        if "uses" in step:
            assert step["uses"] == pinned[str(step["uses"]).split("@")[0]], step["uses"]


def test_dock_version_tag_uses_the_checked_digest():
    build_index, build = _dock_step("docker/build-push-action")
    check_index, check = _dock_named("Prüfung am Digest (amd64 und arm64)")
    tag_index, tag = _dock_named("Versions-Tag setzen")
    assert build_index < check_index < tag_index
    assert "tags" not in build["with"]
    assert "push-by-digest=true" in build["with"]["outputs"]
    assert tag["env"] == check["env"]
    assert tag["run"] == 'docker buildx imagetools create --tag "$IMAGE:$VERSION" "$IMAGE@$DIGEST"'
    stable_tag = _registry_named("Versions-Tags setzen")
    assert stable_tag["env"]["DOCK_DIGEST"] == "${{ needs.dock-image.outputs.digest }}"
    assert 'docker buildx imagetools create --tag "$DOCK_IMAGE_NAME:$VERSION" "$DOCK_IMAGE_NAME@$DOCK_DIGEST"' in stable_tag["run"].splitlines()


def test_dock_latest_moves_only_after_the_check_and_only_for_the_newest_version():
    tags_job = _registry_job()
    assert "dock-image" in tags_job["needs"]
    versions, newest, latest = tags_job["steps"][-3:]
    assert versions == _registry_named("Versions-Tags setzen")
    assert newest["id"] == "newest"
    assert latest["if"] == "${{ steps.newest.outputs.newest == 'true' }}"
    assert latest["env"]["DOCK_DIGEST"] == "${{ needs.dock-image.outputs.digest }}"
    assert 'docker buildx imagetools create --tag "$DOCK_IMAGE_NAME:latest" "$DOCK_IMAGE_NAME@$DOCK_DIGEST"' in latest["run"].splitlines()


def test_dock_check_precedes_any_tag_and_cannot_be_ignored():
    steps = _dock_job()["steps"]
    build_index, _ = _dock_step("docker/build-push-action")
    check_index, check = _dock_named("Prüfung am Digest (amd64 und arm64)")
    version_index, _ = _dock_named("Versions-Tag setzen")
    assert build_index < check_index < version_index == len(steps) - 1
    environment = {"IMAGE": "${{ env.DOCK_IMAGE_NAME }}", "DIGEST": "${{ steps.build.outputs.digest }}"}
    assert set(check) == {"name", "env", "run"}, sorted(check)
    assert check["env"] == environment
    assert "${{" not in check["run"], "Image und Digest nur über die Umgebung, nie in den Befehl eingesetzt"
    assert "||" not in check["run"] and "set +e" not in check["run"]
    for step in steps:
        assert "continue-on-error" not in step, step
        if "if" in step:
            assert step.get("name") == "Versions-Tag setzen", step


def test_final_tags_wait_for_the_release_and_use_checked_digests():
    job = _registry_job()
    assert job["needs"] == ["image", "pelican-image", "updater-image", "dock-image", "helper-release"]
    assert job["if"] == "${{ !cancelled() && needs.helper-release.result == 'success' }}"
    assert "continue-on-error" not in job
    checkout, setup, login, version, versions, newest, latest = job["steps"]
    assert checkout["uses"] == _steps()[0]["uses"]
    assert setup == _dock_step("docker/setup-buildx-action")[1]
    assert login == _dock_step("docker/login-action")[1]
    assert version == _named("Version aus dem Tag")[1]
    assert newest["id"] == "newest" and "${{" not in newest["run"]
    assert all("continue-on-error" not in step for step in job["steps"])
    assert all("if" not in step for step in job["steps"][:-1])
    assert latest["env"] == {
        "DECK_DIGEST": "${{ needs.image.outputs.digest }}",
        "UPDATER_DIGEST": "${{ needs.updater-image.outputs.digest }}",
        "DOCK_DIGEST": "${{ needs.dock-image.outputs.digest }}",
    }
    assert versions["env"] == {**latest["env"], "PELICAN_DIGEST": "${{ needs.pelican-image.outputs.digest }}"}


def test_dock_latest_rechecks_remote_tags_under_a_shared_lock():
    job = _registry_job()
    assert "helper-release" in job["needs"]
    lock = job.get("concurrency", {})
    assert lock.get("group") == "release-image-tags"
    assert lock.get("queue") == "max", "ein wartender Lauf darf keinen anderen Versionslauf verdrängen"
    assert lock.get("cancel-in-progress") is not True
    _, newest, latest = job["steps"][-3:]
    assert "git ls-remote --tags --refs origin" in newest["run"]
    assert "if" not in newest and "continue-on-error" not in newest
    assert latest["if"] == "${{ steps.newest.outputs.newest == 'true' }}"


@pytest.mark.parametrize("name", ["image", "pelican-image", "updater-image", "dock-image"])
def test_a_rejected_release_cannot_move_final_tags_from_a_build_job(name):
    job = _workflow()["jobs"][name]
    build = next(step["with"] for step in job["steps"] if step.get("id") == "build")
    assert "tags" not in build and "push-by-digest=true" in build["outputs"]
    for step in job["steps"]:
        if "imagetools create" in step.get("run", ""):
            assert step["if"] == "${{ contains(github.ref_name, '-') }}"


def _run_dock_check(tmp_path: Path, modules: list[str], *, tesseract: bool = False, fail: bool = False):
    """Führt die Prüfung mit einem nachgebauten `docker` aus, das den Befehl im Container hier auf einen Ordner lenkt."""
    import os
    import shutil
    import subprocess
    import sys

    if sys.platform == "win32":
        pytest.skip("braucht POSIX-Pfade und Symlinks (wie der Runner von GitHub)")
    bash, sh = shutil.which("bash"), shutil.which("sh")
    tools = {name: shutil.which(name) for name in ("ls", "tr", "sed")}
    if bash is None or sh is None or None in tools.values():
        pytest.skip("braucht bash, sh, ls, tr und sed (wie der Runner von GitHub)")
    for module in modules:
        (tmp_path / "app" / "extensions" / module).mkdir(parents=True)
    image_bin = tmp_path / "image-bin"
    image_bin.mkdir()
    for name in ("ls", "tr"):
        (image_bin / name).symlink_to(tools[name])
    if tesseract:
        (image_bin / "tesseract").write_text("#!/bin/sh\n", encoding="utf-8")
        (image_bin / "tesseract").chmod(0o755)
    host_bin = tmp_path / "host-bin"
    host_bin.mkdir()
    (host_bin / "docker").write_text(
        "#!/bin/sh\n"
        'echo "$*" >> "$FAKE_ROOT/calls"\n'
        'if [ "$1" = run ]; then\n'
        '  [ -n "$FAKE_FAIL" ] && exit 125\n'
        '  while [ "$1" != -c ]; do shift; done\n'
        f'  script="$(printf \'%s\' "$2" | {tools["sed"]} "s#/app/extensions#$FAKE_ROOT/app/extensions#")"\n'
        f'  exec env -i LC_ALL=C PATH="$FAKE_ROOT/image-bin" {sh} -c "$script"\n'
        "fi\n",
        encoding="utf-8",
    )
    (host_bin / "docker").chmod(0o755)
    _, check = _dock_named("Prüfung am Digest (amd64 und arm64)")
    env = {**os.environ, "PATH": f"{host_bin}{os.pathsep}{os.environ.get('PATH', '')}", "FAKE_ROOT": str(tmp_path),
           "IMAGE": "ghcr.io/nodvard/dock", "DIGEST": "sha256:" + "a" * 64, "FAKE_FAIL": "1" if fail else ""}
    done = subprocess.run([bash, "-eo", "pipefail", "-c", check["run"]], cwd=tmp_path, env=env, capture_output=True,
                          text=True, check=False)
    calls = (tmp_path / "calls").read_text(encoding="utf-8").splitlines() if (tmp_path / "calls").exists() else []
    return done, calls


def test_dock_check_passes_with_only_the_docker_module_on_both_platforms(tmp_path):
    done, calls = _run_dock_check(tmp_path, ["_shared", "docker"])
    assert done.returncode == 0, done.stderr
    runs = [call for call in calls if call.startswith("run ")]
    assert [call.split("--platform ")[1].split()[0] for call in runs] == ["linux/amd64", "linux/arm64"]
    assert all("--network none" in call and "ghcr.io/nodvard/dock@sha256:" in call for call in runs)
    assert len([call for call in calls if call.startswith("image rm ")]) == 2


@pytest.mark.parametrize(
    ("modules", "tesseract", "fail"),
    [
        (["_shared", "docker", "documents"], False, False),
        (["_shared"], False, False),
        ([], False, False),
        (["_shared", "docker"], True, False),
        (["_shared", "docker"], False, True),
    ],
    ids=["weiteres-modul", "ohne-docker", "ohne-ordner", "tesseract", "start-scheitert"],
)
def test_dock_check_stops_before_latest(tmp_path, modules, tesseract, fail):
    done, calls = _run_dock_check(tmp_path, modules, tesseract=tesseract, fail=fail)
    assert done.returncode != 0
    assert not any(call.startswith("image rm ") for call in calls)
    if not fail:
        assert "Erwartet war nur das Modul docker" in done.stderr
