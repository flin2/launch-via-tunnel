# SPDX-License-Identifier: GPL-3.0-or-later

import http.client
import os
import plistlib
import socket
import ssl
import subprocess
import time
from pathlib import Path

import pytest
from standins import Standins, Unavailable

from launchviatunnel.run import SSH_OPTIONS

LOOPBACK = "127.0.0.1"
CALLER_TEST_BASE = os.environ.get("LAUNCHVIATUNNEL_TEST_BASE")


def run(*args, check=True, env=None):
    return subprocess.run(
        args, check=check, capture_output=True, text=True, timeout=5, env=env
    )


def ownership(pid, port):
    return (
        "lsof",
        "-nP",
        "-a",
        "-p",
        str(pid),
        f"-iTCP@{LOOPBACK}:{port}",
        "-sTCP:LISTEN",
    )


def socks_request(port, name, origin_port, *, ipv6=False):
    client = socket.create_connection((LOOPBACK, port), timeout=2)
    try:
        client.sendall(bytes((5, 1, 0)))
        assert client.recv(2, socket.MSG_WAITALL) == bytes((5, 0))
        if ipv6:
            target = bytes((4,)) + socket.inet_pton(socket.AF_INET6, name)
        else:
            encoded = name.encode("ascii")
            target = bytes((3, len(encoded))) + encoded
        client.sendall(bytes((5, 1, 0)) + target + origin_port.to_bytes(2))
    except BaseException:
        client.close()
        raise
    return client


def test_isolated_home_and_programs(standins):
    base = os.environ["LAUNCHVIATUNNEL_TEST_BASE"]
    if CALLER_TEST_BASE is not None:
        assert base == CALLER_TEST_BASE
    assert Path(os.environ["HOME"]) == standins.home
    assert standins.home.is_relative_to(Path(base).resolve())
    assert os.environ["LAUNCHVIATUNNEL_TEST"] == "1"
    assert Path(os.environ["PATH"].split(os.pathsep)[0]) == standins.bin
    assert standins.ssh_config.is_relative_to(standins.home)


def test_real_ssh_config(standins):
    try:
        real = standins.require("ssh")
    except Unavailable as error:
        pytest.skip(str(error))
    job_env = {
        name: os.environ[name]
        for name in (
            "HOME",
            "PATH",
            "LAUNCHVIATUNNEL_TEST",
            "LAUNCHVIATUNNEL_TEST_BASE",
        )
    }
    result = run("ssh", "-G", standins.ssh_alias, env=job_env)
    lines = set(result.stdout.splitlines())
    assert f"hostname {standins.host_name}" in lines
    assert f"port {standins.ssh_port}" in lines
    assert f"identityfile {standins.identity}" in lines
    assert f"userknownhostsfile {standins.known_hosts}" in lines
    assert standins.state.read()["execs"][0]["args"] == [
        real,
        "-F",
        str(standins.ssh_config),
        "-G",
        standins.ssh_alias,
    ]


def test_login_and_check_replies_per_host(standins):
    standins.state.update("login", first={"code": 255, "stderr": "offline\n"})
    standins.state.update("check", first={"code": 7, "delay": 0.1})
    first = run("ssh", *SSH_OPTIONS, "first", "true", check=False)
    assert (first.returncode, first.stderr) == (255, "offline\n")
    run("ssh", *SSH_OPTIONS, "second", "true")
    start = time.monotonic()
    assert run("check", "first", check=False).returncode == 7
    assert time.monotonic() - start >= 0.1
    assert run("check", "check", "first", "--no-login", check=False).returncode == 7
    run("check", "second")
    calls = standins.state.read()["calls"]
    assert calls[0]["args"] == [*SSH_OPTIONS, "first", "true"]
    assert calls[-1]["args"] == ["second"]


