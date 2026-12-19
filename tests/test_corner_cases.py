"""Corner cases: connection lifecycle, message ids and acks, callbacks, the loop."""

from __future__ import annotations

import asyncio
import logging
import socket
from collections.abc import AsyncIterator, Callable
from contextlib import asynccontextmanager
from typing import Any

import paho.mqtt.client as paho
import pytest
from paho.mqtt.packettypes import PacketTypes
from paho.mqtt.properties import Properties
from paho.mqtt.reasoncodes import ReasonCode
from paho.mqtt.subscribeoptions import SubscribeOptions

from asyncio_paho import AsyncioPahoClient
from asyncio_paho.client import (
    AsyncioMqttAuthError,
    AsyncioMqttConnectError,
    AsyncioMqttPublishError,
    AsyncioMqttSubscribeError,
    AsyncioMqttUnsubscribeError,
)

from .broker_config import MQTT_HOST, MQTT_PORT
from .helpers import _mqtt_packet, _topic, _wait_until
from .proxy import DroppingProxy


def _unused_port() -> int:
    with socket.socket() as sock:  # Find a port where nobody listens.
        sock.bind(("127.0.0.1", 0))
        port: int = sock.getsockname()[1]
    return port


@asynccontextmanager
async def _proxy() -> AsyncIterator[DroppingProxy]:
    proxy = DroppingProxy(MQTT_HOST, MQTT_PORT)
    await proxy.start()
    try:
        yield proxy
    finally:
        await proxy.close()


@asynccontextmanager
async def _fake_broker(
    answer: Callable[[int, bytes], bytes],
) -> AsyncIterator[int]:
    """Run a minimal MQTT broker on this loop, and yield its port.

    answer(first byte, body) returns what the broker writes for a packet, or
    None to close the connection.
    """

    async def handle(reader: asyncio.StreamReader, writer: asyncio.StreamWriter):
        try:
            while True:
                header = await reader.read(1)
                if not header:
                    break
                length, multiplier = 0, 1
                while True:
                    byte = (await reader.readexactly(1))[0]
                    length += (byte & 127) * multiplier
                    multiplier *= 128
                    if not byte & 128:
                        break
                body = await reader.readexactly(length)
                reply = answer(header[0], body)
                if reply is None:
                    break
                writer.write(reply)
                await writer.drain()
        except (asyncio.IncompleteReadError, ConnectionError):
            pass
        finally:
            writer.close()

    server = await asyncio.start_server(handle, "127.0.0.1", 0)
    try:
        yield server.sockets[0].getsockname()[1]
    finally:
        server.close()
        await server.wait_closed()


@asynccontextmanager
async def _subscriber(topic: str, received: list[bytes]) -> AsyncIterator[None]:
    """A second client, connected straight to the broker, that collects payloads."""
    async with AsyncioPahoClient() as subscriber:
        subscriber.on_message = lambda c, u, msg: received.append(msg.payload)
        await subscriber.asyncio_connect(MQTT_HOST, MQTT_PORT)
        await subscriber.asyncio_subscribe(topic, qos=1)
        yield


# --- Connection lifecycle ---------------------------------------------------


async def test_failed_first_connect_async_is_not_retried_as_in_paho():
    """connect_async() to a port where nobody listens fails once.

    As Paho's loop_forever() with retry_first_connection=False: on_connect_fail
    is called, and the client stops, so that waiting calls do not hang.
    """
    fails: list[int] = []
    async with AsyncioPahoClient() as client:
        client.reconnect_delay_set(0, 1)
        client.on_connect_fail = lambda c, u: fails.append(1)
        client.connect_async("127.0.0.1", _unused_port())
        await _wait_until(lambda: client._stopped_reason is not None)
        await asyncio.sleep(1.5)  # Longer than the reconnect delay.
        assert fails == [1]
        with pytest.raises(AsyncioMqttPublishError, match="stopped reconnecting"):
            await client.asyncio_publish(_topic(), b"x", qos=1)


async def test_connect_to_unknown_host_raises_oserror():
    """A host name that does not resolve raises OSError, as the README says."""
    async with AsyncioPahoClient() as client:
        with pytest.raises(OSError):
            await client.asyncio_connect("nonexistent.invalid", 1883)


@pytest.mark.parametrize(
    ("return_code", "reason_code", "error"),
    [
        (1, 132, AsyncioMqttConnectError),
        (2, 133, AsyncioMqttConnectError),
        (3, 136, AsyncioMqttConnectError),
        (4, 134, AsyncioMqttAuthError),
        (5, 135, AsyncioMqttAuthError),
    ],
)
async def test_connack_refusal_raises_with_the_reason_code(
    return_code, reason_code, error
):
    """Each MQTT 3.1.1 refusal code raises its exception, with the reason code.

    Paho gives the MQTT 5 reason code of the same meaning.
    """

    def answer(first_byte: int, body: bytes) -> bytes:
        return bytes([0x20, 2, 0, return_code]) if first_byte == 0x10 else b""

    async with _fake_broker(answer) as port, AsyncioPahoClient() as client:
        with pytest.raises(AsyncioMqttConnectError) as excinfo:
            await asyncio.wait_for(client.asyncio_connect("127.0.0.1", port), 5)
    assert type(excinfo.value) is error
    assert excinfo.value.reason_code == reason_code
    assert isinstance(excinfo.value.reason_code, ReasonCode)
    assert not hasattr(excinfo.value, "result_code")


async def test_ignore_connect_error_returns_the_refusal():
    """With ignore_connect_error, asyncio_connect returns the refusal code."""

    def answer(first_byte: int, body: bytes) -> bytes:
        return b"\x20\x02\x00\x05" if first_byte == 0x10 else b""

    async with _fake_broker(answer) as port, AsyncioPahoClient() as client:
        result = await asyncio.wait_for(
            client.asyncio_connect("127.0.0.1", port, ignore_connect_error=True), 5
        )
        assert isinstance(result, ReasonCode)
        assert result.is_failure
        assert result == "Not authorized"
        assert not client.is_connected()


def _broker_that_sends_a_message(
    send_on_connect: Callable[[int], bool],
    accept: Callable[[int], bool] = lambda n: True,
):
    """An answer for _fake_broker that accepts a connection if accept(number).

    For a connection it does not accept, it closes the connection without an
    answer. It sends a message when send_on_connect(number) is true.
    It sends back each QoS 0 message that the client publishes, except one on
    the topic "close", for which it closes the connection. It acknowledges
    each QoS 1 message.
    """
    connections = 0
    message = _mqtt_packet(0x30, b"\x00\x01t" + b"payload")

    def answer(first_byte: int, body: bytes) -> bytes | None:
        nonlocal connections
        if first_byte == 0x10:
            connections += 1
            if not accept(connections):
                return None
            sent = message if send_on_connect(connections) else b""
            return b"\x20\x02\x00\x00" + sent
        if first_byte & 0xF6 == 0x30:  # PUBLISH with QoS 0.
            topic_end = 2 + int.from_bytes(body[:2], "big")
            if body[2:topic_end] == b"close":
                return None
            return _mqtt_packet(first_byte, body)
        if first_byte & 0xF6 == 0x32:  # PUBLISH with QoS 1: PUBACK.
            topic_end = 2 + int.from_bytes(body[:2], "big")
            return b"\x40\x02" + body[topic_end : topic_end + 2]
        return b""

    return answer


async def _wait_for_delays(
    client: AsyncioPahoClient,
    delays: list[float | None],
    count: int,
    on_open: Callable[[AsyncioPahoClient], object] = lambda c: None,
) -> None:
    """Record the reconnect delay before each connection, until count connections.

    The client sets the delay just before it reconnects. on_open(client) is
    called after each delay is recorded.
    """

    def on_socket_open(c: AsyncioPahoClient, u: Any, sock: Any) -> None:
        delays.append(c._reconnect_delay)
        on_open(c)

    client.on_socket_open = on_socket_open
    loop = asyncio.get_running_loop()
    loop.set_exception_handler(lambda loop, context: None)  # The callback errors.
    try:
        await _wait_until(lambda: len(delays) >= count, timeout=30)
    finally:
        loop.set_exception_handler(None)


def _raise(*args: object) -> None:
    raise ValueError("from on_message")


