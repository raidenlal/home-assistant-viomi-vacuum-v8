"""The map camera's picture: the cloud floor plan and the robot's live path.

The robot keeps no map on its LAN API. It uploads one to the Xiaomi cloud
(cloud.py), where the Mi Home app reads it. ViomiMapManager downloads it,
adds the path of the robot read over the LAN (get_curpos), and draws the
picture with the rotation, zoom and offset of the map number entities.
"""

from __future__ import annotations

import asyncio
from collections.abc import Callable, Iterable, Sequence
from dataclasses import dataclass, field, replace
from functools import lru_cache
import io
import logging
import math
import struct
import time
from typing import TYPE_CHECKING, Any
import zlib

from PIL import Image, ImageDraw, ImageFont

from homeassistant.core import CALLBACK_TYPE, HomeAssistant, callback
from homeassistant.util import dt as dt_util

from .cloud import ViomiCloudLink, XiaomiCloudAuthError, XiaomiCloudError
from .const import (
    CONF_CLOUD_INTERVAL,
    CONF_LIVE_INTERVAL,
    CONF_REQUEST_UPLOAD,
    DEFAULT_CLOUD_INTERVAL,
    DEFAULT_LIVE_INTERVAL,
    DEFAULT_REQUEST_UPLOAD,
    MAP_IDLE_INTERVAL,
)
from .miio import MiioDeviceError, MiioError
from .robot import Position, parse_positions

if TYPE_CHECKING:
    from .coordinator import ViomiConfigEntry, ViomiCoordinator

_LOGGER = logging.getLogger(__name__)


# Reading the map file
#
# Parser of the map files Viomi (3irobotix) robots upload to the Xiaomi cloud.
#
# The format, as documented by Valetudo (assets/kaitai_structs/viomi_map_file.ksy,
# backend/lib/robots/3irobotix/ThreeIRobotixMapParser.js) and the Viomi parser of
# the Xiaomi Cloud Map Extractor: a zlib stream; an uint32 of feature flags; then
# one section per set flag, in bit order, each starting with the uint32 map ID.
#
# Coordinates are meters in the robot frame. The image covers min_x..max_x and
# min_y..max_y with `resolution` meters per pixel, its first row at min_y.

FLAG_ROBOT_STATUS = 1 << 0
FLAG_IMAGE = 1 << 1
FLAG_PATH = 1 << 2
FLAG_CHARGER = 1 << 3
FLAG_RESTRICTIONS = 1 << 4
FLAG_CLEANING_AREAS = 1 << 5
FLAG_NAVIGATE = 1 << 6
FLAG_ROBOT_POSITION = 1 << 7
FLAG_ROOMS = 1 << 12

PIXEL_OUTSIDE = 0
PIXEL_FLOOR = 1
PIXEL_NEW_AREA = 2
PIXEL_WALL = 255
ROOM_FIRST = 10
ROOM_LAST = 59
ROOM_SELECTED_FIRST = 60
ROOM_SELECTED_LAST = 109

# The robot writes this for "no position".
_POSITION_UNKNOWN = 1100.0


class MapParseError(Exception):
    """The data is not a map this parser understands."""


@dataclass(frozen=True, slots=True)
class Pose:
    """A position in meters, with an optional heading in radians."""

    x: float
    y: float
    angle: float | None = None


