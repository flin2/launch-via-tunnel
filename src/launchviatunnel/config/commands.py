# SPDX-License-Identifier: GPL-3.0-or-later

import json
from argparse import Namespace
from dataclasses import asdict

from ..output import Report
from ..paths import Paths
from .load import ConfigError, load_config


def check_config(_args: Namespace, paths: Paths) -> Report:
    try:
        config = load_config(paths.config)
    except ConfigError as error:
        return Report(
            exit_code=error.exit_code,
            data={
                "path": str(paths.config),
                "exits": list(error.exits),
                "apps": list(error.apps),
            },
            problems=error.problems,
        )
    return Report(
        data={
            "path": str(paths.config),
            "exits": list(config.exits),
            "apps": list(config.apps),
        },
        message=f"Configuration is valid: {paths.config}",
    )


def show_config(_args: Namespace, paths: Paths) -> Report:
    config = load_config(paths.config)
    effective = {
        "exit": {
            name: {**exit_config.settings, "digest": exit_config.digest}
            for name, exit_config in config.exits.items()
        },
        "app": {name: asdict(app) for name, app in config.apps.items()},
        "check": {"url": config.check_url},
    }
    return Report(stdout=json.dumps(effective, indent=2) + "\n")


def config_path(_args: Namespace, paths: Paths) -> Report:
    return Report(stdout=f"{paths.config}\n")
