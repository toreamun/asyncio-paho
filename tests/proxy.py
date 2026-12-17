"""TCP proxy that can drop connections, and lose or hold back data."""

from __future__ import annotations

import asyncio
import threading
from collections.abc import Coroutine
from typing import Any

# The proxies listen on this address.
PROXY_HOST = "127.0.0.1"


class DroppingProxy:
    """Forward connections to a target, and drop them on request."""

    def __init__(self, target_host: str, target_port: int) -> None:
        # Where new connections are forwarded.
        self.target = (target_host, target_port)
        self._server: asyncio.AbstractServer | None = None
        self._writers: list[asyncio.StreamWriter] = []
        self._handlers: set[asyncio.Task[None]] = set()
        self.host = PROXY_HOST
        self.port = 0

        # While true, data from the target is discarded, as if it never answered.
        self.discard_from_target = False

        # While true, nothing is read from the client, as from a stuck target.
        self.stop_reading_from_client = False

    async def start(self) -> None:
        self._server = await asyncio.start_server(self._handle, self.host, 0)
        self.port = self._server.sockets[0].getsockname()[1]

    async def close(self) -> None:
        # A pipe that does not read would not see the dropped connection.
        self.stop_reading_from_client = False
        self.drop()
        if self._server is not None:
            self._server.close()

        # Let the handlers see the closed connections and end.
        if self._handlers:
            await asyncio.wait(self._handlers, timeout=5)
        if self._server is not None:
            await self._server.wait_closed()

    def drop(self) -> None:
        """Abort all current connections, on both sides."""
        for writer in self._writers:
            writer.transport.abort()
        self._writers.clear()

    async def _handle(
        self, client_reader: asyncio.StreamReader, client_writer: asyncio.StreamWriter
    ) -> None:
        task = asyncio.current_task()
        assert task is not None
        self._handlers.add(task)
        task.add_done_callback(self._handlers.discard)
        self._writers.append(client_writer)
        try:
            target_reader, target_writer = await asyncio.open_connection(*self.target)
        except OSError:
            client_writer.transport.abort()
            return
        self._writers.append(target_writer)
        await asyncio.gather(
            self._pipe(client_reader, target_writer, from_target=False),
            self._pipe(target_reader, client_writer, from_target=True),
        )

    async def _pipe(
        self,
        reader: asyncio.StreamReader,
        writer: asyncio.StreamWriter,
        from_target: bool,
    ) -> None:
        try:
            while True:
                while not from_target and self.stop_reading_from_client:
                    await asyncio.sleep(0.01)
                data = await reader.read(65536)
                if not data:
                    break
                if from_target and self.discard_from_target:
                    continue
                writer.write(data)
                await writer.drain()
        except (ConnectionError, OSError):
            pass
        finally:
            writer.close()


class ThreadedProxy:
    """A DroppingProxy that runs on its own event loop in a thread.

    Needed when the client blocks the test's event loop while it waits for an
    answer through the proxy, as Paho does in the websocket handshake.
    """

    def __init__(self, target_host: str, target_port: int) -> None:
        self._loop = asyncio.new_event_loop()
        self._thread = threading.Thread(target=self._loop.run_forever, daemon=True)
        self._proxy = DroppingProxy(target_host, target_port)
        self.host = PROXY_HOST
        self.port = 0

    def _call(self, coro: Coroutine[Any, Any, None]) -> None:
        asyncio.run_coroutine_threadsafe(coro, self._loop).result(timeout=10)

    def start(self) -> None:
        self._thread.start()
        self._call(self._proxy.start())
        self.port = self._proxy.port

    def set_target(self, target_host: str, target_port: int) -> None:
        """Schedule new connections to be forwarded to another target."""
        self._loop.call_soon_threadsafe(
            setattr, self._proxy, "target", (target_host, target_port)
        )

    def drop(self) -> None:
        """Schedule all current connections to be aborted, on both sides."""
        self._loop.call_soon_threadsafe(self._proxy.drop)

    def close(self) -> None:
        try:
            if self._thread.is_alive():
                self._call(self._proxy.close())
        finally:
            if self._thread.is_alive():
                self._loop.call_soon_threadsafe(self._loop.stop)
                self._thread.join(timeout=10)

            # A loop that still runs cannot be closed.
            if not self._thread.is_alive():
                self._loop.close()
