import ast
import re
from pathlib import Path

ROOT = Path(__file__).resolve().parents[2]
PIHOLE_CHECKLIST = ROOT / "docs/abnahme/ABNAHME-PIHOLE.md"
PIHOLE_PAGE = ROOT / "extensions/pihole/frontend/src/PiholePage.tsx"
PIHOLE_BACKEND_DIR = ROOT / "extensions/pihole/src/nodvard_deck_ext_pihole"
PIHOLE_CLIENT = PIHOLE_BACKEND_DIR / "client.py"

STEP_HEADING = re.compile(r"^### (\d+)\. (.+)$", re.MULTILINE)
PLACEHOLDER_OR_NUMBER = re.compile(r"(<Zahl>|<Code>|<Domain>|(?<!-)\bX\b(?!-)|\b\d+\b)")
NON_UI_PATTERNS = (
    re.compile(r"https?://\S+"),
    re.compile(r"(?:GET|POST|PUT|PATCH|DELETE) /\S+"),
    re.compile(r"/[\w./-]+"),
    re.compile(r"[\w./-]+\.(?:py|tsx|ts|md|toml|json)"),
    re.compile(r"[\d.,]+(?:\s*%)?"),
    re.compile(r"[a-z0-9.-]+\.example\.(?:com|org|net)"),
)


def _pihole_steps() -> list[tuple[int, str, str]]:
    text = PIHOLE_CHECKLIST.read_text(encoding="utf-8")
    matches = list(STEP_HEADING.finditer(text))
    steps: list[tuple[int, str, str]] = []
    for idx, match in enumerate(matches):
        start = match.end()
        end = matches[idx + 1].start() if idx + 1 < len(matches) else len(text)
        steps.append((int(match.group(1)), match.group(2).strip(), text[start:end]))
    return steps


def _render_fstring(node: ast.JoinedStr) -> list[str]:
    variants = [""]
    for part in node.values:
        if isinstance(part, ast.Constant) and isinstance(part.value, str):
            options = [part.value]
        elif isinstance(part, ast.FormattedValue):
            expr = part.value
            if isinstance(expr, ast.Name) and expr.id in {"service", "SERVICE"}:
                options = ["Pi-hole"]
            elif isinstance(expr, ast.Name) and expr.id == "rest":
                options = ["noch <NUM> Min."]
            elif isinstance(expr, ast.Name) and expr.id == "code":
                options = ["", " (HTTP <NUM>)"]
            elif isinstance(expr, ast.Name) and expr.id == "word":
                options = ["erlaubt", "gesperrt"]
            elif (
                isinstance(expr, ast.Call)
                and isinstance(expr.func, ast.Name)
                and expr.func.id == "pause_text"
            ):
                options = ["<NUM> Minute", "<NUM> Minuten"]
            else:
                options = ["<VAR>"]
        else:
            options = ["<VAR>"]
        variants = [prefix + option for prefix in variants for option in options]
    return variants


def _collect_strings(node: ast.AST, out: list[str]) -> None:
    if isinstance(node, ast.Expr) and isinstance(node.value, ast.Constant) and isinstance(node.value.value, str):
        return
    if isinstance(node, ast.JoinedStr):
        out.extend(_render_fstring(node))
        return
    if isinstance(node, ast.Constant) and isinstance(node.value, str):
        out.append(node.value)
        return
    for child in ast.iter_child_nodes(node):
        _collect_strings(child, out)


def _python_texts(path: Path) -> list[str]:
    texts: list[str] = []
    _collect_strings(ast.parse(path.read_text(encoding="utf-8")), texts)
    return texts


def _pihole_source_corpus() -> str:
    page = re.sub(r"\$\{[^}]+\}|\{m\}", "<NUM>", PIHOLE_PAGE.read_text(encoding="utf-8"))
    parts = [page]
    for py_file in sorted(PIHOLE_BACKEND_DIR.glob("*.py")):
        parts.extend(_python_texts(py_file))
    return "\n".join(parts)


def _is_non_ui_token(token: str) -> bool:
    return any(pattern.fullmatch(token) for pattern in NON_UI_PATTERNS)


def _token_pattern(token: str) -> re.Pattern[str]:
    pieces: list[str] = []
    for part in PLACEHOLDER_OR_NUMBER.split(token):
        if not part:
            continue
        if part in {"<Zahl>", "<Code>", "X"}:
            pieces.append(re.escape("<NUM>"))
        elif part == "<Domain>":
            pieces.append(re.escape("<VAR>"))
        elif part.isdigit():
            pieces.append(f"(?:{re.escape(part)}|{re.escape('<NUM>')})")
        else:
            pieces.append(re.escape(part))
    return re.compile("".join(pieces))


def test_pihole_checklist_steps_are_numbered_1_to_11():
    assert [number for number, _, _ in _pihole_steps()] == list(range(1, 12))


