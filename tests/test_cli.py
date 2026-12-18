# SPDX-License-Identifier: GPL-3.0-or-later

import json
from dataclasses import replace

import pytest

from launchviatunnel import __version__
from launchviatunnel.cli import COMMANDS, main
from launchviatunnel.errors import Problem, UsageError
from launchviatunnel.output import Report

INVOCATIONS = {
    ("config", "check"): (),
    ("config", "show"): (),
    ("config", "path"): (),
    ("apply",): ("--dry-run",),
    ("remove",): (),
    ("proxy", "start"): ("office",),
    ("proxy", "stop"): (),
    ("proxy", "restart"): (),
    ("proxy", "status"): (),
    ("proxy", "check"): ("office",),
    ("run",): ("editor",),
    ("open",): ("editor",),
    ("launch-app",): ("editor",),
    ("launch-gateway",): ("editor",),
    ("exec",): ("--", "editor"),
    ("env",): ("--exit", "office"),
    ("status",): (),
    ("doctor",): (),
    ("serve",): ("office",),
    ("watch-update",): ("editor", "10"),
}
HELP_PATHS = ((), ("config",), ("proxy",), *INVOCATIONS)
JSON_PATHS = (
    ("config", "check"),
    ("proxy", "status"),
    ("proxy", "check"),
    ("status",),
    ("doctor",),
)


@pytest.fixture(autouse=True)
def cli_home(tmp_path, monkeypatch):
    base = tmp_path / "base"
    home = base / "home"
    home.mkdir(parents=True)
    monkeypatch.setenv("HOME", str(home))
    monkeypatch.setenv("LAUNCHVIATUNNEL_TEST_BASE", str(base))
    monkeypatch.setenv("LAUNCHVIATUNNEL_TEST", "1")
    return home


def test_command_table():
    assert set(COMMANDS) == set(HELP_PATHS) - {()}
    assert {path for path, command in COMMANDS.items() if command.json} == set(
        JSON_PATHS
    )


@pytest.mark.parametrize("path", HELP_PATHS)
def test_help(path, capsys):
    assert main([*path, "--help"]) == 0
    out, err = capsys.readouterr()
    assert "usage: " + " ".join(("lvt", *path)) in out
    assert "--help" in out
    assert ("--json" in out) == (path in JSON_PATHS)
    assert ("--version" in out) == (not path)
    assert not err


def test_hidden_commands_absent_from_top_level_help(capsys):
    assert main(["--help"]) == 0
    out = capsys.readouterr().out
    assert "serve" not in out
    assert "watch-update" not in out
    assert "launch-app" not in out
    assert "launch-gateway" not in out


@pytest.mark.parametrize("path", INVOCATIONS)
def test_unbuilt_command(path, monkeypatch, capsys):
    monkeypatch.setitem(COMMANDS, path, replace(COMMANDS[path], handler=None))
    assert main([*path, *INVOCATIONS[path]]) == 1
    out, err = capsys.readouterr()
    assert not out
    assert "not implemented" in err


@pytest.mark.parametrize(
    "argv",
    [
        ["bogus"],
        ["config", "bogus"],
        ["proxy", "bogus"],
        ["apply", "--unknown"],
        ["apply", "--dry"],
        ["config", "show", "--json"],
        ["proxy", "start", "--json"],
        ["run", "--json", "editor"],
        ["exec", "--json", "--", "editor"],
        ["exec", "editor"],
        ["exec", "--"],
        ["exec", "--exit", "--", "editor"],
        ["run"],
        ["--", "config"],
        ["config", "--", "path"],
        ["status", "--", "--json"],
    ],
)
def test_usage_errors(argv, capsys):
    assert main(argv) == 2
    out, err = capsys.readouterr()
    assert not out
    assert "usage:" in err
    assert "error:" in err


def read_envelope(out, path, *, ok, data=None):
    report = json.loads(out)
    assert report == {
        "launchviatunnel": __version__,
        "command": " ".join(path),
        "ok": ok,
        "data": {} if data is None else data,
        "problems": report["problems"],
    }
    return report["problems"]


@pytest.mark.parametrize("path", JSON_PATHS)
def test_unbuilt_json_command(path, monkeypatch, capsys):
    monkeypatch.setitem(COMMANDS, path, replace(COMMANDS[path], handler=None))
    assert main([*path, *INVOCATIONS[path], "--json"]) == 1
    out, err = capsys.readouterr()
    problems = read_envelope(out, path, ok=False)
    assert len(problems) == 1
    assert set(problems[0]) == {"code", "message", "fix"}
    assert problems[0]["code"] == "not-implemented"
    assert "not implemented" in err


