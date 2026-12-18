# SPDX-License-Identifier: GPL-3.0-or-later

import json
import os
import sys
from concurrent.futures import ThreadPoolExecutor
from datetime import UTC, datetime
from pathlib import Path
from stat import S_IMODE
from threading import Event

import pytest

from launchviatunnel import __version__
from launchviatunnel.config import ExitConfig
from launchviatunnel.paths import resolve_paths
from launchviatunnel.proxy import state
from launchviatunnel.run import run_program


@pytest.fixture
def exit_config():
    return ExitConfig("ssh", ("first", "second"), ("check", "{host}"), 17881, 17880)


@pytest.fixture
def stopped_pid():
    result = run_program(
        [sys.executable, "-c", "import os; print(os.getpid())"],
        timeout=5,
        capture_output=True,
        text=True,
    )
    assert result.returncode == 0
    return int(result.stdout)


def publish(paths, exit_config, phase="starting", **fields):
    state.write_state(
        paths,
        "office",
        exit_config,
        applied_digest=exit_config.digest,
        phase=phase,
        **fields,
    )


def test_state_fields_and_types(exit_config, stopped_pid):
    paths = resolve_paths()
    applied_digest = "0" * 64
    state.write_state(
        paths,
        "office",
        exit_config,
        applied_digest=applied_digest,
        check_executable="/example/bin/check",
        phase="up",
        host="second",
        since="2026-12-10T08:15:30Z",
        ssh_pid=stopped_pid,
        skipped=[
            {"host": "first", "reason": "check failed", "at": "2026-12-10T08:15:29Z"}
        ],
    )
    raw = json.loads(paths.state_file("office").read_text(encoding="utf-8"))
    assert raw == {
        "format": 1,
        "exit": "office",
        "version": __version__,
        "applied_digest": applied_digest,
        "settings": {
            "kind": "ssh",
            "hosts": ["first", "second"],
            "check": ["check", "{host}"],
            "socks_port": 17881,
            "http_port": 17880,
        },
        "check_executable": "/example/bin/check",
        "phase": "up",
        "host": "second",
        "since": "2026-12-10T08:15:30Z",
        "service_pid": os.getpid(),
        "ssh_pid": stopped_pid,
        "socks_port": 17881,
        "http_port": 17880,
        "skipped": [
            {"host": "first", "reason": "check failed", "at": "2026-12-10T08:15:29Z"}
        ],
    }
    for key in ("format", "service_pid", "ssh_pid", "socks_port", "http_port"):
        assert type(raw[key]) is int
    assert state.read_state(paths, "office") == raw


def test_inapplicable_fields_are_null():
    paths = resolve_paths()
    config = ExitConfig("ssh", ("first",), None, 17881, 17880)
    skipped = [{"host": None, "reason": "SOCKS port in use", "at": state.utc_now()}]
    publish(paths, config, "waiting", skipped=skipped)
    record = state.read_state(paths, "office")
    assert record is not None
    assert record["settings"]["check"] is None
    for key in ("check_executable", "host", "since", "ssh_pid"):
        assert record[key] is None
    assert record["skipped"] == skipped


def test_utc_timestamp_has_seconds_and_z():
    before = datetime.now(UTC).replace(microsecond=0)
    stamp = state.utc_now()
    after = datetime.now(UTC).replace(microsecond=0)
    parsed = datetime.strptime(stamp, "%Y-%m-%dT%H:%M:%SZ").replace(tzinfo=UTC)
    assert len(stamp) == 20
    assert before <= parsed <= after


@pytest.mark.parametrize("directory_exists", [False, True])
def test_private_modes(exit_config, directory_exists):
    paths = resolve_paths()
    if directory_exists:
        paths.state_dir.mkdir(parents=True, mode=0o755)
        paths.state_file("office").touch(mode=0o644)
    previous = os.umask(0)
    try:
        publish(paths, exit_config)
    finally:
        os.umask(previous)
    assert S_IMODE(paths.state_dir.stat().st_mode) == 0o700
    assert S_IMODE(paths.state_file("office").stat().st_mode) == 0o600