@dataclass(slots=True)
class ViomiMap:
    """A parsed map."""

    map_id: int
    width: int = 0
    height: int = 0
    min_x: float = -20.0
    min_y: float = -20.0
    max_x: float = 20.0
    max_y: float = 20.0
    resolution: float = 0.05
    # width * height bytes, first row at min_y (the bottom of the picture).
    pixels: bytes = b""
    room_names: dict[int, str] = field(default_factory=dict)
    path: list[tuple[float, float]] = field(default_factory=list)
    robot: Pose | None = None
    charger: Pose | None = None
    no_go_areas: list[list[tuple[float, float]]] = field(default_factory=list)
    virtual_walls: list[tuple[tuple[float, float], tuple[float, float]]] = field(
        default_factory=list
    )
    zones: list[list[tuple[float, float]]] = field(default_factory=list)
    goto: Pose | None = None

    @property
    def has_image(self) -> bool:
        """Return whether the map has pixels other than "outside"."""
        size = self.width * self.height
        return size > 0 and len(self.pixels) == size and self.pixels.count(0) != size

    def to_pixel(self, x: float, y: float) -> tuple[float, float]:
        """Convert meters to picture coordinates (x right, y down)."""
        return (
            (x - self.min_x) / self.resolution,
            self.height - (y - self.min_y) / self.resolution,
        )

    def to_meters(self, px: float, py: float) -> tuple[float, float]:
        """Convert picture coordinates to meters."""
        return (
            px * self.resolution + self.min_x,
            (self.height - py) * self.resolution + self.min_y,
        )

    def room_ids(self) -> set[int]:
        """Return the IDs of the rooms that have pixels."""
        rooms: set[int] = set()
        for value in set(self.pixels):
            if ROOM_FIRST <= value <= ROOM_LAST:
                rooms.add(value)
            elif ROOM_SELECTED_FIRST <= value <= ROOM_SELECTED_LAST:
                rooms.add(value - ROOM_SELECTED_FIRST + ROOM_FIRST)
        return rooms

    def rooms(self) -> dict[int, str]:
        """Return the rooms on the map with their names."""
        return {
            room: self.room_names.get(room) or f"Room {room}"
            for room in sorted(self.room_ids() | set(self.room_names))
        }

    def cleaned_rooms(self) -> set[int]:
        """Return the rooms selected for the running job."""
        return {
            value - ROOM_SELECTED_FIRST + ROOM_FIRST
            for value in set(self.pixels)
            if ROOM_SELECTED_FIRST <= value <= ROOM_SELECTED_LAST
        }


class _Buffer:
    def __init__(self, data: bytes, offset: int) -> None:
        self.data = data
        self.offset = offset

    def remaining(self) -> int:
        return len(self.data) - self.offset

    def take(self, size: int) -> bytes:
        if size < 0 or self.offset + size > len(self.data):
            raise MapParseError(f"Map data ends at {self.offset} (+{size})")
        chunk = self.data[self.offset : self.offset + size]
        self.offset += size
        return chunk

    def u8(self) -> int:
        return self.take(1)[0]

    def u32(self) -> int:
        return struct.unpack("<I", self.take(4))[0]

    def f32(self) -> float:
        return struct.unpack("<f", self.take(4))[0]

    def string(self) -> str:
        return self.take(self.u8()).decode("utf-8", errors="replace")

    def point(self) -> tuple[float, float] | None:
        x, y = self.f32(), self.f32()
        if _POSITION_UNKNOWN in (x, y) or not (math.isfinite(x) and math.isfinite(y)):
            return None
        return (x, y)

    def skip_to(self, magic: bytes) -> bool:
        """Move to the next section header; False if there is none."""
        found = self.data.find(magic, self.offset)
        if found == -1:
            self.offset = len(self.data)
            return False
        self.offset = found
        return True


# A map of a large flat is a few hundred kilobytes; anything far bigger is broken.
_MAX_MAP_SIZE = 64 * 1024 * 1024


def decompress(raw: bytes) -> bytes:
    """Return the map data of a downloaded map file."""
    for wbits in (zlib.MAX_WBITS, zlib.MAX_WBITS | 32):  # zlib, then gzip or zlib
        decompressor = zlib.decompressobj(wbits)
        try:
            data = decompressor.decompress(raw, _MAX_MAP_SIZE)
        except zlib.error:
            continue
        if decompressor.unconsumed_tail:
            raise MapParseError("The map file is implausibly large")
        return data
    raise MapParseError("The map file is not compressed map data")


def parse_map(raw: bytes, *, compressed: bool = True) -> ViomiMap:
    """Parse a map file. Sections after a damaged one are dropped."""
    data = decompress(raw) if compressed else raw
    if len(data) < 8:
        raise MapParseError("The map file is too short")
    flags, map_id = struct.unpack_from("<II", data, 0)
    result = ViomiMap(map_id=map_id)
    magic = struct.pack("<I", map_id)
    buf = _Buffer(data, 4)
    for bit in range(32):
        flag = 1 << bit
        if not flags & flag:
            continue
        if buf.remaining() < 4:
            break
        if map_id and buf.data[buf.offset : buf.offset + 4] != magic:
            # Some sections end with bytes nobody decoded yet: find the next one.
            buf.skip_to(magic)
        start = buf.offset
        try:
            if buf.take(4) != magic:
                raise MapParseError(f"Section {bit} has no map ID at {start}")
            _parse_section(buf, flag, result, magic)
        except (MapParseError, struct.error, UnicodeDecodeError) as err:
            _LOGGER.debug("Stopped parsing the map at section %s: %s", bit, err)
            break
    if not result.has_image:
        raise MapParseError("The map has no image")
    return result


