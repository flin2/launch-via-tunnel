# SPDX-License-Identifier: GPL-3.0-or-later

import asyncio
import errno
import os
import socket
import subprocess

from ..errors import ActionError, Problem
from ..limits import seconds
from ..run import (
    SSH_OPTIONS,
    run_program_async,
    start_process,
    system_program,
    terminate_async,
)

_LOOPBACK = "127.0.0.1"
_POLL_INTERVAL = 0.05


class PortBusyError(ActionError):
    """The SOCKS port is in use, so the pass must stop."""


class ForwardError(ActionError):
    """This host did not establish a forward and can be skipped."""


class TunnelSetupError(ActionError):
    """A local error prevents establishing or verifying any forward."""


def check_port_free(port: int) -> None:
    """Check that the SOCKS port can be bound on loopback, then release it."""
    try:
        with socket.socket(socket.AF_INET, socket.SOCK_STREAM) as check:
            # Match SSH's reuse of addresses with connections still in TIME_WAIT.
            check.setsockopt(socket.SOL_SOCKET, socket.SO_REUSEADDR, 1)
            check.bind((_LOOPBACK, port))
    except OSError as error:
        address = f"{_LOOPBACK}:{port}"
        if error.errno == errno.EADDRINUSE:
            raise PortBusyError(
                Problem(
                    "socks-port-busy",
                    f"SOCKS port {address} is in use",
                    "Free the SOCKS port or configure another port.",
                )
            ) from error
        raise TunnelSetupError(
            Problem(
                "socks-port-check-failed",
                f"Cannot bind SOCKS port {address} ({error})",
                "Check that the service can bind the configured port on loopback.",
            )
        ) from error


def _ownership_error(reason: str) -> TunnelSetupError:
    return TunnelSetupError(
        Problem(
            "lsof-failed",
            f"Cannot verify the SSH listener with lsof ({reason})",
            "Check that lsof is installed and can inspect the SSH process.",
        )
    )


def _forward_error(host: str, reason: str) -> ForwardError:
    return ForwardError(
        Problem(
            "ssh-forward-failed",
            f"SSH forward for {host!r} failed ({reason})",
            "Check the SSH output in the service log.",
        )
    )


async def _confirm_listener(argv: list[str], limit: float) -> None:
    while True:
        try:
            code = await run_program_async(
                argv, timeout=limit, stdout=subprocess.DEVNULL
            )
        except OSError as error:
            raise _ownership_error(str(error)) from error
        if code == 0:
            return
        if code != 1:
            raise _ownership_error(f"exit code {code}")
        await asyncio.sleep(_POLL_INTERVAL)


async def _wait_for_listener(
    process: subprocess.Popen, lsof: str, address: str, limit: float
) -> None:
    argv = [
        lsof,
        "-w",
        "-nP",
        "-a",
        "-p",
        str(process.pid),
        f"-iTCP@{address}",
        "-sTCP:LISTEN",
    ]
    async with asyncio.timeout(limit):
        confirmation = asyncio.create_task(_confirm_listener(argv, limit))
        try:
            # Watch SSH independently because a running lsof can block until the deadline.
            while process.poll() is None:
                if confirmation.done():
                    confirmation.result()
                    return
                await asyncio.wait((confirmation,), timeout=_POLL_INTERVAL)
        finally:
            confirmation.cancel()
            await asyncio.gather(confirmation, return_exceptions=True)


async def start_forward(host: str, socks_port: int) -> subprocess.Popen:
    """Return an owned, confirmed forward. The caller takes over its cleanup."""
    check_port_free(socks_port)
    try:
        lsof = system_program("lsof")
        if not os.access(lsof, os.X_OK):
            raise FileNotFoundError(f"{lsof} is missing or not executable")
    except OSError as error:
        raise _ownership_error(str(error)) from error

    limit = seconds("port_wait")
    address = f"{_LOOPBACK}:{socks_port}"
    try:
        process = start_process(
            [
                system_program("ssh"),
                *SSH_OPTIONS,
                "-N",
                "-D",
                address,
                "-o",
                "ExitOnForwardFailure=yes",
                "--",
                host,
            ]
        )
    except OSError as error:
        check_port_free(socks_port)
        raise _forward_error(host, str(error)) from error

    try:
        try:
            await _wait_for_listener(process, lsof, address, limit)
        except (TimeoutError, subprocess.TimeoutExpired) as error:
            raise _forward_error(
                host, f"listener was not confirmed within {limit:g} seconds"
            ) from error
        if (code := process.poll()) is not None:
            raise _forward_error(host, f"it exited with code {code} before listening")
    except BaseException as error:
        await terminate_async(process)
        if isinstance(error, ForwardError):
            check_port_free(socks_port)
        raise
    return process
