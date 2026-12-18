# SPDX-License-Identifier: GPL-3.0-or-later

"""Resolve application bundles and inspect their running processes."""

import os
import subprocess
import sys
from collections.abc import Iterable, Sequence
from dataclasses import dataclass
from pathlib import Path

from ..errors import ActionError, Problem
from ..names import in_test_mode
from ..paths import Paths
from ..run import run_program, system_program
from ..service.marks import has_identifier_mark, is_marked_command, read_plist

_PS_TIMEOUT = 10


@dataclass(frozen=True)
class Bundle:
    path: Path
    executable: Path
    info: dict[str, object]


def require_macos() -> None:
    if sys.platform != "darwin" and not in_test_mode():
        raise ActionError(
            Problem("macos-required", "Launching desktop apps requires macOS.", "")
        )


def resolve_bundle(paths: Paths, app: str, candidates: Sequence[str]) -> Bundle:
    """Validate the first candidate with an Info.plist."""
    return _first_bundle(paths, app, candidates)[0]


def _first_bundle(
    paths: Paths, app: str, candidates: Sequence[str]
) -> tuple[Bundle, Sequence[str]]:
    for index, candidate in enumerate(candidates):
        bundle = Path(candidate)
        info_path = bundle / "Contents" / "Info.plist"
        paths.require_launcher_target(bundle)
        paths.require_launcher_target(info_path)
        try:
            exists = info_path.is_file()
        except OSError as error:
            raise _invalid_bundle(info_path, str(error)) from None
        if exists:
            return _read_bundle(paths, bundle, app), candidates[index + 1 :]
    tried = ", ".join(repr(candidate) for candidate in candidates)
    raise ActionError(
        Problem(
            "bundle-not-found",
            f"No application bundle found for app {app!r}. Tried {tried}.",
            "Set bundle to an installed application.",
        )
    )


def resolve_bundle_and_copies(
    paths: Paths, app: str, candidates: Sequence[str]
) -> tuple[Bundle, tuple[Path, ...]]:
    """Return the launch target and real executable paths of all installed copies."""
    first, remaining = _first_bundle(paths, app, candidates)
    executables = [resolve_executable(first.executable)]
    for candidate in remaining:
        try:
            other = resolve_bundle(paths, app, (candidate,))
            executables.append(resolve_executable(other.executable))
        except ActionError:
            # Missing or damaged alternatives do not disqualify the launch target.
            continue
    return first, tuple(executables)


def _invalid_bundle(path: Path, detail: str) -> ActionError:
    return ActionError(
        Problem(
            "invalid-bundle", f"{str(path)!r}: {detail}", "Check the bundle setting."
        )
    )


def _read_bundle(paths: Paths, path: Path, app: str) -> Bundle:
    try:
        path = path.resolve(strict=True)
    except (OSError, RuntimeError) as error:
        raise _invalid_bundle(path, f"could not resolve the bundle: {error}.") from None
    info_path = path / "Contents" / "Info.plist"
    paths.require_launcher_target(info_path)
    info = read_plist(info_path)
    if info is None:
        raise _invalid_bundle(info_path, "could not read a property list dictionary.")
    name = info.get("CFBundleExecutable")
    if (
        not isinstance(name, str)
        or name in ("", ".", "..")
        or any(character in name for character in "/\0\n\r")
    ):
        raise _invalid_bundle(
            info_path, "CFBundleExecutable must be a plain file name."
        )
    executable = path / "Contents" / "MacOS" / name
    paths.require_launcher_target(executable)
    try:
        available = executable.is_file() and os.access(executable, os.X_OK)
    except OSError as error:
        raise _invalid_bundle(executable, str(error)) from None
    if not available:
        raise _invalid_bundle(
            executable, "the application executable could not be opened."
        )
    if has_identifier_mark(info.get("CFBundleIdentifier")) or is_marked_command(
        executable
    ):
        raise _invalid_bundle(path, f"app {app!r} points to a generated launcher.")
    return Bundle(path, executable, info)


def chromium_proxy_switch(http_port: int) -> str:
    return f"--proxy-server=http://127.0.0.1:{http_port}"


def resolve_executable(executable: Path) -> Path:
    """Resolve an installed bundle's executable."""
    try:
        return executable.resolve(strict=True)
    except (OSError, RuntimeError) as error:
        raise _invalid_bundle(
            executable, f"could not resolve the executable: {error}."
        ) from None


def running_pids(executable: Path) -> tuple[int, ...]:
    """Find processes whose executable resolves to the given path."""
    return running_pids_for((resolve_executable(executable),))


def running_pids_for(resolved_executables: Iterable[Path]) -> tuple[int, ...]:
    """Check real executable paths in one process scan, even after their files disappear."""
    targets = set(resolved_executables)
    if not targets:
        return ()

    output = _ps("-axww", "-o", "pid=,comm=")
    matches = []
    for line in output.split("\n"):
        fields = line.split(maxsplit=1)
        if len(fields) != 2 or not fields[0].isascii() or not fields[0].isdecimal():
            continue
        pid, path = int(fields[0]), Path(fields[1])
        if pid <= 0 or not path.is_absolute():
            continue
        try:
            if path.resolve() in targets:
                matches.append(pid)
        except (OSError, RuntimeError, ValueError):
            continue
    return tuple(matches)


def process_uses_proxy(pid: int, http_port: int) -> bool:
    """Check the Chromium switch in the specified process's command line."""
    return (
        chromium_proxy_switch(http_port)
        in _ps("-ww", "-o", "args=", "-p", str(pid), allow_missing=True).split()
    )


def _ps(*args: str, allow_missing: bool = False) -> str:
    try:
        result = run_program(
            [system_program("ps"), *args], timeout=_PS_TIMEOUT, capture_output=True
        )
    except (OSError, subprocess.TimeoutExpired) as error:
        detail = str(error)
    else:
        if result.returncode == 0:
            return os.fsdecode(result.stdout)
        if (
            allow_missing
            and result.returncode == 1
            and not (result.stdout or result.stderr)
        ):
            return ""
        detail = os.fsdecode(result.stderr).strip() or f"exit code {result.returncode}"
    raise ActionError(
        Problem("ps-failed", f"Could not inspect application processes: {detail}.", "")
    )
