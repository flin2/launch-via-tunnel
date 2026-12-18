# SPDX-License-Identifier: GPL-3.0-or-later

import asyncio
import json
import socket
import socketserver
import ssl
import subprocess
import sys
import threading
import time
from concurrent.futures import ThreadPoolExecutor
from contextlib import ExitStack, contextmanager, suppress
from pathlib import Path

import pytest
from standins import Unavailable
from standins.network import _target

from launchviatunnel import __version__
from launchviatunnel.config import load_config
from launchviatunnel.paths import resolve_paths
from launchviatunnel.proxy.state import read_state, write_state
from launchviatunnel.sight.check import _probe, _ProbeError

_LVT = Path(sys.executable).with_name("lvt")
_LOOPBACK = "127.0.0.1"


def _ports(count):
    with ExitStack() as stack:
        sockets = [stack.enter_context(socket.socket()) for _ in range(count)]
        for sock in sockets:
            sock.bind((_LOOPBACK, 0))
        return tuple(sock.getsockname()[1] for sock in sockets)


def _configure(url, **exits):
    paths = resolve_paths()
    paths.config_dir.mkdir(parents=True, exist_ok=True)
    source = f"[check]\nurl = {json.dumps(url, ensure_ascii=False)}\n"
    for name, (http, socks) in exits.items():
        source += (
            f'[exit.{name}]\nhosts = ["{name}"]\n'
            f"http_port = {http}\nsocks_port = {socks}\n"
        )
    paths.config.write_text(source, encoding="utf-8")
    return load_config(paths.config)


def _start(standins, name="home", phase="up"):
    process = standins.start([_LVT, "serve", name], stdout=subprocess.DEVNULL)
    paths = resolve_paths()

    def reached_phase(_):
        assert process.poll() is None
        state = read_state(paths, name)
        return state and state["phase"] == phase

    standins.wait_for(reached_phase, timeout=8)
    return process


def _check(*args, verify_json=True):
    command = [_LVT, "proxy", "check", *args]
    if verify_json:
        command.append("--json")
    result = subprocess.run(
        command, capture_output=True, text=True, timeout=10, check=False
    )
    if not verify_json:
        return result
    report = json.loads(result.stdout)
    assert set(report) == {"launchviatunnel", "command", "ok", "data", "problems"}
    assert report["launchviatunnel"] == __version__
    assert report["command"] == "proxy check"
    assert report["ok"] is (result.returncode == 0)
    for problem in report["problems"]:
        assert set(problem) == {"code", "message", "fix"}
        assert all(problem.values())
    return result.returncode, report


def _codes(report):
    return [problem["code"] for problem in report["problems"]]


def _assert_routing_unchanged(standins, before):
    assert standins.state.read().get("calls", []) == before


def _report_state(name, config, phase, *, digest=None):
    write_state(
        resolve_paths(),
        name,
        config.require_exit(name),
        applied_digest=config.require_exit(name).digest if digest is None else digest,
        phase=phase,
    )


