# SPDX-License-Identifier: GPL-3.0-or-later

import json
import os
import plistlib
import socket
import subprocess
import sys
from contextlib import ExitStack
from pathlib import Path

import pytest

from launchviatunnel import __version__
from launchviatunnel.config import load_config
from launchviatunnel.paths import resolve_paths
from launchviatunnel.proxy.state import write_state
from launchviatunnel.run import SSH_OPTIONS

_LVT = Path(sys.executable).with_name("lvt").absolute()
_SUBJECTS = [
    "configuration",
    "ssh",
    "paths",
    "ports",
    "services",
    "launchers",
    "bin-on-path",
]


def _invoke(*args, env=None):
    return subprocess.run(
        [_LVT, *args], capture_output=True, text=True, timeout=15, check=False, env=env
    )


def _doctor(code=0, *, env=None):
    result = _invoke("doctor", "--json", env=env)
    assert result.returncode == code, result.stderr
    report = json.loads(result.stdout)
    assert report["ok"] is (code == 0)
    assert report["command"] == "doctor"
    assert report["launchviatunnel"] == __version__
    assert set(report["data"]) == {"installation", "hosts"}
    assert all(problem["fix"] for problem in report["problems"])
    return report


def _apply():
    result = _invoke("apply")
    assert result.returncode == 0, result.stderr


def _config(*, hosts=("fixture",), check=True, ports=None, extra=""):
    paths = resolve_paths()
    paths.config_dir.mkdir(parents=True, exist_ok=True)
    if ports is None:
        with ExitStack() as stack:
            listeners = [stack.enter_context(socket.socket()) for _ in range(2)]
            for listener in listeners:
                listener.bind(("127.0.0.1", 0))
            ports = tuple(listener.getsockname()[1] for listener in listeners)
    socks, http = ports
    source = (
        f"[exit.home]\nhosts = {json.dumps(hosts)}\n"
        f"http_port = {http}\nsocks_port = {socks}\n"
        + ('check = ["check", "{host}"]\n' if check else "")
    )
    paths.config.write_text(source + extra, encoding="utf-8")
    return paths, load_config(paths.config).require_exit("home")


def _state(paths, config, *, phase="up", **fields):
    write_state(paths, "home", config, applied_digest=config.digest, phase=phase)
    record = paths.state_file("home")
    record.write_text(json.dumps(json.loads(record.read_text()) | fields))


def _calls(standins):
    return standins.state.read().get("calls", [])


def _assert_probes_only(calls):
    assert all(call["program"] in ("ssh", "check") for call in calls)
    for call in calls:
        args = call["args"]
        if call["program"] != "ssh":
            continue
        assert "-D" not in args and "-N" not in args
        if "-G" not in args:
            assert args[: len(SSH_OPTIONS)] == list(SSH_OPTIONS)
            assert "ClearAllForwardings=yes" in args
            assert "PermitLocalCommand=no" in args
            assert "StrictHostKeyChecking=yes" in args
            assert "UpdateHostKeys=no" in args
            assert args[-3] == "--"
            assert args[-1] == "true"


def _snapshot(paths):
    listing = {}
    for directory in (
        paths.config_dir,
        paths.state_dir,
        paths.log_dir,
        paths.applications_dir,
        paths.commands_dir,
        paths.launch_agents_dir,
    ):
        if directory.exists():
            for item in (directory, *directory.rglob("*")):
                info = item.lstat()
                listing[item] = (info.st_size, info.st_mtime_ns, info.st_mode)
    return listing


def _problems(report):
    return {problem["code"]: problem for problem in report["problems"]}


