# SPDX-License-Identifier: GPL-3.0-or-later

import fcntl
import json
import os
import plistlib
import signal
import socket
import stat
import subprocess
import sys
import time
from contextlib import contextmanager
from dataclasses import replace
from pathlib import Path

import pytest

from launchviatunnel.cli import main
from launchviatunnel.config import load_config
from launchviatunnel.paths import resolve_paths
from launchviatunnel.proxy.state import write_state
from launchviatunnel.run import terminate
from launchviatunnel.service.definition import render_definition

_LVT = Path(sys.executable).with_name("lvt")
_INFO = "Contents/Info.plist"
_EXECUTABLE = "Contents/MacOS/Example Editor"
_CONFIG_HTTP = 17880
_RUNNING_HTTP = 18880


@pytest.fixture
def installation(standins, monkeypatch):
    monkeypatch.setenv("LAUNCHVIATUNNEL_LIMIT_WATCH_WAIT", "1.5")
    monkeypatch.setenv("LAUNCHVIATUNNEL_LIMIT_READY_WAIT", "3")
    paths = resolve_paths()
    bundle = standins.app()
    paths.config_dir.mkdir(parents=True)
    paths.config.write_text(
        f'[exit.home]\nhosts = ["server"]\nhttp_port = {_CONFIG_HTTP}\n'
        '[app.editor]\nbundle_flags = "chromium"\nreopen_after_update = true\n'
        f"bundle = [{json.dumps(str(bundle))}]\n"
    )
    return paths, bundle, load_config(paths.config).require_exit("home")


def _update(bundle, *, identifier=None, version="2", rename_executable=False):
    path = bundle / _INFO
    info = plistlib.loads(path.read_bytes())
    info["CFBundleVersion"] = version
    if identifier is not None:
        info["CFBundleIdentifier"] = identifier
    if rename_executable:
        old = bundle / _EXECUTABLE
        new = old.with_name("Updated Editor")
        old.rename(new)
        info["CFBundleExecutable"] = new.name
    staged = path.with_suffix(".new")
    staged.write_bytes(plistlib.dumps(info))
    staged.replace(path)


def _start_watch(standins, pid):
    return standins.start(
        [_LVT, "watch-update", "editor", str(pid)],
        stdout=subprocess.PIPE,
        stderr=subprocess.PIPE,
        text=True,
    )


def _locked(path):
    try:
        stream = path.open("rb+")
    except FileNotFoundError:
        return False
    with stream:
        try:
            fcntl.flock(stream, fcntl.LOCK_EX | fcntl.LOCK_NB)
        except BlockingIOError:
            return True
    return False


def _start_app(standins, bundle, *args):
    app = standins.start([bundle / _EXECUTABLE, *args])
    standins.wait_for(lambda state: str(app.pid) in state.get("processes", {}))
    return app


def _wait_clean(watcher):
    assert watcher.communicate(timeout=6) == ("", "")
    assert watcher.returncode == 0


def _publish(paths, config, *, http, socks=17881):
    write_state(
        paths,
        "home",
        replace(config, http_port=http, socks_port=socks),
        applied_digest=config.digest,
        phase="up",
    )


@contextmanager
def _ready_service(paths, config):
    definition = paths.launch_agent("home")
    definition.parent.mkdir(parents=True)
    definition.write_bytes(
        render_definition(paths, "home", config, lvt=_LVT, check_executable=None)
    )
    with (
        socket.create_server(("127.0.0.1", 0)) as socks,
        socket.create_server(("127.0.0.1", 0)) as http,
    ):
        http_port = http.getsockname()[1]
        _publish(paths, config, http=http_port, socks=socks.getsockname()[1])
        yield http_port


