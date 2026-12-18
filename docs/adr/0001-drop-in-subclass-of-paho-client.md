# Drop-in replacement by subclassing paho.Client

asyncio-paho subclasses `paho.mqtt.client.Client` instead of wrapping it behind its own API,
so existing Paho code gains asyncio support by swapping the class. A facade API was proposed
and rejected (issue #1); without drop-in, the library would be one more async wrapper among
several (e.g. aiomqtt).

Status: accepted. Revisited after the quality releases for paho-mqtt 1.x (0.7.x), before
migrating to paho-mqtt 2.x, and kept: drop-in is the reason the library exists, and the
problems found in 0.7.x came from asyncio and from Paho itself, not from the inheritance.

## Consequences

Paho 2.x warns that subclass attributes may conflict with new Client properties (`host`,
`port`, `logger`, …), so every Paho upgrade must be checked against the subclass.

The subclass depends on private parts of Paho: it overrides `_sock_send` and `_sock_close`,
and reads the socket under Paho's `_WebsocketWrapper`. These are not covered by Paho's
compatibility promises, so the library supports a bounded range of Paho versions and is
tested against each minor version in it.
