# Only version 2 of Paho's callback API

The client takes `callback_api_version` as Paho 2 does, but accepts only `VERSION2`, and has it
as the default, where Paho's default is `VERSION1`. Paho has deprecated version 1, and the client
forwards every callback to the user's callback, to its listeners and to the calls that wait for a
reply: supporting both versions would double that forwarding and its tests.

## Consequences

Code written for Paho with version 1 callbacks is not drop-in: its callbacks must be changed to
the version 2 signatures first.
