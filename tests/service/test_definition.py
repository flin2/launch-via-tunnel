# SPDX-License-Identifier: GPL-3.0-or-later

import os
import plistlib
import subprocess
from dataclasses import replace
from pathlib import Path

import pytest

from launchviatunnel import __version__
from launchviatunnel.config import load_config
from launchviatunnel.names import bundle_identifier, exit_label
from launchviatunnel.paths import resolve_paths
from launchviatunnel.service.definition import compare_definition, render_definition
from launchviatunnel.service.marks import (
    command_marker,
    is_marked_bundle,
    is_marked_command,
    is_marked_launch_agent,
)

EXAMPLE = Path(__file__).resolve().parents[2] / "examples" / "config.toml"
GOLDEN = Path(__file__).with_name("home.plist")
LVT = "/example/bin/lvt"
CHECK = "/example/bin/check-route"


def test_example_definition_matches_golden(monkeypatch):
    monkeypatch.delenv("LAUNCHVIATUNNEL_TEST")
    monkeypatch.setenv("HOME", "/example/home")
    monkeypatch.setenv("LAUNCHVIATUNNEL_LIMIT_CHECK", "0.5")
    paths = resolve_paths()
    config = load_config(EXAMPLE).exits["home"]
    arguments = {"lvt": LVT, "check_executable": CHECK, "version": "1.2.3"}

    assert render_definition(paths, "home", config, **arguments) == GOLDEN.read_bytes()
    assert render_definition(paths, "home", config, **arguments) == GOLDEN.read_bytes()
    assert paths.launch_agent("home") == Path(
        "/example/home/Library/LaunchAgents/launchviatunnel.exit.home.plist"
    )


def test_test_definition_passes_only_required_environment(standins, monkeypatch):
    for name in tuple(os.environ):
        if name.startswith("LAUNCHVIATUNNEL_LIMIT_"):
            monkeypatch.delenv(name)
    monkeypatch.setenv("LAUNCHVIATUNNEL_LIMIT_CHECK", "0.5")
    monkeypatch.setenv("LAUNCHVIATUNNEL_LIMIT_READY_WAIT", "2")
    config = load_config(EXAMPLE).exits["office"]
    paths = resolve_paths()

    rendered = render_definition(paths, "office", config, lvt=LVT)
    data = plistlib.loads(rendered)

    assert data["Label"] == "launchviatunnel-test.exit.office"
    assert data["EnvironmentVariables"] == {
        "LAUNCHVIATUNNEL_APPLIED_VERSION": __version__,
        "LAUNCHVIATUNNEL_APPLIED_DIGEST": config.digest,
        "LAUNCHVIATUNNEL_TEST": "1",
        "LAUNCHVIATUNNEL_TEST_BASE": standins.variables["LAUNCHVIATUNNEL_TEST_BASE"],
        "HOME": str(standins.home),
        "PATH": standins.variables["PATH"],
        "LAUNCHVIATUNNEL_LIMIT_CHECK": "0.5",
        "LAUNCHVIATUNNEL_LIMIT_READY_WAIT": "2",
    }
    assert not paths.launch_agents_dir.exists()
    assert not paths.log_dir.exists()


def test_test_definition_preserves_an_implicit_base(standins, monkeypatch):
    # launchd does not inherit TMPDIR, so forward the effective base explicitly.
    monkeypatch.delenv("LAUNCHVIATUNNEL_TEST_BASE")
    monkeypatch.setattr("tempfile.tempdir", str(standins.root))
    config = load_config(EXAMPLE).exits["office"]
    rendered = render_definition(resolve_paths(), "office", config, lvt=LVT)
    assert plistlib.loads(rendered)["EnvironmentVariables"][
        "LAUNCHVIATUNNEL_TEST_BASE"
    ] == str(standins.root)


@pytest.fixture
def installed_definition():
    paths = resolve_paths()
    config = load_config(EXAMPLE).exits["home"]
    path = paths.launch_agent("home")
    path.parent.mkdir(parents=True)

    def render(exit_config=config, **overrides):
        arguments = {"lvt": LVT, "check_executable": CHECK, **overrides}
        return render_definition(paths, "home", exit_config, **arguments)

    path.write_bytes(render())
    return path, config, render


def test_comparison_uses_plist_contents(installed_definition):
    path, _, render = installed_definition
    expected = render()
    parsed = plistlib.loads(expected)
    path.write_bytes(plistlib.dumps(parsed, fmt=plistlib.FMT_BINARY))
    result = compare_definition(path, expected)
    assert result.status == "equal"
    assert result.changed_keys == ()


