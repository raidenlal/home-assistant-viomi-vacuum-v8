"""Sensors: battery, status in words, error in words, statistics, consumables."""

from __future__ import annotations

from collections.abc import Callable
from dataclasses import dataclass
from typing import Any

from homeassistant.components.sensor import (
    SensorDeviceClass,
    SensorEntity,
    SensorEntityDescription,
    SensorStateClass,
)
from homeassistant.const import PERCENTAGE, EntityCategory, UnitOfArea, UnitOfTime
from homeassistant.core import HomeAssistant
from homeassistant.helpers.entity_platform import AddConfigEntryEntitiesCallback

from .const import CONSUMABLES, ERROR_NONE, ERROR_OPTIONS, STATUS_OPTIONS
from .coordinator import ViomiConfigEntry, ViomiCoordinator, ViomiData
from .entity import ViomiEntity
from .robot import OPTIONAL_PROPERTIES, STATUS_PROPERTIES

PARALLEL_UPDATES = 0


@dataclass(frozen=True, kw_only=True)
class ViomiSensorDescription(SensorEntityDescription):
    """Describes a sensor."""

    value: Callable[[ViomiData], Any]
    attributes: Callable[[ViomiData], dict[str, Any]] | None = None
    consumable: bool = False  # only for robots that report their consumables


def _remaining(name: str) -> Callable[[ViomiData], int | None]:
    _index, lifetime = CONSUMABLES[name]

    def _value(data: ViomiData) -> int | None:
        used = data.consumables.get(name)
        return None if used is None else max(0, lifetime - used)

    return _value


SENSORS: tuple[ViomiSensorDescription, ...] = (
    ViomiSensorDescription(
        key="battery",
        device_class=SensorDeviceClass.BATTERY,
        native_unit_of_measurement=PERCENTAGE,
        state_class=SensorStateClass.MEASUREMENT,
        value=lambda data: data.status.battery,
    ),
    ViomiSensorDescription(
        key="status",
        translation_key="status",
        device_class=SensorDeviceClass.ENUM,
        options=STATUS_OPTIONS,
        value=lambda data: data.status.status,
    ),
    ViomiSensorDescription(
        key="error",
        translation_key="error",
        device_class=SensorDeviceClass.ENUM,
        options=ERROR_OPTIONS,
        value=lambda data: data.status.error,
        # The raw code, so unknown errors can be reported.
        attributes=lambda data: {
            "code": data.status.error_code if data.status.error != ERROR_NONE else 0
        },
    ),
    ViomiSensorDescription(
        key="cleaning_time",
        translation_key="cleaning_time",
        device_class=SensorDeviceClass.DURATION,
        native_unit_of_measurement=UnitOfTime.MINUTES,
        value=lambda data: data.status.cleaning_time,
    ),
    ViomiSensorDescription(
        key="cleaned_area",
        translation_key="cleaned_area",
        device_class=SensorDeviceClass.AREA,
        native_unit_of_measurement=UnitOfArea.SQUARE_METERS,
        suggested_display_precision=1,
        value=lambda data: data.status.cleaned_area,
    ),
    *(
        ViomiSensorDescription(
            key=f"{name}_left",
            translation_key=f"{name}_left",
            device_class=SensorDeviceClass.DURATION,
            native_unit_of_measurement=UnitOfTime.HOURS,
            entity_category=EntityCategory.DIAGNOSTIC,
            value=_remaining(name),
            consumable=True,
        )
        for name in CONSUMABLES
    ),
)


async def async_setup_entry(
    hass: HomeAssistant,
    entry: ViomiConfigEntry,
    async_add_entities: AddConfigEntryEntitiesCallback,
) -> None:
    """Add the sensors."""
    coordinator = entry.runtime_data
    consumables = coordinator.robot.capabilities.consumables
    entities: list[SensorEntity] = [
        ViomiSensor(coordinator, description)
        for description in SENSORS
        if consumables or not description.consumable
    ]
    entities.append(ViomiRawStatusSensor(coordinator))
    async_add_entities(entities)


class ViomiSensor(ViomiEntity, SensorEntity):
    """A sensor."""

    entity_description: ViomiSensorDescription

    def __init__(
        self, coordinator: ViomiCoordinator, description: ViomiSensorDescription
    ) -> None:
        """Set up the sensor."""
        super().__init__(coordinator, description.key)
        self.entity_description = description

    @property
    def native_value(self) -> Any:
        """Return the value."""
        return self.entity_description.value(self.coordinator.data)

    @property
    def extra_state_attributes(self) -> dict[str, Any] | None:
        """Return the attributes of the sensor, if it has any."""
        attributes = self.entity_description.attributes
        return None if attributes is None else attributes(self.coordinator.data)


class ViomiRawStatusSensor(ViomiEntity, SensorEntity):
    """Every polled property as an attribute, for troubleshooting.

    Disabled by default. The state is run_state.
    """

    _attr_translation_key = "raw_status"
    _attr_entity_category = EntityCategory.DIAGNOSTIC
    _attr_entity_registry_enabled_default = False
    _unrecorded_attributes = frozenset(STATUS_PROPERTIES + OPTIONAL_PROPERTIES)

    def __init__(self, coordinator: ViomiCoordinator) -> None:
        """Set up the sensor."""
        super().__init__(coordinator, "raw_status")

    @property
    def native_value(self) -> int | None:
        """Return the raw run state."""
        return self.status.run_state

    @property
    def extra_state_attributes(self) -> dict[str, Any]:
        """Return all polled properties."""
        return dict(self.status.raw)
