"""Constants: the settings of the integration, and what the robot's numbers mean.

The meanings of the numbers come from three sources, checked against each other:
Valetudo (backend/lib/robots/viomi, it runs on these robots), python-miio
(miio/integrations/viomi/vacuum/viomivacuum.py) and homebridge-xiaomi-roborock-vacuum
(miio/lib/devices/viomivacuum.js). Error 518 was seen on a V8 with an empty battery
on its dock.
"""

from __future__ import annotations

from datetime import timedelta
from enum import IntEnum, StrEnum
from typing import Final

DOMAIN: Final = "viomi_vacuum_v8"
DEFAULT_NAME: Final = "Viomi Vacuum V8"
MANUFACTURER: Final = "Viomi"

CONF_MODEL: Final = "model"
CONF_MAC: Final = "mac"
# What was found out about the robot: capabilities and the commands it reacts to.
CONF_ROBOT: Final = "robot"
CONF_AUTO_MOP_MODE: Final = "auto_mop_mode"
CONF_ROOMS: Final = "rooms"
CONF_CLOUD: Final = "cloud"
CONF_LIVE_INTERVAL: Final = "live_interval"
CONF_CLOUD_INTERVAL: Final = "cloud_interval"
CONF_REQUEST_UPLOAD: Final = "request_upload"

DEFAULT_AUTO_MOP_MODE: Final = True
DEFAULT_LIVE_INTERVAL: Final = 2  # seconds between live positions while cleaning
DEFAULT_CLOUD_INTERVAL: Final = 10  # seconds between cloud maps while cleaning
DEFAULT_REQUEST_UPLOAD: Final = True
MAP_IDLE_INTERVAL: Final = timedelta(minutes=30)

# Poll every second while a job runs, so dashboards follow the robot. When the
# robot answers slowly or not at all, the interval doubles, up to 5 s, and
# halves again after a run of quick answers.
UPDATE_INTERVAL_ACTIVE: Final = timedelta(seconds=1)
MAX_INTERVAL_ACTIVE: Final = timedelta(seconds=5)
SLOW_ANSWER: Final = 1.0  # seconds: a slower answer means the robot is busy
QUICK_ANSWERS_TO_SPEED_UP: Final = 10
UPDATE_INTERVAL_PAUSED: Final = timedelta(seconds=5)
UPDATE_INTERVAL_IDLE: Final = timedelta(seconds=30)
FAST_POLL_AFTER_COMMAND: Final = timedelta(seconds=20)
# Commands that depend on what the robot does read a status this fresh.
FRESH_STATUS_AGE: Final = 2.0  # seconds
REFRESH_COOLDOWN: Final = 1.5  # seconds between polls requested by commands
# Consumables, do-not-disturb hours and saved maps change rarely.
SLOW_POLL_INTERVAL: Final = timedelta(minutes=10)
# Polls that may fail in a row before the entities become unavailable.
TOLERATED_FAILED_UPDATES: Final = 2
# After this long without an answer, look for the robot at another address.
OFFLINE_BEFORE_SEARCH: Final = timedelta(minutes=2)
SEARCH_INTERVAL: Final = timedelta(minutes=10)
MAX_SEARCH_INTERVAL: Final = timedelta(hours=2)
# Polls in a row, over at least this long, where the robot answers the hello
# but ignores the command, before its token is considered changed.
TOKEN_SUSPECT_POLLS: Final = 3
TOKEN_SUSPECT_TIME: Final = timedelta(minutes=2)
# How often what the robot didn't answer at setup is probed again.
REPROBES: Final = 3
# How often a room or a zone can be cleaned in one job.
MAX_REPEATS: Final = 3

# Why a reauthentication was started; a flow started for the token is
# aborted when the robot answers again.
REAUTH_REASON: Final = "reason"
REAUTH_TOKEN: Final = "token"
REAUTH_CLOUD: Final = "cloud"

# Models that speak this protocol. Others are allowed, with a warning.
SUPPORTED_MODELS: Final = frozenset(
    {
        "viomi.vacuum.v6",
        "viomi.vacuum.v7",
        "viomi.vacuum.v8",
        "viomi.vacuum.v9",
        "viomi.vacuum.v10",
        "viomi.vacuum.v13",
    }
)
# What the zeroconf names of these robots start with ("viomi-vacuum-v8_miio<id>").
ZEROCONF_PREFIX: Final = "viomi-vacuum-"


# What the robot's numbers mean


class RunState(IntEnum):
    """Values of the run_state property."""

    IDLE_NOT_DOCKED = 0
    IDLE = 1
    PAUSED = 2
    VACUUMING = 3
    RETURNING = 4
    DOCKED = 5
    VACUUMING_AND_MOPPING = 6
    MOPPING = 7


CLEANING_RUN_STATES = frozenset(
    {RunState.VACUUMING, RunState.VACUUMING_AND_MOPPING, RunState.MOPPING}
)


class Activity(StrEnum):
    """Activities, with the same values as Home Assistant's VacuumActivity."""

    CLEANING = "cleaning"
    DOCKED = "docked"
    IDLE = "idle"
    PAUSED = "paused"
    RETURNING = "returning"
    ERROR = "error"


