# SPDX-License-Identifier: GPL-3.0-or-later

import importlib
import json
import plistlib
import socket
import stat
import subprocess
import sys
from dataclasses import replace
from importlib.resources import as_file, files
from pathlib import Path

import pytest

from launchviatunnel.cli import main
from launchviatunnel.config import load_config
from launchviatunnel.launch.bundle import process_uses_proxy
from launchviatunnel.names import bundle_identifier
from launchviatunnel.paths import resolve_paths
from launchviatunnel.proxy.state import write_state
from launchviatunnel.run import run_program, start_process, system_program, terminate
from launchviatunnel.service.definition import render_definition
from launchviatunnel.service.marks import command_marker

_LVT = Path(sys.executable).with_name("lvt")
_INFO = "Contents/Info.plist"
_EXECUTABLE = "Contents/MacOS/Example Editor"
_PS_ARGS = ["-axww", "-o", "pid=,comm="]
_LAUNCHER_NAME = "Editor via Exit"


def _configure(*bundles, flags="none", watch=False, mode=None):
    paths = resolve_paths()
    paths.config_dir.mkdir(parents=True)
    source = (
        '[exit.home]\nhosts = ["server"]\nsocks_port = 17881\nhttp_port = 17880\n'
        "[app.editor]\n"
    )
    if bundles:
        source += (
            f"bundle = {json.dumps(list(map(str, bundles)))}\n"
            f"bundle_flags = {json.dumps(flags)}\n"
            f"reopen_after_update = {json.dumps(watch)}\n"
        )
    else:
        source += 'program = ["editor"]\n'
    if mode is not None:
        source += f'launcher_app = "{_LAUNCHER_NAME}"\nlauncher_mode = "{mode}"\n'
    paths.config.write_text(source)
    return load_config(paths.config).require_exit("home")


def _apply_launcher(standins):
    subprocess.run([_LVT, "apply"], check=True, env=standins.env, timeout=10)
    return resolve_paths().launcher_app(_LAUNCHER_NAME) / "Contents/MacOS/launcher"


def _install(config):
    paths = resolve_paths()
    definition = paths.launch_agent("home")
    definition.parent.mkdir(parents=True)
    definition.write_bytes(
        render_definition(paths, "home", config, lvt=_LVT, check_executable=None)
    )


@pytest.fixture
def publish_ready(monkeypatch):
    monkeypatch.setenv("LAUNCHVIATUNNEL_LIMIT_READY_WAIT", "5")
    with (
        socket.create_server(("127.0.0.1", 0)) as socks,
        socket.create_server(("127.0.0.1", 0)) as http,
    ):
        ports = socks.getsockname()[1], http.getsockname()[1]

        def publish(config, *, digest=None):
            running = replace(config, socks_port=ports[0], http_port=ports[1])
            write_state(
                resolve_paths(),
                "home",
                running,
                applied_digest=config.digest if digest is None else digest,
                phase="up",
            )
            return ports

        yield publish


@pytest.fixture
def watcher_dispatch(standins):
    wrapper = standins.bin / "lvt"
    wrapper.write_text(
        f"#!{sys.executable}\n"
        "import json, os, sys\n"
        "from launchviatunnel.cli import main\n"
        "if sys.argv[1] == 'watch-update':\n"
        "    print(json.dumps([sys.argv, os.getpid(), os.getsid(0), sys.stdin.read()]), flush=True)\n"
        "    print('watcher stderr', file=sys.stderr)\n"
        "else:\n"
        "    stdin = os.open(os.environ['WATCH_TEST_INPUT'], os.O_RDONLY)\n"
        "    os.dup2(stdin, 0)\n"
        "    raise SystemExit(main())\n"
    )
    wrapper.chmod(0o700)
    sentinel = standins.home / "watch input"
    sentinel.write_text("inherited stdin")
    alias = standins.bin / "lvt link"
    alias.symlink_to(wrapper)
    return alias, wrapper, standins.env | {"WATCH_TEST_INPUT": str(sentinel)}


def _open(standins, *args, command="open"):
    return subprocess.run(
        [_LVT, command, "editor", *args],
        env=standins.env,
        capture_output=True,
        text=True,
        timeout=8,
        check=False,
    )


def _running_record(standins, path):
    standins.state.update("processes", **{"241": {"comm": str(path), "args": ""}})


def _assert_refused_before_service(standins, *, checked_processes=False):
    state = standins.state.read()
    expected = [("ps", _PS_ARGS)] if checked_processes else []
    assert [
        (call["program"], call["args"]) for call in state.get("calls", ())
    ] == expected
    assert not state.get("applications")


