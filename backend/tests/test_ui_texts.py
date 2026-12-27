import importlib.util
import json
from pathlib import Path

import pytest
import yaml

ROOT = Path(__file__).resolve().parents[2]
SPEC = importlib.util.spec_from_file_location("check_ui_texts", ROOT / "scripts/check_ui_texts.py")
guard = importlib.util.module_from_spec(SPEC)
SPEC.loader.exec_module(guard)


def kept(rows, kind="sichtbar", reason=None):
    return [row + [kind] + ([reason] if reason else []) for row in rows]


def test_repository_texts():
    assert guard.check_backend() == []


@pytest.mark.parametrize("source", [
    'raise HTTPException(400, detail="Abbrechen")',
    'raise HTTPException(400, "Abbruch")',
    'raise HTTPException(400, "Umdrehen")',
    'spec = ActionSpec(id="test", label="Loslegen")',
    'notification = Notification(title="Hallo", body="Fertig")',
    'result = {"summary": "Abgeschlossen", "detail": "Hallo"}',
    'label = "Hallo"',
    'result = {"subtitle": "Umdrehen"}',
    'detail = ("Bitte "\n          "warten")',
    'detail = """Bitte\nwarten"""',
    'detail = f"Text {name}: {\'Abbrechen\' if ok else \'Speichern\'}"',
])
def test_new_fixed_text_fails(source):
    file = "backend/src/nodvard_deck/example.py"
    rows = guard.python_texts(file, source)
    assert rows
    assert any("neue Textstelle" in error for error in guard.inventory_errors({file: rows}, {}))


def test_current_inventory_is_green_and_new_api_error_is_red():
    file = "extensions/example/src/example.py"
    old = 'raise HTTPException(400, detail="Bitte warten")'
    rows = guard.python_texts(file, old)
    inventory = {file: kept(rows)}
    assert guard.inventory_errors({file: rows}, inventory) == []
    changed = old + '\nraise HTTPException(400, detail="Abbrechen")'
    assert any("neue Textstelle" in error for error in guard.inventory_errors({file: guard.python_texts(file, changed)}, inventory))


@pytest.mark.parametrize("source", [
    'raise HTTPException(400, detail="Speichern")',
    'pass',
])
def test_changed_or_removed_exception_fails(source):
    file = "backend/src/nodvard_deck/example.py"
    inventory = {file: kept(guard.python_texts(file, 'raise HTTPException(400, detail="Abbrechen")'))}
    errors = guard.inventory_errors({file: guard.python_texts(file, source)}, inventory)
    assert any("veraltete Altstelle" in error for error in errors)


def test_blank_line_and_indentation_do_not_change_inventory():
    file = "example.py"
    source = 'raise HTTPException(400, detail="Cancel")'
    inventory = {file: kept(guard.python_texts(file, source))}
    for changed in ("\n" + source, "if True:\n    " + source):
        assert guard.inventory_errors({file: guard.python_texts(file, changed)}, inventory) == []


def test_text_occurrences_are_counted_per_file():
    file = "example.py"
    source = 'raise HTTPException(400, detail="Cancel")'
    inventory = {file: kept(guard.python_texts(file, source))}
    changed = 'label = "Continue"\n' + source + "\n" + source
    errors = guard.inventory_errors({file: guard.python_texts(file, changed)}, inventory)
    assert len(errors) == 2
    assert all("neue Textstelle" in error for error in errors)
    assert any('"Cancel"' in error for error in errors)
    assert any('"Continue"' in error for error in errors)


def test_detail_dictionary_keys_are_not_visible_text():
    source = 'raise HTTPException(400, detail={"url": "Invalid URL", "group": {"code": "Invalid group"}, "name": app.name})'
    rows = guard.python_texts("example.py", source)
    assert [row[3] for row in rows] == ['"Invalid URL"', '"Invalid group"', '"name"']
    assert len(guard.inventory_errors({"example.py": rows}, {})) == 3


def test_parent_map_is_built_once(monkeypatch):
    walk = guard.ast.walk
    calls = []

    def counted_walk(node):
        calls.append(node)
        return walk(node)

    monkeypatch.setattr(guard.ast, "walk", counted_walk)
    source = '\n'.join(f'result_{index} = {{"label": "Continue", "code": "ok"}}' for index in range(100))
    rows = guard.python_texts("example.py", source)
    assert len(rows) == 100
    assert len(calls) == 1