def _parse_section(buf: _Buffer, flag: int, result: ViomiMap, magic: bytes) -> None:
    if flag == FLAG_ROBOT_STATUS:
        buf.take(0x28)
    elif flag == FLAG_IMAGE:
        buf.take(8)  # map index, valid flag
        height, width = buf.u32(), buf.u32()
        min_x, min_y, max_x, max_y, resolution = (buf.f32() for _ in range(5))
        if not 0 < width <= 4000 or not 0 < height <= 4000 or not resolution > 0:
            raise MapParseError(f"Implausible map size {width}x{height} @ {resolution}")
        result.width, result.height = width, height
        result.min_x, result.min_y = min_x, min_y
        result.max_x, result.max_y = max_x, max_y
        result.resolution = resolution
        result.pixels = buf.take(width * height)
    elif flag == FLAG_PATH:
        buf.take(4)  # pose ID
        for _ in range(buf.u32()):
            buf.u8()  # 0 driving, 1 cleaning
            if (point := buf.point()) is not None:
                result.path.append(point)
    elif flag == FLAG_CHARGER:
        if (point := buf.point()) is not None:
            result.charger = Pose(*point, buf.f32())
        else:
            buf.f32()
    elif flag in (FLAG_RESTRICTIONS, FLAG_CLEANING_AREAS):
        buf.take(4)
        for _ in range(buf.u32()):
            buf.take(8)  # tag
            vertices = buf.u32()  # 4 for an area, 2 for a wall
            corners = [buf.point() for _ in range(4)]
            buf.take(48)
            points = [corner for corner in corners if corner is not None]
            if len(points) != 4:
                continue
            if flag == FLAG_CLEANING_AREAS:
                result.zones.append(points)
            elif vertices == 2 or (points[0] == points[1] and points[2] == points[3]):
                result.virtual_walls.append((points[0], points[2]))
            else:
                result.no_go_areas.append(points)
    elif flag == FLAG_NAVIGATE:
        buf.take(4)
        point = buf.point()
        buf.f32()
        if point is not None:
            result.goto = Pose(*point)
    elif flag == FLAG_ROBOT_POSITION:
        buf.take(5)
        point = buf.point()
        angle = buf.f32()
        if point is not None:
            result.robot = Pose(*point, angle)
    elif flag == FLAG_ROOMS:
        buf.string()  # map name
        map_arg = buf.u32()
        while map_arg > 1:  # files with several maps list every name
            buf.string()
            map_arg = buf.u32()
        for _ in range(buf.u32()):
            room = buf.u8()
            name = buf.string()
            buf.take(1)
            buf.point()  # label position
            result.room_names[room] = name
    elif not buf.skip_to(magic):
        raise MapParseError("Unknown last section")


# Drawing the picture
#
# Draw the map as a PNG, rotated, zoomed and moved as the user likes.
#
# Everything goes through one affine transform from map pixels to output
# pixels: the floor plan is resampled with it in one step, and lines, icons and
# labels are drawn on the result at transformed coordinates, so they stay sharp
# and labels stay upright at any rotation.

Color = tuple[int, int, int, int]

_ROOM_COLORS: tuple[tuple[int, int, int], ...] = (
    (106, 164, 222),
    (240, 173, 78),
    (124, 196, 124),
    (217, 124, 165),
    (154, 132, 214),
    (94, 196, 196),
    (226, 132, 108),
    (186, 186, 92),
    (130, 160, 180),
    (200, 150, 110),
)
_FLOOR: Color = (160, 170, 182, 255)
_NEW_AREA: Color = (190, 196, 204, 255)
_WALL: Color = (70, 78, 88, 255)
_OTHER: Color = (125, 125, 125, 255)
_PATH: Color = (255, 255, 255, 190)
_LIVE_PATH: Color = (255, 255, 255, 235)
_NO_GO_FILL: Color = (229, 57, 53, 70)
_NO_GO_LINE: Color = (229, 57, 53, 230)
_ZONE_FILL: Color = (30, 136, 229, 50)
_ZONE_LINE: Color = (30, 136, 229, 230)
_CHARGER: Color = (46, 175, 80, 255)
_ROBOT: Color = (255, 255, 255, 255)
_OUTLINE: Color = (40, 44, 52, 255)
_TEXT: Color = (255, 255, 255, 255)