@pytest.mark.parametrize("flags", ["chromium", "none"])
@pytest.mark.parametrize("gateway", [False, True])
def test_direct_launch_selects_bundle_and_preserves_args_pid_and_environment(
    standins, publish_ready, flags, gateway
):
    bundle = standins.app()
    alias = bundle.with_name("Editor Alias.app")
    alias.symlink_to(bundle)
    damaged = standins.app("Damaged")
    (damaged / _INFO).write_text("broken plist")
    config = _configure(
        standins.home / "Missing.app",
        alias,
        damaged,
        standins.app("Alternate"),
        flags=flags,
        mode="gateway" if gateway else None,
    )
    if gateway:
        argv = [_apply_launcher(standins)]
    else:
        _install(config)
        argv = [_LVT, "open", "editor"]
    socks_port, http_port = publish_ready(config)
    caller = standins.env | {"LVT_CALLER_VALUE": "caller value", "HTTP_PROXY": "old"}
    user_args = (
        "--help",
        "--flag",
        "two words",
        "--",
        "",
        "line\nbreak",
        "é",
        '${literal}; "quoted"',
    )

    launcher = standins.start([*argv, *user_args], env=caller)
    (record,) = standins.wait_for(lambda state: state.get("applications"))

    assert launcher.poll() is None
    assert record["pid"] == launcher.pid
    assert record["executable"] == str(bundle / _EXECUTABLE)
    http = f"http://127.0.0.1:{http_port}"
    socks = f"socks5h://127.0.0.1:{socks_port}"
    bypass = "localhost,127.0.0.1,::1"
    expected = {
        "HTTP_PROXY": http,
        "HTTPS_PROXY": http,
        "ALL_PROXY": socks,
        "NO_PROXY": bypass,
        "http_proxy": http,
        "https_proxy": http,
        "all_proxy": socks,
        "no_proxy": bypass,
        "WS_PROXY": http,
        "WSS_PROXY": http,
        "NODE_USE_ENV_PROXY": "1",
        "LVT_CALLER_VALUE": "caller value",
    }
    assert expected.items() <= record["env"].items()
    switches = (
        [f"--proxy-server={http}", "--proxy-bypass-list=localhost;127.0.0.1;[::1]"]
        if flags == "chromium"
        else []
    )
    assert record["args"] == [*switches, *user_args]
    paths = resolve_paths()
    assert not paths.watch_log("editor").exists()
    calls = standins.state.read()["calls"]
    assert [call["args"] for call in calls if call["program"] == "ps"] == [_PS_ARGS] * 2
    assert not any(call["program"] == "osascript" for call in calls)

    second = subprocess.run(
        argv, env=standins.env, capture_output=True, text=True, timeout=8, check=False
    )
    assert second.returncode == 1
    assert "Quit the running application first" in second.stderr
    if gateway:
        log = paths.launch_log("editor")
        assert log.read_text() == second.stderr
        assert stat.S_IMODE(log.stat().st_mode) == 0o600
    assert standins.state.read()["applications"] == [record]


def test_open_matches_resolved_process_path_before_starting_service(standins):
    bundle = standins.app()
    alias = bundle.with_name("Editor Alias.app")
    alias.symlink_to(bundle)
    _configure(bundle)
    _running_record(standins, alias / _EXECUTABLE)

    result = _open(standins)

    assert result.returncode == 1
    assert "Quit the running application first" in result.stderr
    _assert_refused_before_service(standins, checked_processes=True)


@pytest.mark.parametrize("command", ["open", "launch-app", "launch-gateway"])
def test_open_checks_later_installed_copies_in_the_same_scan(standins, command):
    first = standins.app("First")
    other = standins.app()
    alias = other.with_name("Alias.app")
    alias.symlink_to(other)
    mode = "gateway" if command == "launch-gateway" else None
    _configure(first, alias, mode=mode)
    _running_record(standins, other / _EXECUTABLE)

    result = _open(standins, command=command)

    assert result.returncode == 1
    assert "Quit the running application first" in result.stderr
    _assert_refused_before_service(standins, checked_processes=True)


