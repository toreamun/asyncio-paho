"""AsyncioPahoClient integration tests."""

from __future__ import annotations

import asyncio
import gc
import logging
import queue
import shutil
import socket
import ssl
import subprocess
import threading
import uuid
from collections.abc import Callable, Coroutine
from typing import Any

import paho.mqtt.client as paho
import pytest
from paho.mqtt.packettypes import PacketTypes
from paho.mqtt.properties import Properties
from paho.mqtt.reasoncodes import ReasonCode

from asyncio_paho import AsyncioPahoClient
from asyncio_paho.client import (
    AsyncioMqttAuthError,
    AsyncioMqttConnectError,
    AsyncioMqttPublishError,
    AsyncioMqttSubscribeError,
    AsyncioMqttUnsubscribeError,
)

from .broker_config import MQTT_HOST, MQTT_PORT, MQTT_PORT_AUTH
from .helpers import _mqtt_packet, _wait_until
from .proxy import DroppingProxy

TOPIC = "asyncioclient"


@pytest.mark.asyncio
@pytest.mark.broker
async def test_connect_publish_subscribe(caplog):
    """Test connect."""
    caplog.set_level(logging.DEBUG)
    loop = asyncio.get_running_loop()

    subscribed_future = loop.create_future()
    done_future = loop.create_future()
    subscribe_result: tuple[int, int] = (-1, -1)
    test_topic = f"{TOPIC}/{uuid.uuid4()}"

    def on_connect(
        client: paho.Client, userdata: Any, flags_dict: Any, result: Any, _props: Any
    ) -> None:
        nonlocal subscribe_result
        subscribe_result = client.subscribe(test_topic)

        assert subscribe_result[0] == paho.MQTT_ERR_SUCCESS

        print(
            f"Connected and subscribed to topic {test_topic} "
            f"with result {subscribe_result}"
        )

    def on_connect_fail(client: paho.Client, userdata: Any) -> None:
        print("Connect failed")

    def on_subscribe(
        client: paho.Client, userdata: Any, mid: int, granted_qos: Any, _props: Any
    ) -> None:
        print("Subscription done.")

        nonlocal subscribe_result
        assert mid == subscribe_result[1]

        subscribed_future.set_result(None)

    def on_message(client, userdata, msg: paho.MQTTMessage):
        print(f"Received from {msg.topic}: {msg.payload!s}")
        done_future.set_result(msg.payload)

    def on_log(client, userdata, level, buf):
        print(f"LOG: {buf}")

    async with AsyncioPahoClient(loop=loop) as client:
        client.on_connect = on_connect
        client.on_connect_fail = on_connect_fail
        client.on_subscribe = on_subscribe
        client.on_message = on_message
        client.on_log = on_log

        client.connect_async(MQTT_HOST, MQTT_PORT)

        # wait for subscription be done before publishing
        await subscribed_future
        client.publish(test_topic, "this is a test")

        received = await done_future

        assert received == b"this is a test"


@pytest.mark.asyncio
@pytest.mark.broker
@pytest.mark.parametrize("protocol", [paho.MQTTv31, paho.MQTTv311, paho.MQTTv5])
@pytest.mark.parametrize("qos", [0, 1, 2])
async def test_async_connect_publish_subscribe(caplog, protocol, qos):
    """Test connect."""
    caplog.set_level(logging.DEBUG)
    loop = asyncio.get_running_loop()
    subscribed_future = loop.create_future()
    received_future = loop.create_future()
    test_topic = f"{TOPIC}/{protocol}/{uuid.uuid4()}"

    async def on_connect() -> None:
        subscribe_result = await client.asyncio_subscribe(test_topic, qos=2)
        assert subscribe_result[0] == paho.MQTT_ERR_SUCCESS
        print(
            f"Connected and subscribed to topic {test_topic} "
            f"with result {subscribe_result}"
        )
        nonlocal subscribed_future
        subscribed_future.set_result(subscribe_result)

    async def on_connect_v3_async(
        client: AsyncioPahoClient,
        userdata: Any,
        flags_dict: dict[str, Any],
        result: Any,
        _props: Any,
    ) -> None:
        await on_connect()

    async def on_connect_v5_async(
        client: AsyncioPahoClient,
        userdata: Any,
        flags: dict[str, Any],
        reason_code: paho.ReasonCode,
        properties: paho.Properties,
    ) -> None:
        await on_connect()

    async def on_message_async(client, userdata, msg: paho.MQTTMessage):
        print(f"Received from {msg.topic}: {msg.payload!s}")
        nonlocal received_future
        received_future.set_result(msg)

    async with AsyncioPahoClient(loop=loop, protocol=protocol) as client:
        if protocol == paho.MQTTv5:
            #            client.asyncio_listeners.add_on_connect(on_connect_v3_async)
            client.asyncio_listeners.add_on_connect(on_connect_v5_async)
        else:
            client.asyncio_listeners.add_on_connect(on_connect_v3_async)

        client.asyncio_listeners.add_on_message(on_message_async)
        client.on_log = lambda client, userdata, level, buf: print(f"LOG: {buf}")

        await client.asyncio_connect(MQTT_HOST, MQTT_PORT)
        await subscribed_future

        await client.asyncio_publish(test_topic, "this is a test", qos=qos)
        received: paho.MQTTMessage = await received_future
        assert received.payload == b"this is a test"
        assert received.qos == qos


@pytest.mark.asyncio
@pytest.mark.broker
@pytest.mark.parametrize("protocol", [paho.MQTTv31, paho.MQTTv311, paho.MQTTv5])
@pytest.mark.parametrize("qos", [0, 1, 2])
async def test_async_connect_publish_subscribe_retained(caplog, protocol, qos):
    """Test connect."""
    caplog.set_level(logging.DEBUG)
    loop = asyncio.get_running_loop()
    received_future = loop.create_future()
    test_topic = f"{TOPIC}/{uuid.uuid4()}"

    async with AsyncioPahoClient(loop=loop, protocol=protocol) as client_send:
        client_send.on_log = lambda client, userdata, level, buf: print(f"LOG: {buf}")
        await client_send.asyncio_connect(MQTT_HOST, MQTT_PORT)
        await client_send.asyncio_publish(
            test_topic, "this is a test", qos=qos, retain=True
        )

    async def on_message_async(client, userdata, msg: paho.MQTTMessage):
        print(f"Received from {msg.topic}: {msg.payload!s}")
        nonlocal received_future
        received_future.set_result(msg)

    async with AsyncioPahoClient(loop=loop, protocol=protocol) as client_retained:
        client_retained.on_log = lambda client, userdata, level, buf: print(
            f"LOG: {buf}"
        )
        client_retained.asyncio_listeners.add_on_message(on_message_async)
        await client_retained.asyncio_connect(MQTT_HOST, MQTT_PORT)
        await client_retained.asyncio_subscribe(test_topic)

        received: paho.MQTTMessage = await received_future
        assert received.payload == b"this is a test"
        assert received.retain == 1

        # remove retained
        await client_retained.asyncio_publish(test_topic, None)


def _run_on_selector_loop(coro: Coroutine[Any, Any, None]) -> None:
    """Run coro on a SelectorEventLoop, which the client needs on Windows."""
    loop = asyncio.SelectorEventLoop()
    try:
        loop.run_until_complete(coro)
    finally:
        loop.close()


def test_connect_connection_refused(caplog):
    """Test ConnectionRefusedError."""
    caplog.set_level(logging.DEBUG)

    async def connect() -> None:
        async with AsyncioPahoClient() as client:
            with pytest.raises(ConnectionRefusedError):
                await client.asyncio_connect("127.0.0.1", 1)

    _run_on_selector_loop(connect())


@pytest.mark.asyncio
@pytest.mark.broker
@pytest.mark.parametrize("protocol", [paho.MQTTv311, paho.MQTTv5])
async def test_connect_not_authorised(protocol):
    """A rejected username or password raises AsyncioMqttAuthError."""
    async with AsyncioPahoClient(protocol=protocol) as client:
        client.username_pw_set("test-user", "wrong-password")
        with pytest.raises(AsyncioMqttAuthError) as excinfo:
            await client.asyncio_connect(MQTT_HOST, MQTT_PORT_AUTH)

    # Bad username or password, or not authorised. Mosquitto answers the latter.
    # Paho gives the MQTT 5 reason codes also for MQTT 3.1.1.
    assert excinfo.value.result_code in {134, 135}
    assert isinstance(excinfo.value.result_code, int)
    assert "auth" in str(excinfo.value).lower()


