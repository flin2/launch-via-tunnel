# SPDX-License-Identifier: GPL-3.0-or-later

import errno
import hashlib
import json
import os
import plistlib
import shlex
import signal
import socket
import stat
import subprocess
import sys
import time
from argparse import Namespace
from pathlib import Path

import pytest

from launchviatunnel.names import exit_label
from launchviatunnel.paths import resolve_paths
from launchviatunnel.proxy.state import read_state
from launchviatunnel.run import terminate
from launchviatunnel.service import apply as service_apply
from launchviatunnel.service import launchd

_LVT = Path(sys.executable).with_name("lvt").absolute()


@pytest.fixture
def paths():
    return resolve_paths()


@pytest.fixture
def configure(paths):
    paths.config_dir.mkdir(parents=True)

    def write(*hosts, ports=(17881, 17880), other_exit=None, extra=""):
        socks_port, http_port = ports
        source = (
            f"[exit.home]\nhosts = {json.dumps(hosts)}\n"
            f"socks_port = {socks_port}\nhttp_port = {http_port}\n"
            f"{extra}\n"
        )
        if other_exit is not None:
            source += (
                '[exit.office]\nhosts = ["third"]\nsocks_port = 17883\nhttp_port = 17882\n'
                f"{other_exit}\n"
            )
        paths.config.write_text(source)

    return write


def _invoke(standins, *args, lvt=_LVT, cwd=None, env=None):
    return subprocess.run(
        [lvt, *args],
        cwd=cwd,
        env=standins.env if env is None else env,
        check=False,
        capture_output=True,
        text=True,
        timeout=12,
    )


def _ok(standins, *args, **kwargs):
    result = _invoke(standins, *args, **kwargs)
    assert result.returncode == 0, result.stderr
    return result.stderr.splitlines()


def _calls(standins):
    return [
        call["args"]
        for call in standins.state.read().get("calls", ())
        if call["program"] == "launchctl"
    ]


def _target(name="home"):
    return f"gui/{os.getuid()}/{exit_label(name)}"


def _bootstrap(path):
    return ["bootstrap", f"gui/{os.getuid()}", str(path)]


def _snapshot(paths):
    entries = (
        paths.home / ".config",
        paths.home / ".local",
        paths.home / "Library",
    )
    listing = {}
    for directory in entries:
        if directory.exists():
            for path in (directory, *directory.rglob("*")):
                info = path.lstat()
                listing[path] = info.st_size, info.st_mtime_ns, info.st_mode
    return listing


def test_dry_run_fresh_apply_and_idempotence(standins, paths, configure):
    configure("first", extra='check = ["check", "{host}"]')
    definition = paths.launch_agent("home")
    before = _snapshot(paths)
    env = standins.env | {"LAUNCHVIATUNNEL_CHECK_EXECUTABLE": "/missing/previous-check"}
    assert _ok(standins, "apply", "--dry-run", env=env) == [f"create {definition}"]
    assert _snapshot(paths) == before
    assert _calls(standins) == [["print", _target()]]

    assert _ok(standins, "apply", env=env, lvt="./lvt", cwd=_LVT.parent) == [
        f"create {definition}"
    ]
    assert _calls(standins)[-2:] == [["enable", _target()], _bootstrap(definition)]
    installed = plistlib.loads(definition.read_bytes())
    assert installed["ProgramArguments"] == [str(_LVT.resolve()), "serve", "home"]
    assert installed["EnvironmentVariables"]["LAUNCHVIATUNNEL_CHECK_EXECUTABLE"] == str(
        standins.bin / "check"
    )
    assert stat.S_IMODE(definition.stat().st_mode) == 0o600
    for directory in (paths.state_dir, paths.log_dir):
        assert stat.S_IMODE(directory.stat().st_mode) == 0o700

    before = _snapshot(paths)
    assert _ok(standins, "apply") == [f"unchanged {definition}"]
    assert _snapshot(paths) == before
    assert len([call for call in _calls(standins) if call[0] == "bootstrap"]) == 1
    assert not any(call[0] == "bootout" for call in _calls(standins))


