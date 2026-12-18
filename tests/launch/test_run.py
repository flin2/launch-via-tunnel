# SPDX-License-Identifier: GPL-3.0-or-later

import json
import os
import socket
import subprocess
import sys
from contextlib import ExitStack
from dataclasses import replace
from pathlib import Path

import pytest

from launchviatunnel.config import load_config
from launchviatunnel.paths import resolve_paths
from launchviatunnel.proxy.state import write_state
from launchviatunnel.service.definition import render_definition
from launchviatunnel.service.marks import command_marker

_LVT = Path(sys.executable).with_name("lvt")


def _configure(
    *, program=(), bundle=(), program_args=(), app_exit="home", command=None
):
    paths = resolve_paths()
    paths.config_dir.mkdir(parents=True, exist_ok=True)
    source = (
        '[exit.home]\nhosts = ["server"]\nsocks_port = 17881\nhttp_port = 17880\n'
        '[exit.office]\nhosts = ["server-vm"]\nsocks_port = 17883\nhttp_port = 17882\n'
    )
    if app_exit is not None:
        source += (
            f"[app.assistant]\nexit = {json.dumps(app_exit)}\n"
            f"program = {json.dumps([str(path) for path in program])}\n"
            f"program_args = {json.dumps(program_args)}\n"
            f"bundle = {json.dumps([str(path) for path in bundle])}\n"
        )
        if command is not None:
            source += f"launcher_command = {json.dumps(command)}\n"
    paths.config.write_text(source)
    return load_config(paths.config).require_exit("home")


def _install(config, name="home"):
    paths = resolve_paths()
    definition = paths.launch_agent(name)
    definition.parent.mkdir(parents=True, exist_ok=True)
    definition.write_bytes(
        render_definition(paths, name, config, lvt=_LVT, check_executable=None)
    )


@pytest.fixture
def publish_ready(monkeypatch):
    monkeypatch.setenv("LAUNCHVIATUNNEL_LIMIT_READY_WAIT", "5")
    with ExitStack() as servers:

        def publish(config, *, digest=None, name="home"):
            socks = servers.enter_context(socket.create_server(("127.0.0.1", 0)))
            http = servers.enter_context(socket.create_server(("127.0.0.1", 0)))
            ports = socks.getsockname()[1], http.getsockname()[1]
            running = replace(config, socks_port=ports[0], http_port=ports[1])
            write_state(
                resolve_paths(),
                name,
                running,
                applied_digest=config.digest if digest is None else digest,
                phase="up",
            )
            return ports

        yield publish


def _run(standins, *args):
    return subprocess.run(
        [_LVT, "run", *args],
        env=standins.env,
        capture_output=True,
        text=True,
        timeout=8,
        check=False,
    )


def _start(standins, *args, env=None):
    return standins.start(
        [_LVT, "run", *args],
        env=env,
        stdout=subprocess.PIPE,
        stderr=subprocess.PIPE,
        text=True,
    )


def _assert_no_launch(standins):
    records = standins.state.read()
    assert not records.get("applications")
    assert not records.get("calls")


def test_run_selects_first_executable_and_preserves_args_pid_and_environment(
    standins, publish_ready
):
    early = standins.bin / "not-executable"
    early.write_text("not executable\n")
    chosen = standins.bin / "assistant-link"
    chosen.symlink_to(standins.command("assistant"))
    later = standins.command("alternate")
    fixed = ("--preset", "configured value")
    user_args = ("--flag", "two words", "--", "", '${literal}; "quoted"')
    config = _configure(
        program=(standins.bin / "missing", standins.bin, early, chosen, later),
        program_args=fixed,
    )
    _install(config)
    socks_port, http_port = publish_ready(config)
    caller = standins.env | {"LVT_CALLER_VALUE": "caller value", "HTTP_PROXY": "old"}

    launcher = _start(standins, "assistant", *user_args, env=caller)
    output, error = launcher.communicate(timeout=8)

    assert launcher.returncode == 0, error
    assert not output and not error
    (record,) = standins.state.read()["applications"]
    assert record["pid"] == launcher.pid
    assert record["executable"] == str(chosen)
    assert record["args"] == [*fixed, *user_args]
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


def test_run_looks_up_a_bare_program_past_a_generated_command(
    standins, publish_ready, monkeypatch
):
    program = standins.command("assistant")
    config = _configure(program=("assistant",), command="assistant")
    _install(config)
    publish_ready(config)
    stub = resolve_paths().launcher_command("assistant")
    stub.parent.mkdir(parents=True)
    stub.write_text(f"#!/bin/sh\n{command_marker('assistant')}\nexit 91\n")
    stub.chmod(0o700)
    fifo = standins.home / "other-bin" / "assistant"
    fifo.parent.mkdir()
    os.mkfifo(fifo, mode=0o700)
    monkeypatch.setitem(
        standins.variables,
        "PATH",
        os.pathsep.join(map(str, (stub.parent, fifo.parent, standins.bin))),
    )

    result = _run(standins, "assistant")

    assert result.returncode == 0, result.stderr
    (record,) = standins.state.read()["applications"]
    assert record["executable"] == str(program)


