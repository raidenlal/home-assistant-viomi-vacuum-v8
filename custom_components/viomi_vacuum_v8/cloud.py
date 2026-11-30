"""Xiaomi cloud: QR code login, the robots of the account, and the map file.

ViomiCloudLink, at the end, is the login stored in a config entry.

The robot keeps no map on the LAN API; it uploads it to the Xiaomi cloud,
where the Mi Home app reads it. This client does the same. The login scans a
QR code (or opens a link) on Xiaomi's own login page, so no password is ever
entered into Home Assistant, and captchas and 2FA happen on Xiaomi's side.
The device list of the account also has the token and the IP address of
every robot, which is how the token is found without extra tools.

The request signing and the encryption follow the Xiaomi Cloud Map Extractor
and the Xiaomi Cloud Tokens Extractor by Piotr Machowski (MIT License,
Copyright (c) 2020 Piotr Machowski).
"""

from __future__ import annotations

import asyncio
import base64
from collections.abc import Awaitable, Callable
from dataclasses import asdict, dataclass
import hashlib
import json
import logging
import os
import random
import time
from typing import Any

from aiohttp import ClientError, ClientResponse, ClientSession, ClientTimeout
from yarl import URL

from homeassistant.config_entries import ConfigEntry
from homeassistant.core import HomeAssistant, callback
from homeassistant.helpers.aiohttp_client import async_create_clientsession

from .const import CONF_CLOUD, REAUTH_CLOUD, REAUTH_REASON

_LOGGER = logging.getLogger(__name__)

# The servers, Europe first. "cn" is the mainland China server.
SERVERS: tuple[str, ...] = ("de", "us", "cn", "ru", "sg", "in", "i2", "tw")

_ACCOUNT = "https://account.xiaomi.com"
_SERVICE_LOGIN = f"{_ACCOUNT}/pass/serviceLogin?sid=xiaomiio&_json=true"
_TIMEOUT = ClientTimeout(total=20)


class XiaomiCloudError(Exception):
    """The cloud did not do what was asked."""


class XiaomiCloudAuthError(XiaomiCloudError):
    """The login is no longer valid."""


@dataclass(slots=True)
class CloudSession:
    """A logged in session, as stored in the config entry."""

    user_id: str
    ssecurity: str
    service_token: str
    pass_token: str | None
    client_id: str
    expires: float
    c_user_id: str | None = None

    def as_dict(self) -> dict[str, Any]:
        """Return the session as a dict for storage."""
        return asdict(self)

    @classmethod
    def from_dict(cls, data: dict[str, Any]) -> CloudSession:
        """Restore a stored session."""
        return cls(
            user_id=str(data["user_id"]),
            ssecurity=str(data["ssecurity"]),
            service_token=str(data["service_token"]),
            pass_token=data.get("pass_token"),
            client_id=str(data.get("client_id") or _random_text(6)),
            expires=float(data.get("expires", 0)),
            c_user_id=data.get("c_user_id"),
        )


@dataclass(frozen=True, slots=True)
class QrLogin:
    """A started QR code login."""

    image: bytes
    login_url: str
    long_polling_url: str
    timeout: float


@dataclass(frozen=True, slots=True)
class CloudDevice:
    """A robot as the cloud knows it.

    token, local_ip and mac are what the cloud reports right now; they are
    not stored with the device (the entry keeps the token on its own).
    """

    server: str
    owner_id: str
    did: str
    name: str
    model: str
    token: str | None = None
    local_ip: str | None = None
    mac: str | None = None

    def as_dict(self) -> dict[str, str]:
        """Return what is stored to find the map of this robot again."""
        return {
            "server": self.server,
            "owner_id": self.owner_id,
            "did": self.did,
            "name": self.name,
            "model": self.model,
        }

    @classmethod
    def from_dict(cls, data: dict[str, Any]) -> CloudDevice:
        """Restore a stored device."""
        return cls(
            server=str(data["server"]),
            owner_id=str(data["owner_id"]),
            did=str(data["did"]),
            name=str(data.get("name", "")),
            model=str(data.get("model", "")),
        )

    @property
    def valid_token(self) -> str | None:
        """Return the token if it can be one: 32 hex characters, not all zero."""
        token = (self.token or "").strip().lower()
        if len(token) != 32 or token in ("0" * 32, "f" * 32):
            return None
        try:
            bytes.fromhex(token)
        except ValueError:
            return None
        return token


