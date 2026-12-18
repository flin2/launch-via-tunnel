# SPDX-License-Identifier: GPL-3.0-or-later

"""Plan and apply changes to generated services."""

import filecmp
import os
import signal
import stat
import sys
from argparse import Namespace
from contextlib import ExitStack
from dataclasses import dataclass, replace
from pathlib import Path
from tempfile import NamedTemporaryFile
from typing import Literal

from ..config import ExitConfig, load_config
from ..errors import ActionError, Problem
from ..launch.stubs import StubChange, desired_stubs, plan_stubs
from ..names import identifier_prefix
from ..output import Report
from ..paths import DIRECTORY_MODE, FILE_MODE, Paths
from ..proxy.select import resolve_check_executable
from ..proxy.state import read_state
from ..proxy.tunnel import TunnelSetupError
from .definition import compare_definition, render_definition
from .launchd import is_loaded, load, require_launchd, unload
from .marks import is_marked_launch_agent

_Action = Literal["create", "replace", "delete", "load", "restart", "unchanged"]
_UNSAFE_LVT_CHARACTERS = {'"', "$", "`", "\\", "\r", "\n"}


@dataclass(frozen=True)
class _ServiceChange:
    action: _Action
    path: Path
    definition: bytes | None = None
    loaded: bool = False

    def perform(self) -> None:
        if self.action == "unchanged":
            return
        label = self.path.stem
        if self.definition is not None:
            self.install_definition(self.definition)
            return
        if self.loaded or self.action == "delete":
            unload(label)
        if self.action == "delete":
            self.path.unlink()
            return
        load(label, self.path)

    def install_definition(self, definition: bytes) -> None:
        label = self.path.stem
        self.path.parent.mkdir(parents=True, exist_ok=True)
        with ExitStack() as redeliver, ExitStack() as cleanup:
            stopping = False
            interruptible = False

            def stop(signum, _frame):
                nonlocal stopping
                if not stopping:
                    stopping = True
                    redeliver.callback(signal.raise_signal, signum)
                    if interruptible:
                        raise KeyboardInterrupt

            for sig in (signal.SIGTERM, signal.SIGHUP):
                if signal.getsignal(sig) == signal.SIG_DFL:
                    cleanup.callback(signal.signal, sig, signal.signal(sig, stop))

            with NamedTemporaryFile(
                dir=self.path.parent, prefix=".lvt-", delete=False
            ) as stream:
                staged = Path(stream.name)
                cleanup.callback(staged.unlink, missing_ok=True)
                os.fchmod(stream.fileno(), FILE_MODE)
                stream.write(definition)
            previous = None
            if self.action == "replace":
                # Preserve the old inode for retry if a racing job cannot be replaced.
                previous = staged.with_name(staged.name + ".previous")
                previous.hardlink_to(self.path)
                cleanup.callback(previous.unlink, missing_ok=True)
            try:
                # A signal can interrupt launchctl once both cleanup paths are registered.
                interruptible = True
                if stopping:
                    raise KeyboardInterrupt
                if previous is not None or self.loaded:
                    unload(label)
                staged.replace(self.path)
                load(label, self.path, replace_loaded=previous is not None)
            except (ActionError, KeyboardInterrupt):
                if previous is not None:
                    previous.replace(self.path)
                raise
            finally:
                interruptible = False


def _usable_executable(invoked: str | Path) -> Path | None:
    try:
        executable = Path(invoked).resolve(strict=True)
        if (
            executable.is_absolute()
            and executable.is_file()
            and os.access(executable, os.X_OK)
            and _UNSAFE_LVT_CHARACTERS.isdisjoint(str(executable))
        ):
            return executable
    except (OSError, RuntimeError, ValueError):
        pass
    return None


def running_executable() -> Path:
    """Return the executable path used in generated definitions and launchers."""
    invoked = sys.argv[0]
    if executable := _usable_executable(invoked):
        return executable
    raise ActionError(
        Problem(
            "unusable-lvt-path",
            f"Cannot use the running lvt executable at {invoked!r}.",
            "Run an installed lvt at an executable path without shell metacharacters or line breaks.",
        )
    )


def report_executables() -> tuple[Path, Path | None]:
    """Accept either installed command for read-only launcher comparisons."""
    names = ("lvt", "launchviatunnel")
    if Path(sys.argv[0]) == Path(__file__).parents[1] / "__main__.py":
        # With -m, look beside the environment's Python before resolving its symlink.
        directory = Path(sys.executable).parent.resolve()
        current = None
    else:
        current = running_executable()
        if current.name not in names:
            return current, None
        directory = current.parent
    for name in names:
        candidate = directory / name
        if candidate == current or _usable_executable(candidate) != candidate:
            continue
        if current is None:
            current = candidate
            continue
        try:
            if filecmp.cmp(current, candidate, shallow=False):
                return current, candidate
        except OSError:
            pass
    return current or running_executable(), None


