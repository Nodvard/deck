"""Konsole der Bots: Live-Log mit Schwärzung und Grenzen, Shell nur im Container des Bots."""
from __future__ import annotations

import asyncio
import base64
import contextlib
import json
import sys
from timeit import repeat
from types import SimpleNamespace

import pytest
from test_ext_gameserver_bots import EXT_SRC, _auth_header, _enable

CONTAINER_ID = "a1" * 32
TOKEN = "Tok-9f3aXyZ-geheim"
BASE = "/api/v1/ext/gameserver/bots"


@pytest.fixture(autouse=True)
def _path(monkeypatch):
    monkeypatch.syspath_prepend(str(EXT_SRC))
    yield
    for name in list(sys.modules):
        if name.startswith("nodvard_deck_ext_gameserver"):
            del sys.modules[name]


def _mods():
    from nodvard_deck_ext_gameserver.bots import commands, logs, shell, store

    return SimpleNamespace(commands=commands, logs=logs, shell=shell, store=store)


def _lines(reader, *chunks):
    out = []
    for chunk in chunks:
        out += reader.feed(chunk)
    return out + reader.flush()


# --- Befehle ---------------------------------------------------------------------------------------------------------


def test_log_and_shell_commands_are_fixed_argv():
    c = _mods().commands
    assert c.logs(CONTAINER_ID) == ["docker", "logs", "-f", "--tail", "200", CONTAINER_ID]
    assert c.shell(CONTAINER_ID, "1000:1000") == ["docker", "exec", "-it", "--user", "1000:1000", CONTAINER_ID, "sh"]
    assert c.console_target("eins")[:4] == ["docker", "container", "inspect", "--format"]
    assert c.console_target("eins")[-1] == "nodvard-bot-eins"
    assert 'index .Config.Labels "nodvard.bot"' in c.console_target("eins")[4]


@pytest.mark.parametrize("bad", ["nodvard-bot-eins", "a1" * 31, "A1" * 32, CONTAINER_ID + "\n", "--since=1", f"{CONTAINER_ID} x"])
def test_commands_only_take_a_full_container_id(bad):
    c = _mods().commands
    with pytest.raises(ValueError):
        c.logs(bad)
    with pytest.raises(ValueError):
        c.shell(bad, "1000:1000")


@pytest.mark.parametrize("user", ["", "0:0", "0:1000", "root", "1000", "1000:1000 --privileged", "1000:1000\n", "-u"])
def test_shell_refuses_root_and_free_text_as_user(user):
    with pytest.raises(ValueError):
        _mods().commands.shell(CONTAINER_ID, user)


# --- Ziel prüfen -----------------------------------------------------------------------------------------------------


def test_target_is_read_from_one_inspect_line():
    target = _mods().logs.parse_target("eins", f"{CONTAINER_ID}|eins|1000:1000|true\n")
    assert (target.container_id, target.user, target.running) == (CONTAINER_ID, "1000:1000", True)


@pytest.mark.parametrize("output,reason", [
    (f"{CONTAINER_ID}|zwei|1000:1000|true", "gehört nicht"),
    (f"{CONTAINER_ID}||1000:1000|true", "gehört nicht"),
    (f"{CONTAINER_ID}|<no value>|1000:1000|true", "gehört nicht"),
    (f"{CONTAINER_ID}|eins-2|1000:1000|true", "gehört nicht"),
    ("kurz|eins|1000:1000|true", "nicht prüfen"),
    (f"{CONTAINER_ID}|eins|1000:1000|true\n{CONTAINER_ID}|eins|1000:1000|true", "nicht prüfen"),
    (f"{CONTAINER_ID}|eins|1000:1000", "nicht prüfen"),
    ("", "nicht prüfen"),
])
def test_foreign_or_unlabelled_container_is_refused(output, reason):
    m = _mods()
    with pytest.raises(m.logs.LogRefused, match=reason):
        m.logs.parse_target("eins", output)


# --- Schwärzung ------------------------------------------------------------------------------------------------------


@pytest.mark.parametrize("line", [
    f"{TOKEN} am Anfang",
    f"in der Mitte {TOKEN} steht es",
    f"am Ende {TOKEN}",
    f"andere Schreibweise {TOKEN.upper()} und {TOKEN.lower()}",
    f"zweimal {TOKEN}{TOKEN}",
])
def test_secret_is_masked_wherever_it_stands(line):
    m = _mods()
    out = _lines(m.logs.LineReader(m.logs.Redactor([TOKEN])), line.encode() + b"\n")
    assert len(out) == 1 and "***" in out[0]
    assert TOKEN.lower() not in out[0].lower()


def test_secret_split_over_two_chunks_is_masked():
    m = _mods()
    for cut in range(1, len(TOKEN)):
        reader = m.logs.LineReader(m.logs.Redactor([TOKEN]))
        raw = f"start {TOKEN} ende\n".encode()
        at = 6 + cut
        assert _lines(reader, raw[:at], raw[at:]) == ["start *** ende"], cut


def test_nothing_is_shown_before_the_line_is_complete():
    m = _mods()
    reader = m.logs.LineReader(m.logs.Redactor([TOKEN]))
    assert reader.feed(f"start {TOKEN[:8]}".encode()) == []
    assert reader.feed(TOKEN[8:].encode() + b"\n") == ["start ***"]


def test_encoded_forms_of_a_secret_are_masked():
    m = _mods()
    secret = "pa ss/wört+1"
    forms = [
        base64.b64encode(secret.encode()).decode(), base64.urlsafe_b64encode(secret.encode()).decode().rstrip("="),
        "pa%20ss%2Fw%C3%B6rt%2B1", "pa+ss%2Fw%C3%B6rt%2B1", secret.encode().hex(), json.dumps(secret)[1:-1],
    ]
    reader = m.logs.LineReader(m.logs.Redactor([secret]))
    for form in forms:
        out = _lines(reader, f"wert={form};\n".encode())
        assert out[0].startswith("wert=***") and form.rstrip("=") not in out[0], form


def test_colour_codes_inside_a_secret_do_not_hide_it():
    m = _mods()
    reader = m.logs.LineReader(m.logs.Redactor([TOKEN]))
    raw = f"x {TOKEN[:5]}\x1b[31m{TOKEN[5:9]}\x00\x1b[0m{TOKEN[9:]} y\r\n".encode()
    assert _lines(reader, raw) == ["x *** y"]


@pytest.mark.parametrize("prefix", [b"\x1b[", b"\x9b"])
@pytest.mark.parametrize("noise", [b"\xff", b"\xef\xbf\xbd", b"\x81", b"\x00", b"\x9b", b"\x1b"])
def test_interrupted_csi_inside_a_secret_is_masked(prefix, noise):
    logs = _mods().logs
    sequence = prefix + b"31m"
    for at in range(1, len(sequence)):
        reader = logs.LineReader(logs.Redactor([TOKEN]))
        start = b"x " + TOKEN[:5].encode() + sequence[:at]
        end = sequence[at:] + TOKEN[5:].encode() + b" y\n"
        assert _lines(reader, start + noise[:1], noise[1:] + end) == ["x *** y"], at


@pytest.mark.parametrize("noise", [b"\x00", b"\xff", b"\x81"])
def test_standalone_c1_before_interrupted_escape(noise):
    logs = _mods().logs
    reader = logs.LineReader(logs.Redactor([TOKEN]))
    value = TOKEN.encode()
    assert _lines(reader, b"x " + value[:5] + b"\x9b\x1b", noise + b"[31m" + value[5:] + b" y\n") == ["x *** y"]


@pytest.mark.parametrize("noise", [b"\x00", b"\xff", b"\x81", b"\r", b"\x1b"])
def test_interrupted_escape_before_literal_bracket(noise):
    logs = _mods().logs
    reader = logs.LineReader(logs.Redactor(["abc[31mdef"]))
    assert _lines(reader, b"x abc\x1b" + noise, b"[31mdef y\n") == ["x *** y"]


def test_literal_bracket_after_another_interrupted_colour():
    logs = _mods().logs
    reader = logs.LineReader(logs.Redactor(["abc[31mdef"]))
    assert _lines(reader, b"x ab\x1b\x00[36mc\x1b\x00[31mdef y\n") == ["x *** y"]


def test_rejected_csi_scales_linearly():
    logs = _mods().logs
    redactor = logs.Redactor([TOKEN])

    def duration(count):
        chunk = b"\x9b1" * count + b"\t" + b"x" * logs.MAX_LINE
        return min(repeat(lambda: logs.LineReader(redactor).split(chunk), number=1, repeat=3))

    # 16-mal so viele Starts, quadratische Suche bräuchte etwa die 256-fache Zeit.
    assert duration(2048) < 64 * duration(128)


@pytest.mark.parametrize("prefix", [b"\xc2\x9b", b"\x9b"], ids=["utf8", "einbyte"])
@pytest.mark.parametrize("sequence", [b"31m", b"0m", b"38:2::1:2:3m", b"?25l"])
def test_short_csi_codes_inside_a_secret_do_not_hide_it(prefix, sequence):
    m = _mods()
    reader = m.logs.LineReader(m.logs.Redactor([TOKEN]))
    start = f"x {TOKEN[:5]}".encode()
    end = f"{TOKEN[5:]} y\n".encode()
    assert _lines(reader, start + prefix[:1], prefix[1:] + sequence + end) == ["x *** y"]


