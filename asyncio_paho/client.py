"""Asyncio Paho MQTT Client module."""

from __future__ import annotations

import asyncio
import contextlib
import inspect
import itertools
import socket
import sys
import time
from collections.abc import Awaitable, Callable
from enum import Enum, auto
from typing import (
    TYPE_CHECKING,
    Any,
    Coroutine,
    Generator,
    List,
    Literal,
    NoReturn,
    Union,
)

import paho.mqtt.client as paho
from paho.mqtt import MQTTException, _packet
from paho.mqtt.enums import CallbackAPIVersion, MQTTErrorCode, MQTTProtocolVersion
from paho.mqtt.properties import Properties
from paho.mqtt.reasoncodes import ReasonCode
from paho.mqtt.subscribeoptions import SubscribeOptions

TopicList = List[Union[str, int]]
if TYPE_CHECKING:
    SocketCallback = Callable[[paho.Client, Any, Any], None]


_CALLBACK_API_VERSION_NOT_SUPPORTED = (
    "asyncio-paho supports only CallbackAPIVersion.VERSION2 (the default). "
    'See "Upgrading from 0.7" in the README: '
    "https://github.com/toreamun/asyncio-paho#upgrading-from-07"
)


_EVENT_LOOP_NOT_SUPPORTED = (
    "AsyncioPahoClient needs an event loop that supports add_reader() and "
    "add_writer(), such as asyncio.SelectorEventLoop. The default event loop on "
    "Windows (ProactorEventLoop) does not. On Python 3.12 and later, use "
    "asyncio.run(main(), loop_factory=asyncio.SelectorEventLoop). On older "
    "versions, call asyncio.set_event_loop_policy("
    "asyncio.WindowsSelectorEventLoopPolicy()) before asyncio.run()."
)


# Bad username or password, and not authorised: the reason codes that Paho
# gives in the CONNACK for both protocols.
_AUTH_ERROR_CODES = {134, 135}


def _connect_refused(reason_code: ReasonCode) -> AsyncioMqttConnectError:
    """The exception for a CONNACK that refuses the connection."""
    message = f"Connection refused: {reason_code}"
    # ReasonCode is not hashable, so look up its int value.
    if reason_code.value in _AUTH_ERROR_CODES:
        return AsyncioMqttAuthError(message, reason_code)
    return AsyncioMqttConnectError(message, reason_code)


def _check_topics_not_empty(topic: object) -> None:
    # Paho sends an UNSUBSCRIBE without topics for an empty list, and the
    # broker closes the connection. Paho raises ValueError itself for an
    # empty SUBSCRIBE.
    if isinstance(topic, list) and not topic:
        raise ValueError("No topic specified.")


def _set_with_paho_setter(
    client: paho.Client,
    name: Literal[
        "on_connect",
        "on_connect_fail",
        "on_message",
        "on_socket_register_write",
        "on_socket_unregister_write",
    ],
    callback: Callable[..., Any] | None,
) -> None:
    # Paho's own setter of a callback property, also where it is overridden.
    getattr(paho.Client, name).fset(client, callback)


class AsyncioMqttConnectError(MQTTException):
    """The connection was refused by the broker, or not established."""

    def __init__(self, message: str, reason_code: ReasonCode | None = None):
        """Initialize AsyncioMqttConnectError.

        reason_code is the code of the CONNACK that refused the connection, or
        None when the connection was not established for another reason.
        """
        super().__init__(message)
        self.message = message
        self.reason_code = reason_code


class AsyncioMqttAuthError(AsyncioMqttConnectError):
    """The broker refused the username and password, or the client."""


class AsyncioMqttPublishError(RuntimeError):
    """The message was refused by the broker, or not published."""

    def __init__(self, message: str, reason_code: ReasonCode | None = None):
        """Initialize AsyncioMqttPublishError.

        reason_code is the code of the PUBACK or PUBREC that refused the
        message, or None when it was not published for another reason.
        """
        super().__init__(message)
        self.reason_code = reason_code


class _AckError(RuntimeError):
    """A SUBSCRIBE or UNSUBSCRIBE that the broker refused, or did not ack."""

    def __init__(self, message: str, reason_codes: list[ReasonCode] | None = None):
        """Initialize the error.

        reason_codes are the codes of the SUBACK or UNSUBACK, one for each
        topic, when it refused a topic. None when there was no ack.
        """
        super().__init__(message)
        self.reason_codes = reason_codes


class AsyncioMqttSubscribeError(_AckError):
    """The subscription was refused by the broker, or not acknowledged."""


class AsyncioMqttUnsubscribeError(_AckError):
    """The unsubscription was refused by the broker, or not acknowledged."""


class _PendingCall:
    """An asyncio_* call that waits for an answer from the broker."""

    __slots__ = ("error", "future", "info", "resendable")

    def __init__(
        self,
        future: asyncio.Future[Any],
        error: Callable[[str], Exception],
        resendable: bool,
        info: paho.MQTTMessageInfo | None = None,
    ) -> None:
        self.future = future

        # Creates the exception for the reason the answer will not come.
        self.error = error

        # Paho tries again after a reconnect: a QoS 1 or 2 message, or CONNECT.
        self.resendable = resendable

        # The message of a publish: a QoS 0 message is published when sent.
        self.info = info


