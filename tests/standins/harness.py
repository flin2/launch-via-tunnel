# SPDX-License-Identifier: GPL-3.0-or-later

import errno
import getpass
import json
import os
import plistlib
import shlex
import shutil
import signal
import socket
import ssl
import subprocess
import sys
import threading
import time
from contextlib import ExitStack, suppress
from http.client import parse_headers
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from pathlib import Path

from launchviatunnel.run import start_process, terminate

from .network import LOOPBACK
from .state import State

PROGRAMS = ("ssh", "check", "launchctl", "ps", "osascript", "iconutil", "lsof")
MAC_PROGRAMS = ("launchctl", "ps", "osascript", "iconutil")
DRIVER = Path(__file__).with_name("program.py")


class Unavailable(RuntimeError):
    """An optional system program or local server is unavailable."""


def _system(name):
    for directory in ("/usr/bin", "/bin", "/usr/sbin", "/sbin"):
        path = Path(directory) / name
        if os.access(path, os.X_OK):
            return str(path)
    return shutil.which(name)


def _write_program(path, kind):
    path.parent.mkdir(parents=True, exist_ok=True)
    command = shlex.join([sys.executable, "-B", str(DRIVER), kind])
    path.write_text(f'#!/bin/sh\nexec {command} "$0" "$@"\n')
    path.chmod(0o700)
    return path


def _config_path(path):
    return json.dumps(str(path).replace("%", "%%"), ensure_ascii=False)


def _chunked_body(stream):
    body = bytearray()
    while True:
        size = int(stream.readline().split(b";", 1)[0], 16)
        if size == 0:
            parse_headers(stream)
            return body
        if size < 0:
            raise ValueError("Negative HTTP chunk size")
        body.extend(stream.read(size))
        if stream.read(2) != b"\r\n":
            raise ValueError("Missing HTTP chunk delimiter")


class Origin:
    def __init__(self, state, server, cert):
        self._state = state
        self.port = server.server_address[1]
        self.cert = cert
        host = server.server_address[0]
        authority = f"[{host}]" if server.address_family == socket.AF_INET6 else host
        self.url = f"{'https' if cert else 'http'}://{authority}:{self.port}"

    @property
    def requests(self):
        """Request bodies are UTF-8 text. Encode with surrogateescape for the original bytes."""
        return [
            event
            for event in self._state.read().get("requests", ())
            if event["origin"] == self.port
        ]


