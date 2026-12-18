# SPDX-License-Identifier: GPL-3.0-or-later

import asyncio
import http.client
import ssl
from contextlib import asynccontextmanager, suppress

import pytest
from standins import Unavailable

from launchviatunnel.proxy.http import start_http_proxy

LOOPBACK = "127.0.0.1"
END = b"\r\n\r\n"
OK = b"HTTP/1.1 200 OK\r\nContent-Length: 2\r\n\r\nok"


@pytest.fixture
def socks_port(standins):
    forward = standins.start(["ssh", "-D", f"{LOOPBACK}:0", "fixture"])
    return standins.wait_for(lambda state: state["listeners"].get(str(forward.pid)))


@asynccontextmanager
async def _proxy(socks_port, phase=lambda: "up"):
    async with asyncio.timeout(8):
        proxy = await start_http_proxy(0, socks_port, phase)
        try:
            yield proxy
        finally:
            await proxy.close()


@asynccontextmanager
async def _client(port):
    reader, writer = await asyncio.open_connection(LOOPBACK, port)
    try:
        yield reader, writer
    finally:
        writer.close()
        with suppress(OSError):
            await writer.wait_closed()


@asynccontextmanager
async def _origin(handler):
    async def handle(reader, writer):
        try:
            await handler(reader, writer)
        finally:
            writer.close()
            await writer.wait_closed()

    async with (
        asyncio.timeout(8),
        asyncio.TaskGroup() as group,
        await asyncio.start_server(
            lambda reader, writer: group.create_task(handle(reader, writer)),
            LOOPBACK,
            0,
        ) as server,
    ):
        yield server.sockets[0].getsockname()[1]


def _plain(port, path="/", *, host="origin.test", method="GET", fields=b""):
    return (
        f"{method} http://{host}:{port}{path} HTTP/1.1\r\nHost: {host}:{port}\r\n".encode()
        + fields
        + b"\r\n"
    )


def _connect(port, host="origin.test"):
    return f"CONNECT {host}:{port} HTTP/1.1\r\nHost: {host}:{port}\r\n\r\n".encode()


async def _exchange(port, request):
    async with _client(port) as (reader, writer):
        writer.write(request)
        await writer.drain()
        return await reader.read()


@pytest.mark.parametrize("second_after_response", [False, True])
@pytest.mark.parametrize(
    "framing", [b"", b"Content-Length: 3\r\n", b"Transfer-Encoding: chunked\r\n"]
)
def test_only_first_request_reaches_origin(
    standins, socks_port, http_origin, second_after_response, framing
):
    seen = []
    chunked = framing.startswith(b"Transfer-Encoding")
    body = b"one" if framing else b""
    if chunked:
        body = b'3;name="x,y"\r\none\r\n0\r\nX-Checksum: example\r\n\r\n'
    response_read = asyncio.Event()

    async def receive(reader, writer):
        seen.append(await reader.readuntil(END))
        seen.append(await reader.readexactly(len(body)))
        writer.write(OK)
        await writer.drain()
        if second_after_response:
            await response_read.wait()
        writer.write_eof()
        seen.append(await reader.read())

    async def check():
        async with (
            _origin(receive) as target,
            _proxy(socks_port) as proxy,
            _client(proxy.port) as (reader, writer),
        ):
            second = _plain(http_origin.port, "/second")
            method = "POST" if framing else "GET"
            first = _plain(target, "/first", method=method, fields=framing) + body
            writer.write(first if second_after_response else first + second)
            await writer.drain()
            head = await reader.readuntil(END)
            assert head.startswith(b"HTTP/1.1 200 ")
            assert b"Connection: close\r\n" in head
            assert await reader.readexactly(2) == b"ok"
            if second_after_response:
                writer.write(second)
                await writer.drain()
                response_read.set()
            assert await reader.read() == b""
        return target

    target = asyncio.run(check())
    assert seen == [
        b"".join(
            (
                (b"POST" if framing else b"GET") + b" /first HTTP/1.1\r\n",
                b"Connection: close\r\n",
                f"Host: origin.test:{target}\r\n".encode(),
                framing,
                b"\r\n",
            )
        ),
        body,
        b"",
    ]
    assert http_origin.requests == []
    assert standins.state.read()["socks_requests"] == [
        {"kind": "domain", "address": "origin.test", "port": target}
    ]


def _http_request(proxy_port, target, body=None):
    client = http.client.HTTPConnection(LOOPBACK, proxy_port, timeout=5)
    try:
        client.request("GET" if body is None else "POST", target, body=body)
        response = client.getresponse()
        return response.status, response.read()
    finally:
        client.close()


