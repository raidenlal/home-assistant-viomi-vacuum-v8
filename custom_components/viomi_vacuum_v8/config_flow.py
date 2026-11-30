"""Config flow: find the robot with a Xiaomi login, or enter its token."""

from __future__ import annotations

import asyncio
import base64
import logging
import re
from typing import Any, cast

from homeassistant.config_entries import (
    SOURCE_IGNORE,
    SOURCE_REAUTH,
    ConfigEntry,
    ConfigEntryState,
    ConfigFlow,
    ConfigFlowResult,
    OptionsFlowWithReload,
)
from homeassistant.const import CONF_HOST, CONF_NAME, CONF_TOKEN
from homeassistant.core import HomeAssistant, callback
from homeassistant.helpers.aiohttp_client import async_create_clientsession
from homeassistant.helpers.device_registry import format_mac
from homeassistant.helpers.selector import (
    BooleanSelector,
    NumberSelector,
    NumberSelectorConfig,
    NumberSelectorMode,
    SelectOptionDict,
    SelectSelector,
    SelectSelectorConfig,
    TextSelector,
    TextSelectorConfig,
    TextSelectorType,
)
from homeassistant.helpers.service_info.dhcp import DhcpServiceInfo
from homeassistant.helpers.service_info.zeroconf import ZeroconfServiceInfo

from .cloud import CloudDevice, CloudSession, QrLogin, XiaomiCloud, XiaomiCloudError
from .const import (
    CONF_AUTO_MOP_MODE,
    CONF_CLOUD,
    CONF_CLOUD_INTERVAL,
    CONF_LIVE_INTERVAL,
    CONF_MAC,
    CONF_MODEL,
    CONF_REQUEST_UPLOAD,
    CONF_ROOMS,
    DEFAULT_AUTO_MOP_MODE,
    DEFAULT_CLOUD_INTERVAL,
    DEFAULT_LIVE_INTERVAL,
    DEFAULT_NAME,
    DEFAULT_REQUEST_UPLOAD,
    DOMAIN,
    REAUTH_CLOUD,
    REAUTH_REASON,
    ZEROCONF_PREFIX,
)
from .miio import (
    MiioClient,
    MiioDeviceError,
    MiioError,
    MiioTimeoutError,
    normalize_host,
    normalize_token,
)
from .robot import ViomiRobot, parse_rooms

try:  # Home Assistant 2026.9 and later validate with probatio
    import probatio as vol
except ImportError:  # pragma: no cover - older Home Assistant
    import voluptuous as vol  # type: ignore[no-redef]

_LOGGER = logging.getLogger(__name__)

_PASSWORD = TextSelector(TextSelectorConfig(type=TextSelectorType.PASSWORD))
_EXTRACTOR_URL = "https://github.com/PiotrMachowski/Xiaomi-cloud-tokens-extractor"
_ROBOT_MODELS = "viomi.vacuum."


class _ValidationError(Exception):
    """Validation failed, with the key of the form error."""

    def __init__(self, key: str) -> None:
        super().__init__(key)
        self.key = key


async def _validate(host: str, token: str) -> tuple[str, dict[str, Any]]:
    """Return the unique ID and miIO.info of the robot, or raise _ValidationError."""
    client = MiioClient(host, token, timeout=3.0, retries=1)
    try:
        hello = await client.hello()
    except MiioError as err:
        _LOGGER.debug("No hello answer from %s: %s", host, err)
        raise _ValidationError("cannot_connect") from err
    robot = ViomiRobot(client)
    try:
        info = await robot.info()
    except MiioTimeoutError as err:
        # The robot answers the unencrypted hello but ignores packets
        # encrypted with a wrong token.
        raise _ValidationError("wrong_token") from err
    except MiioDeviceError:
        info = {}
    except MiioError as err:
        _LOGGER.debug("Unexpected answer from %s: %s", host, err)
        raise _ValidationError("cannot_connect") from err
    if not info:
        try:
            await client.send("get_prop", ["battary_life"])
        except MiioTimeoutError as err:
            raise _ValidationError("wrong_token") from err
        except MiioError:
            pass  # an error answer: the robot understood the token
    if (model := info.get("model")) and "vacuum" not in str(model):
        _LOGGER.warning("%s is a %s, not a robot vacuum", host, model)
        raise _ValidationError("not_a_vacuum")
    return str(hello.device_id), info