RUN_STATE_ACTIVITY: dict[int, Activity] = {
    RunState.IDLE_NOT_DOCKED: Activity.IDLE,
    RunState.IDLE: Activity.IDLE,
    RunState.PAUSED: Activity.PAUSED,
    RunState.VACUUMING: Activity.CLEANING,
    RunState.RETURNING: Activity.RETURNING,
    RunState.DOCKED: Activity.DOCKED,
    RunState.VACUUMING_AND_MOPPING: Activity.CLEANING,
    RunState.MOPPING: Activity.CLEANING,
}


class Mode(IntEnum):
    """Values of the mode property: what kind of job runs."""

    NORMAL = 0
    EDGE = 2  # "outline" mode: only along the walls
    ZONE = 3
    SPOT = 4
    REMOTE_CONTROL = 5


class MopMode(IntEnum):
    """Values of is_mop, set with set_mop."""

    VACUUM = 0
    VACUUM_AND_MOP = 1
    MOP = 2


class MovementMode(IntEnum):
    """First parameter of set_mode_withroom."""

    VACUUM = 0
    VACUUM_AND_MOP = 1
    EDGE = 2
    MOP = 3  # mopping with the vacuum motor off


class Operation(IntEnum):
    """Second parameter of set_mode_withroom and set_mode."""

    STOP = 0
    START = 1
    PAUSE = 2
    PAUSE_ZONE = 3  # only with set_mode [3, x]


class BoxType(IntEnum):
    """Values of box_type: which container is inserted."""

    NONE = 0
    DUST_BIN = 1
    WATER_TANK = 2
    TWO_IN_ONE = 3


# Fan speeds by name. The names are the ones the old integration used, so
# automations calling vacuum.set_fan_speed keep working.
FAN_SPEEDS: dict[str, int] = {
    "Silent": 0,
    "Standard": 1,
    "Medium": 2,
    "Turbo": 3,
}

# Water grades, set with set_suction like the fan speed but in another range.
WATER_GRADES: dict[str, int] = {
    "low": 11,
    "medium": 12,
    "high": 13,
}

MOP_MODES: dict[str, MopMode] = {
    "vacuum": MopMode.VACUUM,
    "vacuum_and_mop": MopMode.VACUUM_AND_MOP,
    "mop": MopMode.MOP,
}

# The path of the mop: mop_route, set with set_moproute (python-miio).
MOP_ROUTES: dict[str, int] = {
    "s_shape": 0,
    "y_shape": 1,
}


class RestrictionType(IntEnum):
    """Second field of a set_wall entry (Valetudo)."""

    WALL = 2
    ZONE = 3


# Real errors in err_state: the robot stopped and needs help.
ERRORS: dict[int, str] = {
    500: "lidar_timeout",
    501: "wheels_suspended",
    502: "low_battery",
    503: "dust_bin_missing",
    507: "location_unknown",
    508: "uneven_ground",
    509: "cliff_sensor_error",
    510: "collision_sensor_error",
    511: "cannot_return_to_dock",
    512: "cannot_return_to_dock",
    513: "cannot_navigate",
    514: "stuck",
    515: "charging_error",
    516: "temperature_error",
    518: "low_battery",
    521: "water_tank_missing",
    522: "mop_missing",
    525: "water_tank_empty",
    527: "remove_mop",
    528: "dust_bin_missing",
    529: "mop_and_water_tank_missing",
    530: "mop_and_box_missing",
    531: "box_missing",
    537: "do_not_disturb",
}

# err_state values that are listed above but don't stop the robot.
NON_BLOCKING_ERRORS = frozenset({527})

# err_state values from 2000 up are notices, not errors.
FIRST_NOTICE_CODE = 2000
NOTICES: dict[int, str] = {
    2101: "low_battery_returning",
    2102: "finished_returning",
    2103: "charging",
    2104: "aborted_returning",
    2105: "fully_charged",
    2108: "returning_to_resume",
    2109: "repeat_cleaning",
    2110: "self_check",
}

ERROR_NONE = "none"
ERROR_UNKNOWN = "unknown_error"
ERROR_OPTIONS: list[str] = [ERROR_NONE, *dict.fromkeys(ERRORS.values()), ERROR_UNKNOWN]

STATUS_OPTIONS: list[str] = [
    "idle",
    "paused",
    "vacuuming",
    "vacuuming_and_mopping",
    "mopping",
    "zone_cleaning",
    "spot_cleaning",
    "edge_cleaning",
    "remote_control",
    "returning",
    "low_battery_returning",
    "finished_returning",
    "aborted_returning",
    "docked",
    "charging",
    "fully_charged",
    "error",
]

# Consumables: index in get_consumables and set_consumables, and lifetime in hours.
CONSUMABLES: dict[str, tuple[int, int]] = {
    "main_brush": (0, 360),
    "side_brush": (1, 180),
    "filter": (2, 180),
    "mop": (3, 180),
}
