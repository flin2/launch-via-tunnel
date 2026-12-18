# SPDX-License-Identifier: GPL-3.0-or-later

"""One HTTP request or CONNECT tunnel per loopback client connection."""

import asyncio
import ipaddress
import logging
import re
from collections.abc import Callable
from contextlib import suppress
from dataclasses import dataclass
from http import HTTPStatus

from .. import limits
from .socks import SocksError, open_socks_connection

_LOOPBACK = "127.0.0.1"
_HEAD_LIMIT = 64 * 1024
_BUFFER_SIZE = 64 * 1024
_CLOSE_GRACE = 2
_CRLF = b"\r\n"
_VERSIONS = (b"HTTP/1.0", b"HTTP/1.1")
_LOG = logging.getLogger(__name__)

_TOKEN = rb"[!#$%&'*+.^_`|~0-9A-Za-z-]+"
_OWS = rb"[ \t]*"
_QUOTED = rb'"(?:[\t !#-\[\]-~\x80-\xff]|\\[\t -~\x80-\xff])*"'
_PARAMETER = rb"%s=%s(?:%s|%s)" % (_OWS, _OWS, _TOKEN, _QUOTED)
_EXTENSION = rb"%s;%s%s" % (_OWS, _OWS, _TOKEN)
_CHUNK_LINE = re.compile(rb"([0-9A-Fa-f]+)(?:%s(?:%s)?)*" % (_EXTENSION, _PARAMETER))
_CODING = re.compile(rb"(%s)((?:%s%s)*)%s" % (_TOKEN, _EXTENSION, _PARAMETER, _OWS))
_ABSOLUTE = re.compile(rb"http://([^/?#]+)([/?][!-~]*)?", re.IGNORECASE | re.ASCII)
_AUTHORITY = re.compile(rb"(\[[0-9A-Fa-f:.]+\]|[A-Za-z0-9._-]{1,255})(?::([0-9]*))?")
_FIELD_CONTROL = re.compile(rb"[\x00-\x08\x0a-\x1f\x7f]")
_HOP_FIELDS = {
    b"connection",
    b"keep-alive",
    b"proxy-connection",
    b"proxy-authenticate",
    b"proxy-authorization",
    b"te",
    b"upgrade",
}
_FRAMING_FIELDS = {b"content-length", b"transfer-encoding"}

_Field = tuple[bytes, bytes]


class _InvalidMessage(ValueError):
    pass


@dataclass(frozen=True)
class _Request:
    host: str
    port: int
    head: bytes | None = None  # None marks CONNECT.
    length: int | None = 0  # None marks chunked framing.
    connection_options: frozenset[bytes] = frozenset()


async def _read_line(reader: asyncio.StreamReader, separator: bytes = _CRLF) -> bytes:
    try:
        line = await reader.readuntil(separator)
    except (asyncio.IncompleteReadError, asyncio.LimitOverrunError) as error:
        raise _InvalidMessage from error
    if len(line) > _HEAD_LIMIT:
        raise _InvalidMessage
    return line


def _field(line: bytes) -> _Field:
    name, colon, value = line.partition(b":")
    if not colon or not re.fullmatch(_TOKEN, name) or _FIELD_CONTROL.search(value):
        raise _InvalidMessage
    return name, value.strip(b" \t")


async def _head(reader: asyncio.StreamReader) -> tuple[bytes, list[_Field]]:
    raw = await _read_line(reader, _CRLF * 2)
    start, *lines = raw[:-4].split(_CRLF)
    return start, [_field(line) for line in lines]


def _values(fields: list[_Field], name: bytes) -> list[bytes]:
    return [value for field, value in fields if field.lower() == name]


def _connection_options(fields: list[_Field]) -> frozenset[bytes]:
    options = frozenset(
        item.strip(b" \t").lower()
        for value in _values(fields, b"connection")
        for item in value.split(b",")
        if item.strip(b" \t")
    )
    if any(not re.fullmatch(_TOKEN, option) for option in options):
        raise _InvalidMessage
    return options