# Area shown around the floor plan, in meters.
_MARGIN_M = 0.6
# Extent of the picture when there is no floor plan yet, in meters.
_EMPTY_EXTENT_M = 3.0


@dataclass(frozen=True, slots=True)
class MapView:
    """How the user wants to see the map.

    rotation: degrees clockwise. zoom: 1 shows the whole floor plan.
    offset_x/offset_y: moves the map right/down by this percentage of the
    picture. size: the longer side of the picture in pixels.
    """

    rotation: float = 0.0
    zoom: float = 1.0
    offset_x: float = 0.0
    offset_y: float = 0.0
    size: int = 1000
    show_path: bool = True
    show_room_names: bool = True


@dataclass(slots=True)
class LiveState:
    """Positions polled from the robot itself, newer than the cloud map.

    docked: the robot sits on its dock, so it's drawn there.
    """

    path: list[tuple[float, float]] = field(default_factory=list)
    robot: Pose | None = None
    docked: bool = False


@dataclass(frozen=True, slots=True)
class Rendered:
    """A rendered picture and how to map robot meters onto it."""

    png: bytes
    width: int
    height: int
    # Three robot positions and where they are on the picture, as the
    # xiaomi-vacuum-map-card expects them.
    calibration_points: list[dict[str, dict[str, float]]]


@dataclass(frozen=True, slots=True)
class _Affine:
    """Forward transform: map pixel -> output pixel."""

    a: float
    b: float
    c: float
    d: float
    e: float
    f: float

    def apply(self, x: float, y: float) -> tuple[float, float]:
        return (self.a * x + self.b * y + self.c, self.d * x + self.e * y + self.f)

    def inverse(self) -> tuple[float, float, float, float, float, float]:
        det = self.a * self.e - self.b * self.d
        ia, ib = self.e / det, -self.b / det
        id_, ie = -self.d / det, self.a / det
        return (
            ia,
            ib,
            -(ia * self.c + ib * self.f),
            id_,
            ie,
            -(id_ * self.c + ie * self.f),
        )


def _palette() -> bytes:
    colors: list[Color] = [(0, 0, 0, 0)] * 256
    colors[PIXEL_FLOOR] = _FLOOR
    colors[PIXEL_NEW_AREA] = _NEW_AREA
    for value in range(3, 255):
        colors[value] = _OTHER
    for room in range(ROOM_FIRST, ROOM_LAST + 1):
        red, green, blue = _ROOM_COLORS[(room - ROOM_FIRST) % len(_ROOM_COLORS)]
        colors[room] = (red, green, blue, 255)
        # Rooms of the running job are drawn brighter.
        selected = room - ROOM_FIRST + ROOM_SELECTED_FIRST
        colors[selected] = (
            min(255, red + 40),
            min(255, green + 40),
            min(255, blue + 40),
            255,
        )
    colors[PIXEL_WALL] = _WALL
    return bytes(channel for color in colors for channel in color)


_PALETTE = _palette()


@lru_cache(maxsize=8)
def _font(size: int) -> ImageFont.FreeTypeFont | ImageFont.ImageFont:
    try:
        return ImageFont.load_default(size=size)
    except OSError, TypeError, ValueError:  # Pillow without FreeType
        return ImageFont.load_default()


class _MapLayers:
    """Everything of one map that doesn't change with the view."""

    def __init__(self, vmap: ViomiMap) -> None:
        self.map = vmap
        index = Image.frombytes("L", (vmap.width, vmap.height), vmap.pixels).transpose(
            Image.Transpose.FLIP_TOP_BOTTOM
        )
        self.bbox = index.getbbox()
        paletted = index.copy()
        paletted.putpalette(_PALETTE, rawmode="RGBA")  # turns the image into mode P
        self.image = paletted.convert("RGBA")
        self.labels: list[tuple[str, float, float]] = []
        names = vmap.rooms()
        for room in sorted(vmap.room_ids()):
            selected = room - ROOM_FIRST + ROOM_SELECTED_FIRST
            mask = index.point(
                lambda value, room=room, selected=selected: (
                    255 if value in (room, selected) else 0
                )
            )
            if box := mask.getbbox():
                self.labels.append(
                    (
                        names.get(room, str(room)),
                        (box[0] + box[2]) / 2,
                        (box[1] + box[3]) / 2,
                    )
                )


