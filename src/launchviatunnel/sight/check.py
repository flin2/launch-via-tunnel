# SPDX-License-Identifier: GPL-3.0-or-later

import asyncio
import codecs
import re
import socket
import ssl
from argparse import Namespace
from collections.abc import AsyncIterator
from urllib.parse import quote, urlsplit

from .. import __version__, limits
from ..config import load_config
from ..errors import ActionError, Problem
from ..launch.ready import observe_ready_exit
from ..output import Report
from ..paths import Paths
from ..proxy import http
from ..proxy.socks import SocksError, open_socks_connection

_ANSWER_LIMIT = 64
_READ_SIZE = 4 * _ANSWER_LIMIT


class _ProbeError(Exception):
    def __init__(self, code: str, detail: str) -> None:
        self.code = code
        super().__init__(detail)


async def _response(
    reader: asyncio.StreamReader,
) -> tuple[int, bytes, list[tuple[bytes, bytes]]]:
    while True:
        start, fields = await http._head(reader)
        match = re.fullmatch(
            rb"(HTTP/1\.[01]) ([1-5][0-9]{2})(?: [\t -~\x80-\xff]*)?", start
        )
        if match is None:
            raise http._InvalidMessage
        version, code = match.groups()
        status = int(code)
        if status >= 200 or status == 101:
            return status, version, fields


async def _body_bytes(
    reader: asyncio.StreamReader, size: int | None
) -> AsyncIterator[bytes]:
    while size != 0:
        data = await reader.read(_READ_SIZE if size is None else min(_READ_SIZE, size))
        if not data:
            if size is None:
                return
            raise http._InvalidMessage
        if size is not None:
            size -= len(data)
        yield data


async def _chunked_body(reader: asyncio.StreamReader) -> AsyncIterator[bytes]:
    while True:
        line = await http._read_line(reader)
        match = http._CHUNK_LINE.fullmatch(line[:-2])
        if match is None:
            raise http._InvalidMessage
        size = int(match[1], 16)
        if size == 0:
            break
        async for data in _body_bytes(reader, size):
            size -= len(data)
            if size == 0 and await reader.readexactly(2) != b"\r\n":
                raise http._InvalidMessage
            yield data

    remaining = http._HEAD_LIMIT
    while (line := await http._read_line(reader)) != b"\r\n":
        remaining -= len(line)
        if remaining < 0:
            raise http._InvalidMessage
        http._field(line[:-2])


async def _answer(reader: asyncio.StreamReader) -> str:
    status, version, fields = await _response(reader)
    if not 200 <= status < 300:
        raise _ProbeError("request-failed", f"The origin returned HTTP {status}.")
    if status in (204, 205):
        return ""

    lengths = http._values(fields, b"content-length")
    encodings = http._values(fields, b"transfer-encoding")
    if encodings:
        if lengths or version == b"HTTP/1.0":
            raise http._InvalidMessage
        if http._transfer_encoding(encodings).lower() != b"chunked":
            raise _ProbeError("request-failed", "Unsupported HTTP transfer encoding.")
        body = _chunked_body(reader)
    else:
        size = http._content_length(lengths)[0] if lengths else None
        body = _body_bytes(reader, size)

    decoder = codecs.getincrementaldecoder("utf-8")(errors="replace")
    answer = ""
    async for data in body:
        answer += decoder.decode(data)
        if "\n" in answer or len(answer) >= _ANSWER_LIMIT:
            break
    else:
        answer += decoder.decode(b"", final=True)
    return answer.partition("\n")[0].rstrip("\r")[:_ANSWER_LIMIT]


