# SPDX-License-Identifier: GPL-3.0-or-later

import fcntl
import json
import os
import plistlib
import signal
import socket
import sys
import time
from contextlib import ExitStack, closing, suppress
from http.client import HTTPConnection
from pathlib import Path
from uuid import uuid4

import pytest

from launchviatunnel.names import exit_label, identifier_prefix
from launchviatunnel.paths import resolve_paths
from launchviatunnel.proxy.state import read_state
from launchviatunnel.run import run_program

pytestmark = pytest.mark.macos
_LVT = Path(sys.executable).with_name("lvt").absolute()
_LOOPBACK = "127.0.0.1"
_START_TIMEOUT = 20


def _run(*args, check=True, env=None):
    result = run_program(args, capture_output=True, text=True, timeout=20, env=env)
    if check:
        assert result.returncode == 0, f"{args}\n{result.stdout}{result.stderr}"
    return result


def _launchctl(*args, check=True):
    return _run("/bin/launchctl", *args, check=check)


@pytest.fixture
def gui_domain(standins):
    domain = f"gui/{os.getuid()}"
    _launchctl("print", domain)
    return domain


def _bootout_if_loaded(target):
    if _launchctl("print", target, check=False).returncode != 0:
        return
    _launchctl("bootout", target)
    deadline = time.monotonic() + 5
    while True:
        job = _launchctl("print", target, check=False)
        if job.returncode != 0:
            return
        assert time.monotonic() < deadline, f"{target} survived bootout.\n{job.stdout}"
        time.sleep(0.05)


def _read_output(path):
    with suppress(FileNotFoundError):
        return path.read_text(errors="replace")
    return ""


def _wait_for_up(paths, name, target):
    deadline = time.monotonic() + _START_TIMEOUT
    while True:
        state = read_state(paths, name)
        if state is not None and state["phase"] == "up":
            return state
        if time.monotonic() >= deadline:
            break
        time.sleep(0.05)
    job = _launchctl("print", target, check=False)
    pytest.fail(
        f"{target} did not reach up in {_START_TIMEOUT} seconds. Last state: {state!r}\n"
        f"{job.stdout}{job.stderr}\n"
        f"Service log:\n{_read_output(paths.exit_log(name))}"
    )


def _listener_ports():
    with socket.socket() as http, socket.socket() as socks:
        http.bind((_LOOPBACK, 0))
        socks.bind((_LOOPBACK, 0))
        return http.getsockname()[1], socks.getsockname()[1]


def test_apply_starts_and_remove_unloads_real_launch_agent(
    gui_domain, standins, http_origin
):
    name = f"smoke-{uuid4().hex[:24]}"
    target = f"{gui_domain}/{exit_label(name)}"
    paths = resolve_paths()
    definition = paths.launch_agent(name)
    http_port, socks_port = _listener_ports()
    paths.config_dir.mkdir(parents=True)
    paths.config.write_text(
        f'[exit.{name}]\nhosts = ["{standins.ssh_alias}"]\n'
        f"http_port = {http_port}\nsocks_port = {socks_port}\n"
    )

    try:
        _run(_LVT, "apply")
        assert definition.is_file()
        _launchctl("print", target)
        _wait_for_up(paths, name, target)

        # The stand-in SOCKS server resolves this name to the fixture's loopback origin.
        url = f"http://origin.test:{http_origin.port}/smoke"
        with closing(HTTPConnection(_LOOPBACK, http_port, timeout=5)) as connection:
            connection.request("GET", url)
            response = connection.getresponse()
            assert (response.status, response.read()) == (
                200,
                b"hello from the origin\n",
            )
        (request,) = http_origin.requests
        assert (request["method"], request["path"]) == ("GET", "/smoke")
        assert standins.state.read()["socks_requests"] == [
            {"kind": "domain", "address": "origin.test", "port": http_origin.port}
        ]

        _run(_LVT, "remove")
        remaining = _launchctl("print", target, check=False)
        assert remaining.returncode != 0, remaining.stdout
        assert not list(paths.launch_agents_dir.glob("*.plist"))
    finally:
        _bootout_if_loaded(target)


def _watch_targets(standins, paths, domain):
    targets = []
    for call in standins.state.read().get("calls", ()):
        if call["program"] != "launchctl" or call["args"][:2] != ["bootstrap", domain]:
            continue
        path = Path(call["args"][2])
        if path.parent == paths.state_dir and path.name.startswith(
            f"{identifier_prefix()}watch.editor."
        ):
            targets.append(f"{domain}/{path.stem}")
    return targets


