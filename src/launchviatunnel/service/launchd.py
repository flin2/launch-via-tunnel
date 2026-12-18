# SPDX-License-Identifier: GPL-3.0-or-later

"""Manage per-exit LaunchAgents and wait for their listeners."""

import os
import socket
import subprocess
import sys
import time
from argparse import Namespace
from pathlib import Path
from typing import Literal

from ..config import load_config
from ..errors import ActionError, Problem
from ..limits import seconds
from ..names import exit_label, in_test_mode
from ..output import Report
from ..paths import Paths
from ..proxy.state import Skipped, State, read_state
from ..run import run_program, system_program
from .marks import is_marked_launch_agent

_LAUNCHCTL_TIMEOUT = 10
_POLL_INTERVAL = 0.2
_CONNECT_TIMEOUT = 0.2


def _launchd_available() -> bool:
    return sys.platform == "darwin" or in_test_mode()


def require_launchd() -> None:
    """Refuse operations that require the user's macOS launchd domain."""
    if not _launchd_available():
        raise ActionError(
            Problem(
                "macos-required",
                "Managing services with launchd requires macOS.",
                "",
            )
        )


def _launchctl(
    action: str,
    label: str,
    *,
    definition: Path | None = None,
    timeout: float | None = None,
) -> int:
    require_launchd()
    domain = f"gui/{os.getuid()}"
    args = (
        [domain, str(definition)] if definition is not None else [f"{domain}/{label}"]
    )
    try:
        result = run_program(
            [system_program("launchctl"), action, *args],
            timeout=_LAUNCHCTL_TIMEOUT if timeout is None else timeout,
            capture_output=True,
        )
    except subprocess.TimeoutExpired:
        if timeout is not None:
            raise
        detail = f"exceeded {_LAUNCHCTL_TIMEOUT} seconds"
    except OSError as error:
        detail = str(error)
    else:
        if action == "print" or result.returncode == 0:
            return result.returncode
        detail = result.stderr.decode(errors="replace").strip()
        if not detail:
            detail = f"exit code {result.returncode}"
    raise ActionError(
        Problem(
            "launchctl-failed",
            f"launchctl {action} failed for {label} ({detail}).",
            "Check that the macOS GUI session is active.",
        )
    )


def is_loaded(label: str) -> bool:
    """Return whether launchctl finds the given label in the GUI domain."""
    return _launchctl("print", label) == 0


def load(label: str, definition: Path, *, replace_loaded: bool = False) -> None:
    """Load a marked definition, optionally replacing a job that raced publication."""
    require_launchd()
    if definition.name != f"{label}.plist" or not is_marked_launch_agent(definition):
        if not definition.exists() and not definition.is_symlink():
            problem = Problem(
                "not-applied",
                f"No installed service definition for {label} at {definition}.",
                "Run lvt apply.",
            )
        else:
            problem = Problem(
                "unmarked-launch-agent",
                f"LaunchAgent {definition} lacks the expected mark for {label}.",
                "Check the file at that path before running lvt apply.",
            )
        raise ActionError(problem)
    if replace_loaded:
        unload(label)
    elif is_loaded(label):
        return
    _launchctl("enable", label)
    _launchctl("bootstrap", label, definition=definition)


def unload(label: str) -> None:
    """Boot out a loaded job and wait for launchctl to stop reporting it."""
    if not is_loaded(label):
        return
    _launchctl("bootout", label)

    deadline = time.monotonic() + seconds("unload_wait")
    while (remaining := deadline - time.monotonic()) > 0:
        try:
            if _launchctl("print", label, timeout=remaining) != 0:
                return
        except subprocess.TimeoutExpired:
            break
        time.sleep(max(0, min(_POLL_INTERVAL, deadline - time.monotonic())))
    raise ActionError(
        Problem(
            "unload-timeout",
            f"Timed out waiting for {label} to unload after bootout.",
            "Check the service with launchctl before retrying.",
        )
    )


def _accepts_connection(port: int, deadline: float) -> bool:
    remaining = deadline - time.monotonic()
    if remaining <= 0 or type(port) is not int or not 1024 <= port <= 65535:
        return False
    try:
        with socket.create_connection(
            ("127.0.0.1", port), timeout=min(remaining, _CONNECT_TIMEOUT)
        ):
            return True
    except OSError:
        return False


def _wait_ready(paths: Paths, name: str) -> State:
    deadline = time.monotonic() + seconds("ready_wait")
    previous_pid = None
    skipped: list[Skipped] = []
    while True:
        state = read_state(paths, name)
        if state is None:
            detail = "no running service state"
            previous_pid = None
            skipped = []
        else:
            phase = state["phase"]
            if phase == "stale":
                return state
            if (
                phase == "up"
                and _accepts_connection(state["socks_port"], deadline)
                and _accepts_connection(state["http_port"], deadline)
            ):
                return state
            detail = f"phase {phase}"
            if phase == "up":
                detail += ", waiting for both listeners"
            # A retry publishes "starting" before it has any new host results.
            if (
                phase != "starting"
                or state["skipped"]
                or previous_pid != state["service_pid"]
            ):
                skipped = state["skipped"]
            previous_pid = state["service_pid"]
        remaining = deadline - time.monotonic()
        if remaining <= 0:
            break
        time.sleep(min(remaining, _POLL_INTERVAL))

    reasons = "".join(
        f"\n  {skip['host'] + ': ' if skip['host'] is not None else ''}{skip['reason']}"
        for skip in skipped
    )
    raise ActionError(
        Problem(
            "ready-timeout",
            f"{name}: timed out waiting for the service ({detail}).{reasons}",
            f"Check the service log at {paths.exit_log(name)}.",
        )
    )


def ensure_ready(paths: Paths, name: str) -> State:
    """Start the installed service on demand and return the up or stale state."""
    if _launchd_available():
        load(exit_label(name), paths.launch_agent(name))
    elif read_state(paths, name) is None:
        raise ActionError(
            Problem(
                "macos-required",
                f"{name}: starting a service requires macOS.",
                "",
            )
        )
    return _wait_ready(paths, name)


def _proxy_action(
    args: Namespace, paths: Paths, action: Literal["start", "stop", "restart"]
) -> Report:
    require_launchd()
    config = load_config(paths.config)
    if args.exit is None:
        names = tuple(config.exits)
    else:
        config.require_exit(args.exit)
        names = (args.exit,)

    problems = []
    messages = []
    for name in names:
        try:
            if action in ("stop", "restart"):
                unload(exit_label(name))
            if action in ("start", "restart"):
                state = ensure_ready(paths, name)
                if state["phase"] == "stale":
                    raise ActionError(
                        Problem(
                            "not-applied",
                            f"{name}: service is stale.",
                            "Run lvt apply.",
                        )
                    )
        except ActionError as error:
            problems.extend(error.problems)
        else:
            messages.append(f"{name}: {'stopped' if action == 'stop' else 'up'}")
    return Report(
        exit_code=int(bool(problems)),
        problems=tuple(problems),
        message="\n".join(messages),
    )


def proxy_start(args: Namespace, paths: Paths) -> Report:
    return _proxy_action(args, paths, "start")


def proxy_stop(args: Namespace, paths: Paths) -> Report:
    return _proxy_action(args, paths, "stop")


def proxy_restart(args: Namespace, paths: Paths) -> Report:
    return _proxy_action(args, paths, "restart")
