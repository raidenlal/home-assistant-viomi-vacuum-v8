"""The Viomi Vacuum V8 integration: setup, and the actions it adds.

Setup: connect to the robot and poll it once (coordinator.py), then add the
entities. AGENTS.md in the repository explains the design.
"""

from __future__ import annotations

import json
import logging
from typing import Any

from homeassistant.components.vacuum import DOMAIN as VACUUM_DOMAIN
from homeassistant.const import Platform
from homeassistant.core import HomeAssistant, SupportsResponse
from homeassistant.helpers import (
    config_validation as cv,
    entity_registry as er,
    service,
)
from homeassistant.helpers.typing import ConfigType, VolDictType

from .cloud import ViomiCloudLink
from .const import DOMAIN, MAX_REPEATS
from .coordinator import ViomiConfigEntry, ViomiCoordinator

try:  # Home Assistant 2026.9 and later validate with probatio
    import probatio as vol
except ImportError:  # pragma: no cover - older Home Assistant
    import voluptuous as vol  # type: ignore[no-redef]

_LOGGER = logging.getLogger(__name__)

PLATFORMS: list[Platform] = [
    Platform.BINARY_SENSOR,
    Platform.BUTTON,
    Platform.CAMERA,
    Platform.NUMBER,
    Platform.SELECT,
    Platform.SENSOR,
    Platform.SWITCH,
    Platform.TIME,
    Platform.VACUUM,
]

CONFIG_SCHEMA = cv.config_entry_only_config_schema(DOMAIN)


async def async_setup(hass: HomeAssistant, config: ConfigType) -> bool:
    """Register the actions, once for all robots. Each calls a vacuum method."""
    for name, method, schema in _ACTIONS:
        service.async_register_platform_entity_service(
            hass,
            DOMAIN,
            name,
            entity_domain=VACUUM_DOMAIN,
            func=method,
            schema=schema,
        )
    service.async_register_platform_entity_service(
        hass,
        DOMAIN,
        "raw_command",
        entity_domain=VACUUM_DOMAIN,
        func="async_raw_command",
        schema=_RAW_SCHEMA,
        supports_response=SupportsResponse.OPTIONAL,
    )
    return True


async def async_setup_entry(hass: HomeAssistant, entry: ViomiConfigEntry) -> bool:
    """Connect to the robot and set up its entities."""
    coordinator = ViomiCoordinator(hass, entry, ViomiCloudLink.from_entry(hass, entry))
    await coordinator.async_connect()
    await coordinator.async_config_entry_first_refresh()
    _migrate_yaml_entities(hass, entry, coordinator)
    entry.runtime_data = coordinator
    await hass.config_entries.async_forward_entry_setups(entry, PLATFORMS)
    coordinator.map_manager.async_start()
    return True


async def async_unload_entry(hass: HomeAssistant, entry: ViomiConfigEntry) -> bool:
    """Unload the entities."""
    return await hass.config_entries.async_unload_platforms(entry, PLATFORMS)


def _migrate_yaml_entities(
    hass: HomeAssistant, entry: ViomiConfigEntry, coordinator: ViomiCoordinator
) -> None:
    """Keep the entity ID of the battery sensor of the YAML version.

    That sensor used "<name>_battery" as unique ID. Rename it to the new
    scheme, so the new sensor takes over its entity ID and settings.
    """
    registry = er.async_get(hass)
    old_unique_id = f"{entry.title}_battery"
    new_unique_id = f"{coordinator.unique_id}_battery"
    old_entity_id = registry.async_get_entity_id(Platform.SENSOR, DOMAIN, old_unique_id)
    if old_entity_id is None or registry.async_get_entity_id(
        Platform.SENSOR, DOMAIN, new_unique_id
    ):
        return
    _LOGGER.info("Taking over %s from the YAML configuration", old_entity_id)
    registry.async_update_entity(old_entity_id, new_unique_id=new_unique_id)


# The actions: fields as in services.yaml, texts in translations/en.json.


def _json(value: Any) -> Any:
    """Accept JSON text where a list is expected, like the old text fields."""
    if isinstance(value, str):
        try:
            return json.loads(value)
        except ValueError as err:
            raise vol.Invalid(f"Invalid JSON: {value}") from err
    return value


def _room(value: Any) -> int | str:
    """Accept a room ID or a room name."""
    if isinstance(value, bool):
        raise vol.Invalid("A room is an ID or a name")
    if isinstance(value, int):
        return value
    if isinstance(value, float) and value.is_integer():
        return int(value)
    text = str(value).strip()
    if not text:
        raise vol.Invalid("A room is an ID or a name")
    return int(text) if text.isdigit() else text


def _rooms(value: Any) -> list[int | str]:
    """Accept one room, a list of rooms, JSON, or rooms separated by commas."""
    if isinstance(value, str):
        text = value.strip()
        if text.startswith("["):
            value = _json(text)
        elif "," in text:
            value = [part for part in text.split(",") if part.strip()]
    rooms = (
        [_room(item) for item in value] if isinstance(value, list) else [_room(value)]
    )
    if not rooms:
        raise vol.Invalid("No rooms given")
    return rooms


_REPEATS = vol.All(vol.Coerce(int), vol.Clamp(min=1, max=MAX_REPEATS))
_ZONES = vol.All(_json, list, [vol.ExactSequence([vol.Coerce(float)] * 4)])
_AREAS = vol.All(_json, list, [vol.ExactSequence([vol.Coerce(float)] * 8)])
_ZONE_SCHEMA: VolDictType = {
    vol.Required("zone"): _ZONES,
    vol.Optional("repeats", default=1): _REPEATS,
}
_POINT_SCHEMA: VolDictType = {
    vol.Required("point"): vol.All(
        _json, vol.ExactSequence([vol.Coerce(float), vol.Coerce(float)])
    ),
}
_RAW_SCHEMA: VolDictType = {
    vol.Required("command"): cv.string,
    vol.Optional("params"): vol.All(_json, vol.Any(dict, list)),
}

# Action, vacuum method, schema. The xiaomi_* names are those of the old version.
_ACTIONS: tuple[tuple[str, str, VolDictType], ...] = (
    ("clean_zone", "async_clean_zone", _ZONE_SCHEMA),
    (
        "clean_area",
        "async_clean_area",
        {
            vol.Required("area"): _AREAS,
            vol.Optional("repeats", default=1): _REPEATS,
        },
    ),
    ("clean_point", "async_clean_point", _POINT_SCHEMA),
    (
        "clean_segment",
        "async_clean_segment",
        {
            vol.Required("segments"): _rooms,
            vol.Optional("repeats", default=1): _REPEATS,
        },
    ),
    (
        "rename_room",
        "async_rename_room",
        {
            vol.Required("room"): _room,
            vol.Required("name"): vol.All(
                cv.string, vol.Strip, vol.Length(min=1, max=30)
            ),
        },
    ),
    (
        "set_restrictions",
        "async_set_restrictions",
        {
            vol.Optional("walls", default=[]): _ZONES,
            vol.Optional("zones", default=[]): _AREAS,
        },
    ),
    ("xiaomi_clean_zone", "async_clean_zone", _ZONE_SCHEMA),
    ("xiaomi_clean_point", "async_clean_point", _POINT_SCHEMA),
)
