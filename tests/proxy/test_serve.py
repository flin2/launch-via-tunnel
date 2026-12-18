# SPDX-License-Identifier: GPL-3.0-or-later

import http.client
import json
import os
import shutil
import signal
import socket
import ssl
import subprocess
import sys
import time
from contextlib import closing
from pathlib import Path

import pytest

from launchviatunnel.config import load_config
from launchviatunnel.paths import resolve_paths
from launchviatunnel.proxy.state import read_state

_LOOPBACK = "127.0.0.1"
_LVT = Path(sys.executable).with_name("lvt")
_EXIT = "home"
_DIGEST = "LAUNCHVIATUNNEL_APPLIED_DIGEST"
_CHECK_EXECUTABLE = "LAUNCHVIATUNNEL_CHECK_EXECUTABLE"
_RETRY = "LAUNCHVIATUNNEL_LIMIT_RETRY_PAUSE"


@pytest.fixture
def configure(monkeypatch):
    monkeypatch.delenv(_DIGEST, raising=False)
    monkeypatch.delenv(_CHECK_EXECUTABLE, raising=False)
    monkeypatch.setenv(_RETRY, "10")
    monkeypatch.setenv("LAUNCHVIATUNNEL_LIMIT_TERMINATE", "0.15")
    paths = resolve_paths()
    paths.config_dir.mkdir(parents=True)
    with socket.socket() as http, socket.socket() as socks:
        http.bind((_LOOPBACK, 0))
        socks.bind((_LOOPBACK, 0))
        http_port = http.getsockname()[1]
        socks_port = socks.getsockname()[1]

    def write(*hosts, check=None, http_port=http_port, socks_port=socks_port):
        source = (
            f"[exit.{_EXIT}]\nhosts = {json.dumps(hosts)}\n"
            f"http_port = {http_port}\nsocks_port = {socks_port}\n"
        )
        if check is not None:
            source += f"check = {json.dumps(check)}\n"
        paths.config.write_text(source)
        return load_config(paths.config).require_exit(_EXIT)

    return write


def _start(standins, name=_EXIT, *, hup=signal.SIG_DFL, stderr=subprocess.PIPE):
    previous = signal.signal(signal.SIGHUP, hup)
    try:
        return standins.start(
            [_LVT, "serve", name],
            stdout=subprocess.PIPE,
            stderr=stderr,
            text=True,
        )
    finally:
        signal.signal(signal.SIGHUP, previous)


def _phase(process, phase, *, timeout=8):
    paths = resolve_paths()
    deadline = time.monotonic() + timeout
    while time.monotonic() < deadline:
        snapshot = read_state(paths, _EXIT)
        if snapshot is not None and snapshot["phase"] == phase:
            assert snapshot["service_pid"] == process.pid
            return snapshot
        if process.poll() is not None:
            pytest.fail(
                f"Service exited with {process.returncode}: {process.communicate()}"
            )
        time.sleep(0.01)
    pytest.fail(f"Service did not reach {phase!r}: {snapshot}")


def _stop(process, standins, signum=signal.SIGTERM):
    process.send_signal(signum)
    out, log = process.communicate(timeout=5)
    assert process.returncode == 0, log
    assert not out
    assert not resolve_paths().state_file(_EXIT).exists()
    for call in standins.state.read().get("calls", ()):
        with pytest.raises(ProcessLookupError):
            os.killpg(call["pid"], 0)
    return log


def _request(port, target, method="GET"):
    connection = http.client.HTTPConnection(_LOOPBACK, port, timeout=2)
    try:
        connection.request(method, target)
        response = connection.getresponse()
        return response.status, response.read()
    finally:
        connection.close()


def _assert_closed(port):
    with (
        pytest.raises(ConnectionRefusedError),
        socket.create_connection((_LOOPBACK, port), timeout=1),
    ):
        pass


