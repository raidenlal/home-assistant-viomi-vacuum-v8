"""The robot: what it reports (decoded), and the commands it takes.

The numbers and their names are in const.py. The command formats follow
Valetudo, python-miio and homebridge. Where they disagree (pause, stop, dock),
the robot is checked after the command and the next known variant is tried
when it didn't react; the variant that worked is used first from then on.

This module has no Home Assistant imports, so it can be tested on its own.
"""

from __future__ import annotations

import asyncio
from collections.abc import Callable, Coroutine, Iterable, Sequence
from dataclasses import asdict, dataclass
import datetime as dt
import logging
import math
import time
from typing import Any

from .const import (
    CLEANING_RUN_STATES,
    CONSUMABLES,
    ERROR_NONE,
    ERROR_UNKNOWN,
    ERRORS,
    FAN_SPEEDS,
    FIRST_NOTICE_CODE,
    MAX_REPEATS,
    MOP_MODES,
    MOP_ROUTES,
    NON_BLOCKING_ERRORS,
    NOTICES,
    RUN_STATE_ACTIVITY,
    WATER_GRADES,
    Activity,
    BoxType,
    Mode,
    MopMode,
    MovementMode,
    Operation,
    RestrictionType,
    RunState,
)
from .miio import (
    RECOVERABLE_ERRORS,
    MiioClient,
    MiioDeviceError,
    MiioError,
    MiioProtocolError,
)

_LOGGER = logging.getLogger(__name__)

# What the robot reports

# The properties polled every update. This is the exact list the integration
# always requested, so robots that answered it before keep answering it.
STATUS_PROPERTIES: tuple[str, ...] = (
    "run_state",
    "mode",
    "err_state",
    "battary_life",
    "box_type",
    "mop_type",
    "s_time",
    "s_area",
    "suction_grade",
    "water_grade",
    "remember_map",
    "has_map",
    "is_mop",
    "has_newmap",
    "hw_info",
    "sw_info",
    "start_time",
    "order_time",
    "v_state",
    "zone_data",
    "repeat_state",
    "light_state",
    "is_charge",
    "is_work",
)
# The properties every Viomi robot answers (the ones Valetudo polls). They are
# the start of STATUS_PROPERTIES, and the fallback for robots that refuse those.
CORE_PROPERTIES: tuple[str, ...] = STATUS_PROPERTIES[:14]
# Properties not every firmware has. Probed once, then polled with the rest.
OPTIONAL_PROPERTIES: tuple[str, ...] = ("mop_route", "cur_mapid")

ACTIVE_RUN_STATES = frozenset(
    {*CLEANING_RUN_STATES, RunState.PAUSED, RunState.RETURNING}
)

_STATUS_BY_RUN_STATE = {
    RunState.VACUUMING: "vacuuming",
    RunState.VACUUMING_AND_MOPPING: "vacuuming_and_mopping",
    RunState.MOPPING: "mopping",
}
_STATUS_BY_MODE = {
    Mode.REMOTE_CONTROL: "remote_control",
    Mode.ZONE: "zone_cleaning",
    Mode.SPOT: "spot_cleaning",
    Mode.EDGE: "edge_cleaning",
}
_RETURNING_NOTICES = frozenset(
    {"low_battery_returning", "finished_returning", "aborted_returning"}
)

# x, y in meters from the dock, heading in radians (None if unknown).
type Position = tuple[float, float, float | None]


def _to_int(value: Any) -> int | None:
    """Return a number the robot sent (maybe as text) as int, None if it's none."""
    if isinstance(value, bool):
        return int(value)
    try:
        number = float(value)
    except TypeError, ValueError:
        return None
    if not math.isfinite(number):
        return None
    return int(number)


def _to_float(value: Any) -> float | None:
    try:
        number = float(value)
    except TypeError, ValueError:
        return None
    return number if math.isfinite(number) else None


def _name_for(value: int | None, names: dict[str, Any]) -> str | None:
    for name, code in names.items():
        if code == value:
            return name
    return None