def test_reopens_update_through_installed_open_and_watches_next_quit(
    standins, installation
):
    paths, bundle, config = installation
    log = paths.watch_log("editor")
    lock = paths.watch_lock("editor")
    with _ready_service(paths, config) as http_port:
        original = _start_app(standins, bundle)
        watcher = _start_watch(standins, original.pid)
        try:
            standins.wait_for(lambda _: log.exists())
            terminate(original)
            _update(bundle)
            _, reopened = standins.wait_for(
                lambda state: (
                    state["applications"] if len(state["applications"]) == 2 else None
                )
            )

            assert reopened["pid"] == watcher.pid
            assert reopened["args"][0] == f"--proxy-server=http://127.0.0.1:{http_port}"
            assert reopened["env"]["HTTP_PROXY"] == f"http://127.0.0.1:{http_port}"
            assert stat.S_IMODE(log.stat().st_mode) == 0o600
            assert stat.S_IMODE(lock.stat().st_mode) == 0o600
            standins.wait_for(lambda _: _locked(lock))
            assert len(log.read_text().splitlines()) == 1
            assert "Reopening app 'editor' after an update from build '1' to '2'." in (
                log.read_text()
            )
        finally:
            terminate(original)
            terminate(watcher)
            standins.wait_for(lambda _: not _locked(lock))

    assert len(standins.state.read()["applications"]) == 2
    assert len(log.read_text().splitlines()) == 1


def test_automatic_reopen_keeps_app_output_out_of_watch_log(standins, installation):
    paths, bundle, config = installation
    executable = bundle / _EXECUTABLE
    shebang, body = executable.read_text().split("\n", 1)
    executable.write_text(
        f"{shebang}\necho 'application stdout'\necho 'application stderr' >&2\n{body}"
    )
    lock = paths.watch_lock("editor")
    # Direct opens stay direct even if the same profile has a gateway launcher.
    with paths.config.open("a") as stream:
        stream.write('launcher_app = "Editor via Exit"\nlauncher_mode = "gateway"\n')
    with _ready_service(paths, config) as http_port:
        original = standins.start(
            [_LVT, "open", "editor"],
            stdout=subprocess.PIPE,
            stderr=subprocess.PIPE,
            text=True,
        )
        (first,) = standins.wait_for(
            lambda state: _locked(lock) and state.get("applications")
        )
        assert first["pid"] == original.pid
        assert not paths.launch_log("editor").exists()
        assert lock.read_text().strip() == str(original.pid)
        source = paths.config.read_text().replace(
            "reopen_after_update = true", "reopen_after_update = false"
        )
        paths.config.write_text(source)
        terminate(original)
        assert original.communicate(timeout=5) == (
            "application stdout\n",
            "application stderr\n",
        )
        _update(bundle)
        _, reopened = standins.wait_for(
            lambda state: (
                state["applications"] if len(state["applications"]) == 2 else None
            )
        )
        assert reopened["env"]["HTTP_PROXY"] == f"http://127.0.0.1:{http_port}"
        state = standins.state.read()
        assert not state.get("watch_jobs")
        assert not any(call["program"] == "osascript" for call in state["calls"])
        assert paths.watch_log("editor").read_text().splitlines() == [
            "Reopening app 'editor' after an update from build '1' to '2'."
        ]


def _launch_gateway(standins, paths):
    with paths.config.open("a") as stream:
        stream.write(
            'launcher_app = "Editor via Exit"\nlauncher_mode = "gateway"\nicon = "badged"\n'
        )
    subprocess.run([_LVT, "apply"], check=True, env=standins.env, timeout=10)
    launcher = paths.launcher_app("Editor via Exit")
    original = standins.start(
        [launcher / "Contents/MacOS/launcher", "private argument"]
    )
    lock = paths.watch_lock("editor")
    (app,) = standins.wait_for(
        lambda state: (
            _locked(lock)
            and lock.read_text().strip() == str(original.pid)
            and state.get("applications")
        )
    )
    assert app["pid"] == original.pid and app["args"][-1] == "private argument"
    return launcher, original


def _workspace_requests(state):
    return [
        json.loads(call["args"][-1])
        for call in state["calls"]
        if call["program"] == "osascript" and call["args"][3] == "simulate"
    ]


