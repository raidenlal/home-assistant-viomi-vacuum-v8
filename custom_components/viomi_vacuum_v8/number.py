"""Numbers: voice volume, and how the map is shown."""

from __future__ import annotations

from dataclasses import dataclass

from homeassistant.components.number import (
    NumberEntity,
    NumberEntityDescription,
    NumberMode,
    RestoreNumber,
)
from homeassistant.const import DEGREE, PERCENTAGE, EntityCategory
from homeassistant.core import HomeAssistant, callback
from homeassistant.helpers.entity_platform import AddConfigEntryEntitiesCallback

from .coordinator import ViomiConfigEntry, ViomiCoordinator
from .entity import ViomiEntity
from .map import ViomiMapManager

PARALLEL_UPDATES = 1


@dataclass(frozen=True, kw_only=True)
class MapViewNumberDescription(NumberEntityDescription):
    """Describes a setting of the map view; key is the MapView field."""

    default: float


MAP_VIEW_NUMBERS: tuple[MapViewNumberDescription, ...] = (
    MapViewNumberDescription(
        key="rotation",
        translation_key="map_rotation",
        native_min_value=-180,
        native_max_value=180,
        native_step=1,
        native_unit_of_measurement=DEGREE,
        mode=NumberMode.SLIDER,
        default=0,
    ),
    MapViewNumberDescription(
        key="zoom",
        translation_key="map_zoom",
        native_min_value=1,
        native_max_value=6,
        native_step=0.1,
        mode=NumberMode.SLIDER,
        default=1,
    ),
    MapViewNumberDescription(
        key="offset_x",
        translation_key="map_offset_x",
        native_min_value=-100,
        native_max_value=100,
        native_step=1,
        native_unit_of_measurement=PERCENTAGE,
        mode=NumberMode.SLIDER,
        default=0,
    ),
    MapViewNumberDescription(
        key="offset_y",
        translation_key="map_offset_y",
        native_min_value=-100,
        native_max_value=100,
        native_step=1,
        native_unit_of_measurement=PERCENTAGE,
        mode=NumberMode.SLIDER,
        default=0,
    ),
    MapViewNumberDescription(
        key="size",
        translation_key="map_size",
        native_min_value=300,
        native_max_value=2000,
        native_step=50,
        native_unit_of_measurement="px",
        mode=NumberMode.BOX,
        default=1000,
    ),
)


async def async_setup_entry(
    hass: HomeAssistant,
    entry: ViomiConfigEntry,
    async_add_entities: AddConfigEntryEntitiesCallback,
) -> None:
    """Add the numbers."""
    coordinator = entry.runtime_data
    entities: list[NumberEntity] = [ViomiVolume(coordinator)]
    entities += [
        MapViewNumber(coordinator.map_manager, description)
        for description in MAP_VIEW_NUMBERS
    ]
    async_add_entities(entities)


class ViomiVolume(ViomiEntity, NumberEntity):
    """Voice volume, 0 mutes the voice."""

    _attr_translation_key = "volume"
    _attr_entity_category = EntityCategory.CONFIG
    _attr_native_min_value = 0
    _attr_native_max_value = 10
    _attr_native_step = 1
    _attr_mode = NumberMode.SLIDER

    def __init__(self, coordinator: ViomiCoordinator) -> None:
        """Set up the number."""
        super().__init__(coordinator, "volume")

    @property
    def native_value(self) -> int | None:
        """Return the volume."""
        return self.status.volume

    async def async_set_native_value(self, value: float) -> None:
        """Set the volume."""
        await self._command(
            "set_voice", self.coordinator.robot.set_volume(round(value))
        )


class MapViewNumber(RestoreNumber):
    """A setting of the map picture, kept across restarts."""

    _attr_has_entity_name = True
    _attr_entity_category = EntityCategory.CONFIG
    _attr_should_poll = False
    entity_description: MapViewNumberDescription

    def __init__(
        self, manager: ViomiMapManager, description: MapViewNumberDescription
    ) -> None:
        """Set up the number."""
        self._manager = manager
        self.entity_description = description
        coordinator = manager.coordinator
        self._attr_unique_id = f"{coordinator.unique_id}_map_{description.key}"
        self._attr_device_info = coordinator.device_info
        self._attr_native_value = description.default

    async def async_added_to_hass(self) -> None:
        """Restore the last value."""
        await super().async_added_to_hass()
        value = self.entity_description.default
        if (last := await self.async_get_last_number_data()) is not None and (
            last.native_value is not None
        ):
            value = min(
                self.native_max_value,
                max(self.native_min_value, float(last.native_value)),
            )
        self._set(value)

    @callback
    def async_entity_id_changed(self, old_entity_id: str) -> None:
        """Opt in to in-place entity ID changes (Home Assistant 2026.11+)."""
        super().async_entity_id_changed(old_entity_id)

    def _set(self, value: float) -> None:
        self._attr_native_value = value
        key = self.entity_description.key
        self._manager.async_set_view(**{key: int(value) if key == "size" else value})

    async def async_set_native_value(self, value: float) -> None:
        """Change the setting; the map follows within a second."""
        self._set(value)
        self.async_write_ha_state()