@dataclass(frozen=True, slots=True)
class ViomiStatus:
    """One answer to get_prop, decoded."""

    raw: dict[str, Any]

    @classmethod
    def from_values(
        cls, values: Any, properties: Sequence[str] = STATUS_PROPERTIES
    ) -> ViomiStatus:
        """Pair the polled values with the property names."""
        if not isinstance(values, list) or len(values) != len(properties):
            raise MiioProtocolError(f"Unexpected answer to get_prop: {values!r}")
        return cls(dict(zip(properties, values, strict=True)))

    def _int(self, key: str) -> int | None:
        return _to_int(self.raw.get(key))

    def _flag(self, key: str) -> bool | None:
        value = self._int(key)
        return None if value is None else value != 0

    @property
    def run_state(self) -> int | None:
        """Return the raw run state."""
        return self._int("run_state")

    @property
    def mode(self) -> int | None:
        """Return the job mode (normal, edge, zone, spot, remote control)."""
        return self._int("mode")

    @property
    def error_code(self) -> int:
        """Return err_state, 0 when there is nothing to report."""
        return self._int("err_state") or 0

    @property
    def battery(self) -> int | None:
        """Return the battery level in percent, None if it makes no sense."""
        value = self._int("battary_life")
        if value is None or value < 0:
            return None
        return min(value, 100)

    @property
    def box_type(self) -> int | None:
        """Return which container is inserted."""
        return self._int("box_type")

    @property
    def mop_attached(self) -> bool | None:
        """Return whether the mop is attached."""
        return self._flag("mop_type")

    @property
    def dust_bin_installed(self) -> bool | None:
        """Return whether a container with a dust bin is inserted."""
        box = self.box_type
        return None if box is None else box in (BoxType.DUST_BIN, BoxType.TWO_IN_ONE)

    @property
    def water_tank_installed(self) -> bool | None:
        """Return whether a container with a water tank is inserted."""
        box = self.box_type
        return None if box is None else box in (BoxType.WATER_TANK, BoxType.TWO_IN_ONE)

    @property
    def mop_mode(self) -> int | None:
        """Return the cleaning mode: vacuum, vacuum and mop, or mop."""
        return self._int("is_mop")

    @property
    def mop_mode_name(self) -> str | None:
        """Return the cleaning mode by name."""
        return _name_for(self.mop_mode, MOP_MODES)

    @property
    def fan_speed(self) -> str | None:
        """Return the fan speed by name."""
        return _name_for(self._int("suction_grade"), FAN_SPEEDS)

    @property
    def water_grade(self) -> str | None:
        """Return the water grade by name."""
        return _name_for(self._int("water_grade"), WATER_GRADES)

    @property
    def mop_route(self) -> str | None:
        """Return the mop route by name, on robots that report it."""
        return _name_for(self._int("mop_route"), MOP_ROUTES)

    @property
    def current_map_id(self) -> int | None:
        """Return the ID of the map in use, on robots that report it."""
        value = self._int("cur_mapid")
        return value if value else None

    @property
    def cleaning_time(self) -> int | None:
        """Return the duration of the current or last job in minutes."""
        value = self._int("s_time")
        return None if value is None or value < 0 else value

    @property
    def cleaned_area(self) -> float | None:
        """Return the area of the current or last job in square meters."""
        value = _to_float(self.raw.get("s_area"))
        return None if value is None or value < 0 else value

    @property
    def volume(self) -> int | None:
        """Return the voice volume, 0 to 10."""
        value = self._int("v_state")
        return None if value is None else max(0, min(value, 10))

    @property
    def repeat_cleaning(self) -> bool | None:
        """Return whether every job is cleaned twice."""
        return self._flag("repeat_state")

    @property
    def remember_map(self) -> bool | None:
        """Return whether the robot keeps its map between jobs."""
        return self._flag("remember_map")

    @property
    def lights_on(self) -> bool | None:
        """Return whether the button lights are on."""
        return self._flag("light_state")

    @property
    def edge_mode(self) -> bool | None:
        """Return whether the next job only cleans along the walls."""
        mode = self.mode
        return None if mode is None else mode == Mode.EDGE

    @property
    def hw_version(self) -> str | None:
        """Return the hardware version."""
        value = self.raw.get("hw_info")
        return str(value) if value not in (None, "") else None

    @property
    def sw_version(self) -> str | None:
        """Return the firmware version."""
        value = self.raw.get("sw_info")
        return str(value) if value not in (None, "") else None

    @property
    def error(self) -> str:
        """Return the error as a key of ERRORS, or none or unknown."""
        code = self.error_code
        if code <= 0 or code >= FIRST_NOTICE_CODE:
            return ERROR_NONE
        return ERRORS.get(code, ERROR_UNKNOWN)

    @property
    def notice(self) -> str | None:
        """Return the notice in err_state, like charging or fully charged."""
        code = self.error_code
        return NOTICES.get(code) if code >= FIRST_NOTICE_CODE else None

    @property
    def has_blocking_error(self) -> bool:
        """Return whether the robot stopped because of an error.

        Only documented errors count, like Valetudo does: an unknown code is
        shown and logged, but doesn't put the robot into the error state.
        """
        code = self.error_code
        return code in ERRORS and code not in NON_BLOCKING_ERRORS

    @property
    def activity(self) -> Activity | None:
        """Return the activity, as Home Assistant knows it."""
        if self.has_blocking_error:
            return Activity.ERROR
        run_state = self.run_state
        return None if run_state is None else RUN_STATE_ACTIVITY.get(run_state)

    @property
    def is_cleaning(self) -> bool:
        """Return whether the robot cleans right now."""
        return self.run_state in CLEANING_RUN_STATES

    @property
    def is_active(self) -> bool:
        """Return whether a job runs, so the state changes quickly."""
        return self.run_state in ACTIVE_RUN_STATES

    @property
    def is_working(self) -> bool:
        """Return whether the robot cleans or drives back to the dock."""
        return self.is_cleaning or self.run_state == RunState.RETURNING

    @property
    def is_docked(self) -> bool:
        """Return whether the robot sits on its dock."""
        return self.run_state == RunState.DOCKED

    @property
    def charging(self) -> bool | None:
        """Return whether the battery is charging.

        is_charge can't be trusted (it reads 0 at 100 % too), so this follows
        Valetudo: docked and not full means charging.
        """
        if self.run_state is None:
            return None
        battery = self.battery
        return self.is_docked and (battery is None or battery < 100)

    @property
    def status(self) -> str | None:
        """Return a detailed status, one of codes.STATUS_OPTIONS, or None."""
        if self.has_blocking_error:
            return "error"
        run_state = self.run_state
        notice = self.notice
        if run_state == RunState.DOCKED:
            if self.battery == 100 or notice == "fully_charged":
                return "fully_charged"
            return "charging"
        if run_state == RunState.RETURNING:
            return notice if notice in _RETURNING_NOTICES else "returning"
        if run_state in CLEANING_RUN_STATES:
            mode = self.mode
            if mode in _STATUS_BY_MODE:
                return _STATUS_BY_MODE[Mode(mode)]
            return _STATUS_BY_RUN_STATE[RunState(run_state)]
        if run_state == RunState.PAUSED:
            return "paused"
        if run_state in (RunState.IDLE, RunState.IDLE_NOT_DOCKED):
            return "idle"
        return None

    @property
    def movement_mode(self) -> MovementMode:
        """Return the first parameter for set_mode_withroom."""
        mop_mode = self.mop_mode
        if mop_mode == MopMode.VACUUM_AND_MOP:
            return MovementMode.VACUUM_AND_MOP
        if mop_mode == MopMode.MOP:
            return MovementMode.MOP
        if self.mode == Mode.EDGE:
            return MovementMode.EDGE
        return MovementMode.VACUUM