@pytest.mark.parametrize(
    ("changed", "failure"), (("hosts", "bootout"), ("version", "timeout"))
)
def test_changed_definition_restarts_after_failed_unload(
    standins, paths, configure, changed, failure
):
    configure("first")
    _ok(standins, "apply")
    definition = paths.launch_agent("home")
    old = plistlib.loads(definition.read_bytes())
    if changed == "hosts":
        configure("second")
    else:
        old["EnvironmentVariables"]["LAUNCHVIATUNNEL_APPLIED_VERSION"] = "0.0.0"
        definition.write_bytes(plistlib.dumps(old))
    before = _snapshot(paths)
    original = definition.read_bytes()

    if failure == "bootout":
        launchctl = standins.bin / "launchctl"
        backend = launchctl.with_name("launchctl-backend")
        launchctl.rename(backend)
        launchctl.write_text(
            '#!/bin/sh\nif [ "$1" = bootout ]; then exit 7; fi\n'
            f'exec {shlex.quote(str(backend))} "$@"\n'
        )
        launchctl.chmod(0o700)
        error_message = "launchctl bootout failed"
    else:
        standins.state.update(
            "agents", **{_target(): {"loaded": True, "unload_polls": -1}}
        )
        error_message = f"waiting for {exit_label('home')} to unload"
    result = _invoke(
        standins,
        "apply",
        env=standins.env | {"LAUNCHVIATUNNEL_LIMIT_UNLOAD_WAIT": "1.3"},
    )
    assert result.returncode == 1
    assert error_message in result.stderr
    after = _snapshot(paths)
    # Creating and removing the staging file changes its directory's mtime.
    for snapshot in (before, after):
        size, _, mode = snapshot[definition.parent]
        snapshot[definition.parent] = (size, 0, mode)
    assert after == before
    assert definition.read_bytes() == original
    if failure == "bootout":
        backend.replace(launchctl)

    standins.state.update("agents", **{_target(): {"loaded": True, "unload_polls": 2}})
    offset = len(_calls(standins))
    assert _ok(standins, "apply") == [f"replace {definition}"]
    assert _calls(standins)[offset:] == [
        ["print", _target()],
        ["print", _target()],
        ["bootout", _target()],
        *([["print", _target()]] * 4),
        ["enable", _target()],
        _bootstrap(definition),
    ]
    installed = definition.read_bytes()
    assert installed != original
    assert (
        standins.state.read()["agents"][_target()]["plist_sha256"]
        == hashlib.sha256(installed).hexdigest()
    )


@pytest.mark.parametrize("race", ("during-plan", "before-publish", "late-unload-fails"))
def test_replace_after_proxy_bootstraps_old_release(
    standins, paths, configure, monkeypatch, race
):
    configure("first")
    _ok(standins, "apply")
    _ok(standins, "proxy", "stop", "home")
    definition = paths.launch_agent("home")
    current = definition.read_bytes()
    old = plistlib.loads(current)
    old["EnvironmentVariables"]["LAUNCHVIATUNNEL_APPLIED_VERSION"] = "0.0.0"
    old_bytes = plistlib.dumps(old)
    definition.write_bytes(old_bytes)
    observed = service_apply if race == "during-plan" else launchd
    is_loaded = observed.is_loaded

    def concurrent_start(label):
        loaded = is_loaded(label)
        assert not loaded and definition.read_bytes() == old_bytes
        monkeypatch.setattr(observed, "is_loaded", is_loaded)
        launchd.load(label, definition)
        if race == "late-unload-fails":
            standins.state.update(
                "agents", **{_target(): {"loaded": True, "unload_polls": -1}}
            )
        return loaded

    monkeypatch.setattr(observed, "is_loaded", concurrent_start)
    monkeypatch.setattr(sys, "argv", [str(_LVT)])
    offset = len(_calls(standins))
    with monkeypatch.context() as limit:
        if race == "late-unload-fails":
            limit.setenv("LAUNCHVIATUNNEL_LIMIT_UNLOAD_WAIT", "0.3")
        report = service_apply.apply(Namespace(dry_run=False), paths)
    if race == "late-unload-fails":
        assert report.exit_code == 1 and report.problems[0].code == "unload-timeout"
        assert definition.read_bytes() == old_bytes
        standins.state.update("agents", **{_target(): {"loaded": True}})
        assert _ok(standins, "apply") == [f"replace {definition}"]
    else:
        assert report.exit_code == 0, report.problems
        assert report.message == f"replace {definition}"
        actions = [call[0] for call in _calls(standins)[offset:] if call[0] != "print"]
        assert actions == ["enable", "bootstrap", "bootout", "enable", "bootstrap"]
    assert definition.read_bytes() == current
    assert (
        standins.state.read()["agents"][_target()]["plist_sha256"]
        == hashlib.sha256(current).hexdigest()
    )
    assert _ok(standins, "apply") == [f"unchanged {definition}"]


