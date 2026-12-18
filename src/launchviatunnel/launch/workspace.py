# SPDX-License-Identifier: GPL-3.0-or-later

"""Hand a generated launch to the desktop workspace and verify its process."""

import json
import os
import subprocess
from importlib.resources import as_file, files
from pathlib import Path

from ..errors import ActionError, Problem
from ..names import in_test_mode
from ..run import run_program, system_program
from .bundle import running_pids_for

_LAUNCH_TIMEOUT = 30


def _failed(message: str) -> ActionError:
    return ActionError(
        Problem(
            "exec-failed",
            message,
            "Quit the app and check lvt status before retrying.",
        )
    )


def request_bundle(
    bundle: Path, arguments: list[str], environment: dict[str, str]
) -> dict[str, object]:
    """Request a new launch without forcing another instance of a running app."""
    request = json.dumps(
        {"bundle": str(bundle), "arguments": arguments, "environment": environment}
    )
    script = files("launchviatunnel").joinpath("data", "launch-app.js")
    mode = "simulate" if in_test_mode() else "launch"
    try:
        with as_file(script) as helper:
            result = run_program(
                [
                    system_program("osascript"),
                    "-l",
                    "JavaScript",
                    str(helper),
                    mode,
                    request,
                ],
                capture_output=True,
                timeout=_LAUNCH_TIMEOUT,
            )
        if result.returncode:
            raise _failed("The workspace could not open the selected bundle.")
        app = json.loads(result.stdout)
    except subprocess.TimeoutExpired:
        raise _failed("The workspace did not confirm the launch in time.") from None
    except (ValueError, OSError):
        raise _failed(
            "Could not obtain an application process from the workspace."
        ) from None

    if not isinstance(app, dict) or app.get("reused") is not False:
        raise _failed("The workspace did not confirm a new application instance.")
    return app


def _matches_path(reported: object, expected: Path) -> bool:
    # The workspace can report an alias such as /var for /private/var. Keep the pre-launch target fixed.
    if not isinstance(reported, str):
        return False
    path = Path(reported)
    try:
        return path.is_absolute() and path.resolve(strict=True) == expected
    except (OSError, RuntimeError, ValueError):
        return False


def launch_bundle(
    bundle: Path, executable: Path, arguments: list[str], environment: dict[str, str]
) -> int:
    app = request_bundle(bundle, arguments, environment)
    pid = app.get("pid")
    if (
        type(pid) is not int
        or not 1 < pid < 2**31
        or pid == os.getpid()
        or app.get("terminated") is not False
        or not _matches_path(app.get("bundle"), bundle)
        or not _matches_path(app.get("executable"), executable)
        or running_pids_for((executable,)) != (pid,)
    ):
        raise _failed(
            "The workspace did not return the selected application's process."
        )
    try:
        os.kill(pid, 0)
    except OSError:
        raise _failed("The launched application is no longer available.") from None
    return pid