@dataclass(frozen=True, slots=True)
class Dnd:
    """Do-not-disturb hours: no automatic jobs and no voice."""

    enabled: bool
    start: dt.time
    end: dt.time


@dataclass(frozen=True, slots=True)
class MapInfo:
    """A saved map, for robots that keep several (one per floor)."""

    id: int
    name: str
    current: bool


@dataclass(frozen=True, slots=True)
class Capabilities:
    """What this robot answers, found out at setup."""

    consumables: bool = False
    dnd: bool = False
    maps: bool = False
    positions: bool = False
    mop_route: bool = False
    current_map_id: bool = False

    def as_dict(self) -> dict[str, bool]:
        """Return the capabilities, to store them and for diagnostics."""
        return asdict(self)

    @classmethod
    def from_dict(cls, data: Any) -> Capabilities:
        """Restore stored capabilities; unknown keys are ignored."""
        if not isinstance(data, dict):
            return cls()
        names = cls.__dataclass_fields__
        return cls(
            **{name: bool(value) for name, value in data.items() if name in names}
        )

    def merged(self, other: Capabilities) -> Capabilities:
        """Return what either of both found: an answer once seen stays known."""
        mine, theirs = self.as_dict(), other.as_dict()
        return Capabilities(**{name: mine[name] or theirs[name] for name in mine})


def parse_positions(answer: Any) -> list[Position]:
    """Parse get_curpos: x, y, heading, update counter, repeated.

    Older firmware answers "a|b|x|y|c|heading|d" strings instead. Raises
    ValueError for answers in another format.
    """
    if isinstance(answer, dict):
        answer = answer.get("result", answer.get("pos"))
    if not isinstance(answer, list):
        raise ValueError(f"Unexpected get_curpos answer: {answer!r}")
    values: list[float] = []
    try:
        for item in answer:
            if isinstance(item, str) and "|" in item:
                parts = [float(part) for part in item.split("|")]
                if len(parts) < 6:
                    raise ValueError(f"Unexpected get_curpos answer: {answer!r}")
                values += [parts[2], parts[3], parts[5], 0.0]
            elif isinstance(item, bool) or item is None:
                raise ValueError(f"Unexpected get_curpos answer: {answer!r}")
            else:
                values.append(float(item))
    except TypeError as err:  # a list or an object where a number belongs
        raise ValueError(f"Unexpected get_curpos answer: {answer!r}") from err
    if len(values) % 4:
        raise ValueError(f"Unexpected get_curpos answer: {answer!r}")
    positions: list[Position] = []
    for index in range(0, len(values), 4):
        x, y, phi = values[index : index + 3]
        if not (math.isfinite(x) and math.isfinite(y)) or abs(x) > 100 or abs(y) > 100:
            raise ValueError(f"Implausible position in get_curpos: {answer!r}")
        positions.append((x, y, phi if math.isfinite(phi) else None))
    return positions


