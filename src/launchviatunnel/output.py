# SPDX-License-Identifier: GPL-3.0-or-later

import json
import sys
from dataclasses import asdict, dataclass, field
from typing import Any

from . import __version__
from .errors import Problem


@dataclass(frozen=True)
class Report:
    exit_code: int = 0
    data: dict[str, Any] = field(default_factory=dict)
    problems: tuple[Problem, ...] = ()
    message: str = ""
    stdout: str = ""


def emit(command: str, report: Report, *, json_output: bool) -> int:
    if json_output:
        envelope = {
            "launchviatunnel": __version__,
            "command": command,
            "ok": report.exit_code == 0,
            "data": report.data,
            "problems": [asdict(problem) for problem in report.problems],
        }
        print(json.dumps(envelope, allow_nan=False))
    elif report.stdout:
        sys.stdout.write(report.stdout)

    if report.message:
        print(report.message, file=sys.stderr)
    for problem in report.problems:
        print(problem.message, file=sys.stderr)
        if problem.fix:
            print(f"Fix: {problem.fix}", file=sys.stderr)
    return report.exit_code