@pytest.mark.parametrize("delayed", [False, True])
def test_gateway_requests_its_launcher_once_and_watches_the_updated_pid(
    standins, installation, delayed, monkeypatch
):
    if delayed:
        # Allow two process scans and the one-second polling interval on busy runners.
        monkeypatch.setenv("LAUNCHVIATUNNEL_LIMIT_WATCH_WAIT", "5")
    paths, bundle, config = installation
    lock = paths.watch_lock("editor")
    with _ready_service(paths, config) as http_port:
        launcher, original = _launch_gateway(standins, paths)
        if delayed:
            terminate(original)
            standins.wait_for(lambda _: _locked(lock) and not lock.read_bytes())
        (bundle / "Contents/Resources/Example.icns").write_bytes(b"updated icon")
        _update(bundle)
        if not delayed:
            terminate(original)
        _, reopened = standins.wait_for(
            lambda state: (
                state["applications"] if len(state["applications"]) == 2 else None
            )
        )
        pid = reopened["pid"]
        standins.wait_for(lambda _: _locked(lock) and lock.read_text() == f"{pid}\n")
        assert reopened["args"][0] == f"--proxy-server=http://127.0.0.1:{http_port}"
        assert reopened["env"]["HTTP_PROXY"] == f"http://127.0.0.1:{http_port}"
        assert "private argument" not in reopened["args"]
        os.kill(pid, signal.SIGTERM)
        standins.wait_for(lambda _: _locked(lock) and not lock.read_bytes())
        standins.wait_for(lambda _: not _locked(lock))
        state = standins.state.read()
        assert len(state["applications"]) == 2
        assert not state.get("watch_jobs")
        assert _workspace_requests(state) == [
            {"bundle": str(launcher), "arguments": [], "environment": {}}
        ]
        assert paths.watch_log("editor").read_text().splitlines() == [
            "Requesting the gateway launcher for app 'editor' after an update from build '1' to '2'."
        ]


@pytest.mark.parametrize(
    "failure", ["mode", "target", "missing", "identifier", "script", "request"]
)
def test_gateway_reopen_failure_stays_private_and_never_falls_back(
    standins, installation, failure
):
    paths, bundle, config = installation
    with _ready_service(paths, config):
        launcher, original = _launch_gateway(standins, paths)
        if failure == "mode":
            paths.config.write_text(
                paths.config.read_text().replace(
                    'launcher_mode = "gateway"', 'launcher_mode = "native"'
                )
            )
            subprocess.run([_LVT, "apply"], check=True, env=standins.env, timeout=10)
        elif failure == "target":
            other = standins.app("Other Editor", version="2")
            paths.config.write_text(
                paths.config.read_text().replace(str(bundle), str(other))
            )
        elif failure == "missing":
            launcher.rename(launcher.with_suffix(".removed"))
        elif failure == "identifier":
            _update(launcher, identifier="example.foreign", version="1")
        elif failure == "script":
            script = launcher / "Contents/MacOS/launcher"
            script.write_bytes(script.read_bytes().replace(b"launch-gateway", b"open"))
        else:
            standins.state.update(
                "replies", osascript={"code": 1, "stderr": "private failure"}
            )
        _update(bundle)
        terminate(original)
        log = paths.watch_log("editor")
        expected = "lvt status" if failure == "request" else "lvt doctor"
        standins.wait_for(lambda _: expected in log.read_text())
        message = log.read_text()
        assert "private" not in message and str(paths.home) not in message
        assert not _locked(paths.watch_lock("editor"))
        state = standins.state.read()
        assert len(_workspace_requests(state)) == (1 if failure == "request" else 0)
        assert len(state["applications"]) == 1


