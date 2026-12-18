# SPDX-License-Identifier: GPL-3.0-or-later

from dataclasses import dataclass


@dataclass(frozen=True)
class Problem:
    code: str
    message: str
    fix: str


class CommandError(Exception):
    exit_code: int

    def __init__(self, problem: Problem, *other_problems: Problem) -> None:
        self.problems = (problem, *other_problems)
        super().__init__(problem.message)


class ActionError(CommandError):
    exit_code = 1


class UsageError(CommandError):
    exit_code = 2
