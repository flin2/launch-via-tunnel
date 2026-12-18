# SPDX-License-Identifier: GPL-3.0-or-later

import json
import re
import shlex
import tomllib
from dataclasses import replace
from pathlib import Path
from urllib.parse import unquote, urlsplit

import pytest

from launchviatunnel.cli import COMMANDS, main
from launchviatunnel.output import Report
from launchviatunnel.paths import resolve_paths

ROOT = Path(__file__).resolve().parents[1]
GUIDES = sorted((ROOT / "docs").glob("*.md"))
PUBLIC_PAGES = [ROOT / "README.md", ROOT / "SECURITY.md", *GUIDES]
LIVE_CHECKLIST = ROOT / "_private" / "LIVE_CHECKS.md"

FENCE = re.compile(r"^```[^`\n]*\n(.*?)^```[ \t]*$", re.MULTILINE | re.DOTALL)
FIELD_ROW = re.compile(r"^\| `([^`\n]+)` \| [^|\n]+ \| ([^|\n]+) \|", re.MULTILINE)
LINK = re.compile(r"\[[^\]\n]*\]\(\s*(?:<([^>\n]+)>|([^\s)]+))(?:\s+[^)\n]+)?\s*\)")
LINK_DEFINITION = re.compile(
    r"^ {0,3}\[[^\]\n]+\]:[ \t]*(?:<([^>\n]+)>|(\S+))", re.MULTILINE
)
HEADING = re.compile(r"^ {0,3}#{1,6}[ \t]+([^\n]+)", re.MULTILINE)


def _check_commands(page, monkeypatch, capsys):
    def report(_args, _paths):
        return Report()

    # Keep the real CLI parser and prevent the examples from performing actions.
    for path, command in COMMANDS.items():
        if command.handler is not None:
            monkeypatch.setitem(COMMANDS, path, replace(command, handler=report))

    markdown = page.read_text(encoding="utf-8")
    help_paths = set()
    for fence in FENCE.finditer(markdown):
        first_line = markdown.count("\n", 0, fence.start(1)) + 1
        for lineno, line in enumerate(fence[1].splitlines(), first_line):
            if not re.match(r"^\s*lvt(?:\s|$)", line):
                continue
            _, *args = shlex.split(line, comments=True)
            path = max(
                (path for path in COMMANDS if list(path) == args[: len(path)]),
                key=len,
                default=(),
            )
            result = main(args)
            out, err = capsys.readouterr()
            assert result == 0, f"{page.name}:{lineno}: {line}\n{out}{err}"
            help_paths.add(path)
    for path in sorted(help_paths):
        assert main([*path, "--help"]) == 0, (page.name, path)
        assert capsys.readouterr().out.startswith(
            "usage: " + " ".join(("lvt", *path)) + " "
        ), (page.name, path)
    return help_paths


@pytest.mark.parametrize("page", PUBLIC_PAGES, ids=lambda page: page.name)
def test_document_commands(page, monkeypatch, capsys):
    _check_commands(page, monkeypatch, capsys)


def test_live_checklist_commands(monkeypatch, capsys):
    if not LIVE_CHECKLIST.is_file():
        pytest.skip("the private live checklist is absent")
    assert _check_commands(LIVE_CHECKLIST, monkeypatch, capsys)


def test_configuration_keys_and_defaults(capsys):
    configuration = ROOT / "docs" / "configuration.md"
    rows = FIELD_ROW.findall(configuration.read_text(encoding="utf-8"))
    documented = {}
    for key, default in rows:
        assert key not in documented, f"duplicate configuration key: {key}"
        default = default.strip()
        if default == "none":
            documented[key] = None
        elif default.startswith("`") and default.endswith("`"):
            documented[key] = tomllib.loads(f"value = {default[1:-1]}")["value"]
        else:
            documented[key] = default

    config_path = resolve_paths().config
    config_path.parent.mkdir(parents=True)
    config_path.write_text("[exit.home]\n", encoding="utf-8")
    assert main(["config", "check"]) == 2
    assert "exit.home.hosts: required key is missing" in capsys.readouterr().err

    config_path.write_text(
        '[exit.home]\nhosts = ["server"]\n'
        '[app.editor]\nbundle = ["/Applications/Example Editor.app"]\n'
        '[app.assistant]\nprogram = ["assistant"]\n',
        encoding="utf-8",
    )
    assert main(["config", "show"]) == 0
    effective = json.loads(capsys.readouterr().out)
    exit_defaults = effective["exit"]["home"]
    del exit_defaults["digest"]
    exit_defaults["hosts"] = "required"

    app_defaults = effective["app"]["editor"]
    assert app_defaults["exit"] == effective["app"]["assistant"]["exit"] == "home"
    app_defaults["exit"] = "the only exit"
    app_defaults["bundle"] = effective["app"]["assistant"]["bundle"]

    expected = {
        **{f"exit.NAME.{key}": value for key, value in exit_defaults.items()},
        **{f"app.NAME.{key}": value for key, value in app_defaults.items()},
        **{f"check.{key}": value for key, value in effective["check"].items()},
    }
    assert documented == expected
    for key, value in expected.items():
        assert type(documented[key]) is type(value), key


@pytest.mark.parametrize(
    "example", sorted((ROOT / "examples").glob("*.toml")), ids=lambda path: path.name
)
def test_example_configuration(example, capsys):
    config_path = resolve_paths().config
    config_path.parent.mkdir(parents=True)
    config_path.write_bytes(example.read_bytes())
    result = main(["config", "check"])
    assert result == 0, capsys.readouterr().err


@pytest.mark.parametrize("page", PUBLIC_PAGES, ids=lambda page: page.name)
def test_relative_links(page):
    markdown = FENCE.sub("", page.read_text(encoding="utf-8"))
    links = LINK.findall(markdown) + LINK_DEFINITION.findall(markdown)
    for wrapped, plain in links:
        reference = urlsplit(wrapped or plain)
        if reference.scheme or reference.netloc:
            continue
        target = page.parent / unquote(reference.path) if reference.path else page
        assert target.exists(), (page.name, wrapped or plain)
        if reference.fragment and target.suffix == ".md":
            target_markdown = FENCE.sub("", target.read_text(encoding="utf-8"))
            slugs = {
                re.sub(r"[^\w\- ]", "", heading.lower()).strip().replace(" ", "-")
                for heading in HEADING.findall(target_markdown)
            }
            assert unquote(reference.fragment) in slugs, (page.name, wrapped or plain)