def test_user_data_and_technical_values_need_a_reason():
    file = "example.py"
    rows = guard.python_texts(file, 'value = data["name"]')
    assert rows
    for kind in ("Nutzerdatum", "technischer Wert"):
        assert guard.inventory_errors({file: rows}, {file: kept(rows, kind, "Feldname im Antwortvertrag")}) == []
        assert any("Grund fehlt" in error for error in guard.inventory_errors({file: rows}, {file: kept(rows, kind)}))
    assert any("doppelte Altstelle" in error for error in guard.inventory_errors({file: rows}, {file: kept(rows) * 2}))


def test_multiline_and_template_expressions_keep_the_complete_source():
    source = 'detail = ("Bitte "\n          f"{\'Abbrechen\' if ok else name}")'
    rows = guard.python_texts("example.py", source)
    assert len(rows) == 1
    assert rows[0][3] == '"Bitte "\n          f"{\'Abbrechen\' if ok else name}"'


def test_comments_docstrings_and_logs_are_not_product_texts():
    source = '\n'.join([
        '"""Abbrechen"""',
        '# Speichern',
        'logger.warning("Bitte warten")',
        'class Example:',
        '    """Abbrechen"""',
        '    field = 1',
        '    """Beschreibung des Feldes"""',
    ])
    assert guard.python_texts("example.py", source) == []


def test_manifest_is_read_as_data():
    source = '[extension]\nname = "Beispiel"\ndescription = """Bitte\nwarten"""\n[settings]\nschema = "settings.schema.json"'
    rows = guard.manifest_texts(source)
    assert rows == [["name", "manifest", "Beispiel"], ["description", "manifest", "Bitte\nwarten"]]
    assert len(guard.inventory_errors({"extension.toml": rows}, {})) == 2


@pytest.mark.parametrize("parent", ["checkouts", "test", "tests", "__fixtures__", "preview"])
def test_new_files_are_scanned_without_git_add(tmp_path, parent):
    base = tmp_path / parent / "deck"
    product = base / "extensions/example/src/example.py"
    product.parent.mkdir(parents=True)
    product.write_text('raise ValueError("Abbrechen")', encoding="utf-8")
    for relative in ("test_example.py", "test/example.py", "tests/example.py", "__fixtures__/example.py", "preview/example.py"):
        test = product.parent / relative
        test.parent.mkdir(parents=True, exist_ok=True)
        test.write_text('raise ValueError("Abbrechen")', encoding="utf-8")
    assert list(guard.backend_texts(base)) == ["extensions/example/src/example.py"]


def assert_guards_in_ci(source):
    jobs = yaml.safe_load(source)["jobs"]
    for job, command, condition in (
        ("backend", "python scripts/check_ui_texts.py", None),
        ("frontend", "node scripts/check_ui_texts.mjs", "github.event_name != 'pull_request'"),
        (
            "frontend", 'node scripts/check_ui_texts.mjs --base "$(git merge-base HEAD "$PR_BASE_SHA")"',
            "github.event_name == 'pull_request'",
        ),
        ("frontend", "node scripts/check_text_catalogs.mjs", None),
    ):
        steps = [
            step for step in jobs[job]["steps"]
            if step.get("run") == command and step.get("if") == condition
        ]
        assert steps, f"{job}: {command}"
        for step in steps:
            assert step.get("continue-on-error", False) is False, f"{job}: {command}: continue-on-error"
            if "$PR_BASE_SHA" in command:
                expected = "${{ github.event.pull_request.base.sha }}"
                assert (step.get("env") or {}).get("PR_BASE_SHA") == expected, f"{job}: PR_BASE_SHA muss {expected} sein"
    checkouts = [
        step for step in jobs["frontend"]["steps"] if step.get("uses", "").startswith("actions/checkout@")
    ]
    assert checkouts and all(step.get("with", {}).get("fetch-depth") == 0 for step in checkouts), (
        "frontend: actions/checkout braucht fetch-depth: 0"
    )


def test_guards_are_in_ci():
    source = (ROOT / ".github/workflows/ci.yml").read_text(encoding="utf-8")
    assert_guards_in_ci(source)
    workflow = yaml.safe_load(source)
    triggers = workflow.get("on", workflow.get(True))
    for event in ("push", "pull_request"):
        assert triggers[event]["paths"] == ["**", "!**/*.md", "!docs/**", "docs/ui_texts.json"]


def test_ci_requires_an_active_catalog_step():
    workflow = (ROOT / ".github/workflows/ci.yml").read_text(encoding="utf-8")
    command = "node scripts/check_text_catalogs.mjs"
    commented = workflow.replace(f"      - run: {command}", f"      # - run: {command}")
    assert commented != workflow
    with pytest.raises(AssertionError, match=command):
        assert_guards_in_ci(commented)


