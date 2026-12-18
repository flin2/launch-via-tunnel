# SPDX-License-Identifier: GPL-3.0-or-later

import subprocess
import sys
from pathlib import Path

from launchviatunnel import __version__


def test_command_versions():
    scripts = Path(sys.executable).parent
    versions = [
        subprocess.run(
            [scripts / name, "--version"], check=True, capture_output=True, text=True
        ).stdout
        for name in ("lvt", "launchviatunnel")
    ]
    assert versions[0] == versions[1] == f"launchviatunnel {__version__}\n"


def test_changelog_exists():
    assert (Path(__file__).resolve().parents[1] / "CHANGELOG.md").is_file()
