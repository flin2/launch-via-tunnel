# SPDX-License-Identifier: GPL-3.0-or-later

import asyncio
import os
import shutil
import socket
import sys
from datetime import datetime

import pytest

from launchviatunnel.config import ExitConfig
from launchviatunnel.proxy.select import resolve_check_executable, select_host
from launchviatunnel.proxy.tunnel import check_port_free, start_forward
from launchviatunnel.run import terminate

_LOOPBACK = "127.0.0.1"
_OVERRIDE = "LAUNCHVIATUNNEL_CHECK_EXECUTABLE"
_LOGIN_OPTIONS = [
    "-T",
    "-S",
    "none",
    "-o",
    "ControlMaster=no",
    "-o",
    "ControlPersist=no",
    "-o",
    "BatchMode=yes",
    "-o",
    "ConnectTimeout=5",
    "-o",
    "ServerAliveInterval=15",
    "-o",
    "ServerAliveCountMax=2",
    "-o",
    "ForwardAgent=no",
    "-o",
    "ForkAfterAuthentication=no",
    "--",
]


@pytest.fixture
def make_config(monkeypatch):
    monkeypatch.delenv(_OVERRIDE, raising=False)
    with socket.socket() as reservation:
        reservation.bind((_LOOPBACK, 0))
        port = reservation.getsockname()[1]

    def config(*hosts, check=("check", "{host}")):
        return ExitConfig("ssh", hosts, check, port, 17880)

    return config


def _calls(standins, *programs):
    return [
        (call["program"], call["args"])
        for call in standins.state.read().get("calls", ())
        if call["program"] in programs
    ]


def _login(host):
    return ("ssh", [*_LOGIN_OPTIONS, host, "true"])


def _skips(result):
    for skip in result.skipped:
        datetime.strptime(skip["at"], "%Y-%m-%dT%H:%M:%SZ")
    return [(skip["host"], skip["reason"]) for skip in result.skipped]


def test_ordered_checks_and_logins_stop_at_the_first_owned_forward(
    standins, make_config, capfd
):
    host = "-f"
    config = make_config(
        "bad-check",
        "bad-login",
        host,
        "later",
        check=("check", "{host}", "[{host}] * $PATH"),
    )
    standins.state.update(
        "check",
        **{
            "bad-check": {
                "code": 8,
                "stdout": "check stdout\n",
                "stderr": "check stderr\n",
            }
        },
    )
    standins.state.update("login", **{"bad-login": {"code": 255}})

    result = asyncio.run(select_host(config, start_forward))
    try:
        assert result.host == host
        assert result.process is not None and result.process.poll() is None
        assert (
            standins.state.read()["listeners"][str(result.process.pid)]
            == config.socks_port
        )
        assert _skips(result) == [
            ("bad-check", "check exited with code 8"),
            ("bad-login", "login exited with code 255"),
        ]
        assert _calls(standins, "check", "ssh") == [
            ("check", ["bad-check", "[bad-check] * $PATH"]),
            ("check", ["bad-login", "[bad-login] * $PATH"]),
            _login("bad-login"),
            ("check", [host, f"[{host}] * $PATH"]),
            _login(host),
            (
                "ssh",
                [
                    *_LOGIN_OPTIONS[:-1],
                    "-N",
                    "-D",
                    f"{_LOOPBACK}:{config.socks_port}",
                    "-o",
                    "ExitOnForwardFailure=yes",
                    "--",
                    host,
                ],
            ),
        ]
        out, err = capfd.readouterr()
        assert not out
        assert sorted(err.splitlines()) == ["check stderr", "check stdout"]
    finally:
        if result.process is not None:
            terminate(result.process)
    check_port_free(config.socks_port)


def test_exhausted_pass_without_a_check(standins, make_config, monkeypatch):
    monkeypatch.setenv(_OVERRIDE, "/missing")
    standins.state.update("login", first={"code": 23})
    standins.state.update("socks", mode="exit", exit_code=47)
    config = make_config("first", "second", "third", check=None)

    assert resolve_check_executable(config) is None
    result = asyncio.run(select_host(config, start_forward))
    assert result.host is result.process is None
    assert [host for host, _ in _skips(result)] == ["first", "second", "third"]
    assert result.skipped[0]["reason"] == "login exited with code 23"
    for skip in result.skipped[1:]:
        assert "SSH forward" in skip["reason"]
        assert "exited with code 47" in skip["reason"]
    assert not _calls(standins, "check")
    calls = standins.state.read()["calls"]
    assert [
        call["args"][-2:]
        for call in calls
        if call["program"] == "ssh" and call["args"][-1] == "true"
    ] == [
        ["first", "true"],
        ["second", "true"],
        ["third", "true"],
    ]
    for call in calls:
        with pytest.raises(ProcessLookupError):
            os.killpg(call["pid"], 0)
    check_port_free(config.socks_port)