def test_socks_listener_forwards_domain_and_responds_to_modes(standins, http_origin):
    args = ["ssh", *SSH_OPTIONS, "-N", "-D", f"{LOOPBACK}:0", "fixture"]
    forward = standins.start(args)
    port = standins.wait_for(lambda state: state["listeners"].get(str(forward.pid)))
    run(*ownership(forward.pid, port))
    assert run(*ownership(os.getpid(), port), check=False).returncode == 1
    assert run(*ownership(forward.pid, http_origin.port), check=False).returncode == 1

    with socks_request(port, "origin.test", http_origin.port) as client:
        assert client.recv(10, socket.MSG_WAITALL)[:2] == bytes((5, 0))
        client.sendall(
            b"GET /through HTTP/1.1\r\nHost: origin.test\r\nConnection: close\r\n\r\n"
        )
        response = http.client.HTTPResponse(client)
        response.begin()
        assert response.status == 200
        assert response.read() == b"hello from the origin\n"
    requests = standins.state.read()["socks_requests"]
    assert requests == [
        {"kind": "domain", "address": "origin.test", "port": http_origin.port}
    ]
    assert http_origin.requests[0]["path"] == "/through"

    standins.state.update("socks", mode="stall")
    with socks_request(port, "origin.test", http_origin.port) as client:
        client.settimeout(0.15)
        with pytest.raises(TimeoutError):
            client.recv(1)
        standins.state.update("socks", mode="refuse")
        client.settimeout(2)
        assert client.recv(10, socket.MSG_WAITALL)[:2] == bytes((5, 5))
    with socks_request(port, "origin.test", http_origin.port) as client:
        assert client.recv(10, socket.MSG_WAITALL)[:2] == bytes((5, 5))
    assert len(http_origin.requests) == 1

    standins.state.update("socks", mode="exit", exit_code=42)
    assert forward.wait(timeout=3) == 42
    assert standins.state.read()["listeners"] == {}
    assert run(*ownership(forward.pid, port), check=False).returncode == 1


def test_socks_forwards_ipv6_literal(standins):
    try:
        origin = standins.origin(ipv6=True)
    except Unavailable as error:
        pytest.skip(str(error))
    assert origin.url == f"http://[::1]:{origin.port}"
    forward = standins.start(["ssh", "-D", f"{LOOPBACK}:0", "fixture"])
    port = standins.wait_for(lambda state: state["listeners"].get(str(forward.pid)))
    with socks_request(port, "::1", origin.port, ipv6=True) as client:
        assert client.recv(10, socket.MSG_WAITALL)[:2] == bytes((5, 0))
        client.sendall(b"GET /v6 HTTP/1.1\r\nHost: [::1]\r\n\r\n")
        response = http.client.HTTPResponse(client)
        response.begin()
        assert response.read() == b"hello from the origin\n"
    assert origin.requests[0]["path"] == "/v6"
    assert standins.state.read()["socks_requests"] == [
        {"kind": "ipv6", "address": "::1", "port": origin.port}
    ]


def test_socks_can_exit_without_listening(standins):
    standins.state.update("socks", listen=False)
    forward = standins.start(["ssh", "-D", f"{LOOPBACK}:0", "fixture"])
    standins.wait_for(lambda state: state.get("calls"))
    assert forward.poll() is None
    assert standins.state.read()["listeners"] == {}
    standins.state.update("socks", mode="exit", exit_code=43)
    assert forward.wait(timeout=3) == 43
    assert not standins.state.read()["listeners"]


def test_launchctl_state(standins):
    label = "launchviatunnel-test.exit.example"
    domain = f"gui/{os.getuid()}"
    target = f"{domain}/{label}"
    definition = standins.home / "example.plist"
    definition.write_bytes(plistlib.dumps({"Label": label}))
    assert run("launchctl", "print", target, check=False).returncode == 1
    run("launchctl", "enable", target)
    run("launchctl", "bootstrap", domain, definition)
    run("launchctl", "print", target)
    standins.state.update("agents", **{target: {"loaded": True, "unload_polls": 1}})
    run("launchctl", "bootout", target)
    run("launchctl", "print", target)
    assert run("launchctl", "print", target, check=False).returncode == 1
    run("launchctl", "bootstrap", domain, definition)
    assert [call["args"][0] for call in standins.state.read()["calls"]] == [
        "print",
        "enable",
        "bootstrap",
        "print",
        "bootout",
        "print",
        "print",
        "bootstrap",
    ]


def test_app_command_and_ps(standins, monkeypatch):
    monkeypatch.setenv("EXAMPLE_VARIABLE", "with a space")
    bundle = standins.app()
    info = plistlib.loads((bundle / "Contents/Info.plist").read_bytes())
    assert (bundle / "Contents/Resources" / info["CFBundleIconFile"]).is_file()
    executable = bundle / "Contents/MacOS" / info["CFBundleExecutable"]
    app = standins.start([executable, "--example", "a value"])
    started = standins.wait_for(lambda state: state.get("applications"))
    assert started[0]["env"]["EXAMPLE_VARIABLE"] == "with a space"
    assert started[0]["args"] == ["--example", "a value"]
    assert app.poll() is None
    assert run("ps", "-axww", "-o", "pid=,comm=").stdout == f"{app.pid} {executable}\n"
    assert run("ps", "-ww", "-o", "args=", "-p", str(app.pid)).stdout == (
        f"{executable} --example a value\n"
    )
    command = standins.command()
    run(command, "cli argument")
    assert standins.state.read()["applications"][1]["args"] == ["cli argument"]
    app.terminate()
    app.wait(timeout=5)
    assert not run("ps", "-axww", "-o", "pid=,comm=").stdout


