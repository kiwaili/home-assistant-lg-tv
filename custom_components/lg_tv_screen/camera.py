"""Camera that plays the TV screen as a video stream."""

from __future__ import annotations

from typing import Any

from aiohttp import web

from homeassistant.components.camera import (
    Camera,
    CameraEntityDescription,
    CameraEntityFeature,
    async_get_still_stream,
)
from homeassistant.core import HomeAssistant
from homeassistant.helpers.entity_platform import AddEntitiesCallback

from .entity import LgTvScreenEntity
from .feed import ScreenFeed
from .tv import LgTvScreenConfigEntry, LgTvScreenRuntime

SCREEN_CAMERA = CameraEntityDescription(
    key="screen",
    translation_key="screen",
    name="Screen",
)


async def async_setup_entry(
    hass: HomeAssistant,
    entry: LgTvScreenConfigEntry,
    async_add_entities: AddEntitiesCallback,
) -> None:
    """Create the screen camera for this TV."""
    async_add_entities([LgTvScreenCamera(entry.runtime_data, entry)])


class LgTvScreenCamera(LgTvScreenEntity, Camera):
    """The TV picture, played by Home Assistant's video player.

    The stream URL is a localhost feed of screenshots. The stream component
    turns that feed into HLS. Snapshots still come from ``async_camera_image``
    and do not wait for the player.
    """

    entity_description = SCREEN_CAMERA
    _attr_content_type = "image/jpeg"
    _attr_supported_features = CameraEntityFeature.STREAM

    def __init__(
        self, runtime: LgTvScreenRuntime, entry: LgTvScreenConfigEntry
    ) -> None:
        """Attach the camera to the TV device."""
        super().__init__(runtime, entry)
        self._attr_unique_id = f"{entry.unique_id}_screen"
        self.stream_options = {"use_wallclock_as_timestamps": True}
        self._feed = ScreenFeed(
            self._capture_for_stream,
            lambda: float(self._runtime.frame_interval),
            self._set_feed_viewers,
        )
        self._feed_viewers = 0
        self._mjpeg_viewers = 0
        self._last_video_frame: bytes | None = None
        self._published: tuple[Any, ...] | None = None

    @property
    def available(self) -> bool:
        """The camera is available while the websocket is connected."""
        return self._runtime.is_connected()

    @property
    def frame_interval(self) -> float:
        """Seconds between new frames of the video."""
        return float(self._runtime.frame_interval)

    @property
    def extra_state_attributes(self) -> dict[str, Any]:
        """Expose the capture result without the image itself."""
        attributes: dict[str, Any] = {
            "screen_on": self._runtime.screen_is_on(),
            "webos_version": self._runtime.webos_version,
            "capture_method": self._runtime.capture_method,
            "uses_media_player_connection": self._runtime.shares_connection(),
        }
        if self._runtime.capture_uri:
            attributes["capture_service"] = self._runtime.capture_uri
        if self._runtime.captured_size:
            width, height = self._runtime.captured_size
            attributes["capture_width"] = width
            attributes["capture_height"] = height
        if app_id := self._runtime.current_app_id():
            attributes["app_id"] = app_id
        if self._runtime.last_error:
            attributes["last_error"] = self._runtime.last_error
        return attributes

    async def stream_source(self) -> str:
        """Return the localhost feed the video player opens."""
        return await self._feed.url()

    async def async_will_remove_from_hass(self) -> None:
        """Close the local feed when the camera is removed."""
        await self._feed.async_close()
        await super().async_will_remove_from_hass()

    async def async_camera_image(
        self, width: int | None = None, height: int | None = None
    ) -> bytes | None:
        """Return a JPEG of the current display.

        The TV chooses the capture size. ``width`` and ``height`` from the
        frontend are ignored so Home Assistant does not scale a protected
        black frame into a different request.
        """
        image = await self._runtime.async_capture()
        self._publish_capture()
        return image

    async def handle_async_mjpeg_stream(
        self, request: web.Request
    ) -> web.StreamResponse:
        """Serve stills directly when the video player cannot start."""
        self._note_mjpeg_viewer(1)
        try:
            return await async_get_still_stream(
                request, self._video_frame, self.content_type, self.frame_interval
            )
        finally:
            self._note_mjpeg_viewer(-1)

    async def _capture_for_stream(self) -> bytes | None:
        """Capture one JPEG for the video feed."""
        image = await self._runtime.async_capture()
        self._publish_capture()
        return image

    async def _video_frame(self) -> bytes | None:
        """Return the next JPEG, or the previous one if this capture failed."""
        image = await self._capture_for_stream()
        if image is not None:
            self._last_video_frame = image
        return self._last_video_frame

    def _set_feed_viewers(self, count: int) -> None:
        """Record how many video players have the feed open."""
        self._feed_viewers = count
        self._update_streaming()

    def _note_mjpeg_viewer(self, delta: int) -> None:
        """Record a direct MJPEG viewer, used when HLS did not start."""
        self._mjpeg_viewers = max(0, self._mjpeg_viewers + delta)
        self._update_streaming()

    def _update_streaming(self) -> None:
        """Mark the camera streaming while any viewer is connected."""
        if self.hass is None:
            return
        streaming = self._feed_viewers + self._mjpeg_viewers > 0
        if self.is_streaming == streaming:
            return
        self._attr_is_streaming = streaming
        # ``is_streaming`` is cached. Drop it so the state follows the viewers.
        self.__dict__.pop("is_streaming", None)
        self.async_write_ha_state()

    def _publish_capture(self) -> None:
        """Write state when the capture result changed, not on every frame."""
        signature = (
            self._runtime.last_error,
            self._runtime.capture_method,
            self._runtime.capture_uri,
            self._runtime.captured_size,
            self._runtime.current_app_id(),
            self._runtime.screen_is_on(),
            self._runtime.is_connected(),
            self._runtime.shares_connection(),
        )
        if signature == self._published:
            return
        self._published = signature
        self.async_write_ha_state()
