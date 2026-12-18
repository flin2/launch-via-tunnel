# SPDX-License-Identifier: GPL-3.0-or-later

"""Check the installation and test each configured host without starting a service."""

import os
import re
import socket
import subprocess
from argparse import Namespace
from dataclasses import dataclass, field
from pathlib import Path
from typing import Literal, TypedDict

from .. import __version__
from ..config import Config, ConfigError, ExitConfig, load_config
from ..errors import ActionError, Problem
from ..launch.icon import ICON_SOURCE_KEY
from ..launch.stubs import LauncherStub, desired_stubs, obsolete_stubs
from ..limits import seconds
from ..names import is_name
from ..output import Report
from ..paths import Paths
from ..proxy.select import resolve_check_executable
from ..proxy.state import State, read_state
from ..proxy.tunnel import TunnelSetupError
from ..run import SSH_OPTIONS, run_program, system_program
from ..service.apply import obsolete_services, report_executables
from ..service.marks import (
    is_marked_bundle,
    is_marked_command,
    read_marked_launch_agent,
    read_plist,
)

_LOOPBACK = "127.0.0.1"
_PORT_TIMEOUT = 0.2
# The login probe must not start configured forwards or update known hosts.
_LOGIN_PROBE_OPTIONS = (
    "-o",
    "ClearAllForwardings=yes",
    "-o",
    "PermitLocalCommand=no",
    "-o",
    "StrictHostKeyChecking=yes",
    "-o",
    "UpdateHostKeys=no",
)
_LAUNCHER_EXEC = re.compile(
    rb'exec "([^"\r\n]+)" (?:launch-app|launch-gateway|open|run) '
)


class _Step(TypedDict):
    result: Literal["ok", "fail", "skipped", "not configured"]
    detail: str | None


class _Resolve(_Step):
    hostname: str | None
    user: str | None
    port: int | None
    proxyjump: str | None


class _Host(TypedDict):
    exit: str
    host: str
    resolve: _Resolve
    check: _Step
    login: _Step


@dataclass
class _InstallationCheck:
    subject: str
    details: list[str] = field(default_factory=list)
    problems: list[Problem] = field(default_factory=list)

    def fail(self, code: str, detail: str, fix: str) -> None:
        self.details.append(detail)
        self.problems.append(Problem(code, detail, fix))

    def row(self) -> dict[str, str | None]:
        return {
            "subject": self.subject,
            "result": "fail" if self.problems else "ok",
            "detail": "\n".join(self.details) or None,
        }


def _probe(command: list[str], limit: str) -> tuple[str, _Step]:
    timeout = seconds(limit)
    try:
        probe = run_program(command, timeout=timeout, capture_output=True)
    except subprocess.TimeoutExpired as error:
        reason = f"Exceeded the {timeout:g}-second limit."
        stdout, stderr = error.stdout, error.stderr
    except (OSError, ValueError) as error:
        return "", _Step(result="fail", detail=str(error))
    else:
        stdout, stderr = probe.stdout, probe.stderr
        if probe.returncode == 0:
            return stdout.decode("utf-8", errors="replace"), _Step(
                result="ok", detail=None
            )
        reason = f"Exit code {probe.returncode}."
    detail = [reason]
    detail.extend(
        output.decode("utf-8", errors="replace").strip()
        for output in (stdout, stderr)
        if output and output.strip()
    )
    return "", _Step(result="fail", detail="\n".join(detail))


def _resolve_host(ssh: str | None, host: str) -> _Resolve:
    if ssh is None:
        output, step = "", _Step(result="skipped", detail="OpenSSH is unavailable.")
    else:
        output, step = _probe([ssh, "-G", "--", host], "login")
    values: dict[str, str] = {}
    for line in output.splitlines():
        key, _, value = line.partition(" ")
        if value:
            values.setdefault(key, value)
    port = values.get("port", "")
    return _Resolve(
        **step,
        hostname=values.get("hostname"),
        user=values.get("user"),
        port=int(port) if port.isascii() and port.isdecimal() else None,
        proxyjump=values.get("proxyjump"),
    )