def test_forwards_visible_path_and_query_verbatim(socks_port, http_origin):
    path = "/items/[sale]?filter[name]=x&v=a|b&discount=50%&encoded=%2F"

    async def check():
        async with _proxy(socks_port) as proxy:
            target = f"http://origin.test:{http_origin.port}{path}"
            status, _ = await asyncio.to_thread(_http_request, proxy.port, target)
            assert status == 200

    asyncio.run(check())
    assert http_origin.requests[0]["path"] == path


@pytest.mark.parametrize("phase", ["waiting", "up"])
def test_client_receives_final_response_during_large_upload(socks_port, phase):
    async def refuse(reader, writer):
        await reader.readuntil(END)
        writer.write(b"HTTP/1.1 413 Content Too Large\r\nContent-Length: 3\r\n\r\nno!")
        writer.write_eof()
        while await reader.read(65536):
            pass

    async def check():
        async with (
            _origin(refuse) as origin,
            _proxy(socks_port, lambda: phase) as proxy,
        ):
            target = f"http://origin.test:{origin}/upload"
            return await asyncio.to_thread(
                _http_request, proxy.port, target, bytes(16 << 20)
            )

    expected = (503, b"") if phase == "waiting" else (413, b"no!")
    assert asyncio.run(check()) == expected


def test_rebuilds_host_and_removes_hop_fields(standins, socks_port, http_origin):
    request = (
        f"GET http://origin.test:{http_origin.port}?x=%2F HTTP/1.1\r\n"
        "Host: conflicting.test:80\r\n"
        "Connection: keep-alive, Upgrade, hOsT, X-Private\r\n"
        "Proxy-Connection: keep-alive\r\nProxy-Authorization: example-token\r\n"
        "Upgrade: websocket\r\nX-Private: hop\r\nX-End: stays\r\n\r\n"
    ).encode()

    async def check():
        async with _proxy(socks_port) as proxy:
            assert (await _exchange(proxy.port, request)).startswith(b"HTTP/1.1 200 ")

    asyncio.run(check())
    assert http_origin.requests[0]["path"] == "/?x=%2F"
    assert http_origin.requests[0]["headers"] == {
        "Connection": "close",
        "Host": f"origin.test:{http_origin.port}",
        "X-End": "stays",
    }
    assert standins.state.read()["socks_requests"][0]["address"] == "origin.test"


def test_upload_waits_for_continue_and_relays_interim_heads(socks_port):
    async def receive(reader, writer):
        request = await reader.readuntil(END)
        assert b"Expect: 100-continue\r\n" in request
        writer.write(b"HTTP/1.1 103 Early Hints\r\nLink: </asset>\r\n\r\n")
        writer.write(b"HTTP/1.1 100 Continue\r\n\r\n")
        await writer.drain()
        assert await reader.readexactly(4) == b"data"
        writer.write(OK)

    async def check():
        async with (
            _origin(receive) as target,
            _proxy(socks_port) as proxy,
            _client(proxy.port) as (reader, writer),
        ):
            writer.write(
                _plain(
                    target,
                    method="POST",
                    fields=b"Content-Length: 4\r\nExpect: 100-continue\r\n",
                )
            )
            assert (await reader.readuntil(END)).startswith(b"HTTP/1.1 103 ")
            assert await reader.readuntil(END) == b"HTTP/1.1 100 Continue\r\n\r\n"
            writer.write(b"data")
            assert (await reader.read()).endswith(b"Connection: close\r\n\r\nok")

    asyncio.run(check())


@pytest.mark.parametrize("mode", ["silent", "partial", "informational"])
def test_response_header_timeout_closes_origin(socks_port, monkeypatch, mode):
    monkeypatch.setenv("LAUNCHVIATUNNEL_LIMIT_RESPONSE_HEADER", "0.3")
    interim = b"HTTP/1.1 103 Early Hints\r\n\r\n"
    closed = asyncio.Event()

    async def receive(reader, writer):
        await reader.readuntil(END)
        if mode == "informational":
            while True:
                writer.write(interim)
                try:
                    async with asyncio.timeout(0.05):
                        assert await reader.read(1) == b""
                    break
                except TimeoutError:
                    continue
        else:
            if mode == "partial":
                writer.write(b"HTTP/1.1 200 OK\r\n")
            assert await reader.read() == b""
        closed.set()

    async def check():
        async with (
            _origin(receive) as target,
            _proxy(socks_port) as proxy,
            _client(proxy.port) as (reader, writer),
            asyncio.timeout(2),
        ):
            writer.write(_plain(target, method="POST", fields=b"Content-Length: 5\r\n"))
            response = await reader.read()
            if mode == "informational":
                assert response.startswith(interim)
            assert response.endswith(
                b"HTTP/1.1 504 Gateway Timeout\r\nConnection: close\r\nContent-Length: 0\r\n\r\n"
            )
            await closed.wait()

    asyncio.run(check())


