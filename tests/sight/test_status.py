# SPDX-License-Identifier: GPL-3.0-or-later

import json
import os
import subprocess
import sys
import venv
from dataclasses import replace
from pathlib import Path

import pytest

from launchviatunnel import __version__
from launchviatunnel.config import load_config
from launchviatunnel.names import exit_label
from launchviatunnel.paths import resolve_paths
from launchviatunnel.proxy.state import write_state
from launchviatunnel.service.definition import render_definition

_LVT = Path(sys.executable).with_name("lvt")
_EXITS = """\
[exit.home]
hosts = ["first", "second"]
[exit.office]
hosts = ["office"]
socks_port = 17883
http_port = 17882
[exit.remote]
hosts = ["remote"]
socks_port = 17885
http_port = 17884
"""
_TIME = "2026-12-12T15:00:00Z"


def _configure(source):
    paths = resolve_paths()
    paths.config_dir.mkdir(parents=True, exist_ok=True)
    paths.config.write_text(source)
    return paths, load_config(paths.config)


def _invoke(*args, env=None):
    return subprocess.run(
        [_LVT, *args],
        capture_output=True,
        text=True,
        timeout=15,
        check=False,
        env=env,
    )


def _report(*args, code=0, env=None):
    result = _invoke(*args, "--json", env=env)
    assert result.returncode == code, result.stderr
    report = json.loads(result.stdout)
    assert report == {
        "launchviatunnel": __version__,
        "command": " ".join(args[:2] if args[0] == "proxy" else args[:1]),
        "ok": code == 0,
        "data": report["data"],
        "problems": report["problems"],
    }
    if code == 0:
        assert report["problems"] == []
        assert result.stderr == ""
    return report


def _install(paths, config, *names):
    paths.launch_agents_dir.mkdir(parents=True)
    for name in names:
        paths.launch_agent(name).write_bytes(
            render_definition(paths, name, config.exits[name], lvt=_LVT)
        )


def _only_status_calls(standins, *, after=0):
    calls = standins.state.read().get("calls", [])[after:]
    for call in calls:
        assert call["program"] == "ps" or (
            call["program"] == "launchctl" and call["args"][0] == "print"
        )
    return calls


def test_live_and_stopped_exits_with_installed_definitions(standins):
    paths, config = _configure(_EXITS)
    _install(paths, config, "home", "office")
    standins.state.update(
        "agents", **{f"gui/{os.getuid()}/{exit_label('home')}": {"loaded": True}}
    )
    write_state(
        paths,
        "home",
        replace(config.exits["home"], http_port=20000, socks_port=20001),
        applied_digest=config.exits["home"].digest,
        phase="up",
        host="second",
        since=_TIME,
    )
    write_state(
        paths,
        "office",
        replace(config.exits["office"], http_port=20002, socks_port=20003),
        applied_digest="different",
        phase="waiting",
    )
    office_path = paths.state_file("office")
    office = json.loads(office_path.read_text())
    office["service_pid"] = 2**31 - 1
    office_path.write_text(json.dumps(office))

    home, office, remote = expected = [
        {
            "exit": name,
            "service": "not installed",
            "phase": None,
            "host": None,
            "since": None,
            "skipped": [],
            "socks_port": entry.socks_port,
            "http_port": entry.http_port,
            "version": None,
            "config_current": None,
        }
        for name, entry in config.exits.items()
    ]
    home.update(
        service="loaded",
        phase="up",
        host="second",
        since=_TIME,
        socks_port=20001,
        http_port=20000,
        version=__version__,
        config_current=True,
    )
    office.update(service="not loaded", config_current=True)
    assert _report("proxy", "status")["data"] == {"exits": expected}
    assert _report("proxy", "status", "remote")["data"] == {"exits": [remote]}
    assert _report("status")["data"] == {"exits": expected, "apps": []}

    paths.config.write_text(
        _EXITS.replace('"first"', '"new"').replace('"office"', '"new"')
    )
    changed = _report("proxy", "status")["data"]["exits"]
    assert changed == [
        home | {"config_current": False},
        office | {"config_current": False},
        remote,
    ]
    assert {call["program"] for call in _only_status_calls(standins)} == {"launchctl"}


