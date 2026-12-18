# SPDX-License-Identifier: GPL-3.0-or-later

import asyncio
import os
import socket
import subprocess
import sys
import time

import pytest

from launchviatunnel.proxy import tunnel
from launchviatunnel.run import SSH_OPTIONS, run_program_async, terminate

_LOOPBACK = "127.0.0.1"


@pytest.fixture
def socks_port():
    with socket.socket() as reservation:
        reservation.bind((_LOOPBACK, 0))
        return reservation.getsockname()[1]


def _calls(standins, program):
    return [
        call
        for call in standins.state.read().get("calls", ())
        if call["program"] == program
    ]


def _assert_reaped(pid):
    with pytest.raises(ProcessLookupError):
        os.killpg(pid, 0)


async def _wait_for_probe(standins):
    async with asyncio.timeout(4):
        while not _calls(standins, "lsof") or not _calls(standins, "ssh"):
            await asyncio.sleep(0.01)


@pytest.mark.parametrize("host", ["fixture", "-f"])
def test_forward_arguments_and_owned_listener(standins, socks_port, host):
    process = asyncio.run(tunnel.start_forward(host, socks_port))
    try:
        assert process.poll() is None
        assert os.getpgid(process.pid) == process.pid
        assert standins.state.read()["listeners"][str(process.pid)] == socks_port
        assert _calls(standins, "ssh") == [
            {
                "program": "ssh",
                "pid": process.pid,
                "args": (
                    "-T -S none -o ControlMaster=no -o ControlPersist=no -o BatchMode=yes "
                    "-o ConnectTimeout=5 -o ServerAliveInterval=15 -o ServerAliveCountMax=2 "
                    f"-o ForwardAgent=no -o ForkAfterAuthentication=no -N -D {_LOOPBACK}:{socks_port} "
                    f"-o ExitOnForwardFailure=yes -- {host}"
                ).split(),
            }
        ]
        assert _calls(standins, "lsof")[-1]["args"] == [
            "-w",
            "-nP",
            "-a",
            "-p",
            str(process.pid),
            f"-iTCP@{_LOOPBACK}:{socks_port}",
            "-sTCP:LISTEN",
        ]
    finally:
        terminate(process)
    _assert_reaped(process.pid)
    tunnel.check_port_free(socks_port)


@pytest.mark.sshd
def test_background_alias_keeps_forward_owned(standins, sshd, real_lsof, socks_port):
    with standins.ssh_config.open("a") as config:
        config.write(f"Host {sshd}\n    ForkAfterAuthentication yes\n")

    # Check the effective option before opening a socket so a regression cannot leave a detached client.
    effective = subprocess.run(
        ["ssh", "-G", *SSH_OPTIONS, "--", sshd],
        capture_output=True,
        text=True,
        check=True,
        timeout=5,
    )
    assert "forkafterauthentication no" in effective.stdout.splitlines()
    process = asyncio.run(tunnel.start_forward(sshd, socks_port))
    try:
        assert _calls(standins, "ssh")[-1]["pid"] == process.pid
        subprocess.run(
            [
                real_lsof,
                "-w",
                "-nP",
                "-a",
                "-p",
                str(process.pid),
                f"-iTCP@{_LOOPBACK}:{socks_port}",
                "-sTCP:LISTEN",
            ],
            check=True,
            timeout=5,
        )
    finally:
        terminate(process)
    _assert_reaped(process.pid)
    tunnel.check_port_free(socks_port)


@pytest.mark.parametrize("ignore_term", [False, True])
def test_listener_timeout_reaps_forward(standins, socks_port, monkeypatch, ignore_term):
    standins.state.update("socks", ignore_term=ignore_term)
    monkeypatch.setenv("LAUNCHVIATUNNEL_LIMIT_PORT_WAIT", "0.75")
    monkeypatch.setenv("LAUNCHVIATUNNEL_LIMIT_TERMINATE", "0.1")
    wait_for_listener = tunnel._wait_for_listener
    start = None

    async def wait_after_startup(process, *args):
        nonlocal start
        # SSH registers its listener after installing its signal handlers. Hide it from lsof while keeping the port bound.
        pid = str(process.pid)
        standins.wait_for(lambda state: state["listeners"].get(pid) == socks_port)
        with standins.state.edit() as state:
            del state["listeners"][pid]
        start = time.monotonic()
        await wait_for_listener(process, *args)

    monkeypatch.setattr(tunnel, "_wait_for_listener", wait_after_startup)
    with pytest.raises(tunnel.ForwardError, match="within 0.75 seconds") as failure:
        asyncio.run(tunnel.start_forward("fixture", socks_port))
    assert start is not None, "SSH stand-in never registered its listener"
    assert time.monotonic() - start >= 0.75
    assert failure.value.problems[0].code == "ssh-forward-failed"
    _assert_reaped(_calls(standins, "ssh")[0]["pid"])
    tunnel.check_port_free(socks_port)


@pytest.mark.timeout(5)
def test_early_exit_reports_exit_code(standins, socks_port):
    standins.state.update("socks", mode="exit", exit_code=47)
    with pytest.raises(tunnel.ForwardError, match="exited with code 47"):
        asyncio.run(tunnel.start_forward("fixture", socks_port))
    _assert_reaped(_calls(standins, "ssh")[0]["pid"])


