# SPDX-License-Identifier: GPL-3.0-or-later

import json
import os
import plistlib
import socket
import subprocess
import sys
import time
from pathlib import Path

import pytest

from launchviatunnel.config import load_config
from launchviatunnel.names import exit_label
from launchviatunnel.paths import resolve_paths
from launchviatunnel.proxy.state import read_state, write_state
from launchviatunnel.service.definition import render_definition
from launchviatunnel.service.launchd import ensure_ready

_LVT = Path(sys.executable).with_name("lvt")
_LOOPBACK = "127.0.0.1"
_APPLIED_DIGEST = "LAUNCHVIATUNNEL_APPLIED_DIGEST"


@pytest.fixture
def config(monkeypatch):
    monkeypatch.delenv(_APPLIED_DIGEST, raising=False)
    monkeypatch.setenv("LAUNCHVIATUNNEL_LIMIT_READY_WAIT", "5")
    monkeypatch.setenv("LAUNCHVIATUNNEL_LIMIT_RETRY_PAUSE", "10")
    monkeypatch.setenv("LAUNCHVIATUNNEL_LIMIT_TERMINATE", "0.15")
    paths = resolve_paths()
    paths.config_dir.mkdir(parents=True)

    def write(*hosts, ports=(17881, 17880), other_exit=False):
        socks_port, http_port = ports
        source = (
            f"[exit.home]\nhosts = {json.dumps(hosts)}\n"
            f"socks_port = {socks_port}\nhttp_port = {http_port}\n"
        )
        if other_exit:
            source += '[exit.office]\nhosts = ["third"]\nsocks_port = 17883\nhttp_port = 17882\n'
        paths.config.write_text(source)
        return load_config(paths.config).require_exit("home")

    return write


@pytest.fixture
def ports():
    with socket.socket() as socks, socket.socket() as http:
        socks.bind((_LOOPBACK, 0))
        http.bind((_LOOPBACK, 0))
        return socks.getsockname()[1], http.getsockname()[1]


def _install(config, name="home"):
    paths = resolve_paths()
    definition = paths.launch_agent(name)
    definition.parent.mkdir(parents=True, exist_ok=True)
    definition.write_bytes(render_definition(paths, name, config, lvt=_LVT))
    return definition


def _calls(standins):
    return [
        call["args"]
        for call in standins.state.read().get("calls", ())
        if call["program"] == "launchctl"
    ]


def _target(name="home"):
    return f"gui/{os.getuid()}/{exit_label(name)}"


def _set_loaded(standins, name="home", *, unload_polls=0):
    standins.state.update(
        "agents", **{_target(name): {"loaded": True, "unload_polls": unload_polls}}
    )


def _proxy(standins, action, *names):
    return subprocess.run(
        [_LVT, "proxy", action, *names],
        env=standins.env,
        check=False,
        capture_output=True,
        text=True,
        timeout=12,
    )


