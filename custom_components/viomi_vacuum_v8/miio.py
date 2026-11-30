"""Asyncio client for the Xiaomi miIO LAN protocol.

The protocol is UDP on port 54321. Every packet starts with a 32-byte header:

    0-1   magic 0x2131
    2-3   packet length, header included
    4-7   unknown, 0 in requests
    8-11  device ID
    12-15 stamp: seconds, as counted by the device
    16-31 MD5 checksum of header bytes 0-15, the token and the payload

The payload is JSON, AES-128-CBC encrypted with key = MD5(token) and
IV = MD5(key + token). A "hello" packet (header only, all fields 0xFF) makes
the device answer with its device ID and stamp, which every request repeats.
A device ignores packets encrypted with another token, so a wrong token looks
like a device that answers hellos but no commands.

This module has no Home Assistant imports, so it can be tested on its own.
"""

from __future__ import annotations

import asyncio
from collections.abc import Callable, Iterable
from dataclasses import dataclass
import hashlib
import ipaddress
import json
import logging
import random
import re
import struct
import time
from typing import Any

from cryptography.hazmat.primitives import padding
from cryptography.hazmat.primitives.ciphers import Cipher, algorithms, modes

_LOGGER = logging.getLogger(__name__)

PORT = 54321
MAGIC = 0x2131
HELLO = bytes.fromhex("21310020" + "ff" * 28)
_HEADER = struct.Struct(">HHIII")
_HEADER_SIZE = 32
_MAX_ID = 9999
# Error codes of a busy device: the same request can simply be sent again.
RECOVERABLE_ERRORS = frozenset({-30001, -9999})
# Payload fixes for firmware that sends almost-JSON, applied one after another.
_JSON_QUIRKS = (
    (b",,", b","),
    (b'"result":,', b""),
)
# Keys whose values never go to the log: miIO.info has the token, the Wi-Fi
# name and the Xiaomi account ID.
_SECRET_KEYS = frozenset({"token", "uid", "ssid", "bssid", "passwd", "password"})
_TOKEN_LIKE = re.compile(rb"[0-9a-fA-F]{32}")


class MiioError(Exception):
    """Base class for miIO errors."""


class MiioTimeoutError(MiioError):
    """The device did not answer in time.

    device_answers is True when the device answered every hello of the
    request but none of its attempts: it is reachable but ignores the
    command, which is what a wrong token looks like.
    """

    def __init__(self, message: str, *, device_answers: bool = False) -> None:
        """Store whether the device answered the hello."""
        super().__init__(message)
        self.device_answers = device_answers


class MiioProtocolError(MiioError):
    """The device sent a packet that could not be decoded."""


class MiioChecksumError(MiioProtocolError):
    """A packet that wasn't made with this token: from another device or session."""


class MiioWrongDeviceError(MiioError):
    """Another device answers at the address: the device got a new address."""

    def __init__(self, host: str, device_id: int) -> None:
        """Store which device answered."""
        super().__init__(f"Another device ({device_id}) answers at {host}")
        self.device_id = device_id


class MiioDeviceError(MiioError):
    """The device answered with an error."""

    def __init__(self, code: int | None, message: str) -> None:
        """Store the error code and message."""
        super().__init__(f"{message} (code {code})")
        self.code = code
        self.message = message


@dataclass(frozen=True, slots=True)
class MiioHello:
    """Answer to a hello packet."""

    device_id: int
    stamp: int


def _md5(data: bytes) -> bytes:
    return hashlib.md5(data).digest()


def redacted(value: Any) -> Any:
    """Return a copy for logs, without tokens, Wi-Fi names and account IDs."""
    if isinstance(value, dict):
        return {
            key: "**REDACTED**" if key in _SECRET_KEYS else redacted(item)
            for key, item in value.items()
        }
    if isinstance(value, list):
        return [redacted(item) for item in value]
    return value


def parse_token(token: str) -> bytes:
    """Return the 16 token bytes of a 32 character hex token."""
    token = "".join(token.split()).lower()
    if len(token) != 32:
        raise ValueError("The token must have 32 hexadecimal characters")
    return bytes.fromhex(token)


def normalize_token(token: str) -> str:
    """Return a token without spaces, in lower case. Raises ValueError."""
    return parse_token(token).hex()


