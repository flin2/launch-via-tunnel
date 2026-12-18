# SPDX-License-Identifier: GPL-3.0-or-later

import os
import re

_NAME = re.compile(r"[a-z][a-z0-9-]{0,31}")


def is_name(name: str) -> bool:
    return _NAME.fullmatch(name) is not None


def is_launcher_app(name: str) -> bool:
    return bool(name) and "/" not in name and "\0" not in name


def is_launcher_command(name: str) -> bool:
    return is_launcher_app(name) and name.casefold() not in {
        ".",
        "..",
        "lvt",
        "launchviatunnel",
    }


def in_test_mode() -> bool:
    return os.environ.get("LAUNCHVIATUNNEL_TEST") == "1"


def identifier_prefix() -> str:
    return "launchviatunnel-test." if in_test_mode() else "launchviatunnel."


def require_name(name: str) -> str:
    if not is_name(name):
        raise ValueError(f"Invalid exit or app name {name!r}")
    return name


def exit_label(name: str) -> str:
    return f"{identifier_prefix()}exit.{require_name(name)}"


def bundle_identifier(name: str) -> str:
    return f"{identifier_prefix()}launcher.{require_name(name)}"
