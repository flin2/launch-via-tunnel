# SPDX-License-Identifier: GPL-3.0-or-later

import os
import select
import signal
import subprocess
import sys
import tempfile
import time

import pytest

from launchviatunnel.limits import seconds
from launchviatunnel.names import (
    bundle_identifier,
    exit_label,
    is_launcher_app,
    is_launcher_command,
    is_name,
)
from launchviatunnel.paths import resolve_paths
from launchviatunnel.run import (
    SSH_OPTIONS,
    run_program,
    start_process,
    system_program,
    terminate,
)


@pytest.fixture
def test_home(tmp_path, monkeypatch):
    base = tmp_path / "base"
    home = base / "home"
    home.mkdir(parents=True)
    monkeypatch.setenv("HOME", str(home))
    monkeypatch.setenv("LAUNCHVIATUNNEL_TEST_BASE", str(base))
    monkeypatch.setenv("LAUNCHVIATUNNEL_TEST", "1")
    return home


@pytest.mark.parametrize("name", ["a", "exit-2", "a" * 32])
def test_valid_names(name):
    assert is_name(name)


@pytest.mark.parametrize("name", ["", "a" * 33, "1a", "A", "a_b", "é", "a\n", "a/b"])
def test_invalid_names(name):
    assert not is_name(name)


@pytest.mark.parametrize("name", ["", "a/b", "/absolute", "a\0b"])
def test_generated_names_must_be_single_components(name):
    assert not is_launcher_app(name)
    assert not is_launcher_command(name)


def test_generated_names_and_reserved_commands():
    assert is_launcher_app("Example Editor")
    assert is_launcher_command("editor-via-exit")
    for name in (".", "..", "lvt", "launchviatunnel"):
        assert not is_launcher_command(name)
    assert is_launcher_app("lvt")


def test_locations_under_test_home(test_home):
    paths = resolve_paths()
    assert paths.home == test_home
    assert paths.config_dir == test_home / ".config/launchviatunnel"
    assert paths.config == test_home / ".config/launchviatunnel/config.toml"
    assert paths.state_dir == test_home / ".local/state/launchviatunnel"
    assert (
        paths.state_file("office")
        == test_home / ".local/state/launchviatunnel/office.json"
    )
    assert paths.log_dir == test_home / "Library/Logs/launchviatunnel"
    assert paths.exit_log("office") == paths.log_dir / "office.log"
    assert paths.watch_log("editor") == paths.log_dir / "watch-editor.log"
    assert paths.launch_agents_dir == test_home / "Library/LaunchAgents"
    assert (
        paths.launch_agent("office")
        == paths.launch_agents_dir / "launchviatunnel-test.exit.office.plist"
    )
    assert paths.applications_dir == test_home / "Applications"
    assert (
        paths.launcher_app("Example Editor")
        == paths.applications_dir / "Example Editor.app"
    )
    assert paths.commands_dir == test_home / ".local/bin"
    assert (
        paths.launcher_command("editor-via-exit")
        == paths.commands_dir / "editor-via-exit"
    )
    assert list(test_home.iterdir()) == []


@pytest.mark.parametrize(
    "method",
    [
        "state_file",
        "exit_log",
        "watch_log",
        "launch_agent",
        "launcher_app",
        "launcher_command",
    ],
)
def test_named_paths_reject_nested_names(test_home, method):
    with pytest.raises(ValueError, match="Invalid"):
        getattr(resolve_paths(), method)("../outside")


@pytest.mark.parametrize("use_link", [False, True])
def test_home_outside_test_base(test_home, tmp_path, monkeypatch, capsys, use_link):
    outside = tmp_path / "outside"
    outside.mkdir()
    candidate = outside
    if use_link:
        candidate = test_home.parent / "link"
        candidate.symlink_to(outside, target_is_directory=True)
    monkeypatch.setenv("HOME", str(candidate))
    with pytest.raises(SystemExit) as error:
        resolve_paths()
    assert error.value.code == 86
    assert str(candidate) in capsys.readouterr().err
    assert list(outside.iterdir()) == []


def test_home_cannot_be_test_base(test_home, monkeypatch, capsys):
    monkeypatch.setenv("HOME", str(test_home.parent))
    with pytest.raises(SystemExit) as error:
        resolve_paths()
    assert error.value.code == 86
    assert str(test_home.parent) in capsys.readouterr().err


@pytest.mark.parametrize(
    "relative_path",
    [
        ".config/launchviatunnel",
        ".config/launchviatunnel/config.toml",
        ".local/state/launchviatunnel",
        "Library/Logs/launchviatunnel",
        "Library/LaunchAgents",
        "Applications",
        ".local/bin",
    ],
)
def test_paths_that_resolve_outside_home_are_refused(test_home, capsys, relative_path):
    sibling = test_home.parent / "other-home"
    sibling.mkdir()
    path = test_home / relative_path
    path.parent.mkdir(parents=True, exist_ok=True)
    path.symlink_to(sibling / "uncreated", target_is_directory=path.suffix != ".toml")
    with pytest.raises(SystemExit) as error:
        resolve_paths()
    assert error.value.code == 86
    assert str(path) in capsys.readouterr().err
    assert list(sibling.iterdir()) == []