async def test_reconnect_delay_grows_while_a_callback_raises_on_each_connection():
    """A callback that raises at once on each connection makes the wait grow.

    Paho starts the reconnect delay afresh when the broker accepts a connection,
    so without this the client would reconnect at the shortest delay for ever.
    """
    answer = _broker_that_sends_a_message(lambda n: True)
    async with _fake_broker(answer) as port, AsyncioPahoClient() as client:
        client.reconnect_delay_set(0.3, 1.2)
        client.on_message = _raise
        delays: list[float | None] = []
        client.on_socket_open = lambda c, u, sock: delays.append(None)
        await asyncio.wait_for(client.asyncio_connect("127.0.0.1", port), 5)
        await _wait_for_delays(client, delays, 5)
    assert delays[:5] == [None, 0.3, 0.6, 1.2, 1.2]


async def test_reconnect_delay_from_a_broken_broker_is_not_kept():
    """A callback error after the broker was broken waits min_delay.

    The delay grew while the broker closed each connection at once, without a
    callback error, so the client does not keep it.
    """
    answer = _broker_that_sends_a_message(
        lambda n: n in (1, 5), accept=lambda n: n not in (2, 3, 4)
    )
    async with _fake_broker(answer) as port, AsyncioPahoClient() as client:
        client.reconnect_delay_set(0.3, 1.2)
        client.on_message = _raise
        delays: list[float | None] = []
        client.on_socket_open = lambda c, u, sock: delays.append(None)
        await asyncio.wait_for(client.asyncio_connect("127.0.0.1", port), 5)
        await _wait_for_delays(client, delays, 6)
    assert delays[:6] == [None, 0.3, 0.6, 1.2, 1.2, 0.3]


async def test_reconnect_delay_starts_again_after_disconnect_and_reconnect():
    """Paho's reconnect() after disconnect() also starts the delay afresh."""
    answer = _broker_that_sends_a_message(lambda n: True)
    async with _fake_broker(answer) as port, AsyncioPahoClient() as client:
        client.reconnect_delay_set(0.3, 1.2)
        client.on_message = _raise
        delays: list[float | None] = []
        client.on_socket_open = lambda c, u, sock: delays.append(None)
        await asyncio.wait_for(client.asyncio_connect("127.0.0.1", port), 5)
        await _wait_for_delays(client, delays, 4)
        client.disconnect()
        await _wait_until(lambda: client.socket() is None)
        delays.clear()
        client.on_socket_open = lambda c, u, sock: delays.append(None)
        client.reconnect()
        await _wait_for_delays(client, delays, 3)
    assert delays[:3] == [None, 0.3, 0.6]


async def test_reconnect_delay_starts_again_after_disconnect():
    """A grown reconnect delay does not carry over to the next connect."""
    answer = _broker_that_sends_a_message(lambda n: True)
    async with _fake_broker(answer) as port, AsyncioPahoClient() as client:
        client.reconnect_delay_set(0.3, 1.2)
        client.on_message = _raise
        delays: list[float | None] = []
        client.on_socket_open = lambda c, u, sock: delays.append(None)
        await asyncio.wait_for(client.asyncio_connect("127.0.0.1", port), 5)
        await _wait_for_delays(client, delays, 4)
        client.disconnect()
        await _wait_until(lambda: client.socket() is None)
        delays.clear()
        client.on_socket_open = lambda c, u, sock: delays.append(None)
        await asyncio.wait_for(client.asyncio_connect("127.0.0.1", port), 5)
        await _wait_for_delays(client, delays, 3)
    assert delays[:3] == [None, 0.3, 0.6]


async def test_reconnect_delay_grows_with_a_blocking_connect():
    """The delay also grows after connect(), which connects without the task."""
    answer = _broker_that_sends_a_message(lambda n: True)
    async with _fake_broker(answer) as port, AsyncioPahoClient() as client:
        client.reconnect_delay_set(0.3, 1.2)
        client.on_message = _raise
        delays: list[float | None] = [None]
        client.connect("127.0.0.1", port)
        await _wait_for_delays(client, delays, 4)
    assert delays[:4] == [None, 0.3, 0.6, 1.2]


async def test_reconnect_delay_grows_while_on_publish_raises():
    """on_publish that raises for a QoS 1 message, sent again on each connection."""
    answer = _broker_that_sends_a_message(lambda n: False)
    async with _fake_broker(answer) as port, AsyncioPahoClient() as client:
        client.reconnect_delay_set(0.3, 1.2)
        client.on_publish = _raise
        delays: list[float | None] = []
        client.on_socket_open = lambda c, u, sock: delays.append(None)
        await asyncio.wait_for(client.asyncio_connect("127.0.0.1", port), 5)
        client.publish("t", b"payload", qos=1)
        await _wait_for_delays(client, delays, 4)
    assert delays[:4] == [None, 0.3, 0.6, 1.2]


async def test_reconnect_delay_set_starts_the_delay_afresh():
    """reconnect_delay_set() during the errors starts the delay at min_delay."""
    answer = _broker_that_sends_a_message(lambda n: True)
    async with _fake_broker(answer) as port, AsyncioPahoClient() as client:
        client.reconnect_delay_set(0.3, 1.2)
        client.on_message = _raise
        delays: list[float | None] = []
        client.on_socket_open = lambda c, u, sock: delays.append(None)
        await asyncio.wait_for(client.asyncio_connect("127.0.0.1", port), 5)

        def on_open(c: AsyncioPahoClient) -> None:
            if len(delays) == 4:
                c.reconnect_delay_set(0.3, 1.2)

        await _wait_for_delays(client, delays, 6, on_open)
    assert delays[:6] == [None, 0.3, 0.6, 1.2, 0.3, 0.6]


async def test_reconnect_delay_starts_again_after_a_lost_connection():
    """A connection lost for another reason than a callback error waits min_delay."""
    answer = _broker_that_sends_a_message(lambda n: n < 3)
    async with _fake_broker(answer) as port, AsyncioPahoClient() as client:
        client.reconnect_delay_set(0.3, 1.2)
        client.on_message = _raise
        disconnects: list[ReasonCode] = []
        client.on_disconnect = lambda c, u, _flags, rc, _props: disconnects.append(rc)
        delays: list[float | None] = []
        client.on_socket_open = lambda c, u, sock: delays.append(None)
        await asyncio.wait_for(client.asyncio_connect("127.0.0.1", port), 5)
        await _wait_for_delays(client, delays, 3)
        await _wait_until(client.is_connected)
        client.publish("close", b"")  # The broker closes the connection.
        await _wait_for_delays(client, delays, 4)
    assert delays[:4] == [None, 0.3, 0.6, 0.3]
    assert disconnects[0] == "Unspecified error"  # Paho's code for a lost connection.


async def test_reconnect_delay_grows_for_a_connection_shorter_than_its_delay():
    """A connection longer than min_delay but shorter than the delay before it.

    The client was down for longer than it was up, so the delay grows on.
    """
    answer = _broker_that_sends_a_message(lambda n: n < 4)
    async with _fake_broker(answer) as port, AsyncioPahoClient() as client:
        client.reconnect_delay_set(0.3, 2.4)
        client.on_message = _raise
        delays: list[float | None] = []
        client.on_socket_open = lambda c, u, sock: delays.append(None)
        await asyncio.wait_for(client.asyncio_connect("127.0.0.1", port), 5)
        await _wait_for_delays(client, delays, 4)
        await _wait_until(client.is_connected)
        await asyncio.sleep(0.7)  # Longer than min_delay, shorter than 1.2.
        client.publish("t", b"payload")  # The broker sends it back.
        await _wait_for_delays(client, delays, 5)
    assert delays[:5] == [None, 0.3, 0.6, 1.2, 2.4]


async def test_reconnect_delay_stays_short_for_a_callback_error_now_and_then():
    """A message the callback cannot handle now and then does not grow the delay.

    Each connection lasts longer than the delay before it, as in Paho.
    """
    answer = _broker_that_sends_a_message(lambda n: False)
    async with _fake_broker(answer) as port, AsyncioPahoClient() as client:
        client.reconnect_delay_set(0.3, 1.2)
        client.on_message = _raise
        delays: list[float | None] = []
        client.on_socket_open = lambda c, u, sock: delays.append(None)
        await asyncio.wait_for(client.asyncio_connect("127.0.0.1", port), 5)
        for count in (2, 3, 4):
            await asyncio.sleep(0.9)  # Longer than the delay, shorter than max.
            client.publish("t", b"payload")  # The broker sends it back.
            await _wait_for_delays(client, delays, count)
            await _wait_until(client.is_connected)
    assert delays[:4] == [None, 0.3, 0.3, 0.3]