@pytest.mark.parametrize("prefix", [b"\xc2\x9b", b"\x9b"], ids=["utf8", "einbyte"])
@pytest.mark.parametrize("ending", [b"\n", b""], ids=["zeile", "stromende"])
def test_standalone_csi_leaves_no_secret_fragment(prefix, ending):
    m = _mods()
    reader = m.logs.LineReader(m.logs.Redactor([TOKEN]))
    value = f"{TOKEN[:5]}\x1b[31m{TOKEN[5:]}\x1b[0m".encode()
    assert _lines(reader, b"x " + prefix[:1], prefix[1:] + value + b" y" + ending) == ["x *** y"]


@pytest.mark.parametrize("prefix", [b"\xc2\x9b", b"\x9b"], ids=["utf8", "einbyte"])
@pytest.mark.parametrize("cut", [False, True], ids=["ganz", "gekuerzt"])
@pytest.mark.parametrize("sequence", [b"31m", b"?1;2:3 /m"])
def test_mixed_csi_preserves_redaction(prefix, cut, sequence):
    m = _mods()
    reader = m.logs.LineReader(m.logs.Redactor([TOKEN]))
    start = b"a" * (m.logs.MAX_LINE - 6) + b" " if cut else b"x "
    value = TOKEN.encode()
    out = _lines(reader, start + value[:3] + prefix[:1],
                 prefix[1:] + sequence + value[3:7] + prefix + value[7:] + (b"z" * 100 if cut else b" y\n"))
    assert out == [start.decode() + "***" + (m.logs.CUT if cut else " y")]


@pytest.mark.parametrize("controls", [
    (b"\x81", b"\x9b31m", b"\x9b"),
    (b"\xc2\x81", b"\xc2\x9b31m", b"\xc2\x9b"),
    (b"\xef\xbf\xbd", b"\x9b31m", b"\xef\xbf\xbd"),
    (b"\xff", b"\x9b31m", b"\xff"),
    (b"", b"", b""),
], ids=["roh", "utf8", "ersatzzeichen", "ungueltig", "ohne-steuerbytes"])
@pytest.mark.parametrize("split", [False, True], ids=["block", "einzelbytes"])
@pytest.mark.parametrize("cut", [False, True], ids=["ganz", "gekuerzt"])
def test_mixed_c1_bytes_preserve_redaction(controls, split, cut):
    m = _mods()
    reader = m.logs.LineReader(m.logs.Redactor([TOKEN]))
    start = b"a" * (m.logs.MAX_LINE - 6) + b" " if cut else b"x "
    value = TOKEN.encode()
    value = value[:3] + controls[0] + value[3:7] + controls[1] + value[7:10] + controls[2] + value[10:]
    ending = b"z" * 100 if cut else b" y\n"
    chunks = [bytes([byte]) for byte in value] if split else [value]
    assert _lines(reader, start, *chunks, ending) == [start.decode() + "***" + (m.logs.CUT if cut else " y")]


@pytest.mark.parametrize("code", range(0x80, 0xA0))
@pytest.mark.parametrize("utf8", [False, True], ids=["einbyte", "utf8"])
def test_c1_bytes_inside_a_secret_do_not_hide_it(code, utf8):
    m = _mods()
    reader = m.logs.LineReader(m.logs.Redactor([TOKEN]))
    control = chr(code).encode() if utf8 else bytes([code])
    value = TOKEN.encode()
    assert _lines(reader, b"x " + value[:5] + control[:1], control[1:] + value[5:] + b" y\n") == ["x *** y"]


@pytest.mark.parametrize("secret", ["abc\x81de", "abc\x9b31mdef", "abc\x9bHallo", "abc\x9bdef"])
def test_literal_secret_with_c1_is_masked(secret):
    logs = _mods().logs
    reader = logs.LineReader(logs.Redactor([secret]))
    raw = f"x {secret} y\n".encode()
    assert _lines(reader, raw[:6], raw[6:]) == ["x *** y"]


@pytest.mark.parametrize("final", ["H", "J", "K", "m"])
def test_literal_short_csi_at_secret_end_before_digit(final):
    logs = _mods().logs
    secret = "abcde-\x9b" + final
    reader = logs.LineReader(logs.Redactor([secret]))
    assert _lines(reader, f"x {secret}".encode(), b"7 y\n") == ["x ***7 y"]


@pytest.mark.parametrize("replacement", [b"\xff", b"\xef\xbf\xbd"])
def test_replacement_bytes_inside_a_secret_do_not_hide_it(replacement):
    m = _mods()
    reader = m.logs.LineReader(m.logs.Redactor([TOKEN]))
    value = TOKEN.encode()
    assert _lines(reader, b"x " + value[:5] + replacement[:1], replacement[1:] + value[5:] + b" y\n") == ["x *** y"]


@pytest.mark.parametrize("prefix", [b"\xc2\x9b", b"\x9b"], ids=["utf8", "einbyte"])
def test_standalone_and_parameterless_csi_can_share_a_secret(prefix):
    m = _mods()
    reader = m.logs.LineReader(m.logs.Redactor([TOKEN]))
    value = prefix + TOKEN[:5].encode() + prefix + b"K" + TOKEN[5:].encode()
    assert _lines(reader, b"x " + value + b" y\n") == ["x *** y"]


def test_excessive_csi_ambiguity_hides_the_line():
    m = _mods()
    reader = m.logs.LineReader(m.logs.Redactor([TOKEN]))
    raw = b"x " + b"\x9bA" * 20 + b" " + TOKEN.encode() + b"\nnext\n"
    assert _lines(reader, raw) == ["***", "next"]


@pytest.mark.parametrize("prefix", [b"\xc2\x9b", b"\x9b"], ids=["utf8", "einbyte"])
@pytest.mark.parametrize("line", [
    b"Info\n", b"Warning", b"Debug\tweiter\n", b" Info\n", b"42 Versuche\n", b"I am ready\n",
    b"Keine Verbindung\n", b"Hallo\n", b"Jetzt bereit\n", b"mehr Text\n",
    b"12:00 Uhr", b"Keep\n", b" Debug\tweiter\n",
])
@pytest.mark.parametrize("secrets", [[], [TOKEN]], ids=["ohne-geheimwert", "mit-geheimwert"])
def test_standalone_csi_preserves_normal_log_text(prefix, line, secrets):
    m = _mods()
    reader = m.logs.LineReader(m.logs.Redactor(secrets))
    assert _lines(reader, b"x \x1b[31m" + prefix[:1], prefix[1:] + line) == [
        "x " + line.decode().removesuffix("\n"),
    ]


@pytest.mark.parametrize("prefix", [b"\xc2\x9b", b"\x9b"], ids=["utf8", "einbyte"])
def test_isolated_erase_code_leaves_no_log_text(prefix):
    m = _mods()
    reader = m.logs.LineReader(m.logs.Redactor([]))
    assert _lines(reader, b"text" + prefix + b"K\n") == ["text"]


@pytest.mark.parametrize("prefix", [b"\x1b[", b"\xc2\x9b", b"\x9b"], ids=["esc", "utf8", "einbyte"])
@pytest.mark.parametrize("final", [b"H", b"K"])
def test_parameterless_csi_at_end_of_line_is_removed(prefix, final):
    m = _mods()
    reader = m.logs.LineReader(m.logs.Redactor([TOKEN]))
    assert _lines(reader, b"fertig" + prefix + final + b"\n") == ["fertig"]


@pytest.mark.parametrize("prefix", [b"\xc2\x9b", b"\x9b"], ids=["utf8", "einbyte"])
@pytest.mark.parametrize("final", [b"H", b"J", b"K", b"m"])
def test_parameterless_csi_is_removed_inside_log_text(prefix, final):
    m = _mods()
    reader = m.logs.LineReader(m.logs.Redactor([TOKEN]))
    assert _lines(reader, b"fast" + prefix + final + b"fertig\n") == ["fastfertig"]


def test_log_decoding_keeps_utf8_continuation_bytes_and_marks_invalid_text():
    m = _mods()
    reader = m.logs.LineReader(m.logs.Redactor([]))
    assert _lines(reader, b"\xc5", b"\x9b\n\xff") == ["ś", "�"]


def test_replacement_characters_preserve_normal_log_text():
    m = _mods()
    reader = m.logs.LineReader(m.logs.Redactor([TOKEN]))
    assert _lines(reader, b"x \xff31m keine Verbindung \xef\xbf\xbdnext\n") == ["x �31m keine Verbindung �next"]
    assert _lines(reader, b"\xffInfo " * 20 + b"\n") == ["�Info " * 20]


@pytest.mark.parametrize("prefix", ["\x1b[", "\x9b"])
def test_csi_byte_ranges_are_exact(prefix):
    pattern = _mods().logs._CONTROL_RE
    for code in range(128):
        char = chr(code)
        assert bool(pattern.fullmatch(prefix + char + "m")) == (0x20 <= code <= 0x3f)
        assert bool(pattern.fullmatch(prefix + char)) == (0x40 <= code <= 0x7e)
    assert pattern.fullmatch(prefix + "?1;2:3 /m")
    assert not pattern.fullmatch(prefix + " /1m")


def test_escape_or_invisible_characters_do_not_split_a_secret():
    m = _mods()
    reader = m.logs.LineReader(m.logs.Redactor(["Zabcdefg"]))
    assert _lines(reader, b"x \x1bZabcdefg y\n") == ["x *** y"]
    assert _lines(reader, "x Zabc\u200bde\u00adfg\x9b y\n".encode()) == ["x *** y"]


