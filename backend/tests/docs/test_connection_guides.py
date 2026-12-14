from pathlib import Path

import pytest

ROOT = Path(__file__).resolve().parents[3]


@pytest.mark.parametrize(("path", "heading", "local_scope", "https_advice"), [
    ("docs/18-SHIELD.md", "Anbieter einrichten", "im selben Netzwerk-Namensraum wie Deck",
     "über das Heimnetz HTTPS"),
    ("docs/en/SHIELD.md", "configure a provider", "in the same network namespace as Deck",
     "use HTTPS over your home network"),
], ids=["deutsch", "englisch"])
def test_shield_setup_recommends_https_over_the_home_network(path, heading, local_scope, https_advice):
    section = (ROOT / path).read_text(encoding="utf-8").split(f"{heading}\n", 1)[1].split("\n## ", 1)[0]
    advice = " ".join(section.split())
    assert local_scope in advice
    assert https_advice.lower() in advice.lower()


@pytest.mark.parametrize(("path", "heading", "direct_access", "proxy_link"), [
    ("docs/11-ERST-EINRICHTUNG.md", "Verbindung absichern", "Beim direkten Zugriff",
     "Prüfe die Verschlüsselung zwischen Proxy und Deck separat"),
    ("docs/en/FIRST-SETUP.md", "Secure your connection", "When accessing Deck directly",
     "Check encryption between the proxy and Deck separately"),
], ids=["deutsch", "englisch"])
def test_http_warning_guide_explains_which_proxy_information_deck_uses(path, heading, direct_access, proxy_link):
    section = (ROOT / path).read_text(encoding="utf-8").split(f"{heading}\n", 1)[1].split("\n## ", 1)[0]
    advice = " ".join(section.split())
    assert direct_access in advice
    assert "`X-Forwarded-Proto`" in advice and "`X-Forwarded-For`" in advice
    assert proxy_link in advice