def _host(
    name: str,
    host: str,
    exit_config: ExitConfig,
    ssh: str | None,
    executable: str | None,
    check_error: str | None,
    problems: list[Problem],
) -> _Host:
    resolve = _resolve_host(ssh, host)
    check = login = _Step(result="skipped", detail="SSH resolution did not pass.")
    if resolve["result"] == "fail":
        problems.append(
            Problem(
                "host-unresolved",
                f"{name}/{host}: SSH resolution failed. {resolve['detail']}",
                "Check the host alias and its options in your SSH configuration.",
            )
        )
    if resolve["result"] != "ok" or ssh is None:
        return _Host(exit=name, host=host, resolve=resolve, check=check, login=login)

    if exit_config.check is None:
        check = _Step(result="not configured", detail=None)
    elif executable is None:
        check = _Step(result="fail", detail=check_error)
    else:
        args = [arg.replace("{host}", host) for arg in exit_config.check[1:]]
        _, check = _probe([executable, *args], "check")
    if check["result"] == "fail":
        problems.append(
            Problem(
                "check-failed",
                f"{name}/{host}: The configured check failed. {check['detail']}",
                "Check the configured command and the host's availability.",
            )
        )
        login = _Step(result="skipped", detail="The configured check failed.")
    else:
        _, login = _probe(
            [ssh, *SSH_OPTIONS, *_LOGIN_PROBE_OPTIONS, "--", host, "true"], "login"
        )
        if login["result"] == "fail":
            problems.append(
                Problem(
                    "login-failed",
                    f"{name}/{host}: The noninteractive SSH login failed. {login['detail']}",
                    "Verify the host key and SSH identity, and keep the key's passphrase in the macOS Keychain.",
                )
            )
    return _Host(exit=name, host=host, resolve=resolve, check=check, login=login)


def _answers(port: int) -> bool:
    if type(port) is not int or not 1024 <= port <= 65535:
        return False
    try:
        with socket.create_connection((_LOOPBACK, port), timeout=_PORT_TIMEOUT):
            return True
    except OSError:
        return False


def _obsolete_service_ports(
    paths: Paths, config: Config, check: _InstallationCheck
) -> set[int]:
    """Report removed exits and identify listeners they still own after a rename."""
    ports: set[int] = set()
    try:
        obsolete = obsolete_services(
            paths, {paths.launch_agent(name) for name in config.exits}
        )
    except OSError as error:
        check.fail(
            "path-missing",
            f"Could not inspect service definitions ({error}).",
            "Check the service directory and its permissions.",
        )
        return ports
    for change in obsolete:
        check.fail(
            "not-applied",
            f"{change.path}: This service is no longer configured.",
            "lvt apply",
        )
        name = change.path.stem.rpartition(".")[2]
        if (
            not config.exits
            or not is_name(name)
            or change.path != paths.launch_agent(name)
        ):
            continue
        record = paths.state_file(name)
        if record.is_symlink() or not record.is_file():
            continue
        state = read_state(paths, name)
        if state is not None:
            if type(state["http_port"]) is int:
                ports.add(state["http_port"])
            if state["phase"] == "up" and type(state["socks_port"]) is int:
                ports.add(state["socks_port"])
    return ports


def _ports(
    check: _InstallationCheck,
    name: str,
    config: ExitConfig,
    state: State | None,
    obsolete_ports: set[int],
) -> None:
    fix = "Free the port or configure a different port and run lvt apply."
    if state is None:
        for listener, port in (
            ("SOCKS", config.socks_port),
            ("HTTP", config.http_port),
        ):
            if port not in obsolete_ports and _answers(port):
                check.fail(
                    "port-in-use",
                    f"{name}: {listener} port {_LOOPBACK}:{port} is in use.",
                    fix,
                )
    elif state["phase"] == "waiting":
        port = state["socks_port"]
        reason = f"SOCKS port {_LOOPBACK}:{port} is in use"
        for entry in state["skipped"]:
            if entry["host"] is None and entry["reason"] == reason:
                detail = f"{name} at {entry['at']}: {reason}."
                if _answers(port):
                    check.fail("port-in-use", detail, fix)
                else:
                    check.details.append(
                        f"{detail} The port is now free. The service will retry."
                    )
                break


def _recorded_path(
    check: _InstallationCheck, source: Path, path: object, *, fix: str = "lvt apply"
) -> bool:
    if not isinstance(path, str):
        return False
    recorded = Path(path)
    try:
        exists = recorded.is_absolute() and recorded.is_file()
    except (OSError, ValueError):
        exists = False
    if not exists:
        check.fail(
            "path-missing",
            f"{source}: Recorded path {path!r} is missing.",
            fix,
        )
    return exists