def test_overlapping_secrets_leave_no_rest():
    m = _mods()
    reader = m.logs.LineReader(m.logs.Redactor(["abcdefgh", "efghijkl"]))
    assert _lines(reader, b"<abcdefghijkl>\n") == ["<***>"]


def test_only_values_from_six_characters_are_masked():
    m = _mods()
    redactor = m.logs.Redactor(["abcde", "sechs6"])
    assert redactor.count == 1
    assert _lines(m.logs.LineReader(redactor), b"abcde sechs6\n") == ["abcde ***"]


def test_at_most_fifty_values_and_the_longest_win():
    m = _mods()
    values = [f"wert-{i:02d}-" + "x" * i for i in range(60)]
    redactor = m.logs.Redactor(values)
    assert redactor.count == 50
    reader = m.logs.LineReader(redactor)
    assert _lines(reader, values[59].encode() + b"\n") == ["***"]
    assert _lines(reader, b"<" + values[0].encode() + b">\n") == [f"<{values[0]}>"]


def test_no_secrets_changes_nothing():
    m = _mods()
    assert _lines(m.logs.LineReader(m.logs.Redactor([])), b"hallo ***\n") == ["hallo ***"]


# --- Zeilenlänge -----------------------------------------------------------------------------------------------------


def test_long_line_is_cut_and_its_rest_skipped():
    m = _mods()
    reader = m.logs.LineReader(m.logs.Redactor([]))
    out = _lines(reader, b"a" * 3000, b"a" * 3000, b"b" * 9000 + b"\nnext\n")
    assert out == ["a" * m.logs.MAX_LINE + m.logs.CUT, "next"]


def test_complete_long_line_is_cut_too():
    m = _mods()
    out = _lines(m.logs.LineReader(m.logs.Redactor([])), b"a" * 5000 + b"\nnext\n")
    assert out == ["a" * m.logs.MAX_LINE + m.logs.CUT, "next"]


def test_long_line_with_replacements_keeps_text_across_chunks():
    logs = _mods().logs
    redactor = logs.Redactor([TOKEN])
    raw = b"Start " + b"\xff" * (logs.MAX_LINE + redactor.longest)
    expected = ["Start " + "�" * (logs.MAX_LINE - 6) + logs.CUT, "weiter"]
    assert _lines(logs.LineReader(redactor), raw + b"\nweiter\n") == expected
    assert _lines(logs.LineReader(redactor), raw, b"\nweiter\n") == expected