def _start_serve(standins, *, env=None):
    return standins.start(
        [_LVT, "serve", "home"],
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


@pytest.mark.parametrize("action", ("start", "stop", "restart"))
def test_requires_macos_outside_test_mode(standins, action):
    if sys.platform == "darwin":
        pytest.skip("requires a non-macOS host")
    # The subprocess uses the fixture home with the production platform gate.
    env = standins.env
    del env["LAUNCHVIATUNNEL_TEST"]
    result = subprocess.run(
        [_LVT, "proxy", action],
        env=env,
        check=False,
        capture_output=True,
        text=True,
        timeout=5,
    )
    assert result.returncode == 1
    assert "requires macOS" in result.stderr
    assert not _calls(standins)


def test_start_requires_a_marked_definition(standins, config):
    configured = config("first")
    result = _proxy(standins, "start", "home")
    assert result.returncode == 1
    assert "home" in result.stderr and "lvt apply" in result.stderr
    assert not _calls(standins)

    definition = _install(configured)
    definition.write_bytes(plistlib.dumps({"Label": "example.other"}))
    result = _proxy(standins, "start", "home")
    assert result.returncode == 1
    assert str(definition) in result.stderr and "mark" in result.stderr
    assert not _calls(standins)


def test_stop_waits_and_leaves_state_to_the_service(standins, config):
    configured = config("first")
    _install(configured)
    _set_loaded(standins, unload_polls=2)
    paths = resolve_paths()
    write_state(
        paths, "home", configured, applied_digest=configured.digest, phase="waiting"
    )
    state_file = paths.state_file("home")
    recorded = state_file.read_bytes()

    result = _proxy(standins, "stop", "home")
    assert result.returncode == 0, result.stderr
    assert _calls(standins) == [
        ["print", _target()],
        ["bootout", _target()],
        *([["print", _target()]] * 3),
    ]
    assert state_file.read_bytes() == recorded
    assert paths.launch_agent("home").is_file()


def test_stop_unloaded_checks_all_configured_exits(standins, config):
    config("first", other_exit=True)
    result = _proxy(standins, "stop")
    assert result.returncode == 0, result.stderr
    assert _calls(standins) == [["print", _target()], ["print", _target("office")]]


def test_unload_timeout_keeps_processing_other_exits(standins, config, monkeypatch):
    config("first", other_exit=True)
    _set_loaded(standins, unload_polls=-1)
    _set_loaded(standins, "office")
    monkeypatch.setenv("LAUNCHVIATUNNEL_LIMIT_UNLOAD_WAIT", "0.8")

    result = _proxy(standins, "stop")
    assert result.returncode == 1
    assert f"waiting for {exit_label('home')} to unload" in result.stderr
    calls = _calls(standins)
    assert calls[:3] == [
        ["print", _target()],
        ["bootout", _target()],
        ["print", _target()],
    ]
    assert calls[-3:] == [
        ["print", _target("office")],
        ["bootout", _target("office")],
        ["print", _target("office")],
    ]


def test_start_reports_failures_for_each_configured_exit(standins, config, monkeypatch):
    config("first", other_exit=True)
    paths = resolve_paths()
    office = load_config(paths.config).require_exit("office")
    definition = _install(office, "office")
    monkeypatch.setenv("LAUNCHVIATUNNEL_LIMIT_READY_WAIT", "0.15")

    result = _proxy(standins, "start")
    assert result.returncode == 1
    assert f"No installed service definition for {exit_label('home')}" in result.stderr
    assert "office: timed out waiting" in result.stderr
    assert _calls(standins)[-1] == ["bootstrap", f"gui/{os.getuid()}", str(definition)]


@pytest.mark.parametrize("action", ("start", "restart"))
def test_start_and_restart_wait_for_up(standins, config, ports, action):
    definition = _install(config("first", ports=ports))
    calls = []
    if action == "restart":
        _set_loaded(standins, unload_polls=2)
        calls = [
            ["print", _target()],
            ["bootout", _target()],
            *([["print", _target()]] * 3),
        ]
    command = standins.start(
        [_LVT, "proxy", action, "home"],
        stdout=subprocess.PIPE,
        stderr=subprocess.PIPE,
        text=True,
    )
    bootstrap = ["bootstrap", f"gui/{os.getuid()}", str(definition)]
    standins.wait_for(
        lambda state: state.get("agents", {}).get(_target(), {}).get("plist_sha256")
    )
    assert command.poll() is None
    service = _start_serve(standins)

    _, error = command.communicate(timeout=8)
    assert command.returncode == 0, error
    _phase(service, "up")
    assert _calls(standins) == [
        *calls,
        ["print", _target()],
        ["enable", _target()],
        bootstrap,
    ]


def test_start_uses_running_ports_after_config_edit(standins, config, ports):
    _install(config("first", ports=ports))
    _set_loaded(standins)
    service = _start_serve(standins)
    _phase(service, "up")
    with socket.socket() as reserved:
        reserved.bind((_LOOPBACK, 0))
        config("first", ports=(ports[0], reserved.getsockname()[1]))

        result = _proxy(standins, "start", "home")
    assert result.returncode == 0, result.stderr
    assert _calls(standins) == [["print", _target()]]


def test_readiness_timeout_reports_all_host_skips(standins, config, ports, monkeypatch):
    _install(config("first", "second", ports=ports))
    monkeypatch.setenv("LAUNCHVIATUNNEL_LIMIT_READY_WAIT", "0.6")
    standins.state.update("login", first={"code": 3}, second={"code": 4})
    service = _start_serve(standins)
    _phase(service, "waiting")

    result = _proxy(standins, "start", "home")
    assert result.returncode == 1
    assert "phase waiting" in result.stderr
    assert "first: login exited with code 3" in result.stderr
    assert "second: login exited with code 4" in result.stderr


def test_stale_state_returns_to_launcher_but_proxy_start_refuses(
    standins, config, ports
):
    _install(config("first", ports=ports))
    service = _start_serve(
        standins, env=standins.env | {_APPLIED_DIGEST: "other-digest"}
    )
    _phase(service, "stale")
    assert ensure_ready(resolve_paths(), "home")["phase"] == "stale"

    result = _proxy(standins, "start", "home")
    assert result.returncode == 1
    assert "stale" in result.stderr and "lvt apply" in result.stderr
