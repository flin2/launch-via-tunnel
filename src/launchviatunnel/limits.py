# SPDX-License-Identifier: GPL-3.0-or-later

import math
import os

from .names import in_test_mode

_DEFAULTS = {
    "check": 20,
    "login": 12,
    "port_wait": 15,
    "retry_pause": 15,
    "ready_wait": 90,
    "watch_wait": 600,
    "check_request": 20,
    "connect": 30,
    "response_header": 300,
    "terminate": 3,
    "unload_wait": 10,
}


def seconds(name: str) -> float:
    """Return a named limit, allowing overrides in test mode."""
    default = _DEFAULTS[name]
    if not in_test_mode():
        return default

    variable = f"LAUNCHVIATUNNEL_LIMIT_{name.upper()}"
    override = os.environ.get(variable)
    if override is None:
        return default
    try:
        value = float(override)
    except ValueError:
        value = math.nan
    if not math.isfinite(value) or value < 0:
        raise ValueError(f"{variable} must be a finite, non-negative number of seconds")
    return value