@pytest.mark.asyncio
@pytest.mark.broker
@pytest.mark.parametrize("protocol", [paho.MQTTv311, paho.MQTTv5])
async def test_connect_authorised(protocol):
    """The right username and password connect."""
    async with AsyncioPahoClient(protocol=protocol) as client:
        client.username_pw_set("test-user", "test-password")
        await client.asyncio_connect(MQTT_HOST, MQTT_PORT_AUTH)
        assert client.is_connected()


@pytest.mark.asyncio
@pytest.mark.broker
@pytest.mark.parametrize("protocol", [paho.MQTTv311, paho.MQTTv5])
async def test_asyncio_unsubscribe(capsys, protocol):
    """asyncio_unsubscribe waits for UNSUBACK, and no messages arrive after it."""
    test_topic = f"{TOPIC}/{uuid.uuid4()}"
    received: list[bytes] = []
    unsubscribed_mids: list[int] = []

    async def on_message_async(client, userdata, msg: paho.MQTTMessage):
        received.append(msg.payload)

    async def on_unsubscribe_async(client, userdata, mid, *args):
        unsubscribed_mids.append(mid)

    async with AsyncioPahoClient(protocol=protocol) as client:
        client.asyncio_listeners.add_on_message(on_message_async)
        client.asyncio_listeners.add_on_unsubscribe(on_unsubscribe_async)
        await client.asyncio_connect(MQTT_HOST, MQTT_PORT)
        await client.asyncio_subscribe(test_topic, qos=1)
        await client.asyncio_publish(test_topic, "before", qos=1)
        await _wait_until(lambda: received == [b"before"])

        result = await client.asyncio_unsubscribe(test_topic)
        assert result is not None
        assert result[0] == paho.MQTT_ERR_SUCCESS
        await _wait_until(lambda: unsubscribed_mids == [result[1]])

        await client.asyncio_publish(test_topic, "after", qos=1)
        await asyncio.sleep(0.5)  # Give a stray message time to arrive.

    assert received == [b"before"]

    # The library must not write to stdout.
    assert capsys.readouterr().out == ""


@pytest.mark.asyncio
@pytest.mark.broker
async def test_asyncio_unsubscribe_list_of_topics():
    """asyncio_unsubscribe accepts a list of topics, like Paho's unsubscribe."""
    topics = [f"{TOPIC}/{uuid.uuid4()}", f"{TOPIC}/{uuid.uuid4()}"]
    async with AsyncioPahoClient() as client:
        await client.asyncio_connect(MQTT_HOST, MQTT_PORT)
        await client.asyncio_subscribe([(topic, 0) for topic in topics])
        result = await client.asyncio_unsubscribe(topics)
        assert result is not None
        assert result[0] == paho.MQTT_ERR_SUCCESS


@pytest.mark.asyncio
@pytest.mark.broker
async def test_user_socket_callbacks_after_reconnect():
    """Setting Paho's on_socket_* callbacks must not break the event loop.

    The client registers its socket with the event loop in these callbacks. If
    a user callback replaced them, the closed socket stayed registered, and a
    new socket that got the same file descriptor failed with FileNotFoundError.
    """
    loop = asyncio.get_running_loop()
    loop_errors: list[dict[str, Any]] = []
    loop.set_exception_handler(lambda _, context: loop_errors.append(context))
    calls: list[str] = []
    connects = 0

    async def on_connect_async(*args: Any) -> None:
        nonlocal connects
        connects += 1

    proxy = DroppingProxy(MQTT_HOST, MQTT_PORT)
    await proxy.start()
    try:
        async with AsyncioPahoClient() as client:
            client.reconnect_delay_set(0, 1)
            client.on_socket_open = lambda c, u, s: calls.append("open")
            client.on_socket_close = lambda c, u, s: calls.append("close")
            client.on_socket_register_write = lambda c, u, s: calls.append("write")
            client.on_socket_unregister_write = lambda c, u, s: calls.append("unwrite")
            client.asyncio_listeners.add_on_connect(on_connect_async)
            await asyncio.wait_for(client.asyncio_connect("127.0.0.1", proxy.port), 5)

            proxy.drop()
            await _wait_until(lambda: "close" in calls)

            # New sockets may get the file descriptor of the client's old socket.
            for _ in range(5):
                _, writer = await asyncio.open_connection(MQTT_HOST, MQTT_PORT)
                writer.close()
                await writer.wait_closed()
            await _wait_until(lambda: connects == 2, timeout=10)
    finally:
        await proxy.close()
        loop.set_exception_handler(None)

    assert loop_errors == []
    assert calls.count("open") == 2
    assert "close" in calls


async def test_user_socket_callbacks_are_chained():
    """The client's write callbacks do their own work, then call the user's.

    on_socket_open and on_socket_close are Paho's own: the client does its
    socket work elsewhere, so a user callback set there is kept as in Paho.
    """
    loop = asyncio.get_running_loop()
    calls: list[str] = []
    sock, other = socket.socketpair()

    def on_open(c: Any, u: Any, s: Any) -> None:
        calls.append("open")

    def on_close(c: Any, u: Any, s: Any) -> None:
        calls.append("close")

    try:
        async with AsyncioPahoClient() as client:
            client.on_socket_open = on_open
            client.on_socket_close = on_close
            client.on_socket_register_write = lambda c, u, s: calls.append("write")
            client.on_socket_unregister_write = lambda c, u, s: calls.append("unwrite")
            assert client.on_socket_open is on_open
            assert client.on_socket_close is on_close

            # Paho calls its write callbacks through these properties.
            client.on_socket_register_write(client, None, sock)
            assert loop.remove_writer(sock)  # The client registered the writer.
            loop.add_writer(sock, lambda: None)
            client.on_socket_unregister_write(client, None, sock)
            assert not loop.remove_writer(sock)  # The client removed it.
    finally:
        sock.close()
        other.close()

    assert calls == ["write", "unwrite"]


@pytest.mark.asyncio
@pytest.mark.broker
async def test_exit_waits_for_listener_tasks():
    """Listener tasks for received messages run to completion before exit."""
    topic = f"asyncio-paho/test/{uuid.uuid4()}"
    received = asyncio.Event()
    handled: list[bytes] = []

    async def on_message_fast(_client: Any, _userdata: Any, msg: Any) -> None:
        received.set()

    async def on_message_slow(_client: Any, _userdata: Any, msg: Any) -> None:
        await asyncio.sleep(0.2)
        handled.append(msg.payload)

    async with AsyncioPahoClient() as client:
        client.asyncio_listeners.add_on_message(on_message_fast)
        client.asyncio_listeners.add_on_message(on_message_slow)
        await client.asyncio_connect(MQTT_HOST, MQTT_PORT)
        await client.asyncio_subscribe(topic, qos=1)
        await client.asyncio_publish(topic, b"payload", qos=1)
        await asyncio.wait_for(received.wait(), 5)

    assert handled == [b"payload"]


async def test_failed_connect_leaves_no_unretrieved_task_exception():
    """A client dropped after a failed connect_async logs no task exception.

    The failure is reported through on_connect_fail. The network loop task must
    not also end with an exception that asyncio reports as never retrieved.
    """
    loop = asyncio.get_running_loop()
    loop_errors: list[dict[str, Any]] = []
    loop.set_exception_handler(lambda _, context: loop_errors.append(context))
    with socket.socket() as sock:  # Find a port where nobody listens.
        sock.bind(("127.0.0.1", 0))
        port = sock.getsockname()[1]
    failed = asyncio.Event()
    try:
        client = AsyncioPahoClient()
        client.on_connect_fail = lambda _client, _userdata: failed.set()
        client.connect_async("127.0.0.1", port)
        await asyncio.wait_for(failed.wait(), 5)
        await asyncio.sleep(0)
        del client  # Dropped without disconnect(), as after a lost connection.
        gc.collect()
        await asyncio.sleep(0)
    finally:
        loop.set_exception_handler(None)

    assert loop_errors == []


@pytest.mark.asyncio
@pytest.mark.broker
async def test_listener_exception_is_logged():
    """The log tells which exception a failing listener raised."""
    logs: list[str] = []
    failed = asyncio.Event()

    async def on_connect_async(*args: Any) -> None:
        failed.set()
        raise ValueError("listener failure")

    async with AsyncioPahoClient() as client:
        client.on_log = lambda _c, _u, _level, buf: logs.append(buf)
        client.asyncio_listeners.add_on_connect(on_connect_async)
        await client.asyncio_connect(MQTT_HOST, MQTT_PORT)
        await asyncio.wait_for(failed.wait(), 5)
        await asyncio.sleep(0)

    assert any("listener failure" in line for line in logs), logs