@pytest.fixture
def installed(standins, monkeypatch):
    source = standins.app()
    paths, config = _config(
        extra=(
            "\n[app.editor]\n"
            f"bundle = [{json.dumps(str(source))}]\n"
            'program = ["editor"]\n'
            'launcher_app = "Editor via Exit"\n'
            'launcher_command = "editor-via-exit"\n'
            'icon = "badged"\n'
        )
    )
    monkeypatch.setenv("PATH", f"{paths.commands_dir}{os.pathsep}{os.environ['PATH']}")
    _apply()
    return paths, config, source / "Contents/Resources/Example.icns"


def test_doctor_healthy_applied_installation_is_read_only(standins, installed):
    paths, config, _ = installed
    _state(paths, config)
    before = _snapshot(paths)
    offset = len(_calls(standins))
    report = _doctor()
    assert report["problems"] == []
    assert [row["subject"] for row in report["data"]["installation"]] == _SUBJECTS
    assert all(row["result"] == "ok" for row in report["data"]["installation"])
    (host,) = report["data"]["hosts"]
    assert host["resolve"] == {
        "result": "ok",
        "detail": None,
        "hostname": standins.host_name,
        "user": host["resolve"]["user"],
        "port": standins.ssh_port,
        "proxyjump": None,
    }
    assert host["resolve"]["user"]
    assert host["check"] == host["login"] == {"result": "ok", "detail": None}
    assert before == _snapshot(paths)
    calls = _calls(standins)[offset:]
    assert [call["program"] for call in calls] == ["ssh", "check", "ssh"]
    assert calls[0]["args"] == ["-G", "--", "fixture"]
    (resolve,) = standins.state.read()["execs"]
    assert resolve["args"][1:3] == ["-F", str(standins.ssh_config)]
    _assert_probes_only(calls)


def test_doctor_reports_installation_drift(standins, installed, monkeypatch):
    paths, config, icon = installed
    _state(paths, config, phase="stale", version="0.0.0", applied_digest="old")
    icon.write_bytes(b"updated source icon")
    command = paths.launcher_command("editor-via-exit")
    command.write_text(command.read_text().replace(str(_LVT.resolve()), "/missing/lvt"))
    definition = paths.launch_agent("home")
    info = plistlib.loads(definition.read_bytes())
    info["ProgramArguments"][0] = "/missing/another-lvt"
    definition.write_bytes(plistlib.dumps(info))

    alternative = paths.home / "other-bin"
    alternative.mkdir()
    (alternative / "check").symlink_to(standins.bin / "check")
    monkeypatch.setenv("PATH", f"{alternative}{os.pathsep}{standins.variables['PATH']}")
    monkeypatch.setenv("LAUNCHVIATUNNEL_CHECK_EXECUTABLE", "/missing/inherited-check")
    offset = len(_calls(standins))
    report = _doctor(1)
    problems = _problems(report)
    assert problems.keys() == {
        "bin-not-on-path",
        "check-executable-changed",
        "icon-stale",
        "launcher-outdated",
        "not-applied",
        "path-missing",
        "service-outdated",
        "service-stale",
    }
    assert problems["service-outdated"]["fix"] == "lvt apply"
    assert problems["service-stale"]["fix"] == "lvt apply"
    assert problems["icon-stale"]["fix"].startswith("Run lvt apply")
    assert "$HOME/.local/bin" in problems["bin-not-on-path"]["fix"]
    assert problems["check-executable-changed"]["fix"] == "lvt apply"
    missing = {
        problem["message"]
        for problem in report["problems"]
        if problem["code"] == "path-missing"
    }
    assert any("/missing/lvt" in message for message in missing)
    assert any("/missing/another-lvt" in message for message in missing)
    _assert_probes_only(_calls(standins)[offset:])


def test_doctor_recognizes_missing_executable_in_gateway_script(installed):
    paths, config, _ = installed
    with paths.config.open("a") as stream:
        stream.write('launcher_mode = "gateway"\n')
    _apply()
    _state(paths, config)
    bundle = paths.launcher_app("Editor via Exit")
    script = bundle / "Contents/MacOS/launcher"
    source = script.read_text()
    missing = paths.home / "missing lvt"
    assert " launch-gateway " in source
    script.write_text(source.replace(str(_LVT.resolve()), str(missing)))
    problems = _problems(_doctor(1))
    assert problems.keys() == {"launcher-outdated", "path-missing"}
    assert str(bundle) in problems["launcher-outdated"]["message"]
    assert str(missing) in problems["path-missing"]["message"]