@pytest.mark.parametrize("later_copy", [False, True])
@pytest.mark.parametrize("command", ["open", "launch-app", "launch-gateway"])
def test_open_refuses_when_app_starts_during_readiness(
    standins, publish_ready, later_copy, command
):
    bundle = standins.app()
    candidates = (standins.app("First"), bundle) if later_copy else (bundle,)
    mode = "gateway" if command == "launch-gateway" else None
    config = _configure(*candidates, watch=True, mode=mode)
    _install(config)
    launcher = standins.start(
        [_LVT, command, "editor"], stderr=subprocess.PIPE, text=True
    )
    standins.wait_for(lambda state: state.get("agents"))
    _running_record(standins, bundle / _EXECUTABLE)
    publish_ready(config)

    _, error = launcher.communicate(timeout=8)

    assert launcher.returncode == 1
    assert "Quit the running application first" in error
    scans = [
        call["args"]
        for call in standins.state.read()["calls"]
        if call["program"] == "ps"
    ]
    assert scans == [_PS_ARGS, _PS_ARGS]
    assert not standins.state.read().get("applications")
    assert not resolve_paths().watch_log("editor").exists()


def test_open_refuses_when_ps_fails(standins):
    _configure(standins.app())
    (standins.bin / "ps").write_text("#!/bin/sh\nprintf 'fixture error' >&2\nexit 7\n")

    result = _open(standins)

    assert result.returncode == 1
    assert "Could not inspect application processes: fixture error." in result.stderr
    _assert_refused_before_service(standins)


@pytest.mark.parametrize("name", ["subdir/editor", "..", "", 17])
def test_open_refuses_an_invalid_executable_name_in_the_first_plist(standins, name):
    bundle = standins.app()
    (bundle / _INFO).write_bytes(plistlib.dumps({"CFBundleExecutable": name}))
    _configure(bundle, standins.app("Alternate"))

    result = _open(standins)

    assert result.returncode == 1
    assert "CFBundleExecutable must be a plain file name" in result.stderr
    _assert_refused_before_service(standins)


@pytest.mark.parametrize("damaged", ["malformed-plist", "broken-executable", "mode"])
def test_open_refuses_a_damaged_bundle(standins, damaged):
    bundle = standins.app()
    executable = bundle / _EXECUTABLE
    if damaged == "malformed-plist":
        (bundle / _INFO).write_text("broken plist")
    elif damaged == "broken-executable":
        executable.unlink()
        executable.symlink_to(bundle / "missing")
    else:
        executable.chmod(0o600)
    _configure(bundle)

    result = _open(standins)

    assert result.returncode == 1
    assert str(bundle) in result.stderr
    _assert_refused_before_service(standins)


@pytest.mark.parametrize("marker", ["identifier", "executable"])
def test_open_refuses_a_generated_launcher_as_the_bundle(standins, marker):
    bundle = standins.app(
        identifier=bundle_identifier("editor") if marker == "identifier" else None
    )
    if marker == "executable":
        (bundle / _EXECUTABLE).write_text(
            f"#!/bin/sh\n{command_marker('editor')}\nexit 91\n"
        )
    _configure(bundle)

    result = _open(standins)

    assert result.returncode == 1
    assert "points to a generated launcher" in result.stderr
    _assert_refused_before_service(standins)


def test_open_reports_missing_bundle_candidates(standins):
    _configure()

    result = _open(standins)

    assert result.returncode == 2
    assert "no bundle candidates" in result.stderr
    _assert_refused_before_service(standins)


def test_open_reports_every_bundle_candidate_without_a_plist(standins):
    first = standins.home / "First.app"
    second = standins.home / "Second.app"
    _configure(first, second)

    result = _open(standins)

    assert result.returncode == 1
    assert str(first) in result.stderr and str(second) in result.stderr
    _assert_refused_before_service(standins)


@pytest.mark.parametrize("part", ["bundle", _INFO, _EXECUTABLE])
def test_open_refuses_targets_resolving_outside_test_home(standins, tmp_path, part):
    bundle = standins.app()
    target = bundle if part == "bundle" else bundle / part
    outside = tmp_path / target.name
    target.rename(outside)
    target.symlink_to(outside)
    _configure(bundle)

    result = _open(standins)

    assert result.returncode == 86
    assert "inside test HOME" in result.stderr
    _assert_refused_before_service(standins)


def test_open_requires_macos_outside_test_mode(standins, monkeypatch, capsys):
    monkeypatch.setattr(sys, "platform", "linux")
    monkeypatch.delenv("LAUNCHVIATUNNEL_TEST")

    assert main(["open", "editor"]) == 1
    assert "requires macOS" in capsys.readouterr().err
    _assert_refused_before_service(standins)