def test_update_waits_for_the_original_bundle_when_another_copy_is_installed(
    standins, installation, monkeypatch
):
    monkeypatch.setenv("LAUNCHVIATUNNEL_LIMIT_WATCH_WAIT", "10")
    paths, bundle, config = installation
    other = standins.app("Other Editor")
    _update(bundle, version="2")
    paths.config.write_text(
        paths.config.read_text().replace(
            json.dumps([str(bundle)]), json.dumps([str(bundle), str(other)])
        )
    )
    log = paths.watch_log("editor")
    with _ready_service(paths, config):
        original = _start_app(standins, bundle)
        watcher = _start_watch(standins, original.pid)
        standins.wait_for(lambda _: log.exists())
        # Stop after the automatic reopen so no detached watcher outlives the test.
        paths.config.write_text(
            paths.config.read_text().replace(
                "reopen_after_update = true", "reopen_after_update = false"
            )
        )
        staged = bundle.rename(bundle.with_name("Updating.app"))
        terminate(original)
        standins.wait_for(
            lambda state: (
                sum(call["program"] == "ps" for call in state.get("calls", ())) >= 2
            )
        )
        assert log.read_text() == ""
        _update(staged, version="3", rename_executable=True)
        staged.rename(bundle)
        _, reopened = standins.wait_for(
            lambda state: (
                state["applications"] if len(state["applications"]) == 2 else None
            )
        )
        assert reopened["pid"] == watcher.pid
        assert reopened["executable"] == str(bundle / "Contents/MacOS/Updated Editor")
        assert log.read_text().splitlines() == [
            "Reopening app 'editor' after an update from build '2' to '3'."
        ]


def test_generated_launcher_hands_off_the_watch_and_reopens_the_updated_build(
    standins, installation
):
    paths, _, config = installation
    lock = paths.watch_lock("editor")
    with paths.config.open("a") as stream:
        stream.write('launcher_app = "Editor via Exit"\n')
    standins.state.update("workspace", update="2")
    with _ready_service(paths, config) as http_port:
        subprocess.run([_LVT, "apply"], check=True, env=standins.env, timeout=10)
        launcher = paths.launcher_app("Editor via Exit") / "Contents/MacOS/launcher"
        process = standins.start(
            [launcher], env=standins.env | {"PRIVATE_VALUE": "secret"}
        )
        assert process.wait(timeout=10) == 0
        state = standins.state.read()
        (app,) = state["applications"]
        assert app["pid"] != process.pid
        assert _locked(lock) and lock.read_text().strip() == str(app["pid"])
        (first,) = state["watch_jobs"]
        assert first["target"] in state["agents"]
        assert stat.S_IMODE(first["mode"]) == 0o600
        assert Path(first["path"]).parent == paths.state_dir
        assert not Path(first["path"]).exists()
        job = first["job"]
        assert job["Label"].startswith("launchviatunnel-test.watch.editor.")
        assert job["RunAtLoad"] and "KeepAlive" not in job
        assert "PRIVATE_VALUE" not in job["EnvironmentVariables"]
        assert job["StandardErrorPath"] == str(paths.watch_log("editor"))
        assert standins.state.alive(app["pid"])
        os.kill(app["pid"], signal.SIGTERM)
        _, reopened = standins.wait_for(
            lambda state: (
                state["applications"] if len(state["applications"]) == 2 else None
            )
        )
        assert reopened["env"]["HTTP_PROXY"] == f"http://127.0.0.1:{http_port}"
        standins.wait_for(lambda state: first["target"] not in state["agents"])
        state = standins.state.read()
        _, second = state["watch_jobs"]
        assert first["target"] != second["target"]
        assert second["target"] in state["agents"]
        assert _locked(lock) and lock.read_text().strip() == str(reopened["pid"])
        assert (
            len([call for call in state["calls"] if call["program"] == "osascript"])
            == 2
        )
        assert standins.state.alive(reopened["pid"])
        os.kill(reopened["pid"], signal.SIGTERM)
        standins.wait_for(
            lambda state: second["target"] not in state["agents"], timeout=8
        )
        assert not _locked(lock)
        assert not list(paths.state_dir.glob("*.plist"))
        assert len(standins.state.read()["applications"]) == 2
        assert paths.watch_log("editor").read_text().splitlines() == [
            "Reopening app 'editor' after an update from build '1' to '2'."
        ]


