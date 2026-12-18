# SPDX-License-Identifier: GPL-3.0-or-later

"""Report the installation, live exit state and desktop app processes."""

import os
from argparse import Namespace
from collections import defaultdict
from dataclasses import replace
from pathlib import Path
from typing import TypedDict

from ..config import AppConfig, Config, ExitConfig, load_config
from ..errors import ActionError, Problem
from ..launch.bundle import (
    process_uses_proxy,
    resolve_bundle_and_copies,
    running_pids_for,
)
from ..launch.env import find_program
from ..launch.stubs import desired_stubs
from ..names import exit_label
from ..output import Report
from ..paths import Paths
from ..proxy.state import Phase, Skipped, read_state
from ..service.apply import _usable_executable, report_executables
from ..service.launchd import is_loaded
from ..service.marks import read_marked_launch_agent


class _ExitReport(TypedDict):
    exit: str
    service: str
    phase: Phase | None
    host: str | None
    since: str | None
    skipped: list[Skipped]
    socks_port: int
    http_port: int
    version: str | None
    config_current: bool | None


class _LauncherReport(TypedDict):
    kind: str
    name: str
    path: str
    state: str


class _AppReport(TypedDict):
    name: str
    exit: str
    bundle: str | None
    program: str | None
    launchers: list[_LauncherReport]
    running: str | None


def _installed_digest(definition: dict[str, object] | None) -> str | None:
    environment = definition.get("EnvironmentVariables") if definition else None
    if isinstance(environment, dict):
        digest = environment.get("LAUNCHVIATUNNEL_APPLIED_DIGEST")
        if isinstance(digest, str):
            return digest
    return None


def _exit_report(paths: Paths, name: str, config: ExitConfig) -> _ExitReport:
    definition = read_marked_launch_agent(paths.launch_agent(name))
    if definition is None:
        service = "not installed"
    else:
        service = "loaded" if is_loaded(exit_label(name)) else "not loaded"

    state = read_state(paths, name)
    applied = (
        state["applied_digest"] if state is not None else _installed_digest(definition)
    )
    skipped: list[Skipped] = []
    if state is not None:
        skipped = [
            Skipped(host=entry["host"], reason=entry["reason"], at=entry["at"])
            for entry in state["skipped"]
        ]
    return _ExitReport(
        exit=name,
        service=service,
        phase=state["phase"] if state is not None else None,
        host=state["host"] if state is not None else None,
        since=state["since"] if state is not None else None,
        skipped=skipped,
        socks_port=state["socks_port"] if state is not None else config.socks_port,
        http_port=state["http_port"] if state is not None else config.http_port,
        version=state["version"] if state is not None else None,
        config_current=config.digest == applied if applied is not None else None,
    )


def _app_report(
    paths: Paths,
    name: str,
    app: AppConfig,
    launchers: list[_LauncherReport],
    http_port: int,
) -> _AppReport:
    bundle = running = None
    program = find_program(app.program, paths=paths)
    if app.bundle:
        try:
            found, executables = resolve_bundle_and_copies(paths, name, app.bundle)
        except ActionError as error:
            if error.problems[0].code not in ("bundle-not-found", "invalid-bundle"):
                raise
        else:
            bundle = str(found.path)
            pids = running_pids_for(executables)
            if not pids:
                running = "not running"
            elif app.bundle_flags != "chromium":
                running = "running"
            elif all(process_uses_proxy(pid, http_port) for pid in pids):
                running = "through proxy"
            else:
                running = "without proxy"
    return _AppReport(
        name=name,
        exit=app.exit,
        bundle=bundle,
        program=program,
        launchers=launchers,
        running=running,
    )


def _recorded_executable(paths: Paths, name: str) -> Path | None:
    definition = read_marked_launch_agent(paths.launch_agent(name))
    match definition:
        case {"ProgramArguments": [str(lvt), "serve", exit_name]} if exit_name == name:
            path = Path(lvt)
            if path.is_absolute() and _usable_executable(path) == path:
                return path
    return None