@pytest.mark.parametrize(
    ("change", "key"),
    [
        ("version", "EnvironmentVariables"),
        ("digest", "EnvironmentVariables"),
        ("check", "EnvironmentVariables"),
        ("lvt", "ProgramArguments"),
    ],
)
def test_comparison_reports_the_key_that_changed(installed_definition, change, key):
    path, config, render = installed_definition
    expected = {
        "version": lambda: render(version="2.0.0"),
        "digest": lambda: render(replace(config, hosts=("other-server",))),
        "check": lambda: render(check_executable="/elsewhere/check-route"),
        "lvt": lambda: render(lvt="/elsewhere/lvt"),
    }[change]()
    result = compare_definition(path, expected)
    assert result.status == "different"
    assert result.changed_keys == (key,)


def test_comparison_reports_added_removed_and_type_changed_keys(installed_definition):
    path, _, render = installed_definition
    expected = render()
    data = plistlib.loads(expected)
    data["KeepAlive"] = 1
    data["WorkingDirectory"] = "/example/home"
    del data["StandardErrorPath"]
    path.write_bytes(plistlib.dumps(data))

    result = compare_definition(path, expected)
    assert result.status == "different"
    assert result.changed_keys == ("KeepAlive", "StandardErrorPath", "WorkingDirectory")


def test_comparison_refuses_unmarked_definitions(installed_definition):
    path, _, render = installed_definition
    for data in (
        {"Label": "unrelated.exit.home"},
        {"Label": exit_label("office")},
        {"Label": True},
        [exit_label("home")],
    ):
        path.write_bytes(plistlib.dumps(data))
        assert compare_definition(path, render()).status == "not-ours"
    for malformed in (
        b"<?xml version='1.0'?><plist><dict>",
        b"<?xml version='1.0' encoding='unknown'?><plist><dict/></plist>",
        b"<?xml version='1.0'?><plist><dict><key>Other</key><date>bad</date></dict></plist>",
    ):
        path.write_bytes(malformed)
        assert compare_definition(path, render()).status == "not-ours"


def test_agent_recognizes_only_a_matching_test_label(tmp_path):
    path = tmp_path / "launchviatunnel-test.exit.home.plist"
    marked = plistlib.dumps({"Label": "launchviatunnel-test.exit.home"})
    path.write_bytes(marked)
    assert is_marked_launch_agent(path)
    (tmp_path / "wrong.plist").write_bytes(marked)
    assert not is_marked_launch_agent(tmp_path / "wrong.plist")
    other = tmp_path / "launchviatunnel.exit.home.plist"
    other.write_bytes(plistlib.dumps({"Label": "launchviatunnel.exit.home"}))
    assert not is_marked_launch_agent(other)


def test_bundle_recognizes_only_a_test_identifier(standins):
    path = resolve_paths().launcher_app("Example Editor")
    info = path / "Contents" / "Info.plist"
    info.parent.mkdir(parents=True)
    info.write_bytes(
        plistlib.dumps({"CFBundleIdentifier": bundle_identifier("editor")})
    )
    assert is_marked_bundle(path)
    info.write_bytes(
        plistlib.dumps({"CFBundleIdentifier": "launchviatunnel.launcher.editor"})
    )
    assert not is_marked_bundle(path)
    info.write_bytes(b"invalid plist")
    assert not is_marked_bundle(path)


def test_command_recognizes_the_exact_second_line(standins):
    path = resolve_paths().launcher_command("editor")
    path.parent.mkdir(parents=True)
    marker = "# launchviatunnel: generated by lvt apply for app editor; do not edit"
    assert command_marker("editor") == marker
    path.write_text(
        f'#!/bin/sh\n{marker}\nexec "{LVT}" run editor "$@"\n', encoding="utf-8"
    )
    assert is_marked_command(path)
    for contents in (
        f"#!/bin/sh\n\n{marker}\n",
        f"#!/bin/sh\n{marker} extra\n",
        f"#!/bin/sh\n{marker.replace('app editor', 'app invalid name')}\n",
    ):
        path.write_text(contents, encoding="utf-8")
        assert not is_marked_command(path)


def test_unreadable_items_are_unmarked(standins, monkeypatch):
    paths = resolve_paths()
    agent = paths.launch_agent("home")
    app = paths.launcher_app("Example Editor")
    info = app / "Contents" / "Info.plist"
    command = paths.launcher_command("editor")
    items = {
        agent: plistlib.dumps({"Label": exit_label("home")}),
        info: plistlib.dumps({"CFBundleIdentifier": bundle_identifier("editor")}),
        command: f"#!/bin/sh\n{command_marker('editor')}\n".encode(),
    }
    for path, contents in items.items():
        path.parent.mkdir(parents=True, exist_ok=True)
        path.write_bytes(contents)
    original_open = Path.open

    def inaccessible(path, *args, **kwargs):
        if path in items:
            raise PermissionError(path)
        return original_open(path, *args, **kwargs)

    monkeypatch.setattr(Path, "open", inaccessible)
    assert not is_marked_launch_agent(agent)
    assert not is_marked_bundle(app)
    assert not is_marked_command(command)


@pytest.mark.macos
def test_rendered_definition_passes_plutil(installed_definition):
    path, _, _ = installed_definition
    subprocess.run(["/usr/bin/plutil", "-lint", os.fspath(path)], check=True)