async def test_reconnect_delay_starts_again_after_a_long_connection():
    """A callback error after a connection longer than the delay before it.

    The connection was not part of a loop of reconnects, so the next reconnect
    waits min_delay.
    """
    answer = _broker_that_sends_a_message(lambda n: n < 3)
    async with _fake_broker(answer) as port, AsyncioPahoClient() as client:
        client.reconnect_delay_set(0.3, 1.2)
        client.on_message = _raise
        delays: list[float | None] = []
        client.on_socket_open = lambda c, u, sock: delays.append(None)
        await asyncio.wait_for(client.asyncio_connect("127.0.0.1", port), 5)
        await _wait_for_delays(client, delays, 3)
        # Longer than the delay before the connection, shorter than max_delay.
        await asyncio.sleep(0.9)
        client.publish("t", b"payload")  # The broker sends it back.
        await _wait_for_delays(client, delays, 4)
    assert delays[:4] == [None, 0.3, 0.6, 0.3]


@pytest.mark.broker
async def test_asyncio_connect_that_times_out_leaves_no_pending_call():
    """An asyncio_connect cancelled by wait_for removes its pending call."""
    async with _proxy() as proxy:
        proxy.discard_from_target = True  # No CONNACK.
        async with AsyncioPahoClient() as client:
            with pytest.raises(asyncio.TimeoutError):
                await asyncio.wait_for(
                    client.asyncio_connect("127.0.0.1", proxy.port), 0.5
                )
            assert client._pending_calls == {}
        assert client.socket() is None


@pytest.mark.broker
async def test_concurrent_asyncio_connect_calls_open_one_connection():
    """Two asyncio_connect calls at once both succeed on one connection."""
    opened: list[Any] = []
    async with AsyncioPahoClient() as client:
        client.on_socket_open = lambda c, u, sock: opened.append(sock)
        results = await asyncio.wait_for(
            asyncio.gather(
                client.asyncio_connect(MQTT_HOST, MQTT_PORT),
                client.asyncio_connect(MQTT_HOST, MQTT_PORT),
            ),
            5,
        )
        assert results == ["Success", "Success"]
        assert len(opened) == 1


@pytest.mark.broker
async def test_keepalive_detects_a_broker_that_stops_answering():
    """Paho's keepalive check ends a connection whose broker stopped answering.

    A waiting SUBSCRIBE fails within about two keepalive intervals, and a
    QoS 1 message is sent again when the broker answers again.
    """
    topic = _topic()
    disconnects: list[ReasonCode] = []
    async with _proxy() as proxy, AsyncioPahoClient() as client:
        client.reconnect_delay_set(0, 1)
        client.on_disconnect = lambda c, u, _flags, rc, _props: disconnects.append(rc)
        await client.asyncio_connect("127.0.0.1", proxy.port, keepalive=2)
        proxy.discard_from_target = True
        subscribe = asyncio.create_task(client.asyncio_subscribe(topic))
        publish = asyncio.create_task(client.asyncio_publish(topic, b"x", qos=1))
        with pytest.raises(AsyncioMqttSubscribeError):
            await asyncio.wait_for(subscribe, 10)
        assert "Keep alive timeout" in disconnects
        proxy.discard_from_target = False
        assert await asyncio.wait_for(publish, 10) > 0


@pytest.mark.broker
async def test_cancelled_exit_still_closes_the_socket(monkeypatch):
    """Exit cancelled while it waits for a stuck broker still closes the socket."""
    monkeypatch.setattr(AsyncioPahoClient, "_DISCONNECT_TIMEOUT", 0.5)
    async with _proxy() as proxy:
        client = AsyncioPahoClient()
        await client.__aenter__()
        await client.asyncio_connect("127.0.0.1", proxy.port)
        proxy.stop_reading_from_client = True
        for _ in range(200):  # Far more than the socket buffers hold.
            client.publish("asyncio-paho/test", b"x" * 200000, qos=0)
        exit_task = asyncio.create_task(client.__aexit__(None, None, None))
        await asyncio.sleep(0.1)
        exit_task.cancel()
        with pytest.raises(asyncio.CancelledError):
            await exit_task
        await _wait_until(lambda: client.socket() is None, timeout=3)


@pytest.mark.broker
async def test_exit_during_a_long_reconnect_wait_is_quick():
    """Exit does not wait out the reconnect delay, and fails the waiting calls."""
    topic = _topic()
    loop = asyncio.get_running_loop()
    async with _proxy() as proxy:
        async with AsyncioPahoClient() as client:
            client.reconnect_delay_set(30, 30)
            await client.asyncio_connect("127.0.0.1", proxy.port)
            proxy.discard_from_target = True  # No PUBACK.
            publish = asyncio.create_task(client.asyncio_publish(topic, b"x", qos=1))
            await _wait_until(lambda: bool(client._pending_calls))
            await proxy.close()
            await _wait_until(lambda: client.socket() is None)
            # Paho's reconnect delay is set when the reconnect wait starts.
            await _wait_until(lambda: client._reconnect_delay is not None)
            start = loop.time()
        assert loop.time() - start < 1
        assert client._loop_misc_task is None
    with pytest.raises(AsyncioMqttPublishError):
        await publish


@pytest.mark.broker
async def test_client_works_again_after_exit():
    """A client can connect and publish again after exit, with its listeners."""
    topic = _topic()
    connects: list[int] = []

    async def on_connect(*args: Any) -> None:
        connects.append(1)

    client = AsyncioPahoClient()
    client.asyncio_listeners.add_on_connect(on_connect)
    for round_ in (1, 2):
        async with client:
            await client.asyncio_connect(MQTT_HOST, MQTT_PORT)
            mid = await asyncio.wait_for(client.asyncio_publish(topic, b"x", qos=1), 5)
            assert mid > 0
            await _wait_until(lambda: len(connects) == round_)  # noqa: B023
        assert client.socket() is None


async def test_exit_twice_and_without_a_connection():
    """Exit works on a client that never connected, and when called twice."""
    client = AsyncioPahoClient()
    await client.__aexit__(None, None, None)
    await client.__aexit__(None, None, None)
    assert client.socket() is None


# --- Messages, message ids and acks -----------------------------------------


@pytest.mark.broker
async def test_cancelled_asyncio_publish_leaves_no_pending_call():
    """A cancelled asyncio_publish removes its pending call.

    The PUBACK that comes later does no harm, and the client goes on working.
    """
    topic = _topic()
    acked: list[int] = []
    connects: list[int] = []

    async def on_publish(c: Any, u: Any, mid: int, *_: Any) -> None:
        acked.append(mid)

    async def on_connect(*args: Any) -> None:
        connects.append(1)

    async with _proxy() as proxy, AsyncioPahoClient() as client:
        client.reconnect_delay_set(0, 1)
        client.asyncio_listeners.add_on_publish(on_publish)
        client.asyncio_listeners.add_on_connect(on_connect)
        await client.asyncio_connect("127.0.0.1", proxy.port)
        proxy.discard_from_target = True  # No PUBACK.
        task = asyncio.create_task(client.asyncio_publish(topic, b"x", qos=1))
        await _wait_until(lambda: bool(client._pending_calls))
        ((_, mid),) = client._pending_calls
        task.cancel()
        with pytest.raises(asyncio.CancelledError):
            await task
        assert client._pending_calls == {}
        proxy.discard_from_target = False
        proxy.drop()  # Paho sends the message again, and gets its PUBACK.
        await _wait_until(lambda: len(connects) == 2)
        await _wait_until(lambda: mid in acked)
        assert await asyncio.wait_for(client.asyncio_publish(topic, b"y", qos=1), 5)