def test_generated_launchers_send_requests_through_real_launch_agent(
    gui_domain, standins, http_origin
):
    name = f"launchers-{uuid4().hex[:22]}"
    target = f"{gui_domain}/{exit_label(name)}"
    paths = resolve_paths()
    program = standins.command()
    bundle = standins.app()
    http_port, socks_port = _listener_ports()
    paths.config_dir.mkdir(parents=True)
    paths.config.write_text(
        f'[exit.{name}]\nhosts = ["{standins.ssh_alias}"]\n'
        f"http_port = {http_port}\nsocks_port = {socks_port}\n"
        "\n[app.editor]\n"
        'program = ["editor"]\nprogram_args = ["--configured"]\n'
        f"bundle = [{json.dumps(str(bundle), ensure_ascii=False)}]\n"
        'bundle_flags = "chromium"\nreopen_after_update = true\n'
        'launcher_command = "editor-via-exit"\nlauncher_app = "Editor via Exit"\n'
    )
    command = paths.launcher_command("editor-via-exit")
    launcher = paths.launcher_app("Editor via Exit") / "Contents/MacOS/launcher"
    origin = f"http://origin.test:{http_origin.port}"
    request_variable = "LAUNCHVIATUNNEL_STANDIN_REQUEST"
    arguments = ["--forward", "two words", ""]

    def quit_watched_app(job, pid):
        _launchctl("print", job)
        with paths.watch_lock("editor").open() as lock:
            assert lock.read().strip() == str(pid)
            with pytest.raises(BlockingIOError):
                fcntl.flock(lock, fcntl.LOCK_SH | fcntl.LOCK_NB)
        assert standins.state.alive(pid)
        os.kill(pid, signal.SIGTERM)
        standins.wait_for(
            lambda _: _launchctl("print", job, check=False).returncode != 0,
            timeout=_START_TIMEOUT,
        )

    try:
        _run(_LVT, "apply")
        assert paths.launch_agent(name).is_file()
        _launchctl("print", target)
        state = _wait_for_up(paths, name, target)
        assert (state["http_port"], state["socks_port"]) == (http_port, socks_port)

        _run(
            command,
            *arguments,
            env=standins.env | {request_variable: f"{origin}/command"},
        )

        # The workspace stand-in starts a script whose actual process name is its interpreter.
        with standins.state.edit() as data:
            data["real_programs"].remove("ps")
        standins.state.update("workspace", update="2")
        _run(
            launcher,
            *arguments,
            env=standins.env
            | {
                request_variable: f"{origin}/app",
                "LAUNCHVIATUNNEL_LIMIT_WATCH_WAIT": "5",
            },
        )
        standins.wait_for(
            lambda data: len(data.get("application_responses", ())) == 2,
            timeout=_START_TIMEOUT,
        )
        (first,) = _watch_targets(standins, paths, gui_domain)
        cli, desktop = standins.state.read()["applications"]
        quit_watched_app(first, desktop["pid"])

        # The original job exits only after the new launch has acquired the watch.
        _, second = _watch_targets(standins, paths, gui_domain)
        assert second != first
        _, _, reopened = standins.state.read()["applications"]
        assert reopened["pid"] != desktop["pid"]
        http_proxy = f"http://{_LOOPBACK}:{http_port}"
        assert cli["executable"] == str(program)
        assert (
            desktop["executable"]
            == reopened["executable"]
            == str(bundle / "Contents/MacOS" / bundle.stem)
        )
        assert cli["args"] == ["--configured", *arguments]
        switches = [
            f"--proxy-server={http_proxy}",
            "--proxy-bypass-list=localhost;127.0.0.1;[::1]",
        ]
        assert desktop["args"] == [*switches, *arguments]
        assert reopened["args"] == switches
        assert request_variable not in reopened["env"]
        for launch in (cli, desktop, reopened):
            assert (
                launch["env"]["HTTP_PROXY"] == launch["env"]["http_proxy"] == http_proxy
            )
            assert launch["env"]["ALL_PROXY"] == f"socks5h://{_LOOPBACK}:{socks_port}"

        quit_watched_app(second, reopened["pid"])
        assert _watch_targets(standins, paths, gui_domain) == [first, second]
        assert not paths.watch_lock("editor").read_bytes()
        assert not list(paths.state_dir.glob("*.plist"))
        assert paths.watch_log("editor").read_text().splitlines() == [
            "Reopening app 'editor' after an update from build '1' to '2'."
        ]
    finally:
        with ExitStack() as cleanup:
            cleanup.callback(_bootout_if_loaded, target)
            for watch_target in _watch_targets(standins, paths, gui_domain):
                cleanup.callback(_bootout_if_loaded, watch_target)

    recordings = standins.state.read()
    assert len(recordings["applications"]) == 3
    assert recordings["application_responses"] == [
        {
            "pid": launch["pid"],
            "url": f"{origin}/{path}",
            "status": 200,
            "body": "hello from the origin\n",
        }
        for launch, path in ((cli, "command"), (desktop, "app"))
    ]
    assert [
        (request["method"], request["path"]) for request in http_origin.requests
    ] == [
        ("GET", "/command"),
        ("GET", "/app"),
    ]
    assert (
        recordings["socks_requests"]
        == [{"kind": "domain", "address": "origin.test", "port": http_origin.port}] * 2
    )