def test_icon_programs(standins):
    source = standins.home / "source.icns"
    source.write_bytes(b"image data")
    iconset = standins.home / "example.iconset"
    output = standins.home / "output.icns"
    args = ("-l", "JavaScript", "script.js", source, iconset, "VIA")
    run("osascript", *args)
    run("iconutil", "-c", "icns", "-o", output, iconset)
    assert output.read_bytes() == source.read_bytes()
    assert standins.state.read()["calls"][0]["args"][-1] == "VIA"
    standins.state.update("replies", osascript={"code": 23})
    assert run("osascript", *args, check=False).returncode == 23


@pytest.mark.parametrize("chunked", [False, True])
def test_origin_records_binary_upload(http_origin, chunked):
    payload = bytes(range(256)) * 512
    conn = http.client.HTTPConnection(LOOPBACK, http_origin.port, timeout=5)
    try:
        if chunked:
            chunks = (payload[:7], payload[7:])
            framed = (
                b"".join(
                    f"{len(chunk):x};ext=fixture\r\n".encode() + chunk + b"\r\n"
                    for chunk in chunks
                )
                + b"0\r\nX-Fixture: done\r\n\r\n"
            )
            conn.request("POST", "/upload", framed, {"Transfer-Encoding": "chunked"})
        else:
            conn.request("POST", "/upload", payload)
        assert conn.getresponse().status == 200
    finally:
        conn.close()
    assert http_origin.requests[0]["body"].encode("utf-8", "surrogateescape") == payload


def test_https_origin(https_origin, http_origin):
    assert http_origin.port != https_origin.port
    context = ssl.create_default_context(cafile=str(https_origin.cert))
    conn = http.client.HTTPSConnection(
        LOOPBACK, https_origin.port, timeout=5, context=context
    )
    try:
        conn.request("GET", "/tls")
        response = conn.getresponse()
        assert (response.status, response.read()) == (200, b"hello from the origin\n")
    finally:
        conn.close()
    assert https_origin.requests[0]["path"] == "/tls"
    assert not http_origin.requests


def test_teardown_kills_processes_started_outside_the_driver(tmp_path):
    with Standins(tmp_path / "other-fixture") as rig:
        bundle = rig.app()
        executable = bundle / "Contents/MacOS/Example Editor"
        with subprocess.Popen([executable], env=rig.env) as process:
            try:
                rig.wait_for(lambda state: state.get("applications"))
                assert process.poll() is None
            finally:
                rig.close()
                process.wait(timeout=5)
        assert not rig.state.pids()
        with pytest.raises(ProcessLookupError):
            os.kill(process.pid, 0)


@pytest.mark.sshd
def test_real_ssh_process_owns_forward(standins, sshd, real_lsof, http_origin):
    with socket.socket() as reservation:
        reservation.bind((LOOPBACK, 0))
        port = reservation.getsockname()[1]
    forward = standins.start(
        [
            "ssh",
            *SSH_OPTIONS,
            "-N",
            "-D",
            f"{LOOPBACK}:{port}",
            "-o",
            "ExitOnForwardFailure=yes",
            sshd,
        ],
        stderr=subprocess.PIPE,
        text=True,
    )
    try:
        deadline = time.monotonic() + 5
        while run(*ownership(forward.pid, port), check=False).returncode != 0:
            if forward.poll() is not None:
                pytest.fail(forward.communicate(timeout=5)[1])
            if time.monotonic() >= deadline:
                pytest.fail("real lsof did not confirm the SSH listener")
            time.sleep(0.05)
        assert forward.poll() is None
        assert (
            run(real_lsof, *ownership(forward.pid, port)[1:], check=False).returncode
            == 0
        )
        assert run(*ownership(os.getpid(), port), check=False).returncode == 1
        execution = standins.state.read()["execs"][0]
        assert execution["pid"] == forward.pid
        assert execution["args"][1:3] == ["-F", str(standins.ssh_config)]
        with socks_request(port, LOOPBACK, http_origin.port) as client:
            assert client.recv(10, socket.MSG_WAITALL)[:2] == bytes((5, 0))
            client.sendall(
                b"GET /real HTTP/1.1\r\nHost: localhost\r\nConnection: close\r\n\r\n"
            )
            response = http.client.HTTPResponse(client)
            response.begin()
            assert response.status == 200
            assert response.read() == b"hello from the origin\n"
        assert http_origin.requests[0]["path"] == "/real"
    finally:
        standins.close()
        forward.stderr.close()