class AsyncioPahoClient(paho.Client):
    """Paho MQTT Client using asyncio for connection loop."""

    # Seconds that disconnect() waits for queued packets and DISCONNECT to be
    # sent, before it closes the socket.
    _DISCONNECT_TIMEOUT = 5.0

    # The send buffer size the client asks the socket for (see
    # _on_socket_opened). The system may give a somewhat larger buffer.
    _SEND_BUFFER_SIZE = 2048

    def __init__(
        self,
        callback_api_version: CallbackAPIVersion = CallbackAPIVersion.VERSION2,
        client_id: str | None = "",
        clean_session: bool | None = None,
        userdata: Any = None,
        protocol: MQTTProtocolVersion = paho.MQTTv311,
        transport: Literal["tcp", "websockets", "unix"] = "tcp",
        reconnect_on_failure: bool = True,
        manual_ack: bool = False,
        *,
        loop: asyncio.AbstractEventLoop | None = None,
    ) -> None:
        """Initialize AsyncioPahoClient. See Paho Client for documentation.

        Unlike Paho, callback_api_version is VERSION2 by default, and VERSION1
        is not supported. loop is the event loop to use; by default the
        running loop.
        """
        # Before Paho warns that VERSION1 is deprecated. Also its value 1,
        # which Paho accepts on Python 3.12 and later. Paho explains a client
        # id given first.
        if callback_api_version in (
            CallbackAPIVersion.VERSION1,
            CallbackAPIVersion.VERSION1.value,
        ):
            raise ValueError(_CALLBACK_API_VERSION_NOT_SUPPORTED)
        super().__init__(
            callback_api_version,
            client_id,
            clean_session,
            userdata,
            protocol,
            transport,
            reconnect_on_failure,
            manual_ack,
        )
        self._event_loop = loop or asyncio.get_running_loop()
        self._userdata = userdata
        self._reconnect_on_failure = reconnect_on_failure
        self._is_disconnecting = False
        self._is_connect_async = False
        self._is_blocking_connect = False
        self._reconnect_attempted = False
        self._loop_misc_task: asyncio.Task[None] | None = None

        # Why the client will not deliver anything until it connects again:
        # set when it disconnects or stops reconnecting.
        self._stopped_reason: str | None = None

        # Closes the socket if disconnect() cannot send DISCONNECT in time.
        self._disconnect_task: asyncio.Task[Exception | None] | None = None
        self._disconnect_sock: Any = None

        self._asyncio_listeners = _Listeners(self, self._event_loop, self._log)

        # Paho also reads its private callback attribute to decide whether to
        # write directly or wait for on_socket_register_write. Set it through
        # Paho's own setter, as the property is overridden below.
        _set_with_paho_setter(
            self, "on_socket_register_write", self._on_socket_register_write_asyncio
        )
        _set_with_paho_setter(
            self,
            "on_socket_unregister_write",
            self._on_socket_unregister_write_asyncio,
        )

        # The asyncio_* calls that wait for an answer from the broker, by
        # ("publish", mid) for QoS 1 and 2, ("publish qos 0", mid), ("ack", mid)
        # for SUBSCRIBE and UNSUBSCRIBE, and ("connect", number).
        self._pending_calls: dict[tuple[str, int], _PendingCall] = {}
        self._connect_numbers = itertools.count()

        # Callbacks set by the user, by name. See the properties below and
        # _call_user_callback.
        self._user_callbacks: dict[str, Callable[..., None] | None] = {}
        self._in_user_callback: set[str] = set()

        # QoS 0 messages that asyncio_publish() waits for, by mid.
        self._unwritten_qos0: dict[int, paho.MQTTMessageInfo] = {}

        # Paho writes, and calls on_publish for QoS 0 messages written.
        self._writing = False

        # How many times Paho has called on_disconnect. See _run_network_call.
        self._disconnects_reported = 0

        # A read of data held by the SSL layer is scheduled.
        self._read_scheduled = False

        # When the socket was opened; the reconnect delay before it (the
        # shortest delay if no wait came before it); the same delay, kept only
        # if that reconnect followed a callback error; and whether the next
        # reconnect does. See _keep_reconnect_delay_after_short_connection.
        self._socket_opened_at = 0.0
        self._delay_before_socket: float = 0.0
        self._last_reconnect_delay: int | None = None
        self._after_callback_error = False

    def __del__(self) -> None:
        """Close the sockets, as Paho does.

        Not when __init__ raised before Paho set them, as it does for
        VERSION1: Paho's __del__ would raise AttributeError.
        """
        if hasattr(self, "_sockpairW"):
            super().__del__()

    # typing.Self is new in Python 3.11.
    async def __aenter__(self) -> AsyncioPahoClient:  # noqa: PYI034
        """Enter contex."""
        return self

    async def __aexit__(self, *args: object, **kwargs: Any) -> None:
        """Exit context.

        Disconnect, and wait until queued packets and DISCONNECT are sent and
        the socket is closed, for up to _DISCONNECT_TIMEOUT seconds. Then wait
        for the network loop task and for the listener tasks that were started
        for events received before the disconnect.
        """
        loop_misc_task = self._loop_misc_task
        error: Exception | None = None
        try:
            self.disconnect()
        except Exception as ex:  # noqa: BLE001 - raised after the cleanup
            # From a user callback. disconnect() still did its own work.
            self._log(paho.MQTT_LOG_ERR, "Caught exception in disconnect: %r", ex)
            error = ex
        if self._disconnect_task is not None:
            # Shielded, so that the socket is closed also if exit is cancelled.
            on_disconnect_ex = await asyncio.shield(self._disconnect_task)
            error = error or on_disconnect_ex
        if loop_misc_task:
            # The task logs its own exception, see _on_loop_misc_done.
            await asyncio.gather(loop_misc_task, return_exceptions=True)
        await self._asyncio_listeners._wait_for_tasks()

        # Not if the body raised: its exception matters more, and this one is
        # logged.
        if error is not None and not (args and args[0] is not None):
            raise error

    # Paho reads on_socket_register_write, on_socket_unregister_write,
    # on_publish, on_subscribe, on_unsubscribe and on_disconnect through these
    # properties, which always return the client's callbacks. A callback set
    # by the user is called by the client's, after its own work.

    @property
    def on_socket_register_write(self) -> SocketCallback:
        """Callback called when the socket needs writing."""
        return self._on_socket_register_write_asyncio

    @on_socket_register_write.setter
    def on_socket_register_write(self, func: SocketCallback | None) -> None:
        self._user_callbacks["on_socket_register_write"] = func

    @property
    def on_socket_unregister_write(self) -> SocketCallback:
        """Callback called when the socket doesn't need writing anymore."""
        return self._on_socket_unregister_write_asyncio

    @on_socket_unregister_write.setter
    def on_socket_unregister_write(self, func: SocketCallback | None) -> None:
        self._user_callbacks["on_socket_unregister_write"] = func

    @property
    def on_publish(self) -> Callable[..., None]:
        """Callback called when a message has been sent or acknowledged."""
        return self._on_publish_asyncio

    @on_publish.setter
    def on_publish(self, func: Callable[..., None] | None) -> None:
        self._user_callbacks["on_publish"] = func

    @property
    def on_subscribe(self) -> Callable[..., None]:
        """Callback called when the broker acknowledges a subscribe."""
        return self._on_subscribe_asyncio

    @on_subscribe.setter
    def on_subscribe(self, func: Callable[..., None] | None) -> None:
        self._user_callbacks["on_subscribe"] = func

    @property
    def on_unsubscribe(self) -> Callable[..., None]:
        """Callback called when the broker acknowledges an unsubscribe."""
        return self._on_unsubscribe_asyncio

    @on_unsubscribe.setter
    def on_unsubscribe(self, func: Callable[..., None] | None) -> None:
        self._user_callbacks["on_unsubscribe"] = func

    @property
    def on_disconnect(self) -> Callable[..., None]:
        """Callback called when the connection has ended."""
        return self._on_disconnect_asyncio

    @on_disconnect.setter
    def on_disconnect(self, func: Callable[..., None] | None) -> None:
        self._user_callbacks["on_disconnect"] = func

    def _on_disconnect_asyncio(self, *args: Any) -> None:
        self._disconnects_reported += 1  # Also if the user's callback raises.
        self._call_user_callback("on_disconnect", args)

    def _on_publish_asyncio(
        self,
        client: paho.Client,
        userdata: Any,
        mid: int,
        reason_code: ReasonCode,
        properties: Properties,
    ) -> None:
        # Paho calls on_publish when it reads the PUBACK or PUBCOMP of a QoS 1
        # or 2 message, and when it has written a QoS 0 message. Calls for QoS
        # 0 messages are answered in _answer_written_qos0().
        #
        # Answer at once, not in a task: a socket close handled in the same
        # loop step would otherwise fail the call first.
        #
        # Paho may give a QoS 0 message the mid of a QoS 1 or 2 message in
        # flight, so on_publish while the client writes is not their ack.
        # Writes that the user, or Paho after a CONNACK, starts with
        # loop_write() are not told apart.
        #
        # Only a PUBACK refuses here. A QoS 2 message refused in its PUBREC
        # was answered then, and Paho still sends PUBREL. A PUBCOMP with a
        # failure, such as Packet identifier not found after a reconnect in
        # which the broker lost the session, follows a PUBREC that accepted
        # the message. Paho removes the message after this callback.
        if not self._writing:
            message = self._out_messages.get(mid) if reason_code.is_failure else None
            if message is not None and message.qos == 1:
                self._refuse_publish(mid, reason_code)
            else:
                self._answer(("publish", mid), mid)
        args = (client, userdata, mid, reason_code, properties)
        self._call_user_callback("on_publish", args)
        self._asyncio_listeners._async_forwarder(_EventType.ON_PUBLISH, *args)

    def _on_subscribe_asyncio(
        self,
        client: paho.Client,
        userdata: Any,
        mid: int,
        reason_codes: list[ReasonCode],
        properties: Properties,
    ) -> None:
        # Paho calls it only for a SUBACK that it could read.
        self._answer(("ack", mid), list(reason_codes))
        args = (client, userdata, mid, reason_codes, properties)
        self._call_user_callback("on_subscribe", args)
        self._asyncio_listeners._async_forwarder(_EventType.ON_SUBSCRIBE, *args)

    def _on_unsubscribe_asyncio(
        self,
        client: paho.Client,
        userdata: Any,
        mid: int,
        reason_codes: list[ReasonCode],
        properties: Properties,
    ) -> None:
        self._answer(("ack", mid), list(reason_codes))
        args = (client, userdata, mid, reason_codes, properties)
        self._call_user_callback("on_unsubscribe", args)
        self._asyncio_listeners._async_forwarder(_EventType.ON_UNSUBSCRIBE, *args)

    def _check_callback_not_hidden(self, name: str) -> None:
        """Raise if a subclass hides the client's callback property name.

        Paho calls the subclass attribute instead, so an asyncio_* call would
        never get its answer, or the client would never write.
        """
        if (
            inspect.getattr_static(type(self), name)
            is not vars(AsyncioPahoClient)[name]
        ):
            raise TypeError(
                f"{type(self).__name__} defines {name}, which hides the callback "
                f"that the client needs. Set it as an attribute instead, "
                f"for example self.{name} = self.handler in __init__()."
            )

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
        clean_start: paho.CleanStartOption = paho.MQTT_CLEAN_START_FIRST_ONLY,
        properties: Properties | None = None,
    ) -> None:
        """
        Connect to a remote broker asynchronously.

        This is a non-blocking connect call that can be used to provide very quick
        start.
        """
        self._check_event_loop_supported()
        self._check_callback_not_hidden("on_socket_register_write")
        self._check_callback_not_hidden("on_socket_unregister_write")

        # Paho closes an open socket before it checks most of the arguments.
        # If one is wrong, it raises with the socket closed and with the
        # arguments before it already set, and the network loop task connects
        # again as after a lost connection.
        super().connect_async(
            host, port, keepalive, bind_address, bind_port, clean_start, properties
        )
        self._start_delivering()

        # A new connect, also from connect(), starts at the shortest delay.
        self._reset_reconnect_delay()

        # Paho's connect() connects itself, after it calls connect_async().
        self._is_connect_async = not self._is_blocking_connect
        if self._is_connect_async and self._loop_misc_task is not None:
            # A running task does not connect again: start one that does.
            self._loop_misc_task.cancel()
            self._loop_misc_task = None
        self._ensure_loop_misc_started()  # loop must be started for connect to proceed

    def connect(
        self,
        host: str,
        port: int = 1883,
        keepalive: int = 60,
        bind_address: str = "",
        bind_port: int = 0,
        clean_start: paho.CleanStartOption = paho.MQTT_CLEAN_START_FIRST_ONLY,
        properties: Properties | None = None,
    ) -> MQTTErrorCode:
        """Connect to a remote broker. This blocks until the socket is open.

        Prefer connect_async() or asyncio_connect(). See Paho Client.
        """
        self._is_blocking_connect = True
        self._reconnect_attempted = False
        try:
            result = super().connect(
                host, port, keepalive, bind_address, bind_port, clean_start, properties
            )
        except BaseException:
            if not self._reconnect_attempted:
                raise  # Paho rejected the arguments, see connect_async().

            # As with Paho, a failed connect() does not connect in the background,
            # so calls still waiting for a reconnect fail.
            if self._loop_misc_task is not None:
                self._loop_misc_task.cancel()
                self._loop_misc_task = None
            self._stopped_reason = "the connection failed"
            self._fail_pending(self._stopped_reason)
            raise
        finally:
            self._is_blocking_connect = False
        return result

    def disconnect(
        self,
        reasoncode: ReasonCode | None = None,
        properties: Properties | None = None,
    ) -> MQTTErrorCode:
        """Disconnect a connected client from the broker.

        Queued packets and DISCONNECT are sent, and the socket is closed after
        _DISCONNECT_TIMEOUT seconds if that takes longer.
        """
        self._check_in_loop_thread("disconnect")
        self._reset_reconnect_delay()
        reason = "the client disconnected"
        self._is_disconnecting = True
        self._stopped_reason = reason
        try:
            result = super().disconnect(reasoncode, properties)
        finally:
            # Also if a user callback raised in Paho.
            self._stop_after_disconnect(reason)
        return result

    def _check_in_loop_thread(self, name: str) -> None:
        """Raise if called from another thread while the event loop runs.

        Like asyncio, the client is not thread-safe: from another thread, it
        would schedule work that the event loop never runs.
        """
        if not self._event_loop.is_running():
            return
        try:
            running_loop: asyncio.AbstractEventLoop | None = asyncio.get_running_loop()
        except RuntimeError:
            running_loop = None
        if running_loop is not self._event_loop:
            raise RuntimeError(
                f"{name}() must be called from the event loop's thread. From "
                f"another thread, use loop.call_soon_threadsafe(client.{name})."
            )

    def _stop_after_disconnect(self, reason: str) -> None:
        # The client stops connecting.
        self._fail_pending(reason, kind="connect")
        sock = self._socket()
        if sock is None:
            # Nothing more will be confirmed.
            self._fail_pending(reason)
        elif sock is not self._disconnect_sock or self._disconnect_task is None:
            # Paho first sends what is queued, then DISCONNECT, and then closes
            # the socket: what is not confirmed by then fails when it closes.
            self._disconnect_sock = sock
            self._disconnect_task = self._event_loop.create_task(
                self._close_socket_after_timeout(sock)
            )
            self._disconnect_task.add_done_callback(self._on_disconnect_task_done)
        if self._loop_misc_task:
            self._loop_misc_task.cancel()
            self._loop_misc_task = None

    async def asyncio_connect(
        self,
        host: str,
        port: int = 1883,
        keepalive: int = 60,
        bind_address: str = "",
        bind_port: int = 0,
        clean_start: paho.CleanStartOption = paho.MQTT_CLEAN_START_FIRST_ONLY,
        properties: Properties | None = None,
        ignore_connect_error: bool = False,
    ) -> ReasonCode:
        """Connect to a remote broker, and return the reason code of the CONNACK.

        Raises AsyncioMqttConnectError, or AsyncioMqttAuthError for a refused
        username and password, if the broker refuses the connection; its
        reason_code is that of the CONNACK. With ignore_connect_error, the
        refusal is returned instead. Also raises AsyncioMqttConnectError, with
        reason_code None, if the connection is not established: when the
        client disconnects, or the connection is lost and the client does not
        reconnect.
        """
        if self.on_connect not in (
            None,
            self._asyncio_listeners._on_connect_forwarder,
        ) or self.on_connect_fail not in (
            None,
            self._asyncio_listeners._on_connect_fail_forwarder,
        ):
            raise RuntimeError(
                "async_connect cannot be used when on_connect or on_connect_fail "
                "is set. "
                "Use asyncio_listeners instead of setting on_connect."
            )

        self._asyncio_listeners._set_on_connect_forwarder()
        self.connect_async(
            host, port, keepalive, bind_address, bind_port, clean_start, properties
        )
        call = _PendingCall(
            self._event_loop.create_future(),
            lambda reason: AsyncioMqttConnectError(
                f"Connection was not established: {reason}"
            ),
            # The client tries again after a lost connection, if it reconnects.
            resendable=True,
        )
        reason_code: ReasonCode = await self._wait_for_answer(
            ("connect", next(self._connect_numbers)), call
        )

        if reason_code.is_failure and not ignore_connect_error:
            # Paho has closed the socket. Stop the reconnects.
            self.disconnect()
            raise _connect_refused(reason_code)

        return reason_code

    def _on_connack(self, reason_code: ReasonCode) -> None:
        # Called from Paho's on_connect callback.
        for key in [key for key in self._pending_calls if key[0] == "connect"]:
            self._answer(key, reason_code)

    async def asyncio_publish(
        self,
        topic: str,
        payload: Any | None = None,
        qos: int = 0,
        retain: bool = False,
        properties: Properties | None = None,
    ) -> int:
        """Publish a message on a topic, and return its message id when published.

        Raises AsyncioMqttPublishError if the broker refuses a QoS 1 or 2
        message (MQTT 5 only); its reason_code is that of the PUBACK or PUBREC.
        on_publish and the async listeners get the code of the PUBACK or
        PUBCOMP, as Paho gives it: for a message refused in its PUBREC, that of
        the PUBCOMP that may follow.
        Also raises it, with reason_code None, if the message will not be
        published: a QoS 0 message that was not sent when the connection was
        lost, or a QoS 1 or 2 message that was not acknowledged when the client
        disconnected or stopped reconnecting. QoS 1 and 2 messages are sent
        again after a reconnect, and a QoS 1 or 2 message published while the
        client is not connected is sent when it connects: the call waits for
        that, or until the client disconnects, also when the context exits.
        Also raises it at once after the client disconnected or stopped
        reconnecting, until it connects again, and for a QoS 0 message when the
        client is not connected. As Paho's publish(), raises ValueError if the
        message queue is full, and RuntimeError if Paho did not accept the
        message for another reason.
        """
        self._check_callback_not_hidden("on_publish")
        if self._stopped_reason is not None:
            raise AsyncioMqttPublishError(
                f"The message was not published: {self._stopped_reason}"
            )

        info = super().publish(topic, payload, qos, retain, properties)
        mid: int = info.mid
        call_info: paho.MQTTMessageInfo | None = info
        if info.rc == paho.MQTT_ERR_NO_CONN:
            if qos == 0:
                raise AsyncioMqttPublishError(
                    f"Message {mid} was not published: the client is not connected"
                )
            # Paho keeps the message and sends it when the client connects.
            # Its info raises on is_published(), also when it is published.
            call_info = None
        elif info.is_published():
            # Raises if Paho did not accept the message, e.g. when its queue is
            # full.
            return mid
        elif qos == 0:
            # Answered in _answer_written_qos0(). QoS 1 and 2 in on_publish.
            self._unwritten_qos0.pop(mid, None)  # Last, if the mid is reused.
            self._unwritten_qos0[mid] = info
        call = _PendingCall(
            self._event_loop.create_future(),
            lambda reason: AsyncioMqttPublishError(
                f"Message {mid} was not confirmed as published: {reason}"
            ),
            resendable=qos > 0,
            info=call_info,
        )

        # Paho does not keep QoS 0 messages, and may give one the mid of a QoS
        # 1 or 2 message in flight: they wait under different keys.
        key = ("publish", mid) if qos > 0 else ("publish qos 0", mid)
        result: int = await self._wait_for_answer(key, call)
        return result

    async def _wait_for_answer(self, key: tuple[str, int], call: _PendingCall) -> Any:
        """Register call, and wait for its answer or for the reason it will not come."""
        earlier = self._pending_calls.get(key)
        if earlier is not None and not earlier.future.done():
            # Paho reused the mid while the earlier call waits: more than
            # 65535 QoS 0 messages wait to be written.
            earlier.future.set_exception(earlier.error("its message id was reused"))
        self._pending_calls[key] = call
        try:
            return await call.future
        finally:
            # Paho reuses message ids, so only remove our own entry.
            if self._pending_calls.get(key) is call:
                del self._pending_calls[key]

    def _answer(self, key: tuple[str, int], result: Any) -> None:
        """Answer the call waiting under key, with a result or an exception."""
        call = self._pending_calls.get(key)
        if call is None or call.future.done():
            return
        if isinstance(result, BaseException):
            call.future.set_exception(result)
        else:
            call.future.set_result(result)

    def _refuse_publish(self, mid: int, reason_code: ReasonCode) -> None:
        """Fail the asyncio_publish call of a message the broker refused."""
        error = AsyncioMqttPublishError(
            f"Message {mid} was refused: {reason_code}", reason_code
        )
        self._answer(("publish", mid), error)

    def _fail_pending(
        self, reason: str, keep_resendable: bool = False, kind: str | None = None
    ) -> None:
        """Fail the asyncio_* calls that wait for an answer that will not come.

        keep_resendable is true when the client will reconnect: Paho then sends
        QoS 1 and 2 messages again and connects again, but does not send QoS 0
        messages, SUBSCRIBE or UNSUBSCRIBE again. kind limits it to one kind.
        """
        for key, call in list(self._pending_calls.items()):
            if call.future.done() or (keep_resendable and call.resendable):
                continue
            if kind is not None and key[0] != kind:
                continue
            if call.info is not None and call.info.is_published():
                # Written, but not answered yet: answer it now.
                call.future.set_result(call.info.mid)
                continue
            call.future.set_exception(call.error(reason))

    def _start_delivering(self) -> None:
        """Called when the client connects, also after a disconnect."""
        if self._stopped_reason is not None:
            # Calls that waited when the client stopped fail, also if Paho sends
            # their messages again on the new connection.
            self._fail_pending(self._stopped_reason)
            self._stopped_reason = None

    async def asyncio_subscribe(
        self,
        topic: str
        | tuple[str, int]
        | tuple[str, SubscribeOptions]
        | list[tuple[str, int]]
        | list[tuple[str, SubscribeOptions]],
        qos: int = 0,
        options: SubscribeOptions | None = None,
        properties: Properties | None = None,
    ) -> list[ReasonCode]:
        """Subscribe the client to one or more topics, and wait for the SUBACK.

        Returns the reason codes of the SUBACK, one for each topic, in order.
        Raises AsyncioMqttSubscribeError if the broker refuses a topic; its
        reason_codes are those of the SUBACK, and the topics it granted are
        subscribed. Also raises it, with reason_codes None, at once if the
        client is not connected, and if the SUBACK will not arrive: when the
        connection was lost, the client disconnected or it stopped
        reconnecting. Raises ValueError for an empty list of topics.
        """
        self._check_callback_not_hidden("on_subscribe")
        _check_topics_not_empty(topic)
        _, mid = super().subscribe(topic, qos, options, properties)
        return await self._wait_for_ack(mid, AsyncioMqttSubscribeError, "SUBSCRIBE")

    async def asyncio_unsubscribe(
        self,
        topic: str | list[str],
        properties: Properties | None = None,
    ) -> list[ReasonCode]:
        """Unsubscribe the client from one or more topics, and wait for the UNSUBACK.

        Returns the reason codes of the UNSUBACK, one for each topic, in order;
        in MQTT 3.1.1, where an UNSUBACK has none, an empty list. Raises
        AsyncioMqttUnsubscribeError if the broker refuses a topic; its
        reason_codes are those of the UNSUBACK. Also raises it, with
        reason_codes None, at once if the client is not connected, and if the
        UNSUBACK will not arrive: when the connection was lost, the client
        disconnected or it stopped reconnecting. Raises ValueError for an empty
        list of topics.
        """
        self._check_callback_not_hidden("on_unsubscribe")
        _check_topics_not_empty(topic)
        _, mid = super().unsubscribe(topic, properties)
        return await self._wait_for_ack(mid, AsyncioMqttUnsubscribeError, "UNSUBSCRIBE")

    async def _wait_for_ack(
        self,
        mid: int | None,
        error: type[_AckError],
        request: str,
    ) -> list[ReasonCode]:
        """Wait for the ack of a request, and return its reason codes.

        mid is None when Paho did not send the request: the client is not
        connected. Raise error then, and if the ack refuses a topic or will not
        arrive: Paho does not send SUBSCRIBE or UNSUBSCRIBE again after a
        reconnect, so the ack will not arrive once the connection is lost.
        """
        if mid is None:
            raise error(f"{request} was not sent: the client is not connected")
        call = _PendingCall(
            self._event_loop.create_future(),
            lambda reason: error(f"{request} {mid} was not acknowledged: {reason}"),
            resendable=False,
        )
        reason_codes: list[ReasonCode] = await self._wait_for_answer(("ack", mid), call)
        if any(code.is_failure for code in reason_codes):
            codes = ", ".join(str(code) for code in reason_codes)
            raise error(f"{request} {mid} was refused: {codes}", reason_codes)
        return reason_codes

    def drop_out_messages(self) -> list[paho.MQTTMessage]:
        """Drop the QoS 1 and 2 messages not yet acknowledged. See Paho Client.

        Their asyncio_publish calls raise AsyncioMqttPublishError: Paho
        forgets the messages and ignores their acks.
        """
        messages = super().drop_out_messages()
        for message in messages:
            call = self._pending_calls.get(("publish", message.mid))
            if call is not None and not call.future.done():
                call.future.set_exception(call.error("the client dropped it"))
        return messages

    def _handle_pubrec(self) -> MQTTErrorCode:
        # Paho ignores the reason code of a PUBREC. A failure ends the exchange
        # in MQTT 5, but Paho sends PUBREL and waits for a PUBCOMP, which the
        # broker may not send, or send with a code of success. The call is
        # answered here instead.
        pubrec = _packet.decode_pubrec(
            self._in_packet["command"], self._in_packet["packet"], self._protocol
        )
        # Without Paho's lock: Paho runs on the event loop's thread only.
        if pubrec.reason.is_failure and pubrec.mid in self._out_messages:
            self._refuse_publish(pubrec.mid, pubrec.reason)
        return super()._handle_pubrec()

    def user_data_set(self, userdata: Any) -> None:
        """Set the user data variable passed to callbacks. May be any data type."""
        self._userdata = userdata
        super().user_data_set(userdata)

    def loop_forever(self, *args: Any, **kwargs: Any) -> NoReturn:
        """Invalid operation."""
        raise NotImplementedError(
            "loop_forever() cannot be used with AsyncioPahoClient."
        )

    def loop_start(self, *args: Any, **kwargs: Any) -> NoReturn:
        """Invalid operation."""
        raise NotImplementedError(
            "The threaded interface of loop_start() cannot be used with "
            "AsyncioPahoClient."
        )

    def loop_stop(self, *args: Any, **kwargs: Any) -> NoReturn:
        """Invalid operation."""
        raise NotImplementedError(
            "The threaded interface of loop_stop() cannot be used with "
            "AsyncioPahoClient."
        )

    # The client registers its socket with the event loop when Paho opens and
    # closes it, in reconnect() and _sock_close() below, not in on_socket_open
    # and on_socket_close: Paho calls those while it holds a lock that is not
    # reentrant, so reconnect() called from a Paho callback would deadlock.

    def reconnect(self) -> MQTTErrorCode:
        """Reconnect the client after a disconnect. See Paho Client."""
        self._reconnect_attempted = True

        # This is the connect that connect_async() asked the task for.
        self._is_connect_async = False
        self._start_delivering()
        failed = True
        try:
            result = super().reconnect()
            failed = False
        finally:
            # Also when Paho raised after it opened the socket, e.g. in the
            # user's on_socket_open: _sock_close() then removes the reader.
            sock = self._socket()
            if sock is not None:
                self._on_socket_opened(sock)
            elif failed and (
                self._loop_misc_task is None or self._loop_misc_task.done()
            ):
                # Called on a stopped client, and nothing tries again: as
                # after a failed connect(), calls fail instead of waiting.
                self._stopped_reason = "the connection failed"
                self._fail_pending(self._stopped_reason)
        return result

    def _socket(self) -> Any:
        # Paho's socket(): a socket, an SSL socket or Paho's _WebsocketWrapper,
        # which the client uses alike.
        return self.socket()

    def _sock_send(self, buf: bytes | bytearray) -> int:
        # When the socket takes only part of a websocket frame, Paho's
        # _WebsocketWrapper keeps the rest and returns 0. Paho then drops the
        # packet from its queue, and counts the next packet as written when
        # the rest of the frame is. For BlockingIOError, Paho keeps the packet,
        # and sends the same data again, which writes the rest of the frame.
        sent: int = super()._sock_send(buf)
        if sent == 0 and len(buf) > 0:
            self._call_socket_register_write()
            raise BlockingIOError
        return sent

    def _sock_close(self) -> None:
        # Paho closes the socket here, and only here, after it calls
        # on_socket_unregister_write and on_socket_close.
        sock = self._socket()
        if sock is not None:
            self._on_socket_closing(sock)
        super()._sock_close()

    def _on_socket_opened(self, sock: socket.socket | Any) -> None:
        self._socket_opened_at = self._event_loop.time()
        with self._reconnect_delay_mutex:
            delay = self._reconnect_delay
            self._delay_before_socket = (
                self._reconnect_min_delay if delay is None else delay
            )
        try:
            self._event_loop.add_reader(sock, self._on_socket_readable)
        except NotImplementedError as ex:
            raise NotImplementedError(_EVENT_LOOP_NOT_SUPPORTED) from ex

        # A small send buffer keeps little data waiting in the socket. Paho
        # closes the socket as soon as it has written DISCONNECT, and the data
        # still waiting is lost if the socket is reset, as it is when data the
        # client has not read waits. When transport="websockets", sock is
        # Paho's _WebsocketWrapper, which has no setsockopt(): set the buffer
        # of the socket under it.
        base_sock = (
            sock if isinstance(sock, socket.socket) else getattr(sock, "_socket", None)
        )
        if isinstance(base_sock, socket.socket):
            base_sock.setsockopt(
                socket.SOL_SOCKET, socket.SO_SNDBUF, self._SEND_BUFFER_SIZE
            )
        self._ensure_loop_misc_started()

    def _on_socket_readable(self) -> None:
        sock = self._socket()
        self._run_network_call(self.loop_read)

        # With TLS, the SSL object may have read more packets from the socket
        # than loop_read() handled, and the socket is then not readable again.
        # Paho's own loop() checks pending() for the same reason. Read them in
        # a later step, so that a stream of messages does not hold the loop.
        pending = getattr(sock, "pending", None)
        if (
            pending is not None
            and sock is self._socket()
            and not self._read_scheduled
            and pending() > 0
        ):
            self._read_scheduled = True
            self._event_loop.call_soon(self._read_pending)

    def _read_pending(self) -> None:
        self._read_scheduled = False
        if self._socket() is not None:
            self._on_socket_readable()

    def _on_socket_writable(self) -> None:
        self._writing = True
        try:
            self._run_network_call(self.loop_write)
        finally:
            self._writing = False
        self._answer_written_qos0()

    def _answer_written_qos0(self) -> None:
        # Paho marks a QoS 0 message as published when it has written it, and
        # writes them in the order they were published: stop at the first one
        # that waits and is not written.
        done = []
        for mid, info in self._unwritten_qos0.items():
            waiting = ("publish qos 0", mid) in self._pending_calls
            if waiting and not info.is_published():
                break
            done.append(mid)
        for mid in done:
            del self._unwritten_qos0[mid]
            self._answer(("publish qos 0", mid), mid)

    def _run_network_call(self, call: Callable[[], Any]) -> None:
        reported = self._disconnects_reported
        try:
            call()
        except Exception:
            # Raised by a callback that Paho called. Paho does not forget the
            # packet it handled, and would handle it again on each read. Close
            # the socket, so that the client connects again and Paho starts
            # afresh. The event loop reports the exception. Unlike a connection
            # that Paho finds lost, on_disconnect is not called, except when
            # the client disconnects: it then ends without a reconnect.
            if self._socket() is not None:
                self._keep_reconnect_delay_after_short_connection()
                self._sock_close()
                if self._is_disconnecting and self._disconnects_reported == reported:
                    try:
                        # As Paho reports a connection lost while disconnecting.
                        self._do_on_disconnect(
                            packet_from_broker=False, v1_rc=paho.MQTT_ERR_SUCCESS
                        )
                    except Exception as ex:  # noqa: BLE001 - the first one is raised
                        self._log(
                            paho.MQTT_LOG_ERR,
                            "Caught exception in on_disconnect: %r",
                            ex,
                        )
            raise

    def reconnect_delay_set(self, min_delay: int = 1, max_delay: int = 120) -> None:
        """Set the delays before reconnects. See Paho Client.

        As Paho, the next reconnect waits min_delay.
        """
        super().reconnect_delay_set(min_delay, max_delay)
        self._reset_reconnect_delay()

    def _reset_reconnect_delay(self) -> None:
        with self._reconnect_delay_mutex:
            self._reconnect_delay = None
            self._last_reconnect_delay = None
            self._after_callback_error = False

    def _keep_reconnect_delay_after_short_connection(self) -> None:
        # Paho starts the reconnect delay afresh when the broker accepts a
        # connection. A callback that raises on each connection would then
        # make the client reconnect at the shortest delay for ever. Let the
        # delay grow instead when the connection lasted less than the delay
        # before it, so that the client was down for longer than it was up,
        # and the reconnect before it also followed a callback error: not a
        # delay that grew while the broker could not be reached. These are
        # Paho's private fields, see _async_reconnect_wait.
        with self._reconnect_delay_mutex:
            lasted = self._event_loop.time() - self._socket_opened_at
            if lasted < self._delay_before_socket:
                self._after_callback_error = True
                if self._last_reconnect_delay is not None:
                    self._reconnect_delay = self._last_reconnect_delay

    def _on_socket_closing(self, sock: socket.socket | Any) -> None:
        # A loop without add_reader() has nothing registered to remove, and
        # usually no remove_reader() either.
        with contextlib.suppress(NotImplementedError):
            self._event_loop.remove_reader(sock)
        if self._stopped_reason is not None:
            self._fail_pending(self._stopped_reason)
        else:
            # Paho drops QoS 0 messages that were not sent, and sends QoS 1 and
            # 2 messages again after a reconnect.
            self._fail_pending(
                "the connection was lost", keep_resendable=self._reconnect_on_failure
            )

        # The calls for QoS 0 messages have failed or been answered.
        self._unwritten_qos0.clear()

    def _on_socket_register_write_asyncio(
        self, client: paho.Client, userdata: Any, sock: socket.socket
    ) -> None:
        try:
            self._event_loop.add_writer(sock, self._on_socket_writable)
        except NotImplementedError as ex:
            raise NotImplementedError(_EVENT_LOOP_NOT_SUPPORTED) from ex
        self._call_user_callback("on_socket_register_write", (client, userdata, sock))

    def _on_socket_unregister_write_asyncio(
        self, client: paho.Client, userdata: Any, sock: socket.socket
    ) -> None:
        with contextlib.suppress(NotImplementedError):  # See remove_reader above.
            self._event_loop.remove_writer(sock)

        # Paho has written all it had, also when the user called loop_write().
        self._answer_written_qos0()
        self._call_user_callback("on_socket_unregister_write", (client, userdata, sock))

    def _call_user_callback(self, name: str, args: tuple[Any, ...]) -> None:
        # The property returns the client's callback, so a user callback that
        # calls the one it replaced calls the client's: that call does the
        # client's work again, which is harmless, but does not call the user's
        # callback again without end.
        callback = self._user_callbacks.get(name)
        if callback is None or name in self._in_user_callback:
            return
        self._in_user_callback.add(name)
        try:
            callback(*args)
        finally:
            self._in_user_callback.discard(name)

    async def _close_socket_after_timeout(self, sock: Any) -> Exception | None:
        """Close sock if it is still open after _DISCONNECT_TIMEOUT seconds.

        Return an exception that on_disconnect raised when called here, for
        exit to raise.
        """
        # The event loop writes the queued packets, and Paho closes the socket
        # when DISCONNECT is written. Close it if that takes too long, e.g. when
        # the broker stops reading, so that the socket does not leak and calls
        # waiting for the broker fail.
        deadline = self._event_loop.time() + self._DISCONNECT_TIMEOUT

        while self._socket() is sock:
            if self._event_loop.time() >= deadline:
                self._log(
                    paho.MQTT_LOG_WARNING,
                    "Timeout sending DISCONNECT after %s seconds, closing the socket",
                    self._DISCONNECT_TIMEOUT,
                )
                error: Exception | None = None
                try:
                    self._sock_close()
                except Exception as ex:  # noqa: BLE001 - raised by exit
                    self._log(
                        paho.MQTT_LOG_ERR, "Caught exception closing socket: %r", ex
                    )
                    error = ex
                try:
                    # Paho reports a connection lost while disconnecting with 0.
                    self._do_on_disconnect(
                        packet_from_broker=False, v1_rc=paho.MQTT_ERR_SUCCESS
                    )
                except Exception as ex:  # noqa: BLE001 - raised by exit
                    self._log(
                        paho.MQTT_LOG_ERR, "Caught exception in on_disconnect: %r", ex
                    )
                    error = error or ex
                return error
            await asyncio.sleep(0.01)
        return None

    def _on_disconnect_task_done(self, task: asyncio.Task[Exception | None]) -> None:
        if task is self._disconnect_task:
            self._disconnect_task = None
            self._disconnect_sock = None

    def _check_event_loop_supported(self) -> None:
        """Fail early on the Windows ProactorEventLoop."""
        if sys.platform == "win32" and isinstance(
            self._event_loop, asyncio.ProactorEventLoop
        ):
            raise NotImplementedError(_EVENT_LOOP_NOT_SUPPORTED)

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
        # stopped the task (it fails the calls itself and clears the task), or
        # if a newer task replaced it for a new connection.
        if task is self._loop_misc_task:
            self._stopped_reason = "the client stopped reconnecting"
            self._fail_pending(self._stopped_reason)

    async def _loop_misc(self) -> None:
        try:
            self._is_disconnecting = False
            if self._is_connect_async:
                try:
                    self.reconnect()
                except Exception as ex:
                    for key, call in list(self._pending_calls.items()):
                        if key[0] == "connect" and not call.future.done():
                            call.future.set_exception(ex)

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

            while True:
                return_code = paho.MQTT_ERR_SUCCESS
                while return_code == paho.MQTT_ERR_SUCCESS:
                    return_code = self.loop_misc()
                    await asyncio.sleep(1)

                if self._socket() is not None and not self._is_disconnecting:
                    continue  # The user reconnected while the task waited.

                if self._is_disconnecting or not self._reconnect_on_failure:
                    self._log(paho.MQTT_LOG_DEBUG, "Disconnecting. Exit misc loop.")
                    return

                await self._async_reconnect_wait()

                if self._is_disconnecting:
                    self._log(paho.MQTT_LOG_DEBUG, "Disconnecting. Exit misc loop.")
                    return

                if self._socket() is None:
                    self._reconnect()
        except asyncio.CancelledError:
            self._log(paho.MQTT_LOG_DEBUG, "Loop misc cancelled.")
            return

    def _reconnect(self) -> None:
        try:
            self.reconnect()
        except OSError:  # Also WebsocketConnectionError, a ConnectionError.
            on_connect_fail = super().on_connect_fail
            if on_connect_fail:
                on_connect_fail(self, self._userdata)
            self._log(paho.MQTT_LOG_DEBUG, "Connection failed, retrying")

    async def _async_reconnect_wait(self) -> None:
        # See reconnect_delay_set for details. These are Paho's private fields.
        now = time.monotonic()
        with self._reconnect_delay_mutex:
            min_delay: int = self._reconnect_min_delay
            max_delay: int = self._reconnect_max_delay
            if self._reconnect_delay is None:
                self._reconnect_delay = min_delay
            else:
                self._reconnect_delay = min(self._reconnect_delay * 2, max_delay)
            self._last_reconnect_delay = (
                self._reconnect_delay if self._after_callback_error else None
            )
            self._after_callback_error = False

            target_time = now + self._reconnect_delay

        remaining = target_time - now
        await asyncio.sleep(remaining)

    def _log(self, level: Any, fmt: object, *args: object) -> None:
        easy_log = getattr(super(), "_easy_log", None)
        if easy_log is not None:
            easy_log(level, fmt, *args)


