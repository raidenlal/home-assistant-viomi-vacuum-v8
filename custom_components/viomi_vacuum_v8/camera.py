"""Camera: the map as a picture, refreshed every second while the robot works."""

from __future__ import annotations

import asyncio
import time
from typing import Any

from aiohttp import web

from homeassistant.components.camera import Camera
from homeassistant.const import CONTENT_TYPE_MULTIPART
from homeassistant.core import HomeAssistant, callback
from homeassistant.helpers.entity_platform import AddConfigEntryEntitiesCallback

from .coordinator import ViomiConfigEntry
from .map import ViomiMapManager

PARALLEL_UPDATES = 0


async def async_setup_entry(
    hass: HomeAssistant,
    entry: ViomiConfigEntry,
    async_add_entities: AddConfigEntryEntitiesCallback,
) -> None:
    """Add the map camera."""
    async_add_entities([ViomiMapCamera(entry.runtime_data.map_manager)])


class ViomiMapCamera(Camera):
    """The map. Show it with a picture entity card, camera view "live"."""

    _attr_has_entity_name = True
    _attr_translation_key = "map"
    _attr_should_poll = False
    _attr_frame_interval = 1.0
    _unrecorded_attributes = frozenset(
        {"calibration_points", "rooms", "map_updated", "cloud_error"}
    )

    def __init__(self, manager: ViomiMapManager) -> None:
        """Set up the camera."""
        super().__init__()
        self._manager = manager
        coordinator = manager.coordinator
        self._attr_unique_id = f"{coordinator.unique_id}_map"
        self._attr_device_info = coordinator.device_info
        self.content_type = "image/png"
        self._calibration: list[dict[str, Any]] | None = None

    async def async_added_to_hass(self) -> None:
        """Write the state when the map or the view changes."""
        await super().async_added_to_hass()
        self.async_on_remove(self._manager.async_add_listener(self._handle_change))

    @callback
    def async_entity_id_changed(self, old_entity_id: str) -> None:
        """Opt in to in-place entity ID changes (Home Assistant 2026.11+)."""
        super().async_entity_id_changed(old_entity_id)

    @callback
    def _handle_change(self) -> None:
        self._manager.entry.async_create_task(
            self.hass, self._async_update_attributes(), "viomi_vacuum_v8 map attributes"
        )

    async def _async_update_attributes(self) -> None:
        rendered = await self._manager.async_image()
        self._calibration = rendered.calibration_points
        self.async_write_ha_state()

    async def async_camera_image(
        self, width: int | None = None, height: int | None = None
    ) -> bytes | None:
        """Return the picture."""
        rendered = await self._manager.async_image()
        if rendered.calibration_points != self._calibration:
            self._calibration = rendered.calibration_points
            self.async_write_ha_state()
        return rendered.png

    async def handle_async_mjpeg_stream(
        self, request: web.Request
    ) -> web.StreamResponse | None:
        """Stream the picture, as Home Assistant does, but each new one twice.

        Chrome shows the frame before the last one of such a stream, so a
        picture sent once only appears with the next change; the map can
        stay the same for a long time.
        """
        response = web.StreamResponse()
        response.content_type = CONTENT_TYPE_MULTIPART.format("--frameboundary")
        await response.prepare(request)
        last: bytes | None = None
        while True:
            fetched = time.monotonic()
            image = await self.async_camera_image()
            if not image:
                break
            if image != last:
                frame = (
                    b"--frameboundary\r\nContent-Type: "
                    + self.content_type.encode()
                    + b"\r\nContent-Length: "
                    + str(len(image)).encode()
                    + b"\r\n\r\n"
                    + image
                    + b"\r\n"
                )
                await response.write(frame + frame)
                last = image
            await asyncio.sleep(
                max(0.0, fetched + self.frame_interval - time.monotonic())
            )
        return response

    @property
    def extra_state_attributes(self) -> dict[str, Any]:
        """Return what a map card needs: calibration points and rooms."""
        manager = self._manager
        return {
            "calibration_points": self._calibration,
            "rooms": {str(room): name for room, name in manager.rooms().items()},
            "map_updated": manager.map_updated,
            "cloud_error": manager.cloud_error,
        }