def test_pending_native_watch_reports_how_to_reopen_after_applying_gateway(
    standins, installation
):
    paths, bundle, config = installation
    with paths.config.open("a") as stream:
        stream.write('launcher_app = "Editor via Exit"\n')
    with _ready_service(paths, config):
        subprocess.run([_LVT, "apply"], check=True, env=standins.env, timeout=10)
        launcher = paths.launcher_app("Editor via Exit") / "Contents/MacOS/launcher"
        assert standins.start([launcher]).wait(timeout=10) == 0
        state = standins.state.read()
        (app,) = state["applications"]
        (watch,) = state["watch_jobs"]
        with paths.config.open("a") as stream:
            stream.write('launcher_mode = "gateway"\n')
        subprocess.run([_LVT, "apply"], check=True, env=standins.env, timeout=10)
        _update(bundle)
        os.kill(app["pid"], signal.SIGTERM)
        standins.wait_for(lambda state: watch["target"] not in state["agents"])
        assert standins.state.read()["applications"] == [app]
        message = paths.launch_log("editor").read_text()
        assert "Run lvt apply if you have not applied the mode change yet." in message
        assert "Open the current launcher in Finder." in message


def test_failed_watch_command_unloads_its_job_and_a_stale_pid_is_not_ready(
    standins, installation
):
    paths, _, config = installation
    entry = standins.bin / "launcher with spaces"
    entry.write_text(
        f"#!{sys.executable}\n"
        "import sys\n"
        "from launchviatunnel.cli import main\n"
        "from launchviatunnel.paths import resolve_paths\n"
        "if sys.argv[1] == 'watch-update':\n"
        "    resolve_paths().watch_lock('editor').write_text(sys.argv[3] + '\\n')\n"
        "    print('private watcher error', file=sys.stderr)\n"
        "    raise SystemExit(1)\n"
        "raise SystemExit(main())\n"
    )
    entry.chmod(0o700)
    with _ready_service(paths, config):
        process = standins.start([entry, "launch-app", "editor"])
        standins.wait_for(lambda state: state.get("watch_jobs"))
        assert process.wait(timeout=10) == 1
    state = standins.state.read()
    (job,) = state["watch_jobs"]
    (app,) = state["applications"]
    assert job["target"] not in state["agents"]
    assert not Path(job["path"]).exists()
    lock = paths.watch_lock("editor")
    assert not _locked(lock) and lock.read_text().strip() == str(app["pid"])
    assert "watcher failed to start" in paths.launch_log("editor").read_text()
    log = paths.watch_log("editor").read_text()
    assert "Update watcher failed" in log and "private watcher error" not in log


def test_workspace_timeout_leaves_another_watch_intact(standins, installation):
    paths, _, config = installation
    lock = paths.watch_lock("editor")
    with _ready_service(paths, config), lock.open("w") as previous:
        fcntl.flock(previous, fcntl.LOCK_EX)
        previous.write(f"{os.getpid()}\n")
        previous.flush()
        launcher = standins.start([_LVT, "launch-app", "editor"])
        standins.wait_for(lambda state: state.get("watch_jobs"))
        assert launcher.wait(timeout=12) == 1
        state = standins.state.read()
        (job,) = state["watch_jobs"]
        assert job["target"] not in state["agents"]
        assert [
            call["args"]
            for call in state["calls"]
            if call["program"] == "launchctl" and call["args"][0] == "bootout"
        ] == [["bootout", job["target"]]]
        assert _locked(lock) and lock.read_text().strip() == str(os.getpid())
        assert len(state["applications"]) == 1


