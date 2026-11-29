from pathlib import Path


ROOT = Path(__file__).resolve().parents[3]


def test_setup_guide_names_all_seven_steps():
    guide = (ROOT / "docs/11-ERST-EINRICHTUNG.md").read_text(encoding="utf-8")
    assert "Der Assistent hat sieben\nSchritte" in guide
    assert "Der Assistent hat sechs\nSchritte" not in guide


def test_image_size_is_explained_without_a_fixed_value():
    paths = (
        "README.md",
        "README.en.md",
        "deploy/README.md",
        "docs/11-ERST-EINRICHTUNG.md",
        "docs/13-INSTALLATION.md",
        "docs/en/FIRST-SETUP.md",
        "docs/en/INSTALLATION.md",
    )
    texts = {path: (ROOT / path).read_text(encoding="utf-8") for path in paths}
    for path, text in texts.items():
        assert "400 MB" not in " ".join(text.split()), path
    assert "komprimierte Download" in texts["docs/13-INSTALLATION.md"]
    assert "docker images" in texts["docs/13-INSTALLATION.md"]
    assert "Architektur" in texts["docs/13-INSTALLATION.md"]