def _authority(value: bytes, default_port: int | None = None) -> tuple[str, int]:
    match = _AUTHORITY.fullmatch(value)
    if match is None:
        raise _InvalidMessage
    host, port = match.groups()
    name = host.decode("ascii")
    if host.startswith(b"["):
        try:
            ipaddress.IPv6Address(name[1:-1])
        except ValueError as error:
            raise _InvalidMessage from error
    if not port:
        if default_port is None:
            raise _InvalidMessage
        return name, default_port
    significant = port.lstrip(b"0")
    if len(significant) > 5:
        raise _InvalidMessage
    number = int(significant or b"0")
    if not 1 <= number <= 65535:
        raise _InvalidMessage
    return name, number


def _transfer_encoding(values: list[bytes]) -> bytes:
    codings = []
    chunked = []
    # Match parameters before looking for the list comma, which can also occur in a quoted value.
    encoded = b",".join(values)
    offset = 0
    while offset < len(encoded):
        if encoded[offset] in b", \t":
            offset += 1
            continue
        match = _CODING.match(encoded, offset)
        if match is None:
            raise _InvalidMessage
        name, parameters = match.groups()
        is_chunked = name.lower() == b"chunked"
        if is_chunked and parameters:
            raise _InvalidMessage
        chunked.append(is_chunked)
        codings.append(match[0].rstrip(b" \t"))
        offset = match.end()
        if offset < len(encoded) and encoded[offset] != ord(","):
            raise _InvalidMessage
    if not chunked or not chunked[-1] or sum(chunked) != 1:
        raise _InvalidMessage
    return b", ".join(codings)


def _content_length(values: list[bytes]) -> tuple[int, bytes]:
    lengths = set()
    for value in values:
        for item in value.split(b","):
            digits = item.strip(b" \t")
            if not digits.isdigit():
                raise _InvalidMessage
            lengths.add(digits.lstrip(b"0") or b"0")
    if len(lengths) != 1:
        raise _InvalidMessage
    digits = lengths.pop()
    try:
        return int(digits), digits
    except ValueError as error:
        raise _InvalidMessage from error


def _wire_head(start: bytes, fields: list[_Field]) -> bytes:
    lines = [start, *(name + b": " + value for name, value in fields), b"", b""]
    return _CRLF.join(lines)


def _forward_fields(
    fields: list[_Field], options: frozenset[bytes], *, close: bool
) -> list[_Field]:
    strip = (_HOP_FIELDS | options) - _FRAMING_FIELDS
    forwarded = [(name, value) for name, value in fields if name.lower() not in strip]
    if close:
        forwarded.append((b"Connection", b"close"))
    return forwarded


async def _read_request(reader: asyncio.StreamReader) -> _Request:
    start, fields = await _head(reader)
    words = start.split(b" ")
    if len(words) != 3:
        raise _InvalidMessage
    method, target, version = words
    if not re.fullmatch(_TOKEN, method) or version not in _VERSIONS:
        raise _InvalidMessage
    hosts = _values(fields, b"host")
    if len(hosts) > 1 or (version == b"HTTP/1.1" and not hosts):
        raise _InvalidMessage
    if hosts:
        _authority(hosts[0], 80)

    lengths = _values(fields, b"content-length")
    encodings = _values(fields, b"transfer-encoding")
    if encodings and (lengths or version == b"HTTP/1.0"):
        raise _InvalidMessage
    length = 0
    framing = []
    if lengths:
        length, digits = _content_length(lengths)
        framing.append((b"Content-Length", digits))
    if encodings:
        framing.append((b"Transfer-Encoding", _transfer_encoding(encodings)))

    if method == b"CONNECT":
        if length or encodings:
            raise _InvalidMessage
        return _Request(*_authority(target))

    match = _ABSOLUTE.fullmatch(target)
    if match is None:
        raise _InvalidMessage
    authority, path_query = match.groups(default=b"")
    if b"#" in path_query:
        raise _InvalidMessage
    host, port = _authority(authority, 80)
    origin_form = path_query if path_query.startswith(b"/") else b"/" + path_query
    options = _connection_options(fields)
    replace = _FRAMING_FIELDS | {b"host"}
    kept = [(name, value) for name, value in fields if name.lower() not in replace]
    forwarded = _forward_fields(kept, options, close=True)
    forwarded.extend([(b"Host", authority), *framing])
    head = _wire_head(b" ".join((method, origin_form, version)), forwarded)
    return _Request(host, port, head, None if encodings else length, options)


async def _write(writer: asyncio.StreamWriter, data: bytes) -> None:
    writer.write(data)
    await writer.drain()


