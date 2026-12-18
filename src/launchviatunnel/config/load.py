# SPDX-License-Identifier: GPL-3.0-or-later

import tomllib
from collections.abc import Callable
from dataclasses import fields
from pathlib import Path
from typing import Any
from urllib.parse import urlsplit

from ..errors import Problem, UsageError
from ..names import is_launcher_app, is_launcher_command, is_name
from .model import AppConfig, Config, ExitConfig

DEFAULT_ICON = "plain"


class ConfigError(UsageError):
    def __init__(
        self,
        problems: list[Problem],
        *,
        exits: tuple[str, ...] = (),
        apps: tuple[str, ...] = (),
    ) -> None:
        self.exits = exits
        self.apps = apps
        super().__init__(*problems)


def _problem(path: Path, detail: str) -> Problem:
    return Problem(
        "config-invalid",
        f"{path}: {detail}",
        "Create or edit the configuration file and run lvt config check.",
    )


class _Table:
    def __init__(self, path: Path, name: str, raw: dict[str, Any]) -> None:
        self.path = path
        self.name = name
        self.raw = raw
        self.problems: list[Problem] = []

    def problem(self, key: str, detail: str) -> None:
        self.problems.append(_problem(self.path, f"{self.name}.{key}: {detail}"))

    def unknown_keys(self, known: set[str]) -> None:
        for key in sorted(self.raw.keys() - known):
            self.problem(key, "unknown key.")

    def read(
        self,
        key: str,
        valid: Callable[[Any], bool],
        expected: str,
        *,
        default: Any = None,
        required: bool = False,
    ) -> Any:
        if key not in self.raw:
            if required:
                self.problem(key, "required key is missing.")
            return default
        value = self.raw[key]
        if valid(value):
            return value
        self.problem(key, f"expected {expected}.")
        return None

    def array(
        self, key: str, valid_item: Callable[[str], bool], expected: str
    ) -> tuple[str, ...] | None:
        values = self.read(
            key,
            lambda value: (
                isinstance(value, list)
                and all(isinstance(item, str) and valid_item(item) for item in value)
            ),
            expected,
            default=[],
        )
        return None if values is None else tuple(values)


def _named_tables(root: _Table, key: str) -> dict[str, _Table]:
    raw = root.read(key, lambda value: isinstance(value, dict), "a table", default={})
    tables = {}
    if raw is None:
        return tables
    for name, value in raw.items():
        if not is_name(name):
            root.problem(
                f"{key}.{name}",
                "names must start with a lower-case letter and contain at most 32 lower-case letters, digits or hyphens.",
            )
        if not isinstance(value, dict):
            root.problem(f"{key}.{name}", "expected a table.")
        else:
            tables[name] = _Table(root.path, f"{key}.{name}", value)
    return tables


def _string(value: Any) -> bool:
    return isinstance(value, str) and "\0" not in value


def _host(value: Any) -> bool:
    return _string(value) and bool(value) and not any(char.isspace() for char in value)


def _check(value: Any) -> bool:
    if not isinstance(value, list) or not value or not all(map(_string, value)):
        return False
    executable, *arguments = value
    if not executable or "{" in executable or "}" in executable:
        return False
    if not any("{host}" in arg for arg in arguments):
        return False
    for arg in arguments:
        remainder = arg.replace("{host}", "")
        if "{" in remainder or "}" in remainder:
            return False
    return True


def _port(value: Any) -> bool:
    return type(value) is int and 1024 <= value <= 65535


def _bundle(value: str) -> bool:
    return value.startswith("/") and value.endswith(".app") and _string(value)


def _program(value: str) -> bool:
    return (
        _string(value)
        and bool(value)
        and (value.startswith("/") or ("/" not in value and value not in {".", ".."}))
    )


def _https_url(value: Any) -> bool:
    if not _host(value) or not value.startswith("https://"):
        return False
    try:
        url = urlsplit(value)
        port = url.port
        return bool(url.hostname) and url.username is None and port != 0
    except ValueError:
        return False


def _check_unique(
    table: _Table,
    key: str,
    value: int | str | None,
    used: dict[Any, str],
) -> None:
    if value is None:
        return
    lookup = value.casefold() if isinstance(value, str) else value
    if lookup in used:
        table.problem(key, f"{value!r} is already used by {used[lookup]}.")
    else:
        used[lookup] = f"{table.name}.{key}"


def _read_exit(table: _Table, used_ports: dict[int, str]) -> ExitConfig | None:
    table.unknown_keys({field.name for field in fields(ExitConfig)})
    kind = table.read("kind", lambda value: value == "ssh", '"ssh"', default="ssh")
    hosts = table.read(
        "hosts",
        lambda value: (
            isinstance(value, list) and bool(value) and all(map(_host, value))
        ),
        "a list of one or more non-empty host names without whitespace",
        required=True,
    )
    check = table.read(
        "check",
        _check,
        "a list of strings starting with a fixed executable, with {host} used at least once in the following arguments as the only placeholder",
    )
    socks_port = table.read(
        "socks_port", _port, "an integer from 1024 to 65535", default=17881
    )
    http_port = table.read(
        "http_port", _port, "an integer from 1024 to 65535", default=17880
    )
    _check_unique(table, "socks_port", socks_port, used_ports)
    _check_unique(table, "http_port", http_port, used_ports)
    if table.problems:
        return None
    return ExitConfig(
        kind,
        tuple(hosts),
        tuple(check) if check is not None else None,
        socks_port,
        http_port,
    )


