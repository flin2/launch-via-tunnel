# SPDX-License-Identifier: GPL-3.0-or-later

from ..config import AppConfig, Config, ExitConfig, load_config
from ..errors import ActionError, Problem, UsageError
from ..paths import Paths
from ..proxy.state import State, read_state
from ..service.launchd import ensure_ready


def select_exit(config: Config, requested: str | None) -> str:
    if requested is not None:
        config.require_exit(requested)
        return requested
    if not config.exits:
        raise UsageError(
            Problem("no-exits", "No exit is configured.", "Run lvt config check.")
        )
    if len(config.exits) != 1:
        raise UsageError(
            Problem(
                "exit-required",
                "Several exits are configured.",
                "Choose one with --exit EXIT.",
            )
        )
    return next(iter(config.exits))


def require_applied(name: str, state: State, configured: ExitConfig | None) -> None:
    if state["phase"] == "stale":
        message = f"{name}: service is stale."
    elif configured is None or state["applied_digest"] != configured.digest:
        message = f"{name}: exit settings changed."
    else:
        return
    raise ActionError(Problem("not-applied", message, "Run lvt apply."))


def observe_ready_exit(paths: Paths, name: str, configured: ExitConfig) -> State:
    """Return the trusted ready state without starting or waiting for a service."""
    state = read_state(paths, name)
    if state is None:
        raise ActionError(
            Problem(
                "service-not-running",
                f"{name}: no service is running.",
                f"Run lvt proxy start {name}.",
            )
        )

    require_applied(name, state, configured)
    if state["phase"] != "up":
        reasons = "".join(
            f"\n  {skip['host'] + ': ' if skip['host'] is not None else ''}"
            f"{skip['reason']}"
            for skip in state["skipped"]
        )
        raise ActionError(
            Problem(
                "exit-not-up",
                f"{name}: service is in phase {state['phase']}.{reasons}",
                f"Check the service log at {paths.exit_log(name)}.",
            )
        )

    return state


def require_launcher_mode(app: AppConfig, expected: str | None) -> None:
    if expected is not None and expected != app.launcher_mode:
        raise ActionError(
            Problem(
                "launcher-outdated",
                "This launch uses a different mode from the configured Finder launcher.",
                "Run lvt apply if you have not applied the mode change yet. Open the current launcher in Finder.",
            )
        )


def ready_exit(
    paths: Paths,
    name: str,
    *,
    app_name: str | None = None,
    launcher_mode: str | None = None,
) -> State:
    """Start or wait for an exit, then verify its settings and app assignment."""
    state = ensure_ready(paths, name)
    # Reload settings after the wait so an edit during startup cannot pass on the old digest.
    config = load_config(paths.config)
    require_applied(name, state, config.exits.get(name))
    if app_name is not None:
        app = config.apps.get(app_name)
        if app is None or app.exit != name:
            raise ActionError(
                Problem(
                    "app-exit-changed",
                    f"App {app_name!r} no longer uses exit {name!r}.",
                    "Retry with the current configuration.",
                )
            )
        require_launcher_mode(app, launcher_mode)
    return state