@pytest.mark.broker
async def test_reused_message_id_fails_the_earlier_call():
    """A call whose mid Paho gives to a new request fails instead of hanging."""
    async with _proxy() as proxy, AsyncioPahoClient() as client:
        await client.asyncio_connect("127.0.0.1", proxy.port)
        proxy.discard_from_target = True  # No SUBACK.
        first = asyncio.create_task(client.asyncio_subscribe(_topic()))
        await _wait_until(lambda: bool(client._pending_calls))
        ((_, mid),) = client._pending_calls
        client._last_mid = mid - 1  # Paho's next mid is then the same.
        second = asyncio.create_task(client.asyncio_subscribe(_topic()))
        with pytest.raises(AsyncioMqttSubscribeError, match="reused"):
            await asyncio.wait_for(first, 5)
        second.cancel()


@pytest.mark.broker
async def test_dropped_out_messages_fail_their_calls():
    """A QoS 1 message dropped with drop_out_messages() fails its call.

    Paho forgets the message and ignores its PUBACK, so the call would wait
    until the client disconnects.
    """
    async with _proxy() as proxy, AsyncioPahoClient() as client:
        await client.asyncio_connect("127.0.0.1", proxy.port)
        proxy.discard_from_target = True  # No PUBACK.
        publish = asyncio.create_task(client.asyncio_publish(_topic(), b"x", qos=1))
        await _wait_until(lambda: bool(client._pending_calls))
        dropped = client.drop_out_messages()
        assert len(dropped) == 1
        with pytest.raises(AsyncioMqttPublishError, match="dropped"):
            await asyncio.wait_for(publish, 5)


@pytest.mark.broker
async def test_full_message_queue_raises_value_error():
    """A publish over max_queued_messages raises ValueError, as Paho's publish().

    The queued messages are still published.
    """
    topic = _topic()
    async with _proxy() as proxy, AsyncioPahoClient() as client:
        client.reconnect_delay_set(0, 1)
        client.max_queued_messages_set(2)
        await client.asyncio_connect("127.0.0.1", proxy.port)
        proxy.discard_from_target = True  # No PUBACK.
        queued = [
            asyncio.create_task(client.asyncio_publish(topic, b"x", qos=1))
            for _ in range(2)
        ]
        await _wait_until(lambda: len(client._pending_calls) == 2)
        with pytest.raises(ValueError):
            await client.asyncio_publish(topic, b"y", qos=1)
        proxy.discard_from_target = False
        proxy.drop()  # Paho sends them again after the reconnect.
        mids = await asyncio.wait_for(asyncio.gather(*queued), 10)
        assert len(set(mids)) == 2


@pytest.mark.broker
async def test_many_concurrent_publishes_with_a_small_inflight_window():
    """200 concurrent QoS 1 publishes with max_inflight 2 all complete."""
    topic = _topic()
    received: list[bytes] = []
    async with _subscriber(topic, received), AsyncioPahoClient() as client:
        client.max_inflight_messages_set(2)
        await client.asyncio_connect(MQTT_HOST, MQTT_PORT)
        mids = await asyncio.wait_for(
            asyncio.gather(
                *(
                    client.asyncio_publish(topic, str(i).encode(), qos=1)
                    for i in range(200)
                )
            ),
            20,
        )
        assert len(set(mids)) == 200
        await _wait_until(lambda: len(received) == 200, timeout=10)
    assert sorted(received) == sorted(str(i).encode() for i in range(200))


@pytest.mark.broker
async def test_large_message_round_trip():
    """A 1 MB QoS 1 message is written in parts and arrives whole."""
    topic = _topic()
    payload = bytes(range(256)) * 4096
    received: list[bytes] = []
    async with _subscriber(topic, received), AsyncioPahoClient() as client:
        await client.asyncio_connect(MQTT_HOST, MQTT_PORT)
        await asyncio.wait_for(client.asyncio_publish(topic, payload, qos=1), 10)
        await _wait_until(lambda: bool(received), timeout=10)
    assert received == [payload]


@pytest.mark.broker
async def test_mqtt5_properties_and_subscribe_options():
    """MQTT 5 properties and subscribe options reach the broker."""
    local, other = _topic(), _topic()
    received: list[paho.MQTTMessage] = []
    async with AsyncioPahoClient(protocol=paho.MQTTv5) as client:
        client.on_message = lambda c, u, msg: received.append(msg)
        await client.asyncio_connect(MQTT_HOST, MQTT_PORT)
        await client.asyncio_subscribe(
            local, options=SubscribeOptions(qos=1, noLocal=True)
        )
        await client.asyncio_subscribe(other, options=SubscribeOptions(qos=1))
        properties = Properties(PacketTypes.PUBLISH)
        properties.UserProperty = ("key", "value")
        await client.asyncio_publish(local, b"own", qos=1)
        await client.asyncio_publish(other, b"x", qos=1, properties=properties)
        # The broker sends in order: a message on the noLocal topic would be first.
        await _wait_until(lambda: bool(received))
        assert [msg.topic for msg in received] == [other]
        assert received[0].properties.UserProperty == [("key", "value")]
        unsubscribe_properties = Properties(PacketTypes.UNSUBSCRIBE)
        unsubscribe_properties.UserProperty = ("key", "value")
        result = await client.asyncio_unsubscribe(
            other, properties=unsubscribe_properties
        )
        assert result == ["Success"]


@pytest.mark.broker
@pytest.mark.parametrize(
    "call",
    [
        lambda client: client.asyncio_publish("a/#", b"x"),
        lambda client: client.asyncio_publish("a", b"x", qos=3),
        lambda client: client.asyncio_publish("", b"x"),
        lambda client: client.asyncio_publish("a", [1]),
        lambda client: client.asyncio_subscribe("a/#/b"),
    ],
    ids=["wildcard topic", "qos 3", "empty topic", "list payload", "bad filter"],
)
async def test_invalid_arguments_raise_and_leave_no_pending_call(call):
    """Paho rejects invalid arguments before anything waits for an answer."""
    async with AsyncioPahoClient() as client:
        await client.asyncio_connect(MQTT_HOST, MQTT_PORT)
        with pytest.raises((ValueError, TypeError)):
            await call(client)
        assert client._pending_calls == {}
        assert client.is_connected()


async def test_qos0_publish_when_not_connected_raises():
    """Not connected, a QoS 0 message raises at once, without a reason code."""
    async with AsyncioPahoClient() as client:
        with pytest.raises(AsyncioMqttPublishError, match="not connected") as excinfo:
            await client.asyncio_publish("a/b", b"x")
        assert client._pending_calls == {}
    assert excinfo.value.reason_code is None


async def test_subscribe_and_unsubscribe_when_not_connected_raise():
    """Not connected, they raise at once, without a reason code."""
    async with AsyncioPahoClient() as client:
        with pytest.raises(AsyncioMqttSubscribeError, match="not connected") as sub:
            await client.asyncio_subscribe("a/b")
        with pytest.raises(AsyncioMqttUnsubscribeError, match="not connected") as unsub:
            await client.asyncio_unsubscribe("a/b")
        assert client._pending_calls == {}
    assert sub.value.reason_codes is None
    assert unsub.value.reason_codes is None


@pytest.mark.broker
@pytest.mark.parametrize("qos", [1, 2])
async def test_publish_when_not_connected_waits_until_sent_after_connect(qos):
    """A QoS 1 or 2 message published while not connected is sent later.

    Paho queues it and sends it when the client connects: asyncio_publish
    waits for its ack then, so that a caller does not send it twice.
    """
    topic = _topic()
    received: list[bytes] = []
    async with _subscriber(topic, received), AsyncioPahoClient() as client:
        early = asyncio.create_task(client.asyncio_publish(topic, b"early", qos=qos))
        await asyncio.sleep(0.1)
        assert not early.done()
        await client.asyncio_connect(MQTT_HOST, MQTT_PORT)
        assert isinstance(await asyncio.wait_for(early, 5), int)
        await asyncio.wait_for(client.asyncio_publish(topic, b"later", qos=qos), 5)
        await _wait_until(lambda: len(received) == 2)
    assert received == [b"early", b"later"]


async def test_publish_waiting_for_a_connect_fails_when_the_client_exits():
    """The call fails, without a reason code, if the client never connects."""
    client = AsyncioPahoClient()
    async with client:
        publish = asyncio.create_task(client.asyncio_publish("a/b", b"x", qos=1))
        await asyncio.sleep(0.1)
    with pytest.raises(AsyncioMqttPublishError, match="disconnected") as excinfo:
        await asyncio.wait_for(publish, 5)
    assert excinfo.value.reason_code is None