def _definition_and_service(
    checks: dict[str, _InstallationCheck],
    definition: Path,
    name: str,
    config: ExitConfig,
    state: State | None,
    executable: str | None,
) -> None:
    services = checks["services"]
    paths = checks["paths"]
    installed = read_marked_launch_agent(definition)
    changed = False
    if installed is None:
        services.details.append(f"{name}: No installed service definition.")
    else:
        args = installed.get("ProgramArguments")
        if isinstance(args, list) and args:
            _recorded_path(paths, definition, args[0])
        env = installed.get("EnvironmentVariables")
        env = env if isinstance(env, dict) else {}
        changed = env.get("LAUNCHVIATUNNEL_APPLIED_DIGEST") != config.digest
        recorded = env.get("LAUNCHVIATUNNEL_CHECK_EXECUTABLE")
        exists = _recorded_path(paths, definition, recorded)
        if (
            isinstance(recorded, str)
            and config.check is not None
            and executable != recorded
            and (exists or executable is not None)
        ):
            detail = (
                f"now resolves to {executable!r}"
                if executable is not None
                else "no longer resolves on PATH"
            )
            paths.fail(
                "check-executable-changed",
                f"{name}: The check executable {detail}. The recorded path is {recorded!r}.",
                "lvt apply",
            )
    if state is not None:
        changed |= state["applied_digest"] != config.digest
        if state["version"] != __version__:
            services.fail(
                "service-outdated",
                f"{name}: Running version {state['version']} differs from installed version {__version__}.",
                "lvt apply",
            )
        if state["phase"] == "stale":
            services.fail(
                "service-stale", f"{name}: The running service is stale.", "lvt apply"
            )
    if changed:
        services.fail(
            "not-applied",
            f"{name}: The configuration differs from the applied settings.",
            "lvt apply",
        )


def _launcher_script(paths: Paths, stub: LauncherStub) -> Path | None:
    if not stub.bundle:
        return stub.path if is_marked_command(stub.path) else None
    info = stub.path / "Contents/Info.plist"
    paths.require_launcher_target(info)
    if not is_marked_bundle(stub.path):
        return None
    script = info.with_name("MacOS") / "launcher"
    paths.require_launcher_target(script)
    return script


def _launcher(
    paths: Paths,
    stub: LauncherStub,
    alias: Path | None,
    launcher_check: _InstallationCheck,
    path_check: _InstallationCheck,
) -> None:
    comparison = stub.compare(alias=alias)
    if comparison == "equal" and not stub.icon_warning:
        return
    if comparison == "missing":
        launcher_check.fail(
            "launcher-outdated", f"{stub.path}: The launcher is missing.", "lvt apply"
        )
        return
    if comparison == "unmarked":
        launcher_check.fail(
            "launcher-outdated",
            f"{stub.path}: The path is occupied by an unrelated item.",
            "Check the item at that path before running lvt apply.",
        )
        return
    if comparison == "different":
        launcher_check.fail(
            "launcher-outdated", f"{stub.path}: The launcher is outdated.", "lvt apply"
        )
    script = _launcher_script(paths, stub)
    if script is not None and script.is_file():
        with script.open("rb") as stream:
            stream.readline(4096)
            stream.readline(4096)
            if match := _LAUNCHER_EXEC.match(stream.readline(4096)):
                _recorded_path(path_check, script, os.fsdecode(match[1]))
    if not stub.bundle:
        return
    info = read_plist(stub.path / "Contents/Info.plist") or {}
    recorded = info.get(ICON_SOURCE_KEY)
    fix = (
        'Restore the source application\'s .icns icon or set icon = "plain", then run lvt apply.'
        if stub.icon_warning
        else "lvt apply"
    )
    if isinstance(recorded, dict):
        _recorded_path(path_check, stub.path, recorded.get("path"), fix=fix)
    desired = stub.icon.properties[ICON_SOURCE_KEY] if stub.icon else None
    if stub.icon_warning or recorded != desired:
        detail = stub.icon_warning or "The recorded icon source or badge differs."
        if stub.icon is not None:
            fix = 'Run lvt apply and, if drawing the badge fails, set icon = "plain" and apply again.'
        launcher_check.fail("icon-stale", f"{stub.path}: {detail}", fix)