def test_gateway_sends_request_through_real_launch_agent(
    gui_domain, standins, http_origin
):
    name = f"gateway-{uuid4().hex[:24]}"
    target = f"{gui_domain}/{exit_label(name)}"
    paths = resolve_paths()
    bundle = standins.app()
    http_port, socks_port = _listener_ports()
    paths.config_dir.mkdir(parents=True)
    paths.config.write_text(
        f'[exit.{name}]\nhosts = ["{standins.ssh_alias}"]\n'
        f"http_port = {http_port}\nsocks_port = {socks_port}\n"
        "\n[app.editor]\n"
        f"bundle = [{json.dumps(str(bundle), ensure_ascii=False)}]\n"
        'bundle_flags = "chromium"\nlauncher_app = "Editor via Exit"\n'
        'launcher_mode = "gateway"\n'
    )
    launcher = paths.launcher_app("Editor via Exit") / "Contents/MacOS/launcher"
    url = f"http://origin.test:{http_origin.port}/gateway"
    caller = standins.env | {"LAUNCHVIATUNNEL_STANDIN_REQUEST": url}

    try:
        _run(_LVT, "apply")
        state = _wait_for_up(paths, name, target)
        assert (state["http_port"], state["socks_port"]) == (http_port, socks_port)
        process = standins.start([launcher, "--forward", "two words", ""], env=caller)
        (response,) = standins.wait_for(
            lambda data: data.get("application_responses"), timeout=_START_TIMEOUT
        )
        (app,) = standins.state.read()["applications"]
        assert app["pid"] == process.pid == response["pid"]
        assert app["args"] == [
            f"--proxy-server=http://{_LOOPBACK}:{http_port}",
            "--proxy-bypass-list=localhost;127.0.0.1;[::1]",
            "--forward",
            "two words",
            "",
        ]
        assert app["env"]["HTTP_PROXY"] == f"http://{_LOOPBACK}:{http_port}"
        assert (response["url"], response["status"], response["body"]) == (
            url,
            200,
            "hello from the origin\n",
        )
        (request,) = http_origin.requests
        assert (request["method"], request["path"]) == ("GET", "/gateway")
        assert standins.state.read()["socks_requests"] == [
            {"kind": "domain", "address": "origin.test", "port": http_origin.port}
        ]
        assert not _watch_targets(standins, paths, gui_domain)
    finally:
        _bootout_if_loaded(target)


def test_launch_agent_does_not_inherit_caller_path(gui_domain, standins):
    label = f"{identifier_prefix()}path.{uuid4().hex}"
    target = f"{gui_domain}/{label}"
    definition = standins.home / f"{label}.plist"
    output = standins.home / "launch-agent-path"
    errors = standins.home / "launch-agent-path.stderr"
    definition.write_bytes(
        plistlib.dumps(
            {
                "Label": label,
                "ProgramArguments": ["/bin/sh", "-c", 'printf "%s\\n" "$PATH"'],
                "EnvironmentVariables": {"HOME": str(standins.home)},
                "RunAtLoad": True,
                "StandardOutPath": str(output),
                "StandardErrorPath": str(errors),
            }
        )
    )
    definition.chmod(0o600)
    assert str(standins.bin) in os.environ["PATH"].split(os.pathsep)

    try:
        _launchctl("bootstrap", gui_domain, definition)
        deadline = time.monotonic() + _START_TIMEOUT
        while time.monotonic() < deadline:
            path_line = _read_output(output)
            if path_line.endswith("\n"):
                break
            time.sleep(0.05)
        else:
            job = _launchctl("print", target, check=False)
            pytest.fail(
                f"{target} did not print PATH.\n{job.stdout}{job.stderr}\n"
                f"{_read_output(errors)}"
            )
        path = path_line.removesuffix("\n")
        print(f"LaunchAgent PATH={path}")
        assert str(standins.bin) not in path.split(os.pathsep)
    finally:
        _bootout_if_loaded(target)
