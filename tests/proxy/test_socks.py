# SPDX-License-Identifier: GPL-3.0-or-later

import asyncio
import socket
from contextlib import asynccontextmanager

import pytest
from standins import Unavailable

from launchviatunnel.proxy import SocksError, open_socks_connection

LOOPBACK = "127.0.0.1"
GREETING = b"\x05\x01\x00"
DESTINATION = "origin.test"
REQUEST = b"\x05\x01\x00\x03\x0borigin.test\x01\xbb"
IPV4_BOUND = b"\x01" + bytes(4)


@pytest.fixture
def socks_port(standins):
    forward = standins.start(["ssh", "-D", f"{LOOPBACK}:0", "fixture"])
    return standins.wait_for(lambda state: state["listeners"].get(str(forward.pid)))


@pytest.mark.parametrize(
    "host,kind,address",
    [
        ("origin.test", "domain", "origin.test"),
        ("127.0.0.1", "ipv4", "127.0.0.1"),
        ("[::1]", "ipv6", "::1"),
        ("::1", "ipv6", "::1"),
    ],
)
def test_relay_reaches_origin(standins, socks_port, host, kind, address):
    try:
        origin = standins.origin(ipv6=kind == "ipv6")
    except Unavailable as error:
        pytest.skip(str(error))

    async def fetch():
        async with asyncio.timeout(5):
            reader, writer = await open_socks_connection(socks_port, host, origin.port)
            try:
                writer.write(
                    f"GET /via-socks HTTP/1.1\r\nHost: {host}\r\nConnection: close\r\n\r\n".encode()
                )
                await writer.drain()
                return await reader.read()
            finally:
                writer.close()
                await writer.wait_closed()

    response = asyncio.run(fetch())
    assert response.startswith(b"HTTP/1.1 200 ")
    assert response.endswith(b"\r\n\r\nhello from the origin\n")
    assert origin.requests[0]["path"] == "/via-socks"
    assert standins.state.read()["socks_requests"] == [
        {"kind": kind, "address": address, "port": origin.port}
    ]


def test_relay_refuses_destination(standins, socks_port):
    standins.state.update("socks", mode="refuse")
    with pytest.raises(SocksError, match="destination refused") as failure:
        asyncio.run(
            asyncio.wait_for(open_socks_connection(socks_port, DESTINATION, 443), 5)
        )
    assert failure.value.code == "socks-connection-refused"


def test_closed_port():
    with socket.socket() as reservation:
        reservation.bind((LOOPBACK, 0))
        port = reservation.getsockname()[1]
    with pytest.raises(SocksError) as failure:
        asyncio.run(asyncio.wait_for(open_socks_connection(port, DESTINATION, 443), 5))
    assert failure.value.code == "socks-port-refused"
    assert str(port) in failure.value.reason


@asynccontextmanager
async def _scripted_relay(handler):
    connection = asyncio.get_running_loop().create_future()

    def accepted(reader, writer):
        connection.set_result((reader, writer))

    async def serve():
        reader, writer = await connection
        try:
            await handler(reader, writer)
        finally:
            writer.close()
            await writer.wait_closed()

    async with (
        asyncio.timeout(5),
        await asyncio.start_server(accepted, LOOPBACK, 0) as server,
        asyncio.TaskGroup() as group,
    ):
        group.create_task(serve())
        yield server.sockets[0].getsockname()[1]


async def _read_request(reader, writer, request=REQUEST):
    assert await reader.readexactly(3) == GREETING
    writer.write(b"\x05\x00")
    assert await reader.readexactly(len(request)) == request


@pytest.mark.parametrize(
    "reply,code,message",
    [
        (1, "socks-server-failure", "general failure"),
        (2, "socks-ruleset-denied", "rules denied"),
        (3, "socks-network-unreachable", "network is unreachable"),
        (4, "socks-host-unreachable", "host is unreachable"),
        (5, "socks-connection-refused", "destination refused"),
        (6, "socks-ttl-expired", "time to live expired"),
        (7, "socks-command-unsupported", "does not support CONNECT"),
        (8, "socks-address-type-unsupported", "does not support the address type"),
        (9, "socks-unknown-reply", "0x09"),
    ],
)
def test_reply_failure(reply, code, message):
    async def handler(reader, writer):
        await _read_request(reader, writer)
        writer.write(bytes((5, reply, 0)) + IPV4_BOUND + bytes(2))
        assert await reader.read() == b""

    async def scenario():
        async with _scripted_relay(handler) as port:
            with pytest.raises(SocksError, match=message) as failure:
                await open_socks_connection(port, DESTINATION, 443)
            assert failure.value.code == code

    asyncio.run(scenario())


