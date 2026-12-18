# SPDX-License-Identifier: GPL-3.0-or-later

"""Render, compare and manage generated launcher commands and applications."""

import os
import plistlib
import stat
from collections.abc import Callable
from contextlib import ExitStack
from dataclasses import dataclass
from pathlib import Path
from shutil import copy2, rmtree
from tempfile import NamedTemporaryFile, mkdtemp
from typing import Literal
from unicodedata import normalize

from ..config import Config
from ..errors import ActionError, Problem
from ..names import bundle_identifier
from ..paths import DIRECTORY_MODE, FILE_MODE, Paths
from ..service.marks import (
    command_marker,
    is_marked_bundle,
    is_marked_command,
    read_plist,
)
from .icon import (
    ICON_PATH,
    ICON_SOURCE_KEY,
    IconError,
    IconSource,
    find_icon,
    render_icon,
)

_EXECUTABLE_MODE = 0o700
_CONTENTS = Path("Contents")
_INFO = _CONTENTS / "Info.plist"
_EXECUTABLE = _CONTENTS / "MacOS" / "launcher"
_Comparison = Literal["missing", "unmarked", "different", "equal"]
_Action = Literal["create", "replace", "delete", "unchanged"]


def _stat(path: Path) -> os.stat_result | None:
    try:
        return path.lstat()
    except FileNotFoundError:
        return None


def _has_type(path: Path, check: Callable[[int], bool]) -> bool:
    details = _stat(path)
    return details is not None and check(details.st_mode)


def _marked(path: Path, bundle: bool) -> bool:
    if bundle:
        return (
            _has_type(path, stat.S_ISDIR)
            and _has_type(path / _CONTENTS, stat.S_ISDIR)
            and _has_type(path / _INFO, stat.S_ISREG)
            and is_marked_bundle(path)
        )
    return _has_type(path, stat.S_ISREG) and is_marked_command(path)


def _matches(path: Path, contents: bytes, mode: int) -> bool:
    details = _stat(path)
    if (
        details is None
        or not stat.S_ISREG(details.st_mode)
        or stat.S_IMODE(details.st_mode) != mode
        or details.st_size != len(contents)
    ):
        return False
    with path.open("rb") as stream:
        return stream.read(len(contents) + 1) == contents


def _private_directory(path: Path) -> None:
    path.mkdir(mode=DIRECTORY_MODE)
    path.chmod(DIRECTORY_MODE)


def _private_file(path: Path, contents: bytes, mode: int) -> None:
    with path.open("xb") as stream:
        os.fchmod(stream.fileno(), mode)
        stream.write(contents)


def _icon_file(bundle: Path) -> os.stat_result | None:
    if _has_type(bundle / ICON_PATH.parent, stat.S_ISDIR):
        details = _stat(bundle / ICON_PATH)
        if details and stat.S_ISREG(details.st_mode) and details.st_size:
            return details
    return None


def _with_icon(info: bytes, properties: dict[str, object]) -> bytes:
    return plistlib.dumps(plistlib.loads(info) | properties, fmt=plistlib.FMT_BINARY)