def normalize_host(text: str) -> str:
    """Return the host of what users paste: an IP, a host name or a URL.

    "http://192.168.0.5:54321/" becomes "192.168.0.5". Raises ValueError for
    an empty host or a port other than 54321.
    """
    host = text.strip()
    for scheme in ("http://", "https://", "udp://", "miio://"):
        if host.lower().startswith(scheme):
            host = host[len(scheme) :]
    host = host.split("/", 1)[0].strip()
    port = None
    if host.startswith("["):  # [IPv6]:port
        end = host.find("]")
        if end == -1:
            raise ValueError("Invalid IPv6 address")
        rest = host[end + 1 :]
        host = host[1:end]
        if rest.startswith(":"):
            port = rest[1:]
    elif host.count(":") == 1:  # name:port or IPv4:port
        host, port = host.split(":")
    if port not in (None, "", str(PORT)):
        raise ValueError(f"The robot always listens on port {PORT}")
    if not host or any(char.isspace() for char in host):
        raise ValueError("Invalid host")
    return host


class MiioCodec:
    """Encrypt and decrypt miIO packets with one device token."""

    def __init__(self, token: bytes) -> None:
        """Derive the key and IV from the token."""
        if len(token) != 16:
            raise ValueError("The token must be 16 bytes")
        self._token = token
        self._key = _md5(token)
        self._iv = _md5(self._key + token)

    def encrypt(self, plaintext: bytes) -> bytes:
        """Encrypt a payload."""
        padder = padding.PKCS7(128).padder()
        padded = padder.update(plaintext) + padder.finalize()
        encryptor = Cipher(algorithms.AES(self._key), modes.CBC(self._iv)).encryptor()
        return encryptor.update(padded) + encryptor.finalize()

    def decrypt(self, ciphertext: bytes) -> bytes:
        """Decrypt a payload."""
        decryptor = Cipher(algorithms.AES(self._key), modes.CBC(self._iv)).decryptor()
        padded = decryptor.update(ciphertext) + decryptor.finalize()
        unpadder = padding.PKCS7(128).unpadder()
        return unpadder.update(padded) + unpadder.finalize()

    def build(self, payload: dict[str, Any], device_id: int, stamp: int) -> bytes:
        """Build an encrypted request packet."""
        data = json.dumps(payload, separators=(",", ":")).encode() + b"\x00"
        encrypted = self.encrypt(data)
        header = _HEADER.pack(
            MAGIC, _HEADER_SIZE + len(encrypted), 0, device_id, stamp & 0xFFFFFFFF
        )
        checksum = _md5(header + self._token + encrypted)
        return header + checksum + encrypted

    def parse(self, packet: bytes) -> tuple[int, int, Any]:
        """Return device ID, stamp and the decoded JSON payload of a packet."""
        magic, length, _unknown, device_id, stamp = parse_header(packet)
        if magic != MAGIC or length > len(packet) or length < _HEADER_SIZE:
            raise MiioProtocolError("Not a miIO packet")
        encrypted = packet[_HEADER_SIZE:length]
        checksum = _md5(packet[:16] + self._token + encrypted)
        if checksum != packet[16:_HEADER_SIZE]:
            raise MiioChecksumError("Checksum mismatch, the token is probably wrong")
        if not encrypted:
            return device_id, stamp, None
        try:
            decrypted = self.decrypt(encrypted)
        except ValueError as err:
            raise MiioProtocolError("Unable to decrypt the payload") from err
        return device_id, stamp, decode_json(decrypted)


def parse_header(packet: bytes) -> tuple[int, int, int, int, int]:
    """Return magic, length, unknown, device ID and stamp of a packet."""
    if len(packet) < _HEADER_SIZE:
        raise MiioProtocolError("Packet shorter than the header")
    return _HEADER.unpack_from(packet)


def decode_json(data: bytes) -> Any:
    """Decode a decrypted payload, tolerating known firmware quirks."""
    data = data.rstrip(b"\x00")
    if b"\x00" in data:
        data = data[: data.index(b"\x00")]
    try:
        return json.loads(data)
    except ValueError:
        pass
    fixed = data
    for old, new in _JSON_QUIRKS:
        fixed = fixed.replace(old, new)
    # Some firmware sends garbage after the object.
    fixed = fixed[: fixed.rfind(b"}") + 1] or fixed
    try:
        return json.loads(fixed)
    except ValueError as err:
        _LOGGER.debug(
            "Invalid JSON from device: %r", _TOKEN_LIKE.sub(b"*" * 32, data[:200])
        )
        raise MiioProtocolError(
            f"Invalid JSON from device ({len(data)} bytes)"
        ) from err


