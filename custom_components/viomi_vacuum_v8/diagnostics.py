"""Diagnostics: what the robot reports, and the map state, without secrets."""

from __future__ import annotations

from dataclasses import asdict
from typing import Any

from homeassistant.components.diagnostics import async_redact_data
from homeassistant.const import CONF_HOST, CONF_TOKEN
from homeassistant.core import HomeAssistant

from .const import CONF_CLOUD, CONF_MAC
from .coordinator import ViomiConfigEntry

TO_REDACT = {
    CONF_HOST,
    CONF_TOKEN,
    CONF_MAC,
    CONF_CLOUD,
    "token",
    "mac",
    "bssid",
    "ssid",
    "localIp",
    "gw",
    "mask",
    "session",
    "owner_id",
    "uid",
}


async def async_get_config_entry_diagnostics(
    hass: HomeAssistant, entry: ViomiConfigEntry
) -> dict[str, Any]:
    """Return the diagnostics of a config entry."""
    coordinator = entry.runtime_data
    data = coordinator.data
    status = data.status
    robot = coordinator.robot
    result: dict[str, Any] = {
        "entry": {
            "data": async_redact_data(dict(entry.data), TO_REDACT),
            "options": dict(entry.options),
            "cloud_login": CONF_CLOUD in entry.data,
        },
        "info": async_redact_data(coordinator.info, TO_REDACT),
        "capabilities": robot.capabilities.as_dict(),
        "learned_commands": dict(robot.learned),
        "polled_properties": list(robot.properties),
        "raw_status": status.raw,
        "decoded": {
            "activity": status.activity,
            "status": status.status,
            "error": status.error,
            "error_code": status.error_code,
            "notice": status.notice,
            "fan_speed": status.fan_speed,
            "water_grade": status.water_grade,
            "cleaning_mode": status.mop_mode_name,
            "mop_route": status.mop_route,
            "current_map_id": status.current_map_id,
        },
        "consumables_used_hours": data.consumables,
        "do_not_disturb": None
        if data.dnd is None
        else {
            "enabled": data.dnd.enabled,
            "start": data.dnd.start.isoformat(),
            "end": data.dnd.end.isoformat(),
        },
        "maps": [asdict(saved) for saved in data.maps],
        "last_update_success": coordinator.last_update_success,
        "polling": {
            "interval_seconds": coordinator.update_interval.total_seconds()
            if coordinator.update_interval
            else None,
            # 1 s normally, longer while the robot answers slowly.
            "interval_while_working_seconds": coordinator.active_interval,
        },
    }
    manager = coordinator.map_manager
    vmap = manager.map
    result["map"] = {
        "cloud_configured": manager.link is not None,
        "cloud_auth_failed": manager.cloud_auth_failed,
        "cloud_error": manager.cloud_error,
        "map_updated": manager.map_updated,
        "live_position_supported": manager.live_supported,
        "live_path_points": len(manager.live.path),
        "live_robot": asdict(manager.live.robot) if manager.live.robot else None,
        "view": asdict(manager.view),
        "floor_plan": None
        if vmap is None
        else {
            "map_id": vmap.map_id,
            "size": [vmap.width, vmap.height],
            "resolution": vmap.resolution,
            "bounds": [vmap.min_x, vmap.min_y, vmap.max_x, vmap.max_y],
            "rooms": vmap.rooms(),
            "path_points": len(vmap.path),
            "robot": asdict(vmap.robot) if vmap.robot else None,
            "charger": asdict(vmap.charger) if vmap.charger else None,
            "no_go_areas": len(vmap.no_go_areas),
            "virtual_walls": len(vmap.virtual_walls),
            "zones": len(vmap.zones),
        },
    }
    return result