def _forward_call(data):
    return next(
        (
            call
            for call in data.get("calls", ())
            if call["program"] == "ssh" and "-D" in call["args"]
        ),
        None,
    )


def test_waiting_then_recovers_on_same_pid(
    standins, configure, monkeypatch, http_origin
):
    monkeypatch.setenv(_RETRY, "0.25")
    config = configure("first", "second")
    standins.state.update("login", first={"code": 3}, second={"code": 4})
    process = _start(standins)
    waiting = _phase(process, "waiting")
    assert [(skip["host"], skip["reason"]) for skip in waiting["skipped"]] == [
        ("first", "login exited with code 3"),
        ("second", "login exited with code 4"),
    ]
    assert waiting["applied_digest"] == config.digest
    assert waiting["settings"] == config.settings
    assert waiting["host"] is waiting["ssh_pid"] is waiting["since"] is None
    assert _request(config.http_port, http_origin.url)[0] == 503
    assert not http_origin.requests
    _assert_closed(config.socks_port)

    standins.state.update("login", second={"code": 0})
    up = _phase(process, "up")
    assert up["host"] == "second"
    assert up["ssh_pid"] == _forward_call(standins.state.read())["pid"]
    assert up["since"].endswith("Z")
    assert _request(config.http_port, http_origin.url) == (
        200,
        b"hello from the origin\n",
    )
    assert len(http_origin.requests) == 1
    standins.state.update("socks", mode="refuse")
    assert _request(config.http_port, http_origin.url)[0] == 502
    assert len(http_origin.requests) == 1
    log = _stop(process, standins)
    assert "home: starting" in log and "home: waiting" in log and "home: up" in log
    _assert_closed(config.http_port)
    _assert_closed(config.socks_port)


def test_failover_keeps_listener_and_does_not_preempt(
    standins, configure, monkeypatch, http_origin
):
    monkeypatch.setenv(_RETRY, "1")
    config = configure("unavailable", "first", "second")
    standins.state.update("login", unavailable={"code": 1})
    process = _start(standins)
    first = _phase(process, "up")
    assert first["host"] == "first"
    assert [skip["host"] for skip in first["skipped"]] == ["unavailable"]
    # Accept a connection before failover and send its first request after failover.
    with socket.create_connection((_LOOPBACK, config.http_port), timeout=2) as client:
        standins.state.update("login", first={"code": 42})
        os.kill(first["ssh_pid"], signal.SIGTERM)
        waiting = _phase(process, "waiting")
        (loss,) = waiting["skipped"]
        assert loss["host"] == "first"
        assert "SSH forward exited with code" in loss["reason"]
        assert _request(config.http_port, http_origin.url)[0] == 503
        second = _phase(process, "up")
        assert second["host"] == "second" and second["ssh_pid"] != first["ssh_pid"]
        client.sendall(
            f"GET {http_origin.url} HTTP/1.1\r\nHost: {_LOOPBACK}\r\n\r\n".encode()
        )
        response = http.client.HTTPResponse(client)
        response.begin()
        assert response.status == 200
        assert response.read() == b"hello from the origin\n"
        response.close()

    calls = standins.state.read()["calls"]
    standins.state.update("login", first={"code": 0})
    time.sleep(1.15)
    assert _phase(process, "up")["ssh_pid"] == second["ssh_pid"]
    assert standins.state.read()["calls"] == calls
    _stop(process, standins)


@pytest.mark.parametrize("signum", [signal.SIGTERM, signal.SIGINT])
def test_stop_while_waiting(standins, configure, signum):
    config = configure("first")
    standins.state.update("login", first={"code": 1})
    process = _start(standins)
    _phase(process, "waiting")
    _stop(process, standins, signum)
    _assert_closed(config.http_port)
    _assert_closed(config.socks_port)


