from __future__ import annotations

import os
import subprocess
import sys
from pathlib import Path

import pytest

ROOT = Path(__file__).resolve().parents[2]


@pytest.mark.parametrize("target", ["", "/test_listen.py", "/test_listen.py::test_hosts_und_500_gaeste"])
@pytest.mark.parametrize("enabled", [False, True])
def test_grossmengen_nur_im_eigenen_lauf(target, enabled):
    args = [sys.executable, "-m", "pytest", "-c", "backend/pyproject.toml", "--collect-only", "-q"]
    if enabled:
        args.append("--grossmengen")
    result = subprocess.run([*args, f"backend/tests/grossmengen{target}"], cwd=ROOT, timeout=60,
                            capture_output=True, text=True, errors="replace")

    assert result.returncode == (0 if enabled else pytest.ExitCode.NO_TESTS_COLLECTED), result.stdout + result.stderr
    assert ("::test_hosts_und_500_gaeste" in result.stdout) == enabled


def test_release_prueft_grossmengen_vor_dem_bauen():
    yaml = pytest.importorskip("yaml")
    workflow = yaml.safe_load((ROOT / ".github/workflows/release.yml").read_text(encoding="utf-8"))
    steps = workflow["jobs"]["grossmengen"]["steps"]
    backend = next(i for i, step in enumerate(steps) if step.get("name") == "Großmengen im Backend prüfen")
    frontend = next(i for i, step in enumerate(steps) if step.get("name") == "Großmengen im Frontend prüfen")
    assert backend < frontend
    assert "--grossmengen backend/tests/grossmengen backend/tests/test_grossmengen_guard.py" in steps[backend]["run"]
    assert steps[frontend]["run"] == "npx vitest run -c vitest.grossmengen.config.ts"
    report = next(step for step in steps if step.get("name") == "Antwortzeiten aufbewahren")
    assert report["if"] == "${{ always() }}"
    assert report["with"]["path"] == "grossmengen.xml"
    assert report["with"]["if-no-files-found"] == "error"
    assert report["with"]["overwrite"] is True
    for step in (steps[backend], steps[frontend]):
        assert "continue-on-error" not in step
        assert "if" not in step


@pytest.mark.parametrize("seconds,expected", [(299, 0), (300, 1)])
def test_grossmengen_zeitgrenze(tmp_path, seconds, expected):
    yaml = pytest.importorskip("yaml")
    workflow = yaml.safe_load((ROOT / ".github/workflows/release.yml").read_text(encoding="utf-8"))
    steps = workflow["jobs"]["grossmengen"]["steps"]
    names = [step.get("name") for step in steps]
    start = names.index("Großmengen-Zeitmessung starten")
    assert names[start + 1:start + 4] == [
        "Großmengen im Backend prüfen", "Großmengen im Frontend prüfen", "Großmengen-Zeitgrenze prüfen",
    ]
    env_file = tmp_path / "env"
    env = {**os.environ, "GITHUB_ENV": str(env_file)}
    for step, now, code in [(steps[start], 100, 0), (steps[start + 3], 100 + seconds, expected)]:
        assert step["shell"] == "python"
        assert "continue-on-error" not in step and "if" not in step
        script = f"import time\ntime.monotonic = lambda: {now}\n" + step["run"]
        result = subprocess.run([sys.executable, "-c", script], env=env, capture_output=True, check=False, timeout=10)
        assert result.returncode == code, result.stderr
        assert b"Traceback" not in result.stderr
        env.update(line.split("=", 1) for line in env_file.read_text().splitlines())


def _pruefe_anleitungen(root, commands):
    interne_anleitung = root / "docs/VEROEFFENTLICHEN.md"
    if interne_anleitung.is_file():
        docs = interne_anleitung.read_text(encoding="utf-8")
        for command in commands:
            assert command in docs
    inventory = (root / "backend/tests/GROSSMENGEN.md").read_text(encoding="utf-8")
    for route in ("/api/v1/hosts", "/api/v1/ext/proxmox/hosts", "/api/v1/ext/docker/widgets/matrix",
                  "/api/v1/files/gross/list", "/api/v1/ext/system/hosts/{host_id}/info",
                  "/api/v1/ext/shield/defender/findings/page", "/api/v1/ext/backups/jobs/{job_ref}/history"):
        assert route in inventory
    for command in commands:
        assert command in inventory


@pytest.mark.parametrize("oeffentlich", [False, True])
def test_anleitungen_zur_release_pruefung(oeffentlich, tmp_path):
    yaml = pytest.importorskip("yaml")
    workflow = yaml.safe_load((ROOT / ".github/workflows/release.yml").read_text(encoding="utf-8"))
    commands = [
        step["run"] for step in workflow["jobs"]["grossmengen"]["steps"]
        if step.get("name") in {"Großmengen im Backend prüfen", "Großmengen im Frontend prüfen"}
    ]
    assert len(commands) == 2
    root = ROOT
    if oeffentlich:
        root = tmp_path
        inventory = Path("backend/tests/GROSSMENGEN.md")
        (root / inventory).parent.mkdir(parents=True)
        (root / inventory).write_bytes((ROOT / inventory).read_bytes())
    _pruefe_anleitungen(root, commands)


def test_grossmengen_laufen_ohne_veroeffentlichungsrechte():
    yaml = pytest.importorskip("yaml")
    workflow = yaml.safe_load((ROOT / ".github/workflows/release.yml").read_text(encoding="utf-8"))
    jobs = workflow["jobs"]
    tester = next(name for name, job in jobs.items()
                  if any(step.get("name") == "Großmengen im Backend prüfen" for step in job["steps"]))
    assert jobs[tester].get("permissions", workflow["permissions"]) == {"contents": "read"}
    assert jobs[tester]["steps"][0]["with"]["persist-credentials"] is False
    assert "continue-on-error" not in jobs[tester]
    assert "if" not in jobs[tester]
    needs = jobs["image"]["needs"]
    assert tester in ([needs] if isinstance(needs, str) else needs)
    assert "if" not in jobs["image"]
    image_steps = jobs["image"]["steps"]
    assert image_steps[0]["uses"].startswith("actions/checkout@")
    assert any(step.get("uses", "").startswith("docker/build-push-action@") for step in image_steps)
    assert all(step.get("name") not in {"Großmengen im Backend prüfen", "Großmengen im Frontend prüfen"}
               for step in image_steps)
