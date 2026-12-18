# SPDX-License-Identifier: GPL-3.0-or-later

import os
import shlex
from argparse import Namespace
from collections.abc import Mapping, Sequence
from pathlib import Path
from typing import NoReturn

from ..config import load_config
from ..errors import ActionError, Problem
from ..output import Report
from ..paths import Paths
from ..proxy.state import State
from ..run import replace_program
from ..service.marks import is_marked_command
from .ready import observe_ready_exit, ready_exit, select_exit


def proxy_environment(state: State) -> dict[str, str]:
    """Return the proxy overrides using the ready service's ports."""
    http = f"http://127.0.0.1:{state['http_port']}"
    socks = f"socks5h://127.0.0.1:{state['socks_port']}"
    bypass = "localhost,127.0.0.1,::1"
    return {
        "HTTP_PROXY": http,
        "HTTPS_PROXY": http,
        "ALL_PROXY": socks,
        "NO_PROXY": bypass,
        "http_proxy": http,
        "https_proxy": http,
        "all_proxy": socks,
        "no_proxy": bypass,
        "WS_PROXY": http,
        "WSS_PROXY": http,
        "NODE_USE_ENV_PROXY": "1",
    }


def shell_exports(environment: Mapping[str, str]) -> str:
    return "".join(
        f"export {name}={shlex.quote(value)}\n" for name, value in environment.items()
    )


def show_environment(args: Namespace, paths: Paths) -> Report:
    config = load_config(paths.config)
    name = select_exit(config, args.exit)
    state = observe_ready_exit(paths, name, config.exits[name])
    return Report(stdout=shell_exports(proxy_environment(state)))


def find_program(
    candidates: Sequence[str], *, paths: Paths | None = None
) -> str | None:
    """Find the first executable candidate, skipping generated command stubs."""
    for candidate in candidates:
        locations = (
            (candidate,)
            if os.path.isabs(candidate)
            else (
                os.path.join(directory or ".", candidate)
                for directory in os.get_exec_path()
            )
        )
        for location in locations:
            if not os.path.isfile(location) or not os.access(location, os.X_OK):
                continue
            path = Path(location)
            if paths is not None:
                paths.require_launcher_target(path)
            if not is_marked_command(path):
                return location
    return None


def exec_command(args: Namespace, paths: Paths) -> NoReturn:
    name = select_exit(load_config(paths.config), args.exit)
    state = ready_exit(paths, name)
    executable = args.command
    if not os.path.dirname(executable):
        executable = find_program((args.command,))
        if executable is None:
            raise ActionError(
                Problem(
                    "exec-failed",
                    f"No executable found on PATH for {args.command!r}.",
                    "Generated launchers are skipped. Use an explicit path to run one.",
                )
            )
    replace_program(
        [args.command, *args.args], executable=executable, env=proxy_environment(state)
    )
