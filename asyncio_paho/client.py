"""Asyncio Paho MQTT Client module."""

from __future__ import annotations

import asyncio
import contextlib
import socket
import sys
import time
from collections.abc import Awaitable, Callable
from enum import Enum, auto
from typing import TYPE_CHECKING, Any, Coroutine, Generator, List, Union

import paho.mqtt.client as paho
from paho.mqtt import MQTTException

TopicList = List[Union[str, int]]
if TYPE_CHECKING:
    SocketCallback = Callable[[paho.Client, Any, Any], None]
CONNECTION_ERROR_CODES = {
    1: "Connection refused - incorrect protocol version",
    2: "Connection refused - invalid client identifier",
    3: "Connection refused - server unavailable",
    4: "Connection refused - bad username or password",
    5: "Connection refused - not authorised",
}


EVENT_LOOP_NOT_SUPPORTED = (
    "AsyncioPahoClient needs an event loop that supports add_reader() and "
    "add_writer(), such as asyncio.SelectorEventLoop. The default event loop on "
    "Windows (ProactorEventLoop) does not. On Python 3.12 and later, use "
    "asyncio.run(main(), loop_factory=asyncio.SelectorEventLoop). On older "
    "versions, call asyncio.set_event_loop_policy("
    "asyncio.WindowsSelectorEventLoopPolicy()) before asyncio.run()."
)


# Bad username or password, and not authorised, in MQTT 3.1.1 and in MQTT 5.
AUTH_ERROR_CODES = {4, 5, 134, 135}


def connect_result_code_to_exception(
    result_code: int | paho.ReasonCodes,
) -> AsyncioMqttConnectError:
    """Create exception from connect result code.

    The result code is an int in MQTT 3.1.1 and a ReasonCodes in MQTT 5.
    """
    if _result_code_value(result_code) in AUTH_ERROR_CODES:
        return AsyncioMqttAuthError(result_code)
    return AsyncioMqttConnectError(result_code)


def _result_code_value(result_code: int | paho.ReasonCodes) -> int:
    # ReasonCodes is not hashable, so compare its int value.
    if isinstance(result_code, paho.ReasonCodes):
        return int(result_code.value)
    return int(result_code)


class AsyncioMqttConnectError(MQTTException):  # type: ignore
    """MQTT connect error."""

    def __init__(self, result_code: int | paho.ReasonCodes):
        """Initialize AsyncioMqttConnectError.

        result_code is the int result code (MQTT 3.1.1) or the ReasonCodes
        (MQTT 5) of the CONNACK. It is kept as an int in self.result_code.
        """
        self.result_code = _result_code_value(result_code)
        if isinstance(result_code, paho.ReasonCodes):
            self.message = f"Connection refused - {result_code}"
        else:
            self.message = CONNECTION_ERROR_CODES.get(
                self.result_code, paho.error_string(self.result_code)
            )
        super().__init__(self.message)

    def __str__(self) -> str:
        """Get exception string representation."""
        return f"{self.result_code} - {self.message}"


class AsyncioMqttAuthError(AsyncioMqttConnectError):
    """MQTT authentication error."""


class AsyncioMqttPublishError(RuntimeError):
    """The message was not published."""


class AsyncioMqttSubscribeError(RuntimeError):
    """The subscription was not acknowledged by the broker."""


class AsyncioMqttUnsubscribeError(RuntimeError):
    """The unsubscription was not acknowledged by the broker."""