def _launcher_reports(paths: Paths, config: Config) -> dict[str, list[_LauncherReport]]:
    launchers: dict[str, list[_LauncherReport]] = defaultdict(list)
    if not any(
        app.launcher_app or app.launcher_command for app in config.apps.values()
    ):
        return launchers
    try:
        lvt, alias = report_executables()
    except ActionError as error:
        if error.problems[0].code != "unusable-lvt-path":
            raise
        # A source-only invocation can use the executable recorded for each exit.
        alias = None
        stubs = []
        for name, app in config.apps.items():
            if not (app.launcher_app or app.launcher_command):
                continue
            if recorded := _recorded_executable(paths, app.exit):
                subset = replace(config, apps={name: app})
                stubs.extend(desired_stubs(paths, subset, lvt=recorded))
                continue
            for kind, title, resolve in (
                ("command", app.launcher_command, paths.launcher_command),
                ("app", app.launcher_app, paths.launcher_app),
            ):
                if title:
                    path = resolve(title)
                    state = "outdated" if os.path.lexists(path) else "missing"
                    launchers[name].append(
                        _LauncherReport(
                            kind=kind, name=title, path=str(path), state=state
                        )
                    )
    else:
        stubs = desired_stubs(paths, config, lvt=lvt)
    for stub in stubs:
        comparison = stub.compare(alias=alias)
        state = {"equal": "current", "missing": "missing"}.get(comparison, "outdated")
        launchers[stub.app].append(
            _LauncherReport(
                kind="app" if stub.bundle else "command",
                name=stub.path.stem if stub.bundle else stub.path.name,
                path=str(stub.path),
                state=state,
            )
        )
    return launchers


def _exit_block(row: _ExitReport) -> str:
    current = {True: "yes", False: "no", None: "unknown"}[row["config_current"]]
    lines = [
        f"Exit {row['exit']}",
        f"  Service: {row['service']}",
        f"  Phase: {row['phase'] or 'unknown'}",
        f"  Host: {row['host'] or 'unknown'}",
        f"  Since: {row['since'] or 'unknown'}",
        f"  SOCKS port: {row['socks_port']}",
        f"  HTTP port: {row['http_port']}",
        f"  Version: {row['version'] or 'unknown'}",
        f"  Configuration current: {current}",
    ]
    for entry in row["skipped"]:
        host = f" {entry['host']}" if entry["host"] is not None else ""
        lines.append(f"  Skipped{host} at {entry['at']}: {entry['reason']}")
    return "\n".join(lines)


def _app_block(row: _AppReport) -> str:
    lines = [
        f"App {row['name']}",
        f"  Exit: {row['exit']}",
        f"  Bundle: {row['bundle'] or 'not found'}",
        f"  Program: {row['program'] or 'not found'}",
        f"  Running: {row['running'] or 'unknown'}",
    ]
    lines.extend(
        f"  Launcher {stub['kind']} {stub['name']} ({stub['path']}): {stub['state']}"
        for stub in row["launchers"]
    )
    return "\n".join(lines)


def _status(paths: Paths, requested: str | None, *, include_apps: bool) -> Report:
    config = load_config(paths.config)
    exits = (
        config.exits
        if requested is None
        else {requested: config.require_exit(requested)}
    )
    try:
        rows = {name: _exit_report(paths, name, item) for name, item in exits.items()}
        data: dict[str, object] = {"exits": list(rows.values())}
        blocks = [_exit_block(row) for row in rows.values()]
        if include_apps:
            launchers = _launcher_reports(paths, config)
            apps = [
                _app_report(
                    paths, name, app, launchers[name], rows[app.exit]["http_port"]
                )
                for name, app in config.apps.items()
            ]
            data["apps"] = apps
            blocks.extend(_app_block(row) for row in apps)
    except (ActionError, OSError) as error:
        raise ActionError(
            Problem(
                "status-unavailable",
                f"Could not observe status: {error}",
                "Check access to the service definitions and the system process tools.",
            )
        ) from error
    return Report(data=data, stdout="\n\n".join(blocks) + "\n" if blocks else "")


def status(_args: Namespace, paths: Paths) -> Report:
    return _status(paths, None, include_apps=True)


def proxy_status(args: Namespace, paths: Paths) -> Report:
    return _status(paths, args.exit, include_apps=False)