def test_waiting_foreground_output_and_complete_skipped_reasons(standins):
    paths, config = _configure(_EXITS)
    skipped = [
        {"host": "first", "reason": "Check command returned exit code 3.", "at": _TIME},
        {"host": "second", "reason": "Login refused by the remote host.", "at": _TIME},
        {"host": None, "reason": "SOCKS port 17881 is already in use.", "at": _TIME},
    ]
    write_state(
        paths,
        "home",
        config.exits["home"],
        applied_digest=config.exits["home"].digest,
        phase="waiting",
        skipped=skipped,
    )
    env = standins.env
    env.pop("LAUNCHVIATUNNEL_TEST")
    data = _report("status", env=env)["data"]
    assert data["exits"][0] == {
        "exit": "home",
        "service": "not installed",
        "phase": "waiting",
        "host": None,
        "since": None,
        "skipped": skipped,
        "socks_port": config.exits["home"].socks_port,
        "http_port": config.exits["home"].http_port,
        "version": __version__,
        "config_current": True,
    }
    output = _invoke("proxy", "status", "home", env=env)
    assert output.returncode == 0, output.stderr
    assert "Phase: waiting" in output.stdout
    assert "Configuration current: yes" in output.stdout
    for entry in skipped:
        host = f" {entry['host']}" if entry["host"] else ""
        assert f"Skipped{host} at {_TIME}: {entry['reason']}" in output.stdout
    assert _only_status_calls(standins) == []


def _app_config(name, *bundles, program=None, mode="none", extra=""):
    return (
        f"[app.{name}]\n"
        'exit = "home"\n'
        f"bundle = {json.dumps([str(bundle) for bundle in bundles])}\n"
        f'bundle_flags = "{mode}"\n'
        + (f"program = [{json.dumps(str(program))}]\n" if program is not None else "")
        + extra
    )


def test_app_processes_use_the_live_port_for_all_listed_copies(standins):
    primary = standins.app("Primary Editor")
    alternate = standins.app("Alternate Editor")
    other = standins.app("Other Application")
    stopped = standins.app("Stopped Editor")
    program = standins.command("local-editor")
    source = _EXITS + "".join(
        (
            _app_config("editor", primary, alternate, program=program, mode="chromium"),
            _app_config("other", other),
            _app_config("stopped", stopped, mode="chromium"),
            _app_config(
                "absent", standins.home / "Missing.app", program="lvt-missing-program"
            ),
        )
    )
    paths, config = _configure(source)
    write_state(
        paths,
        "home",
        replace(config.exits["home"], http_port=20000),
        applied_digest=config.exits["home"].digest,
        phase="up",
    )
    processes = {
        "3501": {
            "comm": str(primary / "Contents/MacOS/Primary Editor"),
            "args": "editor --proxy-server=http://127.0.0.1:20000",
        },
        "3502": {
            "comm": str(alternate / "Contents/MacOS/Alternate Editor"),
            "args": "editor --proxy-server=http://127.0.0.1:20000",
        },
        "3503": {
            "comm": str(other / "Contents/MacOS/Other Application"),
            "args": "other",
        },
    }
    standins.state.update("processes", **processes)
    apps = _report("status")["data"]["apps"]
    assert apps == [
        {
            "name": name,
            "exit": "home",
            "bundle": bundle,
            "program": path,
            "launchers": [],
            "running": running,
        }
        for name, bundle, path, running in (
            ("editor", str(primary), str(program), "through proxy"),
            ("other", str(other), None, "running"),
            ("stopped", str(stopped), None, "not running"),
            ("absent", None, None, None),
        )
    ]
    calls = _only_status_calls(standins)
    assert {call["args"][-1] for call in calls if "-p" in call["args"]} == {
        "3501",
        "3502",
    }
    processes["3502"]["args"] = (
        f"editor --proxy-server=http://127.0.0.1:{config.exits['home'].http_port}"
    )
    standins.state.update("processes", **processes)
    assert _report("status")["data"]["apps"][0]["running"] == "without proxy"

    output = _invoke("status")
    assert output.returncode == 0, output.stderr
    assert "App editor\n" in output.stdout
    assert f"Bundle: {primary}" in output.stdout
    assert f"Program: {program}" in output.stdout
    assert "Running: without proxy" in output.stdout
    _only_status_calls(standins)