def test_applied_path_is_shared_with_serve(
    standins, make_config, monkeypatch, tmp_path
):
    override = tmp_path / "applied {host} check"
    shutil.copy(standins.bin / "check", override)
    config = make_config("first")
    assert resolve_check_executable(config) == str(standins.bin / "check")
    monkeypatch.setenv(_OVERRIDE, str(override))
    applied_path = resolve_check_executable(config)
    assert applied_path == str(override)

    caller_path = str(tmp_path)
    monkeypatch.setenv("PATH", caller_path)
    monkeypatch.delenv(_OVERRIDE)
    standins.state.update("check", first={"code": 17})

    result = asyncio.run(
        select_host(config, start_forward, check_executable=applied_path)
    )
    assert _skips(result) == [("first", "check exited with code 17")]
    assert _calls(standins, "check", "ssh") == [("check", ["first"])]
    assert os.environ["PATH"] == caller_path
    assert _OVERRIDE not in os.environ


@pytest.mark.parametrize("applied", [False, True])
def test_missing_check_is_a_local_failure(
    standins, make_config, monkeypatch, tmp_path, applied
):
    if applied:
        monkeypatch.setenv(_OVERRIDE, str(tmp_path / "missing"))
    check = "check" if applied else "missing-check"
    result = asyncio.run(
        select_host(
            make_config("first", "second", check=(check, "{host}")), start_forward
        )
    )
    assert result.host is result.process is None
    [(host, reason)] = _skips(result)
    assert host is None
    assert "check" in reason.lower() and "missing" in reason
    assert not _calls(standins, "check", "ssh", "lsof")


def test_busy_port_stops_before_any_check(standins, make_config):
    with socket.socket() as rival:
        rival.bind((_LOOPBACK, 0))
        rival.listen()
        port = rival.getsockname()[1]
        template = make_config("first", "second")
        config = ExitConfig(
            template.kind, template.hosts, template.check, port, template.http_port
        )
        result = asyncio.run(select_host(config, start_forward))

    assert result.host is result.process is None
    assert _skips(result) == [(None, f"SOCKS port {_LOOPBACK}:{port} is in use")]
    assert not _calls(standins, "check", "ssh", "lsof")


def test_port_taken_during_pass_stops_remaining_hosts(standins, make_config):
    config = make_config("bad-check", "second", "later")
    standins.state.update("check", **{"bad-check": {"code": 7}})
    with socket.socket() as rival:

        async def take_port_then_start(host, port):
            rival.bind((_LOOPBACK, port))
            rival.listen()
            return await start_forward(host, port)

        result = asyncio.run(select_host(config, take_port_then_start))

    assert result.host is result.process is None
    assert _skips(result) == [
        ("bad-check", "check exited with code 7"),
        (None, f"SOCKS port {_LOOPBACK}:{config.socks_port} is in use"),
    ]
    assert _calls(standins, "check", "ssh", "lsof") == [
        ("check", ["bad-check"]),
        ("check", ["second"]),
        _login("second"),
    ]


def test_forward_setup_error_stops_remaining_hosts(
    standins, make_config, monkeypatch, tmp_path
):
    (tmp_path / "ssh").symlink_to(standins.bin / "ssh")
    monkeypatch.setenv("PATH", str(tmp_path))
    result = asyncio.run(
        select_host(make_config("first", "later", check=None), start_forward)
    )

    assert result.host is result.process is None
    [(host, reason)] = _skips(result)
    assert host is None
    assert "lsof was not found" in reason
    assert _calls(standins, "ssh", "lsof") == [_login("first")]


_GROUP_CHECK = """\
import os
import signal
import sys
from pathlib import Path

assert sys.stdin.read() == ""
ready = Path(sys.argv[1])
stopped = Path(sys.argv[2])
read_end, write_end = os.pipe()
child = os.fork()
if child == 0:
    os.close(read_end)

    def stop(signum, frame):
        stopped.write_text(str(os.getpgrp()))
        sys.exit(0)

    signal.signal(signal.SIGTERM, stop)
    os.write(write_end, b"1")
    os.close(write_end)
else:
    os.close(write_end)

    def reap(signum, frame):
        os.waitpid(child, 0)
        sys.exit(0)

    signal.signal(signal.SIGTERM, reap)
    os.read(read_end, 1)
    os.close(read_end)
    ready.write_text(str(os.getpid()))
signal.pause()
"""


@pytest.mark.parametrize("cancel", [False, True])
@pytest.mark.timeout(10)
def test_check_timeout_or_cancel_reaps_the_process_group(
    standins, make_config, monkeypatch, tmp_path, cancel
):
    monkeypatch.setenv("LAUNCHVIATUNNEL_LIMIT_CHECK", "5" if cancel else "2")
    ready = tmp_path / "pid"
    stopped = tmp_path / "stopped"
    config = make_config(
        "first",
        check=(sys.executable, "-c", _GROUP_CHECK, str(ready), str(stopped), "{host}"),
    )

    async def run():
        if not cancel:
            result = await select_host(config, start_forward)
            assert result.host is result.process is None
            assert _skips(result) == [("first", "check exceeded its 2-second limit")]
            return

        selecting = asyncio.create_task(select_host(config, start_forward))
        try:
            async with asyncio.timeout(4):
                while not ready.exists() or not ready.read_text():
                    await asyncio.sleep(0.01)
        finally:
            selecting.cancel()
            with pytest.raises(asyncio.CancelledError):
                await selecting

    asyncio.run(run())
    pid = int(ready.read_text())
    assert stopped.read_text() == str(pid)
    with pytest.raises(ProcessLookupError):
        os.killpg(pid, 0)
    assert not _calls(standins, "ssh")
