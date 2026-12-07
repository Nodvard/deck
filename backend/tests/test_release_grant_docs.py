import re
from pathlib import Path
from urllib.parse import urlsplit

import pytest

REPO_ROOT = Path(__file__).resolve().parents[2]
RELEASE_DOC = "docs/VEROEFFENTLICHEN.md"


@pytest.mark.parametrize("name", ["scripts/release_grant.py", "deploy/README.md"])
def test_signing_instructions_name_the_project_owner(name):
    text = (REPO_ROOT / name).read_text(encoding="utf-8")
    assert "Projektinhaber" in text
    assert "Nico" not in text


def test_release_summary_covers_host_keys_and_update_states():
    text = (REPO_ROOT / "CHANGELOG.md").read_text(encoding="utf-8")
    section = text.split("## [0.12.1]", 1)[1].split("## [0.12.0]", 1)[0]
    assert "2026-11-02" in section
    assert "Verbindung prüfen" in section
    assert "fingerprint" in section
    assert "held-back" in section
    assert "locked" in section
    assert "phasing" in section


def test_redirect_protection_is_documented_after_0120():
    text = (REPO_ROOT / "CHANGELOG.md").read_text(encoding="utf-8")
    section = text.split("## [0.12.0]", 1)[0]
    urls = re.findall(r"https?://[^\s`]+|[\w.-]+", section, flags=re.IGNORECASE)
    assert any(urlsplit(url if "://" in url else "//" + url).hostname == "ghcr.io" for url in urls)
    assert "redirects" in section


@pytest.mark.parametrize(("url", "documented"), [
    ("ghcr.io", True),
    ("https://ghcr.io/v2/", True),
    ("https://ghcr.io:443/v2/", True),
    ("https://ghcr.io@registry.example/v2/", False),
    ("HTTPS://ghcr.io@registry.example/v2/", False),
    ("https://registry.example/ghcr.io", False),
    ("https://registry.example/?host=ghcr.io", False),
    ("https://ghcr.io.example/v2/", False),
    ("ghcr.io.example", False),
    ("other-ghcr.io", False),
])
def test_redirect_documentation_checks_the_hostname(tmp_path, monkeypatch, url, documented):
    monkeypatch.setattr(f"{__name__}.REPO_ROOT", tmp_path)
    (tmp_path / "CHANGELOG.md").write_text(f"redirects from {url}\n## [0.12.0]\n", encoding="utf-8")
    if documented:
        test_redirect_protection_is_documented_after_0120()
    else:
        with pytest.raises(AssertionError):
            test_redirect_protection_is_documented_after_0120()


def test_fragment_names_describe_the_change():
    fragments = REPO_ROOT / "backend/src/nodvard_deck/changelog/unreleased"
    assert not list(fragments.glob("befund-*.toml"))


@pytest.mark.parametrize(("name", "current", "legacy"), [
    pytest.param(
        RELEASE_DOC,
        "Neue Freigaben gelten höchstens 90 Tage.",
        "Bereits ausgestellte Freigaben mit bis zu 365 Tagen bleiben bis zu ihrem Ablauf gültig.",
        marks=pytest.mark.skipif(
            not (REPO_ROOT / RELEASE_DOC).exists(),
            reason="Die interne Veröffentlichungsanleitung fehlt im öffentlichen Export.",
        ),
    ),
    ("docs/04-API.md", "Neue Freigaben gelten höchstens 90 Tage.",
     "Bereits ausgestellte Freigaben mit bis zu 365 Tagen bleiben bis zu ihrem Ablauf gültig."),
    ("docs/en/API.md", "New release approvals are valid for at most 90 days.",
     "Previously issued approvals with a validity of up to 365 days remain valid until they expire."),
])
def test_release_grant_lifetime_and_compatibility_are_documented(name, current, legacy):
    text = (REPO_ROOT / name).read_text(encoding="utf-8")
    assert current in text
    assert legacy in text
    assert "365 Tage gültig" not in text
    assert "die Freigabe gilt 365 Tage" not in text
