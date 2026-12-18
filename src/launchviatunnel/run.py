# SPDX-License-Identifier: GPL-3.0-or-later

import asyncio
import os
import shutil
import signal
import subprocess
import sys
import time
from collections.abc import Sequence
from pathlib import Path
from typing import NoReturn

from .errors import ActionError, Problem
from .limits import seconds
from .names import in_test_mode

_SYSTEM_PROGRAMS = {
    "ssh": "/usr/bin/ssh",
    "launchctl": "/bin/launchctl",
    "ps": "/bin/ps",
    "osascript": "/usr/bin/osascript",
    "iconutil": "/usr/bin/iconutil",
    "lsof": "/usr/sbin/lsof",
}

SSH_OPTIONS = (
    "-T",
    "-S",
    "none",
    "-o",
    "ControlMaster=no",
    "-o",
    "ControlPersist=no",
    "-o",
    "BatchMode=yes",
    "-o",
    "ConnectTimeout=5",
    "-o",
    "ServerAliveInterval=15",
    "-o",
    "ServerAliveCountMax=2",
    "-o",
    "ForwardAgent=no",
    "-o",
    "ForkAfterAuthentication=no",
)


def system_program(name: str) -> str:
    fixed = _SYSTEM_PROGRAMS[name]
    if in_test_mode() or (name == "lsof" and sys.platform != "darwin"):
        executable = shutil.which(name, path=os.environ.get("PATH", ""))
        if executable is None:
            raise FileNotFoundError(f"{name} was not found on PATH")
        return str(Path(executable).absolute())
    return fixed


def replace_program(
    argv: Sequence[str], *, env: dict[str, str], executable: str | None = None
) -> NoReturn:
    """Replace this process, adding overrides to its inherited environment."""
    ignored = []
    try:
        # exec preserves ignored signals. Match subprocess's restore_signals behavior.
        for name in ("SIGPIPE", "SIGXFZ", "SIGXFSZ"):
            sig = getattr(signal, name, None)
            if sig is not None and signal.getsignal(sig) == signal.SIG_IGN:
                signal.signal(sig, signal.SIG_DFL)
                ignored.append(sig)
        os.execve(executable or argv[0], argv, os.environ | env)
    except (OSError, ValueError) as error:
        raise ActionError(
            Problem("exec-failed", f"Could not execute {argv[0]!r}: {error}.", "")
        ) from None
    finally:
        for sig in ignored:
            signal.signal(sig, signal.SIG_IGN)


def start_process(
    argv, *, stdout=None, stderr=None, text=False, env=None
) -> subprocess.Popen:
    """Start a program with closed input in its own process group."""
    return subprocess.Popen(
        argv,
        stdin=subprocess.DEVNULL,
        stdout=stdout,
        stderr=stderr,
        text=text,
        env=env,
        start_new_session=True,
    )


def terminate(process: subprocess.Popen) -> None:
    """Terminate a group started by start_process, including surviving helpers."""

    def signal_group(sig: int) -> None:
        try:
            os.killpg(process.pid, sig)
        except PermissionError:
            # macOS can deny a group signal while its exited leader awaits reaping.
            if process.poll() is None:
                raise
            os.killpg(process.pid, sig)

    try:
        signal_group(signal.SIGTERM)
        try:
            deadline = time.monotonic() + seconds("terminate")
        except ValueError:
            signal_group(signal.SIGKILL)
            raise
        while True:
            # The leader keeps the group alive. Probing while it exits can fail with EPERM on macOS.
            if process.poll() is not None:
                signal_group(0)
            remaining = deadline - time.monotonic()
            if remaining <= 0:
                signal_group(signal.SIGKILL)
                break
            time.sleep(min(remaining, 0.05))
    except ProcessLookupError:
        pass
    finally:
        process.wait()


def run_program(
    argv, *, timeout: float, capture_output=False, text=False, env=None
) -> subprocess.CompletedProcess:
    """Run a program to completion, cleaning up its group on timeout or exit."""
    output = subprocess.PIPE if capture_output else None
    with start_process(
        argv, stdout=output, stderr=output, text=text, env=env
    ) as process:
        try:
            stdout, stderr = process.communicate(timeout=timeout)
        finally:
            terminate(process)
        return subprocess.CompletedProcess(
            process.args, process.returncode, stdout, stderr
        )


async def terminate_async(process: subprocess.Popen) -> None:
    """Terminate and reap a process group without blocking the event loop."""
    cleanup = asyncio.create_task(asyncio.to_thread(terminate, process))
    cancelled = False
    while not cleanup.done():
        try:
            await asyncio.shield(cleanup)
        except asyncio.CancelledError:
            cancelled = True
    cleanup.result()
    if cancelled:
        raise asyncio.CancelledError


async def run_program_async(argv, *, timeout: float, stdout=None) -> int:
    """Return the exit code after cleanup, with output inherited unless stdout is redirected."""
    loop = asyncio.get_running_loop()
    deadline = loop.time() + timeout
    process = start_process(argv, stdout=stdout)
    try:
        while (code := process.poll()) is None:
            remaining = deadline - loop.time()
            if remaining <= 0:
                raise subprocess.TimeoutExpired(argv, timeout)
            await asyncio.sleep(min(0.02, remaining))
        return code
    finally:
        await terminate_async(process)