def _start_publishes(
    client: AsyncioPahoClient, qos: int, count: int = 100
) -> list[asyncio.Task[int]]:
    """Start publishes large enough to stay queued in the client for a while."""
    return [
        asyncio.create_task(
            client.asyncio_publish("asyncio-paho/test", b"x" * 50000, qos)
        )
        for _ in range(count)
    ]


@pytest.mark.asyncio
@pytest.mark.broker
async def test_asyncio_publish_qos0_lost_connection_raises():
    """A QoS 0 message lost with the connection raises instead of hanging."""
    proxy = DroppingProxy(MQTT_HOST, MQTT_PORT)
    await proxy.start()
    try:
        async with AsyncioPahoClient() as client:
            client.reconnect_delay_set(0, 1)
            await client.asyncio_connect("127.0.0.1", proxy.port)
            tasks = _start_publishes(client, qos=0)

            # The client writes from the event loop, so the publishes are still
            # queued when the connection drops.
            await asyncio.sleep(0)
            proxy.drop()
            done, pending = await asyncio.wait(tasks, timeout=5)
            for task in pending:
                task.cancel()
    finally:
        await proxy.close()

    assert not pending, f"{len(pending)} publishes did not complete"
    errors = [task.exception() for task in done if task.exception()]
    assert errors, "expected some messages to be lost with the connection"
    assert all(isinstance(error, AsyncioMqttPublishError) for error in errors), errors


@pytest.mark.asyncio
@pytest.mark.broker
async def test_asyncio_publish_qos1_survives_reconnect():
    """QoS 1 messages in flight are sent again after a reconnect."""
    proxy = DroppingProxy(MQTT_HOST, MQTT_PORT)
    await proxy.start()
    try:
        async with AsyncioPahoClient() as client:
            client.reconnect_delay_set(0, 1)
            await client.asyncio_connect("127.0.0.1", proxy.port)
            tasks = _start_publishes(client, qos=1)

            # The client writes from the event loop, so the publishes are still
            # queued when the connection drops.
            await asyncio.sleep(0)
            proxy.drop()
            done, pending = await asyncio.wait(tasks, timeout=10)
            for task in pending:
                task.cancel()
    finally:
        await proxy.close()

    assert not pending, f"{len(pending)} publishes did not complete"
    assert [task.exception() for task in done if task.exception()] == []


@pytest.mark.asyncio
@pytest.mark.broker
async def test_asyncio_publish_qos1_raises_on_disconnect():
    """QoS 1 messages waiting for a reconnect raise when the client disconnects."""
    proxy = DroppingProxy(MQTT_HOST, MQTT_PORT)
    await proxy.start()
    try:
        async with AsyncioPahoClient() as client:
            client.reconnect_delay_set(0, 1)
            await client.asyncio_connect("127.0.0.1", proxy.port)
            tasks = _start_publishes(client, qos=1)
            await asyncio.sleep(0)
            await proxy.close()  # Drop the connection, and refuse reconnects.
            await asyncio.sleep(0.5)
            client.disconnect()
            done, pending = await asyncio.wait(tasks, timeout=5)
            for task in pending:
                task.cancel()
    finally:
        await proxy.close()

    assert not pending, f"{len(pending)} publishes did not complete"
    errors = [task.exception() for task in done if task.exception()]
    assert errors, "expected messages waiting for a reconnect"
    assert all(isinstance(error, AsyncioMqttPublishError) for error in errors), errors


@pytest.mark.asyncio
@pytest.mark.broker
async def test_asyncio_publish_raises_when_network_loop_task_fails():
    """QoS 1 messages raise when the client stops reconnecting after an error."""
    proxy = DroppingProxy(MQTT_HOST, MQTT_PORT)
    await proxy.start()
    try:
        async with AsyncioPahoClient() as client:
            client.reconnect_delay_set(0, 1)
            await client.asyncio_connect("127.0.0.1", proxy.port)

            def reconnect_fails() -> None:
                raise ValueError("unexpected reconnect failure")

            client.reconnect = reconnect_fails
            tasks = _start_publishes(client, qos=1)
            await asyncio.sleep(0)
            proxy.drop()
            done, pending = await asyncio.wait(tasks, timeout=5)
            for task in pending:
                task.cancel()
    finally:
        await proxy.close()

    assert not pending, f"{len(pending)} publishes did not complete"
    errors = [task.exception() for task in done]
    assert all(isinstance(error, AsyncioMqttPublishError) for error in errors), errors


@pytest.mark.asyncio
@pytest.mark.broker
@pytest.mark.parametrize(
    ("operation", "error"),
    [
        ("subscribe", AsyncioMqttSubscribeError),
        ("unsubscribe", AsyncioMqttUnsubscribeError),
    ],
)
async def test_lost_connection_before_ack_raises(operation, error):
    """asyncio_subscribe/unsubscribe raise when the ack is lost with the connection.

    Paho does not send SUBSCRIBE or UNSUBSCRIBE again after a reconnect, so the
    ack never arrives.
    """
    topic = f"asyncio-paho/test/{uuid.uuid4()}"
    proxy = DroppingProxy(MQTT_HOST, MQTT_PORT)
    await proxy.start()
    try:
        async with AsyncioPahoClient() as client:
            client.reconnect_delay_set(0, 1)
            await client.asyncio_connect("127.0.0.1", proxy.port)
            if operation == "unsubscribe":
                await client.asyncio_subscribe(topic)
            proxy.discard_from_target = True  # The ack does not arrive.
            call = getattr(client, f"asyncio_{operation}")(topic)
            task = asyncio.create_task(call)
            await asyncio.sleep(0.2)
            proxy.discard_from_target = False
            proxy.drop()
            done, _ = await asyncio.wait([task], timeout=5)
            if not done:
                task.cancel()
    finally:
        await proxy.close()

    assert done, f"asyncio_{operation} did not complete"
    assert isinstance(task.exception(), error), task.exception()


@pytest.mark.asyncio
@pytest.mark.broker
async def test_exit_does_not_wait_for_ack_that_will_not_come():
    """Exit completes while a listener waits for a SUBACK."""
    proxy = DroppingProxy(MQTT_HOST, MQTT_PORT)
    await proxy.start()
    listener_errors: list[BaseException] = []
    acks_discarded = asyncio.Event()
    waiting = asyncio.Event()

    async def run() -> None:
        async with AsyncioPahoClient() as client:
            await client.asyncio_connect("127.0.0.1", proxy.port)

            async def on_message_async(*args: Any) -> None:
                await acks_discarded.wait()
                subscribe = client.asyncio_subscribe(
                    f"asyncio-paho/test/{uuid.uuid4()}"
                )
                waiting.set()
                try:
                    await subscribe
                except Exception as ex:  # noqa: BLE001 - recorded for the test
                    listener_errors.append(ex)

            topic = f"asyncio-paho/test/{uuid.uuid4()}"
            client.asyncio_listeners.add_on_message(on_message_async)
            await client.asyncio_subscribe(topic)
            await client.asyncio_publish(topic, b"payload", qos=1)
            proxy.discard_from_target = True  # The SUBACK will not arrive.
            acks_discarded.set()
            await asyncio.wait_for(waiting.wait(), 5)
            await asyncio.sleep(0.1)  # Let the SUBSCRIBE be sent.

    task = asyncio.create_task(run())
    try:
        done, _ = await asyncio.wait([task], timeout=5)
    finally:
        await proxy.close()

    assert done, "exit hangs on a listener waiting for SUBACK"
    task.result()
    assert len(listener_errors) == 1
    assert isinstance(listener_errors[0], AsyncioMqttSubscribeError)


@pytest.mark.asyncio
@pytest.mark.broker
async def test_exit_sends_queued_messages_and_closes_socket():
    """Exit waits until queued messages and DISCONNECT are sent."""
    topic = f"asyncio-paho/test/{uuid.uuid4()}"
    received: list[bytes] = []
    async with AsyncioPahoClient() as subscriber:

        async def on_message_async(_client: Any, _userdata: Any, msg: Any) -> None:
            received.append(msg.payload)

        subscriber.asyncio_listeners.add_on_message(on_message_async)
        await subscriber.asyncio_connect(MQTT_HOST, MQTT_PORT)
        await subscriber.asyncio_subscribe(topic, qos=1)

        async with AsyncioPahoClient() as client:
            await client.asyncio_connect(MQTT_HOST, MQTT_PORT)

            # Fewer than Paho's limit of 20 QoS 1 messages in flight: Paho holds
            # back messages over the limit until it gets a PUBACK.
            for i in range(15):
                client.publish(topic, str(i).encode() + b"x" * 20000, qos=1)
            sock = client.socket()
        assert sock.fileno() == -1, "the socket was not closed"
        assert client.socket() is None

        await _wait_until(lambda: len(received) == 15)