def _read_app(
    table: _Table,
    exit_names: tuple[str, ...],
    launcher_apps: dict[str, str],
    launcher_commands: dict[str, str],
) -> AppConfig | None:
    table.unknown_keys({field.name for field in fields(AppConfig)})
    exit_name = table.read("exit", lambda value: isinstance(value, str), "an exit name")
    if "exit" not in table.raw:
        if len(exit_names) == 1:
            (exit_name,) = exit_names
        else:
            detail = "choose an exit." if exit_names else "define an exit for this app."
            table.problem("exit", detail)
    elif exit_name is not None and exit_name not in exit_names:
        table.problem("exit", f"unknown exit {exit_name!r}.")

    bundle = table.array("bundle", _bundle, "a list of absolute paths ending in .app")
    program = table.array(
        "program", _program, "a list of absolute paths or bare program names"
    )
    program_args = table.array("program_args", _string, "a list of argument strings")
    bundle_flags = table.read(
        "bundle_flags",
        lambda value: value in ("chromium", "none"),
        '"chromium" or "none"',
        default="none",
    )
    reopen_after_update = table.read(
        "reopen_after_update",
        lambda value: isinstance(value, bool),
        "a boolean",
        default=False,
    )
    launcher_app = table.read(
        "launcher_app",
        lambda value: isinstance(value, str) and is_launcher_app(value),
        "a non-empty application name without '/'",
    )
    launcher_mode = table.read(
        "launcher_mode",
        lambda value: value in ("native", "gateway"),
        '"native" or "gateway"',
        default="native",
    )
    launcher_command = table.read(
        "launcher_command",
        lambda value: isinstance(value, str) and is_launcher_command(value),
        "a file name without '/' other than '.', '..', 'lvt' or 'launchviatunnel' (case-insensitive)",
    )
    badge = table.read(
        "badge",
        lambda value: _string(value) and len(value) <= 3,
        "a string of at most three characters",
        default="LVT",
    )
    icon = table.read(
        "icon",
        lambda value: value in ("badged", "plain"),
        '"badged" or "plain"',
        default=DEFAULT_ICON,
    )
    if bundle == () and program == ():
        table.problem(
            "bundle/program", "supply at least one bundle or program candidate."
        )
    if bundle == ():
        if bundle_flags == "chromium":
            table.problem("bundle_flags", 'requires bundle when set to "chromium".')
        for key in ("reopen_after_update", "launcher_app", "badge", "icon"):
            if key in table.raw:
                table.problem(key, "requires bundle.")
    if "launcher_mode" in table.raw and "launcher_app" not in table.raw:
        table.problem("launcher_mode", "requires launcher_app.")
    if program == () and launcher_command is not None:
        table.problem("launcher_command", "requires program.")

    _check_unique(table, "launcher_app", launcher_app, launcher_apps)
    _check_unique(table, "launcher_command", launcher_command, launcher_commands)
    if table.problems:
        return None
    return AppConfig(
        exit_name,
        bundle,
        program,
        program_args,
        bundle_flags,
        reopen_after_update,
        launcher_app,
        launcher_command,
        badge,
        icon,
        launcher_mode=launcher_mode,
    )


def _validate(path: Path, raw: dict[str, Any]) -> Config:
    root = _Table(path, "configuration", raw)
    for key in sorted(raw.keys() - {"exit", "app", "check"}):
        root.problem(key, "unknown table or key.")
    exit_tables = _named_tables(root, "exit")
    app_tables = _named_tables(root, "app")
    exit_names = tuple(name for name in exit_tables if is_name(name))
    app_names = tuple(name for name in app_tables if is_name(name))

    used_ports: dict[int, str] = {}
    exits = {}
    for name, table in exit_tables.items():
        config = _read_exit(table, used_ports)
        if config is not None:
            exits[name] = config
        root.problems.extend(table.problems)

    launcher_apps: dict[str, str] = {}
    launcher_commands: dict[str, str] = {}
    apps = {}
    for name, table in app_tables.items():
        config = _read_app(table, exit_names, launcher_apps, launcher_commands)
        if config is not None:
            apps[name] = config
        root.problems.extend(table.problems)

    check_raw = root.read(
        "check", lambda value: isinstance(value, dict), "a table", default={}
    )
    check_url = None
    if check_raw is not None:
        check = _Table(path, "check", check_raw)
        check.unknown_keys({"url"})
        check_url = check.read(
            "url",
            _https_url,
            "an https:// address without credentials",
            default="https://api.ipify.org",
        )
        root.problems.extend(check.problems)

    if root.problems:
        raise ConfigError(root.problems, exits=exit_names, apps=app_names)
    return Config(exits, apps, check_url)


def _end_location(source: str) -> str:
    line = source.count("\n") + 1
    column = len(source.rsplit("\n", 1)[-1]) + 1
    return f"line {line}, column {column}"


def _syntax_detail(error: tomllib.TOMLDecodeError, source: str) -> str:
    message = str(error)
    # Python 3.11 and 3.12 render the position only in the error message.
    end = " (at end of document)"
    if message.endswith(end):
        return f"{message.removesuffix(end)} (at {_end_location(source)})"
    return message


def load_config(path: Path) -> Config:
    """Read and validate the configuration without resolving or running programs."""
    try:
        source = path.read_bytes().decode("utf-8")
    except OSError as error:
        raise ConfigError([_problem(path, error.strerror or str(error))]) from None
    except UnicodeDecodeError as error:
        location = _end_location(error.object[: error.start].decode("utf-8"))
        raise ConfigError([_problem(path, f"invalid UTF-8 (at {location}).")]) from None

    try:
        raw = tomllib.loads(source)
    except tomllib.TOMLDecodeError as error:
        raise ConfigError([_problem(path, _syntax_detail(error, source))]) from None
    except (ValueError, RecursionError) as error:
        # Some parser limits raise these directly, for example an oversized integer.
        raise ConfigError([_problem(path, f"cannot parse TOML: {error}")]) from None
    return _validate(path, raw)
