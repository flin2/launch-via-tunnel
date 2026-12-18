# SPDX-License-Identifier: GPL-3.0-or-later

from argparse import Namespace
from pathlib import Path
from typing import NoReturn

from ..config import load_config
from ..errors import ActionError, Problem, UsageError
from ..paths import Paths
from ..run import replace_program
from .env import find_program, proxy_environment
from .ready import ready_exit


def run_app(args: Namespace, paths: Paths) -> NoReturn:
    app = load_config(paths.config).require_app(args.app)
    if not app.program:
        raise UsageError(
            Problem(
                "program-required",
                f"App {args.app!r} has no program candidates.",
                "Set program in the app's configuration.",
            )
        )

    executable = find_program(app.program, paths=paths)
    if executable is None:
        candidates = ", ".join(repr(candidate) for candidate in app.program)
        raise ActionError(
            Problem(
                "program-not-found",
                f"No executable program found for app {args.app!r}. Tried {candidates}.",
                "Set program to an executable file or a program on PATH.",
            )
        )

    target = Path(executable)
    state = ready_exit(paths, app.exit, app_name=args.app)
    paths.require_launcher_target(target)
    replace_program(
        [executable, *app.program_args, *args.args], env=proxy_environment(state)
    )