@pytest.mark.parametrize("path", JSON_PATHS)
def test_json_usage_error(path, capsys):
    assert main([*path, "--unknown", "--json"]) == 2
    out, err = capsys.readouterr()
    problems = read_envelope(out, path, ok=False)
    assert len(problems) == 1
    assert problems[0]["code"] == "usage"
    assert "usage:" in err
    assert "unrecognized arguments: --unknown" in err


def test_json_help(capsys):
    assert main(["status", "--help", "--json"]) == 0
    out, err = capsys.readouterr()
    assert read_envelope(out, ("status",), ok=True) == []
    assert "usage: lvt status" in err


@pytest.mark.parametrize(
    "command", ["run", "open", "launch-app", "launch-gateway", "exec"]
)
def test_forwarded_arguments(command, cli_home, monkeypatch, capsys):
    if command == "exec":
        prefix = ["--exit", "office", "--"]
        expected = {"exit": "office", "command": "editor"}
    else:
        prefix = []
        expected = {"app": "editor"}

    forwarded = ["--flag", "-x", "--json", "--help", "--", "", "two words", "--version"]
    expected["args"] = forwarded

    def handler(parsed, paths):
        assert vars(parsed) == expected
        assert paths.home == cli_home
        return Report()

    path = (command,)
    monkeypatch.setitem(COMMANDS, path, replace(COMMANDS[path], handler=handler))
    assert main([command, *prefix, "editor", *forwarded]) == 0
    assert capsys.readouterr() == ("", "")


def test_exec_preserves_a_flag_as_the_command(monkeypatch):
    def handler(parsed, paths):
        assert parsed.command == "--help"
        assert parsed.args == ["--", "--json"]
        return Report()

    path = ("exec",)
    monkeypatch.setitem(COMMANDS, path, replace(COMMANDS[path], handler=handler))
    assert main(["exec", "--", "--help", "--", "--json"]) == 0


@pytest.mark.parametrize("path", [*INVOCATIONS, (), ("config",), ("proxy",)])
def test_refuses_every_command_outside_test_base(path, tmp_path, monkeypatch, capsys):
    outside = tmp_path / "outside"
    outside.mkdir()
    monkeypatch.setenv("HOME", str(outside))

    argv = [*path, *INVOCATIONS.get(path, ("--help",))]
    assert main(argv) == 86
    out, err = capsys.readouterr()
    assert not out
    assert str(outside) in err
    assert list(outside.iterdir()) == []


def test_reports_the_test_guard_in_json(cli_home, tmp_path, capsys):
    outside = tmp_path / "outside"
    outside.mkdir()
    (cli_home / "Applications").symlink_to(outside, target_is_directory=True)
    assert main(["doctor", "--json"]) == 86
    out, err = capsys.readouterr()
    assert read_envelope(out, ("doctor",), ok=False) == []
    assert str(cli_home / "Applications") in err
    assert list(outside.iterdir()) == []


def test_report_handler(capsys, monkeypatch):
    def handler(parsed, paths):
        assert parsed.json
        return Report(
            data={"exits": []},
            problems=(Problem("status-example", "A diagnostic.", "Check the exit."),),
            message="Observed.",
            stdout="Plain data.\n",
        )

    path = ("status",)
    monkeypatch.setitem(COMMANDS, path, replace(COMMANDS[path], handler=handler))
    assert main(["status", "--json"]) == 0
    out, err = capsys.readouterr()
    assert read_envelope(out, path, ok=True, data={"exits": []}) == [
        {"code": "status-example", "message": "A diagnostic.", "fix": "Check the exit."}
    ]
    assert "Observed." in err
    assert "A diagnostic." in err
    assert "Check the exit." in err


def test_report_plain_data(capsys, monkeypatch):
    def handler(parsed, paths):
        return Report(stdout=f"{paths.config}\n", message="Configuration path.")

    path = ("config", "path")
    monkeypatch.setitem(COMMANDS, path, replace(COMMANDS[path], handler=handler))
    assert main(["config", "path"]) == 0
    out, err = capsys.readouterr()
    assert out.endswith("/.config/launchviatunnel/config.toml\n")
    assert err == "Configuration path.\n"


def test_configuration_failure_can_report_multiple_problems(capsys, monkeypatch):
    def handler(parsed, paths):
        raise UsageError(
            Problem("config-invalid", "Problem one.", "Fix one."),
            Problem("config-invalid", "Problem two.", "Fix two."),
        )

    path = ("config", "check")
    monkeypatch.setitem(COMMANDS, path, replace(COMMANDS[path], handler=handler))
    assert main([*path, "--json"]) == 2
    out, err = capsys.readouterr()
    assert [problem["message"] for problem in read_envelope(out, path, ok=False)] == [
        "Problem one.",
        "Problem two.",
    ]
    assert "Problem one." in err
    assert "Problem two." in err
