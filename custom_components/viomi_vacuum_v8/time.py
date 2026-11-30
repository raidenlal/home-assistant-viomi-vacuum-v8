"""Times: start and end of the do-not-disturb hours."""

from __future__ import annotations

from dataclasses import replace
import datetime as dt

from homeassistant.components.time import TimeEntity
from homeassistant.const import EntityCategory
from homeassistant.core import HomeAssistant
from homeassistant.exceptions import ServiceValidationError
from homeassistant.helpers.entity_platform import AddConfigEntryEntitiesCallback

from .const import DOMAIN
from .coordinator import ViomiConfigEntry, ViomiCoordinator
from .entity import ViomiEntity

PARALLEL_UPDATES = 1


async def async_setup_entry(
    hass: HomeAssistant,
    entry: ViomiConfigEntry,
    async_add_entities: AddConfigEntryEntitiesCallback,
) -> None:
    """Add the do-not-disturb times, if the robot has them."""
    coordinator = entry.runtime_data
    if coordinator.robot.capabilities.dnd:
        async_add_entities(
            [ViomiDndTime(coordinator, "start"), ViomiDndTime(coordinator, "end")]
        )


class ViomiDndTime(ViomiEntity, TimeEntity):
    """Start or end of the do-not-disturb hours."""

    _attr_entity_category = EntityCategory.CONFIG

    def __init__(self, coordinator: ViomiCoordinator, which: str) -> None:
        """Set up the time."""
        super().__init__(coordinator, f"dnd_{which}")
        self._which = which
        self._attr_translation_key = f"dnd_{which}"

    @property
    def native_value(self) -> dt.time | None:
        """Return the time."""
        dnd = self.coordinator.data.dnd
        if dnd is None:
            return None
        return dnd.start if self._which == "start" else dnd.end

    async def async_set_value(self, value: dt.time) -> None:
        """Change the time."""
        dnd = self.coordinator.data.dnd
        if dnd is None:
            raise ServiceValidationError(
                translation_domain=DOMAIN, translation_key="dnd_unknown"
            )
        new = (
            replace(dnd, start=value)
            if self._which == "start"
            else replace(dnd, end=value)
        )
        self.coordinator.poll_slow_data_soon()
        await self._command("set_notdisturb", self.coordinator.robot.set_dnd(new))