async def test_publish_waiting_for_a_connect_fails_when_the_first_connect_fails():
    """Nothing tries again after a failed asyncio_connect(): the call fails.

    So do later calls, until the client connects.
    """
    async with AsyncioPahoClient() as client:
        publish = asyncio.create_task(client.asyncio_publish("t", b"x", qos=1))
        await asyncio.sleep(0.05)
        assert not publish.done()
        with pytest.raises(ConnectionRefusedError):
            await asyncio.wait_for(
                client.asyncio_connect("127.0.0.1", _unused_port()), 5
            )
        with pytest.raises(AsyncioMqttPublishError, match="stopped reconnecting") as e:
            await asyncio.wait_for(publish, 5)
        assert e.value.reason_code is None
        with pytest.raises(AsyncioMqttPublishError, match="stopped reconnecting"):
            await asyncio.wait_for(client.asyncio_publish("t", b"x", qos=1), 5)


async def test_publish_waiting_for_a_connect_fails_when_a_blocking_connect_fails():
    async with AsyncioPahoClient() as client:
        publish = asyncio.create_task(client.asyncio_publish("t", b"x", qos=1))
        await asyncio.sleep(0.05)
        assert not publish.done()
        with pytest.raises(ConnectionRefusedError):
            client.connect("127.0.0.1", _unused_port())
        with pytest.raises(AsyncioMqttPublishError, match="connection failed") as e:
            await asyncio.wait_for(publish, 5)
        assert e.value.reason_code is None


@pytest.mark.parametrize("ignore_connect_error", [False, True])
async def test_publish_waiting_for_a_connect_fails_when_the_broker_refuses_it(
    ignore_connect_error: bool,
):
    """The refusal of the CONNACK is not the message's: no reason code."""
    broker = _acking_broker(paho.MQTTv5, connack=0x87)
    async with (
        _fake_broker(broker) as port,
        AsyncioPahoClient(protocol=paho.MQTTv5, reconnect_on_failure=False) as client,
    ):
        publish = asyncio.create_task(client.asyncio_publish("t", b"x", qos=1))
        await asyncio.sleep(0.05)
        assert not publish.done()
        connect = client.asyncio_connect(
            "127.0.0.1", port, ignore_connect_error=ignore_connect_error
        )
        if ignore_connect_error:
            assert await asyncio.wait_for(connect, 5) == "Not authorized"
        else:
            with pytest.raises(AsyncioMqttAuthError):
                await asyncio.wait_for(connect, 5)
        with pytest.raises(AsyncioMqttPublishError, match="connection was lost") as e:
            await asyncio.wait_for(publish, 5)
        assert e.value.reason_code is None


async def test_qos1_publish_before_connect_refused_in_its_puback_raises():
    broker = _acking_broker(paho.MQTTv5, puback=0x97)
    async with (
        _fake_broker(broker) as port,
        AsyncioPahoClient(protocol=paho.MQTTv5) as client,
    ):
        publish = asyncio.create_task(client.asyncio_publish("t", b"x", qos=1))
        await asyncio.sleep(0.05)
        assert not publish.done()
        await asyncio.wait_for(client.asyncio_connect("127.0.0.1", port), 5)
        with pytest.raises(AsyncioMqttPublishError, match="refused") as e:
            await asyncio.wait_for(publish, 5)
        assert e.value.reason_code == "Quota exceeded"


@pytest.mark.parametrize("reconnect_on_failure", [True, False])
async def test_publish_after_a_lost_connection(reconnect_on_failure: bool):
    """Published when the connection is lost: sent after the reconnect.

    The call fails if the client does not reconnect.
    """
    async with (
        _fake_broker(_acking_broker(paho.MQTTv5)) as port,
        AsyncioPahoClient(
            protocol=paho.MQTTv5, reconnect_on_failure=reconnect_on_failure
        ) as client,
    ):
        client.reconnect_delay_set(0, 1)
        await asyncio.wait_for(client.asyncio_connect("127.0.0.1", port), 5)
        client._sock_close()  # The connection is lost.
        publish = client.asyncio_publish("t", b"x", qos=2)
        if reconnect_on_failure:
            assert isinstance(await asyncio.wait_for(publish, 5), int)
        else:
            with pytest.raises(AsyncioMqttPublishError, match="stopped reconnecting"):
                await asyncio.wait_for(publish, 5)


@pytest.mark.parametrize("reconnect_on_failure", [True, False])
async def test_publish_in_flight_when_the_connection_is_lost(
    reconnect_on_failure: bool,
):
    """A QoS 2 message waiting for its PUBREC waits through a reconnect.

    The broker never sends the PUBREC, so the call waits until the client
    disconnects. It fails when the connection is lost if the client does not
    reconnect.
    """
    broker = _acking_broker(paho.MQTTv5, pubrec=None)
    async with (
        _fake_broker(broker) as port,
        AsyncioPahoClient(
            protocol=paho.MQTTv5, reconnect_on_failure=reconnect_on_failure
        ) as client,
    ):
        client.reconnect_delay_set(0, 1)
        await asyncio.wait_for(client.asyncio_connect("127.0.0.1", port), 5)
        connected = asyncio.Event()
        client.asyncio_listeners.add_on_connect(lambda *args: _set(connected))
        publish = asyncio.create_task(client.asyncio_publish("t", b"x", qos=2))
        await asyncio.sleep(0.05)
        assert not publish.done()
        client._sock_close()  # The connection is lost.
        if reconnect_on_failure:
            await asyncio.wait_for(connected.wait(), 5)
            await asyncio.sleep(0.05)
            assert not publish.done()
            client.disconnect()
            with pytest.raises(AsyncioMqttPublishError, match="disconnected"):
                await asyncio.wait_for(publish, 5)
        else:
            with pytest.raises(AsyncioMqttPublishError, match="connection was lost"):
                await asyncio.wait_for(publish, 5)


async def _set(event: asyncio.Event) -> None:
    event.set()


async def test_publish_after_a_failed_manual_reconnect_raises():
    """A reconnect() that fails on a stopped client leaves it stopped.

    Nothing tries again, so a QoS 1 message would wait for ever.
    """
    client = AsyncioPahoClient()
    async with client:
        async with _fake_broker(_acking_broker(paho.MQTTv311)) as port:
            await asyncio.wait_for(client.asyncio_connect("127.0.0.1", port), 5)
            client.disconnect()
            await _wait_until(lambda: client.socket() is None)
        with pytest.raises(OSError):
            client.reconnect()
        with pytest.raises(AsyncioMqttPublishError, match="connection failed"):
            await asyncio.wait_for(client.asyncio_publish("t", b"x", qos=1), 5)


async def test_publish_after_a_failed_manual_reconnect_after_a_failed_connect():
    """Also when the network task has ended after a failed first connect."""
    async with AsyncioPahoClient(reconnect_on_failure=False) as client:
        client.connect_async("127.0.0.1", _unused_port())
        await _wait_until(lambda: client._stopped_reason is not None)
        await _wait_until(lambda: bool(client._loop_misc_task.done()))
        with pytest.raises(OSError):
            client.reconnect()
        with pytest.raises(AsyncioMqttPublishError, match="connection failed"):
            await asyncio.wait_for(client.asyncio_publish("t", b"x", qos=1), 5)


@pytest.mark.broker
async def test_qos0_publish_waiting_when_connect_async_reconnects_raises():
    """A QoS 0 message not sent when connect_async() reconnects is lost.

    asyncio_publish raises AsyncioMqttPublishError, and the client works on the
    new connection.
    """
    async with AsyncioPahoClient() as client:
        await client.asyncio_connect(MQTT_HOST, MQTT_PORT)
        publish = asyncio.create_task(
            client.asyncio_publish(_topic(), b"x" * 50000, qos=0)
        )
        await asyncio.sleep(0)  # The client writes from the event loop.
        client.connect_async(MQTT_HOST, MQTT_PORT)
        with pytest.raises(AsyncioMqttPublishError):
            await asyncio.wait_for(publish, 5)
        await _wait_until(client.is_connected, 10)
        assert await asyncio.wait_for(client.asyncio_publish(_topic(), b"x"), 5)


