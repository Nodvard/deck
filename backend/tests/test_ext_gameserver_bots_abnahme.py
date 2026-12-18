from pathlib import Path

from test_ext_gameserver_bots import _bots, _gameserver_on_path  # noqa: F401

ROOT = Path(__file__).resolve().parents[2]


def test_acceptance_uses_existing_python_template_and_start_line():
    template = _bots().templates.TEMPLATES["python"]
    runner = (ROOT / "tests/abnahme/bots.mjs").read_text(encoding="utf-8")
    assert not template.secret_names
    assert template.files["requirements.txt"][0] == ""
    assert 'print("Hallo von deinem Bot", flush=True)' in template.files["main.py"][0]
    assert 'const HELLO = "Hallo von deinem Bot";' in runner
    assert 'template: "python"' in runner


def test_acceptance_documents_real_run_and_links_selftest_evidence():
    guide = (ROOT / "docs/abnahme/ABNAHME-BOTS.md").read_text(encoding="utf-8")
    evidence = ROOT / "docs/abnahme/belege/bots-hosting"
    protocol = (evidence / "protokoll.md").read_text(encoding="utf-8")
    for text in ("DECK_DISPOSABLE=1", "DECK_TEST_STAND", "node tests/abnahme/bots.mjs",
                 "Tag `bots`", "docker volume rm deck-bots-abnahme-daten", "Testhost samt Datenträger"):
        assert text in guide
    assert "(selbsttest.log)" in protocol
    assert (evidence / "selbsttest.log").is_file()
    for target in ("tests/abnahme/bots.mjs", "tests/abnahme/bots.test.mjs"):
        assert (ROOT / target).is_file()


def test_acceptance_selftests_are_part_of_ci():
    workflow = (ROOT / ".github/workflows/ci.yml").read_text(encoding="utf-8")
    frontend = workflow.split("\n  frontend:\n", 1)[1]
    assert "      - run: node --test tests/abnahme/bots.test.mjs\n" in frontend