def test_check_both_routes_and_truncates_the_first_line(standins, monkeypatch):
    prefix = "é" * 63 + "🌳"
    try:
        origin = standins.origin(
            tls=True, response=(prefix + "extra\r\nsecond line\n").encode("utf-8")
        )
    except Unavailable as error:
        pytest.skip(str(error))
    monkeypatch.setenv("SSL_CERT_FILE", str(origin.cert))
    url = f"https://origin.test:{origin.port}/a/café%2B?query=a%2Fb&other=résumé#local"
    paths = resolve_paths()
    http, socks, configured_http, configured_socks = _ports(4)
    _configure(url, home=(http, socks))
    _start(standins)
    before = standins.state.read()["calls"]

    # A live record supplies the ports, even with a different configured pair.
    config = _configure(url, home=(configured_http, configured_socks))
    state_path = paths.state_file("home")
    state = json.loads(state_path.read_text())
    state["applied_digest"] = config.require_exit("home").digest
    state_path.write_text(json.dumps(state))

    code, report = _check()
    assert code == 0
    assert report["data"] == {
        "exits": [
            {
                "exit": "home",
                "url": url,
                "listeners": [
                    {
                        "listener": listener,
                        "port": port,
                        "result": "ok",
                        "answer": prefix,
                        "detail": None,
                    }
                    for listener, port in (("http", http), ("socks", socks))
                ],
            }
        ]
    }
    assert not report["problems"]
    assert [
        (
            request["method"],
            request["path"],
            request["headers"]["Host"],
            request["headers"]["User-Agent"],
        )
        for request in origin.requests
    ] == [
        (
            "GET",
            "/a/caf%C3%A9%2B?query=a%2Fb&other=r%C3%A9sum%C3%A9",
            f"origin.test:{origin.port}",
            f"launchviatunnel/{__version__}",
        )
    ] * 2
    assert (
        standins.state.read()["socks_requests"]
        == [{"kind": "domain", "address": "origin.test", "port": origin.port}] * 2
    )
    human = _check("home", verify_json=False)
    assert human.returncode == 0
    assert human.stdout.count(prefix) == 2
    assert not human.stderr
    _assert_routing_unchanged(standins, before)


def test_stopped_listeners_never_bypass_proxy(standins, https_origin, monkeypatch):
    monkeypatch.setenv("SSL_CERT_FILE", str(https_origin.cert))
    monkeypatch.setenv("NO_PROXY", _LOOPBACK)
    monkeypatch.setenv("no_proxy", _LOOPBACK)
    ports = _ports(2)
    monkeypatch.setenv("HTTPS_PROXY", f"http://{_LOOPBACK}:{ports[0]}")
    config = _configure(https_origin.url, home=ports)
    process = _start(standins)
    process.terminate()
    assert process.wait(timeout=5) == 0
    before = standins.state.read()["calls"]

    code, report = _check()
    assert code == 1
    assert _codes(report) == ["service-not-running"]
    assert "lvt proxy start home" in report["problems"][0]["fix"]
    assert report["data"]["exits"][0]["listeners"] == []

    # Keep an up record while both ports are closed to exercise each failed connection.
    _report_state("home", config, "up")
    code, report = _check()
    assert code == 1
    assert _codes(report) == ["listener-closed", "listener-closed"]
    assert [row["port"] for row in report["data"]["exits"][0]["listeners"]] == list(
        ports
    )
    assert not https_origin.requests
    _assert_routing_unchanged(standins, before)


def test_busy_socks_port_is_never_probed(standins, https_origin):
    with socket.socket() as rival:
        rival.bind((_LOOPBACK, 0))
        rival.listen()
        (http,) = _ports(1)
        socks = rival.getsockname()[1]
        _configure(https_origin.url, home=(http, socks))
        _start(standins, phase="waiting")
        before = standins.state.read().get("calls", [])
        code, report = _check("home")
        assert code == 1
        assert _codes(report) == ["exit-not-up"]
        message = report["problems"][0]["message"]
        assert "waiting" in message
        assert f"SOCKS port {_LOOPBACK}:{socks} is in use" in message
        assert report["data"]["exits"][0]["listeners"] == []
        rival.setblocking(False)
        with pytest.raises(BlockingIOError):
            rival.accept()
        _assert_routing_unchanged(standins, before)
    assert not https_origin.requests


def test_check_reports_every_exit_and_checks_preflight_in_order(standins, https_origin):
    ports = _ports(8)
    exits = {
        "waiting": ports[:2],
        "missing": ports[2:4],
        "stale": ports[4:6],
        "starting": ports[6:],
    }
    config = _configure(https_origin.url, **exits)
    _report_state("waiting", config, "waiting", digest="0" * 64)
    _report_state("missing", config, "up")
    _report_state("stale", config, "stale")
    _report_state("starting", config, "starting")

    path = resolve_paths().state_file("missing")
    state = json.loads(path.read_text())
    state["service_pid"] = 0
    state["applied_digest"] = "0" * 64
    path.write_text(json.dumps(state))

    code, report = _check()
    assert code == 1
    assert _codes(report) == [
        "not-applied",
        "service-not-running",
        "not-applied",
        "exit-not-up",
    ]
    assert report["data"]["exits"] == [
        {"exit": name, "url": https_origin.url, "listeners": []} for name in exits
    ]
    assert "starting" in report["problems"][-1]["message"]
    assert not https_origin.requests
    _assert_routing_unchanged(standins, [])