def test_pihole_checklist_pause_lengths_match_buttons():
    _, _, body = _pihole_steps()[3]
    documented = [int(value) for value in re.findall(r"`(\d+) Min\.`", body)]
    page = PIHOLE_PAGE.read_text(encoding="utf-8")
    pause_minutes = re.search(r"\bconst PAUSE_MINUTES\s*=\s*(\[[\d,\s]+\])", page)
    assert pause_minutes is not None
    assert documented == ast.literal_eval(pause_minutes.group(1))


def test_pihole_resume_expects_pause_controls():
    steps = _pihole_steps()
    number, title, body = steps[4]
    assert (number, title) == (5, "Manuelles Fortsetzen der Blockierung")
    assert "`Blockierung fortsetzen`" in body
    assert "`Blockierung aktiv`" in body
    assert "`Blockierung pausieren:`" in body
    assert "`Werbung und Tracker werden im ganzen Netz blockiert.`" not in body


def test_pihole_checklist_ui_texts_match_source():
    corpus = _pihole_source_corpus()
    missing: list[tuple[int, str]] = []
    for number, _, body in _pihole_steps():
        for raw in re.findall(r"`([^`]+)`", body):
            token = " ".join(raw.split())
            if _is_non_ui_token(token):
                continue
            if not _token_pattern(token).search(corpus):
                missing.append((number, token))
    assert not missing, f"Texte der Oberfläche fehlen im Quelltext: {missing}"


def test_pihole_checklist_covers_unconfirmed_pause_messages():
    _, _, body = _pihole_steps()[5]
    texts = _python_texts(PIHOLE_BACKEND_DIR / "actions.py")
    normalized = " ".join(body.split())
    for fragment in ("Pause nicht übernommen", "Pause nicht bestätigt"):
        message = next(text for text in texts if fragment in text)
        assert f"`{message}`" in normalized

    warning = next(text.strip() for text in texts if "Pi-hole meldet keine Restzeit" in text)
    cases = re.split(r"(?m)^  \d+\. |^\* ", body)
    assert any(
        "`disabled` ohne Restzeit:" in case and f"`{warning}`" in " ".join(case.split())
        for case in cases
    )


def test_pihole_checklist_covers_redirect_message_prefixes():
    _, _, body = _pihole_steps()[10]
    documented = set(re.findall(r"`([^`]+)`", " ".join(body.split())))
    messages = [
        text
        for text in _python_texts(PIHOLE_BACKEND_DIR / "transport.py")
        if text.startswith("Pi-hole leitet auf eine andere Adresse um")
    ]
    assert len(messages) == 2
    prefixes = {
        ". ".join(message.split(". ", 2)[:2]).replace("<NUM>", "<Code>") + "."
        for message in messages
    }
    assert prefixes <= documented


def test_home_assistant_checklist_covers_connection_test():
    text = (ROOT / "docs/abnahme/ABNAHME-HOME-ASSISTANT.md").read_text(encoding="utf-8")
    section = text.split("### 2. Adresse, Zugangs-Token im Tresor und Verbindungsprüfung\n", 1)[1].split("\n### ", 1)[0]
    expected, failure = section.split("**Fehlerfall:**", 1)
    connection_test = expected.split("**Erwartetes Verhalten:**", 1)[1].split("`Verbindung testen`", 1)[1]
    assert "`GET /api/`" in connection_test
    assert "`GET /api/states`" in connection_test.split("`GET /api/`", 1)[1]
    assert "20 Sekunden" in connection_test
    assert "Entitäten nicht lesen" in failure
    assert "Dauert `GET /api/` zu lange, meldet Deck `antwortet nicht (Zeitüberschreitung)`" in failure
    assert "Dauert `/api/states` nach erfolgreichem `GET /api/` zu lange" in failure
    assert "`Der Abruf der Entitäten (/api/states) hat zu lange gedauert.`" in failure


def _pihole_client_constants() -> dict[str, float | int]:
    tree = ast.parse(PIHOLE_CLIENT.read_text(encoding="utf-8"))
    return {
        node.targets[0].id: ast.literal_eval(node.value)
        for node in tree.body
        if isinstance(node, ast.Assign)
        and len(node.targets) == 1
        and isinstance(node.targets[0], ast.Name)
        and node.targets[0].id in {"GRAVITY_TIMEOUT_S", "GRAVITY_TAIL_CHARS"}
    }


def test_english_pihole_checklist_explains_gravity_step_timeout():
    constants = _pihole_client_constants()
    timeout_s = int(constants["GRAVITY_TIMEOUT_S"])
    tail_chars = int(constants["GRAVITY_TAIL_CHARS"])
    text = (ROOT / "docs/en/abnahme/README.md").read_text(encoding="utf-8")
    entry = text.split("* [Pi-hole Acceptance Checklist]", 1)[1].split("\n\n* ", 1)[0]
    normalized = " ".join(entry.split())
    assert f"{timeout_s} seconds" in normalized
    assert f"{timeout_s // 60} minutes" in normalized
    assert "per connect and read step" in normalized
    assert "not a total duration limit" in normalized
    assert f"{tail_chars:,} characters" in normalized
    assert "console output" in normalized
    assert "with a 10-minute timeout" not in normalized
