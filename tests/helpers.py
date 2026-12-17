"""Helpers shared by the tests."""

from __future__ import annotations

import asyncio
import uuid
from collections.abc import Callable

import pytest


def _topic() -> str:
    """A topic of its own for a test."""
    return f"asyncio-paho/test/{uuid.uuid4()}"


async def _wait_until(predicate: Callable[[], bool], timeout: float = 5) -> None:
    """Wait until predicate() is true, or fail after timeout seconds."""
    loop = asyncio.get_running_loop()
    deadline = loop.time() + timeout
    while not predicate():
        if loop.time() > deadline:
            pytest.fail("Timed out waiting for condition")
        await asyncio.sleep(0.01)


def _mqtt_packet(first_byte: int, body: bytes) -> bytes:
    """An MQTT packet with its remaining length."""
    length = bytearray()
    remaining = len(body)
    while True:
        byte, remaining = remaining % 128, remaining // 128
        length.append(byte | (0x80 if remaining else 0))
        if not remaining:
            return bytes([first_byte]) + bytes(length) + body