@pytest.mark.parametrize(
    ("sig", "ignore"),
    ((signal.SIGTERM, False), (signal.SIGHUP, False), (signal.SIGHUP, True)),
)
def test_signal_during_replacement(standins, paths, configure, sig, ignore):
    configure("first")
    _ok(standins, "apply")
    definition = paths.launch_agent("home")
    old_bytes = definition.read_bytes()
    configure("second")
    standins.state.update("agents", **{_target(): {"loaded": True, "unload_polls": -1}})
    previous = signal.signal(sig, signal.SIG_IGN if ignore else signal.SIG_DFL)
    try:
        process = standins.start([_LVT, "apply"])
    finally:
        signal.signal(sig, previous)
    standins.wait_for(
        lambda state: state["agents"][_target()].get("remaining_polls") == -1
    )
    process.send_signal(sig)
    if ignore:
        standins.state.update("agents", **{_target(): {"loaded": False}})
        assert process.wait(timeout=5) == 0
    else:
        assert process.wait(timeout=5) == -sig
        assert definition.read_bytes() == old_bytes
        assert list(definition.parent.iterdir()) == [definition]
        standins.state.update("agents", **{_target(): {"loaded": True}})
        assert _ok(standins, "apply") == [f"replace {definition}"]
    assert definition.read_bytes() != old_bytes
    _ok(standins, "remove")
    assert list(definition.parent.iterdir()) == []


def test_staging_failure_keeps_previous_service_loaded(
    standins, paths, configure, monkeypatch
):
    configure("first")
    _ok(standins, "apply")
    definition = paths.launch_agent("home")
    original = definition.read_bytes()
    configure("second")

    def fail_staging(*args, **kwargs):
        raise OSError(errno.ENOSPC, "No space left on device")

    monkeypatch.setattr(service_apply, "NamedTemporaryFile", fail_staging)
    monkeypatch.setattr(sys, "argv", [str(_LVT)])
    offset = len(_calls(standins))
    report = service_apply.apply(Namespace(dry_run=False), paths)
    assert report.exit_code == 1
    assert report.problems[0].code == "service-file-failed"
    assert definition.read_bytes() == original
    assert ["bootout", _target()] not in _calls(standins)[offset:]
    assert launchd.is_loaded(definition.stem)


def test_rename_releases_ports_before_replacement_bootstrap(standins, paths, configure):
    configure("first")
    _ok(standins, "apply")
    paths.config.write_text(
        paths.config.read_text().replace("[exit.home]", "[exit.office]")
    )
    old = paths.launch_agent("home")
    new = paths.launch_agent("office")
    offset = len(_calls(standins))
    assert _ok(standins, "apply") == [f"delete {old}", f"create {new}"]
    calls = _calls(standins)[offset:]
    assert calls.index(["bootout", _target()]) < calls.index(_bootstrap(new))


def test_load_equal_inactive_definition_without_rewriting(standins, paths, configure):
    configure("first")
    _ok(standins, "apply")
    _ok(standins, "proxy", "stop", "home")
    definition = paths.launch_agent("home")
    content = plistlib.dumps(
        plistlib.loads(definition.read_bytes()), fmt=plistlib.FMT_BINARY
    )
    definition.write_bytes(content)
    before = _snapshot(paths)
    assert _ok(standins, "apply") == [f"load {definition}"]
    assert _snapshot(paths) == before
    assert definition.read_bytes() == content
    assert _calls(standins)[-1] == _bootstrap(definition)