@dataclass(frozen=True)
class LauncherStub:
    """A desired command or application launcher before any filesystem changes."""

    app: str
    path: Path
    lvt: Path
    command: str
    info: bytes | None = None
    icon: IconSource | None = None
    icon_warning: str = ""

    @property
    def bundle(self) -> bool:
        return self.info is not None

    @property
    def script(self) -> bytes:
        return _script(self.lvt, self.app, self.command)

    def _matches_script(self, path: Path, alias: Path | None) -> bool:
        if _matches(path, self.script, _EXECUTABLE_MODE):
            return True
        if alias is None:
            return False
        script = _script(alias, self.app, self.command)
        return _matches(path, script, _EXECUTABLE_MODE)

    def compare(
        self, *, alias: Path | None = None, use_installed_icon: bool = False
    ) -> _Comparison:
        if _stat(self.path) is None:
            return "missing"
        if not _marked(self.path, self.bundle):
            return "unmarked"
        if self.info is None:
            equal = self._matches_script(self.path, alias)
        else:
            properties = self.icon.properties if self.icon else None
            if self.icon_warning or use_installed_icon:
                properties = self._installed_icon()
            info = _with_icon(self.info, properties) if properties else self.info
            equal = self._matches_bundle(
                info, has_icon=properties is not None, alias=alias
            )
        return "equal" if equal else "different"

    def _matches_bundle(
        self, info: bytes, *, has_icon: bool, alias: Path | None = None
    ) -> bool:
        if not (
            _has_type(self.path / _EXECUTABLE.parent, stat.S_ISDIR)
            and self._matches_script(self.path / _EXECUTABLE, alias)
            and _matches(self.path / _INFO, info, FILE_MODE)
            and all(
                stat.S_IMODE(path.lstat().st_mode) == DIRECTORY_MODE
                for path in (
                    self.path,
                    self.path / _CONTENTS,
                    self.path / _EXECUTABLE.parent,
                )
            )
        ):
            return False
        if not has_icon:
            return _stat(self.path / ICON_PATH.parent) is None
        details = _icon_file(self.path)
        return (
            details is not None
            and stat.S_IMODE(details.st_mode) == FILE_MODE
            and stat.S_IMODE((self.path / ICON_PATH.parent).lstat().st_mode)
            == DIRECTORY_MODE
        )

    def _installed_icon(self) -> dict[str, object] | None:
        if not _marked(self.path, bundle=True) or _icon_file(self.path) is None:
            return None
        info = read_plist(self.path / _INFO)
        if (
            info
            and info.get("CFBundleIdentifier") == bundle_identifier(self.app)
            and info.get("CFBundleIconFile") == ICON_PATH.name
            and isinstance(source := info.get(ICON_SOURCE_KEY), dict)
            and source.keys() == {"path", "sha256", "badge"}
            and all(isinstance(value, str) for value in source.values())
        ):
            return {"CFBundleIconFile": ICON_PATH.name, ICON_SOURCE_KEY: source}
        return None

    def _prepare_icon(
        self, staged: Path, info: bytes, *, replacing: bool
    ) -> tuple[bytes | None, str]:
        warning = self.icon_warning
        if self.icon is None and not warning:
            return info, ""
        installed = self._installed_icon() if replacing else None
        if self.icon is not None and self.icon.properties != installed:
            try:
                render_icon(self.icon, staged)
            except IconError as error:
                warning = str(error)
                installed = self._installed_icon() if replacing else None
            else:
                return _with_icon(info, self.icon.properties), ""
        preserved = _with_icon(info, installed) if installed else info
        if (
            warning
            and replacing
            and _marked(self.path, bundle=True)
            and self._matches_bundle(preserved, has_icon=installed is not None)
        ):
            return None, warning
        if installed is not None:
            destination = staged / ICON_PATH
            try:
                _private_directory(destination.parent)
                copy2(self.path / ICON_PATH, destination)
                destination.chmod(FILE_MODE)
            except OSError as error:
                rmtree(destination.parent, ignore_errors=True)
                warning = warning or str(error)
            else:
                info = preserved
        return info, warning

    def _install_command(self, *, replacing: bool) -> None:
        with ExitStack() as cleanup:
            with NamedTemporaryFile(
                dir=self.path.parent, prefix=".lvt-", delete=False
            ) as stream:
                staged = Path(stream.name)
                cleanup.callback(staged.unlink, missing_ok=True)
                os.fchmod(stream.fileno(), _EXECUTABLE_MODE)
                stream.write(self.script)
            if replacing:
                if not _marked(self.path, bundle=False):
                    raise _unmarked(self.path, bundle=False)
                staged.replace(self.path)
            else:
                try:
                    self.path.hardlink_to(staged)
                except FileExistsError as error:
                    raise _unmarked(self.path, bundle=False) from error

    def _install_bundle(self, info: bytes, *, replacing: bool) -> str:
        staging = Path(mkdtemp(dir=self.path.parent, prefix=".lvt-"))
        staged = staging / "bundle"
        previous = staging / "previous"
        installed = False
        try:
            for directory in (staged, staged / _CONTENTS, staged / _EXECUTABLE.parent):
                _private_directory(directory)
            info, warning = self._prepare_icon(staged, info, replacing=replacing)
            if info is None:
                return warning
            _private_file(staged / _INFO, info, FILE_MODE)
            _private_file(staged / _EXECUTABLE, self.script, _EXECUTABLE_MODE)
            try:
                if replacing:
                    if not _marked(self.path, bundle=True):
                        raise _unmarked(self.path, bundle=True)
                    self.path.rename(previous)
                if _stat(self.path) is not None:
                    raise _unmarked(self.path, bundle=True)
                staged.rename(self.path)
                installed = True
                return warning
            except (ActionError, OSError, KeyboardInterrupt):
                if _stat(previous) is not None and _stat(staged) is not None:
                    try:
                        if _stat(self.path) is not None:
                            raise FileExistsError(self.path)
                        previous.rename(self.path)
                    except OSError as error:
                        raise ActionError(
                            _file_problem(self.path, error, previous)
                        ) from error
                raise
        finally:
            if installed or _stat(previous) is None:
                rmtree(staging)

    def install(self, *, replacing: bool) -> str:
        self.path.parent.mkdir(mode=DIRECTORY_MODE, parents=True, exist_ok=True)
        if self.info is None:
            self._install_command(replacing=replacing)
            return ""
        return self._install_bundle(self.info, replacing=replacing)