@pytest.mark.broker
@pytest.mark.parametrize("operation", ["subscribe", "unsubscribe"])
async def test_empty_topic_list_raises_value_error(operation):
    """An empty topic list raises ValueError, and the connection stays."""
    async with AsyncioPahoClient() as client:
        await client.asyncio_connect(MQTT_HOST, MQTT_PORT)
        sock = client.socket()
        call = getattr(client, f"asyncio_{operation}")
        with pytest.raises(ValueError):
            await asyncio.wait_for(call([]), 5)
        assert client.socket() is sock


# --- Refusals by the broker ---------------------------------------------------


def _acking_broker(
    protocol: int,
    connack: int | None = 0,
    suback: list[int] | None = None,
    unsuback: list[int] | None = None,
    puback: int = 0,
    pubrec: int | None = 0,
    pubcomp: int | None = 0,
) -> Callable[[int, bytes], bytes]:
    """An answer for _fake_broker that acks with the given reason codes.

    The CONNACK has the code connack, a SUBACK or UNSUBACK the given codes, a
    PUBACK the code puback, and a PUBREC the code pubrec. A PUBREL gets a
    PUBCOMP with the code pubcomp, without a code for 0. None sends no ack.
    The codes in PUBACK, PUBREC and PUBCOMP are for MQTT 5 only.
    """
    mqtt5 = protocol == paho.MQTTv5
    properties = b"\x00" if mqtt5 else b""

    def answer(first_byte: int, body: bytes) -> bytes:
        kind = first_byte & 0xF0
        if kind == 0x10 and connack is not None:  # CONNECT: CONNACK.
            return _mqtt_packet(0x20, bytes([0, connack]) + properties)
        if kind == 0x80 and suback is not None:  # SUBSCRIBE: SUBACK.
            return _mqtt_packet(0x90, body[:2] + properties + bytes(suback))
        if kind == 0xA0 and unsuback is not None:  # UNSUBSCRIBE: UNSUBACK.
            return _mqtt_packet(0xB0, body[:2] + properties + bytes(unsuback))
        if kind == 0x30:  # PUBLISH
            topic_end = 2 + int.from_bytes(body[:2], "big")
            mid = body[topic_end : topic_end + 2]
            qos = (first_byte >> 1) & 3
            if qos == 1:
                return _mqtt_packet(0x40, mid + bytes([puback]))
            if qos == 2 and pubrec is not None:
                return _mqtt_packet(0x50, mid + bytes([pubrec]))
        if kind == 0x60 and pubcomp is not None:  # PUBREL: PUBCOMP.
            return _mqtt_packet(0x70, body[:2] + (bytes([pubcomp]) if pubcomp else b""))
        return b""

    return answer


@asynccontextmanager
async def _client_of(
    answer: Callable[[int, bytes], bytes], protocol: int
) -> AsyncIterator[AsyncioPahoClient]:
    """A client connected to a _fake_broker that answers with answer."""
    client = AsyncioPahoClient(protocol=protocol)
    async with _fake_broker(answer) as port, client:
        await asyncio.wait_for(client.asyncio_connect("127.0.0.1", port), 5)
        yield client


def _topics(count: int) -> list[tuple[str, int]]:
    return [(f"t/{i}", 1) for i in range(count)]


@pytest.mark.parametrize(
    ("protocol", "codes"),
    [
        (paho.MQTTv311, [0x80]),
        (paho.MQTTv5, [0x87]),
        (paho.MQTTv5, [0x01, 0x87]),
    ],
    ids=["3.1.1", "5", "5 partly granted"],
)
async def test_refused_subscribe_raises_with_the_reason_codes(protocol, codes):
    """A SUBACK with a failure raises, with all its codes on the exception.

    Also when it grants some of the topics: the caller sees which.
    """
    answer = _acking_broker(protocol, suback=codes)
    async with _client_of(answer, protocol) as client:
        with pytest.raises(AsyncioMqttSubscribeError) as excinfo:
            await asyncio.wait_for(client.asyncio_subscribe(_topics(len(codes))), 5)
    assert excinfo.value.reason_codes == codes
    assert all(isinstance(code, ReasonCode) for code in excinfo.value.reason_codes)


@pytest.mark.parametrize(
    ("protocol", "codes"),
    [(paho.MQTTv311, [0x01]), (paho.MQTTv5, [0x01, 0x02])],
    ids=["3.1.1", "5"],
)
async def test_granted_subscribe_returns_the_reason_codes(protocol, codes):
    """asyncio_subscribe returns the reason codes of the SUBACK."""
    answer = _acking_broker(protocol, suback=codes)
    async with _client_of(answer, protocol) as client:
        result = await asyncio.wait_for(
            client.asyncio_subscribe(_topics(len(codes))), 5
        )
    assert result == codes
    assert all(isinstance(code, ReasonCode) for code in result)


async def test_refused_unsubscribe_raises_with_the_reason_codes():
    """An UNSUBACK with a failure raises, with all its codes on the exception."""
    answer = _acking_broker(paho.MQTTv5, unsuback=[0x11, 0x87])
    async with _client_of(answer, paho.MQTTv5) as client:
        with pytest.raises(AsyncioMqttUnsubscribeError) as excinfo:
            await asyncio.wait_for(client.asyncio_unsubscribe(["t/0", "t/1"]), 5)
    assert excinfo.value.reason_codes == [0x11, 0x87]


@pytest.mark.parametrize(
    ("protocol", "codes"),
    [(paho.MQTTv311, []), (paho.MQTTv5, [0x00, 0x11])],
    ids=["3.1.1", "5"],
)
async def test_unsubscribe_returns_the_reason_codes(protocol, codes):
    """asyncio_unsubscribe returns the reason codes of the UNSUBACK.

    An UNSUBACK has no codes in MQTT 3.1.1. No subscription found is not a
    failure.
    """
    answer = _acking_broker(protocol, unsuback=codes)
    async with _client_of(answer, protocol) as client:
        result = await asyncio.wait_for(client.asyncio_unsubscribe(["t/0", "t/1"]), 5)
    assert result == codes


@pytest.mark.parametrize("qos", [1, 2])
async def test_refused_publish_raises_with_the_reason_code(qos):
    """A PUBACK or PUBREC with a failure raises, with the code on the exception.

    Paho ignores the code of a PUBREC, and reports the message as published
    when the PUBCOMP arrives.
    """
    answer = _acking_broker(paho.MQTTv5, puback=0x87, pubrec=0x87)
    async with _client_of(answer, paho.MQTTv5) as client:
        with pytest.raises(AsyncioMqttPublishError) as excinfo:
            await asyncio.wait_for(client.asyncio_publish("t", b"x", qos=qos), 5)
    assert excinfo.value.reason_code == "Not authorized"
    assert isinstance(excinfo.value.reason_code, ReasonCode)


@pytest.mark.parametrize(
    "pubcomp", [None, 0x92], ids=["no PUBCOMP", "PUBCOMP not found"]
)
async def test_refused_qos2_publish_raises_at_the_pubrec(pubcomp):
    """A PUBREC with a failure ends the exchange: the call does not wait.

    Paho still sends PUBREL. A broker may not answer it, or answer that it
    does not know the message, as MQTT 5 says.
    """
    answer = _acking_broker(paho.MQTTv5, pubrec=0x97, pubcomp=pubcomp)
    async with _client_of(answer, paho.MQTTv5) as client:
        with pytest.raises(AsyncioMqttPublishError) as excinfo:
            await asyncio.wait_for(client.asyncio_publish("t", b"x", qos=2), 5)
    assert excinfo.value.reason_code == "Quota exceeded"


async def test_qos2_publish_accepted_in_its_pubrec_returns_the_mid():
    """A PUBCOMP with a failure after a PUBREC with success is not a refusal.

    The broker accepted the message in the PUBREC. It answers a PUBREL it does
    not know with Packet identifier not found, for example after a reconnect
    in which it lost the session.
    """
    answer = _acking_broker(paho.MQTTv5, pubrec=0x00, pubcomp=0x92)
    async with _client_of(answer, paho.MQTTv5) as client:
        mid = await asyncio.wait_for(client.asyncio_publish("t", b"x", qos=2), 5)
    assert isinstance(mid, int)