class MapRenderer:
    """Render maps; caches the per-map work between frames."""

    def __init__(self) -> None:
        """Start with an empty cache."""
        self._layers: _MapLayers | None = None

    def _layers_for(self, vmap: ViomiMap) -> _MapLayers:
        if self._layers is None or self._layers.map is not vmap:
            self._layers = _MapLayers(vmap)
        return self._layers

    def render(
        self,
        vmap: ViomiMap | None,
        live: LiveState,
        view: MapView,
        *,
        message: str | None = None,
    ) -> Rendered:
        """Draw the picture."""
        frame = vmap if vmap is not None and vmap.has_image else _EMPTY_FRAME
        layers = self._layers_for(vmap) if frame is vmap else None

        box = _content_box(frame, layers, live)
        transform, width, height = _fit(box, view)
        if layers is not None:
            resample = (
                Image.Resampling.NEAREST
                if view.rotation % 90 == 0
                else Image.Resampling.BILINEAR
            )
            image = layers.image.transform(
                (width, height),
                Image.Transform.AFFINE,
                transform.inverse(),
                resample=resample,
                fillcolor=(0, 0, 0, 0),
            )
        else:
            image = Image.new("RGBA", (width, height), (0, 0, 0, 0))

        overlay = Image.new("RGBA", (width, height), (0, 0, 0, 0))
        draw = ImageDraw.Draw(overlay)
        unit = max(1.0, view.size / 500)  # line width for the picture size

        def point(x: float, y: float) -> tuple[float, float]:
            return transform.apply(*frame.to_pixel(x, y))

        def points(values: Iterable[tuple[float, float]]) -> list[tuple[float, float]]:
            return [point(x, y) for x, y in values]

        if vmap is not None and frame is vmap:
            for area in vmap.no_go_areas:
                draw.polygon(
                    points(area),
                    fill=_NO_GO_FILL,
                    outline=_NO_GO_LINE,
                    width=round(unit),
                )
            for start, end in vmap.virtual_walls:
                draw.line(points((start, end)), fill=_NO_GO_LINE, width=round(2 * unit))
            for zone in vmap.zones:
                draw.polygon(
                    points(zone), fill=_ZONE_FILL, outline=_ZONE_LINE, width=round(unit)
                )
            if view.show_path and len(vmap.path) > 1:
                draw.line(
                    points(vmap.path), fill=_PATH, width=round(unit), joint="curve"
                )
        if view.show_path and len(live.path) > 1:
            draw.line(
                points(live.path),
                fill=_LIVE_PATH,
                width=round(1.3 * unit),
                joint="curve",
            )

        charger = vmap.charger if vmap is not None else None
        if charger is None and vmap is None:
            charger = Pose(0.0, 0.0)  # without a map, the dock is the origin
        if charger is not None:
            _dot(draw, point(charger.x, charger.y), 5 * unit, _CHARGER)

        robot = live.robot or (vmap.robot if vmap is not None else None)
        if live.docked and charger is not None:
            robot = Pose(charger.x, charger.y, robot.angle if robot else None)
        if robot is not None:
            heading = _heading(robot, live.path or (vmap.path if vmap else []))
            center = point(robot.x, robot.y)
            radius = 7 * unit
            _dot(draw, center, radius, _ROBOT)
            if heading is not None:
                ahead = point(
                    robot.x + 0.25 * math.cos(heading),
                    robot.y + 0.25 * math.sin(heading),
                )
                length = math.dist(center, ahead) or 1.0
                tip = (
                    center[0] + (ahead[0] - center[0]) / length * radius,
                    center[1] + (ahead[1] - center[1]) / length * radius,
                )
                draw.line([center, tip], fill=_OUTLINE, width=round(2 * unit))

        if layers is not None and view.show_room_names:
            font = _font(round(11 * unit * max(1.0, min(view.zoom, 2.0))))
            for name, px, py in layers.labels:
                x, y = transform.apply(px, py)
                if 0 <= x < width and 0 <= y < height:
                    draw.text(
                        (x, y),
                        name,
                        fill=_TEXT,
                        font=font,
                        anchor="mm",
                        stroke_width=max(1, round(unit)),
                        stroke_fill=_OUTLINE,
                    )
        if message:
            font = _font(round(10 * unit))
            draw.text(
                (6 * unit, height - 6 * unit),
                message,
                fill=_TEXT,
                font=font,
                anchor="ld",
                stroke_width=max(1, round(unit)),
                stroke_fill=_OUTLINE,
            )

        image = Image.alpha_composite(image, overlay)
        output = io.BytesIO()
        image.save(output, "PNG", compress_level=1)
        calibration = [
            {
                "vacuum": {"x": vx, "y": vy},
                "map": dict(zip("xy", point(vx, vy), strict=True)),
            }
            for vx, vy in ((0.0, 0.0), (1.0, 0.0), (0.0, 1.0))
        ]
        return Rendered(output.getvalue(), width, height, calibration)


