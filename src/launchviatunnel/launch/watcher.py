# SPDX-License-Identifier: GPL-3.0-or-later

"""Watch a desktop app for an update installed on quit."""

import errno
import fcntl
import json
import os
import select
import stat
import sys
import time
from argparse import ArgumentTypeError, Namespace
from collections.abc import Iterator, Sequence
from contextlib import closing, contextmanager
from dataclasses import dataclass, replace
from pathlib import Path

from ..config import AppConfig, load_config
from ..errors import ActionError, CommandError, Problem, UsageError
from ..limits import seconds
from ..output import Report
from ..paths import DIRECTORY_MODE, FILE_MODE, Paths
from ..proxy.state import read_state
from ..run import replace_program
from .bundle import (
    Bundle,
    process_uses_proxy,
    require_macos,
    resolve_bundle_and_copies,
    running_pids_for,
)
from .stubs import desired_stubs
from .workspace import request_bundle

_POLL_INTERVAL = 1


@dataclass(frozen=True)
class Build:
    path: Path
    identifier: str
    version: str
    executables: tuple[Path, ...]

    def argument(self) -> str:
        return json.dumps(
            [str(self.path), self.identifier, self.version, *map(str, self.executables)]
        )


def parse_build(value: str) -> Build:
    """Read the snapshot taken before the Finder launcher started the application."""
    try:
        fields = json.loads(value)
        if (
            isinstance(fields, list)
            and len(fields) >= 4
            and all(isinstance(item, str) and item for item in fields)
        ):
            path, identifier, version, *executables = fields
            return Build(Path(path), identifier, version, tuple(map(Path, executables)))
    except ValueError:
        pass
    raise ArgumentTypeError("Invalid launch build.")


def lvt_entrypoint() -> list[str]:
    """Use the same installed command or module entry point for a relaunch."""
    entrypoint = Path(sys.argv[0]).resolve(strict=True)
    if entrypoint == Path(__file__).resolve().parents[1] / "__main__.py":
        return [sys.executable, "-P", "-m", "launchviatunnel"]
    return [str(entrypoint)]


@contextmanager
def _private_file(path: Path, flags: int) -> Iterator[int]:
    path.parent.mkdir(parents=True, exist_ok=True, mode=DIRECTORY_MODE)
    descriptor = os.open(
        path, flags | os.O_CREAT | os.O_NOFOLLOW | os.O_NONBLOCK, FILE_MODE
    )
    try:
        if not stat.S_ISREG(os.fstat(descriptor).st_mode):
            raise OSError(f"{path} must be a regular file")
        os.fchmod(descriptor, FILE_MODE)
        yield descriptor
    finally:
        os.close(descriptor)


def open_private_log(path: Path):
    return _private_file(path, os.O_WRONLY | os.O_APPEND)


def _log(descriptor: int, message: str) -> None:
    os.write(descriptor, f"{message}\n".encode())


def _read_build(paths: Paths, name: str, candidates: Sequence[str]) -> Build | None:
    try:
        bundle, executables = resolve_bundle_and_copies(paths, name, candidates)
    except ActionError:
        # The updater may leave the bundle temporarily missing or incomplete.
        return None
    return bundle_build(bundle, executables)


def bundle_build(bundle: Bundle, executables: tuple[Path, ...]) -> Build | None:
    identifier = bundle.info.get("CFBundleIdentifier")
    version = bundle.info.get("CFBundleVersion")
    if (
        isinstance(identifier, str)
        and identifier
        and isinstance(version, str)
        and version
    ):
        return Build(bundle.path, identifier, version, executables)
    return None


def _pid_exists(pid: int) -> bool:
    try:
        os.kill(pid, 0)
    except ProcessLookupError:
        return False
    return True


def _claim_watch(lock: int, pid: int) -> bool:
    """Skip duplicates and wait for the previous watcher to see a relaunch."""
    record = f"{pid}\n".encode()
    while True:
        try:
            fcntl.flock(lock, fcntl.LOCK_EX | fcntl.LOCK_NB)
        except BlockingIOError:
            if os.pread(lock, 32, 0) == record or not _pid_exists(pid):
                return False
            # The previous watcher releases its lock when it sees the new copy.
            time.sleep(_POLL_INTERVAL)
        else:
            os.ftruncate(lock, 0)
            os.write(lock, record)
            return True


def _wait_for_exit(pid: int) -> None:
    if hasattr(select, "kqueue"):
        change = select.kevent(
            pid,
            filter=select.KQ_FILTER_PROC,
            flags=select.KQ_EV_ADD | select.KQ_EV_ONESHOT,
            fflags=select.KQ_NOTE_EXIT,
        )
        try:
            with closing(select.kqueue()) as queue:
                (event,) = queue.control([change], 1, None)
        except ProcessLookupError:
            return
        if event.flags & select.KQ_EV_ERROR and event.data != errno.ESRCH:
            raise OSError(event.data, os.strerror(event.data))
        return

    if hasattr(os, "pidfd_open"):
        try:
            descriptor = os.pidfd_open(pid)
        except ProcessLookupError:
            return
        except OSError as error:
            if error.errno not in (errno.ENOSYS, errno.EPERM):
                raise
        else:
            try:
                # A pidfd becomes readable at exit even if the parent has yet to reap.
                poll = select.poll()
                poll.register(descriptor, select.POLLIN)
                while not poll.poll(0):
                    time.sleep(_POLL_INTERVAL)
            finally:
                os.close(descriptor)
            return

    while _pid_exists(pid):
        time.sleep(_POLL_INTERVAL)


