# SPDX-License-Identifier: GPL-3.0-or-later

import json
import os
import plistlib
import signal
import socket
import subprocess
import sys
import time
from dataclasses import replace
from pathlib import Path

import pytest

from launchviatunnel.config import load_config
from launchviatunnel.launch.env import shell_exports
from launchviatunnel.names import exit_label
from launchviatunnel.paths import resolve_paths
from launchviatunnel.proxy.state import read_state, write_state
from launchviatunnel.run import terminate
from launchviatunnel.service.definition import render_definition

_LVT = Path(sys.executable).with_name("lvt")
_LOOPBACK = "127.0.0.1"
_DIGEST = "LAUNCHVIATUNNEL_APPLIED_DIGEST"


@pytest.fixture
def configure(monkeypatch):
    monkeypatch.delenv(_DIGEST, raising=False)
    monkeypatch.delenv("LAUNCHVIATUNNEL_CHECK_EXECUTABLE", raising=False)
    monkeypatch.setenv("LAUNCHVIATUNNEL_LIMIT_READY_WAIT", "5")
    monkeypatch.setenv("LAUNCHVIATUNNEL_LIMIT_RETRY_PAUSE", "10")
    monkeypatch.setenv("LAUNCHVIATUNNEL_LIMIT_TERMINATE", "0.15")
    paths = resolve_paths()
    paths.config_dir.mkdir(parents=True)

    def write(*hosts, ports=(17881, 17880), check=None, other_exit=False):
        socks_port, http_port = ports
        source = (
            f"[exit.home]\nhosts = {json.dumps(hosts)}\n"
            f"socks_port = {socks_port}\nhttp_port = {http_port}\n"
        )
        if check is not None:
            source += f"check = {json.dumps(check)}\n"
        if other_exit:
            source += '[exit.office]\nhosts = ["server-vm"]\nsocks_port = 17883\nhttp_port = 17882\n'
        paths.config.write_text(source)
        return load_config(paths.config).require_exit("home")

    return write


@pytest.fixture
def ports():
    with socket.socket() as socks, socket.socket() as http:
        socks.bind((_LOOPBACK, 0))
        http.bind((_LOOPBACK, 0))
        return socks.getsockname()[1], http.getsockname()[1]


def _env_values(socks_port, http_port):
    http = f"http://{_LOOPBACK}:{http_port}"
    socks = f"socks5h://{_LOOPBACK}:{socks_port}"
    bypass = "localhost,127.0.0.1,::1"
    return {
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
    }


def _invocation(standins, *args, env=None):
    return subprocess.run(
        [_LVT, *args],
        env=standins.env if env is None else env,
        check=False,
        capture_output=True,
        text=True,
        timeout=10,
    )


def _start(standins, *args, env=None):
    return standins.start(
        [_LVT, *args],
        env=env,
        stdout=subprocess.PIPE,
        stderr=subprocess.PIPE,
        text=True,
    )


def _phase(process, phase):
    paths = resolve_paths()
    deadline = time.monotonic() + 5
    while time.monotonic() < deadline:
        state = read_state(paths, "home")
        if state is not None and state["phase"] == phase:
            assert state["service_pid"] == process.pid
            return state
        if process.poll() is not None:
            pytest.fail(
                f"Service exited with {process.returncode}: {process.communicate()}"
            )
        time.sleep(0.02)
    pytest.fail(f"Service did not reach {phase!r}")


def _install(config, standins):
    paths = resolve_paths()
    definition = paths.launch_agent("home")
    definition.parent.mkdir(parents=True, exist_ok=True)
    executable = standins.bin / "check" if config.check is not None else None
    definition.write_bytes(
        render_definition(paths, "home", config, lvt=_LVT, check_executable=executable)
    )
    return definition


def _target():
    return f"gui/{os.getuid()}/{exit_label('home')}"


def _launchctl_calls(standins):
    return [
        call["args"]
        for call in standins.state.read().get("calls", ())
        if call["program"] == "launchctl"
    ]


def _wait_for_bootstrap(standins):
    standins.wait_for(
        lambda state: state.get("agents", {}).get(_target(), {}).get("plist_sha256")
    )


def test_env_exports_running_ports_in_order_and_values_are_shell_safe(
    standins, configure
):
    configured = configure("server")
    running = replace(configured, socks_port=32111, http_port=32112)
    write_state(
        resolve_paths(), "home", running, applied_digest=configured.digest, phase="up"
    )

    result = _invocation(standins, "env", "--exit", "home")
    expected = _env_values(running.socks_port, running.http_port)
    assert result.returncode == 0, result.stderr
    assert result.stdout == "".join(
        f"export {key}={value}\n" for key, value in expected.items()
    )
    assert not result.stderr
    assert not _launchctl_calls(standins)

    expected["LVT_SPACED_VALUE"] = "a space and a '$ sign"
    exports = standins.home / "exports.sh"
    exports.write_text(
        result.stdout
        + shell_exports({"LVT_SPACED_VALUE": expected["LVT_SPACED_VALUE"]})
    )
    shell = subprocess.run(
        ["/bin/sh", "-c", '. "$1"; exec env', "sh", exports],
        env=standins.env,
        capture_output=True,
        text=True,
        check=True,
        timeout=5,
    )
    assert (
        expected.items()
        <= dict(
            line.split("=", 1) for line in shell.stdout.splitlines() if "=" in line
        ).items()
    )


