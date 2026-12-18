# SPDX-License-Identifier: GPL-3.0-or-later

import json
import os
import socket
import subprocess
import sys
from contextlib import ExitStack, contextmanager
from pathlib import Path

import pytest

from launchviatunnel import __version__
from launchviatunnel.config import load_config
from launchviatunnel.names import exit_label
from launchviatunnel.paths import resolve_paths
from launchviatunnel.proxy.state import read_state, write_state

_LVT = Path(sys.executable).with_name("lvt")
_TIME = "2026-12-12T15:00:00Z"


def _invoke(*args, env=None, entry=(_LVT,)):
    return subprocess.run(
        [*entry, *args],
        capture_output=True,
        text=True,
        timeout=15,
        check=False,
        env=env,
    )


def _report(*args, code=0, problems=(), env=None, entry=(_LVT,)):
    result = _invoke(*args, "--json", env=env, entry=entry)
    assert result.returncode == code, result.stderr
    report = json.loads(result.stdout)
    command = " ".join(args[:2] if args[0] == "proxy" else args[:1])
    assert set(report) == {"launchviatunnel", "command", "ok", "data", "problems"}
    assert report["launchviatunnel"] == __version__
    assert report["command"] == command
    assert report["ok"] is (result.returncode == 0)
    assert isinstance(report["data"], dict)
    assert isinstance(report["problems"], list)
    assert [problem["code"] for problem in report["problems"]] == list(problems)
    for problem in report["problems"]:
        assert set(problem) == {"code", "message", "fix"}
        assert all(
            isinstance(value, str) and value.strip() for value in problem.values()
        )
        assert problem["message"] in result.stderr
    return report["data"]


def _calls(standins):
    return [
        (call["program"], call["args"])
        for call in standins.state.read().get("calls", [])
    ]


def _assert_observations(calls, *, host_probes=()):
    probes = []
    for program, args in calls:
        if program == "check":
            (host,) = args
            probes.append(("check", host))
        elif program == "ssh" and args[0] == "-G":
            assert args[:-1] in (["-G"], ["-G", "--"])
            probes.append(("resolve", args[-1]))
        elif program == "ssh":
            assert args[0] == "-T" and args[-3] == "--" and args[-1] == "true"
            assert not any(
                arg.startswith(("-D", "-L", "-R", "-N", "-W", "-w", "-f"))
                for arg in args[:-3]
            )
            probes.append(("login", args[-2]))
        else:
            assert program == "ps" or (program == "launchctl" and args[0] == "print")
    assert probes == list(host_probes)


@contextmanager
def _reserved_ports():
    with ExitStack() as stack:
        sockets = [stack.enter_context(socket.socket()) for _ in range(4)]
        for sock in sockets:
            sock.bind(("127.0.0.1", 0))
        yield tuple(sock.getsockname()[1] for sock in sockets)


@pytest.fixture
def installation(standins, monkeypatch):
    with _reserved_ports() as ports:
        return _install(standins, monkeypatch, ports)


def _install(standins, monkeypatch, ports):
    office_http, office_socks, home_http, home_socks = ports
    paths = resolve_paths()
    monkeypatch.setenv("PATH", str(paths.commands_dir), prepend=os.pathsep)
    bundle = standins.app()
    program = standins.command()
    paths.config_dir.mkdir(parents=True)
    paths.config.write_text(
        f"""\
[exit.office]
hosts = ["standby", "{standins.ssh_alias}"]
check = ["check", "{{host}}"]
http_port = {office_http}
socks_port = {office_socks}
[exit.home]
hosts = ["remote"]
http_port = {home_http}
socks_port = {home_socks}
[app.editor]
exit = "office"
bundle = [{json.dumps(str(bundle))}]
program = ["editor"]
launcher_command = "editor-via-office"
""",
        encoding="utf-8",
    )
    with standins.ssh_config.open("a", encoding="utf-8") as ssh_config:
        ssh_config.write(
            "Host standby\n    HostName standby.example.test\n    Port 22021\n"
            "    ProxyJump jump.example.test\n"
            "Host remote\n    HostName remote.example.test\n    Port 22023\n"
            "Host *\n    User tunnel\n"
        )

    applied = _invoke("apply")
    assert applied.returncode == 0, applied.stderr
    standins.state.update(
        "agents", **{f"gui/{os.getuid()}/{exit_label('home')}": {"loaded": False}}
    )
    return paths, bundle, program