CI_GUARD = "node scripts/check_ui_texts.mjs"
CI_PR_GUARD = 'node scripts/check_ui_texts.mjs --base "$(git merge-base HEAD "$PR_BASE_SHA")"'
CI_PR_BASE = "          PR_BASE_SHA: ${{ github.event.pull_request.base.sha }}\n"


@pytest.mark.parametrize(("old", "new", "message"), [
    *[
        (f"      - run: {command}\n", f"      - run: {command}\n        continue-on-error: true\n", message)
        for command, message in (
            ("python scripts/check_ui_texts.py", r"backend: python scripts/check_ui_texts\.py"),
            (f"{CI_GUARD}\n        if: github.event_name != 'pull_request'", r"frontend: node scripts/check_ui_texts\.mjs"),
            ("node scripts/check_text_catalogs.mjs", r"frontend: node scripts/check_text_catalogs\.mjs"),
        )
    ],
    (f"        run: {CI_PR_GUARD}\n", f"        continue-on-error: true\n        run: {CI_PR_GUARD}\n",
     r"frontend: .*--base"),
    ("          fetch-depth: 0\n", "          fetch-depth: 1\n", "frontend: .*fetch-depth"),
    ("        with:\n          fetch-depth: 0\n", "", "frontend: .*fetch-depth"),
    (CI_PR_BASE, "", "frontend: .*PR_BASE_SHA"),
    (CI_PR_BASE, "          PR_BASE_SHA: ${{ github.sha }}\n", "frontend: .*PR_BASE_SHA"),
], ids=[
    "backend-weich", "push-weich", "katalog-weich", "pr-weich",
    "tiefe-1", "tiefe-fehlt", "basis-fehlt", "basis-falsch",
])
def test_ci_rejects_a_weakened_text_guard(old, new, message):
    workflow = (ROOT / ".github/workflows/ci.yml").read_text(encoding="utf-8")
    assert workflow.count(old) == 1
    with pytest.raises(AssertionError, match=message):
        assert_guards_in_ci(workflow.replace(old, new))


@pytest.mark.parametrize(("file", "expression", "count"), [
    ("backend/src/nodvard_deck/api/v1/terminal.py", '""', 1),
    ("extensions/docker/src/nodvard_deck_ext_docker/shell.py", '"own_container"', 1),
    ("extensions/docker/src/nodvard_deck_ext_docker/shell.py", '"container_stopped"', 3),
    ("extensions/docker/src/nodvard_deck_ext_docker/shell.py", '"container_paused"', 1),
    ("extensions/docker/src/nodvard_deck_ext_docker/shell.py", '"container_dead"', 1),
    ("extensions/shield/src/nodvard_deck_ext_shield/intrusion.py", '"MESSAGE"', 1),
    ("extensions/shield/src/nodvard_deck_ext_shield/intrusion.py", '"echo @@uid; id -u; "', 1),
], ids=[
    "ersatzwert", "eigener-container", "gestoppt", "pausiert", "defekt",
    "journalfeld", "shell-befehl",
])
def test_internal_values_are_technical_in_inventory(file, expression, count):
    inventory = json.loads((ROOT / "docs/ui_texts.json").read_text(encoding="utf-8"))
    command = expression.startswith('"echo ')
    rows = [row for row in inventory[file] if (row[3].startswith(expression) if command else row[3] == expression)]
    assert len(rows) == count
    assert all(row[4] == "technischer Wert" and len(row) > 5 and row[5].strip() for row in rows)


def test_inventory_has_all_three_classifications():
    inventory = json.loads((ROOT / "docs/ui_texts.json").read_text(encoding="utf-8"))
    kinds = {row[3 if file.endswith((".json", ".toml")) else 4] for file, rows in inventory.items() for row in rows}
    assert kinds == {"sichtbar", "Nutzerdatum", "technischer Wert"}


@pytest.mark.parametrize("expression", [
    '"Es gibt noch keine Benutzer (die Einrichtung im Browser ist noch nicht gemacht)."',
    '''f"{'Benutzername':<24} {'Rolle':<10} {'Status':<10} Zwei-Faktor"''',
    'f"„{user.username}“ hat keine Zwei-Faktor-Anmeldung – nichts zu tun."',
], ids=["leere-benutzerliste", "tabellenkopf", "zwei-faktor-aus"])
def test_admin_cli_output_is_visible_in_inventory(expression):
    inventory = json.loads((ROOT / "docs/ui_texts.json").read_text(encoding="utf-8"))
    rows = inventory["backend/src/nodvard_deck/admin.py"]
    assert [row[4] for row in rows if row[3] == expression] == ["sichtbar"]