class Standins:
    """Programs, state and resources for one test's isolated home."""

    def __init__(self, root, *, test_base=None):
        self.root = Path(root).resolve()
        self.home = self.root / "home"
        self.home.mkdir(mode=0o700, parents=True)
        self.bin = self.home / "bin"
        self.tmp = self.home / "tmp"
        self.tmp.mkdir(mode=0o700)
        self.state = State(self.home / "standins.json")
        self.state.initialize()
        self.ssh_config = self.home / "ssh_config"
        self.ssh_alias = "fixture"
        self.ssh_port = 22022
        self.host_name = "fixture.invalid"
        self.known_hosts = self.home / "known_hosts"
        self.identity = self.home / "client_key"
        self._write_ssh_config()
        self._resources = ExitStack()
        self._sshd_process = None
        self._real = {
            name: _system(name)
            for name in (*PROGRAMS, "sshd", "ssh-keygen", "openssl")
            if name != "check"
        }
        with self.state.edit() as data:
            data.update(real=self._real, ssh_config=str(self.ssh_config))
            data["listeners"] = {}
            data["socks"] = {"names": {"localhost": LOOPBACK, "origin.test": LOOPBACK}}
        for name in PROGRAMS:
            _write_program(self.bin / name, name)
        self.variables = {
            "HOME": str(self.home),
            "PATH": os.pathsep.join(
                (str(self.bin), os.environ.get("PATH", os.defpath))
            ),
            "TMPDIR": str(self.tmp),
            "LAUNCHVIATUNNEL_TEST": "1",
            "LAUNCHVIATUNNEL_TEST_BASE": str(
                self.root if test_base is None else test_base
            ),
            "LAUNCHVIATUNNEL_STANDINS_STATE": str(self.state.path),
        }

    @property
    def env(self):
        return dict(os.environ, **self.variables)

    def __enter__(self):
        return self

    def __exit__(self, *_):
        self.close()

    def start(self, args, *, env=None, **kwargs):
        """Start a child in its own group and reap it at teardown."""
        process = start_process(args, env=self.env if env is None else env, **kwargs)
        self._resources.callback(terminate, process)
        return process

    def wait_for(self, predicate, *, timeout=12):
        deadline = time.monotonic() + timeout
        while True:
            result = predicate(self.state.read())
            if result:
                return result
            if time.monotonic() >= deadline:
                raise TimeoutError(
                    f"Stand-in event did not occur within {timeout} seconds"
                )
            time.sleep(0.02)

    def require(self, name):
        path = self._real[name]
        if path is None:
            raise Unavailable(f"{name} is unavailable")
        return path

    def real_programs(self, names):
        with self.state.edit() as data:
            real = data.setdefault("real_programs", [])
            real.extend(name for name in names if name not in real)

    def _write_ssh_config(self):
        self.ssh_config.write_text(
            f"Host {self.ssh_alias}\n"
            f"    HostName {self.host_name}\n    Port {self.ssh_port}\n"
            "Host *\n"
            f"    IdentityFile {_config_path(self.identity)}\n"
            f"    UserKnownHostsFile {_config_path(self.known_hosts)}\n"
            f"    GlobalKnownHostsFile {_config_path(self.known_hosts)}\n"
            "    IdentityAgent none\n    IdentitiesOnly yes\n"
            "    StrictHostKeyChecking yes\n    UpdateHostKeys no\n"
        )
        self.ssh_config.chmod(0o600)

    def sshd(self):
        """Start an isolated loopback SSH daemon or report why it is unavailable."""
        daemon = self.require("sshd")
        keygen = self.require("ssh-keygen")
        self.require("ssh")
        host_key = self.home / "server_key"
        for key in (self.identity, host_key):
            subprocess.run(
                [keygen, "-q", "-t", "ed25519", "-N", "", "-f", key],
                env=self.env,
                check=True,
                timeout=10,
            )
        authorized = self.identity.with_suffix(".pub")
        config = self.home / "sshd_config"
        log = self.home / "sshd.log"
        self._resources.callback(self.stop_sshd)
        for attempt in range(4):
            # sshd requires a port number. Retry if another test binds it during handoff.
            with socket.socket() as reservation:
                reservation.bind((LOOPBACK, 0))
                port = reservation.getsockname()[1]
            config.write_text(
                f"Port {port}\nListenAddress {LOOPBACK}\n"
                f"HostKey {_config_path(host_key)}\n"
                f"PidFile {_config_path(self.home / 'sshd.pid')}\n"
                f"AuthorizedKeysFile {_config_path(authorized)}\n"
                f"AllowUsers {getpass.getuser()}\n"
                "AuthenticationMethods publickey\n"
                "PasswordAuthentication no\nKbdInteractiveAuthentication no\n"
                "PermitRootLogin prohibit-password\nStrictModes no\n"
                "AllowAgentForwarding no\nX11Forwarding no\nPermitUserRC no\n"
                f"AllowTcpForwarding local\nPermitOpen {LOOPBACK}:*\n"
            )
            with log.open("w") as output:
                process = self._sshd_process = start_process(
                    [daemon, "-D", "-e", "-f", config], env=self.env, stderr=output
                )
            deadline = time.monotonic() + 5
            while process.poll() is None and time.monotonic() < deadline:
                try:
                    with socket.create_connection((LOOPBACK, port), timeout=0.1):
                        pass
                    break
                except OSError:
                    time.sleep(0.02)
            else:
                message = log.read_text().strip()
                self.stop_sshd()
                if "Address already in use" in message and attempt < 3:
                    continue
                raise Unavailable(
                    f"local sshd could not start: {message or 'startup timed out'}"
                )
            break
        server_public = host_key.with_suffix(".pub").read_text().split()[:2]
        self.known_hosts.write_text(f"[{LOOPBACK}]:{port} {' '.join(server_public)}\n")
        self.host_name, self.ssh_port = LOOPBACK, port
        self._write_ssh_config()
        with self.state.edit() as data:
            data["sshd"] = True
        self.real_programs(["lsof"])
        return self.ssh_alias

    def stop_sshd(self):
        """Stop this fixture's SSH server before the end of the test."""
        process, self._sshd_process = self._sshd_process, None
        if process is None:
            return
        try:
            if process.poll() is None:
                # An SSH session can have its own group. Find it by descent from this fixture's daemon.
                table = subprocess.check_output(
                    [self.require("ps"), "-ax", "-o", "pid=,ppid="],
                    text=True,
                    timeout=5,
                )
                children = {}
                for line in table.splitlines():
                    pid, parent = map(int, line.split())
                    children.setdefault(parent, []).append(pid)
                descendants = [process.pid]
                for pid in descendants:
                    descendants.extend(children.get(pid, ()))
                for pid in reversed(descendants[1:]):
                    with suppress(ProcessLookupError):
                        os.kill(pid, signal.SIGTERM)
        finally:
            terminate(process)

    def app(self, name="Example Editor", *, version="1", identifier=None):
        bundle = self.home / "Applications" / f"{name}.app"
        contents = bundle / "Contents"
        executable = _write_program(contents / "MacOS" / name, "app")
        icon = contents / "Resources" / "Example.icns"
        icon.parent.mkdir(exist_ok=True)
        icon.write_bytes(b"example icon")
        with (contents / "Info.plist").open("wb") as handle:
            plistlib.dump(
                {
                    "CFBundleExecutable": executable.name,
                    "CFBundleIdentifier": identifier or "example.editor",
                    "CFBundleIconFile": icon.name,
                    "CFBundleVersion": version,
                },
                handle,
            )
        return bundle

    def command(self, name="editor"):
        return _write_program(self.bin / name, "command")

    def origin(self, *, tls=False, ipv6=False, response=b"hello from the origin\n"):
        """Listen on an available loopback port and record HTTP requests."""
        state = self.state
        host = "::1" if ipv6 else LOOPBACK
        cert = None
        context = None
        if tls:
            openssl = self.require("openssl")
            directory = self.home / "tls"
            directory.mkdir(exist_ok=True)
            cert, key = directory / "cert.pem", directory / "key.pem"
            config = directory / "openssl.cnf"
            config.write_text(
                "[req]\ndistinguished_name = dn\nprompt = no\nx509_extensions = extensions\n"
                f"[dn]\nCN = {host}\n"
                f"[extensions]\nsubjectAltName = IP:{host},DNS:origin.test\n"
            )
            subprocess.run(
                [
                    openssl,
                    "req",
                    "-x509",
                    "-newkey",
                    "rsa:2048",
                    "-nodes",
                    "-days",
                    "1",
                    "-config",
                    config,
                    "-keyout",
                    key,
                    "-out",
                    cert,
                ],
                env=self.env,
                check=True,
                capture_output=True,
                timeout=10,
            )
            context = ssl.SSLContext(ssl.PROTOCOL_TLS_SERVER)
            context.load_cert_chain(cert, key)

        class Handler(BaseHTTPRequestHandler):
            protocol_version = "HTTP/1.1"

            def respond(self):
                try:
                    if self.headers.get("Transfer-Encoding", "").lower() == "chunked":
                        body = _chunked_body(self.rfile)
                    else:
                        body = self.rfile.read(
                            int(self.headers.get("Content-Length", 0))
                        )
                except ValueError as error:
                    self.send_error(400, str(error))
                    return
                state.record(
                    "requests",
                    origin=self.server.server_address[1],
                    method=self.command,
                    path=self.path,
                    headers=dict(self.headers),
                    body=body.decode("utf-8", errors="surrogateescape"),
                )
                self.send_response(200)
                self.send_header("Content-Length", str(len(response)))
                self.send_header("Connection", "close")
                self.end_headers()
                if self.command != "HEAD":
                    self.wfile.write(response)
                self.close_connection = True

            do_GET = do_HEAD = do_POST = do_PUT = respond

            def log_message(self, *_):
                pass

        # Wrap accepted sockets rather than the listener so a client cannot stall accept with TLS.
        class Server(ThreadingHTTPServer):
            address_family = socket.AF_INET6 if ipv6 else socket.AF_INET
            daemon_threads = False

            def get_request(self):
                client, address = super().get_request()
                client.settimeout(2)
                return client, address

            def process_request_thread(self, client, address):
                if context:
                    try:
                        client = context.wrap_socket(client, server_side=True)
                    except OSError:
                        client.close()
                        return
                super().process_request_thread(client, address)

        try:
            server = Server((host, 0), Handler)
        except OSError as error:
            if ipv6 and error.errno in (
                errno.EAFNOSUPPORT,
                errno.EADDRNOTAVAIL,
                errno.EPROTONOSUPPORT,
            ):
                raise Unavailable(f"IPv6 loopback is unavailable: {error}") from error
            raise
        self._resources.callback(server.server_close)
        thread = threading.Thread(
            target=server.serve_forever, kwargs={"poll_interval": 0.05}
        )
        thread.start()
        self._resources.callback(thread.join)
        self._resources.callback(server.shutdown)
        return Origin(state, server, cert)

    def _live_pids(self):
        pids = self.state.pids()
        for pid, config in self.state.read().get("real_forwards", {}).items():
            # exec can close the tracking descriptor. Verify the isolated configuration in argv.
            result = subprocess.run(
                [self.require("ps"), "-ww", "-o", "args=", "-p", pid],
                check=False,
                capture_output=True,
                text=True,
                timeout=5,
            )
            if f" -F {config} " in result.stdout:
                pids.append(int(pid))
        return pids

    def close(self):
        with self.state.edit() as data:
            data["closing"] = True
        try:
            self._resources.close()
        finally:
            # Include stand-ins launched by a command under test, outside start().
            for sig, wait in ((signal.SIGTERM, 1), (signal.SIGKILL, 1)):
                for pid in self._live_pids():
                    try:
                        os.kill(pid, sig)
                    except ProcessLookupError:
                        pass
                deadline = time.monotonic() + wait
                while self._live_pids() and time.monotonic() < deadline:
                    time.sleep(0.02)
            assert not self._live_pids(), "A stand-in process survived teardown"
