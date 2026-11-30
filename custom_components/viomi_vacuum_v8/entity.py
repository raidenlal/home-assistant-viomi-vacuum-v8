"""Base entity of the integration."""

from __future__ import annotations

from collections.abc import Awaitable

from homeassistant.exceptions import HomeAssistantError, ServiceValidationError
from homeassistant.helpers.update_coordinator import CoordinatorEntity

from .const import DOMAIN
from .coordinator import ViomiCoordinator
from .miio import MiioError
from .robot import ViomiStatus


class ViomiEntity(CoordinatorEntity[ViomiCoordinator]):
    """An entity of one robot."""

    _attr_has_entity_name = True

    def __init__(self, coordinator: ViomiCoordinator, key: str | None) -> None:
        """Set up the entity. Without a key it's the main (vacuum) entity."""
        super().__init__(coordinator)
        base = coordinator.unique_id
        self._attr_unique_id = base if key is None else f"{base}_{key}"
        self._attr_device_info = coordinator.device_info

    @property
    def status(self) -> ViomiStatus:
        """Return the last polled status."""
        return self.coordinator.data.status

    async def _command(self, command: str, call: Awaitable[object]) -> None:
        """Run a robot command, then poll the new state soon."""
        try:
            await call
        except MiioError as err:
            raise HomeAssistantError(
                translation_domain=DOMAIN,
                translation_key="command_failed",
                translation_placeholders={"command": command, "error": str(err)},
            ) from err
        except ValueError as err:  # the request itself makes no sense
            raise ServiceValidationError(
                translation_domain=DOMAIN,
                translation_key="invalid_request",
                translation_placeholders={"command": command, "error": str(err)},
            ) from err
        self.coordinator.poll_fast()
        await self.coordinator.async_request_refresh()
