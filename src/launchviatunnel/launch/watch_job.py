# SPDX-License-Identifier: GPL-3.0-or-later

"""Start a one-shot Finder watcher in the user's GUI domain."""

import fcntl
import os
import plistlib
import subprocess
import time
from contextlib import suppress
from pathlib import Path
from tempfile import NamedTemporaryFile, gettempdir

from ..errors import ActionError, Problem
from ..names import identifier_prefix, in_test_mode
from ..paths import Paths
from ..run import run_program, system_program
from .watcher import Build, lvt_entrypoint, open_private_log

# The wrapper owns cleanup even when the watcher fails to start or exits unsuccessfully.
_WATCH_AND_UNLOAD = """\
ctl=$1
target=$2
shift 2
"$@" 2>/dev/null || echo 'Update watcher failed. Check the app configuration and lvt status.' >&2
exec "$ctl" bootout "$target"
"""
_START_TIMEOUT = 5


def _watching(lock: Path, pid: int) -> bool:
    try:
        fd = os.open(lock, os.O_RDONLY | os.O_NOFOLLOW | os.O_NONBLOCK)
    except FileNotFoundError:
        return False
    try:
        if os.read(fd, 32) != f"{pid}\n".encode():
            return False
        try:
            fcntl.flock(fd, fcntl.LOCK_SH | fcntl.LOCK_NB)
        except BlockingIOError:
            return True
        return False
    finally:
        os.close(fd)


def _job_environment(paths: Paths) -> dict[str, str]:
    if not in_test_mode():
        return {}
    base = os.environ.get("LAUNCHVIATUNNEL_TEST_BASE") or gettempdir()
    return {
        "HOME": str(paths.home),
        "PATH": os.environ.get("PATH", ""),
        "TMPDIR": gettempdir(),
        "LAUNCHVIATUNNEL_TEST": "1",
        "LAUNCHVIATUNNEL_TEST_BASE": str(Path(base).absolute()),
        **{
            key: value
            for key, value in os.environ.items()
            if key.startswith("LAUNCHVIATUNNEL_LIMIT_")
        },
    }


def start_watch_job(paths: Paths, app: str, pid: int, build: Build) -> None:
    """Require the watcher to hold the app lock before the launcher exits."""
    log = paths.watch_log(app)
    lock = paths.watch_lock(app)
    domain = f"gui/{os.getuid()}"
    prefix = f"{identifier_prefix()}watch.{app}."
    target = None
    try:
        ctl = system_program("launchctl")
        argv = [
            *lvt_entrypoint(),
            "watch-update",
            app,
            str(pid),
            "--build",
            build.argument(),
        ]
        with (
            open_private_log(log),
            NamedTemporaryFile(
                dir=paths.state_dir, prefix=prefix, suffix=".plist"
            ) as definition,
        ):
            label = Path(definition.name).stem
            job = f"{domain}/{label}"
            plistlib.dump(
                {
                    "Label": label,
                    "ProgramArguments": [
                        "/bin/sh",
                        "-c",
                        _WATCH_AND_UNLOAD,
                        "watch-update",
                        ctl,
                        job,
                        *argv,
                    ],
                    "EnvironmentVariables": _job_environment(paths),
                    "RunAtLoad": True,
                    "StandardOutPath": os.devnull,
                    "StandardErrorPath": str(log),
                },
                definition,
            )
            definition.flush()
            target = job
            result = run_program(
                [ctl, "bootstrap", domain, definition.name],
                capture_output=True,
                timeout=_START_TIMEOUT,
            )
            if result.returncode:
                target = None
                raise OSError("Could not bootstrap the watch job.")
        deadline = time.monotonic() + _START_TIMEOUT
        while time.monotonic() < deadline:
            if _watching(lock, pid):
                return
            time.sleep(0.05)
        raise TimeoutError("The watch job did not acquire the app lock.")
    except (OSError, RuntimeError, ValueError, subprocess.TimeoutExpired):
        if target is not None:
            with suppress(OSError, subprocess.TimeoutExpired):
                run_program(
                    [ctl, "bootout", target],
                    capture_output=True,
                    timeout=_START_TIMEOUT,
                )
        raise ActionError(
            Problem(
                "watcher-start-failed",
                "The app opened but the update watcher failed to start.",
                "Check the GUI session and the private watcher log.",
            )
        ) from None