def parse_dnd(answer: Any) -> Dnd:
    """Parse get_notdisturb: enabled, start hour, start minute, end hour, end minute."""
    if not isinstance(answer, list) or len(answer) < 5:
        raise ValueError(f"Unexpected get_notdisturb answer: {answer!r}")
    numbers = [number for value in answer[:5] if (number := _to_int(value)) is not None]
    if len(numbers) < 5:
        raise ValueError(f"Unexpected get_notdisturb answer: {answer!r}")
    enabled, start_hour, start_minute, end_hour, end_minute = numbers
    try:
        return Dnd(
            enabled != 0,
            dt.time(start_hour % 24, start_minute % 60),
            dt.time(end_hour % 24, end_minute % 60),
        )
    except ValueError as err:
        raise ValueError(f"Unexpected get_notdisturb answer: {answer!r}") from err


def parse_maps(answer: Any) -> list[MapInfo]:
    """Parse get_map: [{"name": ..., "id": ..., "cur": ...}, ...]."""
    if not isinstance(answer, list):
        raise ValueError(f"Unexpected get_map answer: {answer!r}")
    maps: list[MapInfo] = []
    for item in answer:
        if not isinstance(item, dict) or (map_id := _to_int(item.get("id"))) is None:
            continue
        name = str(item.get("name") or f"Map {len(maps) + 1}")
        maps.append(MapInfo(map_id, name, bool(item.get("cur"))))
    return maps


# Commands

# Seconds a robot gets to start a job before an idle status ends the job.
_JOB_START_TIME = 30.0

# One command: method and parameters. A variant is a list of them.
Step = tuple[str, Any]
Spawn = Callable[[Coroutine[Any, Any, None]], "asyncio.Task[None]"]


@dataclass(frozen=True, slots=True)
class _Job:
    """The last job started from Home Assistant, to resume it after a pause."""

    kind: str  # all, segments, zone or spot
    segments: tuple[int, ...] = ()
    point: tuple[float, float] | None = None


def _coordinate(value: float) -> str:
    return f"{value:.4f}"


