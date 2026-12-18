# SPDX-License-Identifier: GPL-3.0-or-later

"""Launch a desktop app with process-scoped proxy settings."""

import os
import subprocess
from argparse import Namespace
from collections.abc import Sequence
from dataclasses import dataclass
from pathlib import Path
from typing import NoReturn

from ..config import load_config
from ..errors import ActionError, CommandError, Problem, UsageError
from ..names import is_name
from ..output import Report
from ..paths import Paths
from ..run import replace_program, start_process, terminate
from .bundle import (
    Bundle,
    chromium_proxy_switch,
    require_macos,
    resolve_bundle_and_copies,
    running_pids_for,
)
from .env import proxy_environment
from .ready import ready_exit, require_launcher_mode
from .watch_job import start_watch_job
from .watcher import Build, bundle_build, lvt_entrypoint, open_private_log
from .workspace import launch_bundle

_CHROMIUM_BYPASS_SWITCH = "--proxy-bypass-list=localhost;127.0.0.1;[::1]"
_REOPEN_UNAVAILABLE = (
    "Automatic reopening is unavailable. Check the bundle identifier and version."
)


@dataclass(frozen=True)
class _Launch:
    bundle: Bundle
    executables: tuple[Path, ...]
    arguments: list[str]
    environment: dict[str, str]
    watch: bool
    build: Build | None


def _require_app_stopped(
    paths: Paths, app: str, candidates: Sequence[str]
) -> tuple[Bundle, tuple[Path, ...]]:
    bundle, executables = resolve_bundle_and_copies(paths, app, candidates)
    if running_pids_for(executables):
        raise ActionError(
            Problem(
                "app-running",
                f"App {app!r} is already running and cannot receive new proxy settings.",
                "Quit the running application first.",
            )
        )
    return bundle, executables


def _start_watcher(
    paths: Paths, app: str, pid: int, gateway_build: Build | None
) -> subprocess.Popen:
    log = paths.watch_log(app)
    try:
        argv = [*lvt_entrypoint(), "watch-update", app, str(pid)]
        if gateway_build is not None:
            argv.extend(["--gateway", "--build", gateway_build.argument()])
        with open_private_log(log) as descriptor:
            return start_process(argv, stdout=descriptor, stderr=descriptor)
    except (OSError, RuntimeError) as error:
        raise ActionError(
            Problem(
                "watcher-start-failed",
                f"Could not start the update watcher for app {app!r}: {error}.",
                f"Check the log path {log}.",
            )
        ) from None


def _prepare(
    args: Namespace, paths: Paths, *, launcher_mode: str | None = None
) -> _Launch:
    require_macos()
    app = load_config(paths.config).require_app(args.app)
    require_launcher_mode(app, launcher_mode)
    if not app.bundle:
        raise UsageError(
            Problem(
                "bundle-required",
                f"App {args.app!r} has no bundle candidates.",
                "Set bundle in the app's configuration.",
            )
        )

    _require_app_stopped(paths, args.app, app.bundle)
    state = ready_exit(paths, app.exit, app_name=args.app, launcher_mode=launcher_mode)

    # The bundle can be replaced or the app can start while the service comes up.
    bundle, executables = _require_app_stopped(paths, args.app, app.bundle)
    watch = app.reopen_after_update
    build = bundle_build(bundle, executables) if launcher_mode and watch else None
    if launcher_mode == "gateway" and watch and build is None:
        _launch_diagnostic(paths, args.app, _REOPEN_UNAVAILABLE)
        watch = False
    switches = []
    if app.bundle_flags == "chromium":
        switches = [chromium_proxy_switch(state["http_port"]), _CHROMIUM_BYPASS_SWITCH]
    return _Launch(
        bundle,
        executables,
        [*switches, *args.args],
        proxy_environment(state),
        watch,
        build,
    )


def _exec_launch(paths: Paths, app: str, launch: _Launch) -> NoReturn:
    watcher = (
        _start_watcher(paths, app, os.getpid(), launch.build) if launch.watch else None
    )
    try:
        replace_program(
            [str(launch.bundle.executable), *launch.arguments],
            env=launch.environment,
        )
    except ActionError:
        if watcher is not None:
            terminate(watcher)
        raise


def open_app(args: Namespace, paths: Paths) -> NoReturn:
    _exec_launch(paths, args.app, _prepare(args, paths))


def _launch_diagnostic(paths: Paths, app: str, message: str) -> None:
    try:
        with open_private_log(paths.launch_log(app)) as log:
            os.write(log, f"{message}\n".encode())
    except OSError:
        raise ActionError(
            Problem(
                "launcher-file-failed",
                "Could not write the app launch log.",
                "Check the log directory permissions.",
            )
        ) from None


def _failure_message(problem: Problem, *, gateway: bool) -> str:
    # Config, service and subprocess errors can contain private values.
    if gateway:
        if problem.code == "exec-failed":
            return "Could not execute the selected application. Check the bundle executable and its permissions."
        if problem.code == "watcher-start-failed":
            return "Could not start the update watcher. Check the log directory permissions."
    if problem.code in {
        "app-running",
        "exec-failed",
        "launcher-outdated",
        "macos-required",
        "watcher-start-failed",
    }:
        return f"{problem.message} {problem.fix}".strip()
    if problem.code == "not-applied":
        return (
            "Exit settings changed or are not installed (not-applied). Run lvt apply."
        )
    return f"Launch failed ({problem.code}). Run lvt doctor and check lvt status."


def _report_launch_failure(
    paths: Paths, app: str, error: CommandError, *, gateway: bool = False
) -> Report:
    if not is_name(app):
        raise error
    message = _failure_message(error.problems[0], gateway=gateway)
    _launch_diagnostic(paths, app, message)
    return Report(exit_code=error.exit_code, message=message)


def launch_gateway(args: Namespace, paths: Paths) -> Report:
    """Replace the generated Finder launcher's process with the target."""
    try:
        _exec_launch(paths, args.app, _prepare(args, paths, launcher_mode="gateway"))
    except CommandError as error:
        return _report_launch_failure(paths, args.app, error, gateway=True)


def launch_app(args: Namespace, paths: Paths) -> Report:
    """Launch from a generated app without replacing its process with the target."""
    try:
        launch = _prepare(args, paths, launcher_mode="native")
        pid = launch_bundle(
            launch.bundle.path,
            launch.executables[0],
            launch.arguments,
            launch.environment,
        )
        if launch.build is not None:
            start_watch_job(paths, args.app, pid, launch.build)
    except CommandError as error:
        return _report_launch_failure(paths, args.app, error)
    if launch.watch and launch.build is None:
        _launch_diagnostic(paths, args.app, _REOPEN_UNAVAILABLE)
    return Report()
