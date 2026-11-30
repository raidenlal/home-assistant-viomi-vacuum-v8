"""The vacuum entity."""

from __future__ import annotations

import json
import logging
from typing import Any

from homeassistant.components.vacuum import (
    PLATFORM_SCHEMA as VACUUM_PLATFORM_SCHEMA,
    Segment,
    StateVacuumEntity,
    VacuumActivity,
    VacuumEntityFeature,
)
from homeassistant.config_entries import SOURCE_IMPORT
from homeassistant.const import CONF_HOST, CONF_NAME, CONF_TOKEN
from homeassistant.core import HomeAssistant, callback
from homeassistant.data_entry_flow import FlowResultType
from homeassistant.exceptions import ServiceValidationError
from homeassistant.helpers import config_validation as cv, issue_registry as ir
from homeassistant.helpers.entity_platform import AddConfigEntryEntitiesCallback
from homeassistant.helpers.typing import ConfigType, DiscoveryInfoType

from .const import CONF_CLOUD, CONF_ROOMS, DEFAULT_NAME, DOMAIN, ERROR_NONE, FAN_SPEEDS
from .coordinator import ViomiConfigEntry, ViomiCoordinator
from .entity import ViomiEntity
from .robot import find_rooms, parse_rooms

try:  # Home Assistant 2026.9 and later validate with probatio
    import probatio as vol
except ImportError:  # pragma: no cover - older Home Assistant
    import voluptuous as vol  # type: ignore[no-redef]

_LOGGER = logging.getLogger(__name__)

PARALLEL_UPDATES = 1

# The old YAML configuration. It's imported into a config entry once.
PLATFORM_SCHEMA = VACUUM_PLATFORM_SCHEMA.extend(
    {
        vol.Required(CONF_HOST): cv.string,
        vol.Required(CONF_TOKEN): vol.All(cv.string, vol.Length(min=32, max=32)),
        vol.Optional(CONF_NAME, default=DEFAULT_NAME): cv.string,
    },
    extra=vol.ALLOW_EXTRA,
)

_BASE_FEATURES = (
    VacuumEntityFeature.STATE
    | VacuumEntityFeature.START
    | VacuumEntityFeature.PAUSE
    | VacuumEntityFeature.STOP
    | VacuumEntityFeature.RETURN_HOME
    | VacuumEntityFeature.FAN_SPEED
    | VacuumEntityFeature.LOCATE
    | VacuumEntityFeature.SEND_COMMAND
    | VacuumEntityFeature.MAP
)


async def async_setup_platform(
    hass: HomeAssistant,
    config: ConfigType,
    async_add_entities: Any,
    discovery_info: DiscoveryInfoType | None = None,
) -> None:
    """Import the YAML configuration into a config entry."""
    result = await hass.config_entries.flow.async_init(
        DOMAIN,
        context={"source": SOURCE_IMPORT},
        data={
            CONF_HOST: config[CONF_HOST],
            CONF_TOKEN: config[CONF_TOKEN],
            CONF_NAME: config[CONF_NAME],
        },
    )
    imported = result["type"] is FlowResultType.CREATE_ENTRY or (
        result["type"] is FlowResultType.ABORT
        and result["reason"] == "already_configured"
    )
    ir.async_create_issue(
        hass,
        DOMAIN,
        f"deprecated_yaml_{config[CONF_HOST]}",
        is_fixable=False,
        is_persistent=False,
        severity=ir.IssueSeverity.WARNING,
        translation_key="deprecated_yaml"
        if imported
        else "deprecated_yaml_import_failed",
        translation_placeholders={
            "host": config[CONF_HOST],
            "reason": str(result.get("reason", "")),
        },
    )


async def async_setup_entry(
    hass: HomeAssistant,
    entry: ViomiConfigEntry,
    async_add_entities: AddConfigEntryEntitiesCallback,
) -> None:
    """Add the vacuum entity."""
    async_add_entities([ViomiVacuumEntity(entry.runtime_data)])


