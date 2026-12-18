# SPDX-License-Identifier: GPL-3.0-or-later

import argparse
import sys
from collections.abc import Callable, Sequence
from dataclasses import dataclass
from typing import Any, Literal, NoReturn

from . import __version__
from .config.commands import check_config, config_path, show_config
from .errors import ActionError, CommandError, Problem, UsageError
from .launch.env import exec_command, show_environment
from .launch.open import launch_app, launch_gateway, open_app
from .launch.run import run_app
from .launch.watcher import parse_build, watch_update
from .output import Report, emit
from .paths import Paths, resolve_paths
from .proxy.serve import serve
from .service.apply import apply, remove
from .service.launchd import proxy_restart, proxy_start, proxy_stop
from .sight.check import proxy_check
from .sight.doctor import doctor
from .sight.status import proxy_status, status

CommandPath = tuple[str, ...]
Argument = tuple[str, dict[str, Any]]
Handler = Callable[[argparse.Namespace, Paths], Report]


@dataclass(frozen=True)
class Command:
    summary: str
    package: str
    arguments: tuple[Argument, ...] = ()
    json: bool = False
    hidden: bool = False
    forward: Literal["app", "command"] | None = None
    handler: Handler | None = None


EXIT = ("exit", {"metavar": "EXIT"})
OPTIONAL_EXIT = ("exit", {"metavar": "EXIT", "nargs": "?"})
EXIT_OPTION = ("--exit", {"metavar": "EXIT", "help": "choose the exit"})
APP = ("app", {"metavar": "APP"})

COMMANDS: dict[CommandPath, Command] = {
    ("config",): Command("Inspect the configuration.", "foundation/config"),
    ("config", "check"): Command(
        "Validate the configuration.",
        "foundation/config",
        json=True,
        handler=check_config,
    ),
    ("config", "show"): Command(
        "Show the effective configuration.", "foundation/config", handler=show_config
    ),
    ("config", "path"): Command(
        "Print the configuration path.", "foundation/config", handler=config_path
    ),
    ("apply",): Command(
        "Make services, commands and launcher apps match the configuration.",
        "services/apply",
        (("--dry-run", {"action": "store_true", "help": "preview changes"}),),
        handler=apply,
    ),
    ("remove",): Command(
        "Remove everything apply created.", "services/apply", handler=remove
    ),
    ("proxy",): Command(
        "Manage and inspect proxies.", "services/launchd, sight/status, sight/check"
    ),
    ("proxy", "start"): Command(
        "Start proxies.", "services/launchd", (OPTIONAL_EXIT,), handler=proxy_start
    ),
    ("proxy", "stop"): Command(
        "Stop proxies.", "services/launchd", (OPTIONAL_EXIT,), handler=proxy_stop
    ),
    ("proxy", "restart"): Command(
        "Restart proxies.", "services/launchd", (OPTIONAL_EXIT,), handler=proxy_restart
    ),
    ("proxy", "status"): Command(
        "Show proxy status.",
        "sight/status",
        (OPTIONAL_EXIT,),
        json=True,
        handler=proxy_status,
    ),
    ("proxy", "check"): Command(
        "Check proxy listeners.",
        "sight/check",
        (OPTIONAL_EXIT,),
        json=True,
        handler=proxy_check,
    ),
    ("run",): Command(
        "Start an app's command-line program through its exit.",
        "launchers/run",
        (APP,),
        forward="app",
        handler=run_app,
    ),
    ("open",): Command(
        "Start a desktop app through its exit.",
        "launchers/open",
        (APP,),
        forward="app",
        handler=open_app,
    ),
    ("exec",): Command(
        "Run a command with the proxy environment.",
        "launchers/ready",
        (EXIT_OPTION,),
        forward="command",
        handler=exec_command,
    ),
    ("env",): Command(
        "Print export lines for a shell.",
        "launchers/ready",
        (EXIT_OPTION,),
        handler=show_environment,
    ),
    ("status",): Command(
        "Show exit and app status.", "sight/status", json=True, handler=status
    ),
    ("doctor",): Command(
        "Check the installation and hosts.", "sight/doctor", json=True, handler=doctor
    ),
    ("serve",): Command(
        "Run the service for an exit.",
        "proxy/serve",
        (EXIT,),
        hidden=True,
        handler=serve,
    ),
    ("launch-app",): Command(
        "Launch a generated desktop app through its exit.",
        "launchers/open",
        (APP,),
        hidden=True,
        forward="app",
        handler=launch_app,
    ),
    ("launch-gateway",): Command(
        "Launch a generated Finder gateway through its exit.",
        "launchers/gateway",
        (APP,),
        hidden=True,
        forward="app",
        handler=launch_gateway,
    ),
    ("watch-update",): Command(
        "Watch an app process for an update.",
        "launchers/watcher",
        (
            APP,
            ("pid", {"metavar": "PID", "type": int}),
            ("--gateway", {"action": "store_true", "help": argparse.SUPPRESS}),
            ("--build", {"type": parse_build, "help": argparse.SUPPRESS}),
        ),
        hidden=True,
        handler=watch_update,
    ),
}