def test_reader_during_partial_write(exit_config, monkeypatch):
    paths = resolve_paths()
    publish(paths, exit_config)
    original = state.read_state(paths, "office")
    assert original is not None
    partial = Event()
    finish = Event()

    def pause_mid_write(data, stream, **options):
        encoded = json.dumps(data, **options)
        assert Path(stream.name).parent == paths.state_dir
        stream.write(encoded[: len(encoded) // 2])
        stream.flush()
        partial.set()
        assert finish.wait(5)
        stream.write(encoded[len(encoded) // 2 :])

    with monkeypatch.context() as patch, ThreadPoolExecutor(max_workers=1) as pool:
        patch.setattr(state.json, "dump", pause_mid_write)
        result = pool.submit(publish, paths, exit_config, "stale")
        try:
            assert partial.wait(5)
            assert state.read_state(paths, "office") == original
        finally:
            finish.set()
        result.result(timeout=5)
    assert state.read_state(paths, "office") == {**original, "phase": "stale"}
    assert not list(paths.state_dir.glob(".state-*"))


def test_failed_replace_preserves_old_snapshot(exit_config, monkeypatch):
    paths = resolve_paths()
    publish(paths, exit_config)
    original = state.read_state(paths, "office")
    assert original is not None

    def fail_replace(path, target):
        raise OSError("replace failed")

    with monkeypatch.context() as patch:
        patch.setattr(Path, "replace", fail_replace)
        with pytest.raises(OSError, match="replace failed"):
            publish(paths, exit_config, "waiting")
    assert state.read_state(paths, "office") == original
    assert not list(paths.state_dir.glob(".state-*"))


def test_only_writer_process_removes_state(exit_config):
    paths = resolve_paths()
    publish(paths, exit_config)
    code = """
from launchviatunnel.paths import resolve_paths
from launchviatunnel.proxy.state import remove_state

assert remove_state(resolve_paths(), "office") is False
"""
    result = run_program(
        [sys.executable, "-c", code], timeout=5, capture_output=True, text=True
    )
    assert result.returncode == 0, result.stderr
    assert paths.state_file("office").exists()
    assert state.remove_state(paths, "office") is True
    assert state.read_state(paths, "office") is None
    assert state.remove_state(paths, "office") is False


def test_dead_service_is_untrusted(exit_config, stopped_pid):
    paths = resolve_paths()
    publish(paths, exit_config)
    path = paths.state_file("office")
    record = json.loads(path.read_text(encoding="utf-8"))
    record["service_pid"] = stopped_pid
    path.write_text(json.dumps(record), encoding="utf-8")
    assert state.read_state(paths, "office") is None


@pytest.mark.parametrize(
    ("field", "value"),
    [
        ("format", 2),
        ("format", True),
        ("format", 1.0),
        ("exit", "another"),
        ("service_pid", True),
        ("service_pid", 0),
        ("service_pid", -1),
        pytest.param("service_pid", 2**32 + os.getpid(), id="overflowing-pid"),
    ],
)
def test_invalid_identity_is_untrusted(exit_config, field, value):
    paths = resolve_paths()
    publish(paths, exit_config)
    path = paths.state_file("office")
    record = json.loads(path.read_text(encoding="utf-8"))
    record[field] = value
    path.write_text(json.dumps(record), encoding="utf-8")
    assert state.read_state(paths, "office") is None


@pytest.mark.parametrize("contents", ["{", "[]", '{"format": 1, "exit": "office"}'])
def test_incomplete_or_malformed_state_is_untrusted(exit_config, contents):
    paths = resolve_paths()
    publish(paths, exit_config)
    paths.state_file("office").write_text(contents, encoding="utf-8")
    assert state.read_state(paths, "office") is None