@pytest.mark.parametrize("signum", [signal.SIGTERM, signal.SIGINT, signal.SIGHUP])
def test_stop_with_forward_and_clients(standins, configure, http_origin, signum):
    config = configure("first")
    standins.state.update("socks", ignore_term=True)
    process = _start(standins)
    _phase(process, "up")
    with (
        socket.create_connection((_LOOPBACK, config.http_port), timeout=2) as idle,
        socket.create_connection((_LOOPBACK, config.http_port), timeout=2) as tunnel,
        tunnel.makefile("rb") as reply,
    ):
        target = f"{_LOOPBACK}:{http_origin.port}"
        tunnel.sendall(f"CONNECT {target} HTTP/1.1\r\nHost: {target}\r\n\r\n".encode())
        assert reply.readline().split()[1] == b"200"
        for line in reply:
            if line == b"\r\n":
                break
        else:
            pytest.fail("Incomplete CONNECT response")
        _stop(process, standins, signum)
        assert not idle.recv(1)
        assert not reply.read(1)
    _assert_closed(config.http_port)
    _assert_closed(config.socks_port)


def test_nohup_service_fails_over_after_log_reader_closes(
    standins, configure, monkeypatch, http_origin
):
    monkeypatch.setenv(_RETRY, "0.25")
    config = configure("first", "second")
    reader, writer = os.pipe()
    with os.fdopen(reader, "rb"), os.fdopen(writer, "wb") as log:
        process = _start(standins, hup=signal.SIG_IGN, stderr=log)
        first = _phase(process, "up")
    process.send_signal(signal.SIGHUP)
    standins.state.update("login", first={"code": 1})
    os.kill(first["ssh_pid"], signal.SIGTERM)
    _phase(process, "waiting")
    assert _phase(process, "up")["host"] == "second"
    assert _request(config.http_port, http_origin.url)[0] == 200
    _stop(process, standins)


@pytest.mark.parametrize(
    ("stage", "signum"),
    [("check", signal.SIGTERM), ("login", signal.SIGINT), ("forward", signal.SIGTERM)],
)
def test_stop_during_selection(standins, configure, http_origin, stage, signum):
    config = configure("first", check=["check", "{host}"] if stage == "check" else None)
    if stage in ("check", "login"):
        standins.state.update(stage, first={"delay": 60})
        program = "check" if stage == "check" else "ssh"
    else:
        standins.state.update("socks", listen=False, ignore_term=True)
        program = "lsof"
    process = _start(standins)
    standins.wait_for(
        lambda data: any(call["program"] == program for call in data.get("calls", ()))
    )
    _phase(process, "starting")
    assert _request(config.http_port, http_origin.url)[0] == 503
    _stop(process, standins, signum)
    _assert_closed(config.http_port)
    _assert_closed(config.socks_port)


def test_stale_missing_check_still_answers_503(
    standins, configure, monkeypatch, http_origin
):
    config = configure("first", check=["missing-check-executable", "{host}"])
    applied = "0" * 64
    monkeypatch.setenv(_DIGEST, applied)
    process = _start(standins)
    stale = _phase(process, "stale")
    assert stale["applied_digest"] == applied
    assert stale["settings"] == config.settings
    assert stale["check_executable"] is stale["ssh_pid"] is None
    assert _request(config.http_port, http_origin.url)[0] == 503
    assert (
        _request(config.http_port, f"{_LOOPBACK}:{http_origin.port}", "CONNECT")[0]
        == 503
    )
    assert "lvt apply" in _stop(process, standins)
    assert not standins.state.read().get("calls")
    assert not http_origin.requests
    _assert_closed(config.socks_port)


@pytest.mark.parametrize("applied", [False, True])
def test_records_and_runs_check_executable(standins, configure, monkeypatch, applied):
    config = configure("first", check=["check", "{host}"])
    executable = standins.bin / "check"
    if applied:
        executable = shutil.move(executable, standins.home / "applied-check")
        monkeypatch.setenv(_DIGEST, config.digest)
        monkeypatch.setenv(_CHECK_EXECUTABLE, str(executable))
    standins.state.update("check", first={"code": 7, "stdout": "check output\n"})
    process = _start(standins)
    waiting = _phase(process, "waiting")
    assert waiting["check_executable"] == str(executable)
    assert waiting["skipped"][0]["reason"] == "check exited with code 7"
    assert "check output" in _stop(process, standins)