def _unmarked(path: Path) -> ActionError:
    return ActionError(
        Problem(
            "unmarked-launch-agent",
            f"Refusing to replace an unrelated LaunchAgent at {path}.",
            "Check the file at that path before running lvt apply.",
        )
    )


def _prepare_service(
    paths: Paths, name: str, exit_config: ExitConfig, lvt: Path
) -> _ServiceChange:
    try:
        check = resolve_check_executable(exit_config, use_applied=False)
    except TunnelSetupError as error:
        problem = error.problems[0]
        raise ActionError(
            replace(problem, message=f"{name}: {problem.message}")
        ) from error

    path = paths.launch_agent(name)
    definition = render_definition(
        paths, name, exit_config, lvt=lvt, check_executable=check
    )
    try:
        mode = path.lstat().st_mode
    except FileNotFoundError:
        return _ServiceChange("create", path, definition)
    if not stat.S_ISREG(mode):
        raise _unmarked(path)
    comparison = compare_definition(path, definition)
    if comparison.status == "not-ours":
        raise _unmarked(path)
    if comparison.status == "different":
        return _ServiceChange("replace", path, definition)
    return _ServiceChange("unchanged", path)


def _plan_loading(paths: Paths, name: str, change: _ServiceChange) -> _ServiceChange:
    loaded = is_loaded(change.path.stem)
    if change.action in ("create", "replace"):
        return replace(change, loaded=loaded)
    if not loaded:
        return replace(change, action="load")
    state = read_state(paths, name)
    if state is not None and state["phase"] == "stale":
        return replace(change, action="restart", loaded=True)
    return change


def obsolete_services(paths: Paths, kept: set[Path]) -> list[_ServiceChange]:
    """Find marked service definitions that apply would remove."""
    try:
        entries = sorted(paths.launch_agents_dir.iterdir())
    except FileNotFoundError:
        return []
    return [
        _ServiceChange("delete", path)
        for path in entries
        if path not in kept
        and path.name.startswith(identifier_prefix())
        and path.suffix == ".plist"
        and not path.is_symlink()
        and is_marked_launch_agent(path)
    ]


def _file_problem(error: OSError) -> Problem:
    return Problem(
        "service-file-failed",
        f"Cannot manage service files ({error}).",
        "Check the service paths and their permissions.",
    )


def _run_changes(
    paths: Paths,
    services: list[_ServiceChange],
    stubs: list[StubChange],
    *,
    dry_run: bool = False,
) -> Report:
    messages = []
    problems = ()
    try:
        if not dry_run and any(
            change.action not in ("delete", "unchanged") for change in services
        ):
            for directory in (paths.state_dir, paths.log_dir):
                directory.mkdir(parents=True, exist_ok=True, mode=DIRECTORY_MODE)
                if stat.S_IMODE(directory.stat().st_mode) != DIRECTORY_MODE:
                    directory.chmod(DIRECTORY_MODE)
        for change in (*services, *stubs):
            if not dry_run:
                warning = change.perform()
                if warning:
                    messages.append(
                        f"Warning: Could not update icon for {change.path}. {warning}"
                    )
            messages.append(f"{change.action} {change.path}")
    except ActionError as error:
        problems = error.problems
    except OSError as error:
        problems = (_file_problem(error),)
    return Report(
        exit_code=int(bool(problems)), message="\n".join(messages), problems=problems
    )


def apply(args: Namespace, paths: Paths) -> Report:
    require_launchd()
    config = load_config(paths.config)
    lvt = running_executable()
    try:
        prepared = {
            name: _prepare_service(paths, name, exit_config, lvt)
            for name, exit_config in config.exits.items()
        }
        obsolete = obsolete_services(paths, {item.path for item in prepared.values()})
        stubs = plan_stubs(paths, desired_stubs(paths, config, lvt=lvt))
        changes = [
            _plan_loading(paths, name, change) for name, change in prepared.items()
        ]
    except OSError as error:
        raise ActionError(_file_problem(error)) from error
    return _run_changes(paths, obsolete + changes, stubs, dry_run=args.dry_run)


def remove(_args: Namespace, paths: Paths) -> Report:
    require_launchd()
    try:
        changes = obsolete_services(paths, set())
    except OSError as error:
        raise ActionError(_file_problem(error)) from error
    return _run_changes(paths, changes, plan_stubs(paths, []))