def test_doctor_reports_missing_icon_source_for_current_launcher(installed):
    paths, config, icon = installed
    _state(paths, config)
    icon.unlink()
    problems = _problems(_doctor(1))
    assert problems.keys() == {"icon-stale", "path-missing"}
    assert str(icon) in problems["path-missing"]["message"]
    fix = problems["icon-stale"]["fix"]
    assert ".icns" in fix and 'icon = "plain"' in fix and "lvt apply" in fix
    assert problems["path-missing"]["fix"] == fix


def test_doctor_suggests_plain_icon_if_badge_rendering_fails(standins):
    source = standins.app()
    paths, _ = _config(
        extra=(
            "\n[app.editor]\n"
            f"bundle = [{json.dumps(str(source))}]\n"
            'launcher_app = "Editor via Exit"\n'
            'icon = "badged"\n'
        )
    )
    standins.state.update("replies", osascript={"code": 1})
    _apply()
    offset = len(_calls(standins))
    fix = _problems(_doctor(1))["icon-stale"]["fix"]
    assert "if drawing the badge fails" in fix and 'icon = "plain"' in fix
    _assert_probes_only(_calls(standins)[offset:])

    paths.config.write_text(paths.config.read_text().replace('"badged"', '"plain"'))
    _apply()
    assert _doctor()["problems"] == []


def test_doctor_reports_deleted_check_path(standins, monkeypatch):
    _config()
    _apply()
    (standins.bin / "check").unlink()
    monkeypatch.setenv("PATH", str(standins.bin))

    report = _doctor(1)
    problems = _problems(report)
    assert problems.keys() == {"path-missing", "check-failed"}
    assert problems["path-missing"]["fix"] == "lvt apply"
    (host,) = report["data"]["hosts"]
    assert host["check"]["result"] == "fail"
    assert host["login"]["result"] == "skipped"


def test_doctor_reports_installed_check_that_is_no_longer_on_path(
    standins, monkeypatch
):
    paths, _ = _config()
    _apply()
    alternative = paths.home / "only-ssh"
    alternative.mkdir()
    (alternative / "ssh").symlink_to(standins.bin / "ssh")
    monkeypatch.setenv("PATH", str(alternative))
    problems = _problems(_doctor(1))
    assert problems.keys() == {"check-executable-changed", "check-failed"}
    assert problems["check-executable-changed"]["fix"] == "lvt apply"


def test_doctor_compares_configuration_to_the_installed_definition():
    _, config = _config()
    _apply()
    _config(hosts=("backup",), ports=(config.socks_port, config.http_port))
    report = _doctor(1)
    assert _problems(report).keys() == {"not-applied"}
    assert _problems(report)["not-applied"]["fix"] == "lvt apply"
    assert report["data"]["hosts"][0]["login"]["result"] == "ok"


def test_doctor_reports_only_marked_items_after_removing_all_entries(
    standins, installed
):
    paths, _, _ = installed
    paths.config.write_text("")
    definition = paths.launch_agent("home")
    command = paths.launcher_command("editor-via-exit")
    bundle = paths.launcher_app("Editor via Exit")
    paths.launch_agent("other").write_text("unrelated")
    paths.launcher_command("other").write_text("unrelated")
    paths.launcher_app("Other").mkdir()
    target = paths.home / "linked.plist"
    link = paths.launch_agent("linked")
    target.write_bytes(plistlib.dumps({"Label": link.stem}))
    link.symlink_to(target)
    paths.launcher_command("link").symlink_to(command)
    paths.launcher_app("Link").symlink_to(bundle)
    before = _snapshot(paths)
    offset = len(_calls(standins))

    report = _doctor(1)
    assert report["data"]["hosts"] == []
    failed = {
        row["subject"]: row["detail"]
        for row in report["data"]["installation"]
        if row["result"] == "fail"
    }
    assert failed.keys() == {"services", "launchers"}
    assert str(definition) in failed["services"]
    assert str(command) in failed["launchers"] and str(bundle) in failed["launchers"]
    assert len(report["problems"]) == 3
    for problem in report["problems"]:
        assert problem["code"] == "not-applied"
        assert problem["fix"] == "lvt apply"
    assert before == _snapshot(paths)
    assert not _calls(standins)[offset:]


