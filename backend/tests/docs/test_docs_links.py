from __future__ import annotations

import html
import os
import posixpath
import re
import shutil
import subprocess
import unicodedata
from html.parser import HTMLParser
from pathlib import Path, PurePosixPath
from urllib.parse import unquote, urlsplit

import pytest

ROOT = Path(__file__).resolve().parents[3]
LABEL = r"\[((?:\\.|[^\[\]\\]|\[[^\[\]]*\])*)\]"
DESTINATION = r'(?:<([^>\n]*)>|((?:\\.|[^\s()\\]|\([^()\n]*\))*))'
LINK = re.compile(LABEL + r'\(\s*' + DESTINATION + r'''(?:\s+["'][^\n]*?["'])?\s*\)''')
REFERENCE = re.compile(LABEL + r"(?:\[([^\]\n]*)\])?")
DEFINITION = re.compile(r"^ {0,3}" + LABEL + r":\s*" + DESTINATION + r".*$", re.MULTILINE)
requires_git = pytest.mark.skipif(shutil.which("git") is None, reason="Git fehlt")


def _git(root: Path, *args: str, data: str | None = None) -> str:
    # Vertrauenseinstellungen von Git gelten auch dann, wenn fremde Attribute ignoriert werden.
    return subprocess.run(
        ["git", "-c", f"core.attributesFile={os.devnull}", *args],
        cwd=root, input=data, capture_output=True, text=True,
        encoding="utf-8", check=True, timeout=30,
        env={**os.environ, "GIT_ATTR_NOSYSTEM": "1"},
    ).stdout


def _exported_paths(root: Path) -> set[str]:
    files = set(_git(root, "ls-files", "-z").rstrip("\0").split("\0")) - {""}
    paths = files | {str(parent) for name in files for parent in PurePosixPath(name).parents if str(parent) != "."}
    attributes = _git(root, "check-attr", "-z", "--stdin", "export-ignore", data="\0".join(sorted(paths)) + "\0")
    fields = attributes.rstrip("\0").split("\0")
    ignored = {name for name, _, value in zip(fields[::3], fields[1::3], fields[2::3]) if value == "set"}
    return {
        name for name in files
        if not any(str(part) in ignored for part in (PurePosixPath(name), *PurePosixPath(name).parents))
    }


def _blank(match: re.Match) -> str:
    return re.sub(r"[^\n]", " ", match.group())


def _prose(text: str) -> str:
    text = re.sub(r"<!--[\s\S]*?-->", _blank, text)
    lines = []
    list_indents = []
    fence = ""
    fence_indent = 0
    for line in text.splitlines(keepends=True):
        if not line.strip():
            lines.append(line)
            continue

        expanded = line.expandtabs(4)
        indent = len(expanded) - len(expanded.lstrip(" "))
        while list_indents and indent < list_indents[-1]:
            list_indents.pop()
        offset = list_indents[-1] if list_indents else 0
        content = expanded[offset:]

        if offset < fence_indent:
            fence = ""
        if fence:
            if re.fullmatch(r" {0,3}" + re.escape(fence[0]) + "{" + str(len(fence)) + r",}\s*", content):
                fence = ""
        else:
            item = re.match(r"^ {0,3}(?:[-+*]|[0-9]{1,9}[.)])(?= |$)( *)", content)
            if item:
                padding = len(item[1])
                offset += item.start(1) + (padding if 1 <= padding <= 4 else 1)
                list_indents.append(offset)
                content = expanded[offset:]

            marker = re.match(r"^ {0,3}(`{3,}|~{3,})", content)
            if marker:
                fence, fence_indent = marker[1], offset
            elif not content.startswith("    "):
                lines.append(line)
                continue
        lines.append(re.sub(r"[^\n]", " ", line))
    return "".join(lines)


class _Tags(HTMLParser):
    def __init__(self):
        super().__init__(convert_charrefs=True)
        self.anchors = set()
        self.links = []

    def handle_starttag(self, tag, attrs):
        attrs = dict(attrs)
        if tag == "a" and attrs.get("id"):
            self.anchors.add(attrs["id"])
        for attr in ("href", "src"):
            if attrs.get(attr):
                self.links.append((self.getpos()[0], attrs[attr]))