async def _copy(
    reader: asyncio.StreamReader, writer: asyncio.StreamWriter, size: int | None = None
) -> None:
    while size != 0:
        data = await reader.read(
            _BUFFER_SIZE if size is None else min(size, _BUFFER_SIZE)
        )
        if not data:
            if size is not None:
                raise _InvalidMessage
            return
        await _write(writer, data)
        if size is not None:
            size -= len(data)


async def _upload(
    request: _Request, client: asyncio.StreamReader, origin: asyncio.StreamWriter
) -> None:
    if request.length is not None:
        await _copy(client, origin, request.length)
        return
    while True:
        line = await _read_line(client)
        match = _CHUNK_LINE.fullmatch(line[:-2])
        if match is None:
            raise _InvalidMessage
        size = int(match[1], 16)
        await _write(origin, line)
        if not size:
            break
        await _copy(client, origin, size)
        try:
            delimiter = await client.readexactly(2)
        except asyncio.IncompleteReadError as error:
            raise _InvalidMessage from error
        if delimiter != _CRLF:
            raise _InvalidMessage
        await _write(origin, _CRLF)

    remaining = _HEAD_LIMIT
    forbidden = (
        _HOP_FIELDS
        | _FRAMING_FIELDS
        | request.connection_options
        | {b"host", b"trailer"}
    )
    while True:
        line = await _read_line(client)
        remaining -= len(line)
        if remaining < 0 or (
            line != _CRLF and _field(line[:-2])[0].lower() in forbidden
        ):
            raise _InvalidMessage
        await _write(origin, line)
        if line == _CRLF:
            return


async def _send_error(writer: asyncio.StreamWriter, status: HTTPStatus) -> None:
    await _write(
        writer,
        f"HTTP/1.1 {status.value} {status.phrase}\r\n"
        "Connection: close\r\nContent-Length: 0\r\n\r\n".encode("ascii"),
    )


async def _response_head(origin: asyncio.StreamReader) -> tuple[bool, bytes]:
    start, fields = await _head(origin)
    version, _, code_and_reason = start.partition(b" ")
    code, _, reason = code_and_reason.partition(b" ")
    if (
        version not in _VERSIONS
        or not re.fullmatch(rb"[1-5][0-9]{2}", code)
        or _FIELD_CONTROL.search(reason)
        or code == b"101"
    ):
        raise _InvalidMessage
    is_final = code >= b"200"
    forwarded = _forward_fields(fields, _connection_options(fields), close=is_final)
    return is_final, _wire_head(start, forwarded)


async def _download(
    origin: asyncio.StreamReader,
    client: asyncio.StreamWriter,
    final: asyncio.Event,
    deadline: float,
) -> HTTPStatus | None:
    try:
        async with asyncio.timeout_at(deadline):
            while True:
                try:
                    is_final, head = await _response_head(origin)
                except (_InvalidMessage, OSError):
                    return HTTPStatus.BAD_GATEWAY
                if is_final:
                    break
                await _write(client, head)
    except TimeoutError:
        return HTTPStatus.GATEWAY_TIMEOUT

    final.set()
    await _write(client, head)
    await _copy(origin, client)
    return None


async def _stop_tasks(*tasks: asyncio.Task) -> None:
    for task in tasks:
        task.cancel()
    await asyncio.gather(*tasks, return_exceptions=True)


async def _forward_http(
    request: _Request,
    client: asyncio.StreamReader,
    reply: asyncio.StreamWriter,
    origin: asyncio.StreamReader,
    outgoing: asyncio.StreamWriter,
) -> HTTPStatus | None:
    assert request.head is not None
    outgoing.write(request.head)
    deadline = asyncio.get_running_loop().time() + limits.seconds("response_header")
    final = asyncio.Event()
    upload = asyncio.create_task(_upload(request, client, outgoing))
    download = asyncio.create_task(_download(origin, reply, final, deadline))
    try:
        done, _ = await asyncio.wait(
            (upload, download), return_when=asyncio.FIRST_COMPLETED
        )
        if download not in done:
            try:
                upload.result()
            except _InvalidMessage:
                if not final.is_set():
                    return HTTPStatus.BAD_REQUEST
            except OSError:
                if client.exception() is not None:
                    return None
                # A refused write can race with an early final response.
        return await download
    finally:
        await _stop_tasks(upload, download)