@pytest.mark.timeout(5)
def test_hung_lsof_does_not_hide_ssh_exit(standins, socks_port, monkeypatch, tmp_path):
    standins.state.update("socks", listen=False)
    ready = tmp_path / "probe-pid"

    async def long_probe(argv, **kwargs):
        return await run_program_async(
            [
                sys.executable,
                "-c",
                "import os, pathlib, sys, time; pathlib.Path(sys.argv[1]).write_text(str(os.getpid())); time.sleep(60)",
                str(ready),
            ],
            **kwargs,
        )

    monkeypatch.setattr(tunnel, "run_program_async", long_probe)

    async def run():
        task = asyncio.create_task(tunnel.start_forward("fixture", socks_port))
        try:
            async with asyncio.timeout(4):
                while not ready.exists():
                    await asyncio.sleep(0.01)
        finally:
            standins.state.update("socks", mode="exit", exit_code=42)
            with pytest.raises(tunnel.ForwardError, match="exited with code 42"):
                await task

    asyncio.run(run())
    _assert_reaped(int(ready.read_text()))
    _assert_reaped(_calls(standins, "ssh")[0]["pid"])


def test_existing_listener_prevents_forward(standins):
    standins.state.update("socks", bind_delay=1)
    with socket.socket() as rival:
        rival.bind((_LOOPBACK, 0))
        rival.listen()
        port = rival.getsockname()[1]
        with pytest.raises(
            tunnel.PortBusyError, match=f"{_LOOPBACK}:{port} is in use"
        ) as failure:
            asyncio.run(tunnel.start_forward("fixture", port))
        assert failure.value.problems[0].code == "socks-port-busy"
        assert not _calls(standins, "ssh")
        assert not _calls(standins, "lsof")
    tunnel.check_port_free(port)


@pytest.mark.timeout(5)
def test_listener_that_wins_race_is_reported_as_port_busy(
    standins, socks_port, monkeypatch
):
    standins.state.update("socks", bind_delay=0.3)
    check = tunnel.check_port_free
    with socket.socket() as rival:

        def check_then_bind(port):
            check(port)
            rival.bind((_LOOPBACK, port))
            rival.listen()

        monkeypatch.setattr(tunnel, "check_port_free", check_then_bind)
        with pytest.raises(
            tunnel.PortBusyError, match=f"{_LOOPBACK}:{socks_port} is in use"
        ):
            asyncio.run(tunnel.start_forward("fixture", socks_port))
        (forward,) = _calls(standins, "ssh")
        assert not standins.state.read()["listeners"]
        args = _calls(standins, "lsof")[0]["args"]
        assert args[args.index("-p") + 1] == str(forward["pid"])
        _assert_reaped(forward["pid"])


def test_missing_lsof_stops_before_ssh(standins, socks_port, monkeypatch):
    monkeypatch.setenv("PATH", "")
    with pytest.raises(tunnel.TunnelSetupError, match="lsof was not found") as failure:
        asyncio.run(tunnel.start_forward("fixture", socks_port))
    assert failure.value.problems[0].code == "lsof-failed"
    assert not _calls(standins, "ssh")


def test_cancelling_start_reaps_forward_and_probes(standins, socks_port, monkeypatch):
    standins.state.update("socks", listen=False, ignore_term=True)
    monkeypatch.setenv("LAUNCHVIATUNNEL_LIMIT_TERMINATE", "0.1")

    async def cancel():
        task = asyncio.create_task(tunnel.start_forward("fixture", socks_port))
        try:
            await _wait_for_probe(standins)
        finally:
            task.cancel()
            with pytest.raises(asyncio.CancelledError):
                await task
        for program in ("ssh", "lsof"):
            for call in _calls(standins, program):
                _assert_reaped(call["pid"])

    asyncio.run(cancel())
    tunnel.check_port_free(socks_port)


def test_async_program_inherits_output_and_gets_eof(capfd):
    command = [
        sys.executable,
        "-c",
        "import sys; print(sys.stdin.read() + sys.argv[1]); print('check failed', file=sys.stderr); sys.exit(8)",
        "literal * $PATH",
    ]
    assert asyncio.run(run_program_async(command, timeout=5)) == 8
    out, err = capfd.readouterr()
    assert out == "literal * $PATH\n"
    assert err == "check failed\n"


@pytest.mark.parametrize("cancel", [False, True])
def test_async_program_reaps_on_timeout_or_repeated_cancel(
    tmp_path, monkeypatch, cancel
):
    monkeypatch.setenv("LAUNCHVIATUNNEL_LIMIT_TERMINATE", "0.2")
    ready = tmp_path / "ready"
    command = [
        sys.executable,
        "-c",
        (
            "import os, signal, sys, time; "
            "signal.signal(signal.SIGTERM, signal.SIG_IGN); "
            "open(sys.argv[1], 'w').write(str(os.getpid())); time.sleep(60)"
        ),
        str(ready),
    ]

    async def run():
        if not cancel:
            with pytest.raises(subprocess.TimeoutExpired):
                await run_program_async(command, timeout=0.75)
            return
        task = asyncio.create_task(run_program_async(command, timeout=5))
        try:
            async with asyncio.timeout(4):
                while not ready.exists():
                    await asyncio.sleep(0.01)
        finally:
            task.cancel()
            await asyncio.sleep(0.03)
            task.cancel()
            with pytest.raises(asyncio.CancelledError):
                await task

    asyncio.run(run())
    _assert_reaped(int(ready.read_text()))