class _Receiver(asyncio.DatagramProtocol):
    """Collect datagrams of one exchange."""

    def __init__(self) -> None:
        self.queue: asyncio.Queue[tuple[bytes, tuple[Any, ...]] | Exception] = (
            asyncio.Queue()
        )

    def datagram_received(self, data: bytes, addr: tuple[Any, ...]) -> None:
        self.queue.put_nowait((data, addr))

    def error_received(self, exc: Exception) -> None:
        self.queue.put_nowait(exc)


class MiioClient:
    """Send commands to one miIO device.

    Requests are serialized: the device handles one at a time anyway, and it
    keeps a cache of recent answers per request ID, so IDs must not repeat.
    """

    def __init__(
        self,
        host: str,
        token: str,
        *,
        port: int = PORT,
        timeout: float = 3.0,
        retries: int = 2,
        expected_id: int | None = None,
    ) -> None:
        """Set up the client. No network traffic happens here.

        With expected_id, a hello answered by another device raises
        MiioWrongDeviceError: the device got a new address, and another
        device has the old one.
        """
        self._host = host
        self._port = port
        self._codec = MiioCodec(parse_token(token))
        self._timeout = timeout
        self._retries = retries
        self.expected_id = expected_id
        self._lock = asyncio.Lock()
        self._device_id: int | None = None
        self._stamp = 0
        self._stamp_at = 0.0
        # Start at a random ID, so the device can't answer a request after a
        # restart from its cache of the previous session.
        self._id = random.randint(1, _MAX_ID - 1000)

    @property
    def host(self) -> str:
        """Return the address of the device."""
        return self._host

    @property
    def device_id(self) -> int | None:
        """Return the device ID learned from the last hello."""
        return self._device_id

    def set_host(self, host: str) -> None:
        """Talk to the device at another address from now on."""
        if host != self._host:
            self._host = host
            self._device_id = None

    def set_token(self, token: str) -> None:
        """Encrypt with another token from now on."""
        self._codec = MiioCodec(parse_token(token))
        self._device_id = None

    async def hello(self) -> MiioHello:
        """Send a hello packet and return the device ID and stamp."""
        async with self._lock:
            return await self._hello(self._timeout)

    async def send(
        self,
        method: str,
        params: Any = None,
        *,
        timeout: float | None = None,
        retries: int | None = None,
    ) -> Any:
        """Send a command and return its result.

        Timeouts are retried with a new handshake and a request ID that skips
        ahead, like the Mi Home app does. timeout and retries override the
        defaults for this call, to probe commands the robot may not know.
        """
        timeout = self._timeout if timeout is None else timeout
        retries = self._retries if retries is None else retries
        async with self._lock:
            last_error: MiioError | None = None
            hellos_answered = hellos_missed = 0
            decrypted = False  # an error answer proves that the token works
            for attempt in range(retries + 1):
                try:
                    if self._device_id is None:
                        try:
                            await self._hello(timeout)
                        except MiioTimeoutError:
                            hellos_missed += 1
                            raise
                        hellos_answered += 1
                    return await self._request(method, params, timeout)
                except MiioTimeoutError as err:
                    last_error = err
                    self._device_id = None
                    self._next_id(100)
                    _LOGGER.debug(
                        "%s: no answer to %s (attempt %s)",
                        self._host,
                        method,
                        attempt + 1,
                    )
                except MiioDeviceError as err:
                    if err.code not in RECOVERABLE_ERRORS or attempt == retries:
                        raise
                    last_error = err
                    decrypted = True
                    await asyncio.sleep(0.5)
            if isinstance(last_error, MiioTimeoutError):
                raise MiioTimeoutError(
                    str(last_error),
                    device_answers=hellos_answered > 0
                    and not hellos_missed
                    and not decrypted,
                ) from last_error
            assert last_error is not None
            raise last_error

    def _next_id(self, step: int = 1) -> int:
        self._id += step
        if self._id >= _MAX_ID:
            self._id = 1 + self._id % _MAX_ID
        return self._id

    def _current_stamp(self) -> int:
        return self._stamp + int(time.monotonic() - self._stamp_at) + 1

    async def _hello(self, timeout: float) -> MiioHello:
        data = await self._exchange(HELLO, _is_hello_answer, timeout)
        magic, _length, _unknown, device_id, stamp = parse_header(data)
        if magic != MAGIC:
            raise MiioProtocolError("Not a miIO hello answer")
        if self.expected_id is not None and device_id != self.expected_id:
            raise MiioWrongDeviceError(self._host, device_id)
        self._device_id = device_id
        self._stamp = stamp
        self._stamp_at = time.monotonic()
        return MiioHello(device_id, stamp)

    async def _request(self, method: str, params: Any, timeout: float) -> Any:
        assert self._device_id is not None
        request_id = self._next_id()
        payload = {
            "id": request_id,
            "method": method,
            "params": [] if params is None else params,
        }
        packet = self._codec.build(payload, self._device_id, self._current_stamp())
        _LOGGER.debug("%s >> %s", self._host, payload)
        answer: Any = None
        unreadable: MiioProtocolError | None = None

        def _matches(data: bytes) -> bool:
            nonlocal answer, unreadable
            try:
                _device_id, stamp, decoded = self._codec.parse(data)
            except MiioChecksumError as err:
                _LOGGER.debug("%s: ignoring packet: %s", self._host, err)
                return False
            except MiioProtocolError as err:
                # Made with this token, so the token works, but not readable.
                _LOGGER.debug("%s: unreadable answer: %s", self._host, err)
                unreadable = err
                return False
            if not isinstance(decoded, dict) or decoded.get("id") != request_id:
                _LOGGER.debug(
                    "%s: ignoring answer to another request: %s",
                    self._host,
                    redacted(decoded),
                )
                return False
            self._stamp = stamp
            self._stamp_at = time.monotonic()
            answer = decoded
            return True

        try:
            await self._exchange(packet, _matches, timeout)
        except MiioTimeoutError:
            if unreadable is not None:
                raise MiioProtocolError(
                    f"{self._host} answered {method} unreadably: {unreadable}"
                ) from unreadable
            raise
        _LOGGER.debug("%s << %s", self._host, redacted(answer))
        if "error" in answer:
            error = answer["error"]
            if isinstance(error, dict):
                raise MiioDeviceError(error.get("code"), str(error.get("message", "")))
            raise MiioDeviceError(None, str(error))
        return answer.get("result")

    async def _exchange(
        self, packet: bytes, accept: Callable[[bytes], bool], timeout: float
    ) -> bytes:
        """Send one packet and wait for an accepted answer on a fresh socket."""
        loop = asyncio.get_running_loop()
        try:
            transport, receiver = await loop.create_datagram_endpoint(
                _Receiver, remote_addr=(self._host, self._port)
            )
        except OSError as err:
            raise MiioError(f"Cannot open a socket to {self._host}: {err}") from err
        try:
            transport.sendto(packet)
            async with asyncio.timeout(timeout):
                while True:
                    item = await receiver.queue.get()
                    if isinstance(item, Exception):
                        _LOGGER.debug("%s: socket error: %s", self._host, item)
                        continue
                    if accept(item[0]):
                        return item[0]
        except TimeoutError as err:
            raise MiioTimeoutError(f"No answer from {self._host}") from err
        finally:
            transport.close()