async def _hello_id(host: str) -> str | None:
    """Return the device ID a device answers the hello with; no token needed."""
    try:
        hello = await MiioClient(host, "0" * 32, timeout=2.0, retries=1).hello()
    except MiioError:
        return None
    return str(hello.device_id)


def _entry_data(host: str, token: str, info: dict[str, Any]) -> dict[str, Any]:
    data: dict[str, Any] = {
        CONF_HOST: host,
        CONF_TOKEN: token,
        CONF_MODEL: info.get("model"),
    }
    if mac := info.get("mac"):
        data[CONF_MAC] = format_mac(str(mac))
    return data


def _connection_schema(name: bool) -> vol.Schema:
    schema: dict[Any, Any] = {
        vol.Required(CONF_HOST): str,
        vol.Required(CONF_TOKEN): _PASSWORD,
    }
    if name:
        schema[vol.Optional(CONF_NAME)] = str
    return vol.Schema(schema)


def _normalized(
    user_input: dict[str, Any], errors: dict[str, str]
) -> tuple[str, str] | None:
    """Return host and token as the client needs them, or fill in errors."""
    try:
        host = normalize_host(user_input[CONF_HOST])
    except ValueError:
        errors[CONF_HOST] = "invalid_host"
    try:
        token = normalize_token(user_input[CONF_TOKEN])
    except ValueError:
        errors[CONF_TOKEN] = "invalid_token"
    if errors:
        return None
    return host, token


def _discovered(name: str) -> tuple[str | None, str]:
    """Return the device ID and the model in a name like viomi-vacuum-v8_miio123."""
    match = re.search(r"_miio(\d+)", name)
    model = name.split("_", 1)[0].split(".", 1)[0].replace("-", ".")
    return (match.group(1) if match else None), model


def _data_uri(image: bytes) -> str:
    kind = "png" if image.startswith(b"\x89PNG") else "jpeg"
    return f"data:image/{kind};base64,{base64.b64encode(image).decode()}"


class _CloudLogin:
    """The QR code login, shared by the config, reauth and options flows."""

    def __init__(self, hass: HomeAssistant) -> None:
        self.hass = hass
        # Released when the flow ends: flows have no entry that would do it.
        self._http = async_create_clientsession(hass, auto_cleanup=False)
        self.cloud = XiaomiCloud(self._http)
        self.qr: QrLogin | None = None
        self.task: asyncio.Task[None] | None = None
        self.session: CloudSession | None = None
        self.devices: list[CloudDevice] = []
        self.error: str | None = None

    async def start(self) -> None:
        """Get a QR code and start waiting for the login."""
        self.qr = await self.cloud.qr_start()
        self.task = self.hass.async_create_task(
            self._finish(), "viomi_vacuum_v8 QR login"
        )

    def placeholders(self) -> dict[str, str]:
        assert self.qr is not None
        return {"qr_image": _data_uri(self.qr.image), "login_url": self.qr.login_url}

    async def _finish(self) -> None:
        assert self.qr is not None
        try:
            self.session = await self.cloud.qr_wait(self.qr)
            self.devices = await self.cloud.devices()
        except XiaomiCloudError as err:
            _LOGGER.warning("Xiaomi cloud login failed: %s", err)
            self.error = "cloud_login_failed"

    def cancel(self) -> None:
        """Stop waiting for the login, and close its HTTP session."""
        if self.task is not None and not self.task.done():
            self.task.cancel()
        self._http.detach()

    def device(
        self, did: str | None, *, mac: str | None = None, host: str | None = None
    ) -> CloudDevice | None:
        """Return the robot with this ID, else with this MAC or IP address."""
        for matches in (
            lambda device: device.did == did,
            lambda device: bool(mac and device.mac and format_mac(device.mac) == mac),
            lambda device: bool(host and device.local_ip == host),
        ):
            if found := next(
                (device for device in self.devices if matches(device)), None
            ):
                return found
        return None

    def robots(self) -> list[CloudDevice]:
        """Return the Viomi robots of the account."""
        return [
            device for device in self.devices if device.model.startswith(_ROBOT_MODELS)
        ]

    def stored(self, device: CloudDevice) -> dict[str, Any]:
        """Return what the entry keeps of the login."""
        assert self.session is not None
        return {"session": self.session.as_dict(), "device": device.as_dict()}