@pytest.mark.asyncio
@pytest.mark.broker
async def test_exit_closes_socket_when_broker_stops_reading(monkeypatch, caplog):
    """Exit closes the socket after a timeout if DISCONNECT cannot be sent."""
    monkeypatch.setattr(AsyncioPahoClient, "_DISCONNECT_TIMEOUT", 0.5)
    proxy = DroppingProxy(MQTT_HOST, MQTT_PORT)
    await proxy.start()
    logs: list[str] = []
    disconnects: list[ReasonCode] = []
    try:
        async with AsyncioPahoClient() as client:
            client.on_log = lambda _c, _u, _level, buf: logs.append(buf)
            client.on_disconnect = lambda _c, _u, _flags, rc, _props: (
                disconnects.append(rc)
            )
            await client.asyncio_connect("127.0.0.1", proxy.port)
            proxy.stop_reading_from_client = True

            # Far more than the socket buffers between client and proxy hold.
            for _ in range(200):
                client.publish("asyncio-paho/test", b"x" * 200000, qos=0)
            sock = client.socket()
            loop = asyncio.get_running_loop()
            started = loop.time()
        assert loop.time() - started < 3
        assert sock.fileno() == -1, "the socket was not closed"
    finally:
        await proxy.close()

    assert any("DISCONNECT" in line and "timeout" in line.lower() for line in logs), (
        logs
    )

    # 0, as Paho reports a connection lost while the client disconnects.
    assert disconnects == [paho.MQTT_ERR_SUCCESS]


@pytest.mark.asyncio
@pytest.mark.broker
async def test_exit_succeeds_queued_qos0_publishes_that_are_sent():
    """QoS 0 messages sent while exit flushes the queue are published."""
    topic = f"asyncio-paho/test/{uuid.uuid4()}"
    received: list[bytes] = []
    async with AsyncioPahoClient() as subscriber:

        async def on_message_async(_client: Any, _userdata: Any, msg: Any) -> None:
            received.append(msg.payload)

        subscriber.asyncio_listeners.add_on_message(on_message_async)
        await subscriber.asyncio_connect(MQTT_HOST, MQTT_PORT)
        await subscriber.asyncio_subscribe(topic, qos=1)

        async with AsyncioPahoClient() as client:
            await client.asyncio_connect(MQTT_HOST, MQTT_PORT)
            tasks = [
                asyncio.create_task(client.asyncio_publish(topic, b"x" * 20000, qos=0))
                for _ in range(5)
            ]
            await asyncio.sleep(0)  # The messages are queued, not yet sent.

        await _wait_until(lambda: len(received) == 5)
    results = await asyncio.gather(*tasks, return_exceptions=True)
    assert all(isinstance(result, int) for result in results), results


@pytest.mark.asyncio
@pytest.mark.broker
async def test_publish_while_exit_waits_for_socket_does_not_hang(monkeypatch):
    """A QoS 1 publish started while exit waits for the socket to close raises.

    A listener still running when exit starts can call asyncio_publish after
    the disconnect. The client must not wait for a reconnect that will not come.
    """
    monkeypatch.setattr(AsyncioPahoClient, "_DISCONNECT_TIMEOUT", 0.5)
    proxy = DroppingProxy(MQTT_HOST, MQTT_PORT)
    await proxy.start()
    late_publish: list[asyncio.Task[int]] = []

    async def publish_during_exit(client: AsyncioPahoClient) -> None:
        await _wait_until(lambda: client._is_disconnecting)
        late_publish.append(
            asyncio.create_task(
                client.asyncio_publish("asyncio-paho/test", b"late", qos=1)
            )
        )

    try:
        async with AsyncioPahoClient() as client:
            await client.asyncio_connect("127.0.0.1", proxy.port)
            proxy.stop_reading_from_client = True  # The socket closes slowly.
            for _ in range(200):
                client.publish("asyncio-paho/test", b"x" * 200000, qos=0)
            waiter = asyncio.create_task(publish_during_exit(client))
        await waiter
        done, _ = await asyncio.wait(late_publish, timeout=5)
    finally:
        await proxy.close()

    assert done, "a QoS 1 publish started during exit hangs"
    assert isinstance(late_publish[0].exception(), AsyncioMqttPublishError)


@pytest.mark.asyncio
@pytest.mark.broker
async def test_ack_received_just_before_socket_close_succeeds():
    """A SUBACK handled in the same loop step as a socket close is not lost."""
    proxy = DroppingProxy(MQTT_HOST, MQTT_PORT)
    await proxy.start()
    try:
        async with AsyncioPahoClient() as client:
            client.reconnect_delay_set(0, 1)
            await client.asyncio_connect("127.0.0.1", proxy.port)
            proxy.discard_from_target = True  # Deliver the SUBACK by hand below.
            task = asyncio.create_task(
                client.asyncio_subscribe(f"asyncio-paho/test/{uuid.uuid4()}")
            )
            await _wait_until(lambda: bool(client._pending_calls))
            ((_, mid),) = client._pending_calls

            # What Paho does when it reads a SUBACK and then loses the connection
            # in the same loop step.
            client.on_subscribe(client, None, mid, [], Properties(PacketTypes.SUBACK))
            client._sock_close()
            proxy.discard_from_target = False
            assert await asyncio.wait_for(task, 5) == (paho.MQTT_ERR_SUCCESS, mid)
    finally:
        await proxy.close()


def _run_in_own_thread(scenario: Callable[[], Coroutine[Any, Any, None]]) -> None:
    """Run scenario in an event loop of its own, and fail if the loop freezes.

    A deadlock blocks the thread of the event loop for good: in a thread of its
    own, it does not also stop the test run.
    """
    errors: list[BaseException] = []

    def run() -> None:
        try:
            asyncio.run(scenario())
        except BaseException as ex:  # noqa: BLE001
            errors.append(ex)

    thread = threading.Thread(target=run, daemon=True)
    thread.start()
    thread.join(20)
    assert not thread.is_alive(), "the event loop froze"
    if errors:
        raise errors[0]


async def _reconnect_from_callback(
    set_callback: Callable[[AsyncioPahoClient], None], drop: bool
) -> None:
    connects = 0

    async def on_connect_async(*args: Any) -> None:
        nonlocal connects
        connects += 1

    proxy = DroppingProxy(MQTT_HOST, MQTT_PORT)
    await proxy.start()
    try:
        async with AsyncioPahoClient() as client:
            client.asyncio_listeners.add_on_connect(on_connect_async)
            set_callback(client)
            await client.asyncio_connect("127.0.0.1", proxy.port)
            if drop:
                proxy.drop()
            else:
                topic = f"asyncio-paho/test/{uuid.uuid4()}"
                await client.asyncio_subscribe(topic)
                client.publish(topic, b"reconnect")
            await _wait_until(lambda: connects == 2)
            assert client.is_connected()
    finally:
        await proxy.close()


@pytest.mark.broker
def test_reconnect_from_on_disconnect_does_not_freeze_event_loop():
    """reconnect() called from on_disconnect, a common Paho pattern, works.

    Paho holds a lock that is not reentrant while it calls on_disconnect, and
    reconnect() calls the socket callbacks, which take the same lock.
    """

    def set_callback(client: AsyncioPahoClient) -> None:
        def on_disconnect(
            c: paho.Client, u: Any, _flags: Any, rc: Any, _props: Any
        ) -> None:
            if rc.is_failure:
                c.reconnect()

        client.on_disconnect = on_disconnect

    _run_in_own_thread(lambda: _reconnect_from_callback(set_callback, drop=True))


@pytest.mark.broker
def test_reconnect_from_on_message_does_not_freeze_event_loop():
    """reconnect() called from on_message works."""

    def set_callback(client: AsyncioPahoClient) -> None:
        client.on_message = lambda c, u, msg: c.reconnect()

    _run_in_own_thread(lambda: _reconnect_from_callback(set_callback, drop=False))


