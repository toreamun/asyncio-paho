"""Test broker settings (see tests/mosquitto/compose.yaml).

Override with the environment variables MQTT_HOST, MQTT_PORT and MQTT_PORT_AUTH.
"""

from __future__ import annotations

import os

MQTT_HOST = os.environ.get("MQTT_HOST", "127.0.0.1")
# Anonymous access.
MQTT_PORT = int(os.environ.get("MQTT_PORT", "18830"))
# Username and password required (test-user / test-password).
MQTT_PORT_AUTH = int(os.environ.get("MQTT_PORT_AUTH", "18831"))
