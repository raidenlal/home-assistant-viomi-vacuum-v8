"""Buttons: reset a consumable after replacing it."""

from __future__ import annotations

from homeassistant.components.button import ButtonEntity
from homeassistant.const import EntityCategory
from homeassistant.core import HomeAssistant
from homeassistant.helpers.entity_platform import AddConfigEntryEntitiesCallback

from .const import CONSUMABLES
from .coordinator import ViomiConfigEntry, ViomiCoordinator
from .entity import ViomiEntity

PARALLEL_UPDATES = 1


async def async_setup_entry(
    hass: HomeAssistant,
    entry: ViomiConfigEntry,
    async_add_entities: AddConfigEntryEntitiesCallback,
) -> None:
    """Add a reset button per consumable, for robots that report them."""
    coordinator = entry.runtime_data
    if coordinator.robot.capabilities.consumables:
        async_add_entities(
            ViomiResetConsumable(coordinator, name) for name in CONSUMABLES
        )


class ViomiResetConsumable(ViomiEntity, ButtonEntity):
    """Reset the usage counter of one consumable."""

    _attr_entity_category = EntityCategory.CONFIG

    def __init__(self, coordinator: ViomiCoordinator, consumable: str) -> None:
        """Set up the button."""
        super().__init__(coordinator, f"reset_{consumable}")
        self._consumable = consumable
        self._attr_translation_key = f"reset_{consumable}"

    async def async_press(self) -> None:
        """Reset the counter and poll the consumables again."""
        self.coordinator.poll_slow_data_soon()
        await self._command(
            f"reset_{self._consumable}",
            self.coordinator.robot.reset_consumable(self._consumable),
        )