class _CloudSteps:
    """Steps that log in to the Xiaomi cloud with a QR code.

    The class using it implements async_step_cloud_done().
    """

    _login: _CloudLogin | None = None

    async def async_step_cloud_qr(
        self, user_input: dict[str, Any] | None = None
    ) -> ConfigFlowResult:
        """Show the QR code until the login is done."""
        if self._login is None:
            self._login = _CloudLogin(self.hass)  # type: ignore[attr-defined]
            try:
                await self._login.start()
            except XiaomiCloudError as err:
                _LOGGER.warning("No QR code from the Xiaomi cloud: %s", err)
                self._login.cancel()
                self._login = None
                return self.async_abort(reason="cloud_unavailable")  # type: ignore[attr-defined]
        assert self._login.task is not None
        if not self._login.task.done():
            return self.async_show_progress(  # type: ignore[attr-defined]
                step_id="cloud_qr",
                progress_action="qr_login",
                progress_task=self._login.task,
                description_placeholders=self._login.placeholders(),
            )
        if self._login.session is None:
            return self.async_show_progress_done(next_step_id="cloud_failed")  # type: ignore[attr-defined]
        return self.async_show_progress_done(next_step_id="cloud_done")  # type: ignore[attr-defined]

    async def async_step_cloud_failed(
        self, user_input: dict[str, Any] | None = None
    ) -> ConfigFlowResult:
        """Tell why the login didn't work."""
        error = None
        if self._login is not None:
            error = self._login.error
            self._login.cancel()
            self._login = None  # a new attempt gets a new QR code
        return self.async_abort(reason=error or "cloud_login_failed")  # type: ignore[attr-defined]

    @callback
    def async_remove(self) -> None:
        """The flow ended: stop waiting for a login, if one runs."""
        if self._login is not None:
            self._login.cancel()


