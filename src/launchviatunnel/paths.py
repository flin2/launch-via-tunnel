# SPDX-License-Identifier: GPL-3.0-or-later

import os
import sys
import tempfile
from dataclasses import dataclass
from pathlib import Path
from typing import NoReturn

from .names import (
    exit_label,
    in_test_mode,
    is_launcher_app,
    is_launcher_command,
    require_name,
)

DIRECTORY_MODE = 0o700
FILE_MODE = 0o600


def _refuse(path: Path | str, reason: str) -> NoReturn:
    print(f"Test mode refused {path}: {reason}", file=sys.stderr)
    raise SystemExit(86)


def _resolve(path: Path) -> Path:
    try:
        try:
            return path.resolve(strict=True)
        except FileNotFoundError:
            return path.resolve()
    except (OSError, RuntimeError, ValueError) as error:
        _refuse(path, str(error))


@dataclass(frozen=True)
class Paths:
    home: Path
    config: Path
    state_dir: Path
    log_dir: Path
    launch_agents_dir: Path
    applications_dir: Path
    commands_dir: Path
    _test_home: Path | None

    @property
    def config_dir(self) -> Path:
        return self.config.parent

    def _checked(self, path: Path) -> Path:
        if self._test_home is not None and not _resolve(path).is_relative_to(
            self._test_home
        ):
            _refuse(path, f"path must resolve inside test HOME {self._test_home}")
        return path

    def state_file(self, name: str) -> Path:
        return self._checked(self.state_dir / f"{require_name(name)}.json")

    def exit_log(self, name: str) -> Path:
        return self._checked(self.log_dir / f"{require_name(name)}.log")

    def watch_log(self, name: str) -> Path:
        return self._checked(self.log_dir / f"watch-{require_name(name)}.log")

    def launch_log(self, name: str) -> Path:
        return self._checked(self.log_dir / f"launch.{require_name(name)}.log")

    def watch_lock(self, name: str) -> Path:
        return self._checked(self.state_dir / f"watch-{require_name(name)}.lock")

    def launch_agent(self, name: str) -> Path:
        return self._checked(self.launch_agents_dir / f"{exit_label(name)}.plist")

    def launcher_app(self, name: str) -> Path:
        if not is_launcher_app(name):
            raise ValueError(f"Invalid launcher application name {name!r}")
        return self._checked(self.applications_dir / f"{name}.app")

    def launcher_command(self, name: str) -> Path:
        if not is_launcher_command(name):
            raise ValueError(f"Invalid launcher command name {name!r}")
        return self._checked(self.commands_dir / name)

    def require_launcher_target(self, path: Path) -> None:
        """Refuse a launcher target outside the test home."""
        self._checked(path)


def resolve_paths() -> Paths:
    """Return the package locations without creating them."""
    test_mode = in_test_mode()
    home_value = os.environ.get("HOME")
    if not home_value:
        if test_mode:
            _refuse("HOME", "the variable must name a directory")
        raise SystemExit("HOME must be set")

    home = Path(home_value).absolute()
    test_home = None
    if test_mode:
        base_value = os.environ.get("LAUNCHVIATUNNEL_TEST_BASE")
        if base_value == "":
            _refuse("LAUNCHVIATUNNEL_TEST_BASE", "the variable must name a directory")
        base = _resolve(
            Path(base_value if base_value is not None else tempfile.gettempdir())
        )
        test_home = _resolve(home)
        if test_home == base or not test_home.is_relative_to(base):
            _refuse(home, f"HOME must resolve inside {base}")

    paths = Paths(
        home=home,
        config=home / ".config/launchviatunnel/config.toml",
        state_dir=home / ".local/state/launchviatunnel",
        log_dir=home / "Library/Logs/launchviatunnel",
        launch_agents_dir=home / "Library/LaunchAgents",
        applications_dir=home / "Applications",
        commands_dir=home / ".local/bin",
        _test_home=test_home,
    )
    for path in (
        paths.config_dir,
        paths.config,
        paths.state_dir,
        paths.log_dir,
        paths.launch_agents_dir,
        paths.applications_dir,
        paths.commands_dir,
    ):
        paths._checked(path)
    return paths
