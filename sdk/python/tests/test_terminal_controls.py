import pytest

from nodvard_sdk import ExecResult, strip_terminal_control_sequences


def test_terminal_control_sequences_are_removed_from_parser_text_only():
    raw = "\x1b[0mvor\x1b]3008;start=1;type=command\x1b\\mitte\x1b]0;titel\x07nach\x1b(B"
    result = ExecResult(exit_code=0, stdout=raw, stderr=raw, duration_ms=1)

    assert strip_terminal_control_sequences(raw) == "vormittenach"
    assert result.stdout_text == result.stderr_text == "vormittenach"
    assert result.stdout == result.stderr == raw


def test_dcs_payload_is_removed_from_parser_text():
    raw = "lynis=3.1.1\x1bP1;2|Terminaldaten\x1b\\\nfinish=true\n"
    result = ExecResult(exit_code=0, stdout=raw, stderr=raw, duration_ms=1)
    assert result.stdout_text == result.stderr_text == "lynis=3.1.1\nfinish=true\n"
    assert result.stdout == result.stderr == raw


@pytest.mark.parametrize("start", ["\x1bP", "\x90"], ids=["esc-dcs", "c1-dcs"])
def test_dcs_ends_at_first_string_terminator(start):
    raw = f"{start}1;2|Terminaldaten\x9c@@report\nlynis=3.1.1\n\x9d0;title\x1b\\@@end\n"
    assert strip_terminal_control_sequences(raw) == "@@report\nlynis=3.1.1\n@@end\n"


@pytest.mark.parametrize("start", ["\x1b]0;", "\x9d0;", "\x1bP"], ids=["osc", "c1-osc", "dcs"])
@pytest.mark.parametrize("line_end", ["\n", "\r\n", "\r"], ids=["lf", "crlf", "cr"])
def test_terminal_control_sequences_preserve_line_boundaries(start, line_end):
    raw = f"{start}Titel{line_end}Zweite Zeile{line_end}\x1b\\"

    cleaned = strip_terminal_control_sequences(raw)

    assert cleaned.count(line_end) == 2
    assert cleaned.splitlines()[1] == "Zweite Zeile"


def test_dcs_preserves_unicode_line_boundary():
    raw = "\x1bPTerminaldaten\u2028Zweite Zeile\x1b\\"
    assert strip_terminal_control_sequences(raw) == "Terminaldaten\u2028Zweite Zeile"


@pytest.mark.parametrize("start", ["\x1b]0;", "\x9d0;"], ids=["osc", "c1-osc"])
def test_osc_removes_unicode_line_separator_inside_title(start):
    raw = f"Erste Zeile\u2028{start}Titel\u2028Fortsetzung\x07Zweite Zeile\n"
    assert strip_terminal_control_sequences(raw) == "Erste Zeile\u2028Zweite Zeile\n"


@pytest.mark.parametrize("introducer", ["\x1b]", "\x9d"], ids=["esc-osc", "c1-osc"])
def test_osc_ends_at_c1_string_terminator(introducer):
    raw = f"{introducer}3008;type=command\x9c@@rc=0\n\x1b]0;title\x07@@tail\n"
    assert strip_terminal_control_sequences(raw) == "@@rc=0\n@@tail\n"


@pytest.mark.parametrize("escape", ["\x1b7", "\x1b8"])
def test_cursor_save_and_restore_are_removed_from_parser_text(escape):
    assert strip_terminal_control_sequences(f"{escape}@@clam\nClamAV 1.0.7\n") == "@@clam\nClamAV 1.0.7\n"
