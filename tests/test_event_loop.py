"""Tests for event loops without add_reader/add_writer.

The default event loop on Windows, ProactorEventLoop, does not implement
add_reader/add_writer, which AsyncioPahoClient needs. These tests need no MQTT
broker: a plain TCP server accepts the connection, which is enough for Paho to
open its socket and for the client to register it with the event loop.
"""

from __future__ import annotations

import asyncio
import sys
from collections.abc import AsyncIterator

import pytest

from asyncio_paho import AsyncioPahoClient

TIMEOUT = 5


@pytest.fixture
async def tcp_server_port() -> AsyncIterator[int]:
    """Port of a TCP server that accepts connections and never answers."""
    writers: list[asyncio.StreamWriter] = []

    async def handle(reader: asyncio.StreamReader, writer: asyncio.StreamWriter):
        writers.append(writer)
        await reader.read()
        # Also when the client closed the connection before teardown closed
        # the writers: Server.wait_closed() waits for all connections.
        writer.close()

    server = await asyncio.start_server(handle, "127.0.0.1", 0)
    yield server.sockets[0].getsockname()[1]
    for writer in writers:
        writer.close()
    server.close()
    await server.wait_closed()


def _raise_not_implemented(*args: object, **kwargs: object) -> None:
    raise NotImplementedError


async def test_loop_without_add_reader_gives_clear_error(
    tcp_server_port: int, monkeypatch: pytest.MonkeyPatch
) -> None:
    """asyncio_connect explains how to fix a loop without add_reader/add_writer.

    The test runs on SelectorEventLoop, also on Windows (see conftest.py), and
    removes its add_reader/add_writer, so that the ProactorEventLoop check in
    connect_async does not fail first.
    """
    loop = asyncio.get_running_loop()
    assert isinstance(loop, asyncio.SelectorEventLoop)
    # Like ProactorEventLoop, which inherits all four from AbstractEventLoop.
    for name in ("add_reader", "add_writer", "remove_reader", "remove_writer"):
        monkeypatch.setattr(loop, name, _raise_not_implemented)

    async with AsyncioPahoClient() as client:
        with pytest.raises(NotImplementedError, match="SelectorEventLoop"):
            await asyncio.wait_for(
                client.asyncio_connect("127.0.0.1", tcp_server_port), TIMEOUT
            )
    # Leaving the context (disconnect) must not raise again.


@pytest.mark.skipif(sys.platform != "win32", reason="ProactorEventLoop is Windows only")
@pytest.mark.proactor_loop
async def test_windows_proactor_loop_asyncio_connect(tcp_server_port: int) -> None:
    """asyncio_connect on the default Windows loop gives a clear error."""
    async with AsyncioPahoClient() as client:
        with pytest.raises(NotImplementedError, match="SelectorEventLoop"):
            await asyncio.wait_for(
                client.asyncio_connect("127.0.0.1", tcp_server_port), TIMEOUT
            )


@pytest.mark.skipif(sys.platform != "win32", reason="ProactorEventLoop is Windows only")
@pytest.mark.proactor_loop
async def test_windows_proactor_loop_connect_async(tcp_server_port: int) -> None:
    """connect_async on the default Windows loop fails at once, not in a task."""
    async with AsyncioPahoClient() as client:
        with pytest.raises(NotImplementedError, match="SelectorEventLoop"):
            client.connect_async("127.0.0.1", tcp_server_port)