class ViomiConfigFlow(_CloudSteps, ConfigFlow, domain=DOMAIN):
    """Set up a Viomi robot."""

    VERSION = 1

    def __init__(self) -> None:
        """Start a flow."""
        self._title = DEFAULT_NAME
        self._data: dict[str, Any] = {}
        self._suggested: dict[str, Any] = {}
        self._robots: list[CloudDevice] = []

    @staticmethod
    @callback
    def async_get_options_flow(config_entry: ConfigEntry) -> ViomiOptionsFlow:
        """Return the options flow."""
        return ViomiOptionsFlow()

    # Setup by the user

    async def async_step_user(
        self, user_input: dict[str, Any] | None = None
    ) -> ConfigFlowResult:
        """Find the robot with a Xiaomi login, or enter its token."""
        return self.async_show_menu(step_id="user", menu_options=["cloud_qr", "manual"])

    async def async_step_manual(
        self,
        user_input: dict[str, Any] | None = None,
        errors: dict[str, str] | None = None,
    ) -> ConfigFlowResult:
        """Ask for the IP address and the token."""
        errors = dict(errors or {})
        if user_input is not None:
            if (normalized := _normalized(user_input, errors)) is not None:
                host, token = normalized
                try:
                    unique_id, info = await _validate(host, token)
                except _ValidationError as err:
                    errors["base"] = err.key
                else:
                    await self.async_set_unique_id(unique_id, raise_on_progress=False)
                    self._abort_if_unique_id_configured(
                        updates={CONF_HOST: host, CONF_TOKEN: token}
                    )
                    self._title = user_input.get(CONF_NAME) or self._title
                    self._data = _entry_data(host, token, info)
                    if self._login is not None and (
                        device := self._login.device(
                            unique_id, mac=self._data.get(CONF_MAC), host=host
                        )
                    ):
                        # Logged in already, the robot just didn't answer there.
                        return self._create({CONF_CLOUD: self._login.stored(device)})
                    return await self.async_step_map()
        return self.async_show_form(
            step_id="manual",
            data_schema=self.add_suggested_values_to_schema(
                _connection_schema(name=True), user_input or self._suggested
            ),
            errors=errors,
            description_placeholders={"extractor_url": _EXTRACTOR_URL},
        )

    async def async_step_map(
        self, user_input: dict[str, Any] | None = None
    ) -> ConfigFlowResult:
        """Offer the Xiaomi cloud login for the floor plan."""
        return self.async_show_menu(step_id="map", menu_options=["cloud_qr", "finish"])

    async def async_step_finish(
        self, user_input: dict[str, Any] | None = None
    ) -> ConfigFlowResult:
        """Create the entry without the cloud map."""
        return self._create({})

    def _create(self, extra: dict[str, Any]) -> ConfigFlowResult:
        return self.async_create_entry(title=self._title, data={**self._data, **extra})

    # The Xiaomi login

    async def async_step_cloud_done(
        self, user_input: dict[str, Any] | None = None
    ) -> ConfigFlowResult:
        """Use the login: add the robot, or save the login of a known one."""
        assert self._login is not None and self._login.session is not None
        if self.source == SOURCE_REAUTH:
            return await self._async_reauth_with_cloud()
        if self.unique_id is not None:
            # The robot is known: discovered, or entered by hand before.
            device = self._login.device(
                self.unique_id,
                mac=self._data.get(CONF_MAC) or self._suggested.get(CONF_MAC),
                host=self._data.get(CONF_HOST) or self._suggested.get(CONF_HOST),
            )
            if device is None:
                return self.async_abort(reason="cloud_device_not_found")
            if self._data:
                return self._create({CONF_CLOUD: self._login.stored(device)})
            return await self._async_add_cloud_robot(device)
        self._robots = self._login.robots()
        if not self._robots:
            return self.async_abort(reason="no_cloud_robots")
        if len(self._robots) == 1:
            return await self._async_add_cloud_robot(self._robots[0])
        return await self.async_step_cloud_pick()

    async def async_step_cloud_pick(
        self, user_input: dict[str, Any] | None = None
    ) -> ConfigFlowResult:
        """Pick one of the robots of the account."""
        if user_input is not None:
            device = next(
                robot for robot in self._robots if robot.did == user_input["robot"]
            )
            return await self._async_add_cloud_robot(device)
        configured = {entry.unique_id for entry in self._async_current_entries()}
        options = [
            SelectOptionDict(
                value=robot.did,
                label=f"{robot.name or robot.model} ({robot.model}, "
                f"{robot.local_ip or 'no IP address'})"
                + (" - already set up" if robot.did in configured else ""),
            )
            for robot in self._robots
        ]
        return self.async_show_form(
            step_id="cloud_pick",
            data_schema=vol.Schema(
                {
                    vol.Required("robot"): SelectSelector(
                        SelectSelectorConfig(options=options)
                    )
                }
            ),
        )

    async def _async_add_cloud_robot(self, device: CloudDevice) -> ConfigFlowResult:
        """Add a robot from the cloud, once it answers on the network."""
        assert self._login is not None
        await self.async_set_unique_id(device.did, raise_on_progress=False)
        self._title = device.name or DEFAULT_NAME
        # A discovered address is fresher than the one the cloud remembers.
        host = self._suggested.get(CONF_HOST) or device.local_ip
        token = device.valid_token
        error = "cloud_no_token"
        info: dict[str, Any] | None = None
        if host and token:
            try:
                unique_id, info = await _validate(host, token)
            except _ValidationError as err:
                error = err.key
            else:
                # The token of the robot worked: it is the robot, also if its
                # network ID isn't the one the cloud lists.
                await self.async_set_unique_id(unique_id, raise_on_progress=False)
        assert self.unique_id is not None
        entry = self.hass.config_entries.async_entry_for_domain_unique_id(
            DOMAIN, self.unique_id
        )
        if entry is not None and entry.source != SOURCE_IGNORE:
            # Set up already: keep the login, and the address and token if they work.
            updates: dict[str, Any] = {CONF_CLOUD: self._login.stored(device)}
            if info is not None and host and token:
                updates |= {CONF_HOST: host, CONF_TOKEN: token}
            return self.async_update_reload_and_abort(
                entry, data_updates=updates, reason="already_configured"
            )
        if info is not None and host and token:
            self._data = _entry_data(host, token, info)
            if CONF_MAC not in self._data and device.mac:
                self._data[CONF_MAC] = format_mac(device.mac)
            return self._create({CONF_CLOUD: self._login.stored(device)})
        # The cloud has no token, or the robot doesn't answer at its address.
        self._suggested = {
            CONF_HOST: host or "",
            CONF_TOKEN: token or "",
            CONF_NAME: self._title,
        }
        return await self.async_step_manual(errors={"base": error})

    # Discovery

    async def async_step_zeroconf(
        self, discovery_info: ZeroconfServiceInfo
    ) -> ConfigFlowResult:
        """A robot announced itself (mDNS)."""
        name = discovery_info.name.lower()
        if not name.startswith(ZEROCONF_PREFIX):
            return self.async_abort(reason="not_supported")
        properties = discovery_info.properties
        mac = properties.get("mac")
        if not mac and (
            match := re.search(r"mac=(\w+)", str(properties.get("poch", "")))
        ):
            mac = match.group(1)
        did, model = _discovered(name)
        return await self._async_discovered(discovery_info.host, mac, did, model)

    async def async_step_dhcp(
        self, discovery_info: DhcpServiceInfo
    ) -> ConfigFlowResult:
        """A robot joined the network, possibly with a new address."""
        did, model = _discovered(discovery_info.hostname)
        return await self._async_discovered(
            discovery_info.ip, discovery_info.macaddress, did, model
        )

    async def _async_discovered(
        self, host: str, mac: str | None, did: str | None, model: str
    ) -> ConfigFlowResult:
        """Follow a known robot to its new address, or offer a new one."""
        mac = format_mac(mac) if mac else None
        for entry in self._async_current_entries(include_ignore=False):
            if (
                (did and entry.unique_id == did)
                or (mac and entry.data.get(CONF_MAC) == mac)
                # Imported while the robot was offline: no ID yet, same address.
                or (entry.unique_id is None and entry.data.get(CONF_HOST) == host)
            ):
                if entry.data.get(CONF_HOST) != host:
                    _LOGGER.info("%s is at %s now", entry.title, host)
                    self.hass.config_entries.async_update_entry(
                        entry, data={**entry.data, CONF_HOST: host}
                    )
                    if entry.state is ConfigEntryState.SETUP_RETRY:
                        self.hass.config_entries.async_schedule_reload(entry.entry_id)
                return self.async_abort(reason="already_configured")
        if not model.startswith(_ROBOT_MODELS):
            return self.async_abort(reason="not_supported")
        if did is None and (did := await _hello_id(host)) is None:
            return self.async_abort(reason="cannot_connect")
        await self.async_set_unique_id(did)
        self._abort_if_unique_id_configured()
        self._suggested = {CONF_HOST: host, CONF_MAC: mac}
        self._title = DEFAULT_NAME
        self.context["title_placeholders"] = {"name": f"{model} ({host})"}
        return await self.async_step_discovery_confirm()

    async def async_step_discovery_confirm(
        self, user_input: dict[str, Any] | None = None
    ) -> ConfigFlowResult:
        """Ask how to get the token of the discovered robot."""
        return self.async_show_menu(
            step_id="discovery_confirm",
            menu_options=["cloud_qr", "manual"],
            description_placeholders={"host": self._suggested.get(CONF_HOST, "")},
        )

    # YAML of the old version

    async def async_step_import(self, import_data: dict[str, Any]) -> ConfigFlowResult:
        """Import the YAML configuration of the old version.

        The entry is created even if the robot is offline right now, so the
        old configuration is never lost; the unique ID follows on first setup.
        """
        try:
            host = normalize_host(import_data[CONF_HOST])
            token = normalize_token(import_data[CONF_TOKEN])
        except ValueError:
            return self.async_abort(reason="invalid_token")
        # The token names the robot even if its address changed since.
        self._async_abort_entries_match({CONF_HOST: host})
        self._async_abort_entries_match({CONF_TOKEN: token})
        data: dict[str, Any] = {CONF_HOST: host, CONF_TOKEN: token, CONF_MODEL: None}
        try:
            unique_id, info = await _validate(host, token)
        except _ValidationError as err:
            _LOGGER.warning(
                "Importing %s from YAML although it does not answer right now (%s)",
                host,
                err.key,
            )
        else:
            data = _entry_data(host, token, info)
            await self.async_set_unique_id(unique_id)
            self._abort_if_unique_id_configured()
        return self.async_create_entry(
            title=import_data.get(CONF_NAME) or DEFAULT_NAME, data=data
        )

    # Reauthentication: a new token, or a new Xiaomi login

    async def async_step_reauth(self, entry_data: dict[str, Any]) -> ConfigFlowResult:
        """The robot ignores the token, or the Xiaomi login expired."""
        # Kept in the context, where coordinator.py finds the flows for the token.
        context = cast(dict[str, Any], self.context)
        context[REAUTH_REASON] = entry_data.get(REAUTH_REASON, REAUTH_CLOUD)
        return await self.async_step_reauth_confirm()

    async def async_step_reauth_confirm(
        self, user_input: dict[str, Any] | None = None
    ) -> ConfigFlowResult:
        """Offer a new Xiaomi login (it brings the token too) or a new token."""
        return self.async_show_menu(
            step_id="reauth_confirm",
            menu_options=["cloud_qr", "reauth_token"],
            description_placeholders={"name": self._get_reauth_entry().title},
        )

    async def async_step_reauth_token(
        self, user_input: dict[str, Any] | None = None
    ) -> ConfigFlowResult:
        """Ask for the new token."""
        entry = self._get_reauth_entry()
        errors: dict[str, str] = {}
        if user_input is not None:
            if (normalized := _normalized(user_input, errors)) is not None:
                host, token = normalized
                try:
                    unique_id, _info = await _validate(host, token)
                except _ValidationError as err:
                    errors["base"] = err.key
                else:
                    if entry.unique_id is not None:
                        await self.async_set_unique_id(unique_id)
                        self._abort_if_unique_id_mismatch(reason="wrong_device")
                    return self.async_update_reload_and_abort(
                        entry, data_updates={CONF_HOST: host, CONF_TOKEN: token}
                    )
        return self.async_show_form(
            step_id="reauth_token",
            data_schema=self.add_suggested_values_to_schema(
                _connection_schema(name=False),
                user_input or {CONF_HOST: entry.data[CONF_HOST]},
            ),
            errors=errors,
            description_placeholders={"extractor_url": _EXTRACTOR_URL},
        )

    async def _async_reauth_with_cloud(self) -> ConfigFlowResult:
        """Save the new login, and the robot's address and token if they work."""
        assert self._login is not None
        entry = self._get_reauth_entry()
        device = self._login.device(
            entry.unique_id,
            mac=entry.data.get(CONF_MAC),
            host=entry.data.get(CONF_HOST),
        )
        if device is None:
            return self.async_abort(reason="cloud_device_not_found")
        updates: dict[str, Any] = {CONF_CLOUD: self._login.stored(device)}
        host = device.local_ip or entry.data[CONF_HOST]
        if (token := device.valid_token) is not None:
            try:
                unique_id, _info = await _validate(host, token)
            except _ValidationError as err:
                _LOGGER.debug("The token from the cloud does not work: %s", err.key)
            else:
                if unique_id == entry.unique_id:
                    updates |= {CONF_HOST: host, CONF_TOKEN: token}
        return self.async_update_reload_and_abort(entry, data_updates=updates)

    # Reconfiguration

    async def async_step_reconfigure(
        self, user_input: dict[str, Any] | None = None
    ) -> ConfigFlowResult:
        """Change the IP address or the token."""
        entry = self._get_reconfigure_entry()
        errors: dict[str, str] = {}
        if user_input is not None:
            if (normalized := _normalized(user_input, errors)) is not None:
                host, token = normalized
                try:
                    unique_id, _info = await _validate(host, token)
                except _ValidationError as err:
                    errors["base"] = err.key
                else:
                    if entry.unique_id is not None:
                        await self.async_set_unique_id(unique_id)
                        self._abort_if_unique_id_mismatch(reason="wrong_device")
                    return self.async_update_reload_and_abort(
                        entry, data_updates={CONF_HOST: host, CONF_TOKEN: token}
                    )
        return self.async_show_form(
            step_id="reconfigure",
            data_schema=self.add_suggested_values_to_schema(
                _connection_schema(name=False),
                user_input or {CONF_HOST: entry.data[CONF_HOST]},
            ),
            errors=errors,
            description_placeholders={"extractor_url": _EXTRACTOR_URL},
        )