def test_launcher_comparison_is_read_only(standins):
    source = standins.app()
    paths, _ = _configure(
        _EXITS
        + _app_config(
            "editor",
            source,
            program=standins.command("editor"),
            extra='launcher_command = "editor-via-home"\nlauncher_app = "Edit via Home"\n',
        )
        + _app_config(
            "badged",
            source,
            extra='launcher_app = "Badged Editor"\nicon = "badged"\n',
        )
        + _app_config(
            "absent",
            standins.home / "Missing.app",
            extra='launcher_app = "Absent Editor"\nicon = "badged"\n',
        )
    )
    apps = _report("status")["data"]["apps"]
    assert [launcher["state"] for app in apps for launcher in app["launchers"]] == [
        "missing"
    ] * 4
    assert not paths.commands_dir.exists()
    assert not paths.launcher_app("Edit via Home").exists()
    _only_status_calls(standins)

    applied = _invoke("apply")
    assert applied.returncode == 0, applied.stderr
    after_apply = len(standins.state.read()["calls"])
    command = paths.launcher_command("editor-via-home")
    plain = paths.launcher_app("Edit via Home")
    badged = paths.launcher_app("Badged Editor")
    absent = paths.launcher_app("Absent Editor")
    absent.rename(paths.home / "previous.app")
    apps = _report("status")["data"]["apps"]
    assert [app["launchers"] for app in apps] == [
        [
            {
                "kind": "command",
                "name": "editor-via-home",
                "path": str(command),
                "state": "current",
            },
            {
                "kind": "app",
                "name": "Edit via Home",
                "path": str(plain),
                "state": "current",
            },
        ],
        [
            {
                "kind": "app",
                "name": "Badged Editor",
                "path": str(badged),
                "state": "current",
            }
        ],
        [
            {
                "kind": "app",
                "name": "Absent Editor",
                "path": str(absent),
                "state": "missing",
            }
        ],
    ]
    command.write_text(command.read_text().replace("run editor", "run changed"))
    icon = source / "Contents/Resources/Example.icns"
    icon.write_bytes(b"changed icon")
    paths.config.write_text(paths.config.read_text().replace('"first"', '"changed"'))
    data = _report("status")["data"]
    assert data["exits"][0]["config_current"] is False
    apps = data["apps"]
    assert [launcher["state"] for app in apps for launcher in app["launchers"]] == [
        "outdated",
        "current",
        "outdated",
        "missing",
    ]
    assert "run changed" in command.read_text()
    assert not absent.exists()
    _only_status_calls(standins, after=after_apply)


def test_module_status_without_installed_commands(standins, tmp_path):
    environment = tmp_path / "source-only"
    venv.create(environment, with_pip=False, symlinks=True)
    paths, config = _configure(
        _EXITS
        + _app_config(
            "editor",
            standins.app(),
            program=standins.command("editor"),
            extra='launcher_command = "editor-via-home"\nlauncher_app = "Edit via Home"\n',
        )
    )
    write_state(
        paths,
        "home",
        config.exits["home"],
        applied_digest=config.exits["home"].digest,
        phase="up",
        host="first",
        since=_TIME,
    )

    def states():
        result = subprocess.run(
            [environment / "bin/python", "-m", "launchviatunnel", "status", "--json"],
            env=standins.env | {"PYTHONPATH": str(Path(__file__).parents[2] / "src")},
            capture_output=True,
            text=True,
            timeout=15,
            check=False,
        )
        assert result.returncode == 0, result.stderr
        data = json.loads(result.stdout)["data"]
        assert data["exits"][0]["phase"] == "up"
        assert data["apps"][0]["running"] == "not running"
        return [row["state"] for row in data["apps"][0]["launchers"]]

    assert states() == ["missing", "missing"]
    applied = _invoke("apply")
    assert applied.returncode == 0, applied.stderr
    assert states() == ["current", "current"]
    paths.launch_agent("home").unlink()
    assert states() == ["outdated", "outdated"]


def test_configuration_and_observation_errors(standins):
    paths, config = _configure(_EXITS)
    report = _report("proxy", "status", "missing", code=2)
    assert [problem["code"] for problem in report["problems"]] == ["unknown-exit"]
    paths.config.write_text("invalid toml")
    report = _report("status", code=2)
    assert [problem["code"] for problem in report["problems"]] == ["config-invalid"]

    paths.config.write_text(_EXITS)
    _install(paths, config, "home")
    env = standins.env | {"PATH": str(standins.home / "empty-bin")}
    report = _report("proxy", "status", code=1, env=env)
    assert [problem["code"] for problem in report["problems"]] == ["status-unavailable"]


@pytest.mark.parametrize("setting", ["bundle", "program"])
def test_status_preserves_test_home_isolation(standins, setting):
    if setting == "bundle":
        target = standins.app()
    else:
        target = standins.command()
    outside = standins.root / target.name
    target.rename(outside)
    target.symlink_to(outside, target_is_directory=setting == "bundle")
    _configure(
        _EXITS
        + f"[app.editor]\nexit = 'home'\n{setting} = [{json.dumps(str(target))}]\n"
    )
    result = _invoke("status", "--json")
    assert result.returncode == 86
    assert "must resolve inside test HOME" in result.stderr
    assert _only_status_calls(standins) == []