@pytest.mark.parametrize("command", ["open", "launch-app", "launch-gateway"])
def test_open_refuses_a_changed_exit(standins, publish_ready, command):
    mode = "gateway" if command == "launch-gateway" else None
    config = _configure(standins.app(), watch=True, mode=mode)
    _install(config)
    publish_ready(config, digest=replace(config, hosts=("previous-server",)).digest)

    result = _open(standins, command=command)

    assert result.returncode == 1
    assert "settings changed" in result.stderr and "lvt apply" in result.stderr
    if command != "open":
        assert "not-applied" in resolve_paths().launch_log("editor").read_text()
    assert not standins.state.read().get("applications")
    assert not resolve_paths().watch_log("editor").exists()


@pytest.mark.parametrize("mode", [None, "gateway"])
def test_direct_launch_returns_the_application_exit_code(standins, publish_ready, mode):
    bundle = standins.app()
    (bundle / _EXECUTABLE).write_text("#!/bin/sh\nexit 37\n")
    config = _configure(bundle, mode=mode)
    if mode == "gateway":
        launcher = _apply_launcher(standins)
        argv = [launcher]
    else:
        _install(config)
        argv = [_LVT, "open", "editor"]
    publish_ready(config)

    result = subprocess.run(
        argv, env=standins.env, capture_output=True, text=True, timeout=8, check=False
    )

    assert result.returncode == 37
    assert not result.stdout and not result.stderr


def test_open_dispatches_watcher_in_own_session_and_appends_private_log(
    standins, publish_ready, watcher_dispatch
):
    config = _configure(standins.app(), watch=True)
    _install(config)
    publish_ready(config)
    alias, entrypoint, env = watcher_dispatch
    log = resolve_paths().watch_log("editor")
    log.parent.mkdir(parents=True, mode=0o700)
    log.write_text("earlier entry\n")
    log.chmod(0o644)

    launcher = standins.start([alias, "open", "editor"], env=env)
    (record,) = standins.wait_for(lambda state: state.get("applications"))
    output = standins.wait_for(
        lambda _: (
            lines
            if (lines := log.read_text().splitlines())[-1] == "watcher stderr"
            else None
        )
    )
    argv, pid, session, stdin = json.loads(output[1])

    assert output[0] == "earlier entry"
    assert argv == [str(entrypoint), "watch-update", "editor", str(launcher.pid)]
    assert pid == session and pid != launcher.pid == record["pid"]
    assert stdin == ""
    assert stat.S_IMODE(log.stat().st_mode) == 0o600


def test_process_uses_proxy_checks_the_exact_switch_and_handles_a_missing_pid(standins):
    standins.state.update(
        "processes",
        **{"241": {"comm": "", "args": "/Editor --proxy-server=http://127.0.0.1:8080"}},
    )

    assert process_uses_proxy(241, 8080)
    assert not process_uses_proxy(241, 808)
    assert not process_uses_proxy(242, 8080)
    assert [call["args"] for call in standins.state.read()["calls"]] == [
        ["-ww", "-o", "args=", "-p", pid] for pid in ("241", "241", "242")
    ]


@pytest.mark.parametrize("flags", ["chromium", "none"])
def test_native_launcher_requests_the_resolved_bundle_and_only_proxy_overrides(
    standins, publish_ready, flags
):
    paths = resolve_paths()
    bundle = standins.app()
    alias = bundle.with_name("Editor Alias.app")
    alias.symlink_to(bundle)
    config = _configure(
        standins.home / "Missing.app", alias, flags=flags, mode="native"
    )
    launcher = _apply_launcher(standins)
    socks_port, http_port = publish_ready(config)
    standins.state.update(
        "workspace",
        response={"bundle": str(alias), "executable": str(alias / _EXECUTABLE)},
    )
    arguments = [
        "--help",
        "--",
        "",
        "two words",
        "line\nbreak",
        "${literal}; 'quoted'",
        "é",
    ]
    process = standins.start(
        [launcher, *arguments], env=standins.env | {"CALLER_SENTINEL": "secret"}
    )
    assert process.wait(timeout=8) == 0
    state = standins.state.read()
    (application,) = state["applications"]
    (helper,) = [call for call in state["calls"] if call["program"] == "osascript"]
    assert application["pid"] not in (process.pid, helper["pid"])
    assert standins.state.alive(application["pid"])
    assert application["executable"] == str(bundle / _EXECUTABLE)
    assert "CALLER_SENTINEL" not in application["env"]
    http = f"http://127.0.0.1:{http_port}"
    socks = f"socks5h://127.0.0.1:{socks_port}"
    expected = {
        "HTTP_PROXY": http,
        "HTTPS_PROXY": http,
        "ALL_PROXY": socks,
        "NO_PROXY": "localhost,127.0.0.1,::1",
    }
    expected.update({name.lower(): value for name, value in expected.items()})
    expected.update(WS_PROXY=http, WSS_PROXY=http, NODE_USE_ENV_PROXY="1")
    switches = (
        [f"--proxy-server={http}", "--proxy-bypass-list=localhost;127.0.0.1;[::1]"]
        if flags == "chromium"
        else []
    )
    assert json.loads(helper["args"][-1]) == {
        "bundle": str(bundle),
        "environment": expected,
        "arguments": [*switches, *arguments],
    }
    assert application["args"] == [*switches, *arguments]
    assert expected.items() <= application["env"].items()
    duplicate = _open(standins, command="launch-app")
    assert duplicate.returncode == 1
    assert (
        "Quit the running application first" in paths.launch_log("editor").read_text()
    )
    assert standins.state.read()["applications"] == [application]
    assert not paths.watch_log("editor").exists()


