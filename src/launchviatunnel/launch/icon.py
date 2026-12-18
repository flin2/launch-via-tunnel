# SPDX-License-Identifier: GPL-3.0-or-later

"""Find and render icons for generated application launchers."""

import hashlib
import os
import subprocess
from collections.abc import Sequence
from dataclasses import dataclass
from importlib.resources import as_file, files
from pathlib import Path
from tempfile import TemporaryDirectory

from ..paths import DIRECTORY_MODE, FILE_MODE, Paths
from ..run import run_program, system_program
from ..service.marks import has_identifier_mark, read_plist

ICON_PATH = Path("Contents/Resources/Launcher.icns")
ICON_SOURCE_KEY = "LaunchViaTunnelIconSource"
_TOOL_TIMEOUT = 30


class IconError(Exception):
    """An icon could not be resolved or rendered."""


@dataclass(frozen=True)
class IconSource:
    path: Path
    sha256: str
    badge: str

    @property
    def properties(self) -> dict[str, object]:
        return {
            "CFBundleIconFile": ICON_PATH.name,
            ICON_SOURCE_KEY: {
                "path": str(self.path),
                "sha256": self.sha256,
                "badge": self.badge,
            },
        }


def _sha256(path: Path) -> str:
    if not path.is_file():
        raise IconError(f"{path} is not an icon file.")
    with path.open("rb") as stream:
        return hashlib.file_digest(stream, "sha256").hexdigest()


def find_icon(paths: Paths, bundles: Sequence[str], badge: str) -> IconSource:
    """Read the icon of the first installed bundle candidate."""
    try:
        for candidate in bundles:
            bundle = Path(candidate)
            plist = bundle / "Contents" / "Info.plist"
            paths.require_launcher_target(bundle)
            paths.require_launcher_target(plist)
            if not plist.is_file():
                continue
            info = read_plist(plist)
            if info is None:
                raise IconError(f"Could not read {plist}.")
            if has_identifier_mark(info.get("CFBundleIdentifier")):
                raise IconError(f"{bundle} is a generated launcher.")
            name = info.get("CFBundleIconFile")
            if (
                not isinstance(name, str)
                or name in ("", ".", "..")
                or any(character in name for character in "/\0\r\n")
            ):
                raise IconError(f"{plist} needs a plain CFBundleIconFile name.")
            if not name.lower().endswith(".icns"):
                name += ".icns"
            source = plist.parent / "Resources" / name
            paths.require_launcher_target(source)
            source = source.resolve(strict=True)
            # The recorded path must be representable in the property list.
            str(source).encode()
            return IconSource(source, _sha256(source), badge)
    except (OSError, RuntimeError, ValueError) as error:
        raise IconError(str(error)) from error
    raise IconError(f"No installed application found in {', '.join(bundles)}.")


def _run_tool(name: str, *args: str) -> None:
    result = run_program(
        [system_program(name), *args], timeout=_TOOL_TIMEOUT, capture_output=True
    )
    if result.returncode:
        detail = os.fsdecode(result.stderr).strip() or f"exit {result.returncode}"
        raise IconError(f"{name} failed ({detail}).")


def render_icon(source: IconSource, bundle: Path) -> None:
    """Render and pack the icon into a staged launcher bundle."""
    destination = bundle / ICON_PATH
    try:
        with TemporaryDirectory(dir=destination.parent.parent, prefix=".icon-") as tmp:
            stage = Path(tmp)
            iconset = stage / "Launcher.iconset"
            iconset.mkdir()
            resources = stage / destination.parent.name
            resources.mkdir(mode=DIRECTORY_MODE)
            icon = resources / destination.name
            renderer = files("launchviatunnel").joinpath("data", "launcher-icon.js")
            with as_file(renderer) as script:
                _run_tool(
                    "osascript",
                    "-l",
                    "JavaScript",
                    str(script),
                    str(source.path),
                    str(iconset),
                    source.badge,
                )
            _run_tool("iconutil", "-c", "icns", str(iconset), "-o", str(icon))
            if not icon.is_file() or icon.stat().st_size == 0:
                raise IconError("iconutil did not produce an icon.")
            if _sha256(source.path) != source.sha256:
                raise IconError(
                    f"Source icon changed during rendering at {source.path}."
                )
            resources.chmod(DIRECTORY_MODE)
            icon.chmod(FILE_MODE)
            resources.rename(destination.parent)
    except (OSError, subprocess.TimeoutExpired) as error:
        raise IconError(str(error)) from error