async def _tunnel(
    client: asyncio.StreamReader,
    reply: asyncio.StreamWriter,
    origin: asyncio.StreamReader,
    outgoing: asyncio.StreamWriter,
) -> None:
    await _write(reply, b"HTTP/1.1 200 Connection Established\r\n\r\n")
    upload = asyncio.create_task(_copy(client, outgoing))
    download = asyncio.create_task(_copy(origin, reply))
    try:
        done, _ = await asyncio.wait(
            (upload, download), return_when=asyncio.FIRST_COMPLETED
        )
        for task in done:
            task.result()
    finally:
        await _stop_tasks(upload, download)


class HttpProxy:
    """The bound listener and the client connections it owns."""

    def __init__(self, socks_port: int, phase: Callable[[], str]) -> None:
        self._socks_port = socks_port
        self._phase = phase
        self._clients: dict[asyncio.Task, asyncio.StreamWriter] = {}
        self._shutdown: asyncio.Task | None = None
        self._server: asyncio.Server
        self._port: int

    @property
    def port(self) -> int:
        """The bound HTTP port, including when started with port zero."""
        return self._port

    def _accept(
        self, reader: asyncio.StreamReader, writer: asyncio.StreamWriter
    ) -> None:
        if self._shutdown is not None:
            writer.transport.abort()
            return
        task = asyncio.create_task(self._handle(reader, writer))
        self._clients[task] = writer
        task.add_done_callback(self._finished)

    def _finished(self, task: asyncio.Task) -> None:
        del self._clients[task]
        if not task.cancelled() and task.exception() is not None:
            _LOG.error("HTTP proxy client handler failed", exc_info=task.exception())

    async def _connect(
        self, request: _Request, reply: asyncio.StreamWriter
    ) -> tuple[asyncio.StreamReader, asyncio.StreamWriter] | None:
        if self._phase() != "up":
            await _send_error(reply, HTTPStatus.SERVICE_UNAVAILABLE)
            return None
        timeout = limits.seconds("connect")
        try:
            async with asyncio.timeout(timeout):
                return await open_socks_connection(
                    self._socks_port, request.host, request.port
                )
        except SocksError as error:
            _LOG.warning("%s: %s", error.code, error.reason)
        except TimeoutError:
            _LOG.warning("SOCKS connection timed out after %g seconds", timeout)
        await _send_error(reply, HTTPStatus.BAD_GATEWAY)
        return None

    async def _handle(
        self, client: asyncio.StreamReader, reply: asyncio.StreamWriter
    ) -> None:
        try:
            try:
                request = await _read_request(client)
            except _InvalidMessage:
                await _send_error(reply, HTTPStatus.BAD_REQUEST)
            else:
                connection = await self._connect(request, reply)
                if connection is not None:
                    origin, outgoing = connection
                    try:
                        if request.head is None:
                            await _tunnel(client, reply, origin, outgoing)
                            return
                        error = await _forward_http(
                            request, client, reply, origin, outgoing
                        )
                    finally:
                        outgoing.transport.abort()
                    if error is not None:
                        await _send_error(reply, error)

            # Send FIN after the response. Closing with unread upload data can reset the client before it reads the response.
            reply.write_eof()
            async with asyncio.timeout(_CLOSE_GRACE):
                while await client.read(_BUFFER_SIZE):
                    pass
        except OSError:
            pass
        finally:
            reply.close()
            try:
                with suppress(OSError):
                    await reply.wait_closed()
            finally:
                reply.transport.abort()

    async def _close_clients(self) -> None:
        clients = self._clients.copy()
        for writer in clients.values():
            writer.transport.abort()
        await _stop_tasks(*clients)
        await self._server.wait_closed()

    async def close(self) -> None:
        """Stop accepting clients and close all in-flight connections."""
        if self._shutdown is None:
            self._server.close()
            self._shutdown = asyncio.create_task(self._close_clients())
        await asyncio.shield(self._shutdown)


async def start_http_proxy(
    http_port: int, socks_port: int, phase: Callable[[], str]
) -> HttpProxy:
    """Bind the listener once, raising OSError if the port is unavailable."""
    proxy = HttpProxy(socks_port, phase)
    proxy._server = await asyncio.start_server(
        proxy._accept, _LOOPBACK, http_port, limit=_HEAD_LIMIT
    )
    proxy._port = proxy._server.sockets[0].getsockname()[1]
    return proxy
