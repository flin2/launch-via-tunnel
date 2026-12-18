# SPDX-License-Identifier: GPL-3.0-or-later

"""Run one exit's HTTP listener and supervise its SSH forward."""

import asyncio
import errno
import os
import signal
from argparse import Namespace
from collections.abc import Sequence
from contextlib import suppress

from ..config import ExitConfig, load_config
from ..errors import ActionError, Problem
from ..limits import seconds
from ..output import Report
from ..paths import Paths
from ..run import terminate_async
from .http import start_http_proxy
from .select import resolve_check_executable, select_host
from .state import Phase, Skipped, remove_state, utc_now, write_state
from .tunnel import start_forward

_CHECK_EXECUTABLE = "LAUNCHVIATUNNEL_CHECK_EXECUTABLE"
_APPLIED_DIGEST = "LAUNCHVIATUNNEL_APPLIED_DIGEST"
_FORWARD_POLL_INTERVAL = 0.05


async def _serve(
    paths: Paths,
    name: str,
    config: ExitConfig,
    applied_digest: str,
    stale: bool,
    check_executable: str | None,
) -> None:
    loop = asyncio.get_running_loop()
    task = asyncio.current_task()
    phase: Phase = "starting"
    stopping = False
    listener = None
    process = None

    def stop() -> None:
        nonlocal stopping
        if not stopping:
            stopping = True
            # Let the bind finish so cleanup always receives the listener.
            if listener is not None:
                task.cancel()

    def publish(
        new_phase: Phase,
        skipped: Sequence[Skipped] = (),
        host: str | None = None,
    ) -> None:
        nonlocal phase
        write_state(
            paths,
            name,
            config,
            applied_digest=applied_digest,
            phase=new_phase,
            check_executable=check_executable,
            host=host,
            since=utc_now() if host is not None else None,
            ssh_pid=process.pid if new_phase == "up" else None,
            skipped=skipped,
        )
        phase = new_phase
        details = []
        if new_phase == "stale":
            details.append("configuration changed; run lvt apply")
        if host is not None:
            details.append(f"using {host!r}")
        details.extend(
            f"{skip['host']!r}: {skip['reason']}"
            if skip["host"] is not None
            else skip["reason"]
            for skip in skipped
        )
        message = f"{name}: {phase}" + (" - " + "; ".join(details) if details else "")
        # A disconnected terminal must not leave a buffered write to retry at exit.
        with suppress(OSError):
            os.write(2, (message + "\n").encode("utf-8", errors="backslashreplace"))

    def forward_exited() -> bool:
        code = process.poll()
        if code is None:
            return False
        if phase != "waiting":
            loss = Skipped(
                host=choice.host,
                reason=f"SSH forward exited with code {code}",
                at=utc_now(),
            )
            publish("waiting", [loss] if phase == "up" else [*choice.skipped, loss])
        return True

    def request_phase() -> Phase:
        if stopping:
            return "waiting"
        # A request can observe a dead forward before the next supervisor poll.
        if phase == "up":
            forward_exited()
        return phase

    handlers = {}
    try:
        for sig in (signal.SIGTERM, signal.SIGINT, signal.SIGHUP):
            previous = signal.getsignal(sig)
            if sig == signal.SIGHUP and previous == signal.SIG_IGN:
                continue
            loop.add_signal_handler(sig, stop)
            handlers[sig] = previous
        try:
            listener = await start_http_proxy(
                config.http_port, config.socks_port, request_phase
            )
        except OSError as error:
            address = f"127.0.0.1:{config.http_port}"
            if error.errno == errno.EADDRINUSE:
                problem = Problem(
                    "http-port-busy",
                    f"{name}: HTTP port {address} is in use.",
                    "Free the HTTP port or configure another port.",
                )
            else:
                problem = Problem(
                    "http-bind-failed",
                    f"{name}: Cannot bind HTTP port {address} ({error}).",
                    "Check that the service can bind the configured port on loopback.",
                )
            raise ActionError(problem) from error
        if stopping:
            return
        if stale:
            publish("stale")
            await loop.create_future()
            return

        retry_pause = seconds("retry_pause")
        while True:
            publish("starting")
            choice = await select_host(
                config, start_forward, check_executable=check_executable
            )
            process = choice.process
            if process is None:
                publish("waiting", choice.skipped)
            else:
                if not forward_exited():
                    publish("up", choice.skipped, choice.host)
                    while not forward_exited():
                        await asyncio.sleep(_FORWARD_POLL_INTERVAL)
                exited, process = process, None
                await terminate_async(exited)
            await asyncio.sleep(retry_pause)
    except asyncio.CancelledError:
        if not stopping:
            raise
    finally:
        stopping = True
        try:
            try:
                if listener is not None:
                    try:
                        remove_state(paths, name)
                    finally:
                        await listener.close()
            finally:
                if process is not None:
                    await terminate_async(process)
        finally:
            for sig, previous in handlers.items():
                loop.remove_signal_handler(sig)
                signal.signal(sig, previous)


def serve(args: Namespace, paths: Paths) -> Report:
    config = load_config(paths.config).require_exit(args.exit)
    digest = config.digest
    applied_digest = os.environ.get(_APPLIED_DIGEST)
    stale = applied_digest is not None and applied_digest != digest
    if stale:
        check_executable = os.environ.get(_CHECK_EXECUTABLE)
    else:
        check_executable = resolve_check_executable(config)
    asyncio.run(
        _serve(
            paths,
            args.exit,
            config,
            digest if applied_digest is None else applied_digest,
            stale,
            check_executable,
        )
    )
    return Report()