class ViomiVacuumEntity(ViomiEntity, StateVacuumEntity):
    """The robot itself."""

    _attr_name = None
    _attr_translation_key = "viomi"
    _attr_fan_speed_list = list(FAN_SPEEDS)

    def __init__(self, coordinator: ViomiCoordinator) -> None:
        """Set up the vacuum entity."""
        super().__init__(coordinator, None)
        try:
            self._rooms = parse_rooms(
                coordinator.config_entry.options.get(CONF_ROOMS, "")
            )
        except ValueError:
            _LOGGER.warning("Ignoring the room list, it has an entry without a number")
            self._rooms = {}
        features = _BASE_FEATURES
        if self._rooms or CONF_CLOUD in coordinator.config_entry.data:
            features |= VacuumEntityFeature.CLEAN_AREA
        if coordinator.robot.capabilities.positions:
            features |= VacuumEntityFeature.CLEAN_SPOT
        self._attr_supported_features = features

    @property
    def activity(self) -> VacuumActivity | None:
        """Return what the robot does."""
        activity = self.status.activity
        return None if activity is None else VacuumActivity(activity.value)

    @property
    def fan_speed(self) -> str | None:
        """Return the fan speed."""
        return self.status.fan_speed

    @property
    def extra_state_attributes(self) -> dict[str, Any]:
        """Return the detailed status in words instead of codes."""
        status = self.status
        attributes: dict[str, Any] = {
            "status": status.status,
            "error": status.error,
            "cleaned_area": status.cleaned_area,
            "cleaning_time": status.cleaning_time,
        }
        if status.error != ERROR_NONE:
            attributes["error_code"] = status.error_code
        return attributes

    async def async_added_to_hass(self) -> None:
        """Check whether the rooms still match the area mapping, now and on new maps."""
        await super().async_added_to_hass()
        self._async_check_segments()
        self.async_on_remove(
            self.coordinator.map_manager.async_add_listener(self._async_check_segments)
        )

    @callback
    def async_entity_id_changed(self, old_entity_id: str) -> None:
        """Opt in to in-place entity ID changes (Home Assistant 2026.11+)."""
        super().async_entity_id_changed(old_entity_id)

    # Rooms

    def _known_rooms(self) -> dict[int, str]:
        """Return the rooms of the cloud map, else the rooms of the options."""
        return self.coordinator.map_manager.rooms() or self._rooms

    @callback
    def _async_check_segments(self) -> None:
        if not self.supported_features & VacuumEntityFeature.CLEAN_AREA:
            return
        if self.registry_entry is None or not (segments := self._segments()):
            return
        if (last_seen := self.last_seen_segments) is None:
            return
        # Renamed rooms keep their mapping; added or removed rooms need a new one.
        if {segment.id for segment in last_seen} != {
            segment.id for segment in segments
        }:
            self.async_create_segments_issue()
        elif hasattr(self, "async_delete_segments_issue"):  # 2026.12+
            self.async_delete_segments_issue()

    def _segments(self) -> list[Segment]:
        return [
            Segment(id=str(room), name=name)
            for room, name in self._known_rooms().items()
        ]

    async def async_get_segments(self) -> list[Segment]:
        """Return the rooms the robot knows."""
        return self._segments()

    async def async_clean_segments(self, segment_ids: list[str], **kwargs: Any) -> None:
        """Clean the rooms that belong to the requested areas."""
        await self.async_clean_segment(list(segment_ids))

    def _resolve_rooms(self, values: list[int | str]) -> list[int]:
        """Return the IDs of rooms given by ID or name."""
        rooms = self._known_rooms()
        try:
            return find_rooms(rooms, values)
        except ValueError as err:
            raise ServiceValidationError(
                translation_domain=DOMAIN,
                translation_key="unknown_room",
                translation_placeholders={
                    "room": str(err),
                    "rooms": ", ".join(rooms.values()) or "-",
                },
            ) from err

    def _map_id(self) -> int:
        """Return the ID of the map in use, as rename_room needs it."""
        vmap = self.coordinator.map_manager.map
        if vmap is not None and vmap.map_id:
            return vmap.map_id
        if (map_id := self.status.current_map_id) is not None:
            return map_id
        raise ServiceValidationError(
            translation_domain=DOMAIN, translation_key="map_id_unknown"
        )

    # Standard actions

    async def async_start(self) -> None:
        """Start cleaning, or resume after a pause."""
        status = await self.coordinator.async_fresh_status()
        await self._command("start", self.coordinator.robot.start(status))

    async def async_pause(self) -> None:
        """Pause cleaning."""
        status = await self.coordinator.async_fresh_status()
        await self._command("pause", self.coordinator.robot.pause(status))

    async def async_stop(self, **kwargs: Any) -> None:
        """Stop where the robot is."""
        status = await self.coordinator.async_fresh_status()
        await self._command("stop", self.coordinator.robot.stop(status))

    async def async_return_to_base(self, **kwargs: Any) -> None:
        """Send the robot to its dock."""
        status = await self.coordinator.async_fresh_status()
        if status.is_docked:
            _LOGGER.debug("%s is already docked", self.entity_id)
            return
        await self._command(
            "return_to_base", self.coordinator.robot.return_to_dock(status)
        )

    async def async_clean_spot(self, **kwargs: Any) -> None:
        """Clean around where the robot stands."""

        async def _spot() -> None:
            positions = await self.coordinator.robot.positions()
            if not positions:
                raise ServiceValidationError(
                    translation_domain=DOMAIN, translation_key="position_unknown"
                )
            x, y, _heading = positions[-1]
            await self.coordinator.robot.clean_point(x, y)

        await self._command("clean_spot", _spot())

    async def async_locate(self, **kwargs: Any) -> None:
        """Let the robot say where it is."""
        await self._command("locate", self.coordinator.robot.locate())

    async def async_set_fan_speed(self, fan_speed: str, **kwargs: Any) -> None:
        """Set the fan speed by name, case-insensitive, or by its number 0-3."""
        name = _match_fan_speed(fan_speed)
        if name is None:
            raise ServiceValidationError(
                translation_domain=DOMAIN,
                translation_key="invalid_fan_speed",
                translation_placeholders={
                    "fan_speed": str(fan_speed),
                    "fan_speeds": ", ".join(FAN_SPEEDS),
                },
            )
        await self._command("set_fan_speed", self.coordinator.robot.set_fan_speed(name))

    async def async_send_command(
        self,
        command: str,
        params: dict[str, Any] | list[Any] | None = None,
        **kwargs: Any,
    ) -> None:
        """Send a raw miIO command."""
        await self._command(
            command, self.coordinator.robot.raw(command, _fix_params(params))
        )

    # Actions of this integration

    async def async_clean_zone(self, zone: list[list[float]], repeats: int = 1) -> None:
        """Clean rectangles."""
        await self._command(
            "clean_zone", self.coordinator.robot.clean_zones(zone, repeats)
        )

    async def async_clean_area(self, area: list[list[float]], repeats: int = 1) -> None:
        """Clean areas given by 4 corners."""
        await self._command(
            "clean_area", self.coordinator.robot.clean_polygons(area, repeats)
        )

    async def async_clean_point(self, point: list[float]) -> None:
        """Clean around one point."""
        x, y = point
        await self._command("clean_point", self.coordinator.robot.clean_point(x, y))

    async def async_clean_segment(
        self, segments: list[int | str], repeats: int = 1
    ) -> None:
        """Clean rooms by their ID or name, each one up to 3 times."""
        rooms = self._resolve_rooms(segments)
        status = await self.coordinator.async_fresh_status()
        await self._command(
            "clean_segment",
            self.coordinator.robot.clean_segments(status, rooms, repeats),
        )

    async def async_rename_room(self, room: int | str, name: str) -> None:
        """Rename a room of the map in use."""
        (room_id,) = self._resolve_rooms([room])
        map_id = self._map_id()
        await self._command(
            "rename_room",
            self.coordinator.robot.rename_rooms(map_id, {room_id: name.strip()}),
        )

    async def async_set_restrictions(
        self,
        walls: list[list[float]] | None = None,
        zones: list[list[float]] | None = None,
    ) -> None:
        """Replace all virtual walls and no-go zones."""
        await self._command(
            "set_restrictions",
            self.coordinator.robot.set_restrictions(walls or [], zones or []),
        )

    async def async_raw_command(
        self, command: str, params: Any = None
    ) -> dict[str, Any]:
        """Send a raw miIO command and return what the robot answers."""
        result: dict[str, Any] = {}

        async def _send() -> None:
            result["result"] = await self.coordinator.robot.raw(command, params)

        await self._command(command, _send())
        return result


def _match_fan_speed(fan_speed: str) -> str | None:
    for name, number in FAN_SPEEDS.items():
        if str(fan_speed).strip().lower() in (name.lower(), str(number)):
            return name
    return None


def _fix_params(params: dict[str, Any] | list[Any] | None) -> Any:
    """Accept params given as one JSON string, like the old version did."""
    if isinstance(params, list) and len(params) == 1 and isinstance(params[0], str):
        text = params[0].strip()
        if text.startswith(("[", "{")):
            try:
                return json.loads(text)
            except ValueError:
                return params
        if text.lstrip("-").isdigit():
            return [int(text)]
    return params