@pytest.mark.asyncio
@pytest.mark.broker
async def test_exit_timeout_finishes_when_on_disconnect_raises(monkeypatch):
    """An exception from on_disconnect at the exit timeout is raised after exit.

    Exit still closes the socket and waits for the listener tasks first.
    """
    monkeypatch.setattr(AsyncioPahoClient, "_DISCONNECT_TIMEOUT", 0.5)
    proxy = DroppingProxy(MQTT_HOST, MQTT_PORT)
    await proxy.start()
    listener_done = False

    async def slow_listener(*args: Any) -> None:
        nonlocal listener_done
        await asyncio.sleep(1)
        listener_done = True

    def on_disconnect(
        c: paho.Client, u: Any, _flags: Any, rc: Any, _props: Any
    ) -> None:
        raise ValueError("from on_disconnect")

    try:
        with pytest.raises(ValueError, match="from on_disconnect"):
            async with AsyncioPahoClient() as client:
                client.on_disconnect = on_disconnect
                client.asyncio_listeners.add_on_connect(slow_listener)
                await client.asyncio_connect("127.0.0.1", proxy.port)
                proxy.stop_reading_from_client = True
                for _ in range(200):
                    client.publish("asyncio-paho/test", b"x" * 200000, qos=0)
                sock = client.socket()
        assert sock.fileno() == -1, "the socket was not closed"
        assert listener_done
    finally:
        await proxy.close()


@pytest.mark.asyncio
@pytest.mark.broker
async def test_disconnect_closes_stuck_socket_and_fails_pending_calls(monkeypatch):
    """disconnect() outside exit closes the socket after the timeout.

    Without it, calls waiting for the broker would wait forever: disconnect()
    stops the keepalive check that would find a broker that stopped answering.
    """
    monkeypatch.setattr(AsyncioPahoClient, "_DISCONNECT_TIMEOUT", 0.5)
    topic = f"asyncio-paho/test/{uuid.uuid4()}"
    proxy = DroppingProxy(MQTT_HOST, MQTT_PORT)
    await proxy.start()
    try:
        async with AsyncioPahoClient() as client:
            await client.asyncio_connect("127.0.0.1", proxy.port)
            proxy.discard_from_target = True  # No PUBACK or SUBACK.
            proxy.stop_reading_from_client = True
            publish = asyncio.create_task(client.asyncio_publish(topic, b"x", qos=1))
            subscribe = asyncio.create_task(client.asyncio_subscribe(topic))
            await asyncio.sleep(0)
            for _ in range(200):
                client.publish(topic, b"x" * 200000, qos=0)
            sock = client.socket()
            client.disconnect()
            done, _ = await asyncio.wait([publish, subscribe], timeout=3)
            assert sock.fileno() == -1, "the socket was not closed"
    finally:
        await proxy.close()

    assert len(done) == 2, "calls still wait after disconnect()"
    assert isinstance(publish.exception(), AsyncioMqttPublishError)
    assert isinstance(subscribe.exception(), AsyncioMqttSubscribeError)


@pytest.mark.asyncio
@pytest.mark.broker
async def test_asyncio_publish_after_exit_raises_at_once():
    """A QoS 1 publish after exit raises, also when Paho would queue it.

    Paho queues a message without a connection when too many are in flight,
    and returns success: the message then waits for a reconnect that will not
    come.
    """
    topic = f"asyncio-paho/test/{uuid.uuid4()}"
    proxy = DroppingProxy(MQTT_HOST, MQTT_PORT)
    await proxy.start()
    try:
        async with AsyncioPahoClient() as client:
            client.max_inflight_messages_set(1)
            await client.asyncio_connect("127.0.0.1", proxy.port)
            proxy.discard_from_target = True  # No PUBACK: the message stays in flight.
            first = asyncio.create_task(client.asyncio_publish(topic, b"1", qos=1))
            await asyncio.sleep(0.1)
        with pytest.raises(AsyncioMqttPublishError):
            await asyncio.wait_for(client.asyncio_publish(topic, b"2", qos=1), 3)
    finally:
        await proxy.close()
    assert isinstance(first.exception(), AsyncioMqttPublishError)


@pytest.mark.asyncio
@pytest.mark.broker
async def test_asyncio_connect_raises_when_connection_is_lost_before_connack():
    """asyncio_connect raises when the connection is lost and not retried."""
    proxy = DroppingProxy(MQTT_HOST, MQTT_PORT)
    await proxy.start()
    try:
        async with AsyncioPahoClient(reconnect_on_failure=False) as client:
            proxy.discard_from_target = True  # No CONNACK.
            connect = asyncio.create_task(
                client.asyncio_connect("127.0.0.1", proxy.port)
            )
            await _wait_until(lambda: client.socket() is not None)
            await asyncio.sleep(0.1)
            proxy.drop()
            with pytest.raises(AsyncioMqttConnectError, match="lost"):
                await asyncio.wait_for(connect, 5)
    finally:
        await proxy.close()


@pytest.mark.asyncio
@pytest.mark.broker
async def test_asyncio_connect_raises_on_disconnect():
    """asyncio_connect raises when the client disconnects before the CONNACK."""
    proxy = DroppingProxy(MQTT_HOST, MQTT_PORT)
    await proxy.start()
    try:
        async with AsyncioPahoClient() as client:
            proxy.discard_from_target = True  # No CONNACK.
            connect = asyncio.create_task(
                client.asyncio_connect("127.0.0.1", proxy.port)
            )
            await _wait_until(lambda: client.socket() is not None)
            client.disconnect()
            with pytest.raises(AsyncioMqttConnectError, match="disconnected"):
                await asyncio.wait_for(connect, 5)
    finally:
        await proxy.close()


@pytest.mark.asyncio
@pytest.mark.broker
async def test_calls_pending_at_disconnect_fail_when_connecting_again():
    """Calls that wait when the client disconnects fail, also if it connects again."""
    topic = f"asyncio-paho/test/{uuid.uuid4()}"
    proxy = DroppingProxy(MQTT_HOST, MQTT_PORT)
    await proxy.start()
    try:
        async with AsyncioPahoClient() as client:
            await client.asyncio_connect("127.0.0.1", proxy.port)
            proxy.discard_from_target = True  # No PUBACK.
            qos1 = asyncio.create_task(client.asyncio_publish(topic, b"1", qos=1))
            qos0 = asyncio.create_task(
                client.asyncio_publish(topic, b"x" * 200000, qos=0)
            )
            await asyncio.sleep(0)
            client.disconnect()
            proxy.discard_from_target = False
            await asyncio.wait_for(client.asyncio_connect("127.0.0.1", proxy.port), 5)
            done, _ = await asyncio.wait([qos1, qos0], timeout=3)
    finally:
        await proxy.close()

    assert len(done) == 2
    for task in (qos1, qos0):
        assert isinstance(task.exception(), AsyncioMqttPublishError)
        assert "disconnected" in str(task.exception())


@pytest.mark.asyncio
@pytest.mark.broker
async def test_blocking_connect_opens_one_connection():
    """Paho's blocking connect() opens one connection, not two."""
    opened: list[Any] = []
    async with AsyncioPahoClient() as client:
        client.on_socket_open = lambda c, u, sock: opened.append(sock)
        assert client.connect(MQTT_HOST, MQTT_PORT) == paho.MQTT_ERR_SUCCESS
        await _wait_until(client.is_connected)
        await asyncio.sleep(0.5)  # The network loop task has run.
        assert client.is_connected()
    assert len(opened) == 1


@pytest.mark.asyncio
async def test_failed_blocking_connect_does_not_retry_in_background():
    """A connect() that raises leaves no network loop task that connects."""
    with socket.socket() as unused:
        unused.bind(("127.0.0.1", 0))
        port = unused.getsockname()[1]
    async with AsyncioPahoClient() as client:
        with pytest.raises(OSError):
            client.connect("127.0.0.1", port)
        assert client._loop_misc_task is None


@pytest.mark.asyncio
@pytest.mark.broker
async def test_user_ack_callbacks_are_kept_with_asyncio_calls():
    """asyncio_* calls do not replace on_publish, on_subscribe or on_unsubscribe."""
    topic = f"asyncio-paho/test/{uuid.uuid4()}"
    calls: list[str] = []
    async with AsyncioPahoClient() as client:
        client.on_publish = lambda c, u, mid, *_: calls.append("publish")
        client.on_subscribe = lambda c, u, mid, qos, _props: calls.append("subscribe")
        client.on_unsubscribe = lambda c, u, mid, *_: calls.append("unsubscribe")
        await client.asyncio_connect(MQTT_HOST, MQTT_PORT)
        await client.asyncio_subscribe(topic)
        await client.asyncio_publish(topic, b"x", qos=1)
        await client.asyncio_publish(topic, b"y", qos=0)
        await client.asyncio_unsubscribe(topic)

    assert calls == ["subscribe", "publish", "publish", "unsubscribe"]