def test_doctor_recognizes_only_live_service_ports_after_rename(standins):
    with socket.socket() as http, socket.socket() as socks:
        for listener in (http, socks):
            listener.bind(("127.0.0.1", 0))
            listener.listen()
        ports = (socks.getsockname()[1], http.getsockname()[1])
        paths, config = _config(ports=ports, check=False)
        _apply()
        paths.config.write_text(
            paths.config.read_text().replace("exit.home", "exit.house")
        )
        offset = len(_calls(standins))

        _state(paths, config)
        report = _doctor(1)
        (obsolete,) = report["problems"]
        assert obsolete["code"] == "not-applied"
        assert str(paths.launch_agent("home")) in obsolete["message"]
        assert report["data"]["hosts"][0]["exit"] == "house"

        _state(paths, config, phase="waiting")
        report = _doctor(1)
        (busy,) = [p for p in report["problems"] if p["code"] == "port-in-use"]
        assert "house: SOCKS port" in busy["message"]

        _state(paths, config, service_pid=0)
        report = _doctor(1)
        assert len([p for p in report["problems"] if p["code"] == "port-in-use"]) == 2

        _state(paths, config, http_port=[])
        report = _doctor(1)
        (busy,) = [p for p in report["problems"] if p["code"] == "port-in-use"]
        assert "house: HTTP port" in busy["message"]
        _assert_probes_only(_calls(standins)[offset:])


def test_doctor_uses_state_ports_and_reports_when_waiting_conflict_is_gone(standins):
    with socket.socket() as http, socket.socket() as socks:
        for listener in (http, socks):
            listener.bind(("127.0.0.1", 0))
            listener.listen()
        ports = (socks.getsockname()[1], http.getsockname()[1])
        paths, config = _config(ports=ports, check=False)
        report = _doctor(1)
        busy = [
            problem
            for problem in report["problems"]
            if problem["code"] == "port-in-use"
        ]
        assert len(busy) == 2
        assert any("HTTP port" in problem["message"] for problem in busy)
        assert any("SOCKS port" in problem["message"] for problem in busy)

        stamp = "2026-12-10T08:15:30Z"
        reason = f"SOCKS port 127.0.0.1:{ports[0]} is in use"
        _state(
            paths,
            config,
            phase="waiting",
            skipped=[{"host": None, "reason": reason, "at": stamp}],
        )
        report = _doctor(1)
        (conflict,) = report["problems"]
        assert conflict["code"] == "port-in-use"
        assert reason in conflict["message"]
        assert stamp in conflict["message"]
        assert "Free the port" in conflict["fix"]

        socks.close()
        report = _doctor()
        (ports_row,) = [
            row for row in report["data"]["installation"] if row["subject"] == "ports"
        ]
        assert ports_row["result"] == "ok"
        assert reason in ports_row["detail"]
        assert stamp in ports_row["detail"]
        assert "now free" in ports_row["detail"]
        output = _invoke("doctor")
        assert output.returncode == 0
        assert stamp in output.stdout
    _assert_probes_only(_calls(standins))


