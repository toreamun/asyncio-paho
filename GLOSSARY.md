# asyncio-paho

A Paho MQTT client that runs on the asyncio event loop without any setup, so existing Paho code gains asyncio support with minimal change.

## Language

**Asyncio-driven Paho client**:
A Paho MQTT client whose network loop is run by the asyncio event loop itself, with no background thread and no loop setup by the user, while keeping the Paho client API.
_Avoid_: async wrapper, async client, asyncio MQTT client

**Refusal**:
A reply from the broker that carries a failure reason code: the broker received the request and said no. It is not the same as a reply that never arrives because the connection was lost.
_Avoid_: rejection, error reply, failed ack
