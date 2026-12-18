# SPDX-License-Identifier: GPL-3.0-or-later

"""Choose the first host that passes its checks and establishes a forward."""

import os
import shutil
import subprocess
from collections.abc import Awaitable, Callable
from dataclasses import dataclass
from pathlib import Path

from ..config import ExitConfig
from ..errors import Problem
from ..limits import seconds
from ..run import SSH_OPTIONS, run_program_async, system_program
from .state import Skipped, utc_now
from .tunnel import ForwardError, PortBusyError, TunnelSetupError, check_port_free

_CHECK_EXECUTABLE = "LAUNCHVIATUNNEL_CHECK_EXECUTABLE"


@dataclass(frozen=True)
class Selection:
    """An owned forward and the skips in attempt order, or None for both host and process."""

    host: str | None
    process: subprocess.Popen | None
    skipped: list[Skipped]


def resolve_check_executable(
    config: ExitConfig, *, use_applied: bool = True
) -> str | None:
    """Find the check on PATH, honoring the applied path for a running service."""
    if config.check is None:
        return None

    override = os.environ.get(_CHECK_EXECUTABLE) if use_applied else None
    if override is not None:
        if Path(override).is_absolute():
            return override
        message = f"{_CHECK_EXECUTABLE} must be an absolute path"
    else:
        name = config.check[0]
        executable = shutil.which(name, path=os.environ.get("PATH", ""))
        if executable is not None:
            return str(Path(executable).absolute())
        message = f"Check executable {name!r} is missing or not executable"
    raise TunnelSetupError(
        Problem(
            "check-executable-unavailable",
            message,
            "Check the command and run lvt apply.",
        )
    )


def _start_error(step: str, error: OSError) -> TunnelSetupError:
    return TunnelSetupError(
        Problem(
            f"{step}-start-failed",
            f"Cannot start {step} ({error})",
            "Check that the executable is installed and can run.",
        )
    )


async def _probe(
    step: str, argv: list[str], *, stdout: int | None = None
) -> str | None:
    limit = seconds(step)
    try:
        code = await run_program_async(argv, timeout=limit, stdout=stdout)
    except subprocess.TimeoutExpired:
        return f"{step} exceeded its {limit:g}-second limit"
    except OSError as error:
        raise _start_error(step, error) from error
    if code != 0:
        return f"{step} exited with code {code}"
    return None


async def select_host(
    config: ExitConfig,
    start_forward: Callable[[str, int], Awaitable[subprocess.Popen]],
    *,
    check_executable: str | None = None,
) -> Selection:
    """Run one pass over the hosts. The caller takes over the returned process.

    Pass a path from resolve_check_executable to use the same path in service state.
    """
    skipped: list[Skipped] = []
    try:
        check_port_free(config.socks_port)
        if config.check is not None and check_executable is None:
            check_executable = resolve_check_executable(config)
        for host in config.hosts:
            if config.check is not None and check_executable is not None:
                arguments = [arg.replace("{host}", host) for arg in config.check[1:]]
                # The service log receives standard error.
                reason = await _probe("check", [check_executable, *arguments], stdout=2)
                if reason is not None:
                    skipped.append(Skipped(host=host, reason=reason, at=utc_now()))
                    continue

            try:
                ssh = system_program("ssh")
            except OSError as error:
                raise _start_error("login", error) from error
            reason = await _probe("login", [ssh, *SSH_OPTIONS, "--", host, "true"])
            if reason is not None:
                skipped.append(Skipped(host=host, reason=reason, at=utc_now()))
                continue

            try:
                process = await start_forward(host, config.socks_port)
            except ForwardError as error:
                skipped.append(Skipped(host=host, reason=str(error), at=utc_now()))
                continue
            return Selection(host, process, skipped)
    except (PortBusyError, TunnelSetupError) as error:
        skipped.append(Skipped(host=None, reason=str(error), at=utc_now()))
    return Selection(None, None, skipped)