def test_rapid_manual_relaunch_still_watches_the_next_update(
    standins, installation, monkeypatch
):
    monkeypatch.setenv("LAUNCHVIATUNNEL_LIMIT_WATCH_WAIT", "10")
    paths, bundle, config = installation
    lock = paths.watch_lock("editor")

    def launch():
        process = standins.start([_LVT, "open", "editor"])
        standins.wait_for(lambda state: str(process.pid) in state.get("processes", {}))
        standins.wait_for(
            lambda _: _locked(lock) and lock.read_text().strip() == str(process.pid)
        )
        return process

    with _ready_service(paths, config) as http_port:
        first = launch()
        terminate(first)
        second = launch()
        # Stop after the automatic reopen so no detached watcher outlives the test.
        paths.config.write_text(
            paths.config.read_text().replace(
                "reopen_after_update = true", "reopen_after_update = false"
            )
        )
        terminate(second)
        _update(bundle)
        reopened = standins.wait_for(
            lambda state: (
                state["applications"][2] if len(state["applications"]) == 3 else None
            )
        )
        assert reopened["env"]["HTTP_PROXY"] == f"http://127.0.0.1:{http_port}"
        assert not _locked(lock)
        assert not lock.read_bytes()
        assert paths.watch_log("editor").read_text().splitlines() == [
            "Reopening app 'editor' after an update from build '1' to '2'."
        ]


@pytest.mark.parametrize(
    ("version", "identifier", "copy_switch_port", "rename_executable", "warning"),
    [
        pytest.param("2", None, _RUNNING_HTTP, False, False, id="proxied-copy"),
        pytest.param("1", None, _CONFIG_HTTP, False, False, id="same-version-copy"),
        pytest.param("2", None, _CONFIG_HTTP, True, True, id="unproxied-old-copy"),
        pytest.param("1", None, None, False, False, id="ordinary-quit"),
        pytest.param("2", "example.replacement", None, False, False, id="other-id"),
    ],
)
def test_update_watch_decisions(
    standins,
    installation,
    version,
    identifier,
    copy_switch_port,
    rename_executable,
    warning,
):
    paths, bundle, config = installation
    _publish(paths, config, http=_RUNNING_HTTP)
    original = _start_app(standins, bundle)
    watcher = _start_watch(standins, original.pid)
    log = paths.watch_log("editor")
    standins.wait_for(lambda _: log.exists())
    if copy_switch_port is not None:
        _start_app(
            standins, bundle, f"--proxy-server=http://127.0.0.1:{copy_switch_port}"
        )
    _update(
        bundle,
        version=version,
        identifier=identifier,
        rename_executable=rename_executable,
    )
    terminate(original)

    _wait_clean(watcher)

    expected_count = 1 if copy_switch_port is None else 2
    assert len(standins.state.read()["applications"]) == expected_count
    if warning:
        assert "The updater already opened app 'editor'." in log.read_text()
        assert "run lvt open editor to use the proxy." in log.read_text()
    else:
        assert log.read_text() == ""


def test_second_watcher_exits_while_original_process_is_still_running(
    standins, installation, monkeypatch
):
    monkeypatch.setenv("LAUNCHVIATUNNEL_LIMIT_WATCH_WAIT", "0.15")
    paths, bundle, _ = installation
    original = _start_app(standins, bundle)
    first = _start_watch(standins, original.pid)
    standins.wait_for(lambda _: paths.watch_log("editor").exists())
    time.sleep(0.2)
    second = _start_watch(standins, original.pid)

    _wait_clean(second)
    assert first.poll() is None
    assert _locked(paths.watch_lock("editor"))

    terminate(original)
    _wait_clean(first)
    assert not _locked(paths.watch_lock("editor"))
    assert paths.watch_log("editor").read_text() == ""


@pytest.mark.parametrize("pid", ["0", "-1", str(2**31)])
def test_watch_rejects_invalid_pid(installation, pid, capsys):
    assert main(["watch-update", "editor", pid]) == 2
    assert "PID must identify an application process" in capsys.readouterr().err


def test_watch_requires_macos_outside_test_mode(monkeypatch, capsys):
    monkeypatch.setattr(sys, "platform", "linux")
    monkeypatch.delenv("LAUNCHVIATUNNEL_TEST")

    assert main(["watch-update", "editor", "1"]) == 1
    assert "requires macOS" in capsys.readouterr().err