def test_nested_directory_symlink_outside_home_is_refused(test_home, capsys):
    sibling = test_home.parent / "other-home"
    sibling.mkdir()
    (test_home / ".config").symlink_to(sibling, target_is_directory=True)
    with pytest.raises(SystemExit) as error:
        resolve_paths()
    assert error.value.code == 86
    assert str(test_home / ".config/launchviatunnel") in capsys.readouterr().err
    assert list(sibling.iterdir()) == []


def test_symlink_loop_is_refused(test_home, capsys):
    directory = test_home / "Applications"
    directory.symlink_to(directory)
    with pytest.raises(SystemExit) as error:
        resolve_paths()
    assert error.value.code == 86
    assert str(directory) in capsys.readouterr().err


def test_named_artifact_symlink_outside_home_is_refused(test_home, capsys):
    paths = resolve_paths()
    state = paths.state_file("office")
    state.parent.mkdir(parents=True)
    outside = test_home.parent / "outside.json"
    state.symlink_to(outside)
    with pytest.raises(SystemExit) as error:
        paths.state_file("office")
    assert error.value.code == 86
    assert str(state) in capsys.readouterr().err
    assert not outside.exists()


def test_test_base_symlink_is_resolved(test_home, tmp_path, monkeypatch):
    base_link = tmp_path / "linked-base"
    base_link.symlink_to(test_home.parent, target_is_directory=True)
    home_link = base_link / "linked-home"
    home_link.symlink_to(test_home, target_is_directory=True)
    monkeypatch.setenv("LAUNCHVIATUNNEL_TEST_BASE", str(base_link))
    monkeypatch.setenv("HOME", str(home_link))
    assert resolve_paths().config == home_link / ".config/launchviatunnel/config.toml"


def test_default_test_base(test_home, monkeypatch):
    monkeypatch.delenv("LAUNCHVIATUNNEL_TEST_BASE")
    monkeypatch.setattr(tempfile, "tempdir", str(test_home.parent))
    assert resolve_paths().home == test_home


@pytest.mark.parametrize("switch", ["0", "", "true", None])
def test_only_one_enables_test_mode(test_home, tmp_path, monkeypatch, switch):
    monkeypatch.setenv("HOME", str(tmp_path))
    if switch is None:
        monkeypatch.delenv("LAUNCHVIATUNNEL_TEST")
    else:
        monkeypatch.setenv("LAUNCHVIATUNNEL_TEST", switch)
    assert resolve_paths().home == tmp_path
    assert exit_label("office") == "launchviatunnel.exit.office"
    assert bundle_identifier("editor") == "launchviatunnel.launcher.editor"


def test_test_mode_labels(test_home):
    assert exit_label("office") == "launchviatunnel-test.exit.office"
    assert bundle_identifier("editor") == "launchviatunnel-test.launcher.editor"


def test_default_limits_and_test_overrides(monkeypatch):
    expected = {
        "check": 20,
        "login": 12,
        "port_wait": 15,
        "retry_pause": 15,
        "ready_wait": 90,
        "watch_wait": 600,
        "check_request": 20,
        "connect": 30,
        "response_header": 300,
        "terminate": 3,
        "unload_wait": 10,
    }
    monkeypatch.delenv("LAUNCHVIATUNNEL_TEST", raising=False)
    for name in expected:
        monkeypatch.setenv(f"LAUNCHVIATUNNEL_LIMIT_{name.upper()}", "0.25")
    assert {name: seconds(name) for name in expected} == expected
    monkeypatch.setenv("LAUNCHVIATUNNEL_TEST", "1")
    assert {seconds(name) for name in expected} == {0.25}


@pytest.mark.parametrize("value", ["-0.1", "nan", "inf", "one"])
def test_invalid_test_limit(value, monkeypatch):
    monkeypatch.setenv("LAUNCHVIATUNNEL_TEST", "1")
    monkeypatch.setenv("LAUNCHVIATUNNEL_LIMIT_CHECK", value)
    with pytest.raises(ValueError, match="LAUNCHVIATUNNEL_LIMIT_CHECK"):
        seconds("check")


