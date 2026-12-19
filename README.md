[![GitHub Release](https://img.shields.io/github/release/toreamun/asyncio-paho)](https://github.com/toreamun/asyncio-paho/releases)
[![CodeQL](https://github.com/toreamun/asyncio-paho/workflows/CodeQL/badge.svg)](https://github.com/toreamun/asyncio-paho/actions?query=workflow%3ACodeQL&)
[![License](https://img.shields.io/github/license/toreamun/asyncio-paho)](LICENSE)
![Project Maintenance](https://img.shields.io/badge/maintainer-Tore%20Amundsen%20%40toreamun-blue.svg)
[![buy me a coffee](https://img.shields.io/badge/If%20you%20like%20it-Buy%20me%20a%20coffee-orange.svg)](https://www.buymeacoffee.com/toreamun)

# Asynchronous I/O (asyncio) Paho MQTT client

A [Paho MQTT](https://github.com/eclipse-paho/paho.mqtt.python) client supporting [asyncio](https://docs.python.org/3/library/asyncio.html) loop without additional setup. Forget about configuring the [Paho network-loop](https://github.com/eclipse-paho/paho.mqtt.python/tree/v2.2.0#network-loop). The client can almost be used as a drop-in replacement for Paho Client. The asyncio loop is automatically configured when you connect.

### Features

- Drop-in replacement of Paho Client (inherits from Paho Client)
- Paho MQTT 2 with its callback API version 2.
- Automatic configuration of asyncio loop.
- Reconnect on connection loss.
- Type hinted.
- Async callbacks.
- Non blocking connect (`await client.asyncio_connect()`).
- Subscribe, unsubscribe and publish calls that wait for the broker's answer, and raise when it refuses.
- Python Asynchronous Context Manager handles cleanup.
- No threading, only asyncio.

## Installation

```
pip install asyncio-paho
```

## Usage

You should use Paho [`connect_async()`](https://eclipse.dev/paho/files/paho.mqtt.python/html/client.html#paho.mqtt.client.Client.connect_async) or extension [`asyncio_connect()`](#asyncio_connect) when connecting to avoid blocking. It is often useful to set up subscriptions in the on_connect callback, so that they are also set up again when the client reconnects after losing the connection.

The client uses Paho's callback API version 2 (`CallbackAPIVersion.VERSION2`), which is also its default: callbacks and async listeners get Paho's version 2 arguments, such as a `reason_code` and `properties`, also with MQTT 3.1.1. As in Paho, the first argument of `AsyncioPahoClient()` is the callback API version, so give the others by name, for example `AsyncioPahoClient(client_id="myclient")`. Upgrading from asyncio-paho 0.7? See [Upgrading from 0.7](#upgrading-from-07).

### Drop-in replacement

Remove all your calls to Paho looping, like loop_forever().

```python
client = AsyncioPahoClient()
client.connect_async("mqtt.eclipseprojects.io")

# remove your current looping (loop_forever() etc)
# do mqtt stuff

client.disconnect()
```

As in Paho, calling `reconnect()` from a Paho callback such as `on_disconnect` works, except when `on_socket_open` or `on_socket_close` is set: Paho then deadlocks, which with this client stops the whole event loop.

Like asyncio itself, the client is not thread-safe: use it from the event loop's thread. `disconnect()` raises `RuntimeError` when called from another thread while the event loop runs; use `loop.call_soon_threadsafe(client.disconnect)` there.

### Asynchronous Context Manager

The client is an Asynchronous Context Manager and can be used with the Python with statement to automatically disconnect and clean up.

```python
async with AsyncioPahoClient() as client:
    client.connect_async("mqtt.eclipseprojects.io")

    # do mqtt stuff - client.disconnect() is called when exiting context.
```

When exiting the context, the client disconnects and waits until queued packets and the DISCONNECT are sent and the connection is closed. `disconnect()` closes the connection itself if this takes more than 5 seconds, for example when the broker has stopped reading. Exit also waits for async listeners still handling events received before the disconnect. Exit waits as long as they run: a listener that never returns makes exit wait for ever. QoS 1 and 2 messages beyond Paho's limit of messages in flight (`max_inflight_messages_set()`, 20 by default) are not sent before the disconnect; `asyncio_publish()` raises `AsyncioMqttPublishError` for them. Exit the context, or call `disconnect()`, before the event loop is closed: after that, `disconnect()` raises `RuntimeError` and the socket is left open. A client that is neither exited nor disconnected stays connected, and keeps reconnecting, until the event loop stops: its network task keeps it alive. Its socket is then closed without a DISCONNECT, so the broker sends the will message, if one was set with `will_set()`.

### Windows

The client needs an event loop that supports `add_reader()` and `add_writer()`. The default event loop on Windows, `ProactorEventLoop`, does not, and the client raises `NotImplementedError` when it is used. Use `SelectorEventLoop` instead. On Python 3.12 and later:

```python
asyncio.run(main(), loop_factory=asyncio.SelectorEventLoop)
```

On older Python versions, set the event loop policy before calling `asyncio.run()`:

```python
asyncio.set_event_loop_policy(asyncio.WindowsSelectorEventLoopPolicy())
asyncio.run(main())
```

## Extensions

The client has some additional async features (functions prefixed with `asyncio_`).

### asyncio_connect

The classic Paho [`connect()`](https://eclipse.dev/paho/files/paho.mqtt.python/html/client.html#paho.mqtt.client.Client.connect) is blocking. Paho [`connect_async()`](https://eclipse.dev/paho/files/paho.mqtt.python/html/client.html#paho.mqtt.client.Client.connect_async) is not blocking, but returns before the connect is complete. Use `asyncio_connect()` to wait for connect to complete without blocking. It returns the reason code of the broker's CONNACK, a Paho `ReasonCode` such as `Success`. It raises an exception when the connect fails: `AsyncioMqttConnectError` when the broker refuses the connection, or its subclass `AsyncioMqttAuthError` for the reason codes `Bad user name or password` and `Not authorized`, with the code of the CONNACK in their `reason_code`. It also raises `AsyncioMqttConnectError`, with `reason_code` set to `None`, when the connection is not established because the client disconnects, or the connection is lost and the client does not reconnect. As with Paho, an `OSError` such as `ConnectionRefusedError` is raised when the connection cannot be opened, and Paho's `WebsocketConnectionError` when the websocket handshake fails. Note that Paho resolves the host name, opens the TCP connection, and does the TLS and websocket handshakes, with blocking calls: the event loop waits while they run. Paho gives each of their socket operations a timeout of [`connect_timeout`](https://eclipse.dev/paho/files/paho.mqtt.python/html/client.html#paho.mqtt.client.Client.connect_timeout), 5 seconds by default, so that opening the connection can take that long for each address of the host, and a handshake that long for each read; how long resolving the name can take is up to the system. Please note that `asyncio_connect()` cannot be used together with `on_connect` /`on_connect_fail` (use `asyncio_listeners.add_on_connect()` and `asyncio_listeners.add_on_connect_fail()` instead of `on_connect` and `on_connect_fail`). Setting them while `asyncio_connect()` waits makes it wait until the client disconnects. With `ignore_connect_error=True`, the reason code of a refused connection is returned instead of raised, and the client keeps trying to connect, as Paho does, until `disconnect()` is called. Cancelling `asyncio_connect()`, for example with `asyncio.wait_for()`, does not stop the connect: call `disconnect()` to stop it.

```python
async with AsyncioPahoClient() as client:
    await client.asyncio_connect("mqtt.eclipseprojects.io")
```

### asyncio_subscribe

The classic Paho [`subscribe()`](https://eclipse.dev/paho/files/paho.mqtt.python/html/client.html#paho.mqtt.client.Client.subscribe) returns before the subscription is acknowledged by the broker, and [`on_subscribe`](https://eclipse.dev/paho/files/paho.mqtt.python/html/client.html#paho.mqtt.client.Client.on_subscribe) / `asyncio_listeners.add_on_subscribe()` has to be used to capture the acknowledgement if needed. The async extension `asyncio_subscribe()` can be used to subscribe and wait for the acknowledgement without blocking. It returns the reason codes of the broker's SUBACK, one for each topic, in order, such as `Granted QoS 1`. It is often useful to subscribe when connecting: `on_connect` is called on every connect, also after a reconnect, and subscribing there renews the subscriptions, which the broker forgets when the session is clean, as it is by default.

```python
async def on_connect_async(client, userdata, flags, reason_code, properties):
    await client.asyncio_subscribe("mytopic")


async def on_message_async(client, userdata, msg):
    print(f"Received from {msg.topic}: {str(msg.payload)}")


async with AsyncioPahoClient() as client:
    client.asyncio_listeners.add_on_connect(on_connect_async)
    client.asyncio_listeners.add_on_message(on_message_async)
    await client.asyncio_connect("mqtt.eclipseprojects.io")
```

### asyncio_unsubscribe

Like `asyncio_subscribe()`, `asyncio_unsubscribe()` unsubscribes from one topic or a list of topics and waits for the broker to acknowledge it. It returns the reason codes of the UNSUBACK, one for each topic; with MQTT 3.1.1, whose UNSUBACK has none, an empty list.

```python
await client.asyncio_unsubscribe("mytopic")
```

`asyncio_subscribe()` raises `AsyncioMqttSubscribeError` and `asyncio_unsubscribe()` raises `AsyncioMqttUnsubscribeError`, both subclasses of `RuntimeError`:

- when the broker refuses a topic, with a reason code of 128 or more, such as `Unspecified error` (MQTT 3.1.1) or `Not authorized` (MQTT 5). Only MQTT 5 can refuse an unsubscribe: an MQTT 3.1.1 UNSUBACK has no reason codes. Their `reason_codes` are all the codes of the ack, one for each topic: the topics the broker granted are subscribed. Note that some brokers, such as Mosquitto 2.1, grant a subscription that their access control denies, and then send no messages for it.
- with `reason_codes` set to `None`, at once when the client is not connected, and when the ack will not arrive: Paho does not send a subscribe or unsubscribe request again after a reconnect, so they raise when the connection is lost before the broker acknowledges the request, and when the client disconnects or stops reconnecting while waiting.

`on_subscribe`, `on_unsubscribe` and the async listeners get the same reason codes.

If the broker stops answering while the connection stays open, `asyncio_subscribe()`, `asyncio_unsubscribe()` and `asyncio_publish()` wait until Paho's keepalive check closes the connection, which takes up to about two keepalive intervals, or until `disconnect()` closes it. With a keepalive of 0, they can wait until the client disconnects.

### asyncio_publish

`asyncio_publish()` publishes a message and returns its message id when the message has been sent (QoS 0) or acknowledged by the broker (QoS 1 and 2).

```python
await client.asyncio_publish("mytopic", "payload", qos=1)
```

It raises `AsyncioMqttPublishError` (a subclass of `RuntimeError`) when the broker refuses the message, which only MQTT 5 can do: a PUBACK (QoS 1) or PUBREC (QoS 2) with a reason code of 128 or more, such as `Not authorized`. Its `reason_code` is that code. A PUBCOMP with a failure code after a PUBREC that accepted the message, such as `Packet identifier not found` after a reconnect in which the broker lost the session, is not a refusal: the broker has the message, and `asyncio_publish()` returns. `on_publish` and the async listeners get the code of the PUBACK or PUBCOMP, as Paho gives it: for a message refused in its PUBREC, that of the PUBCOMP that may follow. Paho still answers a refusing PUBREC with a PUBREL, and keeps the message until the broker answers that with a PUBCOMP, as Mosquitto 2.1 does: until then, the message takes one of Paho's places for QoS 1 and 2 messages in flight (`max_inflight_messages_set()`, 20 by default).

It also raises `AsyncioMqttPublishError`, with `reason_code` set to `None`, when the message will not be published:

- a QoS 0 message published when the client is not connected, not sent when the connection was lost, or whose `on_publish` raised an exception
- a QoS 1 or 2 message that was not acknowledged when the client disconnected or stopped reconnecting, also if the client connects again later. The broker may still have received it.
- any message published after the client disconnected or stopped reconnecting, until it connects again.

QoS 1 and 2 messages are sent again after a reconnect, so `asyncio_publish()` waits through a reconnect. A QoS 1 or 2 message published when the client is not connected, before it connects or while it reconnects, is kept by Paho and sent when the client connects: `asyncio_publish()` waits for its acknowledgement then, or until the client disconnects, also when the context exits. As with Paho's `publish()`, a `ValueError` is raised if the queue of messages is full.

### Callbacks

Paho has a lot of callbacks. Async alternatives have been added for some of them. For `on_connect`, `on_connect_fail`, `on_message` and `message_callback_add` they are mutually exclusive (you have to pick sync or async for each callback type). For `on_publish`, `on_subscribe` and `on_unsubscribe` they are not: the client's own callback answers `asyncio_publish()`, `asyncio_subscribe()` and `asyncio_unsubscribe()`, then calls the callback you set, and then the async listeners. Reading `on_publish`, `on_subscribe`, `on_unsubscribe`, `on_disconnect`, `on_socket_register_write` or `on_socket_unregister_write` returns the client's own callback, which calls yours after its own work: it is never `None`, so a callback that wraps it does not reach a callback you set before, and Paho's `socket_register_write_callback()` decorators are not supported. A subclass must not define `on_publish`, `on_subscribe` or `on_unsubscribe` as methods or class attributes, as some Paho examples do: that hides the client's callback, and `asyncio_publish()`, `asyncio_subscribe()` and `asyncio_unsubscribe()` then raise `TypeError`. The same holds for `on_socket_register_write` and `on_socket_unregister_write`, without which the client does not write: connecting then raises `TypeError`. Set them in `__init__()` instead, for example `self.on_publish = self.handle_publish`. A subclass method is also called instead of the async listeners for that callback: they are then not called.

An exception raised by a callback that Paho calls while reading or writing is reported by the event loop, and the client closes the connection, as Paho would otherwise handle the same packet again on every read. It reconnects if `reconnect_on_failure` is true. Unlike a connection that Paho finds lost, `on_disconnect` is not called, except after `disconnect()`: it then gets the reason code `Success`, as when the connection is lost while disconnecting. A callback that raises on every call therefore makes the client reconnect over and over, and a QoS 1 or 2 message whose `on_publish` raises is sent again after each reconnect. Calls waiting for acks after that message fail when the client disconnects. Paho starts the reconnect delay afresh when the broker accepts a connection. When callback errors end connection after connection, each lasting less than the reconnect delay before it (the shortest delay for a connection that no wait came before), so that the client is down for longer than it is up, the client keeps the delay instead, so that each reconnect waits twice as long as the one before, up to the longest delay of `reconnect_delay_set()`. A connection that lasted longer, for example one that gets a message the callback cannot handle now and then, is followed by the shortest delay, as in Paho. `connect()`, `connect_async()`, `disconnect()` and `reconnect_delay_set()` start the delay afresh. Multiple async listeners can be added to the same event, and a function handle to unsubscribe is returned when adding. It removes that registration only, also when the same listener was added more than once. A listener is called with the same arguments as the Paho callback, with callback API version 2, and must return an awaitable, as an `async def` function does. A listener that raises when it is called, or returns something else, is logged through Paho's logging (`enable_logger()` or `on_log`), as a listener that raises while it runs is, and the other listeners are still called.

| Classic Paho                                                                                                                          | Extension alternative                    | Called when                                                                                     |
| ------------------------------------------------------------------------------------------------------------------------------------- | ---------------------------------------- | ----------------------------------------------------------------------------------------------- |
| [on_connect](https://eclipse.dev/paho/files/paho.mqtt.python/html/client.html#paho.mqtt.client.Client.on_connect)                     | asyncio_listeners.add_on_connect()       | the broker responds to our connection                                                           |
| [on_connect_fail](https://eclipse.dev/paho/files/paho.mqtt.python/html/client.html#paho.mqtt.client.Client.on_connect_fail)           | asyncio_listeners.add_on_connect_fail()  | the client failed to connect to the broker                                                      |
| [on_message](https://eclipse.dev/paho/files/paho.mqtt.python/html/client.html#paho.mqtt.client.Client.on_message)                     | asyncio_listeners.add_on_message()       | a message has been received on a topic that the client subscribes to                            |
| [message_callback_add](https://eclipse.dev/paho/files/paho.mqtt.python/html/client.html#paho.mqtt.client.Client.message_callback_add) | asyncio_listeners.message_callback_add() | a message has been received on a topic for specific subscription filters                        |
| [on_subscribe](https://eclipse.dev/paho/files/paho.mqtt.python/html/client.html#paho.mqtt.client.Client.on_subscribe)                 | asyncio_listeners.add_on_subscribe()     | the broker responds to a subscribe request                                                      |
| [on_unsubscribe](https://eclipse.dev/paho/files/paho.mqtt.python/html/client.html#paho.mqtt.client.Client.on_unsubscribe)             | asyncio_listeners.add_on_unsubscribe()   | the broker responds to an unsubscribe request                                                   |
| [on_publish](https://eclipse.dev/paho/files/paho.mqtt.python/html/client.html#paho.mqtt.client.Client.on_publish)                     | asyncio_listeners.add_on_publish()       | a message that was to be sent using the publish() call has completed transmission to the broker |

```python
async def on_connect_async(client, userdata, flags, reason_code, properties) -> None:
    client.subscribe("mytopic")


async with AsyncioPahoClient() as client:
    client.asyncio_listeners.add_on_connect(on_connect_async)
    await client.asyncio_connect("mqtt.eclipseprojects.io")
```

#### asyncio_listeners.add_on_connect()

Add async on_connect event listener. Callback signature, for MQTT 3.1.1 and 5:

```python
async def callback(client: AsyncioPahoClient, userdata: Any, flags: ConnectFlags, reason_code: ReasonCode, properties: Properties)
```

#### asyncio_listeners.add_on_message()

Add async on_message event listener. Callback signature:

```python
async def callback(client: AsyncioPahoClient, userdata: Any, msg: MQTTMessage)
```

## Upgrading from 0.7

asyncio-paho 1.0 uses Paho MQTT 2.2 or a later 2.x, and its callback API version 2, and needs Python 3.10 or later. Paho's [migration guide](https://github.com/eclipse-paho/paho.mqtt.python/blob/v2.2.0/docs/migrations.rst) describes the changes in Paho itself. The changes in asyncio-paho:

- **Callback API version 2 only.** `CallbackAPIVersion.VERSION2` is the default, and `VERSION1` raises `ValueError`. Callbacks and async listeners get Paho's version 2 arguments, also with MQTT 3.1.1: for example `on_connect(client, userdata, flags, reason_code, properties)` instead of `on_connect(client, userdata, flags, rc)`. This also holds for `on_disconnect`, `on_subscribe`, `on_unsubscribe` and `on_publish`; see Paho's migration guide.
- **Give the client's arguments by name.** The first argument of `AsyncioPahoClient()` is now `callback_api_version`, as in Paho: `AsyncioPahoClient("myclient")` raises `TypeError`, so write `AsyncioPahoClient(client_id="myclient")`. `loop` can only be given by name, and Paho's `manual_ack` is new.
- **`asyncio_connect()` returns a `ReasonCode`**, instead of an `int` or Paho's `ReasonCodes`.
- **The connect errors have a `reason_code`** instead of `result_code`: the `ReasonCode` of the CONNACK, or `None` when the connection was not established. The errors are created as `AsyncioMqttConnectError(message, reason_code)`, and `str()` of the error is its message, such as `Connection refused: Not authorized`, without the number in front. `AsyncioMqttAuthError` is raised for `Bad user name or password` and `Not authorized`, also with MQTT 3.1.1, whose return codes 4 and 5 Paho gives as these.
- **`asyncio_subscribe()` and `asyncio_unsubscribe()` return the reason codes** of the ack as a list, instead of Paho's `(result, mid)` tuple. They raise when the broker refuses a topic, and when the client is not connected, instead of returning `(MQTT_ERR_NO_CONN, None)`.
- **`asyncio_publish()` raises when the broker refuses the message** (MQTT 5). A QoS 1 or 2 message published when the client is not connected waits until the broker acknowledges it, instead of raising `RuntimeError`, and a QoS 0 message raises `AsyncioMqttPublishError` instead.
- **Compare reason codes with care.** A `ReasonCode` equals both its number and its name, and the number depends on the packet: a SUBACK's `Granted QoS 0` equals `0`, `Granted QoS 1` equals `1`, and neither equals `"Success"`, so comparing with `MQTT_ERR_SUCCESS` (0) does not tell a refusal. Use `reason_code.is_failure` to tell a refusal, or compare with the name, such as `reason_code == "Success"` for a CONNACK.
- **Removed from `asyncio_paho.client`:** `CONNECTION_ERROR_CODES`, `EVENT_LOOP_NOT_SUPPORTED`, `AUTH_ERROR_CODES`, `connect_result_code_to_exception()` and `TopicList`.
- **The TLS and websocket handshakes** can take up to Paho's `connect_timeout` (5 seconds by default), instead of the keepalive interval.

## Dependencies

- Python 3.10 or later.
- [Paho MQTT](https://github.com/eclipse-paho/paho.mqtt.python) 2.2 or a later 2.x.

The client uses the event loop's `add_reader()` and `add_writer()` methods, which the default event loop on Windows does not support: see [Windows](#windows).