@pytest.mark.asyncio
@pytest.mark.broker
async def test_asyncio_calls_work_with_async_listeners():
    """asyncio_* calls work when async listeners replace the Paho callbacks."""
    topic = f"asyncio-paho/test/{uuid.uuid4()}"
    events: list[str] = []

    async def listener(*args: Any) -> None:
        events.append("listener")

    async with AsyncioPahoClient() as client:
        client.asyncio_listeners.add_on_publish(listener)
        client.asyncio_listeners.add_on_subscribe(listener)
        await client.asyncio_connect(MQTT_HOST, MQTT_PORT)
        await asyncio.wait_for(client.asyncio_subscribe(topic), 5)
        await asyncio.wait_for(client.asyncio_publish(topic, b"x", qos=1), 5)
        await _wait_until(lambda: len(events) == 2)


@pytest.mark.asyncio
@pytest.mark.broker
async def test_asyncio_calls_complete_when_user_sets_callbacks_meanwhile():
    """Setting on_publish or on_subscribe does not stop pending calls."""
    topic = f"asyncio-paho/test/{uuid.uuid4()}"
    async with AsyncioPahoClient() as client:
        await client.asyncio_connect(MQTT_HOST, MQTT_PORT)
        publish = asyncio.create_task(client.asyncio_publish(topic, b"x", qos=1))
        subscribe = asyncio.create_task(client.asyncio_subscribe(topic))
        await asyncio.sleep(0)
        client.on_publish = lambda c, u, mid, *_: None
        client.on_subscribe = lambda c, u, mid, qos, _props: None
        assert isinstance(await asyncio.wait_for(publish, 5), int)
        result = await asyncio.wait_for(subscribe, 5)
        assert result is not None
        assert result[0] == paho.MQTT_ERR_SUCCESS


@pytest.mark.asyncio
@pytest.mark.broker
async def test_user_callback_that_calls_the_previous_one_works():
    """A callback that wraps the one read from the property works.

    Reading the property gives the client's callback, which answers the
    asyncio_* calls: calling it again does no harm, and does not call the
    user's callback again without end.
    """
    topic = f"asyncio-paho/test/{uuid.uuid4()}"
    calls: list[str] = []
    async with AsyncioPahoClient() as client:
        client.on_publish = lambda c, u, mid, *_: calls.append("first")
        previous = client.on_publish

        def wrapper(c: paho.Client, u: Any, mid: int, *args: Any) -> None:
            calls.append("wrapper")
            previous(c, u, mid, *args)

        client.on_publish = wrapper
        await client.asyncio_connect(MQTT_HOST, MQTT_PORT)
        await asyncio.wait_for(client.asyncio_publish(topic, b"x", qos=1), 5)
        client.on_publish = None
        await asyncio.wait_for(client.asyncio_publish(topic, b"x", qos=1), 5)
    assert calls == ["wrapper"]


@pytest.mark.asyncio
@pytest.mark.broker
async def test_subclass_that_sets_ack_callbacks_in_init_works():
    """A subclass sets on_publish, on_subscribe and on_unsubscribe in __init__."""
    topic = f"asyncio-paho/test/{uuid.uuid4()}"
    calls: list[str] = []

    class Client(AsyncioPahoClient):
        def __init__(self) -> None:
            super().__init__()
            self.on_publish = lambda c, u, mid, *_: calls.append("publish")
            self.on_subscribe = lambda c, u, mid, qos, _props: calls.append("subscribe")
            self.on_unsubscribe = lambda c, u, mid, *_: calls.append("unsubscribe")

    async with Client() as client:
        await client.asyncio_connect(MQTT_HOST, MQTT_PORT)
        await asyncio.wait_for(client.asyncio_subscribe(topic), 5)
        await asyncio.wait_for(client.asyncio_publish(topic, b"0", qos=0), 5)
        await asyncio.wait_for(client.asyncio_publish(topic, b"1", qos=1), 5)
        await asyncio.wait_for(client.asyncio_publish(topic, b"2", qos=2), 5)
        await asyncio.wait_for(client.asyncio_unsubscribe(topic), 5)
    assert calls == ["subscribe", "publish", "publish", "publish", "unsubscribe"]


@pytest.mark.asyncio
@pytest.mark.broker
async def test_asyncio_connect_again_on_connected_client_reconnects():
    """asyncio_connect on a connected client connects again, as connect_async."""
    opened: list[Any] = []
    async with AsyncioPahoClient() as client:
        client.on_socket_open = lambda c, u, sock: opened.append(sock)
        await client.asyncio_connect(MQTT_HOST, MQTT_PORT)
        result = await asyncio.wait_for(client.asyncio_connect(MQTT_HOST, MQTT_PORT), 5)
        assert result == paho.MQTT_ERR_SUCCESS
        await asyncio.wait_for(client.asyncio_publish("asyncio-paho/test", b"x", 1), 5)
    assert len(opened) == 2


@pytest.mark.asyncio
@pytest.mark.broker
async def test_connect_with_invalid_arguments_closes_and_reconnects():
    """As with Paho, a connect that rejects its host or port ends the connection.

    Paho closes the socket before it checks them. The client then connects
    again, as after a lost connection, here to the same broker.
    """
    opened: list[Any] = []
    async with AsyncioPahoClient() as client:
        client.reconnect_delay_set(0, 1)
        client.on_socket_open = lambda c, u, sock: opened.append(sock)
        await client.asyncio_connect(MQTT_HOST, MQTT_PORT)
        for connect, host, port in [
            (client.connect, MQTT_HOST, -1),
            (client.connect_async, MQTT_HOST, -1),
            (client.connect, "", MQTT_PORT),
        ]:
            with pytest.raises(ValueError):
                connect(host, port)
            assert client.socket() is None
            await _wait_until(client.is_connected, 10)
        await asyncio.wait_for(client.asyncio_publish("asyncio-paho/test", b"x", 1), 5)
    assert len(opened) == 4


@pytest.mark.asyncio
@pytest.mark.broker
async def test_user_reconnect_without_reconnect_on_failure_keeps_client_running():
    """With reconnect_on_failure=False, a reconnect() by the user keeps working.

    The network loop task must not end, and stop the client, after the user
    reconnected.
    """
    proxy = DroppingProxy(MQTT_HOST, MQTT_PORT)
    await proxy.start()
    try:
        async with AsyncioPahoClient(reconnect_on_failure=False) as client:
            await client.asyncio_connect("127.0.0.1", proxy.port)
            loop_misc = client.loop_misc
            saw_no_connection = False

            def recording_loop_misc() -> int:
                nonlocal saw_no_connection
                result: int = loop_misc()
                saw_no_connection |= result != paho.MQTT_ERR_SUCCESS
                return result

            client.loop_misc = recording_loop_misc  # type: ignore[method-assign]
            proxy.drop()

            # The task has seen the lost connection, and waits a second before
            # it checks again.
            await _wait_until(lambda: saw_no_connection)
            client.reconnect()
            await asyncio.sleep(1.5)  # The network loop task has run.
            await asyncio.wait_for(
                client.asyncio_publish("asyncio-paho/test", b"x", qos=1), 5
            )
            assert client._loop_misc_task is not None
            assert not client._loop_misc_task.done()
    finally:
        await proxy.close()


@pytest.mark.asyncio
@pytest.mark.broker
async def test_exit_raises_the_body_exception_before_on_disconnect_exception(
    monkeypatch,
):
    """An exception from on_disconnect at the exit timeout does not hide the body's."""
    monkeypatch.setattr(AsyncioPahoClient, "_DISCONNECT_TIMEOUT", 0.5)
    proxy = DroppingProxy(MQTT_HOST, MQTT_PORT)
    await proxy.start()

    def on_disconnect(
        c: paho.Client, u: Any, _flags: Any, rc: Any, _props: Any
    ) -> None:
        raise KeyError("from on_disconnect")

    try:
        with pytest.raises(ValueError, match="from the body"):
            async with AsyncioPahoClient() as client:
                client.on_disconnect = on_disconnect
                await client.asyncio_connect("127.0.0.1", proxy.port)
                proxy.stop_reading_from_client = True
                for _ in range(200):
                    client.publish("asyncio-paho/test", b"x" * 200000, qos=0)
                raise ValueError("from the body")
    finally:
        await proxy.close()