class AsyncioPahoClient(paho.Client):  # type: ignore
    """Paho MQTT Client using asyncio for connection loop."""

    # Seconds that exit waits for queued packets and DISCONNECT to be sent.
    _DISCONNECT_TIMEOUT = 5.0

    def __init__(
        self,
        client_id: str = "",
        clean_session: bool | None = None,
        userdata: Any | None = None,
        protocol: int = paho.MQTTv311,
        transport: str = "tcp",
        reconnect_on_failure: bool = True,
        loop: asyncio.AbstractEventLoop | None = None,
    ) -> None:
        """Initialize AsyncioPahoClient. See Paho Client for documentation."""
        super().__init__(
            client_id,
            clean_session,
            userdata,
            protocol,
            transport,
            reconnect_on_failure,
        )
        self._event_loop = loop or asyncio.get_running_loop()
        self._userdata = userdata
        self._reconnect_on_failure = reconnect_on_failure
        self._is_disconnecting = False
        self._is_connect_async = False
        self._connect_ex: Exception | None = None
        self._connect_callback_ex: Exception | None = None
        self._loop_misc_task: asyncio.Task[None] | None = None

        self._asyncio_listeners = _Listeners(self, self._event_loop, self._log)
        # Paho also reads its private callback attribute to decide whether to
        # write directly or wait for on_socket_register_write. Set it through
        # Paho's own setter, as the property is overridden below.
        paho.Client.on_socket_register_write.fset(
            self, self._on_socket_register_write_asyncio
        )
        paho.Client.on_socket_unregister_write.fset(
            self, self._on_socket_unregister_write_asyncio
        )
        # Messages that asyncio_publish waits for, by message id.
        self._pending_publishes: dict[
            int, tuple[asyncio.Future[int], paho.MQTTMessageInfo, int]
        ] = {}
        # SUBSCRIBE and UNSUBSCRIBE requests that asyncio_subscribe and
        # asyncio_unsubscribe wait for an ack of, by message id.
        self._pending_acks: dict[
            int, tuple[asyncio.Future[None], type[RuntimeError], str]
        ] = {}
        # Write callbacks set by the user. See the on_socket_* properties.
        self._user_on_socket_register_write: SocketCallback | None = None
        self._user_on_socket_unregister_write: SocketCallback | None = None

    # typing_extensions.Self needs typing-extensions>=4, which paho-mqtt-stubs
    # does not allow (it requires typing-extensions<4).
    async def __aenter__(self) -> AsyncioPahoClient:  # noqa: PYI034
        """Enter contex."""
        return self

    async def __aexit__(self, *args: object, **kwargs: Any) -> None:
        """Exit context.

        Disconnect, and wait until queued packets and DISCONNECT are sent and
        the socket is closed. Then wait for the network loop task and for the
        listener tasks that were started for events received before the
        disconnect.
        """
        loop_misc_task = self._loop_misc_task
        self.disconnect()
        on_disconnect_ex = await self._wait_for_socket_closed()
        if loop_misc_task:
            # The task logs its own exception, see _on_loop_misc_done.
            await asyncio.gather(loop_misc_task, return_exceptions=True)
        await self._asyncio_listeners._wait_for_tasks()
        if on_disconnect_ex is not None:
            raise on_disconnect_ex

    # The client registers its socket with the event loop when Paho opens and
    # closes it, in reconnect() and _sock_close() below, not in on_socket_open
    # and on_socket_close: Paho calls those while it holds a lock that is not
    # reentrant, so reconnect() called from a Paho callback would deadlock.
    # Paho reads on_socket_register_write and on_socket_unregister_write
    # through these properties, which always return the client's callbacks. A
    # callback set by the user is called by the client's, after its own work.

    @property
    def on_socket_register_write(self) -> SocketCallback:
        """Callback called when the socket needs writing."""
        return self._on_socket_register_write_asyncio

    @on_socket_register_write.setter
    def on_socket_register_write(self, func: SocketCallback | None) -> None:
        self._user_on_socket_register_write = func

    @property
    def on_socket_unregister_write(self) -> SocketCallback:
        """Callback called when the socket doesn't need writing anymore."""
        return self._on_socket_unregister_write_asyncio

    @on_socket_unregister_write.setter
    def on_socket_unregister_write(self, func: SocketCallback | None) -> None:
        self._user_on_socket_unregister_write = func

    @property
    def asyncio_listeners(self) -> _Listeners:
        """Async listeners."""
        return self._asyncio_listeners

    def connect_async(
        self,
        host: str,
        port: int = 1883,
        keepalive: int = 60,
        bind_address: str = "",
        bind_port: int = 0,
        clean_start: bool | int = paho.MQTT_CLEAN_START_FIRST_ONLY,
        properties: paho.Properties | None = None,
    ) -> None:
        """
        Connect to a remote broker asynchronously.

        This is a non-blocking connect call that can be used to provide very quick start.
        """
        self._check_event_loop_supported()
        self._is_connect_async = True
        self._ensure_loop_misc_started()  # loop must be started for connect to proceed
        super().connect_async(
            host, port, keepalive, bind_address, bind_port, clean_start, properties
        )

    def disconnect(
        self,
        reasoncode: paho.ReasonCodes = None,
        properties: paho.Properties | None = None,
    ) -> int:
        """Disconnect a connected client from the broker."""
        self._is_disconnecting = True
        result: int = super().disconnect(reasoncode, properties)
        # With a socket, Paho first sends what is queued, then DISCONNECT, and
        # then closes the socket: what is not confirmed by then fails when it
        # closes. Without a socket, nothing more will be confirmed.
        if self._sock is None:  # type: ignore[attr-defined]
            self._fail_pending("the client disconnected", only_qos0=False)
        if self._loop_misc_task:
            self._loop_misc_task.cancel()
            self._loop_misc_task = None
        return result

    async def asyncio_connect(
        self,
        host: str,
        port: int = 1883,
        keepalive: int = 60,
        bind_address: str = "",
        bind_port: int = 0,
        clean_start: bool | int = paho.MQTT_CLEAN_START_FIRST_ONLY,
        properties: paho.Properties | None = None,
        ignore_connect_error: bool = False,
    ) -> Any | None:
        """Connect to a remote broker asynchronously and return when done."""
        connect_future: asyncio.Future[int] = self._event_loop.create_future()
        self._connect_callback_ex = None
        self._connect_callback_ex = None

        if self.on_connect not in (
            None,
            self._asyncio_listeners._on_connect_forwarder,
        ) or self.on_connect_fail not in (
            None,
            self._asyncio_listeners._on_connect_fail_forwarder,
        ):
            raise RuntimeError(
                "async_connect cannot be used when on_connect or on_connect_fail is set. "
                "Use asyncio_listeners instead of setting on_connect."
            )

        async def connect_callback(*args: Any) -> None:
            nonlocal connect_future
            if self._connect_callback_ex or self._connect_ex:
                connect_exception = self._connect_ex or self._connect_callback_ex
                assert connect_exception
                connect_future.set_exception(connect_exception)
            else:
                result_code = args[3]
                connect_future.set_result(result_code)

        unsubscribe_connect = self.asyncio_listeners.add_on_connect(
            connect_callback, is_high_pri=True
        )
        unsubscribe_connect_fail = self.asyncio_listeners.add_on_connect_fail(
            connect_callback, is_high_pri=True
        )
        try:
            self.connect_async(
                host, port, keepalive, bind_address, bind_port, clean_start, properties
            )

            result_code = await connect_future

            if not ignore_connect_error and result_code != paho.MQTT_ERR_SUCCESS:
                self.disconnect(result_code, properties)
                raise connect_result_code_to_exception(result_code)

            return result_code
        finally:
            unsubscribe_connect()
            unsubscribe_connect_fail()

    async def asyncio_publish(
        self,
        topic: str,
        payload: Any | None = None,
        qos: int = 0,
        retain: bool = False,
        properties: paho.Properties | None = None,
    ) -> int:
        """Publish a message on a topic, and return its message id when published.

        Raises AsyncioMqttPublishError if the message will not be published: a
        QoS 0 message that was not sent when the connection was lost, or a QoS 1
        or 2 message that was not acknowledged when the client disconnected or
        stopped reconnecting. QoS 1 and 2 messages are sent again after a
        reconnect.
        """
        published_future: asyncio.Future[int] = self._event_loop.create_future()

        async def on_publish(client: paho.Client, userdata: Any, mid: int) -> None:
            pending = self._pending_publishes.get(mid)
            if pending and not pending[0].done():
                pending[0].set_result(mid)

        unsubscribe = self.asyncio_listeners.add_on_publish(
            on_publish, is_high_pri=True
        )
        try:
            info = super().publish(topic, payload, qos, retain, properties)
            # Raises if Paho did not accept the message, e.g. when not connected.
            if info.is_published():
                return info.mid
            self._pending_publishes[info.mid] = (published_future, info, qos)
            try:
                return await published_future
            finally:
                # Paho reuses message ids, so only remove our own entry.
                if (
                    self._pending_publishes.get(info.mid, (None,))[0]
                    is published_future
                ):
                    del self._pending_publishes[info.mid]
        finally:
            unsubscribe()

    def _fail_pending(self, reason: str, only_qos0: bool) -> None:
        """Fail the asyncio_* calls that wait for a broker answer that will not come.

        only_qos0 is true when the client will reconnect: Paho then sends QoS 1
        and 2 messages again, but not QoS 0 messages, SUBSCRIBE or UNSUBSCRIBE.
        """
        self._fail_pending_publishes(reason, only_qos0)
        for mid, (future, error, request) in list(self._pending_acks.items()):
            if not future.done():
                future.set_exception(
                    error(f"{request} {mid} was not acknowledged: {reason}")
                )

    def _fail_pending_publishes(self, reason: str, only_qos0: bool) -> None:
        for future, info, qos in list(self._pending_publishes.values()):
            if future.done() or info.is_published() or (only_qos0 and qos > 0):
                continue
            future.set_exception(
                AsyncioMqttPublishError(
                    f"Message {info.mid} was not confirmed as published: {reason}"
                )
            )

    async def asyncio_subscribe(
        self,
        topic: str | tuple[str | list[TopicList] | Any | TopicList],
        qos: int = 0,
        options: paho.SubscribeOptions | None = None,
        properties: paho.Properties | None = None,
    ) -> tuple[int, int] | None:
        """Subscribe the client to one or more topics, and wait for the SUBACK.

        Raises AsyncioMqttSubscribeError if the SUBACK will not arrive: when the
        connection was lost, the client disconnected or it stopped reconnecting.
        Returns (MQTT_ERR_NO_CONN, mid) without waiting if not connected.
        """
        self._asyncio_listeners._set_on_subscribe_forwarder()
        result: tuple[int, int] = super().subscribe(topic, qos, options, properties)
        if result[0] == paho.MQTT_ERR_NO_CONN:
            return result
        await self._wait_for_ack(result[1], AsyncioMqttSubscribeError, "SUBSCRIBE")
        return result

    async def asyncio_unsubscribe(
        self,
        topic: str | list[str],
        properties: paho.Properties | None = None,
    ) -> tuple[int, int] | None:
        """Unsubscribe the client from one or more topics, and wait for the UNSUBACK.

        Raises AsyncioMqttUnsubscribeError if the UNSUBACK will not arrive: when
        the connection was lost, the client disconnected or it stopped
        reconnecting. Returns (MQTT_ERR_NO_CONN, mid) without waiting if not
        connected.
        """
        self._asyncio_listeners._set_on_unsubscribe_forwarder()
        result: tuple[int, int] = super().unsubscribe(topic, properties)
        if result[0] == paho.MQTT_ERR_NO_CONN:
            return result
        await self._wait_for_ack(result[1], AsyncioMqttUnsubscribeError, "UNSUBSCRIBE")
        return result

    def _on_ack(self, mid: int) -> None:
        # Called from Paho's on_subscribe and on_unsubscribe callbacks. Resolve
        # the future at once, not in a task: a socket close handled in the same
        # loop step would otherwise fail it first.
        pending = self._pending_acks.get(mid)
        if pending and not pending[0].done():
            pending[0].set_result(None)

    async def _wait_for_ack(
        self, mid: int, error: type[RuntimeError], request: str
    ) -> None:
        """Wait for the ack of a request; raise error if it will not arrive.

        Paho does not send SUBSCRIBE or UNSUBSCRIBE again after a reconnect, so
        the ack will not arrive once the connection is lost.
        """
        future: asyncio.Future[None] = self._event_loop.create_future()
        self._pending_acks[mid] = (future, error, request)
        try:
            await future
        finally:
            # Paho reuses message ids, so only remove our own entry.
            if self._pending_acks.get(mid, (None,))[0] is future:
                del self._pending_acks[mid]

    def user_data_set(self, userdata: Any) -> None:
        """Set the user data variable passed to callbacks. May be any data type."""
        self._userdata = userdata
        super().user_data_set(userdata)

    def loop_forever(self, *args: Any) -> None:
        """Invalid operation."""
        raise NotImplementedError(
            "loop_forever() cannot be used with AsyncioPahoClient."
        )

    def loop_start(self) -> None:
        """Invalid operation."""
        raise NotImplementedError(
            "The threaded interface of loop_start() cannot be used with AsyncioPahoClient."
        )

    def loop_stop(self, force: bool = ...) -> None:
        """Invalid operation."""
        raise NotImplementedError(
            "The threaded interface of loop_stop() cannot be used with AsyncioPahoClient."
        )

    def reconnect(self) -> int:
        """Reconnect the client after a disconnect. See Paho Client."""
        try:
            result: int = super().reconnect()
        finally:
            # Also when Paho raised after it opened the socket, e.g. in the
            # user's on_socket_open: _sock_close() then removes the reader.
            sock = self._sock  # type: ignore[attr-defined]
            if sock is not None:
                self._on_socket_opened(sock)
        return result

    def _sock_close(self) -> None:
        # Paho closes the socket here, and only here, after it calls
        # on_socket_unregister_write and on_socket_close.
        sock = self._sock  # type: ignore[attr-defined]
        if sock is not None:
            self._on_socket_closing(sock)
        super()._sock_close()  # type: ignore[misc]

    def _on_socket_opened(self, sock: socket.socket | Any) -> None:
        try:
            self._event_loop.add_reader(sock, self.loop_read)
        except NotImplementedError as ex:
            raise NotImplementedError(EVENT_LOOP_NOT_SUPPORTED) from ex
        # When transport="websockets", sock is WebsocketWrapper which has no setsockopt:
        if isinstance(sock, socket.socket):
            sock.setsockopt(socket.SOL_SOCKET, socket.SO_SNDBUF, 2048)
        self._ensure_loop_misc_started()

    def _on_socket_closing(self, sock: socket.socket | Any) -> None:
        # A loop without add_reader() has nothing registered to remove, and
        # usually no remove_reader() either.
        with contextlib.suppress(NotImplementedError):
            self._event_loop.remove_reader(sock)
        if self._is_disconnecting:
            self._fail_pending("the client disconnected", only_qos0=False)
        else:
            # Paho drops QoS 0 messages that were not sent, and sends QoS 1 and
            # 2 messages again after a reconnect.
            self._fail_pending(
                "the connection was lost", only_qos0=self._reconnect_on_failure
            )

    def _on_socket_register_write_asyncio(
        self, client: paho.Client, userdata: Any, sock: socket.socket
    ) -> None:
        try:
            self._event_loop.add_writer(sock, client.loop_write)
        except NotImplementedError as ex:
            raise NotImplementedError(EVENT_LOOP_NOT_SUPPORTED) from ex
        if self._user_on_socket_register_write:
            self._user_on_socket_register_write(client, userdata, sock)

    def _on_socket_unregister_write_asyncio(
        self, client: paho.Client, userdata: Any, sock: socket.socket
    ) -> None:
        with contextlib.suppress(NotImplementedError):  # See remove_reader above.
            self._event_loop.remove_writer(sock)
        if self._user_on_socket_unregister_write:
            self._user_on_socket_unregister_write(client, userdata, sock)

    async def _wait_for_socket_closed(self) -> Exception | None:
        """Wait until the socket is closed, and close it after a timeout.

        Return an exception that on_disconnect raised when called here.
        """
        # The event loop writes the queued packets, and Paho closes the socket
        # when DISCONNECT is written. Close it if that takes too long, e.g. when
        # the broker stops reading, so that the socket does not leak.
        deadline = self._event_loop.time() + self._DISCONNECT_TIMEOUT
        # _sock and _sock_close are private Paho API, not in paho-mqtt-stubs.
        while self._sock is not None:  # type: ignore[attr-defined]
            if self._event_loop.time() >= deadline:
                self._log(
                    paho.MQTT_LOG_WARNING,
                    "Timeout sending DISCONNECT after %s seconds, closing the socket",
                    self._DISCONNECT_TIMEOUT,
                )
                self._sock_close()
                # Paho reports a connection lost while disconnecting with 0.
                try:
                    self._do_on_disconnect(paho.MQTT_ERR_SUCCESS)  # type: ignore[attr-defined]
                except Exception as ex:  # noqa: BLE001 - raised after the exit
                    return ex
                return None
            await asyncio.sleep(0.01)
        return None

    def _check_event_loop_supported(self) -> None:
        """Fail early on the Windows ProactorEventLoop."""
        if sys.platform == "win32" and isinstance(
            self._event_loop, asyncio.ProactorEventLoop
        ):
            raise NotImplementedError(EVENT_LOOP_NOT_SUPPORTED)

    def _ensure_loop_misc_started(self) -> None:
        if self._loop_misc_task is None:
            self._loop_misc_task = self._start_loop_misc()

        if self._loop_misc_task.done():
            self._log(paho.MQTT_LOG_DEBUG, "loop_misc task was done.")
            self._loop_misc_task = self._start_loop_misc()

    def _start_loop_misc(self) -> asyncio.Task[None]:
        task = self._event_loop.create_task(self._loop_misc())
        task.add_done_callback(self._on_loop_misc_done)
        return task

    def _on_loop_misc_done(self, task: asyncio.Task[None]) -> None:
        # Retrieve the exception, so that asyncio does not report it as never
        # retrieved. A failed connect is also reported through on_connect_fail
        # and asyncio_connect.
        if task.cancelled():
            return
        ex = task.exception()
        if ex is not None:
            self._log(
                paho.MQTT_LOG_WARNING, "Exception raised by loop_misc task: %r", ex
            )
        # The client does not reconnect without this task, so messages waiting
        # for a reconnect will not be published. Skip this if disconnect()
        # stopped the task (it fails the publishes itself and clears the task),
        # or if a newer task replaced it for a new connection.
        if task is self._loop_misc_task:
            self._fail_pending("the client stopped reconnecting", only_qos0=False)

    async def _loop_misc(self) -> None:
        try:
            self._connect_ex = None
            self._is_disconnecting = False
            if self._is_connect_async:
                try:
                    self.reconnect()
                except Exception as ex:
                    self._connect_ex = ex
                    # A socket may be open if the failure came after Paho opened
                    # it, e.g. when add_reader() is not supported. Let Paho close
                    # it, so that disconnect() does not use it and it does not
                    # leak. This must not run inside a Paho callback, as Paho
                    # holds a non-reentrant lock while it calls them.
                    self._sock_close()
                    on_connect_fail = super().on_connect_fail
                    if on_connect_fail:
                        on_connect_fail(self, self._userdata)
                    raise

                self._is_connect_async = False

            while True:
                return_code = paho.MQTT_ERR_SUCCESS
                while return_code == paho.MQTT_ERR_SUCCESS:
                    return_code = self.loop_misc()
                    await asyncio.sleep(1)

                if self._is_disconnecting or not self._reconnect_on_failure:
                    self._log(paho.MQTT_LOG_DEBUG, "Disconnecting. Exit misc loop.")
                    return

                await self._async_reconnect_wait()

                if self._is_disconnecting:
                    self._log(paho.MQTT_LOG_DEBUG, "Disconnecting. Exit misc loop.")
                    return

                self._reconnect()
        except asyncio.CancelledError:
            self._log(paho.MQTT_LOG_DEBUG, "Loop misc cancelled.")
            return

    def _reconnect(self) -> None:
        try:
            self.reconnect()
        except (OSError, paho.WebsocketConnectionError):
            on_connect_fail = super().on_connect_fail
            if on_connect_fail:
                on_connect_fail(self, self._userdata)
            self._log(paho.MQTT_LOG_DEBUG, "Connection failed, retrying")

    async def _async_reconnect_wait(self) -> None:
        # See reconnect_delay_set for details
        now = time.monotonic()
        with self._reconnect_delay_mutex:
            self._reconnect_delay: int
            if self._reconnect_delay is None:
                self._reconnect_delay = self._reconnect_min_delay
            else:
                self._reconnect_delay = min(
                    self._reconnect_delay * 2,
                    self._reconnect_max_delay,
                )

            target_time = now + self._reconnect_delay

        remaining = target_time - now
        await asyncio.sleep(remaining)

    def _log(self, level: Any, fmt: object, *args: object) -> None:
        easy_log = getattr(super(), "_easy_log", None)
        if easy_log is not None:
            easy_log(level, fmt, *args)


