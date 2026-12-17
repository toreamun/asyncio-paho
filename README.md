[![GitHub Release](https://img.shields.io/github/release/toreamun/asyncio-paho)](https://github.com/toreamun/asyncio-paho/releases)
[![CodeQL](https://github.com/toreamun/asyncio-paho/workflows/CodeQL/badge.svg)](https://github.com/toreamun/asyncio-paho/actions?query=workflow%3ACodeQL&)
[![License](https://img.shields.io/github/license/toreamun/asyncio-paho)](LICENSE)
![Project Maintenance](https://img.shields.io/badge/maintainer-Tore%20Amundsen%20%40toreamun-blue.svg)
[![buy me a coffee](https://img.shields.io/badge/If%20you%20like%20it-Buy%20me%20a%20coffee-orange.svg)](https://www.buymeacoffee.com/toreamun)

# Asynchronous I/O (asyncio) Paho MQTT client

A [Paho MQTT](https://github.com/eclipse/paho.mqtt.python) client supporting [asyncio](https://docs.python.org/3/library/asyncio.html) loop without additional setup. Forget about configuring the [Paho network-loop](https://github.com/eclipse/paho.mqtt.python#network-loop). The client can almost be used as a drop-in replacement for Paho Client. The asyncio loop is automatically configured when you connect.

### Features

- Drop-in replacement of Paho Client (inherits from Paho Client)
- Automatic configuration of asyncio loop.
- Reconnect on connection loss.
- Type hinted.
- Async callbacks.
- Non blocking connect (`await client.asyncio_connect()`).
- Python Asynchronous Context Manager handles cleanup.
- No threading, only asyncio.

## Installation

```
pip install asyncio-paho
```

## Usage

You should use Paho [`connect_async()`](https://github.com/eclipse/paho.mqtt.python#connect_async) or extension [`asyncio_connect()`](#asyncio_connect) when connecting to avoid blocking. It is often useful to set up subscriptions in the on_connect callback, so that they are also set up again when the client reconnects after losing the connection.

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

The classic Paho [`connect()`](https://github.com/eclipse/paho.mqtt.python#connect) is blocking. Paho [`connect_async()`](https://github.com/eclipse/paho.mqtt.python#connect_async) is not blocking, but returns before the connect is complete. Use `asyncio_connect()` to wait for connect to complete without blocking. It also raises an exception when the connect fails: `AsyncioMqttConnectError` (or its subclass `AsyncioMqttAuthError`) when the broker refuses the connection, and also when the connection is not established because the client disconnects, or the connection is lost and the client does not reconnect. As with Paho, an `OSError` such as `ConnectionRefusedError` is raised when the connection cannot be opened, and Paho's `WebsocketConnectionError` when the websocket handshake fails. Note that Paho opens the TCP connection, and does the TLS and websocket handshakes, with blocking calls: the event loop waits while they run, for up to the keepalive interval with TLS or websockets. Please note that `asyncio_connect()` cannot be used together with `on_connect` /`on_connect_fail` (use `asyncio_listeners.add_on_connect()` and `asyncio_listeners.add_on_connect_fail()` instead of `on_connect` and `on_connect_fail`). Setting them while `asyncio_connect()` waits makes it wait until the client disconnects. With `ignore_connect_error=True`, a refused connection is returned instead of raised, and the client keeps trying to connect, as Paho does, until `disconnect()` is called. Cancelling `asyncio_connect()`, for example with `asyncio.wait_for()`, does not stop the connect: call `disconnect()` to stop it.

```python
async with AsyncioPahoClient() as client:
    await client.asyncio_connect("mqtt.eclipseprojects.io")
```

### asyncio_subscribe

The classic Paho [`subscribe()`](https://github.com/eclipse/paho.mqtt.python#subscribe) returns before the subscription is acknowledged by the broker, and [`on_subscribe`](https://github.com/eclipse/paho.mqtt.python#on_subscribe) / `asyncio_listeners.add_on_subscribe()` has to be used to capture the acknowledgement if needed. The async extension `asyncio_subscribe()` can be used to subscribe and wait for the acknowledgement without blocking. It is often useful to subscribe when connecting: `on_connect` is called on every connect, also after a reconnect, and subscribing there renews the subscriptions, which the broker forgets when the session is clean, as it is by default.

```python
async def on_connect_async(client, userdata, flags_dict, result):
    await client.asyncio_subscribe("mytopic")


async def on_message_async(client, userdata, msg):
    print(f"Received from {msg.topic}: {str(msg.payload)}")


async with AsyncioPahoClient() as client:
    client.asyncio_listeners.add_on_connect(on_connect_async)
    client.asyncio_listeners.add_on_message(on_message_async)
    await client.asyncio_connect("mqtt.eclipseprojects.io")
```

### asyncio_unsubscribe

Like `asyncio_subscribe()`, `asyncio_unsubscribe()` unsubscribes from one topic or a list of topics and waits for the broker to acknowledge it.

```python
await client.asyncio_unsubscribe("mytopic")
```

Paho does not send a subscribe or unsubscribe request again after a reconnect. If the connection is lost before the broker acknowledges the request, `asyncio_subscribe()` raises `AsyncioMqttSubscribeError` and `asyncio_unsubscribe()` raises `AsyncioMqttUnsubscribeError`. Both are subclasses of `RuntimeError`, and are also raised when the client disconnects or stops reconnecting while waiting. If the client is not connected when they are called, they return `(MQTT_ERR_NO_CONN, None)` without waiting, as Paho's `subscribe()` and `unsubscribe()` do. `asyncio_subscribe()` also returns when the broker refuses a subscription: the granted QoS (128 for a refusal) or the MQTT 5 reason codes are given to `on_subscribe` and the async listeners, and are not returned.

If the broker stops answering while the connection stays open, `asyncio_subscribe()`, `asyncio_unsubscribe()` and `asyncio_publish()` wait until Paho's keepalive check closes the connection, which takes up to about two keepalive intervals, or until `disconnect()` closes it. With a keepalive of 0, they can wait until the client disconnects.

### asyncio_publish

`asyncio_publish()` publishes a message and returns its message id when the message has been sent (QoS 0) or acknowledged by the broker (QoS 1 and 2).

```python
await client.asyncio_publish("mytopic", "payload", qos=1)
```

It raises `AsyncioMqttPublishError` (a subclass of `RuntimeError`) when the message will not be published:

- a QoS 0 message that was not sent when the connection was lost, or whose `on_publish` raised an exception
- a QoS 1 or 2 message that was not acknowledged when the client disconnected or stopped reconnecting, also if the client connects again later. The broker may still have received it.
- any message published after the client disconnected or stopped reconnecting, until it connects again.

QoS 1 and 2 messages are sent again after a reconnect, so `asyncio_publish()` waits through a reconnect. As with Paho's `publish()`, a `RuntimeError` is raised if the client is not connected when the message is published. Paho still keeps a QoS 1 or 2 message published then, and sends it when the client connects.

### Callbacks

Paho has a lot of callbacks. Async alternatives have been added for some of them. For `on_connect`, `on_connect_fail`, `on_message` and `message_callback_add` they are mutually exclusive (you have to pick sync or async for each callback type). For `on_publish`, `on_subscribe` and `on_unsubscribe` they are not: the client's own callback answers `asyncio_publish()`, `asyncio_subscribe()` and `asyncio_unsubscribe()`, then calls the callback you set, and then the async listeners. Reading `on_publish`, `on_subscribe`, `on_unsubscribe`, `on_disconnect`, `on_socket_register_write` or `on_socket_unregister_write` returns the client's own callback, which calls yours after its own work: it is never `None`, so a callback that wraps it does not reach a callback you set before, and Paho's `socket_register_write_callback()` decorators are not supported. A subclass must not define `on_publish`, `on_subscribe` or `on_unsubscribe` as methods or class attributes, as some Paho examples do: that hides the client's callback, and `asyncio_publish()`, `asyncio_subscribe()` and `asyncio_unsubscribe()` then raise `TypeError`. The same holds for `on_socket_register_write` and `on_socket_unregister_write`, without which the client does not write: connecting then raises `TypeError`. Set them in `__init__()` instead, for example `self.on_publish = self.handle_publish`. A subclass method is also called instead of the async listeners for that callback: they are then not called.

An exception raised by a callback that Paho calls while reading or writing is reported by the event loop, and the client closes the connection, as Paho would otherwise handle the same packet again on every read. It reconnects if `reconnect_on_failure` is true. Unlike a connection that Paho finds lost, `on_disconnect` is not called, except after `disconnect()`: it then gets 0, as when the connection is lost while disconnecting. A callback that raises on every call therefore makes the client reconnect over and over, and a QoS 1 or 2 message whose `on_publish` raises is sent again after each reconnect. Calls waiting for acks after that message fail when the client disconnects. Paho starts the reconnect delay afresh when the broker accepts a connection. When callback errors end connection after connection, each lasting less than the reconnect delay before it (the shortest delay for a connection that no wait came before), so that the client is down for longer than it is up, the client keeps the delay instead, so that each reconnect waits twice as long as the one before, up to the longest delay of `reconnect_delay_set()`. A connection that lasted longer, for example one that gets a message the callback cannot handle now and then, is followed by the shortest delay, as in Paho. `connect()`, `connect_async()`, `disconnect()` and `reconnect_delay_set()` start the delay afresh. Multiple async listeners can be added to the same event, and a function handle to unsubscribe is returned when adding. It removes that registration only, also when the same listener was added more than once. A listener is called with the same arguments as the Paho callback, and must return an awaitable, as an `async def` function does. A listener that raises when it is called, or returns something else, is logged through Paho's logging (`enable_logger()` or `on_log`), as a listener that raises while it runs is, and the other listeners are still called.

| Classic Paho                                                                             | Extension alternative                    | Called when                                                                                     |
| ---------------------------------------------------------------------------------------- | ---------------------------------------- | ----------------------------------------------------------------------------------------------- |
| [on_connect](https://github.com/eclipse/paho.mqtt.python#callback-connect)               | asyncio_listeners.add_on_connect()       | the broker responds to our connection                                                           |
| on_connect_fail                                                                          | asyncio_listeners.add_on_connect_fail()  | the client failed to connect to the broker                                                      |
| [on_message](https://github.com/eclipse/paho.mqtt.python#on_message)                     | asyncio_listeners.add_on_message()       | a message has been received on a topic that the client subscribes to                            |
| [message_callback_add](https://github.com/eclipse/paho.mqtt.python#message_callback_add) | asyncio_listeners.message_callback_add() | a message has been received on a topic for specific subscription filters                        |
| [on_subscribe](https://github.com/eclipse/paho.mqtt.python#on_subscribe)                 | asyncio_listeners.add_on_subscribe()     | the broker responds to a subscribe request                                                      |
| [on_unsubscribe](https://github.com/eclipse/paho.mqtt.python#on_unsubscribe)             | asyncio_listeners.add_on_unsubscribe()   | the broker responds to an unsubscribe request                                                   |
| [on_publish](https://github.com/eclipse/paho.mqtt.python#on_publish)                     | asyncio_listeners.add_on_publish()       | a message that was to be sent using the publish() call has completed transmission to the broker |

```python
async def on_connect_async(client, userdata, flags_dict, result) -> None:
    client.subscribe("mytopic")


async with AsyncioPahoClient() as client:
    client.asyncio_listeners.add_on_connect(on_connect_async)
    await client.asyncio_connect("mqtt.eclipseprojects.io")
```

#### asyncio_listeners.add_on_connect()

Add async on_connect event listener.

MQTT v3 callback signature:

```python
async def callback(client: AsyncioPahoClient, userdata: Any, flags: dict[str, Any], rc: int)
```

MQTT v5 callback signature:

```python
async def callback(client: AsyncioPahoClient, userdata: Any, flags: dict[str, Any], reasonCode: ReasonCodes, properties: Properties)
```

#### asyncio_listeners.add_on_message()

Add async on_message event listener. Callback signature:

```python
async def callback(client: AsyncioPahoClient, userdata: Any, msg: MQTTMessage)
```

## Dependencies

- Python 3.8 or later.
- [Paho MQTT](https://github.com/eclipse/paho.mqtt.python) 1.6 or a later 1.x. Paho MQTT 2.x is not supported by this version.

The client uses the event loop's `add_reader()` and `add_writer()` methods, which the default event loop on Windows does not support: see [Windows](#windows).