_EMPTY_FRAME = ViomiMap(map_id=0, width=800, height=800)


def _content_box(
    frame: ViomiMap, layers: _MapLayers | None, live: LiveState
) -> tuple[float, float, float, float]:
    """Return the box to show, in map pixels."""
    xs: list[float] = []
    ys: list[float] = []
    if layers is not None and layers.bbox is not None:
        left, top, right, bottom = layers.bbox
        xs += [left, right]
        ys += [top, bottom]
    extra: list[tuple[float, float]] = list(live.path)
    if live.robot is not None:
        extra.append((live.robot.x, live.robot.y))
    if layers is None:
        extra += [
            (-_EMPTY_EXTENT_M, -_EMPTY_EXTENT_M),
            (_EMPTY_EXTENT_M, _EMPTY_EXTENT_M),
        ]
    for x, y in extra:
        px, py = frame.to_pixel(x, y)
        xs.append(px)
        ys.append(py)
    margin = _MARGIN_M / frame.resolution
    return (min(xs) - margin, min(ys) - margin, max(xs) + margin, max(ys) + margin)


def _fit(box: Sequence[float], view: MapView) -> tuple[_Affine, int, int]:
    """Return the transform and the picture size for a box and a view."""
    left, top, right, bottom = box
    box_w, box_h = max(right - left, 1.0), max(bottom - top, 1.0)
    angle = math.radians(view.rotation)
    cos, sin = math.cos(angle), math.sin(angle)
    rotated_w = abs(box_w * cos) + abs(box_h * sin)
    rotated_h = abs(box_w * sin) + abs(box_h * cos)
    size = max(100, min(4000, int(view.size)))
    fit = size / max(rotated_w, rotated_h)
    width = max(1, round(rotated_w * fit))
    height = max(1, round(rotated_h * fit))
    scale = fit * max(0.1, view.zoom)
    center_x, center_y = (left + right) / 2, (top + bottom) / 2
    shift_x = width / 2 + view.offset_x / 100 * width
    shift_y = height / 2 + view.offset_y / 100 * height
    # Clockwise rotation on screen (y points down): x' = x cos - y sin.
    a, b = scale * cos, -scale * sin
    d, e = scale * sin, scale * cos
    return (
        _Affine(
            a,
            b,
            shift_x - (a * center_x + b * center_y),
            d,
            e,
            shift_y - (d * center_x + e * center_y),
        ),
        width,
        height,
    )


def _dot(
    draw: ImageDraw.ImageDraw, center: tuple[float, float], radius: float, fill: Color
) -> None:
    x, y = center
    draw.ellipse(
        (x - radius, y - radius, x + radius, y + radius),
        fill=fill,
        outline=_OUTLINE,
        width=max(1, round(radius / 4)),
    )


def _heading(robot: Pose, path: Sequence[tuple[float, float]]) -> float | None:
    """Return the heading in radians: from the last move, else what the robot says."""
    if len(path) >= 2:
        (x0, y0), (x1, y1) = path[-2], path[-1]
        if math.hypot(x1 - x0, y1 - y0) > 0.01:
            return math.atan2(y1 - y0, x1 - x0)
    if robot.angle is not None and math.isfinite(robot.angle):
        return robot.angle
    return None


# Keeping the map up to date

# Positions closer than this to the previous one are not added to the path.
_MIN_STEP_M = 0.03
_MAX_LIVE_POINTS = 20000
# Refused or unreadable live positions in a row before they are no longer asked.
_LIVE_FAILURES = 5


