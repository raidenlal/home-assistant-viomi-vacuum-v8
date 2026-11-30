"""The coordinator: connects to the robot, polls it, and finds it again.

Polling: every second while the robot cleans or returns, every 5 s while it
pauses, every 30 s otherwise. A robot that answers slowly is polled less often,
so polling never adds to the load of a busy robot.

Finding it again: a new router or DHCP lease gives the robot a new IP address,
and setting up its Wi-Fi again gives it a new token. After 2 minutes without an
answer the robot is searched for (broadcast hello, the Xiaomi cloud), then ever
more rarely. A robot that answers the hello but ignores commands has a new
token: it comes from the cloud, or Home Assistant asks for it (reauthentication
with reason "token"), and the question goes away when the robot answers again.
"""

from __future__ import annotations

from dataclasses import dataclass, field, replace
from datetime import timedelta
import logging
import math
import time
from typing import Any

from homeassistant.config_entries import SOURCE_REAUTH, ConfigEntry
from homeassistant.const import CONF_HOST, CONF_TOKEN
from homeassistant.core import HomeAssistant, callback
from homeassistant.exceptions import ConfigEntryError, ConfigEntryNotReady
from homeassistant.helpers.debounce import Debouncer
from homeassistant.helpers.device_registry import (
    CONNECTION_NETWORK_MAC,
    DeviceInfo,
    format_mac,
)
from homeassistant.helpers.update_coordinator import DataUpdateCoordinator, UpdateFailed

from .cloud import ViomiCloudLink
from .const import (
    CONF_AUTO_MOP_MODE,
    CONF_MAC,
    CONF_MODEL,
    CONF_ROBOT,
    DEFAULT_AUTO_MOP_MODE,
    DOMAIN,
    ERROR_UNKNOWN,
    FAST_POLL_AFTER_COMMAND,
    FIRST_NOTICE_CODE,
    FRESH_STATUS_AGE,
    MANUFACTURER,
    MAX_INTERVAL_ACTIVE,
    MAX_SEARCH_INTERVAL,
    OFFLINE_BEFORE_SEARCH,
    QUICK_ANSWERS_TO_SPEED_UP,
    REAUTH_REASON,
    REAUTH_TOKEN,
    REFRESH_COOLDOWN,
    REPROBES,
    RUN_STATE_ACTIVITY,
    SEARCH_INTERVAL,
    SLOW_ANSWER,
    SLOW_POLL_INTERVAL,
    SUPPORTED_MODELS,
    TOKEN_SUSPECT_POLLS,
    TOKEN_SUSPECT_TIME,
    TOLERATED_FAILED_UPDATES,
    UPDATE_INTERVAL_ACTIVE,
    UPDATE_INTERVAL_IDLE,
    UPDATE_INTERVAL_PAUSED,
    BoxType,
    MopMode,
)
from .map import ViomiMapManager
from .miio import (
    MiioClient,
    MiioDeviceError,
    MiioError,
    MiioTimeoutError,
    MiioWrongDeviceError,
    broadcast_addresses,
    discover,
)
from .robot import Capabilities, Dnd, MapInfo, ViomiRobot, ViomiStatus

try:  # Home Assistant 2026.12 and later log unreachable devices at info level
    from homeassistant.helpers.update_coordinator import UpdateFailedUnreachable  # type: ignore[attr-defined, unused-ignore]
except ImportError:  # pragma: no cover - older Home Assistant
    UpdateFailedUnreachable = UpdateFailed  # type: ignore[misc, assignment, unused-ignore]

_LOGGER = logging.getLogger(__name__)

type ViomiConfigEntry = ConfigEntry[ViomiCoordinator]


@dataclass(slots=True)
class ViomiData:
    """What the coordinator hands to the entities."""

    status: ViomiStatus
    consumables: dict[str, int] = field(default_factory=dict)
    dnd: Dnd | None = None
    maps: list[MapInfo] = field(default_factory=list)


def expected_mop_mode(status: ViomiStatus) -> MopMode | None:
    """Return the cleaning mode that fits the inserted container and mop."""
    box = status.box_type
    if box == BoxType.TWO_IN_ONE:
        return MopMode.VACUUM_AND_MOP if status.mop_attached else MopMode.VACUUM
    if box == BoxType.WATER_TANK:
        return MopMode.MOP
    if box == BoxType.DUST_BIN:
        return MopMode.VACUUM
    return None