def test_status_reports(standins, installation):
    paths, bundle, program = installation
    config = load_config(paths.config)
    office = config.exits["office"]
    skipped = [{"host": "standby", "reason": "Login was refused.", "at": _TIME}]
    write_state(
        paths,
        "office",
        office,
        applied_digest=office.digest,
        phase="up",
        host=standins.ssh_alias,
        since=_TIME,
        skipped=skipped,
    )
    exits = [
        {
            "exit": name,
            "service": "not loaded",
            "phase": None,
            "host": None,
            "since": None,
            "skipped": [],
            "socks_port": config.exits[name].socks_port,
            "http_port": config.exits[name].http_port,
            "version": None,
            "config_current": True,
        }
        for name in ("office", "home")
    ]
    exits[0].update(
        service="loaded",
        phase="up",
        host=standins.ssh_alias,
        since=_TIME,
        skipped=skipped,
        version=__version__,
    )
    apps = [
        {
            "name": "editor",
            "exit": "office",
            "bundle": str(bundle),
            "program": str(program),
            "launchers": [
                {
                    "kind": "command",
                    "name": "editor-via-office",
                    "path": str(paths.launcher_command("editor-via-office")),
                    "state": "current",
                }
            ],
            "running": "not running",
        }
    ]

    after = len(_calls(standins))
    for command, expected in (
        (("status",), {"exits": exits, "apps": apps}),
        (("proxy", "status"), {"exits": exits}),
        (("proxy", "status", "home"), {"exits": exits[1:]}),
    ):
        data = _report(*command)
        assert data == expected
        for row in data["exits"]:
            assert type(row["socks_port"]) is type(row["http_port"]) is int
            assert row["config_current"] is True
    assert (
        _report("proxy", "status", "unknown", code=2, problems=("unknown-exit",)) == {}
    )
    no_launchctl = standins.env | {"PATH": str(standins.home / "empty-bin")}
    for command in (("status",), ("proxy", "status", "office")):
        assert (
            _report(
                *command, code=1, problems=("status-unavailable",), env=no_launchctl
            )
            == {}
        )
    _assert_observations(_calls(standins)[after:])


def test_launcher_reports_accept_both_installed_commands(installation):
    paths, _, _ = installation
    with paths.config.open("a") as stream:
        stream.write('launcher_app = "Editor via Office"\nlauncher_mode = "gateway"\n')
    stubs = (
        (paths.launcher_command("editor-via-office"), "run"),
        (
            paths.launcher_app("Editor via Office") / "Contents/MacOS/launcher",
            "launch-gateway",
        ),
    )
    alternate = _LVT.with_name("launchviatunnel")
    for applied, other in ((_LVT, alternate), (alternate, _LVT)):
        result = _invoke("apply", entry=(applied,))
        assert result.returncode == 0, result.stderr
        originals = {}
        for path, subcommand in stubs:
            originals[path] = path.read_bytes()
            assert (
                os.fsencode(f'exec "{applied.resolve()}" {subcommand} editor')
                in originals[path]
            )
        for entry in ((other,), (sys.executable, "-m", "launchviatunnel")):
            status = _report("status", entry=entry)
            launchers = status["apps"][0]["launchers"]
            assert {launcher["kind"]: launcher["state"] for launcher in launchers} == {
                "app": "current",
                "command": "current",
            }
            _report("doctor", entry=entry)
            assert {path: path.read_bytes() for path in originals} == originals