def test_exec_bootstraps_once_replaces_process_and_overlays_environment(
    standins, configure, ports
):
    definition = _install(configure("server", ports=ports), standins)
    executable = standins.bin / "return-status"
    executable.write_text('#!/bin/sh\nprintf "%s\\n" "$$" "$@"\nexit 37\n')
    executable.chmod(0o700)
    context = standins.env | {"LVT_CALLER_VALUE": "caller value", "HTTP_PROXY": "old"}
    arguments = ("--flag", "", "two words", '${not_evaluated}; "quoted"')

    launcher = _start(standins, "exec", "--", executable.name, *arguments, env=context)
    _wait_for_bootstrap(standins)
    assert launcher.poll() is None
    service = _start(standins, "serve", "home")
    _phase(service, "up")
    output, error = launcher.communicate(timeout=8)
    assert launcher.returncode == 37, error
    assert output.splitlines() == [str(launcher.pid), *arguments]

    result = _invocation(standins, "exec", "--", "env", env=context)
    assert result.returncode == 0, result.stderr
    expected = _env_values(*ports) | {"LVT_CALLER_VALUE": "caller value"}
    assert (
        expected.items()
        <= dict(
            line.split("=", 1) for line in result.stdout.splitlines() if "=" in line
        ).items()
    )
    assert _launchctl_calls(standins) == [
        ["print", _target()],
        ["enable", _target()],
        ["bootstrap", f"gui/{os.getuid()}", str(definition)],
        ["print", _target()],
    ]
    shell = _invocation(standins, "exec", "--", "sh", "-c", 'printf %s "$0"')
    assert shell.returncode == 0, shell.stderr
    assert shell.stdout == "sh"

    missing = _invocation(standins, "exec", "--", "lvt-missing-fixture-program")
    assert missing.returncode == 1
    assert "lvt-missing-fixture-program" in missing.stderr


def test_exec_child_terminates_on_sigpipe(standins, configure, ports):
    _install(configure("server", ports=ports), standins)
    standins.state.update("agents", **{_target(): {"loaded": True}})
    service = _start(standins, "serve", "home")
    _phase(service, "up")

    result = _invocation(
        standins, "exec", "--", "/bin/sh", "-c", "kill -PIPE $$; echo survived"
    )
    assert result.returncode == -signal.SIGPIPE, result.stderr
    assert result.stdout == ""


@pytest.mark.parametrize("command", ("env", "exec"))
def test_exit_selection_reports_absent_required_and_unknown(
    standins, configure, command
):
    suffix = ("--", "env") if command == "exec" else ()
    configure("server", other_exit=True)
    absent = _invocation(standins, command, *suffix)
    assert absent.returncode == 2
    assert not absent.stdout
    assert "--exit EXIT" in absent.stderr

    unknown = _invocation(standins, command, "--exit", "elsewhere", *suffix)
    assert unknown.returncode == 2
    assert not unknown.stdout
    assert "Unknown exit 'elsewhere'" in unknown.stderr

    resolve_paths().config.write_text("")
    no_exits = _invocation(standins, command, *suffix)
    assert no_exits.returncode == 2
    assert not no_exits.stdout
    assert "No exit is configured" in no_exits.stderr
    assert not _launchctl_calls(standins)


def test_exec_without_installed_definition_does_not_call_launchctl(standins, configure):
    configure("server")
    result = _invocation(standins, "exec", "--", "env")
    assert result.returncode == 1
    assert not result.stdout
    assert "lvt apply" in result.stderr
    assert not _launchctl_calls(standins)


def test_env_ignores_dead_state_before_comparing_configuration(standins, configure):
    configured = configure("server")
    paths = resolve_paths()
    missing = _invocation(standins, "env")
    assert missing.returncode == 1
    assert not missing.stdout
    assert "lvt proxy start home" in missing.stderr

    dead = standins.start([sys.executable, "-c", "pass"])
    assert dead.wait(timeout=5) == 0
    write_state(paths, "home", configured, applied_digest="old", phase="stale")
    record = paths.state_file("home")
    data = json.loads(record.read_text())
    record.write_text(json.dumps(data | {"service_pid": dead.pid}))
    result = _invocation(standins, "env")
    assert result.returncode == 1
    assert not result.stdout
    assert "lvt proxy start home" in result.stderr
    assert not _launchctl_calls(standins)