@pytest.mark.asyncio
@pytest.mark.broker
async def test_disconnect_fails_asyncio_connect_at_once():
    """disconnect() fails a waiting asyncio_connect without waiting for the socket."""
    proxy = DroppingProxy(MQTT_HOST, MQTT_PORT)
    await proxy.start()
    try:
        async with AsyncioPahoClient() as client:
            proxy.discard_from_target = True  # No CONNACK.
            proxy.stop_reading_from_client = True  # The socket closes slowly.
            connect = asyncio.create_task(
                client.asyncio_connect("127.0.0.1", proxy.port)
            )
            await _wait_until(lambda: client.socket() is not None)

            # Fill the socket buffers, so that DISCONNECT is not sent at once.
            for _ in range(200):
                client.publish("asyncio-paho/test", b"x" * 200000, qos=0)
            client.disconnect()
            with pytest.raises(AsyncioMqttConnectError, match="disconnected"):
                await asyncio.wait_for(connect, 0.5)
    finally:
        await proxy.close()


@pytest.mark.asyncio
@pytest.mark.broker
async def test_reconnect_after_cancelled_connect_async_opens_one_connection():
    """reconnect() after connect_async() and disconnect() opens one connection."""
    opened: list[Any] = []
    async with AsyncioPahoClient() as client:
        client.on_socket_open = lambda c, u, sock: opened.append(sock)
        client.connect_async(MQTT_HOST, MQTT_PORT)
        client.disconnect()
        client.reconnect()
        await _wait_until(client.is_connected)
        await asyncio.sleep(0.5)  # The network loop task has run.
    assert len(opened) == 1


def _start_tls_broker(certfile: str, keyfile: str, flood: int = 0) -> int:
    """Start a minimal MQTT broker with TLS in a thread, and return its port.

    It answers two SUBSCRIBE with one write: SUBACK, three PUBLISH, SUBACK.
    With flood, it answers the first SUBSCRIBE with SUBACK and flood PUBLISH.
    Paho opens the connection with blocking calls, so it runs in its own loop.
    """
    ports: queue.Queue[int] = queue.Queue()

    async def handle(reader: asyncio.StreamReader, writer: asyncio.StreamWriter):
        mids: list[bytes] = []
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
            if header[0] == 0x10:  # CONNECT
                writer.write(b"\x20\x02\x00\x00")
            elif header[0] == 0x82:  # SUBSCRIBE
                mids.append(body[:2])
                if flood:
                    writer.write(
                        _mqtt_packet(0x90, mids[0] + b"\x00")
                        + _mqtt_packet(0x30, b"\x00\x01tx") * flood
                    )
                elif len(mids) == 2:
                    writer.write(
                        _mqtt_packet(0x90, mids[0] + b"\x00")
                        + b"".join(
                            _mqtt_packet(0x30, b"\x00\x01t" + bytes([i]))
                            for i in range(3)
                        )
                        + _mqtt_packet(0x90, mids[1] + b"\x00")
                    )
            elif header[0] == 0xE0:  # DISCONNECT
                break
            await writer.drain()
        writer.close()

    def run() -> None:
        context = ssl.SSLContext(ssl.PROTOCOL_TLS_SERVER)
        context.load_cert_chain(certfile, keyfile)
        loop = asyncio.new_event_loop()
        server = loop.run_until_complete(
            asyncio.start_server(handle, "127.0.0.1", 0, ssl=context)
        )
        ports.put(server.sockets[0].getsockname()[1])
        loop.run_forever()

    threading.Thread(target=run, daemon=True).start()
    return ports.get(timeout=5)


@pytest.fixture
def tls_broker(tmp_path: Any) -> Callable[..., int]:
    """Start minimal TLS brokers, with a self-signed certificate made by openssl."""
    if shutil.which("openssl") is None:
        pytest.skip("needs openssl")
    certfile, keyfile = str(tmp_path / "cert.pem"), str(tmp_path / "key.pem")
    subprocess.run(
        ["openssl", "req", "-x509", "-newkey", "rsa:2048", "-nodes", "-days", "1"]
        + ["-subj", "/CN=localhost", "-keyout", keyfile, "-out", certfile],
        check=True,
        capture_output=True,
    )
    return lambda flood=0: _start_tls_broker(certfile, keyfile, flood)


def _tls_context() -> ssl.SSLContext:
    context = ssl.create_default_context()
    context.check_hostname = False
    context.verify_mode = ssl.CERT_NONE
    return context


async def test_tls_stream_does_not_starve_event_loop(tls_broker: Callable[..., int]):
    """A stream of messages over TLS lets the event loop run other tasks."""
    port = tls_broker(flood=50000)
    received = 0

    def on_message(c: Any, u: Any, msg: Any) -> None:
        nonlocal received
        received += 1

    loop = asyncio.get_running_loop()
    async with AsyncioPahoClient() as client:
        client.tls_set_context(_tls_context())
        client.on_message = on_message
        await client.asyncio_connect("127.0.0.1", port, keepalive=60)
        client.subscribe("a")
        largest_gap = 0.0
        last = loop.time()
        while received < 50000 and loop.time() - last < 5:
            await asyncio.sleep(0.005)
            largest_gap = max(largest_gap, loop.time() - last)
            last = loop.time()
    assert received == 50000
    assert largest_gap < 0.5


async def test_tls_data_buffered_by_ssl_is_read(tls_broker: Callable[..., int]):
    """Packets that the SSL layer has read from the socket are handled at once.

    The socket is not readable again for data that the SSL object holds, so
    the client must read it without waiting for the event loop.
    """
    port = tls_broker()
    context = _tls_context()
    received: list[str] = []
    async with AsyncioPahoClient() as client:
        client.tls_set_context(context)
        client.on_message = lambda c, u, msg: received.append(msg.topic)

        # The keepalive would bring more data, and so hide the problem.
        await client.asyncio_connect("127.0.0.1", port, keepalive=60)
        first = asyncio.create_task(client.asyncio_subscribe("a"))
        second = asyncio.create_task(client.asyncio_subscribe("b"))
        await asyncio.wait_for(asyncio.gather(first, second), 3)
    assert len(received) == 3


@pytest.mark.asyncio
@pytest.mark.broker
async def test_subclass_that_hides_an_ack_callback_gets_a_clear_error():
    """A subclass attribute named on_publish, on_subscribe or on_unsubscribe.

    It hides the client's callback, so the asyncio_* calls raise instead of
    waiting forever. Paho still calls a subclass method, as in Paho.
    """
    topic = f"asyncio-paho/test/{uuid.uuid4()}"
    calls: list[str] = []

    class Client(AsyncioPahoClient):
        def on_publish(self, client: Any, userdata: Any, mid: int, *_: Any) -> None:
            calls.append("publish")

        on_subscribe = None

    class Unsubscriber(AsyncioPahoClient):
        def on_unsubscribe(self, client: Any, userdata: Any, mid: int, *_: Any) -> None:
            pass

    async with Client() as client:
        await client.asyncio_connect(MQTT_HOST, MQTT_PORT)
        with pytest.raises(TypeError, match="on_publish"):
            await client.asyncio_publish(topic, b"x", qos=1)
        with pytest.raises(TypeError, match="on_subscribe"):
            await client.asyncio_subscribe(topic)
        client.publish(topic, b"x", qos=1)
        await _wait_until(lambda: calls == ["publish"])
    with pytest.raises(TypeError, match="on_unsubscribe"):
        await Unsubscriber().asyncio_unsubscribe(topic)


@pytest.mark.asyncio
@pytest.mark.broker
async def test_exit_finishes_when_disconnect_raises():
    """An exception from a user callback in disconnect() does not stop exit.

    The network loop task is stopped, and the body's exception is raised.
    """
    tasks: list[Any] = []

    def on_register_write(c: Any, u: Any, sock: Any) -> None:
        if client._is_disconnecting:
            raise OSError("from on_socket_register_write")

    with pytest.raises(ValueError, match="from the body"):
        async with AsyncioPahoClient() as client:
            await client.asyncio_connect(MQTT_HOST, MQTT_PORT)
            tasks.append(client._loop_misc_task)
            client.on_socket_register_write = on_register_write
            raise ValueError("from the body")
    assert tasks[0].done()
    assert client._loop_misc_task is None

    with pytest.raises(OSError, match="from on_socket_register_write"):
        async with AsyncioPahoClient() as client:
            await client.asyncio_connect(MQTT_HOST, MQTT_PORT)
            client.on_socket_register_write = on_register_write
    assert client._loop_misc_task is None