def _anchors(text: str) -> set[str]:
    tags = _Tags()
    tags.feed(text)
    slugs = set()
    lines = text.splitlines()
    for index, line in enumerate(lines):
        heading = re.match(r"^ {0,3}#{1,6}\s+(.+?)(?:\s+#+\s*)?$", line)
        if heading:
            title = heading[1]
        elif index + 1 < len(lines) and line.strip() and re.fullmatch(r" {0,3}(?:=+|-+)\s*", lines[index + 1]):
            title = line.strip()
        else:
            continue
        title = LINK.sub(r"\1", title)
        title = re.sub(r"<[^>]*>", "", title)
        title = re.sub(r"(?<!\w)(_+)(.+?)\1(?!\w)", r"\2", title)
        title = html.unescape(title).lower()
        slug = "".join(
            char for char in title
            if char in "-_" or unicodedata.category(char)[0] not in "PSC"
        ).replace(" ", "-")
        anchor = slug
        counter = 0
        while anchor in slugs:
            counter += 1
            anchor = f"{slug}-{counter}"
        slugs.add(anchor)
    return slugs | tags.anchors


def _links(text: str) -> list[tuple[int, str]]:
    paragraphs = re.split(r"(\n[^\S\n]*\n)", text)
    text = "".join(
        re.sub(r"(?<!`)(`+)(?!`)[\s\S]*?(?<!`)\1(?!`)", _blank, paragraph)
        for paragraph in paragraphs
    )
    tags = _Tags()
    tags.feed(text)
    links = tags.links
    definitions = {" ".join(match[1].casefold().split()): match[2] or match[3] for match in DEFINITION.finditer(text)}
    text = DEFINITION.sub(_blank, text)
    for match in LINK.finditer(text):
        links.append((text.count("\n", 0, match.start()) + 1, match[2] or match[3]))
        for image in LINK.finditer(text, match.start(1), match.end(1)):
            if text[image.start() - 1] == "!":
                links.append((text.count("\n", 0, image.start()) + 1, image[2] or image[3]))
    text = LINK.sub(_blank, text)
    for match in REFERENCE.finditer(text):
        label = " ".join((match[2] or match[1]).casefold().split())
        if label in definitions:
            links.append((text.count("\n", 0, match.start()) + 1, definitions[label]))
    return links


def _broken_links(root: Path, exported: set[str]) -> list[str]:
    directories = {str(parent) for name in exported for parent in PurePosixPath(name).parents}
    sources = sorted(name for name in exported if name.endswith(".md"))
    anchors = {}
    errors = []
    for source in sources:
        if source.startswith("docs/release-notes/entwuerfe/"):
            continue
        text = _prose((root / source).read_text(encoding="utf-8"))
        for line, link in _links(text):
            url = urlsplit(html.unescape(re.sub(r"\\([!\"#$%&'()*+,\-./:;<=>?@\[\]^_`{|}~])", r"\1", link)))
            if url.scheme or url.netloc:
                continue
            target = posixpath.normpath(posixpath.join(posixpath.dirname(source), unquote(url.path))) if url.path else source
            if target not in exported and target not in directories:
                errors.append(f"{source}:{line}: {link}: Ziel fehlt im öffentlichen Export")
                continue
            fragment = unquote(url.fragment)
            if not fragment:
                continue
            if target in exported and target.endswith(".md"):
                if target not in anchors:
                    anchors[target] = _anchors(_prose((root / target).read_text(encoding="utf-8")))
                if fragment in anchors[target]:
                    continue
            elif target in exported and re.fullmatch(r"L[1-9][0-9]*(?:-L[1-9][0-9]*)?", fragment):
                continue
            errors.append(f"{source}:{line}: {link}: Anker fehlt")
    return errors


@requires_git
def test_published_docs_links():
    if not (ROOT / ".git").exists():
        pytest.skip("Kein Git-Checkout")
    errors = _broken_links(ROOT, _exported_paths(ROOT))
    assert not errors, "\n".join(errors)


