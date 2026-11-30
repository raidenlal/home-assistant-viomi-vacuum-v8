"""Selects: cleaning mode, water level, mop route, and the map in use."""

from __future__ import annotations

from collections.abc import Callable, Coroutine
from dataclasses import dataclass
from typing import Any

from homeassistant.components.select import SelectEntity, SelectEntityDescription
from homeassistant.const import EntityCategory
from homeassistant.core import HomeAssistant
from homeassistant.exceptions import ServiceValidationError
from homeassistant.helpers.entity_platform import AddConfigEntryEntitiesCallback

from .const import DOMAIN, MOP_MODES, MOP_ROUTES, WATER_GRADES
from .coordinator import ViomiConfigEntry, ViomiCoordinator
from .entity import ViomiEntity
from .robot import ViomiRobot, ViomiStatus

PARALLEL_UPDATES = 1


@dataclass(frozen=True, kw_only=True)
class ViomiSelectDescription(SelectEntityDescription):
    """Describes a select."""

    value: Callable[[ViomiStatus], str | None]
    select: Callable[[ViomiRobot, str], Coroutine[Any, Any, None]]
    available: Callable[[ViomiCoordinator], bool] = lambda coordinator: True


SELECTS: tuple[ViomiSelectDescription, ...] = (
    ViomiSelectDescription(
        key="cleaning_mode",
        translation_key="cleaning_mode",
        entity_category=EntityCategory.CONFIG,
        options=list(MOP_MODES),
        value=lambda status: status.mop_mode_name,
        select=lambda robot, option: robot.set_mop_mode(MOP_MODES[option]),
    ),
    ViomiSelectDescription(
        key="water_level",
        translation_key="water_level",
        entity_category=EntityCategory.CONFIG,
        options=list(WATER_GRADES),
        value=lambda status: status.water_grade,
        select=lambda robot, option: robot.set_water_grade(option),
    ),
    ViomiSelectDescription(
        key="mop_route",
        translation_key="mop_route",
        entity_category=EntityCategory.CONFIG,
        options=list(MOP_ROUTES),
        value=lambda status: status.mop_route,
        select=lambda robot, option: robot.set_mop_route(option),
        available=lambda coordinator: coordinator.robot.capabilities.mop_route,
    ),
)


async def async_setup_entry(
    hass: HomeAssistant,
    entry: ViomiConfigEntry,
    async_add_entities: AddConfigEntryEntitiesCallback,
) -> None:
    """Add the selects the robot supports."""
    coordinator = entry.runtime_data
    entities: list[SelectEntity] = [
        ViomiSelect(coordinator, description)
        for description in SELECTS
        if description.available(coordinator)
    ]
    if coordinator.robot.capabilities.maps:
        entities.append(ViomiMapSelect(coordinator))
    async_add_entities(entities)


class ViomiSelect(ViomiEntity, SelectEntity):
    """A select."""

    entity_description: ViomiSelectDescription

    def __init__(
        self, coordinator: ViomiCoordinator, description: ViomiSelectDescription
    ) -> None:
        """Set up the select."""
        super().__init__(coordinator, description.key)
        self.entity_description = description

    @property
    def current_option(self) -> str | None:
        """Return the selected option."""
        return self.entity_description.value(self.status)

    async def async_select_option(self, option: str) -> None:
        """Change the option."""
        await self._command(
            self.entity_description.key,
            self.entity_description.select(self.coordinator.robot, option),
        )


class ViomiMapSelect(ViomiEntity, SelectEntity):
    """The saved map in use, for robots that keep one per floor."""

    _attr_translation_key = "active_map"
    _attr_entity_category = EntityCategory.CONFIG

    def __init__(self, coordinator: ViomiCoordinator) -> None:
        """Set up the select."""
        super().__init__(coordinator, "active_map")

    def _names(self) -> dict[str, int]:
        names: dict[str, int] = {}
        for saved in self.coordinator.data.maps:
            name = (
                saved.name if saved.name not in names else f"{saved.name} ({saved.id})"
            )
            names[name] = saved.id
        return names

    @property
    def options(self) -> list[str]:
        """Return the names of the saved maps."""
        return list(self._names())

    @property
    def current_option(self) -> str | None:
        """Return the map in use."""
        current = next(
            (saved.id for saved in self.coordinator.data.maps if saved.current), None
        )
        if current is None:
            return None
        return next(
            (name for name, map_id in self._names().items() if map_id == current), None
        )

    async def async_select_option(self, option: str) -> None:
        """Switch to another map."""
        if (map_id := self._names().get(option)) is None:
            raise ServiceValidationError(
                translation_domain=DOMAIN,
                translation_key="unknown_map",
                translation_placeholders={"map": option},
            )
        self.coordinator.poll_slow_data_soon()
        await self._command("set_map", self.coordinator.robot.set_map(map_id))