class ViomiRobot:
    """Commands for one robot.

    spawn runs a background task (the checks after commands); without it the
    commands are only sent. on_status receives every status read while
    checking, so the caller can show it right away. on_learned receives the
    command variants that worked, so the caller can keep them.
    """

    verify_seconds = 8.0
    verify_poll = 1.0
    step_pause = 1.0

    def __init__(
        self,
        client: MiioClient,
        *,
        spawn: Spawn | None = None,
        on_status: Callable[[ViomiStatus], None] | None = None,
        on_learned: Callable[[dict[str, int]], None] | None = None,
    ) -> None:
        """Use the given miIO client."""
        self.client = client
        self.spawn = spawn
        self.on_status = on_status
        self.on_learned = on_learned
        self.capabilities = Capabilities()
        self.learned: dict[str, int] = {}
        self._job: _Job | None = None
        self._job_at = 0.0
        self._properties: tuple[str, ...] = STATUS_PROPERTIES
        self._refusals = 0
        self._shortened = False  # the robot refused a longer list before
        self._answered: tuple[str, ...] | None = None  # the list it answered last
        self._check: asyncio.Task[None] | None = None

    @property
    def properties(self) -> tuple[str, ...]:
        """Return the properties polled for the status."""
        return self._properties

    def observe(self, status: ViomiStatus) -> None:
        """Forget the last job once the robot is done with it.

        A job started later from the app must not be resumed with its rooms.
        The robot needs a moment to start, so a new job is kept for a while.
        """
        if (
            self._job is not None
            and not status.is_active
            and time.monotonic() - self._job_at > _JOB_START_TIME
        ):
            self._job = None

    def _set_job(self, job: _Job) -> None:
        self._job = job
        self._job_at = time.monotonic()

    # Reading

    async def status(self) -> ViomiStatus:
        """Poll the status properties.

        A robot that refuses the list is polled for a shorter one from then
        on: without the optional properties, then only the basic ones. A list
        it answered before needs two refusals in a row (one may be a glitch),
        and a busy robot doesn't count as refusing.
        """
        properties = self._properties
        try:
            status = ViomiStatus.from_values(
                await self.client.send("get_prop", list(properties)), properties
            )
        except (MiioDeviceError, MiioProtocolError) as err:
            if isinstance(err, MiioDeviceError) and err.code in RECOVERABLE_ERRORS:
                raise
            if len(properties) > len(STATUS_PROPERTIES):
                shorter = STATUS_PROPERTIES
            elif len(properties) > len(CORE_PROPERTIES):
                shorter = CORE_PROPERTIES
            else:
                raise
            self._refusals += 1
            if self._refusals < 2 and self._answered == properties:
                raise
            _LOGGER.warning(
                "The robot does not answer these %s properties (%s), polling %s "
                "from now on",
                len(properties),
                err,
                len(shorter),
            )
            self._properties = shorter
            self._refusals = 0
            self._shortened = True
            return await self.status()
        self._refusals = 0
        self._answered = properties
        return status

    async def info(self) -> dict[str, Any]:
        """Return miIO.info: model, firmware, MAC address and network."""
        result = await self.client.send("miIO.info")
        return result if isinstance(result, dict) else {}

    async def consumables(self) -> dict[str, int]:
        """Return the hours each consumable has been used."""
        values = await self.client.send("get_consumables")
        if not isinstance(values, list):
            raise MiioProtocolError(f"Unexpected answer to get_consumables: {values!r}")
        used: dict[str, int] = {}
        for name, (index, _lifetime) in CONSUMABLES.items():
            if index < len(values) and (hours := _to_int(values[index])) is not None:
                used[name] = max(0, hours)
        return used

    async def dnd(self) -> Dnd:
        """Return the do-not-disturb hours."""
        try:
            return parse_dnd(await self.client.send("get_notdisturb"))
        except ValueError as err:
            raise MiioProtocolError(str(err)) from err

    async def maps(self) -> list[MapInfo]:
        """Return the saved maps."""
        try:
            return parse_maps(await self.client.send("get_map"))
        except ValueError as err:
            raise MiioProtocolError(str(err)) from err

    async def positions(self) -> list[Position]:
        """Return the latest positions of the robot, in meters from the dock."""
        try:
            return parse_positions(await self.client.send("get_curpos"))
        except ValueError as err:
            raise MiioProtocolError(str(err)) from err

    async def probe(self) -> Capabilities:
        """Find out which optional commands and properties the robot answers.

        Every probe gets short attempts: unknown commands are answered with
        an error or not at all, and setup must not wait long for them. Call
        use_capabilities with the result (or with more, if known from before).
        """

        async def _try(method: str, params: Any = None) -> Any:
            try:
                return await self.client.send(method, params, timeout=2.0, retries=1)
            except MiioError as err:
                _LOGGER.debug("The robot does not answer %s: %s", method, err)
                return None

        def _parses(parser: Callable[[Any], Any], answer: Any) -> Any:
            try:
                return parser(answer)
            except ValueError:
                return None

        consumables = await _try("get_consumables")
        dnd = _parses(parse_dnd, await _try("get_notdisturb"))
        maps = _parses(parse_maps, await _try("get_map"))
        positions = _parses(parse_positions, await _try("get_curpos"))
        mop_route = current_map_id = False
        values = await _try("get_prop", list(OPTIONAL_PROPERTIES))
        if isinstance(values, list) and len(values) == len(OPTIONAL_PROPERTIES):
            optional = dict(zip(OPTIONAL_PROPERTIES, values, strict=True))
            mop_route = _to_int(optional["mop_route"]) in MOP_ROUTES.values()
            current_map_id = bool(_to_int(optional["cur_mapid"]))
        caps = Capabilities(
            consumables=isinstance(consumables, list) and len(consumables) >= 3,
            dnd=dnd is not None,
            maps=bool(maps),
            positions=positions is not None,
            mop_route=mop_route,
            current_map_id=current_map_id,
        )
        _LOGGER.debug("The robot answers: %s", caps)
        return caps

    def use_capabilities(self, caps: Capabilities) -> None:
        """Use what the robot supports: which data to poll, and how.

        A property list the robot refused before is not tried again.
        """
        self.capabilities = caps
        if self._shortened:
            return
        extra = tuple(
            name
            for name, supported in (
                ("mop_route", caps.mop_route),
                ("cur_mapid", caps.current_map_id),
            )
            if supported
        )
        self._properties = STATUS_PROPERTIES + extra
        self._refusals = 0

    # Jobs

    async def start(self, status: ViomiStatus) -> None:
        """Start cleaning everything, or resume the paused job.

        A robot that cleans already keeps its job: starting again would
        replace it with a full clean. Right after a pause the status may not
        show it yet, so then start resumes, whatever the status says.
        """
        pausing = self._check is not None and not self._check.done()
        self._cancel_check()
        if status.is_cleaning and not pausing:
            _LOGGER.debug("The robot cleans already, start is ignored")
            return
        movement = int(status.movement_mode)
        if status.run_state == RunState.PAUSED or pausing:
            job = self._job
            if status.mode == Mode.ZONE:
                await self.client.send("set_mode", [Mode.ZONE, Operation.START])
                return
            if status.mode == Mode.SPOT and job is not None and job.point is not None:
                await self.client.send("set_pointclean", [Operation.START, *job.point])
                return
            segments = (
                job.segments if job is not None and job.kind == "segments" else ()
            )
            await self.client.send(
                "set_mode_withroom",
                [movement, Operation.START, len(segments), *segments],
            )
            return
        self._set_job(_Job("all"))
        await self.client.send("set_mode_withroom", [movement, Operation.START, 0])

    async def pause(self, status: ViomiStatus) -> None:
        """Pause the running job. The trip to the dock stops, like in Valetudo."""
        if status.run_state == RunState.RETURNING:
            await self.stop(status)
            return
        job = self._job
        movement = int(status.movement_mode)
        if status.mode == Mode.ZONE:
            variants: list[list[Step]] = [
                [("set_mode", [Mode.ZONE, Operation.PAUSE_ZONE])]
            ]
        elif status.mode == Mode.SPOT and job is not None and job.point is not None:
            variants = [[("set_pointclean", [Operation.PAUSE_ZONE, *job.point])]]
        else:
            segments = (
                job.segments if job is not None and job.kind == "segments" else ()
            )
            rooms = [len(segments), *segments]
            mode = (
                status.mode if status.mode in (Mode.NORMAL, Mode.EDGE) else Mode.NORMAL
            )
            variants = [
                # Valetudo, homebridge, python-miio: operation 2 pauses.
                [("set_mode_withroom", [movement, Operation.PAUSE, *rooms])],
                # The older integrations sent 3.
                [("set_mode_withroom", [movement, Operation.PAUSE_ZONE, *rooms])],
                [("set_mode", [int(mode), Operation.PAUSE])],
            ]

        def _paused(new: ViomiStatus) -> bool:
            return new.run_state == RunState.PAUSED or not new.is_cleaning

        await self._act("pause", variants, _paused)

    async def stop(self, status: ViomiStatus) -> None:
        """Stop the job, or the trip back to the dock, where the robot is.

        A docked robot has nothing to stop; it isn't disturbed while charging.
        """
        if status.is_docked:
            _LOGGER.debug("The robot is docked, stop is ignored")
            return
        movement = int(status.movement_mode)
        self._job = None
        stop_job = ("set_mode_withroom", [movement, Operation.STOP, 0])
        # Each situation has its own variants, so each learns on its own.
        if status.run_state == RunState.RETURNING:
            action = "stop_returning"
            variants: list[list[Step]] = [
                [("set_charge", [0])],
                [("set_mode", [Operation.STOP])],
            ]
        elif status.mode == Mode.SPOT:
            action = "stop_spot"
            variants = [
                [("set_pointclean", [Operation.STOP, 0, 0])],
                [("set_mode", [Operation.STOP])],
            ]
        elif status.is_cleaning or status.mode == Mode.ZONE:
            # Valetudo stops a cleaning robot with the zone command, python-miio
            # with the mode of the job.
            mode = (
                status.mode if status.mode in (Mode.NORMAL, Mode.EDGE) else Mode.NORMAL
            )
            action = "stop_cleaning"
            variants = [
                [("set_mode", [Mode.ZONE, Operation.STOP])],
                [("set_mode", [Operation.STOP])],
                [("set_mode", [int(mode), Operation.STOP])],
                [stop_job],
            ]
        else:  # paused, or idle away from the dock
            action = "stop_paused"
            variants = [
                [("set_mode", [Operation.STOP])],
                [("set_mode", [Mode.ZONE, Operation.STOP])],
                [stop_job],
            ]

        def _stopped(new: ViomiStatus) -> bool:
            return not new.is_active

        await self._act(action, variants, _stopped)

    async def return_to_dock(self, status: ViomiStatus) -> bool:
        """Send the robot to its dock. Returns False if it's already docked.

        Sending it while docked makes the robot drive into the dock over and
        over (documented by Valetudo), so that case is skipped. homebridge
        pauses first, which some firmware needs while the robot cleans.
        """
        if status.is_docked:
            return False
        self._job = None
        movement = int(status.movement_mode)
        variants: list[list[Step]] = [
            [("set_charge", [1])],
            [
                ("set_mode_withroom", [movement, Operation.PAUSE, 0]),
                ("set_charge", [1]),
            ],
        ]

        def _returning(new: ViomiStatus) -> bool:
            return new.run_state in (RunState.RETURNING, RunState.DOCKED)

        await self._act("dock", variants, _returning)
        return True

    async def clean_segments(
        self, status: ViomiStatus, segments: Sequence[int], repeats: int = 1
    ) -> None:
        """Clean the given rooms, each one repeats times (1 to 3) in a row.

        The firmware ignores the repeat count of set_mode_withroom, but cleans
        a room that is listed twice twice (tykarol/home-assistant-viomi-vacuum-v8
        issue 13): rooms 10 and 12 twice is [movement, 1, 4, 10, 10, 12, 12].
        """
        rooms = dict.fromkeys(int(segment) for segment in segments)
        if not rooms:
            raise ValueError("No rooms to clean")
        passes = max(1, min(int(repeats), MAX_REPEATS))
        ids = tuple(room for room in rooms for _ in range(passes))
        self._cancel_check()
        self._set_job(_Job("segments", ids))
        await self.client.send("set_uploadmap", [1])
        await self.client.send(
            "set_mode_withroom",
            [int(status.movement_mode), Operation.START, len(ids), *ids],
        )

    async def clean_zones(
        self, zones: Iterable[Sequence[float]], repeats: int = 1
    ) -> None:
        """Clean rectangles given as [x1, y2, x2, y1] in meters from the dock."""
        polygons = []
        for zone in zones:
            x1, y2, x2, y1 = zone
            polygons.append([x1, y1, x1, y2, x2, y2, x2, y1])
        await self.clean_polygons(polygons, repeats)

    async def clean_polygons(
        self, polygons: Iterable[Sequence[float]], repeats: int = 1
    ) -> None:
        """Clean areas given as 4 corner points (8 numbers) in meters.

        Each repeat is one more entry of the same area, as the old version sent.
        """
        passes = max(1, min(int(repeats), MAX_REPEATS))
        entries: list[str] = []
        for polygon in polygons:
            if len(polygon) != 8:
                raise ValueError("An area needs 4 corners, 8 numbers")
            for _ in range(passes):
                values = [str(len(entries)), "0", *map(_coordinate, polygon)]
                entries.append("_".join(values))
        if not entries:
            raise ValueError("No area to clean")
        self._cancel_check()
        self._set_job(_Job("zone"))
        await self.client.send("set_uploadmap", [1])
        await self.client.send("set_zone", [len(entries), *entries])
        await self.client.send("set_mode", [Mode.ZONE, Operation.START])

    async def clean_point(self, x: float, y: float) -> None:
        """Clean around one point, in meters from the dock."""
        self._cancel_check()
        self._set_job(_Job("spot", point=(x, y)))
        await self.client.send("set_uploadmap", [0])
        await self.client.send("set_pointclean", [Operation.START, x, y])

    # Settings

    async def locate(self) -> None:
        """Let the robot say where it is."""
        await self.client.send("set_resetpos", [1])

    async def set_fan_speed(self, name: str) -> None:
        """Set the fan speed by name."""
        await self.client.send("set_suction", [FAN_SPEEDS[name]])

    async def set_water_grade(self, name: str) -> None:
        """Set the water grade by name."""
        await self.client.send("set_suction", [WATER_GRADES[name]])

    async def set_mop_mode(self, mode: int) -> None:
        """Set vacuum, vacuum and mop, or mop."""
        await self.client.send("set_mop", [int(mode)])

    async def set_mop_route(self, name: str) -> None:
        """Set the mop path: S or Y shaped."""
        await self.client.send("set_moproute", [MOP_ROUTES[name]])

    async def set_repeat_cleaning(self, enabled: bool) -> None:
        """Clean every job twice, or once."""
        await self.client.send("set_repeat", [int(enabled)])

    async def set_volume(self, volume: int) -> None:
        """Set the voice volume, 0 to 10. 0 mutes the voice."""
        volume = max(0, min(int(volume), 10))
        await self.client.send("set_voice", [int(volume != 0), volume])

    async def set_lights(self, enabled: bool) -> None:
        """Turn the button lights on or off (a V8 quirk Valetudo found)."""
        await self.client.send("set_light", [int(enabled)])

    async def set_edge_mode(self, status: ViomiStatus, enabled: bool) -> None:
        """Clean only along the walls in the next job (vacuum mode only).

        set_mode [0] also ends a running job, so it's refused while cleaning.
        """
        if status.is_active:
            raise ValueError("The edge mode can't change while a job runs")
        await self.client.send("set_mode", [Mode.EDGE if enabled else Mode.NORMAL])

    async def set_remember_map(self, enabled: bool) -> None:
        """Keep the map between jobs, or map anew every time."""
        await self.client.send("set_remember", [int(enabled)])

    async def set_dnd(self, dnd: Dnd) -> None:
        """Set the do-not-disturb hours."""
        await self.client.send(
            "set_notdisturb",
            [
                int(dnd.enabled),
                dnd.start.hour,
                dnd.start.minute,
                dnd.end.hour,
                dnd.end.minute,
            ],
        )

    async def set_map(self, map_id: int) -> None:
        """Switch to another saved map."""
        await self.client.send("set_map", [int(map_id)])

    async def rename_rooms(self, map_id: int, names: dict[int, str]) -> None:
        """Rename rooms of a map: {room ID: name}."""
        if not names:
            return
        params: list[Any] = [int(map_id), len(names)]
        for room, name in names.items():
            params += [int(room), name]
        await self.client.send("rename_room", params)

    async def set_restrictions(
        self,
        walls: Iterable[Sequence[float]],
        zones: Iterable[Sequence[float]],
    ) -> None:
        """Replace all virtual walls (x1, y1, x2, y2) and no-go zones (4 corners)."""
        entries: list[str] = []
        for kind, shapes, size, problem in (
            (RestrictionType.WALL, walls, 4, "A wall needs 2 points, 4 numbers"),
            (RestrictionType.ZONE, zones, 8, "A no-go zone needs 4 corners, 8 numbers"),
        ):
            for shape in shapes:
                if len(shape) != size:
                    raise ValueError(problem)
                number = str(len(entries) + 1)
                entries.append(
                    "_".join([number, str(int(kind)), *map(_coordinate, shape)])
                )
        await self.client.send("set_wall", [len(entries), *entries])

    async def reset_consumable(self, name: str) -> None:
        """Reset the usage counter of a consumable after replacing it."""
        index, _lifetime = CONSUMABLES[name]
        await self.client.send("set_consumables", [index + 1, 0])

    async def request_map_upload(self) -> None:
        """Ask the robot to upload its map to the cloud now."""
        await self.client.send("set_uploadmap", [2])

    async def raw(self, method: str, params: Any = None) -> Any:
        """Send any command."""
        return await self.client.send(method, params)

    # Checking commands

    def _cancel_check(self) -> None:
        if self._check is not None and not self._check.done():
            self._check.cancel()
        self._check = None

    def _order(self, action: str, count: int) -> list[int]:
        first = self.learned.get(action, 0)
        if not 0 <= first < count:
            first = 0
        return [first, *(index for index in range(count) if index != first)]

    async def _send_steps(self, steps: Sequence[Step]) -> None:
        for position, (method, params) in enumerate(steps):
            if position:
                await asyncio.sleep(self.step_pause)
            await self.client.send(method, params)

    async def _act(
        self,
        action: str,
        variants: Sequence[Sequence[Step]],
        reached: Callable[[ViomiStatus], bool],
    ) -> None:
        """Send the preferred variant now; check and fall back in the background."""
        self._cancel_check()
        order = self._order(action, len(variants))
        await self._send_steps(variants[order[0]])
        if len(variants) > 1 and self.spawn is not None:
            self._check = self.spawn(self._verify(action, variants, order, reached))

    async def _verify(
        self,
        action: str,
        variants: Sequence[Sequence[Step]],
        order: Sequence[int],
        reached: Callable[[ViomiStatus], bool],
    ) -> None:
        for position, index in enumerate(order):
            if position:
                _LOGGER.info(
                    "The robot did not react to %s, trying another command: %s",
                    action,
                    variants[index],
                )
                try:
                    await self._send_steps(variants[index])
                except MiioError as err:
                    _LOGGER.debug("Variant %s of %s failed: %s", index, action, err)
                    continue
            outcome = await self._wait_until(reached)
            if outcome is None:
                # A robot in an error ignores commands: nothing to learn here.
                _LOGGER.debug("The robot reports an error, %s is not checked", action)
                return
            if outcome:
                if self.learned.get(action, 0) != index:
                    _LOGGER.info(
                        "The robot reacts to %s with %s", action, variants[index]
                    )
                    self.learned[action] = index
                    if self.on_learned is not None:
                        self.on_learned(dict(self.learned))
                return
        _LOGGER.warning(
            "The robot did not react to %s with any known command; it may be busy",
            action,
        )

    async def _wait_until(self, reached: Callable[[ViomiStatus], bool]) -> bool | None:
        """Poll until reached: True, an error: None, or the time is up: False."""
        deadline = time.monotonic() + self.verify_seconds
        while time.monotonic() < deadline:
            await asyncio.sleep(self.verify_poll)
            try:
                status = await self.status()
            except MiioError:
                continue
            if self.on_status is not None:
                self.on_status(status)
            if status.has_blocking_error:
                return None
            if reached(status):
                return True
        return False