def test_doctor_trusts_up_state_and_ignores_dead_state():
    with socket.socket() as listener:
        listener.bind(("127.0.0.1", 0))
        listener.listen()
        paths, config = _config(check=False)
        port = listener.getsockname()[1]
        _state(paths, config, socks_port=port)
        _doctor()
        _state(paths, config, socks_port=port, service_pid=0, version="0.0.0")
        _doctor()


def test_doctor_reports_each_host_and_captures_failed_check_and_login(standins):
    paths, _ = _config(hosts=("fixture", "backup", "spare"))
    standins.ssh_config.write_text(
        "Host backup\n    HostName backup.test\n    User operator\n    Port 2222\n"
        "    ProxyJump relay.test\n" + standins.ssh_config.read_text()
    )
    standins.state.update(
        "check",
        fixture={"code": 3, "stdout": "check output\n", "stderr": "check error\n"},
    )
    standins.state.update(
        "login",
        backup={"code": 255, "stdout": "login output\n", "stderr": "login error\n"},
    )

    report = _doctor(1)
    assert _problems(report).keys() == {"check-failed", "login-failed"}
    first, second, third = report["data"]["hosts"]
    assert [row["host"] for row in (first, second, third)] == [
        "fixture",
        "backup",
        "spare",
    ]
    assert first["check"]["result"] == "fail"
    assert "check error" in first["check"]["detail"]
    assert "check output" in first["check"]["detail"]
    assert first["login"]["result"] == "skipped"
    assert second["resolve"] == {
        "result": "ok",
        "detail": None,
        "hostname": "backup.test",
        "user": "operator",
        "port": 2222,
        "proxyjump": "relay.test",
    }
    assert second["check"]["result"] == "ok"
    assert second["login"]["result"] == "fail"
    assert "login error" in second["login"]["detail"]
    assert "login output" in second["login"]["detail"]
    assert "Keychain" in _problems(report)["login-failed"]["fix"]
    assert third["login"]["result"] == "ok"
    _assert_probes_only(_calls(standins))
    human = _invoke("doctor")
    assert human.returncode == 1
    for detail in ("check error", "login error", "relay.test"):
        assert detail in human.stdout
    assert "Keychain" in human.stderr
    assert paths.config.exists()


def test_doctor_real_ssh_resolution_failure_skips_remaining_steps_for_that_host(
    standins,
):
    _config(hosts=("ssh://fixture:invalid", "fixture"), check=False)
    report = _doctor(1)
    assert _problems(report).keys() == {"host-unresolved"}
    first, second = report["data"]["hosts"]
    assert first["resolve"]["result"] == "fail"
    assert all(
        first["resolve"][field] is None
        for field in ("hostname", "user", "port", "proxyjump")
    )
    assert first["check"]["result"] == first["login"]["result"] == "skipped"
    assert second["check"] == {"result": "not configured", "detail": None}
    assert second["login"]["result"] == "ok"
    _assert_probes_only(_calls(standins))
    assert len(_calls(standins)) == 3


def test_doctor_invalid_config_stops_before_probes(standins):
    paths, _ = _config()
    paths.config.write_text("[exit.home]\nhosts = 123\n")
    report = _doctor(2)
    assert _problems(report).keys() == {"config-invalid"}
    assert report["data"]["hosts"] == []
    assert [row["subject"] for row in report["data"]["installation"]] == [
        "configuration"
    ]
    assert "exit.home.hosts" in report["data"]["installation"][0]["detail"]
    assert not _calls(standins)


def test_doctor_reports_missing_ssh(standins, monkeypatch):
    _config(check=False)
    (standins.bin / "ssh").unlink()
    monkeypatch.setenv("PATH", str(standins.bin))
    report = _doctor(1)
    assert _problems(report).keys() == {"ssh-missing"}
    (host,) = report["data"]["hosts"]
    assert (
        host["resolve"]["result"]
        == host["check"]["result"]
        == host["login"]["result"]
        == "skipped"
    )
    assert not _calls(standins)