@pytest.mark.asyncio
@pytest.mark.broker
async def test_write_callback_called_again_by_paho_registers_the_writer():
    """Paho may call on_socket_register_write while the user's callback runs.

    Here the user's callback writes, which ends in on_socket_unregister_write,
    whose user callback publishes again. The client must register the writer
    for that message too.
    """
    topic = f"asyncio-paho/test/{uuid.uuid4()}"
    sent: list[str] = []

    def on_register_write(c: Any, u: Any, sock: Any) -> None:
        c.loop_write()

    def on_unregister_write(c: Any, u: Any, sock: Any) -> None:
        if not sent:
            sent.append("again")
            c.publish(topic, b"again", qos=1)

    async with AsyncioPahoClient() as client:
        await client.asyncio_connect(MQTT_HOST, MQTT_PORT)
        client.on_socket_register_write = on_register_write
        client.on_socket_unregister_write = on_unregister_write
        await asyncio.wait_for(client.asyncio_publish(topic, b"first", qos=1), 5)
        client.on_socket_register_write = None
        client.on_socket_unregister_write = None
        await _wait_until(lambda: not client._out_messages, timeout=5)


@pytest.mark.asyncio
@pytest.mark.broker
async def test_callback_exception_does_not_spin_and_client_recovers():
    """An exception from a callback that Paho calls while reading is raised once.

    Paho does not forget the packet whose callback raised, and would handle it
    again on each read. The client closes the connection and reconnects,
    without calling on_disconnect.
    """
    topic = f"asyncio-paho/test/{uuid.uuid4()}"
    loop = asyncio.get_running_loop()
    loop_errors: list[dict[str, Any]] = []
    loop.set_exception_handler(lambda _, context: loop_errors.append(context))
    calls = 0
    connects = 0
    disconnects: list[ReasonCode] = []

    def on_message(c: Any, u: Any, msg: Any) -> None:
        nonlocal calls
        calls += 1
        raise ValueError("from on_message")

    async def on_connect_async(*args: Any) -> None:
        nonlocal connects
        connects += 1

    try:
        async with AsyncioPahoClient() as client:
            client.reconnect_delay_set(0, 1)
            client.on_message = on_message
            client.on_disconnect = lambda c, u, _flags, rc, _props: disconnects.append(
                rc
            )
            client.asyncio_listeners.add_on_connect(on_connect_async)
            await client.asyncio_connect(MQTT_HOST, MQTT_PORT)
            await client.asyncio_subscribe(topic)
            client.publish(topic, b"x")
            await _wait_until(lambda: connects == 2, timeout=10)
            await asyncio.wait_for(client.asyncio_publish(topic, b"y", qos=1), 5)
    finally:
        loop.set_exception_handler(None)
    assert disconnects == [paho.MQTT_ERR_SUCCESS]  # From exit.
    assert calls in (1, 2)  # The second message, if it came after the reconnect.
    assert 1 <= len(loop_errors) <= 2
    assert isinstance(loop_errors[0].get("exception"), ValueError)


@pytest.mark.asyncio
@pytest.mark.broker
async def test_qos0_publish_with_the_mid_of_a_waiting_qos1_publish():
    """Paho may give a QoS 0 message the mid of a QoS 1 message in flight.

    Both calls must still get their own answer.
    """
    topic = f"asyncio-paho/test/{uuid.uuid4()}"
    proxy = DroppingProxy(MQTT_HOST, MQTT_PORT)
    await proxy.start()
    try:
        async with AsyncioPahoClient() as client:
            client.reconnect_delay_set(0, 1)
            await client.asyncio_connect("127.0.0.1", proxy.port)
            proxy.discard_from_target = True  # No PUBACK for the QoS 1 message.
            qos1 = asyncio.create_task(client.asyncio_publish(topic, b"1", qos=1))
            await _wait_until(lambda: bool(client._pending_calls))
            client._last_mid -= 1  # Paho's next mid is the one in flight.
            assert (
                await asyncio.wait_for(client.asyncio_publish(topic, b"0", qos=0), 5)
                == client._last_mid
            )
            assert not qos1.done()
            proxy.discard_from_target = False
            client._sock_close()  # Paho sends the QoS 1 message again.
            assert await asyncio.wait_for(qos1, 5) == client._last_mid
    finally:
        await proxy.close()


@pytest.mark.asyncio
@pytest.mark.broker
async def test_on_disconnect_that_raises_is_called_once():
    """on_disconnect raising when DISCONNECT is written is called once, as in Paho."""
    loop = asyncio.get_running_loop()
    loop_errors: list[dict[str, Any]] = []
    loop.set_exception_handler(lambda _, context: loop_errors.append(context))
    calls: list[int] = []

    def on_disconnect(c: Any, u: Any, _flags: Any, rc: Any, _props: Any) -> None:
        calls.append(rc)
        raise ValueError("from on_disconnect")

    try:
        async with AsyncioPahoClient() as client:
            client.on_disconnect = on_disconnect
            await client.asyncio_connect(MQTT_HOST, MQTT_PORT)
            client.disconnect()
            await _wait_until(lambda: client._sock is None, timeout=5)
            client.on_disconnect = None
    finally:
        loop.set_exception_handler(None)
    assert calls == [0]
    assert len(loop_errors) == 1


@pytest.mark.asyncio
@pytest.mark.broker
async def test_callback_that_disconnects_and_raises_calls_on_disconnect():
    """A callback that calls disconnect() and then raises stops the client.

    The client closes the socket, and on_disconnect gets 0 as for a
    connection lost while disconnecting.
    """
    topic = f"asyncio-paho/test/{uuid.uuid4()}"
    loop = asyncio.get_running_loop()
    loop.set_exception_handler(lambda _, context: None)
    disconnects: list[ReasonCode] = []

    def on_message(c: Any, u: Any, msg: Any) -> None:
        c.disconnect()
        raise ValueError("from on_message")

    try:
        async with AsyncioPahoClient() as client:
            client.on_disconnect = lambda c, u, _flags, rc, _props: disconnects.append(
                rc
            )
            client.on_message = on_message
            await client.asyncio_connect(MQTT_HOST, MQTT_PORT)
            await client.asyncio_subscribe(topic)
            client.publish(topic, b"x")
            await _wait_until(lambda: client.socket() is None, timeout=5)
            assert client._loop_misc_task is None
    finally:
        loop.set_exception_handler(None)
    assert disconnects == [paho.MQTT_ERR_SUCCESS]


@pytest.mark.asyncio
@pytest.mark.broker
async def test_exception_while_writing_ends_the_connection():
    """An exception from on_publish for a QoS 0 message, raised while Paho
    writes, ends the connection, and the client reconnects."""
    topic = f"asyncio-paho/test/{uuid.uuid4()}"
    loop = asyncio.get_running_loop()
    loop_errors: list[dict[str, Any]] = []
    loop.set_exception_handler(lambda _, context: loop_errors.append(context))
    disconnects: list[ReasonCode] = []

    def on_publish(c: Any, u: Any, mid: int, *_: Any) -> None:
        raise ValueError("from on_publish")

    try:
        async with AsyncioPahoClient() as client:
            client.reconnect_delay_set(0, 1)
            client.on_disconnect = lambda c, u, _flags, rc, _props: disconnects.append(
                rc
            )
            await client.asyncio_connect(MQTT_HOST, MQTT_PORT)
            client.on_publish = on_publish
            with pytest.raises(AsyncioMqttPublishError):
                await asyncio.wait_for(client.asyncio_publish(topic, b"x"), 5)
            client.on_publish = None
            await _wait_until(lambda: client.is_connected() and client._sock, 10)
            await asyncio.wait_for(client.asyncio_publish(topic, b"y", qos=1), 5)
    finally:
        loop.set_exception_handler(None)
    assert disconnects == [paho.MQTT_ERR_SUCCESS]  # From exit.
    assert isinstance(loop_errors[0].get("exception"), ValueError)


@pytest.mark.asyncio
@pytest.mark.broker
async def test_callback_that_raises_while_disconnecting_calls_on_disconnect():
    """on_disconnect is called once when a callback raises after disconnect().

    The client closes the socket before DISCONNECT is written, and does not
    connect again: as Paho does for a connection lost while disconnecting,
    on_disconnect gets 0.
    """
    topic = f"asyncio-paho/test/{uuid.uuid4()}"
    loop = asyncio.get_running_loop()
    loop.set_exception_handler(lambda _, context: None)
    disconnects: list[ReasonCode] = []

    def on_publish(c: Any, u: Any, mid: int, *_: Any) -> None:
        raise ValueError("from on_publish")

    try:
        async with AsyncioPahoClient() as client:
            client.on_disconnect = lambda c, u, _flags, rc, _props: disconnects.append(
                rc
            )
            await client.asyncio_connect(MQTT_HOST, MQTT_PORT)
            client.on_publish = on_publish
            client.publish(topic, b"x", qos=0)
            client.disconnect()
            await _wait_until(lambda: client.socket() is None, timeout=5)
    finally:
        loop.set_exception_handler(None)
    assert disconnects == [paho.MQTT_ERR_SUCCESS]
