# Drop-in replacement by subclassing paho.Client

asyncio-paho subclasses `paho.mqtt.client.Client` instead of wrapping it behind its own API,
so existing Paho code gains asyncio support by swapping the class. A facade API was proposed
and rejected (issue #1); without drop-in, the library would be one more async wrapper among
several (e.g. aiomqtt).

Status: starting point. To be revisited after the quality release for paho-mqtt 1.x, before
migrating to paho-mqtt 2.x.

## Consequences

Paho 2.x warns that subclass attributes may conflict with new Client properties (`host`,
`port`, `logger`, …), so every Paho upgrade must be checked against the subclass.