# Rooms named by users


def parse_rooms(text: str) -> dict[int, str]:
    """Parse rooms written as "10: Kitchen, 11: Living room" (or one per line).

    Raises ValueError on an entry without a numeric room ID.
    """
    rooms: dict[int, str] = {}
    for entry in text.replace("\n", ",").replace(";", ",").split(","):
        if not (entry := entry.strip()):
            continue
        for separator in (":", "="):
            if separator in entry:
                room_id, name = entry.split(separator, 1)
                break
        else:
            room_id, name = entry, ""
        number = int(room_id.strip())
        if number < 0:
            raise ValueError(f"Invalid room ID {number}")
        rooms[number] = name.strip() or f"Room {number}"
    return rooms


def find_rooms(rooms: dict[int, str], values: Iterable[int | str]) -> list[int]:
    """Return room IDs for room IDs or names (any case). Raises ValueError."""
    by_name = {name.casefold(): room for room, name in rooms.items()}
    ids: list[int] = []
    for value in values:
        if isinstance(value, int) or (
            isinstance(value, str) and value.strip().isdigit()
        ):
            ids.append(int(value))
            continue
        name = str(value).strip().casefold()
        if name not in by_name:
            raise ValueError(f"Unknown room {value!r}")
        ids.append(by_name[name])
    return ids