def test_proxy_check_report(standins, https_origin, monkeypatch):
    # Reserve the service ports after the origin is listening and until service startup.
    with _reserved_ports() as ports:
        paths, _, _ = _install(standins, monkeypatch, ports)
        url = f"https://origin.test:{https_origin.port}/check"
        source = paths.config.read_text(encoding="utf-8")
        paths.config.write_text(f'[check]\nurl = "{url}"\n{source}', encoding="utf-8")
        monkeypatch.setenv("SSL_CERT_FILE", str(https_origin.cert))
        office = load_config(paths.config).exits["office"]

    service = standins.start([_LVT, "serve", "office"], stdout=subprocess.DEVNULL)

    def ready(_):
        assert service.poll() is None
        state = read_state(paths, "office")
        return state and state["phase"] == "up"

    standins.wait_for(ready, timeout=8)
    before = _calls(standins)
    listeners = [
        {
            "listener": listener,
            "port": port,
            "result": "ok",
            "answer": "hello from the origin",
            "detail": None,
        }
        for listener, port in (("http", office.http_port), ("socks", office.socks_port))
    ]
    data = _report("proxy", "check", "office")
    assert data == {"exits": [{"exit": "office", "url": url, "listeners": listeners}]}
    assert all(type(row["port"]) is int for row in data["exits"][0]["listeners"])
    assert [(r["method"], r["path"]) for r in https_origin.requests] == [
        ("GET", "/check"),
        ("GET", "/check"),
    ]

    standins.state.update("socks", mode="refuse")
    data = _report(
        "proxy",
        "check",
        code=1,
        problems=("proxy-refused", "socks-refused", "service-not-running"),
    )
    failed = data["exits"][0]["listeners"]
    assert data == {
        "exits": [
            {"exit": "office", "url": url, "listeners": failed},
            {"exit": "home", "url": url, "listeners": []},
        ]
    }
    for row, success, detail in zip(failed, listeners, ("502", "refused"), strict=True):
        assert row == success | {
            "result": "fail",
            "answer": None,
            "detail": row["detail"],
        }
        assert type(row["port"]) is int
        assert isinstance(row["detail"], str) and detail in row["detail"]
    assert len(https_origin.requests) == 2
    assert (
        _report("proxy", "check", "unknown", code=2, problems=("unknown-exit",)) == {}
    )
    assert _calls(standins) == before


def _assert_step(row, result, **fields):
    assert row == {"result": result, "detail": row["detail"], **fields}
    assert row["detail"] is None or isinstance(row["detail"], str)


@pytest.mark.parametrize("healthy", [True, False])
def test_doctor_report(standins, installation, healthy):
    if not healthy:
        standins.state.update(
            "check", standby={"code": 1, "stderr": "Check refused.\n"}
        )
        standins.state.update(
            "login", remote={"code": 255, "stderr": "Login refused.\n"}
        )

    after = len(_calls(standins))
    data = _report(
        "doctor",
        code=0 if healthy else 1,
        problems=() if healthy else ("check-failed", "login-failed"),
    )
    assert set(data) == {"installation", "hosts"}
    assert [row["subject"] for row in data["installation"]] == [
        "configuration",
        "ssh",
        "paths",
        "ports",
        "services",
        "launchers",
        "bin-on-path",
    ]
    for row in data["installation"]:
        _assert_step(row, "ok", subject=row["subject"])

    hosts = [
        ("office", "standby", "standby.example.test", 22021, "jump.example.test"),
        ("office", standins.ssh_alias, standins.host_name, standins.ssh_port, None),
        ("home", "remote", "remote.example.test", 22023, None),
    ]
    checks = ("ok" if healthy else "fail", "ok", "not configured")
    logins = ("ok" if healthy else "skipped", "ok", "ok" if healthy else "fail")
    probes = []
    for row, (exit_name, host, hostname, port, jump), check, login in zip(
        data["hosts"], hosts, checks, logins, strict=True
    ):
        assert set(row) == {"exit", "host", "resolve", "check", "login"}
        assert (row["exit"], row["host"]) == (exit_name, host)
        _assert_step(
            row["resolve"],
            "ok",
            hostname=hostname,
            user="tunnel",
            port=port,
            proxyjump=jump,
        )
        assert type(row["resolve"]["port"]) is int
        _assert_step(row["check"], check)
        _assert_step(row["login"], login)
        probes.append(("resolve", host))
        if check != "not configured":
            probes.append(("check", host))
        if login != "skipped":
            probes.append(("login", host))
    if not healthy:
        assert "Check refused." in data["hosts"][0]["check"]["detail"]
        assert "Login refused." in data["hosts"][2]["login"]["detail"]
    _assert_observations(_calls(standins)[after:], host_probes=probes)