async def _await(awaitable: Awaitable[Any]) -> Any:
    return await awaitable


class _EventType(Enum):
    ON_CONNECT = auto()
    ON_CONNECT_FAILED = auto()
    ON_MESSAGE = auto()
    ON_SUBSCRIBE = auto()
    ON_UNSUBSCRIBE = auto()
    ON_PUBLISH = auto()


class _Registration:
    """One registration of an async listener. Compared by identity."""

    __slots__ = ("callback",)

    def __init__(self, callback: Callable[..., Awaitable[None]]) -> None:
        self.callback = callback


class _Listeners:
    def __init__(
        self,
        client: AsyncioPahoClient,
        loop: asyncio.AbstractEventLoop,
        log: Callable[..., None],
    ) -> None:
        self._client = client
        self._event_loop = loop
        self._async_listeners: dict[_EventType, list[_Registration]] = {}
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

    def _get_async_listeners(self, event_type: _EventType) -> list[_Registration]:
        return self._async_listeners.setdefault(event_type, [])

    def _add_async_listener(
        self,
        event_type: _EventType,
        callback: Callable[..., Awaitable[None]],
        is_high_pri: bool = False,
    ) -> Callable[[], None]:
        listeners = self._get_async_listeners(event_type)

        # Its own entry, also when the same callback is added twice, so that
        # the handle removes this registration only, and only once.
        registration = _Registration(callback)
        if is_high_pri:
            listeners.insert(0, registration)
        else:
            listeners.append(registration)

        def unsubscribe() -> None:
            with contextlib.suppress(ValueError):  # Removed before.
                listeners.remove(registration)

        return unsubscribe

    def _start_listener(
        self, callback: Callable[..., Any], args: tuple[Any, ...], name: str
    ) -> None:
        # Called in Paho's callback. A listener that raises when called, or
        # does not return an awaitable, is logged as a listener task that
        # raises is: raised here, it would close the connection, and the
        # listeners after it would not be called.
        try:
            awaitable = callback(*args)
            if not inspect.isawaitable(awaitable):
                raise TypeError(
                    f"An async listener must return an awaitable, but {callback!r} "
                    f"returned {awaitable!r}"
                )
        except Exception as ex:  # noqa: BLE001 - a failing listener must not stop others
            self._log(
                paho.MQTT_LOG_WARNING, "Exception raised by %s callback: %r", name, ex
            )
            return
        if not asyncio.iscoroutine(awaitable):
            awaitable = _await(awaitable)  # create_task() takes coroutines only.
        self._start_task(awaitable, name)

    def _async_forwarder(self, event_type: _EventType, *args: Any) -> None:
        async_listeners = self._get_async_listeners(event_type)
        for registration in async_listeners:
            self._start_listener(registration.callback, args, event_type.name)

    def add_on_connect(
        self,
        callback: Callable[
            [paho.Client, Any, paho.ConnectFlags, ReasonCode, Properties | None],
            Awaitable[None],
        ],
        is_high_pri: bool = False,
    ) -> Callable[[], None]:
        """Add on_connect async listener."""
        _set_with_paho_setter(self._client, "on_connect", self._on_connect_forwarder)
        return self._add_async_listener(_EventType.ON_CONNECT, callback, is_high_pri)

    def _set_on_connect_forwarder(self) -> None:
        _set_with_paho_setter(self._client, "on_connect", self._on_connect_forwarder)

    def _on_connect_forwarder(self, *args: Any) -> None:
        # The reason code of the CONNACK.
        self._client._on_connack(args[3])
        self._async_forwarder(_EventType.ON_CONNECT, *args)

    def add_on_connect_fail(
        self,
        callback: Callable[[paho.Client, Any], Awaitable[None]],
        is_high_pri: bool = False,
    ) -> Callable[[], None]:
        """Add on_connect_fail async listener."""
        _set_with_paho_setter(
            self._client, "on_connect_fail", self._on_connect_fail_forwarder
        )
        return self._add_async_listener(
            _EventType.ON_CONNECT_FAILED, callback, is_high_pri
        )

    def _on_connect_fail_forwarder(self, *args: Any) -> None:
        self._async_forwarder(_EventType.ON_CONNECT_FAILED, *args)

    def add_on_message(
        self,
        callback: Callable[[paho.Client, Any, paho.MQTTMessage], Awaitable[None]],
    ) -> Callable[[], None]:
        """Add on_message async listener."""

        def forwarder(*args: Any) -> None:
            self._async_forwarder(_EventType.ON_MESSAGE, *args)

        _set_with_paho_setter(self._client, "on_message", forwarder)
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
            self._start_listener(callback, args, "message_callback")

        self._client.message_callback_add(sub, forwarder)

    def add_on_subscribe(
        self,
        callback: Callable[
            [paho.Client, Any, int, list[ReasonCode], Properties], Awaitable[None]
        ],
        is_high_pri: bool = False,
    ) -> Callable[[], None]:
        """Add on_subscribe async listener."""
        return self._add_async_listener(_EventType.ON_SUBSCRIBE, callback, is_high_pri)

    def add_on_unsubscribe(
        self,
        callback: Callable[
            [paho.Client, Any, int, list[ReasonCode], Properties], Awaitable[None]
        ],
        is_high_pri: bool = False,
    ) -> Callable[[], None]:
        """Add on_unsubscribe async listener."""
        return self._add_async_listener(
            _EventType.ON_UNSUBSCRIBE, callback, is_high_pri
        )

    def add_on_publish(
        self,
        callback: Callable[
            [paho.Client, Any, int, ReasonCode, Properties], Awaitable[None]
        ],
        is_high_pri: bool = False,
    ) -> Callable[[], None]:
        """Add on_publish async listener."""
        return self._add_async_listener(_EventType.ON_PUBLISH, callback, is_high_pri)