def _already_proxied(paths: Paths, app: AppConfig, pids: Sequence[int]) -> bool:
    if app.bundle_flags != "chromium":
        return False
    state = read_state(paths, app.exit)
    return state is not None and any(
        process_uses_proxy(pid, state["http_port"]) for pid in pids
    )


def _wait_for_update(
    paths: Paths, name: str, app: AppConfig, pid: int, previous: Build, log: int
) -> Build | None:
    deadline = time.monotonic() + seconds("watch_wait")
    while time.monotonic() < deadline:
        installed = _read_build(paths, name, app.bundle)
        if installed is not None and installed.identifier == previous.identifier:
            pids = running_pids_for(previous.executables + installed.executables)
            if pid not in pids:
                # Another installed copy can become the first candidate during replacement.
                changed = (
                    installed.path == previous.path
                    and installed.version != previous.version
                )
                if pids:
                    if changed and not _already_proxied(paths, app, pids):
                        _log(
                            log,
                            f"The updater already opened app {name!r}. "
                            f"Quit it and run lvt open {name} to use the proxy.",
                        )
                    return None
                if changed and time.monotonic() < deadline:
                    return installed
        time.sleep(min(_POLL_INTERVAL, max(0, deadline - time.monotonic())))
    return None


def _current_gateway(paths: Paths, name: str, installed: Build) -> Path | None:
    config = load_config(paths.config)
    app = config.require_app(name)
    if app.launcher_mode != "gateway" or not app.launcher_app:
        return None
    if _read_build(paths, name, app.bundle) != installed:
        return None
    # The update may have replaced the source icon since the launcher was installed.
    subset = replace(config, apps={name: replace(app, icon="plain")})
    for stub in desired_stubs(paths, subset, lvt=Path(lvt_entrypoint()[0])):
        if stub.bundle and stub.compare(use_installed_icon=True) == "equal":
            return stub.path
    return None


def _reopen_gateway(
    paths: Paths, name: str, previous: Build, installed: Build, log: int
) -> None:
    try:
        launcher = _current_gateway(paths, name, installed)
    except (CommandError, OSError, RuntimeError, ValueError):
        launcher = None
    if launcher is None:
        _log(
            log,
            "Could not verify the gateway launcher. Check lvt doctor and open the current launcher in Finder.",
        )
        return
    _log(
        log,
        f"Requesting the gateway launcher for app {name!r} after an update "
        f"from build {previous.version!r} to {installed.version!r}.",
    )
    try:
        request_bundle(launcher, [], {})
    except ActionError:
        _log(
            log,
            "The workspace did not confirm the gateway request. Check lvt status and the app launch log.",
        )


def watch_update(args: Namespace, paths: Paths) -> Report:
    require_macos()
    pid = args.pid
    if not 0 < pid < 2**31 or pid == os.getpid():
        raise UsageError(
            Problem("usage", "PID must identify an application process.", "")
        )
    name = args.app
    app = load_config(paths.config).require_app(name)
    try:
        if not _pid_exists(pid):
            return Report()
        previous = args.build or _read_build(paths, name, app.bundle)
        if previous is None:
            return Report()
        with _private_file(paths.watch_lock(name), os.O_RDWR) as lock:
            if not _claim_watch(lock, pid):
                return Report()
            with open_private_log(paths.watch_log(name)) as log:
                _wait_for_exit(pid)
                os.ftruncate(lock, 0)
                installed = _wait_for_update(paths, name, app, pid, previous, log)
                if installed is not None:
                    if args.gateway:
                        fcntl.flock(lock, fcntl.LOCK_UN)
                        _reopen_gateway(paths, name, previous, installed, log)
                        return Report()
                    _log(
                        log,
                        f"Reopening app {name!r} after an update "
                        f"from build {previous.version!r} to {installed.version!r}.",
                    )
                    command = "launch-app" if args.build is not None else "open"
                    argv = [*lvt_entrypoint(), command, name]
                    # The reopened application must not inherit the watcher's log streams.
                    with open(os.devnull, "wb") as sink:
                        os.dup2(sink.fileno(), 1)
                        os.dup2(sink.fileno(), 2)
                    try:
                        # Exec closes the lock before the next launch starts its watcher.
                        replace_program(argv, env={})
                    except ActionError:
                        os.dup2(log, 2)
                        raise
    except (OSError, RuntimeError) as error:
        raise ActionError(
            Problem("watcher-failed", f"Could not watch app {name!r}: {error}.", "")
        ) from None
    return Report()