def _script(lvt: Path, app: str, command: str) -> bytes:
    return os.fsencode(
        f'#!/bin/sh\n{command_marker(app)}\nexec "{lvt}" {command} {app} "$@"\n'
    )


def desired_stubs(paths: Paths, config: Config, *, lvt: Path) -> list[LauncherStub]:
    """Render launcher contents for apply or a read-only comparison."""
    if not lvt.is_absolute():
        raise ValueError("lvt must have an absolute path")
    desired = []
    for name, app in config.apps.items():
        if app.launcher_command is not None:
            path = paths.launcher_command(app.launcher_command)
            desired.append(LauncherStub(name, path, lvt, "run"))
        if app.launcher_app is not None:
            path = paths.launcher_app(app.launcher_app)
            info = {
                "CFBundleIdentifier": bundle_identifier(name),
                "CFBundleExecutable": "launcher",
                "CFBundleName": app.launcher_app,
                "CFBundlePackageType": "APPL",
                "CFBundleVersion": "1",
            }
            native = app.launcher_mode == "native"
            if native:
                info["LSUIElement"] = True
            try:
                rendered = plistlib.dumps(info)
            except ValueError as error:
                raise ActionError(_file_problem(path, error)) from error
            icon = None
            warning = ""
            if app.icon == "badged":
                try:
                    icon = find_icon(paths, app.bundle, app.badge)
                except IconError as error:
                    warning = str(error)
            desired.append(
                LauncherStub(
                    name,
                    path,
                    lvt,
                    "launch-app" if native else "launch-gateway",
                    rendered,
                    icon,
                    warning,
                )
            )
    return desired


def _unmarked(path: Path, *, bundle: bool) -> ActionError:
    kind = "application" if bundle else "command"
    return ActionError(
        Problem(
            f"unmarked-launcher-{kind}",
            f"Refusing to replace an unrelated launcher {kind} at {path}.",
            "Check the item at that path before running lvt apply.",
        )
    )


def _file_problem(
    path: Path, error: Exception, previous: Path | None = None
) -> Problem:
    fix = (
        f"The previous application is still at {previous}."
        if previous
        else "Check the launcher path and its permissions."
    )
    return Problem(
        "launcher-file-failed", f"Cannot manage launcher {path} ({error}).", fix
    )


@dataclass(frozen=True)
class StubChange:
    action: _Action
    path: Path
    bundle: bool
    stub: LauncherStub | None = None

    def perform(self) -> str:
        try:
            if self.action == "delete" and _marked(self.path, self.bundle):
                if self.bundle:
                    rmtree(self.path)
                else:
                    self.path.unlink()
            elif self.stub is not None:
                if self.action == "unchanged":
                    return self.stub.icon_warning
                return self.stub.install(replacing=self.action == "replace")
        except OSError as error:
            raise ActionError(_file_problem(self.path, error)) from error
        return ""


def _name_key(path: Path) -> str:
    return normalize("NFD", path.name).casefold()


def _obsolete(directory: Path, desired: set[Path], *, bundle: bool) -> list[StubChange]:
    try:
        entries = sorted(directory.iterdir())
    except (FileNotFoundError, NotADirectoryError):
        return []
    # A differently spelled name can be the same entry on a case-insensitive volume.
    listing = set(entries)
    aliases = {_name_key(path): path for path in desired - listing}
    changes = []
    for path in entries:
        if path in desired or not _marked(path, bundle):
            continue
        alias = aliases.get(_name_key(path))
        if alias is not None:
            candidate = _stat(alias)
            if candidate is not None and os.path.samestat(path.lstat(), candidate):
                continue
        changes.append(StubChange("delete", path, bundle))
    return changes


def plan_stubs(paths: Paths, desired: list[LauncherStub]) -> list[StubChange]:
    """Preflight every wanted path and report all launcher changes without writes."""
    changes = []
    for stub in desired:
        try:
            comparison = stub.compare()
        except OSError as error:
            raise ActionError(_file_problem(stub.path, error)) from error
        if comparison == "unmarked":
            raise _unmarked(stub.path, bundle=stub.bundle)
        if comparison == "equal":
            changes.append(StubChange("unchanged", stub.path, stub.bundle, stub))
        else:
            action = "create" if comparison == "missing" else "replace"
            changes.append(StubChange(action, stub.path, stub.bundle, stub))
    return changes + obsolete_stubs(paths, desired)


def obsolete_stubs(paths: Paths, desired: list[LauncherStub]) -> list[StubChange]:
    """Find marked launchers that apply would remove."""
    changes = []
    for directory, bundle in (
        (paths.commands_dir, False),
        (paths.applications_dir, True),
    ):
        kept = {stub.path for stub in desired if stub.bundle == bundle}
        try:
            changes.extend(_obsolete(directory, kept, bundle=bundle))
        except OSError as error:
            raise ActionError(_file_problem(directory, error)) from error
    return changes
