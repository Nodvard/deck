#!/usr/bin/env python3
"""Prüft feste Texte in Backend, SDK und Manifesten."""

from __future__ import annotations

import ast
import json
import re
import sys
import tomllib
from pathlib import Path

ROOT = Path(__file__).resolve().parents[1]
RULES = json.loads((ROOT / "scripts/ui_text_rules.json").read_text(encoding="utf-8"))
GERMAN = re.compile(RULES["german"], re.IGNORECASE)
FIELDS = re.compile(RULES["fields"])


def python_texts(file: str, source: str) -> list[list]:
    tree = ast.parse(source, filename=file)
    parents = {child: parent for parent in ast.walk(tree) for child in ast.iter_child_nodes(parent)}
    rows = []

    def visible(node):
        child = node
        while (parent := parents.get(child)) is not None:
            if isinstance(parent, ast.Dict) and child in parent.keys:
                return False
            if isinstance(parent, ast.keyword) and FIELDS.fullmatch(parent.arg or ""):
                return True
            if isinstance(parent, ast.Dict):
                for key, value in zip(parent.keys, parent.values):
                    if child is value and isinstance(key, ast.Constant) and isinstance(key.value, str) and FIELDS.fullmatch(key.value):
                        return True
            if isinstance(parent, (ast.Assign, ast.AnnAssign)):
                targets = parent.targets if isinstance(parent, ast.Assign) else [parent.target]
                if any(FIELDS.fullmatch(ast.unparse(target)) or re.search(r"(?:TEXTS?|LABELS?|MESSAGES?|ERRORS?|TITLE|DESCRIPTION|NOTICE|HINT)$", ast.unparse(target)) for target in targets):
                    return True
            if isinstance(parent, ast.Raise):
                return True
            child = parent
        return False

    def visit(node):
        if isinstance(node, ast.Expr) and isinstance(node.value, ast.Constant) and isinstance(node.value.value, str):
            return
        if isinstance(node, ast.Call) and re.match(r"(?:logger|logging|log)\.", ast.unparse(node.func)):
            return
        if isinstance(node, (ast.Constant, ast.JoinedStr)):
            if isinstance(node, ast.Constant) and not isinstance(node.value, str):
                return
            text = ast.get_source_segment(source, node)
            if text and (GERMAN.search(text) or visible(node)):
                rows.append([node.lineno, node.col_offset + 1, "python", text])
            return
        for child in ast.iter_child_nodes(node):
            visit(child)

    visit(tree)
    return sorted(rows)


def manifest_texts(source: str) -> list[list]:
    manifest = tomllib.loads(source).get("extension", {})
    rows = []
    for field in ("name", "description"):
        if field in manifest:
            rows.append([field, "manifest", manifest[field]])
    return rows


def backend_texts(base: Path = ROOT) -> dict[str, list[list]]:
    found = {}
    roots = [base / "backend/src", base / "sdk/python/nodvard_sdk", *sorted((base / "extensions").glob("*/src"))]
    for directory in roots:
        for file in sorted(directory.rglob("*.py")):
            rel = file.relative_to(base)
            if any(part in {"test", "tests", "__fixtures__", "preview"} for part in rel.parts) or file.name.startswith("test_"):
                continue
            key = rel.as_posix()
            rows = python_texts(key, file.read_text(encoding="utf-8"))
            if rows:
                found[key] = rows
    for file in sorted((base / "extensions").glob("*/extension.toml")):
        rows = manifest_texts(file.read_text(encoding="utf-8"))
        if rows:
            found[file.relative_to(base).as_posix()] = rows
    return found


def inventory_errors(found: dict, inventory: dict) -> list[str]:
    errors = []
    for file in sorted(found.keys() | inventory.keys()):
        size = 3 if file.endswith(".toml") else 4

        def indexed(rows):
            counts = {}
            result = []
            for row in rows:
                text = row[size - 1]
                index = counts.get(text, 0)
                counts[text] = index + 1
                key = (text, index) if size == 4 else tuple(row[:size])
                result.append((key, row))
            return result

        actual = dict(indexed(found.get(file, [])))
        allowed = set()
        for key, row in indexed(inventory.get(file, [])):
            classification = row[size] if len(row) > size else None
            if classification not in {"sichtbar", "Nutzerdatum", "technischer Wert"} or (classification != "sichtbar" and (len(row) <= size + 1 or not row[size + 1].strip())):
                errors.append(f"{file}:{row[0]}: Einstufung oder Grund fehlt")
            if key in allowed or (size == 4 and (key[0], 0) in actual and key not in actual):
                errors.append(f"{file}:{row[0]}: doppelte Altstelle")
            allowed.add(key)
            if key not in actual:
                errors.append(f"{file}:{row[0]}: veraltete Altstelle {row[size - 1]}")
        for key, row in actual.items():
            if key not in allowed:
                errors.append(f"{file}:{row[0]}: neue Textstelle {row[size - 1]}")
    return errors


def check_backend(base: Path = ROOT) -> list[str]:
    inventory = json.loads((base / "docs/ui_texts.json").read_text(encoding="utf-8"))
    selected = {file: rows for file, rows in inventory.items() if file.endswith((".py", ".toml"))}
    return inventory_errors(backend_texts(base), selected)


if __name__ == "__main__":
    findings = check_backend()
    print("\n".join(findings) if findings else "OK: Textbestand Backend, SDK und Manifeste")
    sys.exit(1 if findings else 0)