@pytest.mark.parametrize("secrets", [[], [TOKEN]])
def test_hidden_c1_parameters_keep_text_across_chunks(secrets):
    logs = _mods().logs
    redactor = logs.Redactor(secrets)
    raw = b"Start " + b"\x9b!1m" * ((logs.MAX_LINE + redactor.longest) // 3)
    rest = b"Ende\nweiter\n"
    expected = ["Start Ende", "weiter"]
    assert _lines(logs.LineReader(redactor), raw + rest) == expected
    assert _lines(logs.LineReader(redactor), raw, rest) == expected


def test_open_c1_parameters_keep_text_across_chunks():
    logs = _mods().logs
    reader = logs.LineReader(logs.Redactor([]))
    start = b"Start \x9b!" + b"1" * logs.MAX_LINE
    assert _lines(reader, start, b"mEnde\n") == ["Start Ende"]


@pytest.mark.parametrize("before", [3980, 3990, 3995, 3999, 4000, 4005])
@pytest.mark.parametrize("split", [True, False])
def test_secret_at_the_cut_never_shows_a_part(before, split):
    m = _mods()
    reader = m.logs.LineReader(m.logs.Redactor([TOKEN]))
    raw = b"a" * before + TOKEN.encode() + b"b" * 200
    chunks = [raw[:before + 7], raw[before + 7:], b"\n"] if split else [raw + b"\n"]
    out = _lines(reader, *chunks)
    assert len(out) == 1 and out[0].endswith(m.logs.CUT)
    shown = out[0].removesuffix(m.logs.CUT)
    assert len(shown) <= m.logs.MAX_LINE + len(m.logs.MASK)
    assert not any(TOKEN[:size] in shown for size in range(3, len(TOKEN) + 1))


def test_standalone_csi_at_the_cut_leaves_no_secret_fragment():
    m = _mods()
    reader = m.logs.LineReader(m.logs.Redactor([TOKEN]))
    start = b"a" * (m.logs.MAX_LINE - 3) + b" "
    assert reader.feed(start + b"\x9b" + TOKEN.encode() + b"b" * 100) == [start.decode() + "***" + m.logs.CUT]
    assert reader.feed(b"\nnext\n") == ["next"]


def test_buffer_is_bounded_without_a_line_end():
    m = _mods()
    reader = m.logs.LineReader(m.logs.Redactor([TOKEN]))
    sizes = []
    for _ in range(50):
        reader.feed(b"\x00" * 30000)
        sizes.append(len(reader._buffer))
    assert max(sizes) <= 100000


def test_cut_without_a_line_end_hides_a_started_secret():
    m = _mods()
    reader = m.logs.LineReader(m.logs.Redactor([TOKEN]))
    out = reader.feed(b"\x00" * 70000 + b"x " + TOKEN[:10].encode())
    assert len(out) == 1 and out[0].endswith(m.logs.CUT)
    assert TOKEN[:4] not in out[0]
    assert reader.feed(TOKEN[10:].encode() + b" rest\nnext\n") == ["next"]


@pytest.mark.parametrize("at_raw_cap", [False, True])
def test_split_csi_body_does_not_count_towards_a_safe_cut(at_raw_cap):
    m = _mods()
    redactor = m.logs.Redactor([TOKEN])
    reader = m.logs.LineReader(redactor)
    prefix = b"a" * (m.logs.MAX_LINE - 6) + b" "
    chunk = prefix + TOKEN[:6].encode() + b"\x1b[" + b"1" * (redactor.longest + 10)
    rest = b"m" + TOKEN[6:].encode() + b"\nnext\n"
    if at_raw_cap:
        safe = len(prefix) + 6 - redactor.longest + 1
        assert reader.feed(b"\x00" * m.logs._RAW_CAP + chunk) == [prefix[:safe].decode() + m.logs.CUT]
        assert reader.feed(rest) == ["next"]
    else:
        assert reader.feed(chunk) == []
        assert reader.feed(rest) == [prefix.decode() + "***" + m.logs.CUT, "next"]


@pytest.mark.parametrize("noise", [b"\xff", b"\x81"])
def test_interrupted_csi_stays_open_across_chunks(noise):
    logs = _mods().logs
    redactor = logs.Redactor([TOKEN])
    reader = logs.LineReader(redactor)
    prefix = b"a" * (logs.MAX_LINE - 5)
    chunk = prefix + TOKEN[:6].encode() + b"\x1b[3" + noise + b"1" * redactor.longest
    assert reader.feed(chunk) == []
    assert reader.feed(b"m" + TOKEN[6:].encode() + b"\nnext\n") == [prefix.decode() + "***" + logs.CUT, "next"]


@pytest.mark.parametrize("csi", [b"\x1b[", b"\xc2\x9b", b"\x9b"], ids=["esc", "utf8", "einbyte"])
@pytest.mark.parametrize("at_raw_cap", [False, True])
@pytest.mark.parametrize("after_cr", [b"", b";2"], ids=["am-ende", "mittendrin"])
def test_carriage_return_in_open_csi_does_not_count_towards_a_safe_cut(csi, at_raw_cap, after_cr):
    m = _mods()
    redactor = m.logs.Redactor([TOKEN])
    reader = m.logs.LineReader(redactor)
    prefix = b"a" * (m.logs.MAX_LINE - 6) + b" "
    chunk = prefix + TOKEN[:6].encode() + csi + b"1" * (redactor.longest + 10) + b"\r" + after_cr
    rest = b"m" + TOKEN[6:].encode() + b"\nnext\n"
    if at_raw_cap:
        safe = len(prefix) + 6 - redactor.longest + 1
        assert reader.feed(b"\x00" * m.logs._RAW_CAP + chunk) == [prefix[:safe].decode() + m.logs.CUT]
        assert reader.feed(rest) == ["next"]
    else:
        assert reader.feed(chunk) == []
        assert reader.feed(rest) == [prefix.decode() + "***" + m.logs.CUT, "next"]


# --- Strom: Rate, Dauer, laufende Prüfung -----------------------------------------------------------------------------


async def _collect(m, source, check=None, **kw):
    async def allowed():
        return None

    return [event async for event in m.logs.events(source, m.logs.Redactor([TOKEN]), check or allowed, **kw)]


async def _gen(*chunks, hang=False, closed=None):
    try:
        for chunk in chunks:
            yield chunk
        if hang:
            await asyncio.Event().wait()
    finally:
        if closed is not None:
            closed.append(True)


async def test_stream_yields_masked_lines_and_one_end():
    m = _mods()
    out = await _collect(m, _gen(f"eins {TOKEN}\nzw".encode(), b"ei\nrest"))
    assert out[:-1] == [{"line": "eins ***"}, {"line": "zwei"}, {"line": "rest"}]
    assert list(out[-1]) == ["end"]


async def test_rate_limit_drops_lines_and_says_so():
    m = _mods()
    total = m.logs.MAX_LINES_PER_S + 75
    out = await _collect(m, _gen(b"".join(f"z{i}\n".encode() for i in range(total))))
    lines = [e["line"] for e in out if "line" in e]
    notes = [e["note"] for e in out if "note" in e]
    assert lines == [f"z{i}" for i in range(m.logs.MAX_LINES_PER_S)]
    assert len(notes) == 1 and notes[0].startswith("75 Zeilen ausgelassen")


async def test_dropped_lines_are_never_masked(monkeypatch):
    m = _mods()
    rendered = []
    original = m.logs.LineReader.render
    monkeypatch.setattr(m.logs.LineReader, "render", lambda self, line: rendered.append(1) or original(self, line))
    await _collect(m, _gen(b"x\n" * (m.logs.MAX_LINES_PER_S + 500)))
    assert len(rendered) == m.logs.MAX_LINES_PER_S


async def test_broken_connection_ends_the_stream_with_a_plain_sentence():
    m = _mods()

    async def source():
        yield b"eins\n"
        raise OSError(f"connection lost {TOKEN}")

    out = await _collect(m, source())
    assert out == [{"line": "eins"}, {"end": "Die Verbindung zum Server ist abgebrochen."}]


async def test_rate_limit_opens_again_in_the_next_second():
    m = _mods()
    now = [0.0]

    async def source():
        yield b"".join(f"a{i}\n".encode() for i in range(m.logs.MAX_LINES_PER_S + 3))
        now[0] += 1.5
        yield b"b\n"

    out = await _collect(m, source(), clock=lambda: now[0])
    kinds = [next(iter(e)) for e in out]
    assert kinds.count("line") == m.logs.MAX_LINES_PER_S + 1 and out[-2] == {"line": "b"}
    assert out[-3] == {"note": "3 Zeilen ausgelassen, der Bot schreibt gerade zu schnell."}


async def test_stream_ends_after_the_time_limit_and_closes_the_source():
    m = _mods()
    closed = []
    out = await asyncio.wait_for(_collect(m, _gen(b"eins\n", hang=True, closed=closed), max_s=0.2, recheck_s=0.05), timeout=5)
    assert out[0] == {"line": "eins"} and "end" in out[-1] and "Öffne ihn neu" in out[-1]["end"]
    assert closed == [True]


async def test_check_runs_again_and_again_and_ends_the_stream():
    m = _mods()
    calls, closed = [], []

    async def check():
        calls.append(1)
        return "Dir wurde die Berechtigung dafür entzogen." if len(calls) >= 3 else None

    out = await asyncio.wait_for(_collect(m, _gen(b"eins\n", hang=True, closed=closed), check, recheck_s=0.05), timeout=5)
    assert out == [{"line": "eins"}, {"end": "Dir wurde die Berechtigung dafür entzogen."}]
    assert len(calls) == 3 and closed == [True]


async def test_check_also_runs_while_lines_keep_coming():
    m = _mods()
    calls = []

    async def source():
        while True:
            yield b"zeile\n"
            await asyncio.sleep(0.01)

    async def check():
        calls.append(1)
        return "Der Bot wurde gelöscht." if len(calls) >= 2 else None

    out = await asyncio.wait_for(_collect(m, source(), check, recheck_s=0.05), timeout=5)
    assert out[-1] == {"end": "Der Bot wurde gelöscht."} and len(out) > 2


async def test_secrets_that_cannot_be_read_refuse_the_log():
    m = _mods()

    async def get_handle(label):
        raise RuntimeError("Tresor gesperrt: " + TOKEN)

    ctx = SimpleNamespace(secrets=SimpleNamespace(get_handle=get_handle))
    with pytest.raises(m.logs.LogRefused) as refused:
        await m.logs.load_redactor(ctx, "eins", {"secret_names": ["DISCORD_TOKEN"]})
    assert TOKEN not in str(refused.value) and refused.value.__cause__ is None


async def test_redactor_reads_every_named_secret_of_this_bot():
    m = _mods()
    labels = []

    async def get_handle(label):
        labels.append(label)
        return label

    @contextlib.asynccontextmanager
    async def use(handle):
        yield f"wert-von-{handle}"

    ctx = SimpleNamespace(secrets=SimpleNamespace(get_handle=get_handle), vault_use=use)
    redactor = await m.logs.load_redactor(ctx, "eins", {"secret_names": ["B_KEY", "A_KEY"]})
    assert labels == ["bot-secret:eins:A_KEY", "bot-secret:eins:B_KEY"] and redactor.count == 2
    assert redactor.redact("x wert-von-bot-secret:eins:B_KEY") == "x ***"


# --- Route -----------------------------------------------------------------------------------------------------------


class _Server:
    """Ersetzt nur die SSH-Verbindung; Rechte, Gate und Sperrliste des Kerns bleiben echt."""

    def __init__(self, monkeypatch, *, inspect=f"{CONTAINER_ID}|eins|1000:1000|true\n", chunks=(), hang=False, on_chunk=None):
        from nodvard_deck.core import ssh
        from nodvard_deck.ext.context import ExecHandle

        self.commands: list[str] = []
        self.streams: list[str] = []
        self.closed = 0
        self.inspect = inspect
        self.inspect_exit = 0
        self.inspect_err = ""
        self.run_error: Exception | None = None
        self.release = asyncio.Event()
        server = self

        async def connection(handle, host):
            return object()

        async def run(conn, command, **kw):
            server.commands.append(command)
            if server.run_error:
                raise server.run_error
            return server.inspect_exit, server.inspect, server.inspect_err

        @contextlib.asynccontextmanager
        async def open_stream(conn, command, **kw):
            server.streams.append(command)
            pending = list(chunks)

            async def read(size):
                if pending:
                    chunk = pending.pop(0)
                    if on_chunk:
                        await on_chunk()
                    return chunk
                if hang:
                    await server.release.wait()
                return b""

            try:
                yield SimpleNamespace(stdout=SimpleNamespace(read=read))
            finally:
                server.closed += 1

        monkeypatch.setattr(ExecHandle, "_connection", connection)
        monkeypatch.setattr(ssh, "run", run)
        monkeypatch.setattr(ssh, "open_command_stream", open_stream)


def _vault(monkeypatch, value=TOKEN, fail=False):
    from nodvard_deck.ext.context import Context, SecretsHandle

    async def get_handle(self, label):
        if fail:
            raise RuntimeError("kein Geheimnis")
        return label

    @contextlib.asynccontextmanager
    async def use(self, handle):
        yield value

    monkeypatch.setattr(SecretsHandle, "get_handle", get_handle)
    monkeypatch.setattr(Context, "vault_use", use)


async def _applied_fp(names, value=TOKEN):
    """Abdruck, wie ihn „Anwenden“ mit dem Tresor aus `_vault` gemerkt hätte."""
    from nodvard_deck_ext_gameserver.bots.fingerprint import fingerprint

    @contextlib.asynccontextmanager
    async def use(handle):
        yield value

    async def get_handle(label):
        return label

    ctx = SimpleNamespace(secrets=SimpleNamespace(get_handle=get_handle), vault_use=use)
    return await fingerprint(ctx, {name: value for name in names})


async def _setup(client, db_session, test_settings, *, tags=("bots",), secret_names=("DISCORD_TOKEN",), **extra):
    from nodvard_deck.models import ExtensionRecord
    from nodvard_deck.services import hosts as hosts_service

    host = await hosts_service.create_host(db_session, name="bot-pi", address="10.0.0.15", tags=list(tags))
    host.status = "up"
    await db_session.commit()
    token = await _enable(client, db_session, test_settings)
    record = await db_session.get(ExtensionRecord, "gameserver")
    entry = {
        "name": "eins", "host_id": host.id, "template": "python", "state": "ready",
        "desired": {"memory_mb": 512, "cpus": 1.0, "autostart": True}, "secret_names": list(secret_names),
        "applied_secrets_fp": await _applied_fp(secret_names), **extra,
    }
    record.settings = {"bots": {"eins": entry}, "bot_hosts": {host.id: {"base_dir": "/home/u/bots"}}}
    await db_session.commit()
    return host, _auth_header(token), record


def _events(response):
    return [json.loads(line) for line in response.text.splitlines()]


async def test_log_route_checks_the_label_then_streams_masked_lines(client, db_session, test_settings, monkeypatch):
    host, auth, _ = await _setup(client, db_session, test_settings)
    server = _Server(monkeypatch, chunks=[f"start {TOKEN}\r\n".encode(), b"zwei\n"])
    _vault(monkeypatch)
    response = await client.get(f"{BASE}/hosts/{host.id}/eins/logs", headers=auth)
    assert response.status_code == 200, response.text
    assert response.headers["content-type"].startswith("application/x-ndjson")
    assert response.headers["cache-control"] == "no-store"
    events = _events(response)
    assert events[:2] == [{"line": "start ***"}, {"line": "zwei"}] and list(events[-1]) == ["end"]
    assert TOKEN not in response.text
    assert len(server.commands) == 1 and server.commands[0].endswith("nodvard-bot-eins") and "inspect" in server.commands[0]
    assert server.streams == [f"docker logs -f --tail 200 {CONTAINER_ID}"]
    assert server.closed == 1


async def test_log_route_needs_execute_permission(client, db_session, test_settings, monkeypatch):
    from test_ext_gameserver_profiles import _viewer_headers

    host, _, _ = await _setup(client, db_session, test_settings)
    server = _Server(monkeypatch, chunks=[b"geheim\n"])
    _vault(monkeypatch)
    url = f"{BASE}/hosts/{host.id}/eins/logs"
    assert (await client.get(url)).status_code == 401
    assert (await client.get(url, headers=await _viewer_headers(client, db_session))).status_code == 403
    assert server.commands == [] and server.streams == []


@pytest.mark.parametrize("inspect,exit_code,stderr,detail", [
    (f"{CONTAINER_ID}|fremd|1000:1000|true\n", 0, "", "gehört nicht zu diesem Bot"),
    (f"{CONTAINER_ID}||0:0|true\n", 0, "", "gehört nicht zu diesem Bot"),
    ("", 1, "Error: No such container: nodvard-bot-eins", "Container fehlt"),
    ("", 1, f"permission denied {TOKEN}", "ließ sich nicht prüfen"),
])
async def test_log_route_refuses_before_any_stream(client, db_session, test_settings, monkeypatch, inspect, exit_code, stderr, detail):
    host, auth, _ = await _setup(client, db_session, test_settings)
    server = _Server(monkeypatch, inspect=inspect, chunks=[b"fremdes log\n"])
    server.inspect_exit, server.inspect_err = exit_code, stderr
    _vault(monkeypatch)
    response = await client.get(f"{BASE}/hosts/{host.id}/eins/logs", headers=auth)
    assert response.status_code == 409 and detail in response.json()["detail"]
    assert TOKEN not in response.text and server.streams == []


async def test_log_route_without_readable_secrets_opens_nothing(client, db_session, test_settings, monkeypatch):
    host, auth, _ = await _setup(client, db_session, test_settings)
    server = _Server(monkeypatch, chunks=[f"{TOKEN}\n".encode()])
    _vault(monkeypatch, fail=True)
    response = await client.get(f"{BASE}/hosts/{host.id}/eins/logs", headers=auth)
    assert response.status_code == 409 and "Geheimnisse" in response.json()["detail"]
    assert server.commands == [] and server.streams == []


async def test_log_route_hides_the_reason_when_the_check_itself_fails(client, db_session, test_settings, monkeypatch):
    host, auth, _ = await _setup(client, db_session, test_settings)
    server = _Server(monkeypatch, chunks=[b"x\n"])
    server.run_error = OSError(f"kaputt {TOKEN}")
    _vault(monkeypatch)
    response = await client.get(f"{BASE}/hosts/{host.id}/eins/logs", headers=auth)
    assert response.status_code == 409 and "nicht erreichbar" in response.json()["detail"]
    assert TOKEN not in response.text and server.streams == []


async def test_log_route_refuses_an_entry_stored_under_another_name(client, db_session, test_settings, monkeypatch):
    host, auth, record = await _setup(client, db_session, test_settings)
    record.settings = {**record.settings, "bots": {"eins": {**record.settings["bots"]["eins"], "name": "zwei"}}}
    await db_session.commit()
    server = _Server(monkeypatch, chunks=[b"x\n"])
    _vault(monkeypatch)
    assert (await client.get(f"{BASE}/hosts/{host.id}/eins/logs", headers=auth)).status_code == 404
    assert server.commands == [] and server.streams == []


@pytest.mark.parametrize("extra", [
    {"secrets_version": 2, "applied_secrets_version": 1}, {"secrets_missing": True},
])
async def test_log_route_waits_for_changed_secrets_to_be_applied(client, db_session, test_settings, monkeypatch, extra):
    host, auth, _ = await _setup(client, db_session, test_settings, **extra)
    server = _Server(monkeypatch, chunks=[b"alter wert\n"])
    _vault(monkeypatch)
    response = await client.get(f"{BASE}/hosts/{host.id}/eins/logs", headers=auth)
    assert response.status_code == 409 and "Anwenden" in response.json()["detail"]
    assert server.commands == [] and server.streams == []


async def test_imported_bot_without_secrets_gets_a_live_log(client, db_session, test_settings, monkeypatch):
    host, auth, _ = await _setup(client, db_session, test_settings, secret_names=(), secrets_missing=True,
                                 secrets_version=0, applied_secrets_version=0)
    _Server(monkeypatch, chunks=[b"hallo\n"])
    _vault(monkeypatch)
    listed = (await client.get(BASE, headers=auth)).json()["bots"]
    assert [b["secrets_missing"] for b in listed] == [False]
    response = await client.get(f"{BASE}/hosts/{host.id}/eins/logs", headers=auth)
    assert response.status_code == 200, response.text
    assert {"line": "hallo"} in _events(response)


async def test_log_stream_ends_when_secrets_change(client, db_session, test_settings, monkeypatch):
    host, auth, record = await _setup(client, db_session, test_settings)
    monkeypatch.setattr(_mods().logs, "RECHECK_S", 0.05)

    async def change():
        record.settings = {**record.settings, "bots": {"eins": {**record.settings["bots"]["eins"], "secrets_version": 5}}}
        await db_session.commit()

    server = _Server(monkeypatch, chunks=[b"eins\n"], hang=True, on_chunk=change)
    _vault(monkeypatch)
    response = await asyncio.wait_for(client.get(f"{BASE}/hosts/{host.id}/eins/logs", headers=auth), timeout=10)
    assert "Geheimnisse des Bots wurden geändert" in _events(response)[-1]["end"] and server.closed == 1


async def test_log_stream_ends_when_the_bot_moves_to_another_server(client, db_session, test_settings, monkeypatch):
    host, auth, record = await _setup(client, db_session, test_settings)
    monkeypatch.setattr(_mods().logs, "RECHECK_S", 0.05)

    async def move():
        record.settings = {**record.settings, "bots": {"eins": {**record.settings["bots"]["eins"], "host_id": "anderer"}}}
        await db_session.commit()

    server = _Server(monkeypatch, chunks=[b"eins\n"], hang=True, on_chunk=move)
    _vault(monkeypatch)
    response = await asyncio.wait_for(client.get(f"{BASE}/hosts/{host.id}/eins/logs", headers=auth), timeout=10)
    assert _events(response)[-1] == {"end": "Der Bot wurde gelöscht."} and server.closed == 1


async def test_only_three_logs_per_bot_at_once_and_closing_frees_a_place(client, db_session, test_settings, monkeypatch):
    host, auth, _ = await _setup(client, db_session, test_settings)
    m = _mods()
    limit = m.logs.MAX_STREAMS_PER_BOT
    monkeypatch.setattr(m.logs, "RECHECK_S", 600.0)
    server = _Server(monkeypatch, hang=True)
    _vault(monkeypatch)
    url = f"{BASE}/hosts/{host.id}/eins/logs"
    running = []
    for count in range(1, limit + 1):
        running.append(asyncio.ensure_future(client.get(url, headers=auth)))
        for _ in range(500):
            if len(server.streams) == count:
                break
            await asyncio.sleep(0.01)
        assert len(server.streams) == count
    refused = await client.get(url, headers=auth)
    assert refused.status_code == 409 and "schon 3 Live-Logs offen" in refused.json()["detail"]
    assert len(server.streams) == limit
    server.release.set()
    assert all(r.status_code == 200 for r in await asyncio.wait_for(asyncio.gather(*running), timeout=15))
    assert server.closed == limit
    server.inspect = "kaputt"
    for _ in range(limit + 1):
        assert "nicht prüfen" in (await client.get(url, headers=auth)).json()["detail"]


async def test_log_route_binds_bot_and_server(client, db_session, test_settings, monkeypatch):
    from nodvard_deck.services import hosts as hosts_service

    host, auth, _ = await _setup(client, db_session, test_settings)
    other = await hosts_service.create_host(db_session, name="zweiter", address="10.0.0.16", tags=["bots"])
    plain = await hosts_service.create_host(db_session, name="ohne", address="10.0.0.17")
    await db_session.commit()
    server = _Server(monkeypatch, chunks=[b"x\n"])
    _vault(monkeypatch)
    for url in (
        f"{BASE}/hosts/{other.id}/eins/logs", f"{BASE}/hosts/{plain.id}/eins/logs",
        f"{BASE}/hosts/{host.id}/zwei/logs", f"{BASE}/hosts/{host.id}/Eins%0A/logs", f"{BASE}/hosts/unbekannt/eins/logs",
    ):
        assert (await client.get(url, headers=auth)).status_code == 404, url
    assert server.commands == [] and server.streams == []


async def test_log_route_refuses_a_server_that_lost_its_mark(client, db_session, test_settings, monkeypatch):
    host, auth, _ = await _setup(client, db_session, test_settings, tags=("docker",))
    server = _Server(monkeypatch, chunks=[b"x\n"])
    _vault(monkeypatch)
    assert (await client.get(f"{BASE}/hosts/{host.id}/eins/logs", headers=auth)).status_code == 404
    assert server.commands == [] and server.streams == []


async def test_log_route_reports_an_unreachable_server(client, db_session, test_settings, monkeypatch):
    from nodvard_deck.core import ssh

    host, auth, _ = await _setup(client, db_session, test_settings)
    _Server(monkeypatch)
    _vault(monkeypatch)

    @contextlib.asynccontextmanager
    async def broken(conn, command, **kw):
        raise OSError(f"connect failed {TOKEN}")
        yield

    monkeypatch.setattr(ssh, "open_command_stream", broken)
    response = await client.get(f"{BASE}/hosts/{host.id}/eins/logs", headers=auth)
    assert response.status_code == 502 and TOKEN not in response.text


async def test_log_stream_ends_when_the_bot_is_deleted(client, db_session, test_settings, monkeypatch):
    host, auth, record = await _setup(client, db_session, test_settings)
    m = _mods()
    monkeypatch.setattr(m.logs, "RECHECK_S", 0.05)

    async def delete():
        record.settings = {**record.settings, "bots": {}}
        await db_session.commit()

    server = _Server(monkeypatch, chunks=[b"eins\n"], hang=True, on_chunk=delete)
    _vault(monkeypatch)
    response = await asyncio.wait_for(client.get(f"{BASE}/hosts/{host.id}/eins/logs", headers=auth), timeout=10)
    assert _events(response) == [{"line": "eins"}, {"end": "Der Bot wurde gelöscht."}]
    assert server.closed == 1


async def test_log_stream_ends_when_the_server_loses_its_mark(client, db_session, test_settings, monkeypatch):
    host, auth, record = await _setup(client, db_session, test_settings)
    monkeypatch.setattr(_mods().logs, "RECHECK_S", 0.05)

    async def retag():
        record.settings = {**record.settings, "bot_host_tag": "andere"}
        await db_session.commit()

    server = _Server(monkeypatch, chunks=[b"eins\n"], hang=True, on_chunk=retag)
    _vault(monkeypatch)
    response = await asyncio.wait_for(client.get(f"{BASE}/hosts/{host.id}/eins/logs", headers=auth), timeout=10)
    assert _events(response)[-1] == {"end": "Der Server ist nicht mehr als Bot-Server markiert."}
    assert server.closed == 1


async def _operator(client, db_session):
    from nodvard_deck.core import security
    from nodvard_deck.models import User
    from nodvard_deck.services import auth as auth_service

    roles = await auth_service.ensure_builtin_roles(db_session)
    user = User(username="bediener", password_hash=security.hash_password("whatever123"), is_active=True)
    user.roles.append(roles["operator"])
    db_session.add(user)
    await db_session.commit()
    login = await client.post("/api/v1/auth/login", json={"username": "bediener", "password": "whatever123"})
    assert login.status_code == 200, login.text
    return user, {"Authorization": f"Bearer {login.json()['access_token']}"}


@pytest.mark.parametrize("change,reason", [
    ("roles", "Dir wurde die Berechtigung dafür entzogen."),
    ("inactive", "Das Konto ist nicht mehr aktiv."),
    ("password", "Das Passwort wurde geändert."),
    ("logout", None),
    ("logout_this_login", None),
])
async def test_log_stream_ends_when_access_is_withdrawn(client, db_session, test_settings, monkeypatch, change, reason):
    host, _, _ = await _setup(client, db_session, test_settings)
    user, auth = await _operator(client, db_session)
    monkeypatch.setattr(_mods().logs, "RECHECK_S", 0.05)
    if change == "logout_this_login":
        again = await client.post("/api/v1/auth/login", json={"username": "bediener", "password": "whatever123"})
        assert again.status_code == 200, again.text

    async def withdraw():
        from nodvard_deck.core import security
        from nodvard_deck.db.base import utcnow
        from nodvard_deck.models import RefreshToken
        from sqlalchemy import select, update

        if change == "roles":
            user.roles.clear()
        elif change == "inactive":
            user.is_active = False
        elif change == "password":
            user.password_hash = security.hash_password("ganz-anders-456")
        elif change == "logout":
            await db_session.execute(update(RefreshToken).where(RefreshToken.user_id == user.id).values(revoked_at=utcnow()))
        else:
            rows = (await db_session.execute(
                select(RefreshToken).where(RefreshToken.user_id == user.id).order_by(RefreshToken.created_at)
            )).scalars().all()
            assert len(rows) == 2
            rows[0].revoked_at = utcnow()
        await db_session.commit()

    server = _Server(monkeypatch, chunks=[b"eins\n"], hang=True, on_chunk=withdraw)
    _vault(monkeypatch)
    response = await asyncio.wait_for(client.get(f"{BASE}/hosts/{host.id}/eins/logs", headers=auth), timeout=10)
    from nodvard_deck.services.session_guard import LOGGED_OUT_MESSAGE

    assert _events(response)[-1] == {"end": reason or LOGGED_OUT_MESSAGE}
    assert server.closed == 1


async def test_log_stream_ends_when_the_access_check_breaks(client, db_session, test_settings, monkeypatch):
    from nodvard_deck.services.session_guard import SessionWatch

    host, auth, _ = await _setup(client, db_session, test_settings)
    monkeypatch.setattr(_mods().logs, "RECHECK_S", 0.05)

    async def broken(self, session, **kw):
        raise RuntimeError("Datenbank nicht erreichbar")

    monkeypatch.setattr(SessionWatch, "ended_reason", broken)
    server = _Server(monkeypatch, chunks=[b"eins\n"], hang=True)
    _vault(monkeypatch)
    response = await asyncio.wait_for(client.get(f"{BASE}/hosts/{host.id}/eins/logs", headers=auth), timeout=10)
    assert _events(response)[-1] == {"end": "Die Berechtigung ließ sich nicht prüfen."}
    assert server.closed == 1


# --- Shell -----------------------------------------------------------------------------------------------------------


class _Exec:
    def __init__(self, output=f"{CONTAINER_ID}|eins|1000:1000|true\n", exit_code=0, stderr=""):
        self.result = SimpleNamespace(exit_code=exit_code, stdout=output, stderr=stderr)
        self.argv: list[list[str]] = []
        self.shells: list[str] = []

    async def run_argv(self, host, argv, **kw):
        self.argv.append(list(argv))
        return self.result

    def open_shell(self, host, *, cols, rows, command=None):
        self.shells.append(command)

        @contextlib.asynccontextmanager
        async def cm():
            yield SimpleNamespace(exit_status=None)

        return cm()


def _shell(exec_=None, *, bots=None, tag=None):
    from test_ext_gameserver_bots import _Settings

    m = _mods()
    entries = {"eins": {"name": "eins", "host_id": "h1"}} if bots is None else bots
    settings = _Settings({"bots": entries, **({"bot_host_tag": tag} if tag else {})})
    ctx = SimpleNamespace(settings=settings, exec=exec_ or _Exec())
    return m, ctx, m.shell.BotShell(ctx, m.store.BotStore(ctx))


def _host(**over):
    values = {"id": "h1", "tags": ["bots"], "os_family": "linux", "has_credential": True}
    return SimpleNamespace(**{**values, **over})


async def test_shell_scope_is_bot_and_knows_only_stored_bots():
    _, _, shell = _shell()
    assert shell.scope == "bot"
    assert await shell.can_open_in(_host(), "eins")
    for host, ref in [
        (_host(), "zwei"), (_host(), "nodvard-bot-eins"), (_host(), "eins\n"), (_host(), "Eins"), (_host(), "eins;id"),
        (_host(id="h2"), "eins"), (_host(tags=["docker"]), "eins"), (_host(os_family="windows"), "eins"),
        (_host(has_credential=False), "eins"),
    ]:
        assert not await shell.can_open_in(host, ref), (host, ref)


async def test_shell_refuses_a_stored_name_that_is_no_bot_name():
    _, _, shell = _shell(bots={"eins;id": {"name": "eins;id", "host_id": "h1"}})
    assert not await shell.can_open_in(_host(), "eins;id")


async def test_shell_refuses_an_entry_stored_under_another_name():
    _, _, shell = _shell(bots={"eins": {"name": "zwei", "host_id": "h1"}})
    assert not await shell.can_open_in(_host(), "eins")


async def test_shell_opens_as_the_bot_user_by_container_id():
    m, ctx, shell = _shell()
    session = await shell.open_in(_host(), "eins", cols=80, rows=24)
    assert ctx.exec.argv == [m.commands.console_target("eins")]
    assert ctx.exec.shells == [f"docker exec -it --user 1000:1000 {CONTAINER_ID} sh"]
    await session.close()


@pytest.mark.parametrize("output,exit_code,reason", [
    (f"{CONTAINER_ID}|zwei|1000:1000|true\n", 0, "gehört nicht zu diesem Bot"),
    (f"{CONTAINER_ID}||1000:1000|true\n", 0, "gehört nicht zu diesem Bot"),
    (f"{CONTAINER_ID}|eins|1000:1000|false\n", 0, "läuft gerade nicht"),
    (f"{CONTAINER_ID}|eins|0:0|true\n", 0, "nicht als der Benutzer des Bots"),
    (f"{CONTAINER_ID}|eins||true\n", 0, "nicht als der Benutzer des Bots"),
    (f"{CONTAINER_ID}|eins|1000:1000 --privileged|true\n", 0, "nicht als der Benutzer des Bots"),
    ("", 1, "ließ sich nicht prüfen"),
])
async def test_shell_refuses_foreign_stopped_or_root_containers(output, exit_code, reason):
    m, ctx, shell = _shell(_Exec(output, exit_code))
    with pytest.raises(m.shell.ShellRefused, match=reason) as refused:
        await shell.open_in(_host(), "eins", cols=80, rows=24)
    assert refused.value.readable and ctx.exec.shells == []


async def test_shell_checks_the_bot_again_when_opening():
    m, ctx, shell = _shell()
    with pytest.raises(m.shell.ShellRefused):
        await shell.open_in(_host(tags=[]), "eins", cols=80, rows=24)
    with pytest.raises(m.shell.ShellRefused):
        await shell.open_in(_host(), "zwei", cols=80, rows=24)
    assert ctx.exec.argv == [] and ctx.exec.shells == []


async def test_terminal_session_for_a_bot_needs_a_known_bot(client, db_session, test_settings):
    from nodvard_deck.services import hosts as hosts_service

    host, auth, _ = await _setup(client, db_session, test_settings)
    await hosts_service.add_credential(
        db_session, test_settings, host_id=host.id, kind="ssh_password", username="u", port=22, secret_value="x" * 12,
    )
    await db_session.commit()
    body = {"host_id": host.id, "scope": "bot", "cols": 80, "rows": 24}
    known = await client.post("/api/v1/terminal/sessions", headers=auth, json={**body, "ref": "eins"})
    assert known.status_code == 200, known.text
    for ref in ("zwei", "nodvard-bot-eins"):
        refused = await client.post("/api/v1/terminal/sessions", headers=auth, json={**body, "ref": ref})
        assert refused.status_code == 404 and refused.json()["code"] == "host_not_configured", refused.text


# --- Laden und Namen -------------------------------------------------------------------------------------------------


async def test_extension_loads_with_console_route_and_shell(client, db_session, test_settings):
    from nodvard_deck.ext.runtime import get_extension_runtime
    from nodvard_deck.main import app
    from nodvard_sdk import ScopedTerminalTarget

    await _enable(client, db_session, test_settings)
    app.openapi_schema = None
    try:
        paths = app.openapi()["paths"]
    finally:
        app.openapi_schema = None
    assert set(paths[f"{BASE}/hosts/{{host_id}}/{{bot_id}}/logs"]) == {"get"}
    scopes = [getattr(t, "scope", None) for t in get_extension_runtime().capabilities.query(ScopedTerminalTarget)]
    assert "bot" in scopes


def test_no_submodule_hides_an_imported_name():
    import importlib
    import pkgutil

    for package_name in ("nodvard_deck_ext_gameserver", "nodvard_deck_ext_gameserver.bots"):
        package = importlib.import_module(package_name)
        for info in pkgutil.iter_modules(package.__path__):
            value = getattr(package, info.name, None)
            module = sys.modules.get(f"{package_name}.{info.name}")
            assert value is None or value is module, f"{package_name}.{info.name}"


# --- Geändertes Geheimnis im Tresor ----------------------------------------------------------------------------------

OLD = "alter-Wert-7Qz9kP2"
NEW = "neuer-Wert-3Hx8vL5"


def _runtime_ctx():
    from nodvard_deck.ext.runtime import get_extension_runtime

    return get_extension_runtime().loaded["gameserver"].ctx


async def _applied_with_real_vault(client, db_session, test_settings):
    """Bot mit einem echten Geheimnis im Tresor, angewendet mit dem alten Wert."""
    from nodvard_deck_ext_gameserver.bots.fingerprint import fingerprint

    host, auth, record = await _setup(client, db_session, test_settings)
    created = await client.post("/api/v1/secrets", headers=auth, json={
        "label": "bot-secret:eins:DISCORD_TOKEN", "kind": "api_token", "value": OLD,
    })
    assert created.status_code == 201, created.text
    await db_session.refresh(record)
    entry = record.settings["bots"]["eins"]
    applied = {
        **entry, "applied_secrets_version": entry.get("secrets_version", 0),
        "applied_secrets_fp": await fingerprint(_runtime_ctx(), {"DISCORD_TOKEN": OLD}),
    }
    record.settings = {**record.settings, "bots": {"eins": applied}}
    await db_session.commit()
    return host, auth, record, created.json()["id"]


@pytest.mark.parametrize("hook", [True, False])
async def test_replaced_vault_value_blocks_the_log_until_apply(client, db_session, test_settings, monkeypatch, hook):
    from nodvard_deck.services import extensions as extensions_service

    host, auth, _, secret_id = await _applied_with_real_vault(client, db_session, test_settings)
    server = _Server(monkeypatch, chunks=[f"token {OLD}\n".encode()])
    before = await client.get(f"{BASE}/hosts/{host.id}/eins/logs", headers=auth)
    assert before.status_code == 200 and {"line": "token ***"} in _events(before)

    if not hook:
        # Ein verpasster Hinweis, etwa weil das Modul gerade aus war.
        async def silent(session, labels):
            await session.commit()

        monkeypatch.setattr(extensions_service, "notify_secret_changed", silent)
    replaced = await client.put(f"/api/v1/secrets/{secret_id}/value", headers=auth, json={
        "value": NEW, "current_password": "correct-horse-battery",
    })
    assert replaced.status_code == 204, replaced.text
    # Der Container läuft weiter mit dem alten Wert und schreibt ihn ins Log.
    after = await client.get(f"{BASE}/hosts/{host.id}/eins/logs", headers=auth)
    assert after.status_code == 409 and "Anwenden" in after.json()["detail"]
    assert OLD not in after.text and len(server.streams) == 1


async def _listed(client, auth):
    response = await client.get(BASE, headers=auth)
    assert response.status_code == 200, response.text
    return next(b for b in response.json()["bots"] if b["name"] == "eins")


async def _settled(db_session, record):
    """Merkt den Stand der Einstellungen als angewendet; offen bleibt dann nur, was die Geheimnisse betrifft."""
    from nodvard_deck_ext_gameserver.bots.executor import desired_spec

    entry = record.settings["bots"]["eins"]
    record.settings = {**record.settings, "bots": {"eins": {**entry, "applied_hash": desired_spec(entry, "/x").spec_hash()}}}
    await db_session.commit()


@pytest.mark.parametrize("hook", [True, False])
async def test_replaced_vault_value_offers_apply_in_the_list(client, db_session, test_settings, monkeypatch, hook):
    from nodvard_deck.services import extensions as extensions_service

    _, auth, record, secret_id = await _applied_with_real_vault(client, db_session, test_settings)
    await _settled(db_session, record)
    _Server(monkeypatch)
    before = await _listed(client, auth)
    assert before["pending"] is False and before["secrets_changed"] is False
    if not hook:
        async def silent(session, labels):
            await session.commit()

        monkeypatch.setattr(extensions_service, "notify_secret_changed", silent)
    replaced = await client.put(f"/api/v1/secrets/{secret_id}/value", headers=auth, json={
        "value": NEW, "current_password": "correct-horse-battery",
    })
    assert replaced.status_code == 204
    after = await _listed(client, auth)
    assert after["pending"] is True and after["secrets_changed"] is True
    assert OLD not in str(after) and NEW not in str(after)


async def test_list_marks_unreadable_secrets_and_never_creates_the_key(client, db_session, test_settings, monkeypatch):
    from nodvard_deck.ext.context import Context, SecretsHandle
    from nodvard_deck_ext_gameserver.bots.fingerprint import KEY_LABEL
    from nodvard_sdk import SecretUnavailable

    _, auth, record = await _setup(client, db_session, test_settings)
    await _settled(db_session, record)
    _Server(monkeypatch)
    created = []

    async def get_handle(self, label):
        if label == KEY_LABEL:
            raise SecretUnavailable(label)
        return label

    async def create(self, **kw):
        created.append(kw["label"])
        return kw["label"]

    @contextlib.asynccontextmanager
    async def use(self, handle):
        yield TOKEN

    monkeypatch.setattr(SecretsHandle, "get_handle", get_handle)
    monkeypatch.setattr(SecretsHandle, "create", create)
    monkeypatch.setattr(Context, "vault_use", use)
    listed = await _listed(client, auth)
    assert listed["secrets_changed"] is True and listed["pending"] is True and created == []


async def test_list_without_secrets_or_with_matching_values_is_settled(client, db_session, test_settings, monkeypatch):
    _, auth, record = await _setup(client, db_session, test_settings)
    await _settled(db_session, record)
    _Server(monkeypatch)
    _vault(monkeypatch)
    listed = await _listed(client, auth)
    assert listed["secrets_changed"] is False and listed["pending"] is False


async def test_secret_change_is_marked_by_the_hook(client, db_session, test_settings):
    _, auth, record, secret_id = await _applied_with_real_vault(client, db_session, test_settings)
    version = record.settings["bots"]["eins"]["secrets_version"]
    replaced = await client.put(f"/api/v1/secrets/{secret_id}/value", headers=auth, json={
        "value": NEW, "current_password": "correct-horse-battery",
    })
    assert replaced.status_code == 204
    await db_session.refresh(record)
    assert record.settings["bots"]["eins"]["secrets_version"] == version + 1


async def test_log_stream_ends_when_the_vault_value_changes_without_a_hint(client, db_session, test_settings, monkeypatch):
    from nodvard_deck.core import vault
    from nodvard_deck.db import session_scope

    host, auth, _, secret_id = await _applied_with_real_vault(client, db_session, test_settings)
    monkeypatch.setattr(_mods().logs, "RECHECK_S", 0.05)

    async def change():
        async with session_scope() as session:
            await vault.replace_secret_value(session, vault.load_keyring(test_settings), secret_id, NEW)

    server = _Server(monkeypatch, chunks=[b"eins\n"], hang=True, on_chunk=change)
    response = await asyncio.wait_for(client.get(f"{BASE}/hosts/{host.id}/eins/logs", headers=auth), timeout=10)
    assert "Anwenden" in _events(response)[-1]["end"] and server.closed == 1


async def test_log_route_without_an_applied_fingerprint_opens_nothing(client, db_session, test_settings, monkeypatch):
    host, auth, _ = await _setup(client, db_session, test_settings, applied_secrets_fp=None)
    server = _Server(monkeypatch, chunks=[f"{TOKEN}\n".encode()])
    _vault(monkeypatch)
    response = await client.get(f"{BASE}/hosts/{host.id}/eins/logs", headers=auth)
    assert response.status_code == 409 and "Anwenden" in response.json()["detail"]
    assert server.commands == [] and server.streams == []


async def test_log_route_refuses_when_the_fingerprint_key_cannot_be_read(client, db_session, test_settings, monkeypatch):
    from nodvard_deck.ext.context import Context, SecretsHandle
    from nodvard_deck_ext_gameserver.bots.fingerprint import KEY_LABEL

    host, auth, _ = await _setup(client, db_session, test_settings)
    server = _Server(monkeypatch, chunks=[f"{TOKEN}\n".encode()])

    async def get_handle(self, label):
        if label == KEY_LABEL:
            raise RuntimeError("Tresor gesperrt " + TOKEN)
        return label

    @contextlib.asynccontextmanager
    async def use(self, handle):
        yield TOKEN

    monkeypatch.setattr(SecretsHandle, "get_handle", get_handle)
    monkeypatch.setattr(Context, "vault_use", use)
    response = await client.get(f"{BASE}/hosts/{host.id}/eins/logs", headers=auth)
    assert response.status_code == 409 and "ließ sich nicht prüfen" in response.json()["detail"]
    assert TOKEN not in response.text and server.streams == []


def _key_ctx(*, stored=None, create_fails=False, get_fails=None):
    from nodvard_sdk import SecretUnavailable

    vault = {} if stored is None else {"bot-secret:-:fingerprint-key": stored}
    calls = []

    async def get_handle(label):
        calls.append(("get", label))
        if get_fails:
            raise get_fails
        if label not in vault:
            raise SecretUnavailable(label)
        return label

    async def create(*, label, kind, value, description=None):
        calls.append(("create", label))
        if create_fails:
            vault[label] = "von-nebenan"
            raise RuntimeError("Label bereits vergeben")
        vault[label] = value
        return label

    @contextlib.asynccontextmanager
    async def use(handle):
        yield vault[handle]

    return SimpleNamespace(secrets=SimpleNamespace(get_handle=get_handle, create=create), vault_use=use), vault, calls


async def test_fingerprint_hides_the_value_and_depends_on_the_key():
    from nodvard_deck_ext_gameserver.bots.fingerprint import fingerprint

    one, _, _ = _key_ctx(stored="schluessel-eins")
    two, _, _ = _key_ctx(stored="schluessel-zwei")
    first = await fingerprint(one, {"A": OLD})
    assert first == await fingerprint(one, {"A": OLD}) and OLD not in first
    assert first != await fingerprint(two, {"A": OLD})
    assert first != await fingerprint(one, {"A": NEW})
    assert await fingerprint(one, {"A": "bc"}) != await fingerprint(one, {"Ab": "c"})


async def test_no_secrets_need_no_key():
    from nodvard_deck_ext_gameserver.bots.fingerprint import fingerprint, matches

    ctx, vault, calls = _key_ctx()
    assert await fingerprint(ctx, {}) == "" and calls == [] and vault == {}
    assert matches({}, "") and not matches({}, "abc") and not matches({"applied_secrets_fp": "abd"}, "abc")


async def test_key_is_created_once_and_a_parallel_one_is_used():
    from nodvard_deck_ext_gameserver.bots.fingerprint import KEY_LABEL, fingerprint

    ctx, vault, calls = _key_ctx()
    first = await fingerprint(ctx, {"A": OLD})
    assert len(vault[KEY_LABEL]) == 64 and calls == [("get", KEY_LABEL), ("create", KEY_LABEL)]
    assert await fingerprint(ctx, {"A": OLD}) == first and calls[-1] == ("get", KEY_LABEL)

    raced, vault, _ = _key_ctx(create_fails=True)
    assert await fingerprint(raced, {"A": OLD}) == await fingerprint(_key_ctx(stored="von-nebenan")[0], {"A": OLD})


async def test_key_is_never_replaced_when_the_vault_fails():
    from nodvard_deck_ext_gameserver.bots.fingerprint import fingerprint

    ctx, vault, calls = _key_ctx(get_fails=RuntimeError("gesperrt"))
    with pytest.raises(RuntimeError):
        await fingerprint(ctx, {"A": OLD})
    assert all(kind == "get" for kind, _ in calls) and vault == {}


@pytest.mark.parametrize(("label", "bumped"), [
    ("bot-secret:eins:DISCORD_TOKEN", True),
    ("bot-secret:eins:ANDERES", False),
    ("bot-secret:zwei:DISCORD_TOKEN", False),
    ("bot-secret:-:fingerprint-key", False),
    ("pihole-passwort", False),
    ("x-bot-secret:eins:DISCORD_TOKEN", False),
])
async def test_store_marks_only_the_bot_whose_secret_changed(label, bumped):
    m = _mods()
    data = {"bots": {"eins": {"name": "eins", "secret_names": ["DISCORD_TOKEN"], "secrets_version": 3}}, "andere": 1}

    async def get():
        return data

    async def set_(value):
        data.clear()
        data.update(value)

    store = m.store.BotStore(SimpleNamespace(settings=SimpleNamespace(get=get, set=set_)))
    assert await store.secret_changed(label) is bumped
    assert data["bots"]["eins"]["secrets_version"] == (4 if bumped else 3) and data["andere"] == 1


# --- Anwenden während der Live-Log aufgebaut wird --------------------------------------------------------------------


def _runtime_store():
    from nodvard_deck.ext.runtime import get_extension_runtime

    return get_extension_runtime().loaded["gameserver"].instance._bot_store


async def test_apply_during_log_setup_never_shows_the_new_value(client, db_session, test_settings, monkeypatch):
    from nodvard_deck.core import ssh, vault
    from nodvard_deck.db import session_scope
    from nodvard_deck_ext_gameserver.bots.fingerprint import fingerprint

    host, auth, _, secret_id = await _applied_with_real_vault(client, db_session, test_settings)
    store = _runtime_store()
    output = [f"alt {OLD}\n".encode()]
    applied = asyncio.Event()

    async def replace_and_apply():
        async with session_scope() as session:
            await vault.replace_secret_value(session, vault.load_keyring(test_settings), secret_id, NEW)
        # Wie „Anwenden“: unter der Sperre des Bots neuer Container und neuer Abdruck.
        async with store.operation("eins"):
            output[:] = [f"neu {NEW}\n".encode()]
            await store.update("eins", {"applied_secrets_fp": await fingerprint(_runtime_ctx(), {"DISCORD_TOKEN": NEW})})
            applied.set()

    _Server(monkeypatch, chunks=output)
    inspect = ssh.run
    started: list[asyncio.Task] = []

    async def run(conn, command, **kw):
        if not started:
            started.append(asyncio.ensure_future(replace_and_apply()))
            with contextlib.suppress(asyncio.TimeoutError):
                await asyncio.wait_for(asyncio.shield(applied.wait()), timeout=0.5)
        return await inspect(conn, command, **kw)

    monkeypatch.setattr(ssh, "run", run)
    response = await asyncio.wait_for(client.get(f"{BASE}/hosts/{host.id}/eins/logs", headers=auth), timeout=10)
    await asyncio.wait_for(started[0], timeout=5)
    assert response.status_code == 200 and {"line": "alt ***"} in _events(response)
    assert NEW not in response.text


async def test_log_refuses_while_an_action_holds_the_bot(client, db_session, test_settings, monkeypatch):
    host, auth, _ = await _setup(client, db_session, test_settings)
    server = _Server(monkeypatch, chunks=[b"eins\n"])
    _vault(monkeypatch)
    async with _runtime_store().operation("eins"):
        response = await asyncio.wait_for(client.get(f"{BASE}/hosts/{host.id}/eins/logs", headers=auth), timeout=5)
    assert response.status_code == 409 and "Aktion" in response.json()["detail"]
    assert server.commands == [] and server.streams == []


async def test_running_check_compares_with_the_values_the_log_started_with(client, db_session, test_settings, monkeypatch):
    from nodvard_deck.core import vault
    from nodvard_deck.db import session_scope
    from nodvard_deck_ext_gameserver.bots.fingerprint import fingerprint

    host, auth, _, secret_id = await _applied_with_real_vault(client, db_session, test_settings)
    monkeypatch.setattr(_mods().logs, "RECHECK_S", 0.05)
    store = _runtime_store()

    async def apply_new():
        async with session_scope() as session:
            await vault.replace_secret_value(session, vault.load_keyring(test_settings), secret_id, NEW)
        await store.update("eins", {"applied_secrets_fp": await fingerprint(_runtime_ctx(), {"DISCORD_TOKEN": NEW})})

    # Tresor und Abdruck passen danach zueinander, aber nicht mehr zur Schwärzung des offenen Stroms.
    server = _Server(monkeypatch, chunks=[b"eins\n"], hang=True, on_chunk=apply_new)
    response = await asyncio.wait_for(client.get(f"{BASE}/hosts/{host.id}/eins/logs", headers=auth), timeout=10)
    assert "Anwenden" in _events(response)[-1]["end"] and server.closed == 1


@pytest.mark.parametrize("later", [None, {"host_id": "anderer"}, {"secrets_version": 1}])
async def test_log_reads_the_bot_again_under_the_lock(client, db_session, test_settings, monkeypatch, later):
    from nodvard_deck_ext_gameserver.bots.store import BotStore

    host, auth, _ = await _setup(client, db_session, test_settings)
    server = _Server(monkeypatch, chunks=[f"{TOKEN}\n".encode()])
    _vault(monkeypatch)
    read = BotStore.bots
    calls = []

    async def bots(self):
        found = await read(self)
        calls.append(1)
        if len(calls) > 1:
            return {} if later is None else {"eins": {**found["eins"], **later}}
        return found

    monkeypatch.setattr(BotStore, "bots", bots)
    response = await client.get(f"{BASE}/hosts/{host.id}/eins/logs", headers=auth)
    assert response.status_code == 409 and len(calls) == 2
    assert server.commands == [] and server.streams == []