def test_invalid_app_configuration_refuses_before_service_work(
    standins, paths, configure
):
    configure("first", extra='[app.editor]\nexit = "missing"')
    before = _snapshot(paths)
    result = _invoke(standins, "apply")
    assert result.returncode == 2
    assert "app.editor" in result.stderr
    assert _snapshot(paths) == before
    assert not _calls(standins)


def test_missing_check_refuses_before_any_exit_is_touched(standins, paths, configure):
    configure("first", other_exit='check = ["missing-probe", "{host}"]')
    before = _snapshot(paths)
    env = standins.env | {
        "LAUNCHVIATUNNEL_CHECK_EXECUTABLE": str(standins.bin / "check")
    }
    result = _invoke(standins, "apply", env=env)
    assert result.returncode == 1
    assert "office" in result.stderr and "missing-probe" in result.stderr
    assert _snapshot(paths) == before
    assert not _calls(standins)


@pytest.mark.parametrize("entry", ("file", "broken-symlink", "marked-target-symlink"))
def test_unmarked_entry_refuses_before_any_exit_is_touched(
    standins, paths, configure, entry
):
    configure("first", other_exit="")
    conflict = paths.launch_agent("office")
    conflict.parent.mkdir(parents=True)
    if entry == "file":
        conflict.write_bytes(plistlib.dumps({"Label": "example.office"}))
    else:
        target = paths.home / "elsewhere" / conflict.name
        if entry == "marked-target-symlink":
            target.parent.mkdir()
            target.write_bytes(plistlib.dumps({"Label": exit_label("office")}))
        conflict.symlink_to(target)
    before = _snapshot(paths)
    result = _invoke(standins, "apply")
    assert result.returncode == 1
    assert str(conflict) in result.stderr
    assert _snapshot(paths) == before
    assert not _calls(standins)


@pytest.mark.parametrize("character", ('"', "$", "`", "\\", "\r", "\n"))
def test_rejects_forbidden_resolved_lvt_path(standins, paths, configure, character):
    configure("first")
    executable = paths.home / f"lvt{character}"
    executable.write_bytes(_LVT.read_bytes())
    executable.chmod(0o700)
    alias = paths.home / "lvt"
    alias.symlink_to(executable)
    before = _snapshot(paths)
    result = _invoke(standins, "apply", lvt=alias)
    assert result.returncode == 1
    assert "running lvt executable" in result.stderr
    assert _snapshot(paths) == before
    assert not _calls(standins)


def test_rejects_running_module_path_without_executable_mode(
    standins, paths, configure
):
    configure("first")
    before = _snapshot(paths)
    result = _invoke(standins, "-m", "launchviatunnel", "apply", lvt=sys.executable)
    assert result.returncode == 1
    assert "running lvt executable" in result.stderr
    assert _snapshot(paths) == before
    assert not _calls(standins)


def test_apply_removes_definition_after_exit_is_deleted(standins, paths, configure):
    configure("first", other_exit="")
    _ok(standins, "apply")
    offset = len(_calls(standins))
    paths.config.write_text("# No exits remain.\n")
    home, office = paths.launch_agent("home"), paths.launch_agent("office")
    assert _ok(standins, "apply", "--dry-run") == [f"delete {home}", f"delete {office}"]
    assert home.is_file() and office.is_file()
    assert _ok(standins, "apply") == [f"delete {home}", f"delete {office}"]
    assert not home.exists() and not office.exists()
    assert _calls(standins)[offset:] == [
        ["print", _target()],
        ["bootout", _target()],
        ["print", _target()],
        ["print", _target("office")],
        ["bootout", _target("office")],
        ["print", _target("office")],
    ]


