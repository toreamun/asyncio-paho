"""AsyncioPahoClient over websockets, against the test broker."""

from __future__ import annotations

import asyncio
import gc
import socket
from typing import Any

import paho.mqtt.client as paho
import pytest
from paho.mqtt.reasoncodes import ReasonCode

from asyncio_paho import AsyncioPahoClient

from .broker_config import MQTT_HOST, MQTT_PORT, MQTT_PORT_WS
from .helpers import _topic, _wait_until
from .proxy import ThreadedProxy

# Paho does the websocket handshake with blocking calls on the event loop, so a
# proxy on the test's own event loop could not answer it: the tests that need a
# proxy use one that runs in a thread.

# Paho does not close the socket when the websocket handshake fails, and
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
async def test_many_and_large_messages_over_websockets():
    """A stream of messages of all frame sizes arrives whole and in order.

    A websocket frame gives its length in 7 bits, or in 2 or 8 more bytes, and
    the stream holds more messages than one read takes.
    """
    topic = _topic()
    payloads = [f"{i}".encode() for i in range(300)]
    payloads[100] = b"m" * 1000  # Length in 2 bytes.
    payloads[200] = b"l" * 300000  # Length in 8 bytes.

    async with _websocket_client() as subscriber:
        received = _collect_messages(subscriber)
        await subscriber.asyncio_connect(MQTT_HOST, MQTT_PORT_WS)
        await subscriber.asyncio_subscribe(topic, qos=1)
        async with _websocket_client() as publisher:
            await publisher.asyncio_connect(MQTT_HOST, MQTT_PORT_WS)
            await asyncio.wait_for(
                asyncio.gather(
                    *(publisher.asyncio_publish(topic, p, qos=1) for p in payloads)
                ),
                10,
            )
        await _wait_until(lambda: len(received) == len(payloads), timeout=10)
    assert received == payloads


@pytest.mark.asyncio
@pytest.mark.broker
async def test_exit_over_websockets_sends_queued_messages_and_closes_socket():
    """Exit waits until queued messages and DISCONNECT are sent."""
    topic = _topic()

    async with AsyncioPahoClient() as subscriber:
        received = _collect_messages(subscriber)
        await subscriber.asyncio_connect(MQTT_HOST, MQTT_PORT)
        await subscriber.asyncio_subscribe(topic, qos=1)

        async with _websocket_client() as client:
            await client.asyncio_connect(MQTT_HOST, MQTT_PORT_WS)

            # The messages come back, so that data the client has not read
            # waits when it closes the socket.
            await client.asyncio_subscribe(topic, qos=0)

            # Fewer than Paho's limit of 20 QoS 1 messages in flight.
            for i in range(15):
                client.publish(topic, str(i).encode() + b"x" * 20000, qos=1)
            sock = client.socket()
        assert sock.fileno() == -1, "the socket was not closed"
        assert client.socket() is None

        await _wait_until(lambda: len(received) == 15)


@pytest.mark.asyncio
@pytest.mark.broker
async def test_websocket_socket_gets_the_send_buffer_of_a_tcp_socket():
    """The socket under websockets gets the small send buffer a TCP socket gets.

    Paho closes the socket as soon as it has written DISCONNECT, and data still
    waiting in the buffer is lost if the socket is reset.
    """
    async with AsyncioPahoClient() as tcp_client, _websocket_client() as ws_client:
        await tcp_client.asyncio_connect(MQTT_HOST, MQTT_PORT)
        await ws_client.asyncio_connect(MQTT_HOST, MQTT_PORT_WS)
        tcp_sock = tcp_client.socket()
        ws_sock = ws_client.socket()._socket
        tcp_size = tcp_sock.getsockopt(socket.SOL_SOCKET, socket.SO_SNDBUF)
        ws_size = ws_sock.getsockopt(socket.SOL_SOCKET, socket.SO_SNDBUF)
    assert ws_size == tcp_size


@pytest.mark.asyncio
@pytest.mark.broker
async def test_reconnect_over_websockets_after_lost_connection():
    """The client reconnects over websockets and subscribes again."""
    topic = _topic()
    proxy = ThreadedProxy(MQTT_HOST, MQTT_PORT_WS)
    connects: list[ReasonCode] = []

    async def on_connect(
        client: Any, _userdata: Any, _flags: Any, rc: Any, _props: Any
    ) -> None:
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


@pytest.mark.asyncio
@pytest.mark.broker
async def test_qos1_publishes_over_websockets_survive_reconnect():
    """QoS 1 messages in flight when the connection drops are sent again."""
    proxy = ThreadedProxy(MQTT_HOST, MQTT_PORT_WS)
    connects: list[ReasonCode] = []

    async def on_connect(
        _client: Any, _userdata: Any, _flags: Any, rc: Any, _props: Any
    ) -> None:
        connects.append(rc)

    try:
        proxy.start()
        async with _websocket_client() as client:
            client.reconnect_delay_set(0, 1)
            client.asyncio_listeners.add_on_connect(on_connect)
            await client.asyncio_connect(proxy.host, proxy.port)
            tasks = [
                asyncio.create_task(
                    client.asyncio_publish(_topic(), b"x" * 50000, qos=1)
                )
                for _ in range(100)
            ]

            # The client writes from the event loop, so the publishes are still
            # queued when the connection drops.
            await asyncio.sleep(0)
            proxy.drop()
            done, pending = await asyncio.wait(tasks, timeout=15)
            for task in pending:
                task.cancel()
    finally:
        proxy.close()

    assert not pending, f"{len(pending)} publishes did not complete"
    assert [task.exception() for task in done if task.exception()] == []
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
    connects: list[ReasonCode] = []
    connect_fails: list[None] = []

    async def on_connect(
        _client: Any, _userdata: Any, _flags: Any, rc: Any, _props: Any
    ) -> None:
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


class _SendsPartOnce:
    """A socket whose first large send() writes only half of the data."""

    def __init__(self, sock: Any) -> None:
        self._sock = sock
        self.sent_part = False

    def send(self, data: bytes) -> int:
        if not self.sent_part and len(data) > 1000:
            self.sent_part = True
            return int(self._sock.send(data[: len(data) // 2]))
        return int(self._sock.send(data))

    def __getattr__(self, name: str) -> Any:
        return getattr(self._sock, name)


@pytest.mark.asyncio
@pytest.mark.broker
@pytest.mark.parametrize("qos", [0, 1])
async def test_messages_after_a_partly_written_websocket_frame_are_sent(qos):
    """A frame the socket takes only part of is finished before the next one.

    A socket takes part of the data when its buffer is nearly full.
    """
    topic = _topic()

    # Of the same length, so that the next message is counted as written when
    # the rest of the first frame is, and is lost without an error.
    payloads = [b"a" * 5000, b"b" * 5000]

    async with AsyncioPahoClient() as subscriber:
        received = _collect_messages(subscriber)
        await subscriber.asyncio_connect(MQTT_HOST, MQTT_PORT)
        await subscriber.asyncio_subscribe(topic, qos=1)

        async with _websocket_client() as client:
            await client.asyncio_connect(MQTT_HOST, MQTT_PORT_WS)
            sock = client.socket()
            sock._socket = _SendsPartOnce(sock._socket)
            await asyncio.wait_for(
                asyncio.gather(
                    *(client.asyncio_publish(topic, p, qos=qos) for p in payloads)
                ),
                5,
            )
            assert sock._socket.sent_part
            await _wait_until(lambda: len(received) == 2)
    assert received == payloads