def test_exec_skips_generated_command_for_another_exit(standins, publish_ready):
    paths = resolve_paths()
    real = standins.command("real-assistant")
    program = standins.bin / "assistant"
    program.symlink_to(real)
    home = _configure(program=("assistant", real), command="assistant")
    office = load_config(paths.config).require_exit("office")
    _install(home)
    _install(office, "office")
    _, home_port = publish_ready(home)
    _, office_port = publish_ready(office, name="office")
    stub = paths.launcher_command("assistant")
    stub.parent.mkdir(parents=True)
    stub.write_text(
        f'#!/bin/sh\n{command_marker("assistant")}\nexec "{_LVT}" run assistant "$@"\n'
    )
    stub.chmod(0o700)

    def execute(command):
        return subprocess.run(
            [_LVT, "exec", "--exit", "office", "--", command, "x"],
            env=standins.env
            | {"PATH": os.pathsep.join(map(str, (stub.parent, standins.bin)))},
            capture_output=True,
            text=True,
            timeout=8,
            check=False,
        )

    result = execute("assistant")
    assert result.returncode == 0, result.stderr
    (record,) = standins.state.read()["applications"]
    assert record["executable"] == str(program)
    assert record["args"] == ["x"]
    assert record["env"]["HTTP_PROXY"] == f"http://127.0.0.1:{office_port}"

    program.unlink()
    missing = execute("assistant")
    assert missing.returncode == 1
    assert "assistant" in missing.stderr
    assert standins.state.read()["applications"] == [record]

    explicit = execute(stub)
    assert explicit.returncode == 0, explicit.stderr
    _, direct = standins.state.read()["applications"]
    assert direct["env"]["HTTP_PROXY"] == f"http://127.0.0.1:{home_port}"


def test_run_reports_every_missing_candidate_without_starting_service(standins):
    absolute = standins.bin / "missing"
    bare = "lvt-fixture-missing-program"
    _configure(program=(absolute, bare))

    result = _run(standins, "assistant")

    assert result.returncode == 1
    assert not result.stdout
    assert str(absolute) in result.stderr and bare in result.stderr
    _assert_no_launch(standins)


@pytest.mark.parametrize(
    ("app_name", "message"),
    [("assistant", "no program candidates"), ("unknown", "Unknown app 'unknown'")],
)
def test_run_reports_app_usage_errors(standins, app_name, message):
    _configure(bundle=(standins.home / "Example Assistant.app",))

    result = _run(standins, app_name)

    assert result.returncode == 2
    assert not result.stdout
    assert message in result.stderr
    _assert_no_launch(standins)


@pytest.mark.parametrize("use_path", [False, True])
def test_run_refuses_program_resolving_outside_test_home(standins, tmp_path, use_path):
    outside = tmp_path / "outside"
    outside.write_text("#!/bin/sh\nexit 37\n")
    outside.chmod(0o700)
    symlink = standins.bin / "assistant"
    symlink.symlink_to(outside)
    _configure(program=(symlink.name if use_path else symlink,))

    result = _run(standins, "assistant")

    assert result.returncode == 86
    assert str(symlink) in result.stderr
    assert "inside test HOME" in result.stderr
    _assert_no_launch(standins)


def test_run_refuses_a_changed_exit_digest(standins, publish_ready):
    config = _configure(program=(standins.command("assistant"),))
    _install(config)
    publish_ready(config, digest=replace(config, hosts=("previous-server",)).digest)

    result = _run(standins, "assistant")

    assert result.returncode == 1
    assert not result.stdout
    assert "settings changed" in result.stderr and "lvt apply" in result.stderr
    assert not standins.state.read().get("applications")


@pytest.mark.parametrize("new_exit", ["office", None])
def test_run_refuses_app_reassigned_during_readiness(standins, publish_ready, new_exit):
    program = standins.command("assistant")
    config = _configure(program=(program,))
    _install(config)
    launcher = _start(standins, "assistant")
    standins.wait_for(lambda records: records.get("agents"))
    assert launcher.poll() is None
    _configure(program=(program,), app_exit=new_exit)
    publish_ready(config)

    output, error = launcher.communicate(timeout=8)

    assert launcher.returncode == 1
    assert not output
    assert "App 'assistant' no longer uses exit 'home'" in error
    assert not standins.state.read().get("applications")


def test_run_returns_the_program_exit_code(standins, publish_ready):
    program = standins.bin / "assistant"
    program.write_text("#!/bin/sh\nexit 37\n")
    program.chmod(0o700)
    config = _configure(program=(program,))
    _install(config)
    publish_ready(config)

    result = _run(standins, "assistant")

    assert result.returncode == 37
    assert not result.stdout and not result.stderr