@pytest.mark.parametrize("qos", [1, 2])
async def test_publish_with_a_success_code_returns_the_mid(qos):
    """No matching subscribers is not a failure."""
    answer = _acking_broker(paho.MQTTv5, puback=0x10, pubrec=0x10)
    async with _client_of(answer, paho.MQTTv5) as client:
        mid = await asyncio.wait_for(client.asyncio_publish("t", b"x", qos=qos), 5)
    assert isinstance(mid, int)


@pytest.mark.parametrize(
    ("call", "error", "attribute"),
    [
        (lambda c: c.asyncio_subscribe("t"), AsyncioMqttSubscribeError, "reason_codes"),
        (
            lambda c: c.asyncio_unsubscribe("t"),
            AsyncioMqttUnsubscribeError,
            "reason_codes",
        ),
        (
            lambda c: c.asyncio_publish("t", b"x", qos=2),
            AsyncioMqttPublishError,
            "reason_code",
        ),
    ],
    ids=["subscribe", "unsubscribe", "publish"],
)
async def test_call_that_gets_no_answer_has_no_reason_code(call, error, attribute):
    """A call that fails because the client disconnected has no reason code."""
    answer = _acking_broker(paho.MQTTv5, pubrec=None)  # Acks only CONNECT.
    async with _client_of(answer, paho.MQTTv5) as client:
        task = asyncio.create_task(call(client))
        await _wait_until(lambda: bool(client._pending_calls))
        client.disconnect()
        with pytest.raises(error) as excinfo:
            await asyncio.wait_for(task, 5)
    assert getattr(excinfo.value, attribute) is None


async def test_connect_that_is_not_established_has_no_reason_code():
    """asyncio_connect that fails because the client disconnected has no code."""
    no_connack = _acking_broker(paho.MQTTv311, connack=None)
    async with _fake_broker(no_connack) as port, AsyncioPahoClient() as client:
        task = asyncio.create_task(client.asyncio_connect("127.0.0.1", port))
        await _wait_until(lambda: bool(client._pending_calls))
        client.disconnect()
        with pytest.raises(AsyncioMqttConnectError) as excinfo:
            await asyncio.wait_for(task, 5)
    assert excinfo.value.reason_code is None


async def test_refused_connect_disconnects_without_the_refusal(monkeypatch):
    """After a refused CONNACK, the client disconnects without arguments.

    Not with the code of the CONNACK as its own, nor the properties of CONNECT.
    Paho has closed the socket, so nothing is sent either way.
    """
    calls: list[tuple[Any, ...]] = []
    disconnect = paho.Client.disconnect

    def spy(self: paho.Client, *args: Any, **kwargs: Any) -> Any:
        calls.append(args + tuple(kwargs.values()))
        return disconnect(self, *args, **kwargs)

    monkeypatch.setattr(paho.Client, "disconnect", spy)
    answer = _acking_broker(paho.MQTTv5, connack=0x87)
    properties = Properties(PacketTypes.CONNECT)
    properties.SessionExpiryInterval = 60
    client = AsyncioPahoClient(protocol=paho.MQTTv5)
    async with _fake_broker(answer) as port, client:
        with pytest.raises(AsyncioMqttAuthError):
            await asyncio.wait_for(
                client.asyncio_connect("127.0.0.1", port, properties=properties), 5
            )
        assert calls == [(None, None)]


# --- Callbacks and listeners ------------------------------------------------


@pytest.mark.broker
async def test_high_priority_listener_first_and_removed_from_inside_a_listener():
    """A high-priority listener runs first, and may remove itself."""
    topic = _topic()
    order: list[str] = []

    async def high(*args: Any) -> None:
        order.append("high")
        remove_high()

    async def normal(*args: Any) -> None:
        order.append("normal")

    async with AsyncioPahoClient() as client:
        client.asyncio_listeners.add_on_publish(normal)
        remove_high = client.asyncio_listeners.add_on_publish(high, is_high_pri=True)
        await client.asyncio_connect(MQTT_HOST, MQTT_PORT)
        await client.asyncio_publish(topic, b"1", qos=1)
        await _wait_until(lambda: len(order) == 2)
        await client.asyncio_publish(topic, b"2", qos=1)
        await _wait_until(lambda: len(order) == 3)
    assert order == ["high", "normal", "normal"]


@pytest.mark.broker
async def test_async_message_callback_add_gets_only_its_topics():
    """A topic listener gets its topics, and on_message listeners the rest."""
    base = _topic()
    by_topic: list[str] = []
    others: list[str] = []

    async def on_topic(c: Any, u: Any, msg: paho.MQTTMessage) -> None:
        by_topic.append(msg.topic)

    async def on_message(c: Any, u: Any, msg: paho.MQTTMessage) -> None:
        others.append(msg.topic)

    async with AsyncioPahoClient() as client:
        client.asyncio_listeners.message_callback_add(f"{base}/a/+", on_topic)
        client.asyncio_listeners.add_on_message(on_message)
        await client.asyncio_connect(MQTT_HOST, MQTT_PORT)
        await client.asyncio_subscribe(f"{base}/#", qos=1)
        await client.asyncio_publish(f"{base}/a/1", b"x", qos=1)
        await client.asyncio_publish(f"{base}/b/1", b"x", qos=1)
        await _wait_until(lambda: bool(by_topic and others))
        client.message_callback_remove(f"{base}/a/+")
        await client.asyncio_publish(f"{base}/a/2", b"x", qos=1)
        await _wait_until(lambda: len(others) == 2)
    assert by_topic == [f"{base}/a/1"]
    assert others == [f"{base}/b/1", f"{base}/a/2"]


@pytest.mark.broker
@pytest.mark.parametrize("protocol", [paho.MQTTv311, paho.MQTTv5])
async def test_ack_listeners_get_the_arguments_of_the_protocol(protocol):
    """Listeners get Paho's version 2 callback arguments, for both protocols."""
    expected = {"subscribe": 5, "unsubscribe": 5, "publish": 5}
    counts: dict[str, int] = {}

    def recorder(name: str) -> Callable[..., Any]:
        async def listener(*args: Any) -> None:
            counts[name] = len(args)

        return listener

    async with AsyncioPahoClient(protocol=protocol) as client:
        for name in expected:
            getattr(client.asyncio_listeners, f"add_on_{name}")(recorder(name))
        await client.asyncio_connect(MQTT_HOST, MQTT_PORT)
        topic = _topic()
        await client.asyncio_subscribe(topic)
        await client.asyncio_unsubscribe(topic)
        await client.asyncio_publish(topic, b"x", qos=1)
        await _wait_until(lambda: len(counts) == 3)
    assert counts == expected


@pytest.mark.broker
async def test_userdata_reaches_listeners():
    """Listeners get the userdata given to the constructor or user_data_set()."""
    seen: list[Any] = []

    async def on_publish(c: Any, userdata: Any, mid: int, *_: Any) -> None:
        seen.append(userdata)

    async with AsyncioPahoClient(userdata="constructor") as client:
        client.asyncio_listeners.add_on_publish(on_publish)
        await client.asyncio_connect(MQTT_HOST, MQTT_PORT)
        await client.asyncio_publish(_topic(), b"x", qos=1)
        await _wait_until(lambda: len(seen) == 1)
        client.user_data_set("later")
        await client.asyncio_publish(_topic(), b"x", qos=1)
        await _wait_until(lambda: len(seen) == 2)
    assert seen == ["constructor", "later"]


@pytest.mark.broker
async def test_suppress_exceptions_keeps_the_connection():
    """With Paho's suppress_exceptions, a raising callback is only logged."""
    topic = _topic()
    calls: list[bytes] = []

    def on_message(c: Any, u: Any, msg: paho.MQTTMessage) -> None:
        calls.append(msg.payload)
        raise ValueError("from on_message")

    async with AsyncioPahoClient() as client:
        client.suppress_exceptions = True
        client.on_message = on_message
        await client.asyncio_connect(MQTT_HOST, MQTT_PORT)
        sock = client.socket()
        await client.asyncio_subscribe(topic, qos=1)
        await client.asyncio_publish(topic, b"x", qos=1)
        await _wait_until(lambda: bool(calls))
        await asyncio.wait_for(client.asyncio_publish(topic, b"y", qos=1), 5)
        assert client.socket() is sock