class ViomiOptionsFlow(_CloudSteps, OptionsFlowWithReload):
    """Options of a robot, and the Xiaomi cloud login for the map."""

    async def async_step_init(
        self, user_input: dict[str, Any] | None = None
    ) -> ConfigFlowResult:
        """Pick what to change."""
        menu = ["settings", "cloud_qr"]
        if CONF_CLOUD in self.config_entry.data:
            menu.append("cloud_logout")
        return self.async_show_menu(step_id="init", menu_options=menu)

    async def async_step_settings(
        self, user_input: dict[str, Any] | None = None
    ) -> ConfigFlowResult:
        """Show the options."""
        errors: dict[str, str] = {}
        if user_input is not None:
            try:
                parse_rooms(user_input.get(CONF_ROOMS, ""))
            except ValueError:
                errors[CONF_ROOMS] = "invalid_rooms"
            else:
                return self.async_create_entry(data=user_input)
        schema = vol.Schema(
            {
                vol.Optional(
                    CONF_AUTO_MOP_MODE, default=DEFAULT_AUTO_MOP_MODE
                ): BooleanSelector(),
                vol.Optional(CONF_ROOMS, default=""): TextSelector(
                    TextSelectorConfig(multiline=True)
                ),
                vol.Optional(
                    CONF_LIVE_INTERVAL, default=DEFAULT_LIVE_INTERVAL
                ): NumberSelector(
                    NumberSelectorConfig(
                        min=1,
                        max=30,
                        step=1,
                        unit_of_measurement="s",
                        mode=NumberSelectorMode.BOX,
                    )
                ),
                vol.Optional(
                    CONF_CLOUD_INTERVAL, default=DEFAULT_CLOUD_INTERVAL
                ): NumberSelector(
                    NumberSelectorConfig(
                        min=5,
                        max=300,
                        step=1,
                        unit_of_measurement="s",
                        mode=NumberSelectorMode.BOX,
                    )
                ),
                vol.Optional(
                    CONF_REQUEST_UPLOAD, default=DEFAULT_REQUEST_UPLOAD
                ): BooleanSelector(),
            }
        )
        return self.async_show_form(
            step_id="settings",
            data_schema=self.add_suggested_values_to_schema(
                schema, user_input or self.config_entry.options
            ),
            errors=errors,
        )

    async def async_step_cloud_done(
        self, user_input: dict[str, Any] | None = None
    ) -> ConfigFlowResult:
        """Save the login and reload, so the map appears."""
        assert self._login is not None
        entry = self.config_entry
        device = self._login.device(
            entry.unique_id,
            mac=entry.data.get(CONF_MAC),
            host=entry.data.get(CONF_HOST),
        )
        if device is None:
            return self.async_abort(reason="cloud_device_not_found")
        self.hass.config_entries.async_update_entry(
            entry, data={**entry.data, CONF_CLOUD: self._login.stored(device)}
        )
        self.hass.config_entries.async_schedule_reload(entry.entry_id)
        return self.async_create_entry(data=dict(entry.options))

    async def async_step_cloud_logout(
        self, user_input: dict[str, Any] | None = None
    ) -> ConfigFlowResult:
        """Forget the Xiaomi cloud login."""
        entry = self.config_entry
        data = {key: value for key, value in entry.data.items() if key != CONF_CLOUD}
        self.hass.config_entries.async_update_entry(entry, data=data)
        self.hass.config_entries.async_schedule_reload(entry.entry_id)
        return self.async_create_entry(data=dict(entry.options))