def test_remove_is_scoped_and_independent_of_configuration(standins, paths, configure):
    configure("first")
    _ok(standins, "apply")
    definition = paths.launch_agent("home")
    marked = definition.parent / f"{exit_label('other')}.plist"
    marked.write_bytes(plistlib.dumps({"Label": exit_label("other")}))
    unmarked = definition.parent / f"{exit_label('unrelated')}.plist"
    unmarked.write_text("unrelated")
    link = definition.parent / f"{exit_label('link')}.plist"
    link.symlink_to(paths.home / "missing")
    paths.config.write_text("invalid configuration")
    state, log = paths.state_file("home"), paths.exit_log("home")
    state.write_text("state owned by the service")
    log.write_text("log kept for the user")
    retained = {
        path: path.read_bytes() for path in (paths.config, state, log, unmarked)
    }
    offset = len(_calls(standins))

    assert _ok(standins, "remove") == [f"delete {definition}", f"delete {marked}"]
    assert not definition.exists() and not marked.exists()
    assert link.is_symlink()
    assert {path: path.read_bytes() for path in retained} == retained
    assert _calls(standins)[offset:] == [
        ["print", _target()],
        ["bootout", _target()],
        ["print", _target()],
        ["print", _target("other")],
    ]
    assert _ok(standins, "remove") == []


@pytest.mark.parametrize("action", ("apply", "remove"))
def test_requires_macos_outside_test_mode(standins, action):
    if sys.platform == "darwin":
        pytest.skip("requires a non-macOS host")
    env = standins.env
    del env["LAUNCHVIATUNNEL_TEST"]
    result = _invoke(standins, action, env=env)
    assert result.returncode == 1
    assert "requires macOS" in result.stderr
    assert not _calls(standins)


def _wait_for_phase(paths, process, phase):
    deadline = time.monotonic() + 5
    while time.monotonic() < deadline:
        state = read_state(paths, "home")
        if state and state["service_pid"] == process.pid and state["phase"] == phase:
            return
        if process.poll() is not None:
            pytest.fail(
                f"Service exited with {process.returncode}: {process.communicate()}"
            )
        time.sleep(0.02)
    pytest.fail(f"Service did not reach {phase!r}")


def test_apply_restarts_stale_service_after_config_is_restored(
    standins, paths, configure, monkeypatch
):
    monkeypatch.setenv("LAUNCHVIATUNNEL_LIMIT_READY_WAIT", "5")
    with socket.socket() as socks, socket.socket() as http:
        socks.bind(("127.0.0.1", 0))
        http.bind(("127.0.0.1", 0))
        ports = socks.getsockname()[1], http.getsockname()[1]
    configure("first", ports=ports)
    _ok(standins, "apply")
    _ok(standins, "proxy", "stop", "home")
    definition = paths.launch_agent("home")
    original = definition.read_bytes()
    mtime = definition.stat().st_mtime_ns
    env = standins.env | plistlib.loads(original)["EnvironmentVariables"]

    configure("second", ports=ports)
    starting = standins.start(
        [_LVT, "proxy", "start", "home"], stderr=subprocess.PIPE, text=True
    )
    standins.wait_for(lambda state: state.get("agents", {}).get(_target()))
    stale = standins.start(
        [_LVT, "serve", "home"], env=env, stderr=subprocess.PIPE, text=True
    )
    _wait_for_phase(paths, stale, "stale")
    _, error = starting.communicate(timeout=8)
    assert starting.returncode == 1 and "stale" in error

    configure("first", ports=ports)
    offset = len(_calls(standins))
    assert _ok(standins, "apply") == [f"restart {definition}"]
    assert definition.read_bytes() == original
    assert definition.stat().st_mtime_ns == mtime
    assert ["bootout", _target()] in _calls(standins)[offset:]
    assert _calls(standins)[-1] == _bootstrap(definition)

    # The stand-in records the restart. Run its replacement service in the fixture.
    terminate(stale)
    healthy = standins.start(
        [_LVT, "serve", "home"], env=env, stderr=subprocess.PIPE, text=True
    )
    _wait_for_phase(paths, healthy, "up")
    offset = len(_calls(standins))
    assert _ok(standins, "apply") == [f"unchanged {definition}"]
    assert _calls(standins)[offset:] == [["print", _target()]]
