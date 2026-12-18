# SPDX-License-Identifier: GPL-3.0-or-later

"""Publish and read an exit service's state."""

import fcntl
import json
import os
from collections.abc import Iterable, Iterator
from contextlib import contextmanager
from datetime import UTC, datetime
from pathlib import Path
from tempfile import NamedTemporaryFile
from typing import Literal, TypedDict

from .. import __version__
from ..config import ExitConfig
from ..paths import DIRECTORY_MODE, FILE_MODE, Paths

Phase = Literal["starting", "up", "waiting", "stale"]


class Skipped(TypedDict):
    host: str | None
    reason: str
    at: str


class State(TypedDict):
    format: Literal[1]
    exit: str
    version: str
    applied_digest: str
    settings: dict[str, str | int | list[str] | None]
    check_executable: str | None
    phase: Phase
    host: str | None
    since: str | None
    service_pid: int
    ssh_pid: int | None
    socks_port: int
    http_port: int
    skipped: list[Skipped]


def utc_now() -> str:
    """Return the current time in the state file's UTC format."""
    return datetime.now(UTC).strftime("%Y-%m-%dT%H:%M:%SZ")


@contextmanager
def _write_lock(directory: Path) -> Iterator[None]:
    # Keep one stable lock across replacements and the ownership check before unlinking.
    descriptor = os.open(
        directory / ".write.lock", os.O_CREAT | os.O_RDWR | os.O_NOFOLLOW, FILE_MODE
    )
    try:
        os.fchmod(descriptor, FILE_MODE)
        fcntl.flock(descriptor, fcntl.LOCK_EX)
        yield
    finally:
        os.close(descriptor)


def write_state(
    paths: Paths,
    exit_name: str,
    config: ExitConfig,
    *,
    applied_digest: str,
    phase: Phase,
    check_executable: str | None = None,
    host: str | None = None,
    since: str | None = None,
    ssh_pid: int | None = None,
    skipped: Iterable[Skipped] = (),
) -> None:
    """Publish a complete snapshot for this process, using utc_now() for timestamps."""
    path = paths.state_file(exit_name)
    data = State(
        format=1,
        exit=exit_name,
        version=__version__,
        applied_digest=applied_digest,
        settings=config.settings,
        check_executable=check_executable,
        phase=phase,
        host=host,
        since=since,
        service_pid=os.getpid(),
        ssh_pid=ssh_pid,
        socks_port=config.socks_port,
        http_port=config.http_port,
        skipped=[
            Skipped(host=item["host"], reason=item["reason"], at=item["at"])
            for item in skipped
        ],
    )
    path.parent.mkdir(parents=True, exist_ok=True, mode=DIRECTORY_MODE)
    path.parent.chmod(DIRECTORY_MODE)
    with (
        _write_lock(path.parent),
        NamedTemporaryFile(
            mode="w", encoding="utf-8", dir=path.parent, prefix=".state-", delete=False
        ) as stream,
    ):
        temporary = Path(stream.name)
        try:
            os.fchmod(stream.fileno(), FILE_MODE)
            json.dump(data, stream, allow_nan=False)
            stream.close()
            temporary.replace(path)
        finally:
            temporary.unlink(missing_ok=True)


def _read_record(path: Path, exit_name: str) -> State | None:
    try:
        data = json.loads(path.read_text(encoding="utf-8"))
    except (OSError, ValueError, RecursionError):
        return None
    if (
        not isinstance(data, dict)
        or not State.__required_keys__ <= data.keys()
        or type(data["format"]) is not int
        or data["format"] != 1
        or data["exit"] != exit_name
    ):
        return None
    return data


def read_state(paths: Paths, exit_name: str) -> State | None:
    """Return the snapshot if its service PID is live, or None."""
    data = _read_record(paths.state_file(exit_name), exit_name)
    if data is None:
        return None
    pid = data["service_pid"]
    # Linux and macOS use a signed 32-bit pid_t. Avoid signaling groups or wrapped PIDs.
    if type(pid) is not int or not 0 < pid < 2**31:
        return None
    try:
        os.kill(pid, 0)
    except OSError:
        return None
    return data


def remove_state(paths: Paths, exit_name: str) -> bool:
    """Remove this process's state file and report whether it was removed."""
    path = paths.state_file(exit_name)
    try:
        with _write_lock(path.parent):
            data = _read_record(path, exit_name)
            if data is None or type(data["service_pid"]) is not int:
                return False
            if data["service_pid"] != os.getpid():
                return False
            path.unlink()
            return True
    except FileNotFoundError:
        return False