class ViomiMapManager:
    """Keep the map up to date and render the camera picture on demand."""

    def __init__(
        self,
        hass: HomeAssistant,
        entry: ViomiConfigEntry,
        coordinator: ViomiCoordinator,
        link: ViomiCloudLink | None,
    ) -> None:
        """Set up; nothing runs until async_start."""
        self.hass = hass
        self.entry = entry
        self.coordinator = coordinator
        self.link = link
        self.view = MapView()
        self.map: ViomiMap | None = None
        self.map_updated: str | None = None
        self.live = LiveState()
        self.cloud_error: str | None = None
        self.live_supported = True
        self._live_failures = 0
        self._last_positions: list[Position] = []  # the previous get_curpos answer
        self._renderer = MapRenderer()
        self._rendered: Rendered | None = None
        self._version = 0
        self._rendered_version = -1
        self._render_lock = asyncio.Lock()
        self._listeners: list[Callable[[], None]] = []
        self._was_active: bool | None = None
        self._next_cloud = 0.0
        self._follow_up = 0.0
        self._next_live = 0.0
        self._last_loop_error: str | None = None

    @property
    def cloud_auth_failed(self) -> bool:
        """Return whether the cloud login expired and could not be refreshed."""
        return self.link is not None and self.link.auth_failed

    @property
    def options(self) -> dict[str, Any]:
        """Return the options of the entry."""
        return dict(self.entry.options)

    @callback
    def async_add_listener(self, listener: Callable[[], None]) -> CALLBACK_TYPE:
        """Call listener when the map or the view changes."""
        self._listeners.append(listener)
        return lambda: self._listeners.remove(listener)

    @callback
    def _changed(self, *, notify: bool = True) -> None:
        self._version += 1
        if notify:
            for listener in list(self._listeners):
                listener()

    @callback
    def async_set_view(self, **changes: Any) -> None:
        """Change how the map is shown."""
        view = replace(self.view, **changes)
        if view != self.view:
            self.view = view
            self._changed()

    def rooms(self) -> dict[int, str]:
        """Return the rooms of the cloud map."""
        return self.map.rooms() if self.map is not None else {}

    @callback
    def async_start(self) -> None:
        """Start the background loop of the map."""
        self.entry.async_create_background_task(
            self.hass, self._run(), f"viomi_vacuum_v8 map {self.entry.title}"
        )

    async def _run(self) -> None:
        """Poll the live position and the cloud map at their own pace."""
        while True:
            try:
                await self._tick()
            except Exception as err:  # keep the loop alive whatever happens
                if repr(err) != self._last_loop_error:  # once, not every second
                    self._last_loop_error = repr(err)
                    _LOGGER.exception("Unexpected error in the map update")
                else:
                    _LOGGER.debug("Unexpected error in the map update again: %r", err)
            await asyncio.sleep(1)

    async def _tick(self) -> None:
        data = self.coordinator.data
        if data is None:
            return
        status = data.status
        active = status.is_active
        now = time.monotonic()
        if active != self._was_active:
            if active and self._was_active is not None:
                self.live = LiveState()  # a new job starts with an empty path
                self._last_positions = []
                self._changed()
            if self._was_active is not None:
                # The robot uploads a new map when a job starts or ends; it can
                # take a while, so look twice.
                self._next_cloud = min(self._next_cloud, now + 3)
                self._follow_up = now + 60
            self._was_active = active
        if self._follow_up and now >= self._follow_up:
            self._follow_up = 0.0
            self._next_cloud = now

        # The position only changes while the robot moves. A robot that answers
        # slowly is asked less often, like the status poll does.
        if (
            status.is_working
            and self.live_supported
            and self.coordinator.last_update_success
            and now >= self._next_live
        ):
            self._next_live = now + max(
                float(self.options.get(CONF_LIVE_INTERVAL, DEFAULT_LIVE_INTERVAL)),
                self.coordinator.active_interval,
            )
            await self._poll_position()

        docked = status.is_docked
        if docked != self.live.docked:
            self.live.docked = docked
            self._changed(notify=False)

        if self.link is not None and now >= self._next_cloud:
            interval = (
                float(self.options.get(CONF_CLOUD_INTERVAL, DEFAULT_CLOUD_INTERVAL))
                if active
                else MAP_IDLE_INTERVAL.total_seconds()
            )
            self._next_cloud = now + interval
            await self.async_fetch_cloud_map()
            # The upload takes a moment: the next download picks it up.
            if status.is_working and self.options.get(
                CONF_REQUEST_UPLOAD, DEFAULT_REQUEST_UPLOAD
            ):
                await self._request_upload()

    async def _poll_position(self) -> None:
        try:
            answer = await self.coordinator.robot.raw("get_curpos")
        except MiioDeviceError as err:
            self._live_failed(f"the robot refuses get_curpos: {err}")
            return
        except MiioError as err:
            _LOGGER.debug("No live position: %s", err)
            return
        try:
            positions = parse_positions(answer)
        except ValueError as err:
            self._live_failed(f"unknown answer to get_curpos: {err}")
            return
        self._live_failures = 0
        if not positions:
            return
        new = _new_positions(self._last_positions, positions)
        self._last_positions = positions
        path = self.live.path
        for x, y, _phi in new:
            if not path or math.dist(path[-1], (x, y)) >= _MIN_STEP_M:
                path.append((x, y))
        del path[:-_MAX_LIVE_POINTS]
        x, y, phi = positions[-1]
        robot = Pose(x, y, phi)
        if robot != self.live.robot:
            self.live.robot = robot
            self._changed(notify=False)

    def _live_failed(self, reason: str) -> None:
        self._live_failures += 1
        _LOGGER.debug("No live position: %s", reason)
        if self._live_failures >= _LIVE_FAILURES:
            self.live_supported = False
            _LOGGER.warning(
                "The map shows no live position: %s. Please report this, with the "
                "model and firmware of the robot",
                reason,
            )

    async def _request_upload(self) -> None:
        """Ask the robot to upload its map now, like the Mi Home app does."""
        try:
            await self.coordinator.robot.request_map_upload()
        except MiioError as err:
            _LOGGER.debug("Map upload request failed: %s", err)

    async def async_fetch_cloud_map(self) -> None:
        """Download and parse the latest map from the cloud."""
        if self.link is None:
            return
        try:
            raw = await self.link.map_file()
        except XiaomiCloudAuthError as err:
            self._cloud_failed(f"login expired: {err}")
            return
        except XiaomiCloudError as err:
            self._cloud_failed(str(err))
            return
        if raw is None:
            self._cloud_failed("the robot has not uploaded a map yet")
            return
        try:
            vmap = await self.hass.async_add_executor_job(parse_map, raw)
        except Exception as err:  # noqa: BLE001 - the file comes from the cloud
            self._cloud_failed(f"map not readable: {err}")
            return
        self.cloud_error = None
        if (
            self.map is None
            or vmap.pixels != self.map.pixels
            or _pose_data(vmap) != _pose_data(self.map)
        ):
            self.map = vmap
            self.map_updated = dt_util.utcnow().isoformat()
            self._changed()

    def _cloud_failed(self, reason: str) -> None:
        if reason != self.cloud_error:
            _LOGGER.info("No map from the Xiaomi cloud: %s", reason)
            self.cloud_error = reason
            self._changed()

    def message(self) -> str | None:
        """Return the hint shown on the picture, if any."""
        if self.link is None:
            return "Live path only. Log in to the Xiaomi cloud in the options for the floor plan."
        if self.map is None and self.cloud_error:
            return f"No floor plan yet: {self.cloud_error}"
        return None

    async def async_image(self) -> Rendered:
        """Return the picture, rendering it only when something changed."""
        async with self._render_lock:
            if self._rendered is None or self._rendered_version != self._version:
                version = self._version
                live = LiveState(
                    list(self.live.path), self.live.robot, self.live.docked
                )
                vmap, view, message = self.map, self.view, self.message()
                self._rendered = await self.hass.async_add_executor_job(
                    lambda: self._renderer.render(vmap, live, view, message=message)
                )
                self._rendered_version = version
            return self._rendered


def _new_positions(previous: list[Position], current: list[Position]) -> list[Position]:
    """Return the positions of a get_curpos answer that are new for the path.

    The robot answers its last positions, oldest first, so two answers in a row
    overlap: the new one starts with the end of the previous one. Added again,
    those would draw a line back across every corner. The first answer of a job
    can still hold positions from before it, so only its newest one counts.
    """
    if not previous:
        return current[-1:]
    for overlap in range(min(len(previous), len(current)), 0, -1):
        if previous[-overlap:] == current[:overlap]:
            return current[overlap:]
    return current


def _pose_data(vmap: ViomiMap) -> tuple[Any, ...]:
    return (
        vmap.robot,
        vmap.charger,
        len(vmap.path),
        vmap.path[-1:] if vmap.path else None,
    )
