"""Shared test configuration."""

from __future__ import annotations

import asyncio
import socket
import sys

import pytest

from .broker_config import MQTT_HOST, MQTT_PORT, MQTT_PORT_AUTH, MQTT_PORT_WS


def _port_open(host: str, port: int) -> bool:
    try:
        with socket.create_connection((host, port), timeout=1):
            return True
    except OSError:
        return False


@pytest.fixture(autouse=True)
def _require_broker(request: pytest.FixtureRequest) -> None:
    """Fail tests marked `broker` early and clearly when the broker is down."""
    if request.node.get_closest_marker("broker") is None:
        return
    for port in (MQTT_PORT, MQTT_PORT_AUTH, MQTT_PORT_WS):
        if not _port_open(MQTT_HOST, port):
            pytest.fail(
                f"No MQTT broker at {MQTT_HOST}:{port}. Start the test broker with "
                "'docker compose -f tests/mosquitto/compose.yaml up -d --wait'.",
                pytrace=False,
            )


if sys.platform == "win32":
    # The client needs add_reader(), which the default event loop on Windows,
    # ProactorEventLoop, does not have. Run the tests on SelectorEventLoop, as
    # the README tells users to, except those that check the error that
    # ProactorEventLoop gives. The hook is new in pytest-asyncio 1.4.
    def pytest_asyncio_loop_factories(config, item):
        if item.get_closest_marker("proactor_loop") is not None:
            return {"proactor": asyncio.ProactorEventLoop}
        return {"selector": asyncio.SelectorEventLoop}