@pytest.mark.parametrize("tunnel", [False, True])
def test_response_header_timeout_excludes_body_and_tunnel(
    socks_port, monkeypatch, tunnel
):
    monkeypatch.setenv("LAUNCHVIATUNNEL_LIMIT_RESPONSE_HEADER", "0.25")
    release_body = asyncio.Event()

    async def receive(reader, writer):
        if tunnel:
            assert await reader.readexactly(4) == b"ping"
        else:
            await reader.readuntil(END)
            writer.write(b"HTTP/1.1 200 OK\r\nContent-Length: 4\r\n\r\n")
            await release_body.wait()
        writer.write(b"pong")

    async def check():
        async with (
            _origin(receive) as target,
            _proxy(socks_port) as proxy,
            _client(proxy.port) as (reader, writer),
        ):
            writer.write(_connect(target) if tunnel else _plain(target))
            assert (await reader.readuntil(END)).startswith(b"HTTP/1.1 200 ")
            await asyncio.sleep(0.5)
            if tunnel:
                writer.write(b"ping")
            release_body.set()
            assert await reader.read() == b"pong"

    asyncio.run(check())


@pytest.mark.parametrize("stop_upload", [False, True])
def test_early_final_response_does_not_wait_for_upload(socks_port, stop_upload):
    send_response_body = asyncio.Event()

    async def receive(reader, writer):
        await reader.readuntil(END)
        assert await reader.readexactly(4) == b"data"
        writer.write(b"HTTP/1.1 413 Content Too Large\r\nContent-Length: 3\r\n\r\n")
        await writer.drain()
        await send_response_body.wait()
        writer.write(b"no!")

    async def check():
        async with (
            _origin(receive) as target,
            _proxy(socks_port) as proxy,
            _client(proxy.port) as (reader, writer),
        ):
            writer.write(
                _plain(target, method="POST", fields=b"Content-Length: 50000\r\n")
                + b"data"
            )
            head = await reader.readuntil(END)
            assert head.startswith(b"HTTP/1.1 413 ")
            assert b"Connection: close\r\n" in head
            if stop_upload:
                writer.write_eof()
            send_response_body.set()
            assert await reader.read() == b"no!"

    asyncio.run(check())


def test_large_upload_and_download_are_byte_identical(standins, socks_port):
    upload = bytes(range(256)) * 4096
    download = upload[::-1]
    origin = standins.origin(response=download)

    async def check():
        async with _proxy(socks_port) as proxy:
            result = await _exchange(
                proxy.port,
                _plain(
                    origin.port,
                    method="PUT",
                    fields=f"Content-Length: {len(upload)}\r\nConnection: Content-Length\r\n".encode(),
                )
                + upload,
            )
            assert result.split(END, 1)[1] == download

    asyncio.run(check())
    recorded = origin.requests[0]
    assert recorded["body"].encode(errors="surrogateescape") == upload
    assert recorded["headers"]["Content-Length"] == str(len(upload))


@pytest.mark.parametrize("client_closes", [False, True])
def test_connect_closes_both_sides_on_first_eof(socks_port, client_closes):
    closed = asyncio.Event()

    async def receive(reader, writer):
        assert await reader.readexactly(11) == b"from client"
        writer.write(b"from origin")
        await writer.drain()
        if not client_closes:
            writer.write_eof()
        assert await reader.read() == b""
        closed.set()

    async def check():
        async with (
            _origin(receive) as target,
            _proxy(socks_port) as proxy,
            _client(proxy.port) as (reader, writer),
        ):
            writer.write(_connect(target) + b"from client")
            assert (await reader.readuntil(END)).startswith(b"HTTP/1.1 200 ")
            assert await reader.readexactly(11) == b"from origin"
            if client_closes:
                writer.write_eof()
            assert await reader.read() == b""
            await closed.wait()

    asyncio.run(check())


