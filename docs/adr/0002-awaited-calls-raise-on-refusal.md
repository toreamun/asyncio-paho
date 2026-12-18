# Awaited calls raise when the broker refuses

`asyncio_connect`, `asyncio_publish`, `asyncio_subscribe` and `asyncio_unsubscribe` wait for the
broker's reply, and raise when that reply is a refusal, with the reason codes on the exception.
Paho returns the codes and leaves the check to the caller, and up to 0.7 so did
`asyncio_subscribe` and `asyncio_publish`. A call that waits for the reply and then returns
normally on a refusal is a trap: the code after the `await` runs as if it were subscribed.

## Considered Options

Return the reason codes, as Paho's callbacks give them, and let the caller check `is_failure`.
Rejected: it is closer to Paho, but the refusal is easy to miss, and `asyncio_connect` already
raised.