def test_swapped_ports_are_not_probed(standins, https_origin, monkeypatch):
    home_http, home_socks, office_http, office_socks = _ports(4)
    home = (home_http, home_socks)
    office = (office_http, office_socks)
    _configure(https_origin.url, office=office, home=home)
    monkeypatch.setenv("SSL_CERT_FILE", str(https_origin.cert))
    _start(standins, "office")
    _start(standins, "home")
    code, report = _check()
    assert code == 0
    assert [
        (row["exit"], tuple(probe["port"] for probe in row["listeners"]))
        for row in report["data"]["exits"]
    ] == [("office", office), ("home", home)]
    assert len(https_origin.requests) == 4
    before = standins.state.read()

    _configure(https_origin.url, office=home, home=office)
    code, report = _check("home")
    assert code == 1
    assert _codes(report) == ["not-applied"]
    assert "lvt apply" in report["problems"][0]["fix"]
    assert report["data"]["exits"] == [
        {"exit": "home", "url": https_origin.url, "listeners": []}
    ]
    assert standins.state.read() == before


def test_proxy_and_socks_refusals_are_distinct(standins, https_origin):
    _configure(https_origin.url, home=_ports(2))
    _start(standins)
    before = standins.state.read()["calls"]
    standins.state.update("socks", mode="refuse")
    code, report = _check()
    assert code == 1
    assert _codes(report) == ["proxy-refused", "socks-refused"]
    http, socks = report["data"]["exits"][0]["listeners"]
    assert "502" in http["detail"]
    assert "destination refused" in socks["detail"]
    assert http["answer"] is socks["answer"] is None
    assert http["result"] == socks["result"] == "fail"
    assert not https_origin.requests
    _assert_routing_unchanged(standins, before)


def test_socks_disconnect_before_connect_reply():
    with socket.socket() as relay, ThreadPoolExecutor(max_workers=1) as worker:
        relay.bind((_LOOPBACK, 0))
        relay.listen()
        relay.settimeout(5)
        probe = _probe("socks", relay.getsockname()[1], "https://origin.test/", 5)
        result = worker.submit(asyncio.run, probe)
        client, _ = relay.accept()
        with client:
            client.settimeout(5)
            assert _target(client) == (3, "origin.test", 443)
        with pytest.raises(_ProbeError, match="closed before") as failure:
            result.result()
    assert failure.value.code == "request-failed"


@pytest.mark.parametrize("cert_trusted", [False, True])
def test_tls_errors_are_reported(standins, https_origin, monkeypatch, cert_trusted):
    if cert_trusted:
        hostname = "wrong.test"
        monkeypatch.setenv("SSL_CERT_FILE", str(https_origin.cert))
        standins.state.update("socks", names={hostname: _LOOPBACK})
    else:
        hostname = "origin.test"
        monkeypatch.delenv("SSL_CERT_FILE", raising=False)
    url = f"https://{hostname}:{https_origin.port}/"
    _configure(url, home=_ports(2))
    _start(standins)
    before = standins.state.read()["calls"]
    code, report = _check()
    assert code == 1
    assert _codes(report) == ["tls-failed", "tls-failed"]
    assert all("SSL_CERT_FILE" in problem["fix"] for problem in report["problems"])
    assert not https_origin.requests
    _assert_routing_unchanged(standins, before)