class _Parser(argparse.ArgumentParser):
    def __init__(self, *, json_output: bool, **kwargs: Any) -> None:
        super().__init__(**kwargs)
        self.json_output = json_output

    def print_help(self, file=None) -> None:
        super().print_help(sys.stderr if self.json_output and file is None else file)

    def error(self, message: str) -> NoReturn:
        self.print_usage(sys.stderr)
        raise UsageError(
            Problem("usage", f"{self.prog}: error: {message}", f"{self.prog} --help")
        )


def _parser(path: CommandPath, command: Command | None, json_output: bool) -> _Parser:
    prog = " ".join(("lvt", *path))
    parser = _Parser(
        prog=prog,
        description=command.summary
        if command
        else "Run chosen apps through an SSH exit.",
        allow_abbrev=False,
        formatter_class=argparse.RawDescriptionHelpFormatter,
        json_output=json_output,
    )
    children = {
        name[-1]: child.summary
        for name, child in COMMANDS.items()
        if name[:-1] == path and not child.hidden
    }
    if children:
        width = max(map(len, children))
        summaries = [
            f"  {name:<{width}}  {summary}" for name, summary in children.items()
        ]
        parser.epilog = "\n".join(["Commands:", *summaries])
        parser.add_argument(
            "subcommand", choices=children, metavar="{" + ",".join(children) + "}"
        )
    if not path:
        parser.add_argument(
            "--version", action="version", version=f"launchviatunnel {__version__}"
        )
    if command:
        for name, options in command.arguments:
            parser.add_argument(name, **options)
        if command.json:
            parser.add_argument("--json", action="store_true", help="report as JSON")
        if command.forward == "app":
            parser.usage = "%(prog)s [-h] APP [ARGS...]"
        elif command.forward == "command":
            parser.usage = "%(prog)s [-h] [--exit EXIT] -- COMMAND [ARGS...]"
    return parser


def _split_app(arguments: list[str]) -> tuple[list[str], list[str]]:
    # Let the parser handle options before APP. Everything after APP is opaque.
    if arguments[:1] == ["--"]:
        return arguments[:2], arguments[2:]
    if arguments and not arguments[0].startswith("-"):
        return arguments[:1], arguments[1:]
    return arguments, []


def _parse(
    parser: _Parser, command: Command | None, arguments: list[str]
) -> argparse.Namespace:
    if command and command.forward == "app":
        options, forwarded = _split_app(arguments)
        parsed = parser.parse_args(options)
        parsed.args = forwarded
        return parsed

    if command and command.forward == "command":
        delimiter = arguments.index("--") if "--" in arguments else len(arguments)
        parsed = parser.parse_args(arguments[:delimiter])
        forwarded = arguments[delimiter + 1 :]
        if not forwarded:
            parser.error("expected -- COMMAND [ARGS...]")
        parsed.command, *parsed.args = forwarded
        return parsed

    return parser.parse_args(arguments)


def main(argv: Sequence[str] | None = None) -> int:
    arguments = list(sys.argv[1:] if argv is None else argv)
    path: CommandPath = ()
    while arguments and (*path, arguments[0]) in COMMANDS:
        path = (*path, arguments.pop(0))
    command = COMMANDS.get(path)
    json_output = False
    if command and command.json:
        delimiter = arguments.index("--") if "--" in arguments else len(arguments)
        json_output = "--json" in arguments[:delimiter]

    name = " ".join(path)
    try:
        paths = resolve_paths()
        parser = _parser(path, command, json_output)
        parsed = _parse(parser, command, arguments)
        if hasattr(parsed, "subcommand"):
            parser.error("expected the subcommand before its arguments")
        if command is None or command.handler is None:
            raise ActionError(
                Problem(
                    "not-implemented",
                    f"{name}: not implemented",
                    "Use a release that implements this command.",
                )
            )
        report = command.handler(parsed, paths)
    except CommandError as error:
        report = Report(exit_code=error.exit_code, problems=error.problems)
    except SystemExit as error:
        if error.code is None:
            report = Report()
        elif isinstance(error.code, int):
            report = Report(exit_code=error.code)
        else:
            report = Report(exit_code=1, message=str(error))

    return emit(name, report, json_output=json_output)