@pytest.mark.parametrize("installed_mode", ["native", "gateway"])
@pytest.mark.parametrize("change_during_readiness", [False, True])
def test_installed_finder_entry_refuses_the_other_configured_mode(
    standins, publish_ready, installed_mode, change_during_readiness
):
    paths = resolve_paths()
    config = _configure(standins.app(), mode=installed_mode, watch=True)
    launcher = _apply_launcher(standins)
    source = paths.config.read_text()
    alternative = "gateway" if installed_mode == "native" else "native"
    changed = source.replace(
        f'launcher_mode = "{installed_mode}"', f'launcher_mode = "{alternative}"'
    )
    offset = len(standins.state.read()["calls"])
    if not change_during_readiness:
        paths.config.write_text(changed)
    process = standins.start(
        [launcher, "private argument"], stderr=subprocess.PIPE, text=True
    )
    if change_during_readiness:
        standins.wait_for(
            lambda state: any(
                call["program"] == "launchctl" for call in state["calls"][offset:]
            )
        )
        paths.config.write_text(changed)
        publish_ready(config)
    _, message = process.communicate(timeout=8)
    assert process.returncode == 1
    assert "different mode" in message and "Run lvt apply" in message
    assert "private argument" not in message
    assert paths.launch_log("editor").read_text() == message
    assert stat.S_IMODE(paths.launch_log("editor").stat().st_mode) == 0o600
    state = standins.state.read()
    calls = state["calls"][offset:]
    if change_during_readiness:
        assert [call["args"] for call in calls if call["program"] == "ps"] == [_PS_ARGS]
    else:
        assert calls == []
    assert not any(call["program"] == "osascript" for call in calls)
    assert not state.get("applications")
    assert not paths.watch_log("editor").exists()


def test_gateway_exec_failure_reaps_watcher_and_redacts_target_details(
    standins, publish_ready, monkeypatch, capsys
):
    bundle = standins.app("Private Editor")
    (bundle / "Contents/MacOS/Private Editor").write_text("#!/missing/interpreter\n")
    config = _configure(bundle, mode="gateway", watch=True)
    _install(config)
    publish_ready(config)
    processes = []

    def start(*args, **kwargs):
        process = start_process(*args, **kwargs)
        processes.append(process)
        return process

    monkeypatch.setattr(sys, "argv", [str(_LVT)])
    monkeypatch.setattr(
        importlib.import_module("launchviatunnel.launch.open"), "start_process", start
    )
    try:
        assert main(["launch-gateway", "editor", "private argument"]) == 1
        (watcher,) = processes
        assert watcher.poll() is not None
    finally:
        for process in processes:
            if process.poll() is None:
                terminate(process)
    stderr = capsys.readouterr().err
    log = resolve_paths().launch_log("editor")
    assert log.read_text() == stderr
    assert "Could not execute the selected application." in stderr
    assert "Private Editor" not in stderr and "private argument" not in stderr
    assert not standins.state.read().get("applications")


