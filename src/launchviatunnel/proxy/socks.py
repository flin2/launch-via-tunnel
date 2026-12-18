# SPDX-License-Identifier: GPL-3.0-or-later

import asyncio
import ipaddress
import socket


class SocksError(Exception):
    """A SOCKS connection failure with a diagnostic code and reason."""

    def __init__(self, code: str, reason: str) -> None:
        self.code = code
        self.reason = reason
        super().__init__(reason)


_REPLY_ERRORS = {
    1: ("socks-server-failure", "The SOCKS relay reported a general failure"),
    2: ("socks-ruleset-denied", "The SOCKS relay's rules denied the connection"),
    3: ("socks-network-unreachable", "The destination network is unreachable"),
    4: ("socks-host-unreachable", "The destination host is unreachable"),
    5: ("socks-connection-refused", "The destination refused the connection"),
    6: ("socks-ttl-expired", "The connection's time to live expired"),
    7: ("socks-command-unsupported", "The SOCKS relay does not support CONNECT"),
    8: (
        "socks-address-type-unsupported",
        "The SOCKS relay does not support the address type",
    ),
}


def _connect_request(host: str, port: int) -> bytes:
    if not 1 <= port <= 65535:
        raise SocksError("socks-invalid-target", f"Invalid destination port {port}")

    bracketed = host.startswith("[") and host.endswith("]")
    address = host[1:-1] if bracketed else host
    try:
        literal = ipaddress.ip_address(address)
    except ValueError:
        literal = None

    if isinstance(literal, ipaddress.IPv6Address) and literal.scope_id is None:
        target = b"\x04" + literal.packed
    elif isinstance(literal, ipaddress.IPv4Address) and not bracketed:
        target = b"\x01" + literal.packed
    else:
        if not host or any(character in host for character in "[]:\x00"):
            raise SocksError(
                "socks-invalid-target", f"Invalid destination host {host!r}"
            )
        try:
            name = host.encode("ascii" if host.isascii() else "idna")
        except UnicodeError as error:
            raise SocksError(
                "socks-invalid-target", f"Cannot encode destination name {host!r}"
            ) from error
        if not 1 <= len(name) <= 255:
            raise SocksError(
                "socks-invalid-target", "Destination name must be 1 to 255 bytes"
            )
        target = bytes((3, len(name))) + name

    return b"\x05\x01\x00" + target + port.to_bytes(2, "big")


async def _handshake(
    reader: asyncio.StreamReader, writer: asyncio.StreamWriter, request: bytes
) -> None:
    writer.write(b"\x05\x01\x00")
    await writer.drain()
    version, method = await reader.readexactly(2)
    if version != 5:
        raise SocksError(
            "socks-invalid-reply", f"Unexpected SOCKS greeting version {version}"
        )
    if method != 0:
        raise SocksError(
            "socks-method-refused",
            f"The SOCKS relay rejected the no-authentication method (selected 0x{method:02x})",
        )

    writer.write(request)
    await writer.drain()
    version, reply, reserved, address_type = await reader.readexactly(4)
    if version != 5 or reserved != 0:
        raise SocksError("socks-invalid-reply", "Invalid SOCKS CONNECT reply header")
    if address_type == 1:
        address_size = 4
    elif address_type == 4:
        address_size = 16
    elif address_type == 3:
        address_size = (await reader.readexactly(1))[0]
        if address_size == 0:
            raise SocksError("socks-invalid-reply", "Empty bound SOCKS domain name")
    else:
        raise SocksError(
            "socks-invalid-reply", f"Unknown bound SOCKS address type {address_type}"
        )
    await reader.readexactly(address_size + 2)

    if reply != 0:
        code, reason = _REPLY_ERRORS.get(
            reply, ("socks-unknown-reply", f"Unknown SOCKS CONNECT reply 0x{reply:02x}")
        )
        raise SocksError(code, reason)


async def open_socks_connection(
    socks_port: int, host: str, port: int
) -> tuple[asyncio.StreamReader, asyncio.StreamWriter]:
    """Connect through the IPv4 loopback relay and hand the streams to the caller.

    The relay resolves destination names. The caller owns the handshake deadline and closes the writer after success.
    """
    request = _connect_request(host, port)
    try:
        reader, writer = await asyncio.open_connection(
            "127.0.0.1", socks_port, family=socket.AF_INET
        )
    except ConnectionRefusedError as error:
        raise SocksError(
            "socks-port-refused",
            f"No SOCKS relay accepted a connection on port {socks_port}",
        ) from error
    except OSError as error:
        raise SocksError(
            "socks-io-error",
            f"Could not connect to the SOCKS relay on port {socks_port}: {error}",
        ) from error

    connected = False
    try:
        await _handshake(reader, writer, request)
        connected = True
    except (asyncio.IncompleteReadError, ConnectionError) as error:
        raise SocksError(
            "socks-closed-early",
            "The SOCKS connection closed before the handshake completed. "
            "The destination may be unreachable or the forward may have ended.",
        ) from error
    except OSError as error:
        raise SocksError(
            "socks-io-error", f"SOCKS handshake failed: {error}"
        ) from error
    finally:
        if not connected:
            writer.transport.abort()
    return reader, writer