@pytest.mark.parametrize(
    "bound",
    [IPV4_BOUND, b"\x03\x0brelay.local", b"\x04" + bytes(16)],
    ids=["ipv4", "domain", "ipv6"],
)
def test_reply_discards_bound_address_and_port(bound):
    async def handler(reader, writer):
        await _read_request(reader, writer)
        writer.write(b"\x05\x00\x00" + bound + b"\x12\x34payload")
        assert await reader.read() == b""

    async def scenario():
        async with _scripted_relay(handler) as port:
            reader, writer = await open_socks_connection(port, DESTINATION, 443)
            try:
                assert await reader.readexactly(7) == b"payload"
            finally:
                writer.close()
                await writer.wait_closed()

    asyncio.run(scenario())


@pytest.mark.parametrize(
    "response,code",
    [
        (b"\x05\xff", "socks-method-refused"),
        (b"\x05\x02", "socks-method-refused"),
        (b"\x04\x00", "socks-invalid-reply"),
        (b"", "socks-closed-early"),
        (b"\x05", "socks-closed-early"),
    ],
)
def test_greeting_failure(response, code):
    async def handler(reader, writer):
        assert await reader.readexactly(3) == GREETING
        writer.write(response)
        await writer.drain()
        if len(response) == 2:
            assert await reader.read() == b""

    async def scenario():
        async with _scripted_relay(handler) as port:
            with pytest.raises(SocksError) as failure:
                await open_socks_connection(port, DESTINATION, 443)
            assert failure.value.code == code

    asyncio.run(scenario())


@pytest.mark.parametrize(
    "response,code",
    [
        (b"\x05\x00\x00", "socks-closed-early"),
        (b"\x05\x00\x00\x01\x7f", "socks-closed-early"),
        (b"\x05\x00\x00\x03", "socks-closed-early"),
        (b"\x05\x00\x00\x04" + bytes(17), "socks-closed-early"),
        (b"\x05\x00\x01\x01", "socks-invalid-reply"),
        (b"\x05\x00\x00\x02", "socks-invalid-reply"),
        (b"\x05\x00\x00\x03\x00", "socks-invalid-reply"),
    ],
)
def test_bad_connect_reply(response, code):
    async def handler(reader, writer):
        await _read_request(reader, writer)
        writer.write(response)
        await writer.drain()

    async def scenario():
        async with _scripted_relay(handler) as port:
            with pytest.raises(SocksError) as failure:
                await open_socks_connection(port, DESTINATION, 443)
            assert failure.value.code == code

    asyncio.run(scenario())


@pytest.mark.parametrize("during_connect", [False, True], ids=["greeting", "connect"])
def test_cancellation_closes_relay_socket(during_connect):
    async def scenario():
        waiting = asyncio.Event()

        async def handler(reader, writer):
            if during_connect:
                await _read_request(reader, writer)
            else:
                assert await reader.readexactly(3) == GREETING
            # Withhold the reply so cancellation cannot leave unread bytes at the client.
            waiting.set()
            assert await reader.read() == b""

        async with _scripted_relay(handler) as port, asyncio.TaskGroup() as group:
            client = group.create_task(open_socks_connection(port, DESTINATION, 443))
            await waiting.wait()
            client.cancel()
            with pytest.raises(asyncio.CancelledError):
                await client

    asyncio.run(scenario())


@pytest.mark.parametrize(
    "name,wire_name", [("a" * 255, b"a" * 255), ("bücher.test", b"xn--bcher-kva.test")]
)
def test_domain_wire_encoding(name, wire_name):
    async def handler(reader, writer):
        request = (
            b"\x05\x01\x00\x03" + bytes((len(wire_name),)) + wire_name + b"\x01\xbb"
        )
        await _read_request(reader, writer, request)
        writer.write(b"\x05\x00\x00" + IPV4_BOUND + bytes(2))
        assert await reader.read() == b""

    async def scenario():
        async with _scripted_relay(handler) as port:
            _, writer = await open_socks_connection(port, name, 443)
            writer.close()
            await writer.wait_closed()

    asyncio.run(scenario())


@pytest.mark.parametrize(
    "host,port",
    [
        ("a" * 256, 443),
        ("", 443),
        ("[::1", 443),
        ("::1%loopback", 443),
        ("origin.test", 65536),
    ],
)
def test_invalid_destination(host, port):
    with pytest.raises(SocksError) as failure:
        asyncio.run(open_socks_connection(1, host, port))
    assert failure.value.code == "socks-invalid-target"