@pytest.mark.parametrize("tunnel", [False, True])
def test_ipv6_literal(standins, socks_port, tunnel):
    try:
        origin = standins.origin(ipv6=True)
    except Unavailable as error:
        pytest.skip(str(error))

    async def check():
        async with _proxy(socks_port) as proxy:
            if tunnel:
                async with _client(proxy.port) as (reader, writer):
                    writer.write(_connect(origin.port, "[::1]"))
                    assert (await reader.readuntil(END)).startswith(b"HTTP/1.1 200 ")
                    writer.write(b"GET /v6 HTTP/1.1\r\nHost: [::1]\r\n\r\n")
                    response = await reader.read()
            else:
                response = await _exchange(
                    proxy.port, _plain(origin.port, "/v6", host="[::1]")
                )
            assert response.startswith(b"HTTP/1.1 200 ")

    asyncio.run(check())
    assert origin.requests[0]["path"] == "/v6"
    assert standins.state.read()["socks_requests"] == [
        {"kind": "ipv6", "address": "::1", "port": origin.port}
    ]


def test_connect_to_https_with_unresolved_name(standins, socks_port, https_origin):
    async def check():
        async with (
            _proxy(socks_port) as proxy,
            _client(proxy.port) as (reader, writer),
        ):
            writer.write(_connect(https_origin.port))
            head = await reader.readuntil(END)
            assert head.startswith(b"HTTP/1.1 200 ")
            assert b"Content-Length" not in head
            context = ssl.create_default_context(cafile=https_origin.cert)
            await writer.start_tls(context, server_hostname="origin.test")
            writer.write(b"GET /private HTTP/1.1\r\nHost: origin.test\r\n\r\n")
            assert (await reader.read()).startswith(b"HTTP/1.1 200 ")

    asyncio.run(check())
    assert https_origin.requests[0]["path"] == "/private"
    assert standins.state.read()["socks_requests"] == [
        {"kind": "domain", "address": "origin.test", "port": https_origin.port}
    ]


@pytest.mark.parametrize(
    "request_bytes",
    [
        b"GET / HTTP/1.1\r\nHost: origin.test\r\n\r\n",
        b"GET https://origin.test/ HTTP/1.1\r\nHost: origin.test\r\n\r\n",
        b"CONNECT ::1:80 HTTP/1.1\r\nHost: [::1]\r\n\r\n",
        b"CONNECT origin.test HTTP/1.1\r\nHost: origin.test\r\n\r\n",
        b"GET http://origin.test/ HTTP/1.1\r\n\r\n",
        b"GET http://origin.test/ HTTP/1.1\r\nHost: origin.test\r\nHost: other.test\r\n\r\n",
        b"GET http://user@origin.test/ HTTP/1.1\r\nHost: origin.test\r\n\r\n",
        b"GET http://origin.test/#fragment HTTP/1.1\r\nHost: origin.test\r\n\r\n",
        b"GET http://[not-ip]/ HTTP/1.1\r\nHost: origin.test\r\n\r\n",
        _plain(80, "/raw space"),
        _plain(80, "/raw\tcontrol"),
        _plain(80, "/raw\x7f"),
        _plain(80, fields=b"X-Large: " + b"x" * (65 * 1024) + b"\r\n"),
        _plain(80, fields=b"Content-Length: 0\r\nTransfer-Encoding: chunked\r\n"),
        _plain(80, fields=b"Content-Length: -1\r\n"),
        _plain(80, fields=b"Content-Length: 1, 2\r\n"),
        _plain(80, fields=b"Content-Length : 0\r\n"),
        _plain(80, fields=b"Transfer-Encoding: chunked, gzip\r\n"),
        _plain(80, fields=b"Transfer-Encoding: gzip\r\n"),
    ],
)
def test_invalid_request_is_rejected_before_socks(standins, socks_port, request_bytes):
    async def check():
        async with _proxy(socks_port) as proxy:
            assert (await _exchange(proxy.port, request_bytes)).startswith(
                b"HTTP/1.1 400 "
            )

    asyncio.run(check())
    assert not standins.state.read().get("socks_requests")


def test_accepts_head_at_size_limit_and_defaults_to_port_80(standins, socks_port):
    prefix = b"GET http://origin.test/ HTTP/1.1\r\nHost: origin.test\r\nX-Fill: "
    request = prefix + b"x" * ((64 * 1024) - len(prefix) - len(END)) + END
    standins.state.update("socks", mode="refuse")

    async def check():
        async with _proxy(socks_port) as proxy:
            assert (await _exchange(proxy.port, request)).startswith(b"HTTP/1.1 502 ")

    asyncio.run(check())
    assert standins.state.read()["socks_requests"] == [
        {"kind": "domain", "address": "origin.test", "port": 80}
    ]