def _token_rejected(err: MiioError) -> bool:
    """Return whether the robot answered the hello, but not the command."""
    return isinstance(err, MiioTimeoutError) and err.device_answers


class ViomiCoordinator(DataUpdateCoordinator[ViomiData]):
    """Talks to one robot. The entities read what it polled."""

    config_entry: ViomiConfigEntry

    def __init__(
        self, hass: HomeAssistant, entry: ViomiConfigEntry, link: ViomiCloudLink | None
    ) -> None:
        """Set up the coordinator; nothing is sent before async_connect."""
        super().__init__(
            hass,
            _LOGGER,
            config_entry=entry,
            name=entry.title,
            update_interval=UPDATE_INTERVAL_IDLE,
            # Poll right after a command, and once more 1.5 s after a burst of
            # commands, so the dashboard shows the new settings quickly.
            request_refresh_debouncer=Debouncer(
                hass, _LOGGER, cooldown=REFRESH_COOLDOWN, immediate=True
            ),
            # Entities only write their state when something changed.
            always_update=False,
        )
        unique_id = entry.unique_id or ""
        client = MiioClient(
            entry.data[CONF_HOST],
            entry.data[CONF_TOKEN],
            # The unique ID is the device ID: another device at the robot's old
            # address is recognized (MiioWrongDeviceError).
            expected_id=int(unique_id) if unique_id.isdigit() else None,
        )
        self.robot = ViomiRobot(
            client,
            spawn=lambda coro: entry.async_create_background_task(
                hass, coro, "viomi_vacuum_v8 command check"
            ),
            on_status=self._handle_status,
            on_learned=self._handle_learned,
        )
        self.link = link
        self.info: dict[str, Any] = {}
        self.map_manager = ViomiMapManager(hass, entry, self, link)

        stored = entry.data.get(CONF_ROBOT)
        stored = stored if isinstance(stored, dict) else {}
        self._known_capabilities = Capabilities.from_dict(stored.get("capabilities"))
        learned = stored.get("learned")
        if isinstance(learned, dict):
            self.robot.learned = {
                str(action): index
                for action, index in learned.items()
                if isinstance(index, int) and not isinstance(index, bool)
            }
        self._reprobes_left = REPROBES
        self._consumables: dict[str, int] = {}
        self._dnd: Dnd | None = None
        self._maps: list[MapInfo] = []
        self._slow_polled = -math.inf
        self._attachments: tuple[int | None, bool | None] | None = None
        self._reported_codes: set[tuple[str, int]] = set()
        # Polling speed
        self._fast_until = 0.0
        self._status_at = -math.inf
        self._active_interval = UPDATE_INTERVAL_ACTIVE.total_seconds()
        self._quick_answers = 0
        # Finding the robot again
        self._token: str = entry.data[CONF_TOKEN]
        self._failed_updates = 0
        self._offline_since: float | None = None
        self._next_search = -math.inf
        self._search_interval = SEARCH_INTERVAL.total_seconds()
        self._next_cloud_lookup = -math.inf
        self._cloud_interval = SEARCH_INTERVAL.total_seconds()
        self._token_suspects = 0
        self._token_suspect_since: float | None = None
        self._token_reauth_started = False

    @property
    def client(self) -> MiioClient:
        """Return the miIO client of the robot."""
        return self.robot.client

    @property
    def unique_id(self) -> str:
        """Return the base of the unique IDs: the robot's device ID."""
        return self.config_entry.unique_id or self.config_entry.entry_id

    @property
    def active_interval(self) -> float:
        """Return the seconds between polls while the robot works, now."""
        return self._active_interval

    @property
    def device_info(self) -> DeviceInfo:
        """Return the device of this robot."""
        status = self.data.status if self.data else None
        model_id = self.info.get("model")
        mac = self.info.get("mac")
        return DeviceInfo(
            identifiers={(DOMAIN, self.unique_id)},
            connections={(CONNECTION_NETWORK_MAC, format_mac(str(mac)))}
            if mac
            else set(),
            manufacturer=MANUFACTURER,
            model=model_id or "Viomi robot vacuum",
            model_id=model_id,
            name=self.config_entry.title,
            sw_version=self.info.get("fw_ver")
            or (status.sw_version if status else None),
            hw_version=status.hw_version if status else None,
        )

    # Setup

    async def async_connect(self) -> None:
        """Read miIO.info of the robot, finding it at a new address if it moved.

        Raises ConfigEntryNotReady when the robot doesn't answer. A robot that
        ignores the token also gets a reauthentication, unless the cloud knows
        its new token.
        """
        client = self.client
        try:
            self.info = await self._read_info()
        except MiioError as err:
            error: MiioError = err
        else:
            self._connected()
            return
        _LOGGER.debug("%s does not answer at setup: %s", client.host, error)

        token_rejected = _token_rejected(error)
        new_host, new_token = await self._ask_cloud()
        if new_host == client.host:
            new_host = None
        if not new_host and not token_rejected:
            new_host = await self._search()
        old = self.config_entry.data
        data = dict(old)
        if new_host and new_host != client.host:
            client.set_host(new_host)
            data[CONF_HOST] = new_host
        if token_rejected and new_token and new_token != old[CONF_TOKEN]:
            client.set_token(new_token)
            data[CONF_TOKEN] = new_token
        if data != old:
            try:
                self.info = await self._read_info()
            except MiioError as err:
                error = err
                token_rejected = _token_rejected(err)
                if token_rejected and data[CONF_HOST] != old[CONF_HOST]:
                    # The robot is at the new address, only the token is wrong.
                    self._update_entry({**old, CONF_HOST: data[CONF_HOST]})
            else:
                _LOGGER.info(
                    "%s answers at %s%s",
                    self.name,
                    client.host,
                    " with the token from the Xiaomi cloud"
                    if data[CONF_TOKEN] != old[CONF_TOKEN]
                    else "",
                )
                self._token = data[CONF_TOKEN]
                self._update_entry(data)
                self._connected()
                return

        if token_rejected:
            self._start_token_reauth()
            raise ConfigEntryNotReady(
                translation_domain=DOMAIN,
                translation_key="token_rejected",
                translation_placeholders={"host": client.host},
            ) from error
        key = (
            "wrong_device"
            if isinstance(error, MiioWrongDeviceError)
            else "cannot_connect"
        )
        raise ConfigEntryNotReady(
            translation_domain=DOMAIN,
            translation_key=key,
            translation_placeholders={"host": client.host, "error": str(error)},
        ) from error

    async def _read_info(self) -> dict[str, Any]:
        try:
            return await self.robot.info()
        except MiioDeviceError:
            return {}  # the command isn't supported, the robot still answered

    def _connected(self) -> None:
        """The robot answered at setup: complete the entry with what it told."""
        self._abort_token_reauth()
        entry = self.config_entry
        if entry.unique_id is None and self.client.device_id is not None:
            # An entry imported while the robot was offline gets its unique ID.
            unique_id = str(self.client.device_id)
            other = self.hass.config_entries.async_entry_for_domain_unique_id(
                DOMAIN, unique_id
            )
            if other is not None and other.entry_id != entry.entry_id:
                raise ConfigEntryError(
                    translation_domain=DOMAIN,
                    translation_key="duplicate_entry",
                    translation_placeholders={"title": other.title},
                )
            self.hass.config_entries.async_update_entry(entry, unique_id=unique_id)
            self.client.expected_id = self.client.device_id
        model = self.info.get("model")
        if model and model not in SUPPORTED_MODELS:
            _LOGGER.warning(
                "%s is a %s, which this integration was not made for; it may not work",
                self.name,
                model,
            )
        # Discovery recognizes the robot by its model and MAC address.
        updates: dict[str, Any] = {}
        if model and entry.data.get(CONF_MODEL) != model:
            updates[CONF_MODEL] = model
        if (mac := self.info.get("mac")) and entry.data.get(CONF_MAC) != format_mac(
            str(mac)
        ):
            updates[CONF_MAC] = format_mac(str(mac))
        if updates:
            self._update_entry({**entry.data, **updates})

    async def _async_setup(self) -> None:
        """Find out what the robot supports, before the entities exist."""
        self._use_capabilities(await self.robot.probe())

    def _use_capabilities(self, probed: Capabilities) -> bool:
        """Use what the robot answers now or answered before. Returns whether it's more."""
        known = self._known_capabilities.merged(probed)
        self.robot.use_capabilities(known)
        if known == self._known_capabilities:
            return False
        self._known_capabilities = known
        self._store_robot_data()
        return True

    @callback
    def _handle_learned(self, learned: dict[str, int]) -> None:
        self._store_robot_data()

    @callback
    def _store_robot_data(self) -> None:
        """Keep what was found out about the robot across restarts."""
        robot_data = {
            "capabilities": self._known_capabilities.as_dict(),
            "learned": dict(self.robot.learned),
        }
        if self.config_entry.data.get(CONF_ROBOT) != robot_data:
            self._update_entry({**self.config_entry.data, CONF_ROBOT: robot_data})

    def _update_entry(self, data: dict[str, Any]) -> None:
        self.hass.config_entries.async_update_entry(self.config_entry, data=data)

    # Polling

    def poll_fast(self) -> None:
        """Poll quickly for a while: the robot needs a moment to react."""
        self._fast_until = time.monotonic() + FAST_POLL_AFTER_COMMAND.total_seconds()
        self.update_interval = timedelta(seconds=self._active_interval)

    def poll_slow_data_soon(self) -> None:
        """Poll consumables, do-not-disturb hours and maps with the next update."""
        self._slow_polled = -math.inf

    @callback
    def _handle_status(self, status: ViomiStatus) -> None:
        """Show a status read while checking a command."""
        if self.data is not None:
            self._status_at = time.monotonic()
            self.async_set_updated_data(replace(self.data, status=status))

    async def async_fresh_status(self) -> ViomiStatus:
        """Return the status, read again if older than a couple of seconds.

        Commands that depend on what the robot does (start, stop, dock) use it:
        the robot may have been started from the app since the last poll.
        """
        if time.monotonic() - self._status_at <= FRESH_STATUS_AGE:
            return self.data.status
        try:
            status = await self.robot.status()
        except MiioError as err:
            _LOGGER.debug("%s: no fresh status for the command: %s", self.name, err)
            return self.data.status  # the command itself will report the problem
        self._handle_status(status)
        return status

    async def _async_update_data(self) -> ViomiData:
        """Poll the status, and now and then the slower data."""
        self._follow_entry()
        polling_fast = self.update_interval != UPDATE_INTERVAL_IDLE
        started = time.monotonic()
        try:
            status = await self.robot.status()
        except MiioError as err:
            if polling_fast:
                self._adapt_speed(slowly=True)
            self._set_interval(self.data.status if self.data else None)
            return await self._handle_failure(err)
        if polling_fast:
            self._adapt_speed(slowly=time.monotonic() - started > SLOW_ANSWER)
        self._status_at = time.monotonic()
        self._handle_success()
        self.robot.observe(status)

        await self._poll_slow_data()
        self._set_interval(status)
        self._report_unknown_codes(status)
        self._match_mop_mode(status)
        return ViomiData(status, dict(self._consumables), self._dnd, list(self._maps))

    def _adapt_speed(self, *, slowly: bool) -> None:
        """Slow the fast polling down for a robot that struggles, or speed it up."""
        if slowly:
            self._quick_answers = 0
            slower = min(self._active_interval * 2, MAX_INTERVAL_ACTIVE.total_seconds())
            if slower != self._active_interval:
                _LOGGER.debug(
                    "%s answers slowly, polling every %s s while it works",
                    self.name,
                    slower,
                )
                self._active_interval = slower
            return
        self._quick_answers += 1
        fastest = UPDATE_INTERVAL_ACTIVE.total_seconds()
        if (
            self._active_interval > fastest
            and self._quick_answers >= QUICK_ANSWERS_TO_SPEED_UP
        ):
            self._quick_answers = 0
            self._active_interval = max(fastest, self._active_interval / 2)
            _LOGGER.debug(
                "%s answers quickly again, polling every %s s while it works",
                self.name,
                self._active_interval,
            )

    def _set_interval(self, status: ViomiStatus | None) -> None:
        """Every second while the robot works, every 5 s while it pauses."""
        if (status is not None and status.is_working) or (
            time.monotonic() < self._fast_until
        ):
            self.update_interval = timedelta(seconds=self._active_interval)
        elif status is not None and status.is_active:  # paused
            self.update_interval = max(
                timedelta(seconds=self._active_interval), UPDATE_INTERVAL_PAUSED
            )
        else:
            self.update_interval = UPDATE_INTERVAL_IDLE

    async def _poll_slow_data(self) -> None:
        if time.monotonic() - self._slow_polled < SLOW_POLL_INTERVAL.total_seconds():
            return
        self._slow_polled = time.monotonic()
        caps = self.robot.capabilities
        try:
            if caps.consumables:
                self._consumables = await self.robot.consumables()
            if caps.dnd:
                self._dnd = await self.robot.dnd()
            if caps.maps:
                self._maps = await self.robot.maps()
        except MiioError as err:
            _LOGGER.debug("%s: slow data not available: %s", self.name, err)
        await self._reprobe()

    async def _reprobe(self) -> None:
        """Probe again what the robot didn't answer at setup: it may have been busy.

        Not with the first update, right after the probe of the setup.
        """
        if self.data is None or not self._reprobes_left:
            return
        if all(self._known_capabilities.as_dict().values()):
            return
        self._reprobes_left -= 1
        if self._use_capabilities(await self.robot.probe()):
            _LOGGER.info(
                "%s answers more commands than at setup, reloading to add their entities",
                self.name,
            )
            self.hass.config_entries.async_schedule_reload(self.config_entry.entry_id)

    def _report_unknown_codes(self, status: ViomiStatus) -> None:
        """Log codes nobody has documented yet, once per code."""
        unknown: list[tuple[str, int]] = []
        undocumented_notice = (
            status.error_code >= FIRST_NOTICE_CODE and status.notice is None
        )
        if status.error == ERROR_UNKNOWN or undocumented_notice:
            unknown.append(("err_state", status.error_code))
        run_state = status.run_state
        if run_state is not None and run_state not in RUN_STATE_ACTIVITY:
            unknown.append(("run_state", run_state))
        for name, code in unknown:
            if (name, code) in self._reported_codes:
                continue
            self._reported_codes.add((name, code))
            _LOGGER.warning(
                "%s reports %s %s, which is not documented yet. Please open an "
                "issue with what the robot was doing, so it can be added. Raw "
                "status: %s",
                self.name,
                name,
                code,
                status.raw,
            )

    def _match_mop_mode(self, status: ViomiStatus) -> None:
        """Pick the cleaning mode when the container or the mop is swapped.

        Only a change triggers it, so a mode chosen by hand afterwards stays.
        """
        attachments = (status.box_type, status.mop_attached)
        previous, self._attachments = self._attachments, attachments
        if previous is None or previous == attachments:
            return
        if not self.config_entry.options.get(CONF_AUTO_MOP_MODE, DEFAULT_AUTO_MOP_MODE):
            return
        expected = expected_mop_mode(status)
        if expected is None or expected == status.mop_mode:
            return
        _LOGGER.info(
            "%s: container or mop changed, switching the cleaning mode to %s",
            self.name,
            expected.name.lower(),
        )
        self.config_entry.async_create_task(
            self.hass, self._async_set_mop_mode(expected), "viomi_auto_mop_mode"
        )

    async def _async_set_mop_mode(self, mode: MopMode) -> None:
        try:
            await self.robot.set_mop_mode(mode)
        except MiioError as err:
            _LOGGER.warning(
                "%s: could not switch the cleaning mode: %s", self.name, err
            )
            return
        await self.async_request_refresh()

    # Finding the robot again

    def _follow_entry(self) -> None:
        """Use the address and token of the entry: discovery may have changed them."""
        data = self.config_entry.data
        if data[CONF_HOST] != self.client.host:
            _LOGGER.debug("%s: using the new address %s", self.name, data[CONF_HOST])
            self.client.set_host(data[CONF_HOST])
        if data[CONF_TOKEN] != self._token:
            self._token = data[CONF_TOKEN]
            self.client.set_token(self._token)

    @callback
    def _handle_success(self) -> None:
        """The robot answered: start over, a token reauthentication is moot."""
        if self._offline_since is not None:
            _LOGGER.debug("%s answers again", self.name)
        self._failed_updates = 0
        self._offline_since = None
        self._token_suspects = 0
        self._token_suspect_since = None
        self._next_search = self._next_cloud_lookup = -math.inf
        self._search_interval = self._cloud_interval = SEARCH_INTERVAL.total_seconds()
        if self._token_reauth_started:
            self._abort_token_reauth()

    async def _handle_failure(self, err: MiioError) -> ViomiData:
        """Keep the last state for a while, look for the robot, check the token."""
        self._failed_updates += 1
        now = time.monotonic()
        if self._offline_since is None:
            self._offline_since = now
        if _token_rejected(err):
            if await self._check_token(now):
                return await self._async_update_data()
        else:
            self._token_suspects = 0
            self._token_suspect_since = None
            moved = isinstance(err, MiioWrongDeviceError)
            offline_long = (
                now - self._offline_since >= OFFLINE_BEFORE_SEARCH.total_seconds()
            )
            if (moved or offline_long) and now >= self._next_search:
                if await self._find_robot(now):
                    return await self._async_update_data()
                self._next_search = now + self._search_interval
                self._search_interval = min(
                    self._search_interval * 2, MAX_SEARCH_INTERVAL.total_seconds()
                )

        if self.data is not None and self._failed_updates <= TOLERATED_FAILED_UPDATES:
            _LOGGER.debug(
                "%s didn't answer (%s in a row), keeping the last state: %s",
                self.name,
                self._failed_updates,
                err,
            )
            return self.data
        raise UpdateFailedUnreachable(
            translation_domain=DOMAIN,
            translation_key="robot_unreachable",
            translation_placeholders={"host": self.client.host, "error": str(err)},
        ) from err

    async def _check_token(self, now: float) -> bool:
        """The robot answers the hello but ignores commands: its token changed?

        Only after a few polls over a few minutes, in case the robot was only
        busy. Returns whether a new token or address from the cloud is in use.
        """
        self._token_suspects += 1
        if self._token_suspect_since is None:
            self._token_suspect_since = now
        if (
            self._token_suspects < TOKEN_SUSPECT_POLLS
            or now - self._token_suspect_since < TOKEN_SUSPECT_TIME.total_seconds()
        ):
            return False
        new_host, new_token = await self._ask_cloud_rarely(now)
        if self._use(new_host, new_token):
            return True
        if not self._token_reauth_started:
            _LOGGER.warning(
                "%s at %s answers but ignores commands: its token probably changed",
                self.name,
                self.client.host,
            )
            self._start_token_reauth()
        return False

    async def _find_robot(self, now: float) -> bool:
        """Look for the robot at a new address. Returns whether it moved."""
        new_host, _token = await self._ask_cloud_rarely(now)
        if new_host and new_host != self.client.host:
            # The token from the cloud only counts if the robot ignores the old one.
            return self._use(new_host, None)
        return self._use(await self._search(), None)

    def _use(self, host: str | None, token: str | None) -> bool:
        """Use and keep a new address or token. Returns whether any changed."""
        data = dict(self.config_entry.data)
        if host and host != self.client.host:
            _LOGGER.info("%s moved from %s to %s", self.name, self.client.host, host)
            self.client.set_host(host)
            data[CONF_HOST] = host
        if token and token != self._token:
            _LOGGER.info(
                "%s has a new token, it was taken from the Xiaomi cloud", self.name
            )
            self._token = token
            self.client.set_token(token)
            data[CONF_TOKEN] = token
        if data == self.config_entry.data:
            return False
        self._update_entry(data)
        self._offline_since = None
        self._token_suspects = 0
        self._token_suspect_since = None
        return True

    async def _ask_cloud(self) -> tuple[str | None, str | None]:
        """Return the address and token the cloud knows, (None, None) without."""
        if self.link is None:
            return None, None
        try:
            return await self.link.lookup()
        except Exception as err:  # noqa: BLE001 - the cloud is only a helper here
            _LOGGER.debug("Cloud lookup of %s failed: %s", self.name, err)
            return None, None

    async def _ask_cloud_rarely(self, now: float) -> tuple[str | None, str | None]:
        """Ask the cloud, ever more rarely while the robot stays away."""
        if self.link is None or now < self._next_cloud_lookup:
            return None, None
        self._next_cloud_lookup = now + self._cloud_interval
        self._cloud_interval = min(
            self._cloud_interval * 2, MAX_SEARCH_INTERVAL.total_seconds()
        )
        return await self._ask_cloud()

    async def _search(self) -> str | None:
        """Return the address the robot answers a broadcast hello from, if any."""
        if (device_id := self.client.expected_id) is None:
            return None  # without its device ID the robot can't be told apart
        try:
            found = await discover(broadcast_addresses(self.client.host))
        except MiioError as err:
            _LOGGER.debug("Broadcast search failed: %s", err)
            return None
        _LOGGER.debug("Broadcast search found %s", found)
        return found.get(device_id)

    def _start_token_reauth(self) -> None:
        """Ask for a new token, unless another reauthentication runs already."""
        self._token_reauth_started = True
        self.config_entry.async_start_reauth(
            self.hass, data={REAUTH_REASON: REAUTH_TOKEN}
        )

    def _abort_token_reauth(self) -> None:
        """Abort a reauthentication for the token: the robot accepts it again.

        Also one started before a restart or a reload of the entry.
        """
        self._token_reauth_started = False
        entry = self.config_entry
        for flow in entry.async_get_active_flows(self.hass, {SOURCE_REAUTH}):
            if flow["context"].get(REAUTH_REASON) == REAUTH_TOKEN:
                self.hass.config_entries.flow.async_abort(flow["flow_id"])
