"""Binary sensors: charging, and which attachments are installed."""

from __future__ import annotations

from collections.abc import Callable
from dataclasses import dataclass

from homeassistant.components.binary_sensor import (
    BinarySensorDeviceClass,
    BinarySensorEntity,
    BinarySensorEntityDescription,
)
from homeassistant.const import EntityCategory
from homeassistant.core import HomeAssistant
from homeassistant.helpers.entity_platform import AddConfigEntryEntitiesCallback

from .coordinator import ViomiConfigEntry, ViomiCoordinator
from .entity import ViomiEntity
from .robot import ViomiStatus

PARALLEL_UPDATES = 0


@dataclass(frozen=True, kw_only=True)
class ViomiBinarySensorDescription(BinarySensorEntityDescription):
    """Describes a binary sensor."""

    value: Callable[[ViomiStatus], bool | None]


BINARY_SENSORS: tuple[ViomiBinarySensorDescription, ...] = (
    ViomiBinarySensorDescription(
        key="charging",
        device_class=BinarySensorDeviceClass.BATTERY_CHARGING,
        value=lambda status: status.charging,
    ),
    ViomiBinarySensorDescription(
        key="mop_attached",
        translation_key="mop_attached",
        entity_category=EntityCategory.DIAGNOSTIC,
        value=lambda status: status.mop_attached,
    ),
    ViomiBinarySensorDescription(
        key="dust_bin",
        translation_key="dust_bin",
        entity_category=EntityCategory.DIAGNOSTIC,
        value=lambda status: status.dust_bin_installed,
    ),
    ViomiBinarySensorDescription(
        key="water_tank",
        translation_key="water_tank",
        entity_category=EntityCategory.DIAGNOSTIC,
        value=lambda status: status.water_tank_installed,
    ),
)


async def async_setup_entry(
    hass: HomeAssistant,
    entry: ViomiConfigEntry,
    async_add_entities: AddConfigEntryEntitiesCallback,
) -> None:
    """Add the binary sensors."""
    async_add_entities(
        ViomiBinarySensor(entry.runtime_data, description)
        for description in BINARY_SENSORS
    )


class ViomiBinarySensor(ViomiEntity, BinarySensorEntity):
    """A binary sensor."""

    entity_description: ViomiBinarySensorDescription

    def __init__(
        self, coordinator: ViomiCoordinator, description: ViomiBinarySensorDescription
    ) -> None:
        """Set up the binary sensor."""
        super().__init__(coordinator, description.key)
        self.entity_description = description

    @property
    def is_on(self) -> bool | None:
        """Return the state."""
        return self.entity_description.value(self.status)