@contextmanager
def _raw_origin(cert, respond):
    """Serve a local TLS response whose framing is under the test's control."""
    tls = ssl.SSLContext(ssl.PROTOCOL_TLS_SERVER)
    tls.load_cert_chain(cert, cert.with_name("key.pem"))

    class Handler(socketserver.BaseRequestHandler):
        def handle(self):
            self.request.settimeout(3)
            with (
                suppress(OSError),
                tls.wrap_socket(self.request, server_side=True) as client,
                client.makefile("rb") as incoming,
            ):
                while line := incoming.readline():
                    if line == b"\r\n":
                        respond(client)
                        break

    with socketserver.ThreadingTCPServer((_LOOPBACK, 0), Handler) as server:
        worker = threading.Thread(
            target=server.serve_forever, kwargs={"poll_interval": 0.02}
        )
        worker.start()
        try:
            yield f"https://origin.test:{server.server_address[1]}/"
        finally:
            server.shutdown()
            worker.join()


@pytest.mark.parametrize(
    ("response", "answer", "code"),
    [
        (
            (
                b"HTTP/1.1 103 Early Hints\r\n\r\n"
                b"HTTP/1.1 200 OK\r\nTransfer-Encoding: chunked\r\n\r\n"
                b"2;test=1\r\na\xc3\r\n2\r\n\xa9z\r\n0\r\nTrailer: value\r\n\r\n"
            ),
            "aéz",
            None,
        ),
        (b"HTTP/1.0 200 OK\r\n\r\nclose-framed", "close-framed", None),
        (b"HTTP/1.1 200 OK\r\nContent-Length: 0\r\n\r\n", "", None),
        (b"HTTP/1.1 204 No Content\r\n\r\n", "", None),
        (
            b"HTTP/1.1 404 Not Found\r\nContent-Length: 0\r\n\r\n",
            None,
            "request-failed",
        ),
        (
            b"HTTP/1.1 200 OK\r\nContent-Length: 10\r\n\r\nshort",
            None,
            "request-failed",
        ),
        (
            b"HTTP/1.1 200 OK\r\nTransfer-Encoding: chunked\r\n\r\n3\r\nabc?!",
            None,
            "request-failed",
        ),
        (b"HTTP/1.1 200 OK\r\nToo-Long: " + b"x" * 65536, None, "request-failed"),
    ],
)
def test_response_framing(standins, https_origin, monkeypatch, response, answer, code):
    monkeypatch.setenv("SSL_CERT_FILE", str(https_origin.cert))
    with _raw_origin(https_origin.cert, lambda socket: socket.sendall(response)) as url:
        _configure(url, home=_ports(2))
        _start(standins)
        status, report = _check()
    assert status == int(code is not None)
    assert _codes(report) == ([code, code] if code else [])
    probes = report["data"]["exits"][0]["listeners"]
    assert [probe["answer"] for probe in probes] == [answer, answer]
    if b"404" in response:
        assert all("404" in probe["detail"] for probe in probes)


@pytest.mark.parametrize("stage", ["head", "body", "trickle"])
def test_deadline_includes_reads(standins, https_origin, monkeypatch, stage):
    monkeypatch.setenv("SSL_CERT_FILE", str(https_origin.cert))
    monkeypatch.setenv("LAUNCHVIATUNNEL_LIMIT_CHECK_REQUEST", "0.5")
    release = threading.Event()

    def respond(client):
        if stage != "head":
            client.sendall(b"HTTP/1.1 200 OK\r\nContent-Length: 64\r\n\r\n")
        if stage == "trickle":
            for _ in range(64):
                client.sendall(b"a")
                if release.wait(0.05):
                    break
        else:
            release.wait(3)

    with _raw_origin(https_origin.cert, respond) as url:
        _configure(url, home=_ports(2))
        _start(standins)
        before = time.monotonic()
        try:
            code, report = _check()
            elapsed = time.monotonic() - before
        finally:
            release.set()
    assert code == 1
    assert _codes(report) == ["timed-out", "timed-out"]
    assert 0.9 < elapsed < 3.5


def test_unknown_exit_is_usage_error(standins):
    _configure("https://origin.test/", home=_ports(2))
    code, report = _check("unknown")
    assert code == 2
    assert _codes(report) == ["unknown-exit"]
    _assert_routing_unchanged(standins, [])