async def _probe(listener: str, port: int, url: str, timeout: float) -> str:
    writer = None
    try:
        async with asyncio.timeout(timeout):
            target = urlsplit(url)
            assert target.hostname is not None
            host = target.hostname.encode("idna").decode("ascii")
            target_port = target.port or 443
            authority = f"[{host}]" if ":" in host else host
            if listener == "http":
                try:
                    reader, writer = await asyncio.open_connection(
                        "127.0.0.1", port, family=socket.AF_INET
                    )
                except OSError as error:
                    raise _ProbeError("listener-closed", str(error)) from error
                address = f"{authority}:{target_port}"
                writer.write(
                    f"CONNECT {address} HTTP/1.1\r\nHost: {address}\r\n\r\n".encode(
                        "ascii"
                    )
                )
                await writer.drain()
                status, _, _ = await _response(reader)
                if status != 200:
                    raise _ProbeError(
                        "proxy-refused", f"The HTTP listener returned HTTP {status}."
                    )
            else:
                try:
                    reader, writer = await open_socks_connection(
                        port, host, target_port
                    )
                except SocksError as error:
                    if error.code == "socks-port-refused":
                        code = "listener-closed"
                    elif error.code in {"socks-closed-early", "socks-io-error"}:
                        code = "request-failed"
                    else:
                        code = "socks-refused"
                    raise _ProbeError(code, error.reason) from error

            try:
                context = ssl.SSLContext(ssl.PROTOCOL_TLS_CLIENT)
                context.load_default_certs()
                await writer.start_tls(
                    context, server_hostname=host, ssl_handshake_timeout=timeout
                )
            except (OSError, ValueError) as error:
                detail = str(error) or "The TLS handshake ended unexpectedly."
                raise _ProbeError("tls-failed", detail) from error

            path = quote(target.path or "/", safe="/%!$&'()*+,;=:@")
            if "?" in url.partition("#")[0]:
                path += "?" + quote(target.query, safe="/?%!$&'()*+,;=:@")
            host_header = (
                authority if target.port is None else f"{authority}:{target_port}"
            )
            writer.write(
                f"GET {path} HTTP/1.1\r\nHost: {host_header}\r\n"
                f"User-Agent: launchviatunnel/{__version__}\r\n"
                "Connection: close\r\nAccept-Encoding: identity\r\n\r\n".encode("ascii")
            )
            await writer.drain()
            return await _answer(reader)
    except TimeoutError as error:
        raise _ProbeError(
            "timed-out", f"The request exceeded {timeout:g} seconds."
        ) from error
    except (http._InvalidMessage, asyncio.IncompleteReadError) as error:
        raise _ProbeError(
            "request-failed", "Invalid or incomplete HTTP response."
        ) from error
    except (OSError, ValueError) as error:
        detail = str(error) or "The connection closed before the response was read."
        raise _ProbeError("request-failed", detail) from error
    finally:
        if writer is not None:
            writer.transport.abort()


def _fix(paths: Paths, name: str, code: str) -> str:
    if code == "listener-closed":
        return f"lvt proxy restart {name}"
    if code == "tls-failed":
        return (
            "Check the HTTPS origin's certificate and Python's local trust store, "
            "including SSL_CERT_FILE if set."
        )
    if code == "request-failed":
        return "Check the configured HTTPS URL and its origin."
    return f"Check the service log at {paths.exit_log(name)}."


async def _check_exits(paths: Paths, requested: str | None) -> Report:
    config = load_config(paths.config)
    exits = (
        config.exits
        if requested is None
        else {requested: config.require_exit(requested)}
    )
    problems = []
    lines = []
    rows = []
    for name, configured in exits.items():
        listeners: list[dict[str, str | int | None]] = []
        rows.append({"exit": name, "url": config.check_url, "listeners": listeners})
        try:
            state = observe_ready_exit(paths, name, configured)
        except ActionError as error:
            problems.extend(error.problems)
            continue
        for listener, port in (
            ("http", state["http_port"]),
            ("socks", state["socks_port"]),
        ):
            label = f"{name} {listener.upper()} ({port})"
            try:
                answer = await _probe(
                    listener, port, config.check_url, limits.seconds("check_request")
                )
            except _ProbeError as error:
                detail = str(error)
                problems.append(
                    Problem(
                        error.code, f"{label}: {detail}", _fix(paths, name, error.code)
                    )
                )
                result, answer = "fail", None
            else:
                result, detail = "ok", None
                lines.append(f"{label}: {answer}\n")
            listeners.append(
                {
                    "listener": listener,
                    "port": port,
                    "result": result,
                    "answer": answer,
                    "detail": detail,
                }
            )

    return Report(
        int(bool(problems)), {"exits": rows}, tuple(problems), stdout="".join(lines)
    )


def proxy_check(args: Namespace, paths: Paths) -> Report:
    return asyncio.run(_check_exits(paths, args.exit))
