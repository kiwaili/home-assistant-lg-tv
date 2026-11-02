"""Serve screen captures as a continuous MJPEG feed on localhost.

Home Assistant's stream player opens this URL with ffmpeg and publishes HLS.
The TV is still asked for a new JPEG only at the capture interval, and only
while a player is connected. Between captures the same JPEG is repeated so
the player has a steady video clock.
"""

from __future__ import annotations

import asyncio
from collections.abc import Awaitable, Callable
import logging
import time

_LOGGER = logging.getLogger(__name__)

_BOUNDARY = "ffmpeg"
OUTPUT_INTERVAL = 0.2
_FIRST_FRAME_TIMEOUT = 20.0
_HEADER_LIMIT = 8192

_RESPONSE = (
    "HTTP/1.1 200 OK\r\n"
    f"Content-Type: multipart/x-mixed-replace; boundary={_BOUNDARY}\r\n"
    "Cache-Control: no-cache\r\n"
    "Connection: close\r\n"
    "\r\n"
).encode("ascii")

_UNAVAILABLE = (
    "HTTP/1.1 503 Service Unavailable\r\n"
    "Connection: close\r\n"
    "Content-Length: 0\r\n"
    "\r\n"
).encode("ascii")


def mjpeg_chunk(frame: bytes) -> bytes:
    """Wrap one JPEG the way ffmpeg's MJPEG demuxer reads a multipart feed."""
    header = (
        f"--{_BOUNDARY}\r\n"
        "Content-Type: image/jpeg\r\n"
        f"Content-Length: {len(frame)}\r\n"
        "\r\n"
    ).encode("ascii")
    return header + frame + b"\r\n"


class ScreenFeed:
    """Localhost MJPEG server. Capture runs only while a client is connected."""

    def __init__(
        self,
        capture: Callable[[], Awaitable[bytes | None]],
        interval: Callable[[], float],
        on_viewers: Callable[[int], None],
        output_interval: float = OUTPUT_INTERVAL,
        first_frame_timeout: float = _FIRST_FRAME_TIMEOUT,
    ) -> None:
        """Store the capture callback. The socket opens on the first URL request."""
        self._capture = capture
        self._interval = interval
        self._on_viewers = on_viewers
        self._output_interval = output_interval
        self._first_frame_timeout = first_frame_timeout
        self._server: asyncio.Server | None = None
        self._url: str | None = None
        self._lock = asyncio.Lock()
        self._clients = 0
        self._frame: bytes | None = None
        self._frame_ready = asyncio.Event()
        self._idle = asyncio.Event()
        self._capture_task: asyncio.Task[None] | None = None
        self._writers: set[asyncio.StreamWriter] = set()
        self._closing = False

    async def url(self) -> str:
        """Return the feed URL, opening the localhost socket if needed."""
        async with self._lock:
            if self._url is None:
                self._server = await asyncio.start_server(
                    self._client, "127.0.0.1", 0
                )
                port = self._server.sockets[0].getsockname()[1]
                self._url = f"http://127.0.0.1:{port}/"
        assert self._url is not None
        return self._url

    async def async_close(self) -> None:
        """Stop capture and close the socket."""
        self._closing = True
        self._idle.set()
        task = self._capture_task
        self._capture_task = None
        if task is not None:
            task.cancel()
            try:
                await task
            except asyncio.CancelledError:
                pass
        for writer in list(self._writers):
            writer.close()
        if self._server is not None:
            self._server.close()
            await self._server.wait_closed()
            self._server = None

    def _client_added(self) -> None:
        """Count a player and start capture if this is the first one."""
        self._clients += 1
        self._idle.clear()
        self._on_viewers(self._clients)
        task = self._capture_task
        if task is None or task.done():
            self._capture_task = asyncio.create_task(self._capture_loop())

    def _client_removed(self) -> None:
        """Count a player leaving. The last one stops capture."""
        self._clients = max(0, self._clients - 1)
        self._on_viewers(self._clients)
        if self._clients == 0:
            self._idle.set()

    async def _capture_loop(self) -> None:
        """Take a new JPEG at the interval while at least one player is connected."""
        try:
            while self._clients > 0 and not self._closing:
                started = time.monotonic()
                try:
                    image = await self._capture()
                except Exception:
                    _LOGGER.debug("Screen video capture failed", exc_info=True)
                    image = None
                if image:
                    self._frame = image
                    self._frame_ready.set()
                remaining = self._interval() - (time.monotonic() - started)
                if remaining > 0 and self._clients > 0 and not self._closing:
                    try:
                        await asyncio.wait_for(self._idle.wait(), timeout=remaining)
                    except TimeoutError:
                        pass
        except asyncio.CancelledError:
            raise

    async def _client(
        self, reader: asyncio.StreamReader, writer: asyncio.StreamWriter
    ) -> None:
        """Answer one HTTP client with a repeating multipart JPEG feed."""
        self._writers.add(writer)
        counted = False
        try:
            if not await _read_headers(reader):
                return
            self._client_added()
            counted = True
            frame = await self._wait_frame()
            if frame is None or self._closing:
                writer.write(_UNAVAILABLE)
                await writer.drain()
                return
            writer.write(_RESPONSE)
            await writer.drain()
            while not self._closing:
                current = self._frame
                if current:
                    writer.write(mjpeg_chunk(current))
                    await writer.drain()
                await asyncio.sleep(self._output_interval)
        except (
            ConnectionResetError,
            BrokenPipeError,
            ConnectionAbortedError,
            TimeoutError,
            asyncio.IncompleteReadError,
        ):
            return
        finally:
            self._writers.discard(writer)
            if counted:
                self._client_removed()
            writer.close()

    async def _wait_frame(self) -> bytes | None:
        """Wait until capture has produced a JPEG."""
        if self._frame is not None:
            return self._frame
        try:
            await asyncio.wait_for(
                self._frame_ready.wait(), timeout=self._first_frame_timeout
            )
        except TimeoutError:
            return None
        return self._frame


async def _read_headers(reader: asyncio.StreamReader) -> bool:
    """Read one HTTP request. False when the client sent nothing usable."""
    data = bytearray()
    try:
        while b"\r\n\r\n" not in data:
            chunk = await asyncio.wait_for(reader.read(1024), timeout=5)
            if not chunk:
                return False
            data.extend(chunk)
            if len(data) > _HEADER_LIMIT:
                return False
    except (TimeoutError, asyncio.IncompleteReadError):
        return False
    return data.upper().startswith(b"GET ")
