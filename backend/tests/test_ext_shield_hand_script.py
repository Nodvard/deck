from pathlib import Path


def test_hand_script_has_unix_line_endings():
    script = Path(__file__).resolve().parents[2] / "tests" / "hand" / "shield-installation-nachstellen.sh"
    assert b"\r" not in script.read_bytes()
