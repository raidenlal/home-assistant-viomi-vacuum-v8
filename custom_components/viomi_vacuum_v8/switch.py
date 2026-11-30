"""Switches: clean twice, edge cleaning, button lights, do not disturb, remember map."""

from __future__ import annotations

from collections.abc import Callable, Coroutine
from dataclasses import dataclass, replace
from typing import Any

from homeassistant.components.switch import SwitchEntity, SwitchEntityDescription
from homeassistant.const import EntityCategory
from homeassistant.core import HomeAssistant
from homeassistant.exceptions import ServiceValidationError
from homeassistant.helpers.entity_platform import AddConfigEntryEntitiesCallback

from .const import DOMAIN
from .coordinator import ViomiConfigEntry, ViomiCoordinator, ViomiData
from .entity import ViomiEntity

PARALLEL_UPDATES = 1


@dataclass(frozen=True, kw_only=True)
class ViomiSwitchDescription(SwitchEntityDescription):
    """Describes a switch."""

    value: Callable[[ViomiData], bool | None]
    turn: Callable[[ViomiCoordinator, bool], Coroutine[Any, Any, None]]
    available: Callable[[ViomiCoordinator], bool] = lambda coordinator: True


async def _set_edge(coordinator: ViomiCoordinator, on: bool) -> None:
    status = await coordinator.async_fresh_status()
    try:
        await coordinator.robot.set_edge_mode(status, on)
    except ValueError as err:
        raise ServiceValidationError(
            translation_domain=DOMAIN, translation_key="edge_mode_while_cleaning"
        ) from err


async def _set_dnd(coordinator: ViomiCoordinator, on: bool) -> None:
    dnd = coordinator.data.dnd
    if dnd is None:
        raise ServiceValidationError(
            translation_domain=DOMAIN, translation_key="dnd_unknown"
        )
    await coordinator.robot.set_dnd(replace(dnd, enabled=on))
    coordinator.poll_slow_data_soon()


SWITCHES: tuple[ViomiSwitchDescription, ...] = (
    ViomiSwitchDescription(
        key="repeat_cleaning",
        translation_key="repeat_cleaning",
        entity_category=EntityCategory.CONFIG,
        value=lambda data: data.status.repeat_cleaning,
        turn=lambda coordinator, on: coordinator.robot.set_repeat_cleaning(on),
    ),
    ViomiSwitchDescription(
        key="edge_mode",
        translation_key="edge_mode",
        entity_category=EntityCategory.CONFIG,
        value=lambda data: data.status.edge_mode,
        turn=_set_edge,
    ),
    ViomiSwitchDescription(
        key="lights",
        translation_key="lights",
        entity_category=EntityCategory.CONFIG,
        value=lambda data: data.status.lights_on,
        turn=lambda coordinator, on: coordinator.robot.set_lights(on),
        available=lambda coordinator: coordinator.data.status.lights_on is not None,
    ),
    ViomiSwitchDescription(
        key="do_not_disturb",
        translation_key="do_not_disturb",
        entity_category=EntityCategory.CONFIG,
        value=lambda data: data.dnd.enabled if data.dnd else None,
        turn=_set_dnd,
        available=lambda coordinator: coordinator.robot.capabilities.dnd,
    ),
    ViomiSwitchDescription(
        key="remember_map",
        translation_key="remember_map",
        entity_category=EntityCategory.CONFIG,
        entity_registry_enabled_default=False,
        value=lambda data: data.status.remember_map,
        turn=lambda coordinator, on: coordinator.robot.set_remember_map(on),
        available=lambda coordinator: coordinator.data.status.remember_map is not None,
    ),
)


async def async_setup_entry(
    hass: HomeAssistant,
    entry: ViomiConfigEntry,
    async_add_entities: AddConfigEntryEntitiesCallback,
) -> None:
    """Add the switches the robot supports."""
    coordinator = entry.runtime_data
    async_add_entities(
        ViomiSwitch(coordinator, description)
        for description in SWITCHES
        if description.available(coordinator)
    )


class ViomiSwitch(ViomiEntity, SwitchEntity):
    """A switch."""

    entity_description: ViomiSwitchDescription

    def __init__(
        self, coordinator: ViomiCoordinator, description: ViomiSwitchDescription
    ) -> None:
        """Set up the switch."""
        super().__init__(coordinator, description.key)
        self.entity_description = description

    @property
    def is_on(self) -> bool | None:
        """Return the state."""
        return self.entity_description.value(self.coordinator.data)

    async def async_turn_on(self, **kwargs: Any) -> None:
        """Turn on."""
        await self._command(
            self.entity_description.key,
            self.entity_description.turn(self.coordinator, True),
        )

    async def async_turn_off(self, **kwargs: Any) -> None:
        """Turn off."""
        await self._command(
            self.entity_description.key,
            self.entity_description.turn(self.coordinator, False),
        )