def _random_text(length: int, first: int = 97, last: int = 122) -> str:
    return "".join(chr(random.randint(first, last)) for _ in range(length))


def _user_agent() -> str:
    return (
        f"{_random_text(18)}-{_random_text(13, 65, 69)} "
        "APP/com.xiaomi.mihome APPV/10.5.201"
    )


def _to_json(text: str) -> Any:
    return json.loads(text.replace("&&&START&&&", "", 1))


def rc4(key: bytes, data: bytes) -> bytes:
    """RC4 with the first 1024 bytes of the key stream dropped, as Xiaomi does."""
    state = list(range(256))
    j = 0
    for i in range(256):
        j = (j + state[i] + key[i % len(key)]) & 0xFF
        state[i], state[j] = state[j], state[i]
    i = j = 0
    out = bytearray()
    for index in range(1024 + len(data)):
        i = (i + 1) & 0xFF
        j = (j + state[i]) & 0xFF
        state[i], state[j] = state[j], state[i]
        if index >= 1024:
            out.append(data[index - 1024] ^ state[(state[i] + state[j]) & 0xFF])
    return bytes(out)


def _nonce() -> str:
    millis = int(time.time() * 1000)
    return base64.b64encode(
        os.urandom(8) + (millis // 60000).to_bytes(4, "big")
    ).decode()


def _signed_nonce(ssecurity: str, nonce: str) -> str:
    digest = hashlib.sha256(
        base64.b64decode(ssecurity) + base64.b64decode(nonce)
    ).digest()
    return base64.b64encode(digest).decode()


def _signature(method: str, url: str, signed_nonce: str, params: dict[str, str]) -> str:
    parts = [method.upper(), url.split("com", 1)[1].replace("/app/", "/")]
    parts += [f"{key}={value}" for key, value in params.items()]
    parts.append(signed_nonce)
    return base64.b64encode(hashlib.sha1("&".join(parts).encode()).digest()).decode()


def encrypt_params(
    url: str, signed_nonce: str, nonce: str, params: dict[str, str], ssecurity: str
) -> dict[str, str]:
    """Sign and encrypt the parameters of an API call."""
    key = base64.b64decode(signed_nonce)
    fields = dict(params)
    fields["rc4_hash__"] = _signature("POST", url, signed_nonce, fields)
    fields = {
        name: base64.b64encode(rc4(key, value.encode())).decode()
        for name, value in fields.items()
    }
    fields["signature"] = _signature("POST", url, signed_nonce, fields)
    fields["ssecurity"] = ssecurity
    fields["_nonce"] = nonce
    return fields


def api_url(server: str) -> str:
    """Return the API base URL of a server."""
    return f"https://{'' if server == 'cn' else server + '.'}api.io.mi.com/app"


def _result(answer: Any) -> dict[str, Any]:
    result = answer.get("result") if isinstance(answer, dict) else None
    return result if isinstance(result, dict) else {}


class XiaomiCloud:
    """Talk to the Xiaomi cloud with one HTTP session."""

    def __init__(
        self, session: ClientSession, cloud: CloudSession | None = None
    ) -> None:
        """Use the given aiohttp session (with its own cookie jar)."""
        self._http = session
        self.session = cloud
        self._agent = _user_agent()
        self._client_id = cloud.client_id if cloud else _random_text(6)

    async def _get(self, url: str | URL, **kwargs: Any) -> ClientResponse:
        headers = {"User-Agent": self._agent, **kwargs.pop("headers", {})}
        kwargs.setdefault("timeout", _TIMEOUT)
        try:
            return await self._http.get(url, headers=headers, **kwargs)
        except (ClientError, TimeoutError) as err:
            raise XiaomiCloudError(f"Cannot reach {URL(str(url)).host}: {err}") from err

    def _login_cookies(self) -> dict[str, str]:
        return {"sdkVersion": "accountsdk-18.8.15", "deviceId": self._client_id}

    # Login

    async def qr_start(self) -> QrLogin:
        """Start a QR code login and return the code and the login link."""
        params: dict[str, str] = {
            "_qrsize": "480",
            "qs": "%3Fsid%3Dxiaomiio%26_json%3Dtrue",
            "callback": "https://sts.api.io.mi.com/sts",
            "_hasLogo": "false",
            "sid": "xiaomiio",
            "serviceParam": "",
            "_locale": "en_GB",
        }
        response = await self._get(_SERVICE_LOGIN, cookies=self._login_cookies())
        try:
            login = _to_json(await response.text())
            params.update(
                qs=login["qs"],
                callback=login["callback"],
                _sign=login["_sign"],
                serviceParam=URL(login["location"]).query.get("serviceParam", ""),
            )
        except KeyError, ValueError, TypeError, ClientError:
            _LOGGER.debug("serviceLogin without login parameters, using the defaults")
        params["_dc"] = str(int(time.time() * 1000))
        response = await self._get(
            f"{_ACCOUNT}/longPolling/loginUrl",
            params=params,
            cookies=self._login_cookies(),
        )
        try:
            data = _to_json(await response.text())
        except (ValueError, ClientError) as err:
            raise XiaomiCloudError("Unexpected answer to the QR code request") from err
        if not isinstance(data, dict) or data.get("code") != 0 or "qr" not in data:
            desc = data.get("desc") if isinstance(data, dict) else data
            raise XiaomiCloudError(f"No QR code: {desc}")
        qr_response = await self._get(data["qr"])
        if qr_response.status != 200:
            raise XiaomiCloudError(f"No QR code image (status {qr_response.status})")
        return QrLogin(
            image=await qr_response.read(),
            login_url=await self._browser_login_url(str(data["loginUrl"])),
            long_polling_url=str(data["lp"]),
            timeout=float(data.get("timeout") or 300),
        )

    async def _browser_login_url(self, login_url: str) -> str:
        """Return the login link in a form that a signed-out browser can use.

        loginUrl redirects to serviceLogin with the _json=true the QR request
        asked for, so a browser without a Xiaomi session gets JSON instead of
        the sign-in form. The redirect is resolved here and the flag dropped.
        Anything unexpected keeps the link as it is.
        """
        try:
            response = await self._get(login_url, allow_redirects=False)
        except XiaomiCloudError:
            return login_url
        location = response.headers.get("Location")
        if not location:
            return login_url
        target = URL(location)
        if "_json" not in target.query:
            return login_url
        return str(target.without_query_params("_json"))

    async def qr_wait(self, qr: QrLogin) -> CloudSession:
        """Wait until the QR code is scanned and confirmed, then finish the login."""
        deadline = time.monotonic() + qr.timeout
        while True:
            if time.monotonic() > deadline:
                raise XiaomiCloudError("The QR code expired")
            try:
                response = await self._http.get(
                    qr.long_polling_url,
                    headers={"User-Agent": self._agent, "Connection": "keep-alive"},
                    timeout=ClientTimeout(total=30),
                )
            except TimeoutError:
                continue  # nobody scanned yet: poll again
            except ClientError as err:
                raise XiaomiCloudError(f"Login polling failed: {err}") from err
            if response.status == 200:
                break
            await asyncio.sleep(2)
        try:
            data = _to_json(await response.text())
        except (ValueError, ClientError) as err:
            raise XiaomiCloudError("Unexpected answer to the login") from err
        if not isinstance(data, dict) or data.get("code") != 0:
            desc = data.get("desc") if isinstance(data, dict) else data
            raise XiaomiCloudError(f"Login failed: {desc}")
        for key in ("userId", "ssecurity", "location"):
            if not data.get(key):
                raise XiaomiCloudError(f"The login returned no {key}")
        max_age = _cookie_max_age(response, "userId")
        token_response = await self._get(data["location"])
        if (cookie := token_response.cookies.get("serviceToken")) is None:
            raise XiaomiCloudError("The login returned no service token")
        self.session = CloudSession(
            user_id=str(data["userId"]),
            ssecurity=str(data["ssecurity"]),
            service_token=cookie.value,
            pass_token=data.get("passToken"),
            client_id=self._client_id,
            expires=time.time() + max_age,
            c_user_id=data.get("cUserId"),
        )
        return self.session

    async def refresh(self) -> CloudSession:
        """Get a new service token with the pass token of the login."""
        session = self._require_session()
        if not session.pass_token:
            raise XiaomiCloudAuthError("No pass token stored, log in again")
        cookies = {
            **self._login_cookies(),
            "userId": session.user_id,
            "passToken": session.pass_token,
        }
        response = await self._get(_SERVICE_LOGIN, cookies=cookies)
        try:
            data = _to_json(await response.text())
        except (ValueError, ClientError) as err:
            raise XiaomiCloudError(
                "Unexpected answer when refreshing the login"
            ) from err
        if (
            not isinstance(data, dict)
            or data.get("code") != 0
            or not data.get("ssecurity")
            or not data.get("location")
        ):
            raise XiaomiCloudAuthError("The login expired")
        max_age = _cookie_max_age(response, "userId")
        token_response = await self._get(data["location"])
        if (cookie := token_response.cookies.get("serviceToken")) is None:
            raise XiaomiCloudAuthError("Refreshing the login returned no service token")
        session.ssecurity = str(data["ssecurity"])
        session.service_token = cookie.value
        session.pass_token = data.get("passToken") or session.pass_token
        session.c_user_id = data.get("cUserId") or session.c_user_id
        session.expires = time.time() + max_age
        return session

    def _require_session(self) -> CloudSession:
        if self.session is None:
            raise XiaomiCloudAuthError("Not logged in")
        return self.session

    # API

    async def call(self, server: str, path: str, data: dict[str, Any]) -> Any:
        """Call an API method; data is sent as the JSON parameter "data"."""
        session = self._require_session()
        url = f"{api_url(server)}{path}"
        nonce = _nonce()
        signed = _signed_nonce(session.ssecurity, nonce)
        fields = encrypt_params(
            url,
            signed,
            nonce,
            {"data": json.dumps(data, separators=(",", ":"))},
            session.ssecurity,
        )
        cookies = {
            "userId": session.user_id,
            "yetAnotherServiceToken": session.service_token,
            "serviceToken": session.service_token,
            "locale": "en_GB",
            "timezone": "GMT+00:00",
            "is_daylight": "0",
            "dst_offset": "0",
            "channel": "MI_APP_STORE",
        }
        if session.c_user_id:
            cookies["cUserId"] = session.c_user_id
        headers = {
            "User-Agent": self._agent,
            "Accept-Encoding": "identity",
            "Content-Type": "application/x-www-form-urlencoded",
            "x-xiaomi-protocal-flag-cli": "PROTOCAL-HTTP2",
            "MIOT-ENCRYPT-ALGORITHM": "ENCRYPT-RC4",
        }
        try:
            response = await self._http.post(
                url, headers=headers, cookies=cookies, params=fields, timeout=_TIMEOUT
            )
            text = await response.text()
        except (ClientError, TimeoutError) as err:
            raise XiaomiCloudError(f"Cannot reach {server}: {err}") from err
        if response.status in (401, 403):
            raise XiaomiCloudAuthError(f"Not authorized ({response.status})")
        if response.status != 200:
            raise XiaomiCloudError(f"{path} failed with status {response.status}")
        try:
            decoded = rc4(base64.b64decode(signed), base64.b64decode(text))
            result = json.loads(decoded)
        except ValueError as err:
            raise XiaomiCloudError(f"Unexpected answer to {path}") from err
        if isinstance(result, dict) and result.get("code") not in (0, None):
            message = str(result.get("message", ""))
            if "auth" in message.lower():
                raise XiaomiCloudAuthError(message)
            raise XiaomiCloudError(f"{path}: {message} (code {result.get('code')})")
        return result

    async def _homes(self, server: str) -> list[tuple[int, str]]:
        """Return the homes on a server: own ones and shared ones, as (id, owner)."""
        user_id = self._require_session().user_id
        homes: dict[int, str] = {}
        answer = await self.call(
            server,
            "/v2/homeroom/gethome",
            {
                "fg": True,
                "fetch_share": True,
                "fetch_share_dev": True,
                "limit": 300,
                "app_ver": 7,
            },
        )
        result = _result(answer)
        for home in (result.get("homelist") or []) + (
            result.get("share_home_list") or []
        ):
            try:
                homes.setdefault(int(home["id"]), str(home.get("uid") or user_id))
            except KeyError, TypeError, ValueError:
                continue
        try:
            shared = await self.call(
                server,
                "/v2/user/get_device_cnt",
                {"fetch_own": True, "fetch_share": True},
            )
        except XiaomiCloudAuthError:
            raise
        except XiaomiCloudError as err:
            _LOGGER.debug("No shared homes on %s: %s", server, err)
        else:
            share = _result(shared).get("share")
            families = share.get("share_family") if isinstance(share, dict) else None
            for home in families or []:
                try:
                    homes.setdefault(int(home["home_id"]), str(home["home_owner"]))
                except KeyError, TypeError, ValueError:
                    continue
        return list(homes.items())

    async def _server_devices(self, server: str) -> list[CloudDevice]:
        devices: list[CloudDevice] = []
        for home_id, owner in await self._homes(server):
            try:
                answer = await self.call(
                    server,
                    "/v2/home/home_device_list",
                    {
                        "home_id": home_id,
                        "home_owner": int(owner) if owner.isdigit() else owner,
                        "limit": 200,
                        "get_split_device": True,
                        "support_smart_home": True,
                    },
                )
            except XiaomiCloudAuthError:
                raise
            except XiaomiCloudError as err:
                _LOGGER.debug("No devices in home %s on %s: %s", home_id, server, err)
                continue
            for device in _result(answer).get("device_info") or []:
                if not isinstance(device, dict) or not device.get("did"):
                    continue
                devices.append(
                    CloudDevice(
                        server=server,
                        owner_id=owner,
                        did=str(device["did"]),
                        name=str(device.get("name") or ""),
                        model=str(device.get("model") or ""),
                        token=device.get("token") or None,
                        local_ip=device.get("localip") or None,
                        mac=device.get("mac") or None,
                    )
                )
        return devices

    async def devices(self, servers: tuple[str, ...] = SERVERS) -> list[CloudDevice]:
        """Return the devices of the account on the given servers, also shared ones.

        Servers that can't be reached are skipped; a login that is no longer
        valid raises XiaomiCloudAuthError.
        """
        answers = await asyncio.gather(
            *(self._server_devices(server) for server in servers),
            return_exceptions=True,
        )
        found: dict[str, CloudDevice] = {}
        for server, answer in zip(servers, answers, strict=True):
            if isinstance(answer, XiaomiCloudAuthError):
                raise answer
            if isinstance(answer, BaseException):
                if not isinstance(answer, XiaomiCloudError):
                    raise answer
                _LOGGER.debug("No devices from %s: %s", server, answer)
                continue
            for device in answer:
                found.setdefault(device.did, device)
        return list(found.values())

    async def find_device(
        self, did: str, server: str | None = None
    ) -> CloudDevice | None:
        """Find a robot by its device ID: on its known server first, then everywhere."""
        if server in SERVERS:
            for device in await self.devices((server,)):
                if device.did == did:
                    return device
        others = tuple(name for name in SERVERS if name != server)
        for device in await self.devices(others):
            if device.did == did:
                return device
        return None

    async def map_file(self, device: CloudDevice) -> bytes | None:
        """Download the map file the robot uploaded last, or None if there's none."""
        obj_name = f"{device.owner_id}/{device.did}/0"
        url = None
        for path in (
            "/v2/home/get_interim_file_url",
            "/v2/home/get_interim_file_url_pro",
        ):
            answer = await self.call(device.server, path, {"obj_name": obj_name})
            url = _result(answer).get("url")
            if url:
                break
        if not url:
            return None
        response = await self._get(url)
        if response.status == 404:
            return None
        if response.status != 200:
            raise XiaomiCloudError(f"Map download failed with status {response.status}")
        try:
            return await response.read()
        except ClientError as err:
            raise XiaomiCloudError(f"Map download failed: {err}") from err


def _cookie_max_age(response: ClientResponse, name: str) -> float:
    """Return how long a cookie lives, 20 days if the server doesn't say."""
    cookie = response.cookies.get(name)
    if cookie is not None:
        try:
            max_age = float(cookie["max-age"])
        except KeyError, ValueError:
            pass
        else:
            if max_age > 0:
                return max_age
    return 20 * 24 * 3600.0


# The stored login of a config entry


class ViomiCloudLink:
    """The Xiaomi cloud login of one entry: kept fresh and stored.

    Used for the map, and to find the robot's address and token again.
    """

    def __init__(
        self,
        hass: HomeAssistant,
        entry: ConfigEntry,
        session: CloudSession,
        device: CloudDevice,
    ) -> None:
        """Use a stored login."""
        self.hass = hass
        self.entry = entry
        # Created during the setup, the session is released when the entry unloads.
        self.cloud = XiaomiCloud(async_create_clientsession(hass), session)
        self.device = device
        self.auth_failed = False

    @classmethod
    def from_entry(
        cls, hass: HomeAssistant, entry: ConfigEntry
    ) -> ViomiCloudLink | None:
        """Return the link of an entry, or None without a (readable) login."""
        stored = entry.data.get(CONF_CLOUD)
        if not stored:
            return None
        try:
            session = CloudSession.from_dict(stored["session"])
            device = CloudDevice.from_dict(stored["device"])
        except (KeyError, TypeError, ValueError) as err:
            _LOGGER.warning(
                "Ignoring the stored Xiaomi cloud login, it's damaged: %s", err
            )
            return None
        return cls(hass, entry, session, device)

    async def call[T](self, method: Callable[..., Awaitable[T]], *args: Any) -> T:
        """Call the cloud, refreshing an expired login once.

        A login that can't be refreshed starts a reauthentication.
        """
        try:
            session = self.cloud.session
            if session is not None and session.expires < time.time() + 3600:
                await self._refresh_login()
            try:
                result = await method(*args)
            except XiaomiCloudAuthError:
                await self._refresh_login()
                result = await method(*args)
        except XiaomiCloudAuthError:
            if not self.auth_failed:
                self.auth_failed = True
                self.entry.async_start_reauth(
                    self.hass, data={REAUTH_REASON: REAUTH_CLOUD}
                )
            raise
        self.auth_failed = False
        return result

    async def _refresh_login(self) -> None:
        session = await self.cloud.refresh()
        self._store(session=session.as_dict())
        _LOGGER.debug("Refreshed the Xiaomi cloud login")

    @callback
    def _store(self, **changes: Any) -> None:
        cloud = {**self.entry.data[CONF_CLOUD], **changes}
        if cloud != self.entry.data[CONF_CLOUD]:
            self.hass.config_entries.async_update_entry(
                self.entry, data={**self.entry.data, CONF_CLOUD: cloud}
            )

    async def lookup(self) -> tuple[str | None, str | None]:
        """Return the robot's current IP address and token, as the cloud knows them."""
        device = await self.call(
            self.cloud.find_device, self.device.did, self.device.server
        )
        if device is None:
            _LOGGER.debug("The Xiaomi cloud does not know %s any more", self.device.did)
            return None, None
        if device.as_dict() != self.device.as_dict():
            self.device = device
            self._store(device=device.as_dict())
        return device.local_ip, device.valid_token

    async def map_file(self) -> bytes | None:
        """Return the map file the robot uploaded last."""
        return await self.call(self.cloud.map_file, self.device)