def test_github_anchors():
    text = _prose('''# I.1 Neue Version finden und einspielen
## Erweiterung umbenennen: `legacy_ids`
## **Größe** &amp; _Rechte_: [Details](guide.md)
## Gleich
## Gleich
## Gleich-1
Titel
=====
<a id="stand-von-vor-06"></a>
<!-- <a id="kommentar"></a> -->
~~~md
# Unsichtbar
<a id="code"></a>
~~~
''')
    assert _anchors(text) == {
        "i1-neue-version-finden-und-einspielen", "erweiterung-umbenennen-legacy_ids",
        "größe--rechte-details", "gleich", "gleich-1", "gleich-1-1", "titel", "stand-von-vor-06",
    }


def test_link_formats_and_code():
    text = _prose('''[Abschnitt](guide.md#teil) ![Bild](bild.png)
[Titel](<mit leerzeichen.md> "Titel") [Klammer](datei(alt).md)
[Voll][Ziel] [Kurz][] [Ziel]
[Ziel]: guide.md#teil
[Kurz]: andere.md
<a href="html.md#teil">HTML</a> <img src="bild.svg">
`[Beispiel](inline.md)`
````md
[Beispiel](code.md)
```
[Beispiel](weiter-code.md)
````
    [Beispiel](eingerueckt.md)
<!-- [Beispiel](kommentar.md) -->
''')
    assert sorted(_links(text)) == sorted([
        (1, "guide.md#teil"), (1, "bild.png"), (2, "mit leerzeichen.md"), (2, "datei(alt).md"),
        (3, "guide.md#teil"), (3, "andere.md"), (3, "guide.md#teil"),
        (6, "html.md#teil"), (6, "bild.svg"),
    ])


def test_missing_image_inside_link(tmp_path):
    (tmp_path / "README.md").write_text(
        "[![Vorschau](fehlt.png)](README.md)\n", encoding="utf-8",
    )
    assert _broken_links(tmp_path, {"README.md"}) == [
        "README.md:1: fehlt.png: Ziel fehlt im öffentlichen Export",
    ]


def test_unclosed_backtick_does_not_hide_links_in_other_paragraphs():
    text = "Offener ` Backtick\n   \n[Anleitung](guide.md) und `Code\nmit [Beispiel](code.md)`\n"
    assert _links(_prose(text)) == [(3, "guide.md")]


@pytest.mark.parametrize("source", [
    ".github/PULL_REQUEST_TEMPLATE.md", "backend/README.md",
    "frontend/README.md", "scripts/README.md",
])
def test_missing_links_in_other_published_markdown(tmp_path, source):
    path = tmp_path / source
    path.parent.mkdir()
    path.write_text("[Fehlt](fehlt.md)\n", encoding="utf-8")
    assert _broken_links(tmp_path, {source}) == [
        f"{source}:1: fehlt.md: Ziel fehlt im öffentlichen Export",
    ]


def test_source_code_line_anchors(tmp_path):
    (tmp_path / "README.md").write_text(
        "[Zeile](script.py#L1)\n"
        "[Bereich](script.py#L1-L2)\n"
        "[Falscher Anker](script.py#fehlt)\n"
        "[Datei fehlt](fehlt.py#L1)\n",
        encoding="utf-8",
    )
    (tmp_path / "script.py").write_text("# Anfang\n# Ende\n", encoding="utf-8")
    assert _broken_links(tmp_path, {"README.md", "script.py"}) == [
        "README.md:3: script.py#fehlt: Anker fehlt",
        "README.md:4: fehlt.py#L1: Ziel fehlt im öffentlichen Export",
    ]