def _is_hello_answer(packet: bytes) -> bool:
    return len(packet) == _HEADER_SIZE and packet[:2] == HELLO[:2]


def broadcast_addresses(*hosts: str) -> list[str]:
    """Return where to send a discovery hello: everywhere, and each host's /24."""
    addresses = ["255.255.255.255"]
    for host in hosts:
        try:
            network = ipaddress.ip_network(f"{host}/24", strict=False)
        except ValueError:
            continue
        if network.version == 4:
            addresses.append(str(network.broadcast_address))
    return list(dict.fromkeys(addresses))


async def discover(
    addresses: Iterable[str] = ("255.255.255.255",),
    *,
    port: int = PORT,
    timeout: float = 3.0,
) -> dict[int, str]:
    """Broadcast a hello and return the devices that answer: device ID -> IP."""
    loop = asyncio.get_running_loop()
    try:
        transport, receiver = await loop.create_datagram_endpoint(
            _Receiver, local_addr=("0.0.0.0", 0), allow_broadcast=True
        )
    except OSError as err:
        raise MiioError(f"Cannot open a broadcast socket: {err}") from err
    found: dict[int, str] = {}
    try:
        for address in addresses:
            try:
                transport.sendto(HELLO, (address, port))
            except OSError as err:
                _LOGGER.debug("Discovery hello to %s failed: %s", address, err)
        deadline = loop.time() + timeout
        while (remaining := deadline - loop.time()) > 0:
            try:
                async with asyncio.timeout(remaining):
                    item = await receiver.queue.get()
            except TimeoutError:
                break
            if isinstance(item, Exception):
                continue
            data, addr = item
            try:
                magic, length, _unknown, device_id, _stamp = parse_header(data)
            except MiioProtocolError:
                continue
            if magic == MAGIC and length == _HEADER_SIZE and data != HELLO:
                found[device_id] = addr[0]
    finally:
        transport.close()
    return found
