"""AsyncioPahoClient over websockets, against the test broker."""

from __future__ import annotations

import asyncio
import gc
from typing import Any

import paho.mqtt.client as paho
import pytest

from asyncio_paho import AsyncioPahoClient

from .broker_config import MQTT_HOST, MQTT_PORT, MQTT_PORT_WS
from .helpers import _topic, _wait_until
from .proxy import ThreadedProxy

# Paho does the websocket handshake with blocking calls on the event loop, so a
# proxy on the test's own event loop could not answer it: the tests that need a
# proxy use one that runs in a thread.

# Paho 1.6.1 does not close the socket when the websocket handshake fails, and
# leaves it to the garbage collector. The tests that make the handshake fail
# collect it themselves, while the warning is ignored.
_IGNORE_HANDSHAKE_SOCKET = pytest.mark.filterwarnings(
    "ignore:unclosed <socket:ResourceWarning"
)


def _websocket_client(**kwargs: Any) -> AsyncioPahoClient:
    return AsyncioPahoClient(transport="websockets", **kwargs)


def _collect_messages(client: AsyncioPahoClient) -> list[bytes]:
    """Return a list that gets the payload of each message the client gets."""
    received: list[bytes] = []

    async def on_message(_client: Any, _userdata: Any, msg: Any) -> None:
        received.append(msg.payload)

    client.asyncio_listeners.add_on_message(on_message)
    return received


@pytest.mark.asyncio
@pytest.mark.broker
@pytest.mark.parametrize("protocol", [paho.MQTTv311, paho.MQTTv5])
@pytest.mark.parametrize("qos", [0, 1, 2])
async def test_publish_and_subscribe_over_websockets(protocol, qos):
    """A message published over websockets comes back to the subscriber."""
    topic = _topic()
    received: asyncio.Future[paho.MQTTMessage] = (
        asyncio.get_running_loop().create_future()
    )

    async def on_message(_client: Any, _userdata: Any, msg: Any) -> None:
        received.set_result(msg)

    async with _websocket_client(protocol=protocol) as client:
        client.asyncio_listeners.add_on_message(on_message)
        await client.asyncio_connect(MQTT_HOST, MQTT_PORT_WS)
        await client.asyncio_subscribe(topic, qos=2)
        await asyncio.wait_for(
            client.asyncio_publish(topic, b"over websockets", qos=qos), 5
        )
        msg = await asyncio.wait_for(received, 5)
    assert msg.payload == b"over websockets"
    assert msg.qos == qos


@pytest.mark.asyncio
@pytest.mark.broker
async def test_reconnect_over_websockets_after_lost_connection():
    """The client reconnects over websockets and subscribes again."""
    topic = _topic()
    proxy = ThreadedProxy(MQTT_HOST, MQTT_PORT_WS)
    connects: list[int] = []

    async def on_connect(client: Any, _userdata: Any, _flags: Any, rc: int) -> None:
        await client.asyncio_subscribe(topic, qos=1)
        connects.append(rc)

    try:
        proxy.start()
        async with _websocket_client() as client:
            client.reconnect_delay_set(0, 1)
            client.asyncio_listeners.add_on_connect(on_connect)
            received = _collect_messages(client)
            await client.asyncio_connect(proxy.host, proxy.port)
            await _wait_until(lambda: len(connects) == 1)
            proxy.drop()
            await _wait_until(lambda: len(connects) == 2, timeout=10)
            await asyncio.wait_for(
                client.asyncio_publish(topic, b"after reconnect", qos=1), 5
            )
            await _wait_until(lambda: received == [b"after reconnect"])
    finally:
        proxy.close()
    assert connects == [0, 0]


@_IGNORE_HANDSHAKE_SOCKET
@pytest.mark.asyncio
@pytest.mark.broker
async def test_asyncio_connect_raises_when_websocket_handshake_fails():
    """A broker that does not speak websockets fails asyncio_connect at once."""
    async with _websocket_client() as client:
        # The plain MQTT listener closes the connection on the HTTP request.
        with pytest.raises(paho.WebsocketConnectionError):
            await asyncio.wait_for(client.asyncio_connect(MQTT_HOST, MQTT_PORT), 5)
        assert client.socket() is None
    gc.collect()


@_IGNORE_HANDSHAKE_SOCKET
@pytest.mark.asyncio
@pytest.mark.broker
async def test_reconnect_over_websockets_retries_after_failed_handshake():
    """A failed websocket handshake on reconnect is retried, as a refused connect."""
    proxy = ThreadedProxy(MQTT_HOST, MQTT_PORT_WS)
    connects: list[int] = []
    connect_fails: list[None] = []

    async def on_connect(_client: Any, _userdata: Any, _flags: Any, rc: int) -> None:
        connects.append(rc)

    async def on_connect_fail(_client: Any, _userdata: Any) -> None:
        connect_fails.append(None)

    try:
        proxy.start()
        async with _websocket_client() as client:
            client.reconnect_delay_set(0, 1)
            client.asyncio_listeners.add_on_connect(on_connect)
            client.asyncio_listeners.add_on_connect_fail(on_connect_fail)
            await client.asyncio_connect(proxy.host, proxy.port)
            await _wait_until(lambda: len(connects) == 1)

            # The plain MQTT listener closes the connection on the HTTP request.
            proxy.set_target(MQTT_HOST, MQTT_PORT)
            proxy.drop()
            await _wait_until(lambda: len(connect_fails) >= 2, timeout=10)
            assert len(connects) == 1

            proxy.set_target(MQTT_HOST, MQTT_PORT_WS)
            await _wait_until(lambda: len(connects) == 2, timeout=10)
    finally:
        proxy.close()
    assert connects == [0, 0]
    gc.collect()