class _EventType(Enum):
    ON_CONNECT = auto()
    ON_CONNECT_FAILED = auto()
    ON_MESSAGE = auto()
    ON_SUBSCRIBE = auto()
    ON_UNSUBSCRIBE = auto()
    ON_PUBLISH = auto()


class _Listeners:
    def __init__(
        self,
        client: AsyncioPahoClient,
        loop: asyncio.AbstractEventLoop,
        log: Callable[..., None],
    ) -> None:
        self._client = client
        self._event_loop = loop
        self._async_listeners: dict[_EventType, list[Any]] = {}
        self._log = log
        # Keep references to running listener tasks. The event loop only keeps
        # weak references, and the client waits for them on exit.
        self._tasks: set[asyncio.Task[None]] = set()

    def _start_task(self, coro: Any, name: str) -> None:
        task = self._event_loop.create_task(coro, name=name)
        self._tasks.add(task)
        task.add_done_callback(self._tasks.discard)
        task.add_done_callback(self._handle_callback_result)

    async def _wait_for_tasks(self) -> None:
        # A listener task may start more listener tasks, so repeat until none
        # are left. Wait only for tasks that are not done: a done task stays in
        # the set until its done callbacks run, and gather() of done tasks does
        # not yield to the event loop on Python 3.12 and later. Exceptions are
        # logged by _handle_callback_result.
        while pending := [task for task in self._tasks if not task.done()]:
            await asyncio.gather(*pending, return_exceptions=True)

    def _handle_callback_result(self, task: asyncio.Task[None]) -> None:
        try:
            task.result()
            self._log(
                paho.MQTT_LOG_DEBUG, "%s callback task completed", task.get_name()
            )
        except asyncio.CancelledError:
            pass  # Task cancellation should not be logged as an error.
        except Exception as ex:  # noqa: BLE001 - a failing listener must not stop others
            self._log(
                paho.MQTT_LOG_WARNING,
                "Exception raised by %s callback task: %r",
                task.get_name(),
                ex,
            )

    def _get_async_listeners(self, event_type: _EventType) -> list[Any]:
        return self._async_listeners.setdefault(event_type, [])

    def _add_async_listener(
        self, event_type: _EventType, callback, is_high_pri=False
    ) -> Callable[[], None]:
        listeners = self._get_async_listeners(event_type)
        if is_high_pri:
            listeners.insert(0, callback)
        else:
            listeners.append(callback)

        def unsubscribe() -> None:
            if callback in listeners:
                listeners.remove(callback)

        return unsubscribe

    def _async_forwarder(self, event_type: _EventType, *args: Any) -> None:
        async_listeners = self._get_async_listeners(event_type)
        for listener in async_listeners:
            self._start_task(listener(*args), event_type.name)

    def add_on_connect(
        self,
        callback: Callable[[paho.Client, Any, dict[str, Any], int], Awaitable[None]]
        | Callable[
            [paho.Client, Any, dict[str, Any], paho.ReasonCodes, paho.Properties],
            Awaitable[None],
        ],
        is_high_pri: bool = False,
    ) -> Callable[[], None]:
        """Add on_connect async listener."""
        paho.Client.on_connect.fset(self._client, self._on_connect_forwarder)
        return self._add_async_listener(_EventType.ON_CONNECT, callback, is_high_pri)

    def _on_connect_forwarder(self, *args: Any) -> None:
        self._client._connect_callback_ex = None
        try:
            self._async_forwarder(_EventType.ON_CONNECT, *args)
        except Exception as ex:  # noqa: BLE001 - re-raised by asyncio_connect
            self._client._connect_callback_ex = ex

    def add_on_connect_fail(
        self,
        callback: Callable[[paho.Client, Any], Awaitable[None]],
        is_high_pri: bool = False,
    ) -> Callable[[], None]:
        """Add on_connect_fail async listener."""
        on_connect_fail = paho.Client.on_connect_fail
        on_connect_fail.fset(self._client, self._on_connect_fail_forwarder)
        return self._add_async_listener(
            _EventType.ON_CONNECT_FAILED, callback, is_high_pri
        )

    def _on_connect_fail_forwarder(self, *args: Any) -> None:
        self._async_forwarder(_EventType.ON_CONNECT_FAILED, *args)

    def add_on_message(
        self,
        callback: Callable[[paho.Client, Any, paho.MQTTMessage], Awaitable[None]],
    ) -> Callable[[], None]:
        """Add on_connect_fail async listener."""

        def forwarder(*args: Any) -> None:
            self._async_forwarder(_EventType.ON_MESSAGE, *args)

        paho.Client.on_message.fset(self._client, forwarder)
        return self._add_async_listener(_EventType.ON_MESSAGE, callback)

    def message_callback_add(
        self,
        sub: str,
        callback: Callable[
            [paho.Client, Any, paho.MQTTMessage],
            Coroutine[Any, Any, None] | Generator[Any, None, None],
        ],
    ) -> None:
        """Register an async message callback for a specific topic."""

        def forwarder(*args: Any) -> None:
            self._start_task(callback(*args), "message_callback")

        self._client.message_callback_add(sub, forwarder)

    def add_on_subscribe(
        self,
        callback: Callable[[paho.Client, Any, int, tuple[int, ...]], Awaitable[None]]
        | Callable[
            [paho.Client, Any, int, list[int], paho.Properties], Awaitable[None]
        ],
        is_high_pri: bool = False,
    ) -> Callable[[], None]:
        """Add on_subscribe async listener."""
        self._set_on_subscribe_forwarder()
        return self._add_async_listener(_EventType.ON_SUBSCRIBE, callback, is_high_pri)

    def _set_on_subscribe_forwarder(self) -> None:
        def forwarder(*args: Any) -> None:
            self._client._on_ack(args[2])
            self._async_forwarder(_EventType.ON_SUBSCRIBE, *args)

        paho.Client.on_subscribe.fset(self._client, forwarder)

    def add_on_unsubscribe(
        self,
        callback: Callable[[paho.Client, Any, int], Awaitable[None]]
        | Callable[
            [paho.Client, Any, int, paho.Properties, Any],
            Awaitable[None],
        ],
        is_high_pri: bool = False,
    ) -> Callable[[], None]:
        """Add on_unsubscribe async listener.

        MQTT v3 callbacks get (client, userdata, mid), MQTT v5 callbacks also
        get properties and reason codes.
        """
        self._set_on_unsubscribe_forwarder()
        return self._add_async_listener(
            _EventType.ON_UNSUBSCRIBE, callback, is_high_pri
        )

    def _set_on_unsubscribe_forwarder(self) -> None:
        def forwarder(*args: Any) -> None:
            self._client._on_ack(args[2])
            self._async_forwarder(_EventType.ON_UNSUBSCRIBE, *args)

        paho.Client.on_unsubscribe.fset(self._client, forwarder)

    def add_on_publish(
        self,
        callback: Callable[[paho.Client, Any, int], Awaitable[None]],
        is_high_pri: bool = False,
    ) -> Callable[[], None]:
        """Add on_publish async listener."""

        def forwarder(*args: Any) -> None:
            self._async_forwarder(_EventType.ON_PUBLISH, *args)

        paho.Client.on_publish.fset(self._client, forwarder)
        return self._add_async_listener(_EventType.ON_PUBLISH, callback, is_high_pri)