@pytest.mark.parametrize(
    "name",
    [
        "on_publish",
        "on_subscribe",
        "on_unsubscribe",
        "on_disconnect",
        "on_socket_register_write",
        "on_socket_unregister_write",
    ],
)
async def test_reading_a_callback_property_gives_the_clients_callback(name):
    """Reading the property gives the client's callback, also after set or None."""
    client = AsyncioPahoClient()
    own = getattr(client, name)
    assert callable(own)
    setattr(client, name, lambda *args: None)
    assert getattr(client, name) == own
    setattr(client, name, None)
    assert getattr(client, name) == own


async def test_user_callback_that_raised_is_called_again():
    """A user callback that raised is called the next time too."""
    calls: list[int] = []

    def on_subscribe(*args: Any) -> None:
        calls.append(1)
        raise ValueError("from on_subscribe")

    client = AsyncioPahoClient()
    client.on_subscribe = on_subscribe
    for _ in range(2):
        with pytest.raises(ValueError):
            client.on_subscribe(client, None, 1, [], Properties(PacketTypes.SUBACK))
    assert calls == [1, 1]


@pytest.mark.parametrize("name", ["on_connect", "on_connect_fail"])
async def test_asyncio_connect_refuses_a_sync_connect_callback(name):
    """asyncio_connect needs on_connect for itself: listeners are used instead."""
    async with AsyncioPahoClient() as client:
        setattr(client, name, lambda *args: None)
        with pytest.raises(RuntimeError, match="asyncio_listeners"):
            await client.asyncio_connect(MQTT_HOST, MQTT_PORT)


async def _one_argument(arg: Any) -> None:
    pass


@pytest.mark.broker
async def test_connect_listener_that_fails_when_called_leaves_the_connect(caplog):
    """asyncio_connect returns, and the other on_connect listeners are called."""
    called: list[str] = []

    async def good(*args: Any) -> None:
        called.append("good")

    def plain(*args: Any) -> None:
        called.append("plain")

    logger = logging.getLogger("asyncio_paho.test")
    caplog.set_level(logging.WARNING, logger=logger.name)
    async with AsyncioPahoClient() as client:
        client.enable_logger(logger)
        client.asyncio_listeners.add_on_connect(plain)
        client.asyncio_listeners.add_on_connect(good)
        result = await asyncio.wait_for(client.asyncio_connect(MQTT_HOST, MQTT_PORT), 5)
        assert isinstance(result, ReasonCode)
        assert result == "Success"
        assert await asyncio.wait_for(client.asyncio_publish(_topic(), b"x", qos=1), 5)
    assert called == ["plain", "good"]
    assert "must return an awaitable" in caplog.text


@pytest.mark.broker
@pytest.mark.parametrize(
    ("bad_listener", "logged"),
    [(lambda *args: None, "must return an awaitable"), (_one_argument, "argument")],
)
@pytest.mark.parametrize("add", ["add_on_message", "message_callback_add"])
async def test_listener_that_fails_when_called_is_logged_and_others_run(
    caplog, add, bad_listener, logged
):
    """A listener that raises when called, or returns no awaitable, is logged.

    The connection stays, and the other listeners are called. Before, the
    error was raised in Paho's callback, which closed the connection.
    """
    topic = _topic()
    received: list[str] = []

    async def good(client: Any, userdata: Any, msg: paho.MQTTMessage) -> None:
        received.append("async def")

    async def wrapped(tag: str, client: Any, userdata: Any, msg: Any) -> None:
        received.append(tag)

    logger = logging.getLogger("asyncio_paho.test")
    caplog.set_level(logging.WARNING, logger=logger.name)
    async with AsyncioPahoClient() as client:
        client.enable_logger(logger)
        listeners = client.asyncio_listeners
        callbacks = (
            bad_listener,
            good,
            lambda *args: wrapped("lambda", *args),
            # An awaitable that is not a coroutine.
            lambda *args: asyncio.ensure_future(wrapped("task", *args)),
        )
        # One callback per filter, so filters that all match the topic.
        filters = (topic, "asyncio-paho/test/+", f"{topic}/#", "asyncio-paho/#")
        for sub, listener in zip(filters, callbacks, strict=True):
            if add == "message_callback_add":
                listeners.message_callback_add(sub, listener)
            else:
                listeners.add_on_message(listener)
        await client.asyncio_connect(MQTT_HOST, MQTT_PORT)
        sock = client.socket()
        await client.asyncio_subscribe(topic, qos=1)
        await client.asyncio_publish(topic, b"x", qos=1)
        await _wait_until(lambda: len(received) == 3)
        assert client.socket() is sock
    assert sorted(received) == ["async def", "lambda", "task"]
    assert logged in caplog.text


@pytest.mark.broker
async def test_removing_a_listener_twice_removes_one_registration():
    """The handle that add_on_* returns removes its own registration only."""
    calls: list[int] = []

    async def on_publish(*args: Any) -> None:
        calls.append(1)

    async with AsyncioPahoClient() as client:
        remove = client.asyncio_listeners.add_on_publish(on_publish)
        client.asyncio_listeners.add_on_publish(on_publish)
        remove()
        remove()
        await client.asyncio_connect(MQTT_HOST, MQTT_PORT)
        await client.asyncio_publish(_topic(), b"x", qos=1)
    assert calls == [1]  # Exit waits for the listener tasks.


@pytest.mark.broker
@pytest.mark.parametrize(
    "name", ["on_socket_register_write", "on_socket_unregister_write"]
)
async def test_subclass_that_hides_a_write_callback_gets_a_clear_error(
    monkeypatch, name
):
    """As for the ack callbacks, a hidden write callback raises TypeError.

    Before, the client never wrote, and nothing said why.
    """
    monkeypatch.setattr(AsyncioPahoClient, "_DISCONNECT_TIMEOUT", 0.5)

    def callback(self: Any, client: Any, userdata: Any, sock: Any) -> None:
        pass

    client_class = type("Client", (AsyncioPahoClient,), {name: callback})
    async with client_class() as client:
        with pytest.raises(TypeError, match=name):
            await asyncio.wait_for(client.asyncio_connect(MQTT_HOST, MQTT_PORT), 3)
        with pytest.raises(TypeError, match=name):
            client.connect_async(MQTT_HOST, MQTT_PORT)


# --- Construction ------------------------------------------------------------


@pytest.mark.parametrize("version", [paho.CallbackAPIVersion.VERSION1, 1])
async def test_callback_api_version_1_is_refused(version):
    """Only version 2 of Paho's callback API is supported, also given as 1."""
    with pytest.raises(ValueError, match="VERSION2"):
        AsyncioPahoClient(version)


async def test_client_id_first_gets_pahos_migration_error():
    """A client id given first, as before Paho 2, gets Paho's own error."""
    with pytest.raises(TypeError, match="callback_api_version"):
        AsyncioPahoClient("my-client-id")


# --- Event loop ---------------------------------------------------------------


def test_client_without_a_running_loop_raises():
    """Without loop=, the client needs a running event loop."""
    with pytest.raises(RuntimeError):
        AsyncioPahoClient()


@pytest.mark.broker
async def test_disconnect_from_another_thread_raises_and_keeps_the_connection():
    """disconnect() from another thread than the loop's raises RuntimeError.

    Before, it scheduled a task from the wrong thread, which never ran.
    """
    async with AsyncioPahoClient() as client:
        await client.asyncio_connect(MQTT_HOST, MQTT_PORT)
        sock = client.socket()
        loop = asyncio.get_running_loop()
        with pytest.raises(RuntimeError, match="thread"):
            await loop.run_in_executor(None, client.disconnect)
        assert client.socket() is sock
        assert await asyncio.wait_for(client.asyncio_publish(_topic(), b"x", qos=1), 5)


@pytest.mark.broker
def test_client_made_outside_the_loop_with_explicit_loop_works():
    """With loop=, the client can be made before the loop runs."""
    loop = asyncio.SelectorEventLoop()
    try:
        client = AsyncioPahoClient(loop=loop)

        async def run() -> None:
            async with client:
                await client.asyncio_connect(MQTT_HOST, MQTT_PORT)
                assert await client.asyncio_publish(_topic(), b"x", qos=1)

        loop.run_until_complete(run())
    finally:
        loop.close()