@requires_git
def test_export_respects_git_trust_without_global_attributes(tmp_path, monkeypatch):
    root = tmp_path / "repo"
    root.mkdir()
    (root / "README.md").write_text("# Anleitung\n", encoding="utf-8")
    _git(root, "init")
    _git(root, "add", "README.md")
    attributes = tmp_path / "attributes"
    attributes.write_text("README.md export-ignore\n", encoding="utf-8")
    config = tmp_path / "gitconfig"
    config.write_text(
        f'[safe]\n\tdirectory = "{root.as_posix()}"\n'
        f'[core]\n\tattributesFile = "{attributes.as_posix()}"\n',
        encoding="utf-8",
    )
    monkeypatch.delenv("GIT_CONFIG_COUNT", raising=False)
    monkeypatch.setenv("GIT_CONFIG_GLOBAL", str(config))
    monkeypatch.setenv("GIT_TEST_ASSUME_DIFFERENT_OWNER", "1")
    assert _git(root, "config", "--global", "--get", "safe.directory").strip() == root.as_posix()
    assert _exported_paths(root) == {"README.md"}


def test_missing_links_in_nested_lists(tmp_path):
    (tmp_path / "README.md").write_text('''- Erster Punkt
  - Zweiter Punkt
    [Fortsetzung](fehlt.md)

    [Neuer Absatz](absatz.md)

        [Eingerückter Code](listen-code.md)

    ```md
    [Code im Zaun](zaun.md)
    ```

    1. Dritter Punkt
       [Weiterer Verweis](nummeriert.md)

Außerhalb der Liste.

    [Eingerückter Code](code.md)
''', encoding="utf-8")
    assert _broken_links(tmp_path, {"README.md"}) == [
        "README.md:3: fehlt.md: Ziel fehlt im öffentlichen Export",
        "README.md:5: absatz.md: Ziel fehlt im öffentlichen Export",
        "README.md:14: nummeriert.md: Ziel fehlt im öffentlichen Export",
    ]


@requires_git
def test_missing_targets_anchors_and_export_rules(tmp_path):
    files = {
        ".gitattributes": "private export-ignore\ndocs/intern*.md export-ignore\ndocs/intern-public.md -export-ignore\n",
        "README.md": '''[Gut](docs/guide.md#gr%C3%B6%C3%9Fe)
[Alt](docs/guide.md#stand-von-vor-06)
[Datei fehlt](fehlt.md)
[Anker fehlt](docs/guide.md#fehlt)
[Privat](private/datei.md)
[Intern](docs/intern.md)
[Öffentlich](docs/intern-public.md)
[Ordner](docs/)
[Web](https://example.org/fehlt#fehlt)
[Mail](mailto:info@example.org)
''',
        "docs/guide.md": '# Größe\n<a id="stand-von-vor-06"></a>\n',
        "docs/intern.md": "[Fehlt](fehlt.md)\n",
        "docs/intern-public.md": "# Öffentlich\n",
        "private/datei.md": "# Privat\n",
        "docs/release-notes/entwuerfe/neu.md": "[Fehlt](fehlt.md)\n",
        "extensions/beispiel/README.md": "[Fehlt](fehlt.md)\n",
        "sdk/README.md": "[Fehlt](fehlt.md)\n",
        "deploy/README.md": "[Fehlt](fehlt.md)\n",
        "sonstiges/README.md": "[Fehlt](fehlt.md)\n",
    }
    for name, text in files.items():
        path = tmp_path / name
        path.parent.mkdir(parents=True, exist_ok=True)
        path.write_text(text, encoding="utf-8")
    _git(tmp_path, "init")
    _git(tmp_path, "add", ".")
    exported = _exported_paths(tmp_path)
    assert "docs/intern.md" not in exported and "private/datei.md" not in exported
    assert "docs/intern-public.md" in exported
    assert _broken_links(tmp_path, exported) == [
        "README.md:3: fehlt.md: Ziel fehlt im öffentlichen Export",
        "README.md:4: docs/guide.md#fehlt: Anker fehlt",
        "README.md:5: private/datei.md: Ziel fehlt im öffentlichen Export",
        "README.md:6: docs/intern.md: Ziel fehlt im öffentlichen Export",
        "deploy/README.md:1: fehlt.md: Ziel fehlt im öffentlichen Export",
        "extensions/beispiel/README.md:1: fehlt.md: Ziel fehlt im öffentlichen Export",
        "sdk/README.md:1: fehlt.md: Ziel fehlt im öffentlichen Export",
        "sonstiges/README.md:1: fehlt.md: Ziel fehlt im öffentlichen Export",
    ]