def test_unknown_exit_is_usage_error(standins, configure):
    configure("first")
    process = _start(standins, "unknown")
    out, err = process.communicate(timeout=5)
    assert process.returncode == 2
    assert not out and "Unknown exit 'unknown'" in err


def test_busy_http_port_exits_one(standins, configure):
    with socket.socket() as rival:
        rival.bind((_LOOPBACK, 0))
        rival.listen()
        configure("first", http_port=rival.getsockname()[1])
        process = _start(standins)
        out, err = process.communicate(timeout=5)
    assert process.returncode == 1
    assert not out and "HTTP port" in err and "is in use" in err
    assert not resolve_paths().state_file(_EXIT).exists()
    assert not standins.state.read().get("calls")


@pytest.mark.parametrize("late", [False, True])
def test_busy_socks_port_never_routes(standins, configure, http_origin, late):
    with socket.socket() as rival:
        if late:
            config = configure("first", "second")
            standins.state.update("socks", listen=False)
            process = _start(standins)
            standins.wait_for(
                lambda data: any(
                    call["program"] == "lsof" for call in data.get("calls", ())
                )
            )
            rival.bind((_LOOPBACK, config.socks_port))
            rival.listen()
            assert _request(config.http_port, http_origin.url)[0] == 503
            standins.state.update("socks", listen=True)
        else:
            rival.bind((_LOOPBACK, 0))
            rival.listen()
            config = configure("first", "second", socks_port=rival.getsockname()[1])
            process = _start(standins)
        waiting = _phase(process, "waiting")
        (skip,) = waiting["skipped"]
        assert skip["host"] is None
        assert f"SOCKS port {_LOOPBACK}:{config.socks_port} is in use" in skip["reason"]
        assert waiting["ssh_pid"] is None
        assert _request(config.http_port, http_origin.url)[0] == 503
        assert not http_origin.requests
        rival.setblocking(False)
        with pytest.raises(BlockingIOError):
            rival.accept()
        ssh_calls = [
            call["args"][-1]
            for call in standins.state.read().get("calls", ())
            if call["program"] == "ssh"
        ]
        assert ssh_calls == (["true", "first"] if late else [])
        assert "home: up" not in _stop(process, standins)


@pytest.mark.sshd
def test_real_ssh_https_then_server_outage(
    standins, sshd, real_lsof, configure, https_origin
):
    config = configure(sshd)
    process = _start(standins)
    up = _phase(process, "up")
    with closing(
        http.client.HTTPSConnection(
            _LOOPBACK,
            config.http_port,
            timeout=5,
            context=ssl.create_default_context(cafile=https_origin.cert),
        )
    ) as connection:
        connection.set_tunnel(_LOOPBACK, https_origin.port)
        connection.request("GET", "/through-ssh")
        response = connection.getresponse()
        assert response.status == 200
        assert response.read() == b"hello from the origin\n"
    assert [request["path"] for request in https_origin.requests] == ["/through-ssh"]
    events = standins.state.read()
    assert events["real"]["lsof"] == real_lsof
    assert "lsof" in events["real_programs"]
    assert any(
        call["pid"] == up["ssh_pid"]
        and call["args"][1:3] == ["-F", str(standins.ssh_config)]
        for call in events["execs"]
    )

    standins.stop_sshd()
    _assert_closed(standins.ssh_port)
    _phase(process, "waiting")
    target = f"{_LOOPBACK}:{https_origin.port}"
    assert _request(config.http_port, target, "CONNECT")[0] == 503
    _stop(process, standins)
    _assert_closed(config.http_port)
    _assert_closed(config.socks_port)