@pytest.mark.parametrize(
    ("name", "fixed"),
    [
        ("ssh", "/usr/bin/ssh"),
        ("launchctl", "/bin/launchctl"),
        ("ps", "/bin/ps"),
        ("osascript", "/usr/bin/osascript"),
        ("iconutil", "/usr/bin/iconutil"),
        ("lsof", "/usr/sbin/lsof"),
    ],
)
def test_system_program_paths(name, fixed, tmp_path, monkeypatch):
    paths = [tmp_path / directory for directory in ("blocked", "first", "second")]
    for path in paths:
        path.mkdir()
        program = path / name
        program.write_text("#!/bin/sh\nexit 0\n")
        program.chmod(0o600 if path == paths[0] else 0o700)
    monkeypatch.setenv("PATH", os.pathsep.join(map(str, paths)))
    with monkeypatch.context() as platform:
        platform.setattr(sys, "platform", "darwin")
        platform.delenv("LAUNCHVIATUNNEL_TEST", raising=False)
        assert system_program(name) == fixed
        platform.setenv("LAUNCHVIATUNNEL_TEST", "1")
        assert system_program(name) == str(paths[1] / name)
        platform.setattr(sys, "platform", "linux")
        platform.delenv("LAUNCHVIATUNNEL_TEST")
        assert system_program(name) == (
            str(paths[1] / name) if name == "lsof" else fixed
        )


def test_missing_program_in_test_mode(test_home, monkeypatch):
    monkeypatch.setenv("PATH", "")
    with pytest.raises(FileNotFoundError, match="ssh"):
        system_program("ssh")


def test_fixed_ssh_options():
    assert " ".join(SSH_OPTIONS) == (
        "-T -S none -o ControlMaster=no -o ControlPersist=no -o BatchMode=yes "
        "-o ConnectTimeout=5 -o ServerAliveInterval=15 -o ServerAliveCountMax=2 -o ForwardAgent=no "
        "-o ForkAfterAuthentication=no"
    )


def test_run_without_a_shell_and_closed_input():
    argument = "hello; * | $PATH"
    result = run_program(
        [
            sys.executable,
            "-c",
            "import sys; print(sys.stdin.read() + sys.argv[1])",
            argument,
        ],
        timeout=5,
        capture_output=True,
        text=True,
    )
    assert result.returncode == 0
    assert result.stdout == argument + "\n"
    assert result.stderr == ""


def test_child_overrunning_limit_is_killed(test_home, monkeypatch):
    monkeypatch.setenv("LAUNCHVIATUNNEL_LIMIT_TERMINATE", "0.05")
    killpg = os.killpg
    signals = []

    def signal_group(group, sig):
        signals.append(sig)
        killpg(group, sig)

    monkeypatch.setattr(os, "killpg", signal_group)
    code = """
import os
import signal
import time

signal.signal(signal.SIGTERM, signal.SIG_IGN)
print(os.getpid(), flush=True)
time.sleep(60)
"""
    with pytest.raises(subprocess.TimeoutExpired) as error:
        run_program([sys.executable, "-c", code], timeout=1, capture_output=True)
    pid = int(error.value.output)
    # A group probe can fail with EPERM while the leader is exiting on macOS.
    assert signals == [signal.SIGTERM, signal.SIGKILL]
    with pytest.raises(ProcessLookupError):
        os.kill(pid, 0)


def test_terminate_exited_unreaped_leader():
    with start_process([sys.executable, "-c", "pass"]) as process:
        # Observe the zombie without poll() or wait(), which would reap it before terminate().
        deadline = time.monotonic() + 5
        while True:
            state = subprocess.check_output(
                ["/bin/ps", "-o", "stat=", "-p", str(process.pid)], text=True
            )
            if state.strip().startswith("Z"):
                break
            assert time.monotonic() < deadline, f"child state: {state!r}"
            time.sleep(0.01)
        terminate(process)
        assert process.returncode == 0


@pytest.mark.parametrize("leader_exits_first", [False, True])
def test_termination_reaches_helper_after_leader_exits(
    test_home, monkeypatch, leader_exits_first
):
    monkeypatch.setenv("LAUNCHVIATUNNEL_LIMIT_TERMINATE", "0.05")
    leader = """
import subprocess
import sys
import time

subprocess.Popen([sys.executable, "-c", sys.argv[1]])
if sys.argv[2] == "wait":
    time.sleep(60)
"""
    helper = """
import os
import signal
import time

signal.signal(signal.SIGTERM, signal.SIG_IGN)
print(os.getpgrp(), flush=True)
time.sleep(60)
"""
    mode = "exit" if leader_exits_first else "wait"
    with start_process(
        [sys.executable, "-c", leader, helper, mode], stdout=subprocess.PIPE, text=True
    ) as process:
        try:
            assert select.select([process.stdout], [], [], 5)[0]
            assert int(process.stdout.readline()) == process.pid
            if leader_exits_first:
                assert process.wait(timeout=5) == 0
            terminate(process)
            # The helper inherits stdout, so EOF confirms that it was killed.
            assert process.communicate(timeout=5)[0] == ""
            assert process.returncode == (0 if leader_exits_first else -signal.SIGTERM)
        finally:
            try:
                os.killpg(process.pid, signal.SIGKILL)
            except ProcessLookupError:
                pass