def test_host_edit_refuses_exec_and_env(standins, configure, ports):
    _install(configure("server", ports=ports), standins)
    service = _start(standins, "serve", "home")
    _phase(service, "up")
    standins.state.update("agents", **{_target(): {"loaded": True}})
    configure("server-vm", ports=ports)
    for command in (("env",), ("exec", "--", "env")):
        result = _invocation(standins, *command)
        assert result.returncode == 1
        assert not result.stdout
        assert "settings changed" in result.stderr
        assert "lvt apply" in result.stderr
    assert _launchctl_calls(standins) == [["print", _target()]]


def test_check_edit_after_stop_refuses_stale_service(standins, configure, ports):
    initial_check = ("check", "{host}")
    definition = _install(
        configure("server", ports=ports, check=initial_check), standins
    )
    agent_environment = plistlib.loads(definition.read_bytes())["EnvironmentVariables"]
    env = standins.env | agent_environment
    standins.state.update("agents", **{_target(): {"loaded": True}})
    service = _start(standins, "serve", "home", env=env)
    _phase(service, "up")
    stopped = _invocation(standins, "proxy", "stop", "home")
    assert stopped.returncode == 0, stopped.stderr
    terminate(service)

    configure("server", ports=ports, check=("check", "--changed", "{host}"))
    launcher = _start(standins, "exec", "--", "env")
    _wait_for_bootstrap(standins)
    restarted = _start(standins, "serve", "home", env=env)
    _phase(restarted, "stale")
    output, error = launcher.communicate(timeout=8)
    assert launcher.returncode == 1
    assert not output
    assert "stale" in error and "lvt apply" in error

    configure("server", ports=ports, check=initial_check)
    restored = _invocation(standins, "env")
    assert restored.returncode == 1
    assert not restored.stdout
    assert "stale" in restored.stderr and "lvt apply" in restored.stderr


def test_edit_during_readiness_wait_uses_fresh_digest(
    standins, configure, ports, monkeypatch
):
    check = ("check", "{host}")
    _install(configure("server", ports=ports, check=check), standins)
    monkeypatch.setenv("LAUNCHVIATUNNEL_LIMIT_RETRY_PAUSE", "0.25")
    standins.state.update("check", server={"code": 1})
    service = _start(standins, "serve", "home")
    _phase(service, "waiting")

    launcher = _start(standins, "exec", "--", "env")
    _wait_for_bootstrap(standins)
    configure("server-vm", ports=ports, check=check)
    standins.state.update("check", server={"code": 0})
    output, error = launcher.communicate(timeout=8)
    assert launcher.returncode == 1
    assert not output
    assert "settings changed" in error and "lvt apply" in error


def test_exec_timeout_names_all_host_skips(standins, configure, ports, monkeypatch):
    _install(
        configure("server", "server-vm", ports=ports, check=("check", "{host}")),
        standins,
    )
    monkeypatch.setenv("LAUNCHVIATUNNEL_LIMIT_READY_WAIT", "0.5")
    standins.state.update("check", server={"code": 3})
    standins.state.update("login", **{"server-vm": {"code": 4}})
    service = _start(standins, "serve", "home")
    _phase(service, "waiting")

    result = _invocation(standins, "exec", "--", "env")
    assert result.returncode == 1
    assert not result.stdout
    assert "timed out" in result.stderr and "phase waiting" in result.stderr
    assert "server: check exited with code 3" in result.stderr
    assert "server-vm: login exited with code 4" in result.stderr


def test_env_refuses_waiting_service_even_with_matching_digest(standins, configure):
    with socket.socket() as busy, socket.socket() as http:
        busy.bind((_LOOPBACK, 0))
        busy.listen()
        http.bind((_LOOPBACK, 0))
        ports = busy.getsockname()[1], http.getsockname()[1]
        configured = configure("server", ports=ports)
        http.close()
        service = _start(standins, "serve", "home")
        state = _phase(service, "waiting")
        assert state["applied_digest"] == configured.digest

        result = _invocation(standins, "env")
        assert result.returncode == 1
        assert not result.stdout
        assert "phase waiting" in result.stderr
        assert state["skipped"] and state["skipped"][0]["reason"] in result.stderr

        configure("server-vm", ports=ports)
        changed = _invocation(standins, "env")
        assert changed.returncode == 1
        assert not changed.stdout
        assert "lvt apply" in changed.stderr
        assert "phase waiting" not in changed.stderr
        assert not _launchctl_calls(standins)


@pytest.mark.skipif(sys.platform == "darwin", reason="requires a non-macOS host")
def test_exec_uses_foreground_service_outside_test_switch(standins, configure, ports):
    configure("server", ports=ports)
    context = standins.env
    del context["LAUNCHVIATUNNEL_TEST"]
    missing = _invocation(standins, "exec", "--", "env", env=context)
    assert missing.returncode == 1
    assert "starting a service requires macOS" in missing.stderr

    service = _start(standins, "serve", "home")
    _phase(service, "up")
    result = _invocation(standins, "exec", "--", "env", env=context)
    assert result.returncode == 0, result.stderr
    assert f"HTTP_PROXY=http://{_LOOPBACK}:{ports[1]}" in result.stdout
    assert not _launchctl_calls(standins)
