"""Tests for the localhost MJPEG feed that backs the video player."""

from __future__ import annotations

import asyncio
import importlib.util
import unittest
from pathlib import Path


def _load_feed():
    path = (
        Path(__file__).resolve().parents[1]
        / "custom_components"
        / "lg_tv_screen"
        / "feed.py"
    )
    spec = importlib.util.spec_from_file_location("lg_tv_screen_feed", path)
    assert spec is not None and spec.loader is not None
    module = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(module)
    return module


feed = _load_feed()

JPEG = b"\xff\xd8\xff\xd9"


class MjpegChunkTest(unittest.TestCase):
    def test_chunk_carries_the_jpeg_and_its_length(self) -> None:
        chunk = feed.mjpeg_chunk(JPEG)
        self.assertIn(b"--ffmpeg\r\n", chunk)
        self.assertIn(b"Content-Type: image/jpeg\r\n", chunk)
        self.assertIn(f"Content-Length: {len(JPEG)}\r\n".encode("ascii"), chunk)
        self.assertTrue(chunk.rstrip(b"\r\n").endswith(JPEG))


class FeedServerTest(unittest.TestCase):
    def test_a_client_receives_the_jpeg_and_capture_stops_when_it_leaves(self) -> None:
        asyncio.run(self._play_and_stop())

    async def _play_and_stop(self) -> None:
        calls = 0

        async def capture() -> bytes:
            nonlocal calls
            calls += 1
            return JPEG

        screen = feed.ScreenFeed(
            capture,
            lambda: 30.0,
            lambda _count: None,
            output_interval=0.02,
            first_frame_timeout=2,
        )
        url = await screen.url()
        port = int(url.rsplit(":", 1)[1].rstrip("/"))
        reader, writer = await asyncio.open_connection("127.0.0.1", port)
        writer.write(b"GET / HTTP/1.1\r\nHost: 127.0.0.1\r\n\r\n")
        await writer.drain()
        received = bytearray()
        while received.count(JPEG) < 2:
            chunk = await asyncio.wait_for(reader.read(4096), timeout=2)
            self.assertTrue(chunk)
            received.extend(chunk)
        self.assertIn(b"multipart/x-mixed-replace", received)
        self.assertGreaterEqual(calls, 1)
        writer.close()
        await writer.wait_closed()
        for _ in range(20):
            task = screen._capture_task
            if task is not None and task.done():
                break
            await asyncio.sleep(0.05)
        task = screen._capture_task
        self.assertIsNotNone(task)
        assert task is not None
        self.assertTrue(task.done())
        await screen.async_close()
