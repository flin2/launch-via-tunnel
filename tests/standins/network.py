# SPDX-License-Identifier: GPL-3.0-or-later

import ipaddress
import select
import socket
import struct
import threading
import time

LOOPBACK = "127.0.0.1"


def _read(sock, size):
    data = bytearray()
    while len(data) < size:
        chunk = sock.recv(size - len(data))
        if not chunk:
            raise EOFError
        data.extend(chunk)
    return bytes(data)


def _target(client):
    version, methods = _read(client, 2)
    if version != 5 or 0 not in _read(client, methods):
        client.sendall(b"\x05\xff")
        raise EOFError
    client.sendall(b"\x05\x00")
    version, command, _, kind = _read(client, 4)
    if (version, command) != (5, 1):
        _reply(client, 7)
        raise EOFError
    if kind == 1:
        address = socket.inet_ntop(socket.AF_INET, _read(client, 4))
    elif kind == 4:
        address = socket.inet_ntop(socket.AF_INET6, _read(client, 16))
    elif kind == 3:
        address = _read(client, _read(client, 1)[0]).decode("ascii")
    else:
        _reply(client, 8)
        raise EOFError
    port = struct.unpack("!H", _read(client, 2))[0]
    return kind, address, port


def _reply(client, code):
    client.sendall(bytes((5, code, 0, 1)) + bytes(6))


def _relay(client, origin):
    destinations = {client: origin, origin: client}
    while destinations:
        ready, _, _ = select.select(destinations, [], [])
        for source in ready:
            target = destinations[source]
            chunk = source.recv(65536)
            if chunk:
                target.sendall(chunk)
            else:
                target.shutdown(socket.SHUT_WR)
                del destinations[source]


def _connect(client, state):
    with client:
        client.settimeout(5)
        try:
            kind, address, port = _target(client)
            state.record(
                "socks_requests",
                kind={1: "ipv4", 3: "domain", 4: "ipv6"}[kind],
                address=address,
                port=port,
            )
            while True:
                settings = state.read()["socks"]
                mode = settings.get("mode", "accept")
                if mode != "stall":
                    break
                ready, _, _ = select.select([client], [], [], 0.05)
                if ready:
                    if not client.recv(1, socket.MSG_PEEK):
                        return
                    time.sleep(0.05)
            if mode == "exit":
                return
            destination = (
                settings["names"].get(address.lower()) if kind == 3 else address
            )
            if (
                mode == "refuse"
                or not destination
                or not ipaddress.ip_address(destination).is_loopback
            ):
                _reply(client, 5)
                return
            try:
                origin = socket.create_connection((destination, port), timeout=5)
            except OSError:
                _reply(client, 5)
                return
            with origin:
                _reply(client, 0)
                _relay(client, origin)
        except (OSError, EOFError, ValueError):
            return


def serve_socks(state, port, pid):
    start = time.monotonic()
    while True:
        settings = state.read()["socks"]
        if settings.get("mode") == "exit":
            return settings.get("exit_code", 0)
        if settings.get("listen", True) and time.monotonic() - start >= settings.get(
            "bind_delay", 0
        ):
            break
        time.sleep(0.05)
    with socket.socket() as listener:
        listener.setsockopt(socket.SOL_SOCKET, socket.SO_REUSEADDR, 1)
        listener.bind((LOOPBACK, port))
        listener.listen()
        listener.settimeout(0.05)
        state.update("listeners", **{str(pid): listener.getsockname()[1]})
        try:
            while True:
                settings = state.read()["socks"]
                if settings.get("mode") == "exit":
                    return settings.get("exit_code", 0)
                try:
                    client, _ = listener.accept()
                except TimeoutError:
                    continue
                threading.Thread(
                    target=_connect, args=(client, state), daemon=True
                ).start()
        finally:
            with state.edit() as data:
                data["listeners"].pop(str(pid), None)