@pytest.mark.parametrize(
    "response",
    [
        {"reused": True},
        {"terminated": True},
        {"pid": -1},
        {"pid": 2147483647},
        {"bundle": None},
        {"bundle": "/different.app"},
        {"executable": "/another/program"},
    ],
)
def test_workspace_rejects_an_unverified_process_without_a_watcher(
    standins, publish_ready, response
):
    config = _configure(standins.app(), watch=True)
    _install(config)
    publish_ready(config)
    standins.state.update("workspace", response=response)
    result = _open(standins, "private argument", command="launch-app")
    assert result.returncode == 1
    paths = resolve_paths()
    log = paths.launch_log("editor")
    assert log.name == "launch.editor.log"
    assert stat.S_IMODE(log.stat().st_mode) == 0o600
    assert "workspace" in log.read_text() and "private argument" not in log.read_text()
    assert not paths.watch_log("editor").exists()
    assert not paths.watch_lock("editor").exists()


def test_workspace_failure_redacts_native_output_and_keeps_the_log_private(
    standins, publish_ready
):
    paths = resolve_paths()
    config = _configure(standins.app(), watch=True)
    _install(config)
    publish_ready(config)
    log = paths.launch_log("editor")
    log.parent.mkdir(parents=True)
    log.write_text("previous failure\n")
    log.chmod(0o644)
    standins.state.update("replies", osascript={"code": 1, "stderr": "sensitive error"})
    result = _open(standins, "private argument", command="launch-app")
    assert result.returncode == 1
    assert stat.S_IMODE(log.stat().st_mode) == 0o600
    assert log.read_text().startswith("previous failure\nThe workspace")
    assert "private argument" not in log.read_text()
    assert "sensitive error" not in log.read_text()
    assert not standins.state.read().get("applications")
    assert not paths.watch_log("editor").exists()


def test_workspace_reports_watcher_start_failure_after_opening(standins, publish_ready):
    paths = resolve_paths()
    config = _configure(standins.app(), watch=True)
    _install(config)
    publish_ready(config)
    paths.watch_log("editor").mkdir(parents=True)
    result = _open(standins, "private argument", command="launch-app")
    assert result.returncode == 1
    assert len(standins.state.read()["applications"]) == 1
    message = paths.launch_log("editor").read_text()
    assert "watcher failed to start" in message
    assert "private argument" not in message
    assert not paths.watch_lock("editor").exists()


@pytest.mark.parametrize("mode", ["native", "gateway"])
@pytest.mark.parametrize("missing", ["CFBundleIdentifier", "CFBundleVersion"])
def test_finder_warns_when_optional_build_metadata_is_missing(
    standins, publish_ready, mode, missing
):
    paths = resolve_paths()
    bundle = standins.app()
    info = plistlib.loads((bundle / _INFO).read_bytes())
    del info[missing]
    (bundle / _INFO).write_bytes(plistlib.dumps(info))
    config = _configure(bundle, watch=True, mode=mode)
    launcher = _apply_launcher(standins)
    publish_ready(config)
    process = standins.start([launcher])
    (app,) = standins.wait_for(lambda state: state.get("applications"))
    if mode == "gateway":
        assert process.pid == app["pid"]
    else:
        assert process.wait(timeout=8) == 0
    assert paths.launch_log("editor").read_text().splitlines() == [
        "Automatic reopening is unavailable. Check the bundle identifier and version."
    ]
    assert not paths.watch_log("editor").exists()
    assert not paths.watch_lock("editor").exists()


@pytest.mark.macos
def test_native_workspace_configuration_without_launching_an_app(standins):
    bundle = standins.app("Editor")
    request = {
        "bundle": str(bundle),
        "environment": {
            "HTTP_PROXY": "http://127.0.0.1:17880",
            "NO_PROXY": "localhost",
        },
        "arguments": ["", "--test", "two words", "${literal}", "é"],
    }
    with as_file(files("launchviatunnel").joinpath("data", "launch-app.js")) as script:
        result = run_program(
            [
                system_program("osascript"),
                "-l",
                "JavaScript",
                str(script),
                "inspect",
                json.dumps(request),
            ],
            timeout=15,
            capture_output=True,
        )
    assert result.returncode == 0, result.stderr
    response = json.loads(result.stdout)
    assert response["available"] is True
    assert request.items() <= response.items()
    for variant in ("fresh", "seen", "older", "exited"):
        for key in ("bundle", "executable"):
            path = Path(response[variant][key])
            assert path.is_absolute()
            response[variant][key] = str(path.resolve(strict=True))
    expected = {
        "pid": standins.state.read()["calls"][-1]["pid"],
        "bundle": request["bundle"],
        "executable": str(Path(request["bundle"]) / "Contents/MacOS/Editor"),
        "terminated": False,
        "reused": False,
    }
    assert response["fresh"] == expected
    assert response["seen"] == response["older"] == expected | {"reused": True}
    assert response["exited"] == expected | {"terminated": True}
