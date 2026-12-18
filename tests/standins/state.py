# SPDX-License-Identifier: GPL-3.0-or-later

"""Shared state for the test driver and the programs it starts."""

import fcntl
import json
import tempfile
from contextlib import contextmanager
from pathlib import Path


class State:
    def __init__(self, path):
        self.path = Path(path)
        self.lock = self.path.with_suffix(".lock")
        self.running = self.path.parent / "running"

    def initialize(self):
        self.path.touch(mode=0o600, exist_ok=False)
        self.path.write_text("{}")
        self.running.mkdir(mode=0o700)

    @contextmanager
    def _open(self, lock):
        with self.lock.open("a") as handle:
            fcntl.flock(handle, lock)
            yield json.loads(self.path.read_text())

    def read(self):
        with self._open(fcntl.LOCK_SH) as data:
            return data

    @contextmanager
    def edit(self):
        with self._open(fcntl.LOCK_EX) as data:
            yield data
            # A process may be killed mid-write. Leave the previous complete record until replacement.
            with tempfile.NamedTemporaryFile(
                mode="w", dir=self.path.parent, delete=False
            ) as handle:
                temporary = Path(handle.name)
                try:
                    json.dump(data, handle)
                    handle.close()
                    temporary.replace(self.path)
                finally:
                    temporary.unlink(missing_ok=True)

    def update(self, section, **values):
        """Merge settings into a section without overwriting process updates."""
        with self.edit() as data:
            data.setdefault(section, {}).update(values)

    def record(self, section, **event):
        with self.edit() as data:
            data.setdefault(section, []).append(event)

    @contextmanager
    def track(self, pid):
        with (self.running / str(pid)).open("a") as handle:
            fcntl.flock(handle, fcntl.LOCK_EX)
            yield

    def alive(self, pid):
        try:
            with (self.running / str(pid)).open("r") as handle:
                fcntl.flock(handle, fcntl.LOCK_EX | fcntl.LOCK_NB)
        except FileNotFoundError:
            return False
        except BlockingIOError:
            return True
        return False

    def pids(self):
        return [
            int(path.name) for path in self.running.iterdir() if self.alive(path.name)
        ]
