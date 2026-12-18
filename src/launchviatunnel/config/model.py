# SPDX-License-Identifier: GPL-3.0-or-later

import hashlib
import json
from dataclasses import dataclass

from ..errors import Problem, UsageError


@dataclass(frozen=True)
class ExitConfig:
    kind: str
    hosts: tuple[str, ...]
    check: tuple[str, ...] | None
    socks_port: int
    http_port: int

    @property
    def settings(self) -> dict[str, str | int | list[str] | None]:
        return {
            "kind": self.kind,
            "hosts": list(self.hosts),
            "check": list(self.check) if self.check is not None else None,
            "socks_port": self.socks_port,
            "http_port": self.http_port,
        }

    @property
    def digest(self) -> str:
        encoded = json.dumps(self.settings, sort_keys=True, separators=(",", ":"))
        return hashlib.sha256(encoded.encode("utf-8")).hexdigest()


@dataclass(frozen=True)
class AppConfig:
    exit: str
    bundle: tuple[str, ...]
    program: tuple[str, ...]
    program_args: tuple[str, ...]
    bundle_flags: str
    reopen_after_update: bool
    launcher_app: str | None
    launcher_command: str | None
    badge: str
    icon: str
    launcher_mode: str = "native"


@dataclass(frozen=True)
class Config:
    exits: dict[str, ExitConfig]
    apps: dict[str, AppConfig]
    check_url: str

    def require_exit(self, name: str) -> ExitConfig:
        try:
            return self.exits[name]
        except KeyError:
            raise UsageError(
                Problem(
                    "unknown-exit", f"Unknown exit {name!r}.", "Run lvt config check."
                )
            ) from None

    def require_app(self, name: str) -> AppConfig:
        try:
            return self.apps[name]
        except KeyError:
            raise UsageError(
                Problem(
                    "unknown-app", f"Unknown app {name!r}.", "Run lvt config check."
                )
            ) from None