def test_preserves_chunked_upload_and_trailers(standins, socks_port, http_origin):
    body = b'3;name="x,y"\r\none\r\n3\r\ntwo\r\n0\r\nX-Checksum: example\r\n\r\n'
    request = _plain(
        http_origin.port,
        method="POST",
        fields=b"Connection: transfer-encoding\r\nTransfer-Encoding: chunked\r\n",
    )

    async def check():
        async with _proxy(socks_port) as proxy:
            assert (await _exchange(proxy.port, request + body)).startswith(
                b"HTTP/1.1 200 "
            )

    asyncio.run(check())
    assert http_origin.requests[0]["headers"]["Transfer-Encoding"] == "chunked"
    assert http_origin.requests[0]["body"] == "onetwo"


@pytest.mark.parametrize(
    "body,forwarded", [(b"+3\r\nabc\r\n", b""), (b"3\r\nabcXX", b"3\r\nabc")]
)
def test_invalid_chunk_framing_is_never_forwarded(socks_port, body, forwarded):
    seen = []

    async def receive(reader, writer):
        await reader.readuntil(END)
        seen.append(await reader.read())

    async def check():
        async with _origin(receive) as target, _proxy(socks_port) as proxy:
            request = _plain(
                target, method="POST", fields=b"Transfer-Encoding: chunked\r\n"
            )
            result = await _exchange(proxy.port, request + body)
            assert result.startswith(b"HTTP/1.1 400 ")

    asyncio.run(check())
    assert seen == [forwarded]


def test_unrequested_upgrade_from_origin_is_bad_gateway(socks_port):
    async def receive(reader, writer):
        head = await reader.readuntil(END)
        assert b"Upgrade:" not in head
        assert b"Connection: close\r\n" in head
        writer.write(
            b"HTTP/1.1 101 Switching Protocols\r\nUpgrade: websocket\r\n\r\nopaque"
        )

    async def check():
        async with _origin(receive) as target, _proxy(socks_port) as proxy:
            result = await _exchange(
                proxy.port,
                _plain(target, fields=b"Connection: Upgrade\r\nUpgrade: websocket\r\n"),
            )
            assert result.startswith(b"HTTP/1.1 502 ")
            assert b"opaque" not in result

    asyncio.run(check())


def test_unavailable_then_up_on_same_listener(standins, socks_port, http_origin):
    phase = "waiting"

    async def check():
        nonlocal phase
        async with _proxy(socks_port, lambda: phase) as proxy:
            for request in (_plain(http_origin.port), _connect(http_origin.port)):
                result = await _exchange(proxy.port, request)
                assert result.startswith(b"HTTP/1.1 503 ")
                assert b"Connection: close\r\n" in result
            assert not standins.state.read().get("socks_requests")
            phase = "up"
            assert (await _exchange(proxy.port, _plain(http_origin.port))).startswith(
                b"HTTP/1.1 200 "
            )

    asyncio.run(check())


@pytest.mark.parametrize(
    "mode,diagnostic", [("refuse", "socks-connection-refused"), ("stall", "timed out")]
)
def test_socks_failure_logged_as_bad_gateway(
    standins, socks_port, monkeypatch, caplog, mode, diagnostic
):
    standins.state.update("socks", mode=mode)
    monkeypatch.setenv(
        "LAUNCHVIATUNNEL_LIMIT_CONNECT", "0.15" if mode == "stall" else "3"
    )

    async def check():
        async with _proxy(socks_port) as proxy:
            assert (await _exchange(proxy.port, _connect(80))).startswith(
                b"HTTP/1.1 502 "
            )

    asyncio.run(check())
    assert diagnostic in caplog.text


def test_binds_only_loopback_and_fails_on_port_collision(socks_port):
    async def check():
        async with _proxy(socks_port) as proxy:
            assert [sock.getsockname()[0] for sock in proxy._server.sockets] == [
                LOOPBACK
            ]
            with pytest.raises(OSError):
                await start_http_proxy(proxy.port, socks_port, lambda: "up")

    asyncio.run(check())


def test_listener_shutdown_cleans_up_active_connections(socks_port):
    origin_closed = asyncio.Event()

    async def receive(reader, writer):
        assert await reader.read() == b""
        origin_closed.set()

    async def check():
        before = asyncio.all_tasks()
        async with (
            _origin(receive) as target,
            _proxy(socks_port) as proxy,
            _client(proxy.port) as (reader, writer),
            _client(proxy.port) as (idle, _),
        ):
            writer.write(_connect(target))
            assert (await reader.readuntil(END)).startswith(b"HTTP/1.1 200 ")
            await proxy.close()
            assert await reader.read() == b""
            assert await idle.read() == b""
            await origin_closed.wait()
        assert asyncio.all_tasks() == before

    asyncio.run(check())