def _launchers(
    paths: Paths, config: Config, checks: dict[str, _InstallationCheck]
) -> None:
    check = checks["launchers"]
    stubs: list[LauncherStub] = []
    alias = None
    try:
        if any(
            app.launcher_app or app.launcher_command for app in config.apps.values()
        ):
            lvt, alias = report_executables()
            stubs = desired_stubs(paths, config, lvt=lvt)
        for change in obsolete_stubs(paths, stubs):
            check.fail(
                "not-applied",
                f"{change.path}: This launcher is no longer configured.",
                "lvt apply",
            )
    except (ActionError, OSError) as error:
        check.fail(
            "launcher-outdated",
            str(error),
            "Check the launcher paths and run lvt apply.",
        )
        return
    for stub in stubs:
        try:
            _launcher(paths, stub, alias, check, checks["paths"])
        except OSError as error:
            check.fail(
                "launcher-outdated",
                f"{stub.path}: Could not inspect the launcher ({error}).",
                "Check the launcher path and its permissions.",
            )


def _report(
    checks: list[_InstallationCheck],
    hosts: list[_Host],
    host_problems: list[Problem],
    *,
    config_error: bool = False,
) -> Report:
    installation = [check.row() for check in checks]
    problems = tuple(problem for check in checks for problem in check.problems) + tuple(
        host_problems
    )
    lines = ["Installation"]
    for row in installation:
        lines.append(f"  {row['subject']}: {row['result']}")
        if row["detail"]:
            lines.extend(f"    {line}" for line in row["detail"].splitlines())
    for host in hosts:
        lines.extend(("", f"Exit {host['exit']}, host {host['host']}"))
        for label, step in (
            ("resolve", host["resolve"]),
            ("check", host["check"]),
            ("login", host["login"]),
        ):
            lines.append(f"  {label}: {step['result']}")
            if step["detail"]:
                lines.extend(f"    {line}" for line in step["detail"].splitlines())
            if label == "resolve" and step["result"] == "ok":
                resolve = host["resolve"]
                for name in ("hostname", "user", "port", "proxyjump"):
                    lines.append(f"    {name}: {resolve[name] or 'unknown'}")
    return Report(
        exit_code=2 if config_error else int(bool(problems)),
        data={"installation": installation, "hosts": hosts},
        problems=problems,
        stdout="\n".join(lines) + "\n",
    )


def doctor(_args: Namespace, paths: Paths) -> Report:
    checks = {
        subject: _InstallationCheck(subject)
        for subject in (
            "configuration",
            "ssh",
            "paths",
            "ports",
            "services",
            "launchers",
            "bin-on-path",
        )
    }
    try:
        config = load_config(paths.config)
    except ConfigError as error:
        invalid = checks["configuration"]
        for problem in error.problems:
            invalid.fail(
                problem.code,
                problem.message,
                "Edit the configuration and run lvt config check.",
            )
        return _report([invalid], [], [], config_error=True)

    try:
        ssh = system_program("ssh")
        if not Path(ssh).is_file() or not os.access(ssh, os.X_OK):
            raise FileNotFoundError(ssh)
    except OSError as error:
        checks["ssh"].fail(
            "ssh-missing",
            f"OpenSSH is unavailable ({error}).",
            "Install the system OpenSSH client.",
        )
        ssh = None

    hosts: list[_Host] = []
    host_problems: list[Problem] = []
    obsolete_ports = _obsolete_service_ports(paths, config, checks["services"])
    for name, exit_config in config.exits.items():
        executable = check_error = None
        try:
            executable = resolve_check_executable(exit_config, use_applied=False)
        except TunnelSetupError as error:
            check_error = str(error)
        state = read_state(paths, name)
        _definition_and_service(
            checks, paths.launch_agent(name), name, exit_config, state, executable
        )
        _ports(checks["ports"], name, exit_config, state, obsolete_ports)
        for host in exit_config.hosts:
            hosts.append(
                _host(
                    name, host, exit_config, ssh, executable, check_error, host_problems
                )
            )

    _launchers(paths, config, checks)
    if any(app.launcher_command for app in config.apps.values()) and not _on_path(
        paths.commands_dir
    ):
        checks["bin-on-path"].fail(
            "bin-not-on-path",
            f"{paths.commands_dir} is missing from PATH.",
            'Add export PATH="$HOME/.local/bin:$PATH" to your shell startup file.',
        )
    return _report(list(checks.values()), hosts, host_problems)


def _on_path(directory: Path) -> bool:
    target = os.path.realpath(directory)
    return any(
        os.path.realpath(entry) == target
        for entry in os.environ.get("PATH", "").split(os.pathsep)
    )
