# SPDX-License-Identifier: GPL-3.0-or-later

"""Render and compare per-exit LaunchAgent property lists."""

import os
import plistlib
from dataclasses import dataclass
from pathlib import Path
from tempfile import gettempdir
from typing import Literal

from .. import __version__
from ..config import ExitConfig
from ..names import exit_label, in_test_mode
from ..paths import Paths
from .marks import read_marked_launch_agent


@dataclass(frozen=True)
class DefinitionComparison:
    status: Literal["equal", "different", "not-ours"]
    changed_keys: tuple[str, ...] = ()


def render_definition(
    paths: Paths,
    exit_name: str,
    config: ExitConfig,
    *,
    lvt: Path | str,
    check_executable: Path | str | None = None,
    version: str | None = None,
) -> bytes:
    """Render an XML plist using the executable paths resolved by apply."""
    if not Path(lvt).is_absolute():
        raise ValueError("lvt must have an absolute path")
    environment = {
        "LAUNCHVIATUNNEL_APPLIED_VERSION": __version__ if version is None else version,
        "LAUNCHVIATUNNEL_APPLIED_DIGEST": config.digest,
    }
    if config.check is not None:
        if check_executable is None or not Path(check_executable).is_absolute():
            raise ValueError(
                f"{exit_name}: check executable must have an absolute path"
            )
        environment["LAUNCHVIATUNNEL_CHECK_EXECUTABLE"] = str(check_executable)
    if in_test_mode():
        test_base = os.environ.get("LAUNCHVIATUNNEL_TEST_BASE") or gettempdir()
        environment.update(
            LAUNCHVIATUNNEL_TEST="1",
            LAUNCHVIATUNNEL_TEST_BASE=str(Path(test_base).absolute()),
            HOME=str(paths.home),
            PATH=os.environ.get("PATH", ""),
        )
        environment.update(
            (name, value)
            for name, value in os.environ.items()
            if name.startswith("LAUNCHVIATUNNEL_LIMIT_")
        )
    return plistlib.dumps(
        {
            "Label": exit_label(exit_name),
            "ProgramArguments": [str(lvt), "serve", exit_name],
            "EnvironmentVariables": environment,
            "RunAtLoad": True,
            "KeepAlive": True,
            "ThrottleInterval": 15,
            "StandardOutPath": "/dev/null",
            "StandardErrorPath": str(paths.exit_log(exit_name)),
        },
        fmt=plistlib.FMT_XML,
        sort_keys=True,
    )


def compare_definition(path: Path, expected: bytes) -> DefinitionComparison:
    """Compare a marked installed plist with rendered bytes by top-level key."""
    installed = read_marked_launch_agent(path)
    if installed is None:
        return DefinitionComparison("not-ours")
    desired = plistlib.loads(expected)
    changed_keys = installed.keys() ^ desired.keys()
    changed_keys.update(
        key
        for key in installed.keys() & desired.keys()
        if type(installed[key]) is not type(desired[key])
        or installed[key] != desired[key]
    )
    if changed_keys:
        return DefinitionComparison("different", tuple(sorted(changed_keys)))
    return DefinitionComparison("equal")
