# Viomi Vacuum V8 for Home Assistant

Local control of Viomi V6/V7/V8 robots (viomi.vacuum.v6/v7/v8/v9/v10/v13, including the
Mi Robot Vacuum-Mop P / STYJ02YM and STYTJ02YM) over the miIO LAN protocol, plus a **live
map camera**: the floor plan from the Xiaomi cloud with the robot moving on it, refreshed
every second, rotated, zoomed and moved the way you want. No Python requirements: the
protocol, the map parser and the renderer are built in.

Requires Home Assistant 2026.3 or later.

<!-- ha-marketplace:exclude-start -->
## Installation

[![Open your Home Assistant instance and open a repository in the Marketplace.](https://my.home-assistant.io/badges/marketplace_repository.svg)](https://my.home-assistant.io/redirect/marketplace_repository/?owner=raidenlal&repository=home-assistant-viomi-vacuum-v8&category=integration)

1. Open the badge above: the Marketplace (Home Assistant 2026.11+, **Settings > Marketplace**)
   offers to add this repository as a custom repository; then install **Viomi Vacuum V8**. Before
   2026.11, add it as a custom repository in HACS. Or copy `custom_components/viomi_vacuum_v8`
   into the `custom_components` folder of your configuration.
2. Restart Home Assistant.
3. **Settings > Devices & services > Add integration > Viomi Vacuum V8**, then either:
   - **Log in to the Xiaomi account (QR code)**: scan the code with your phone, or open the
     link, and log in with the account of the Mi Home app. Home Assistant finds the robot, its
     IP address and its token by itself, and the map gets its floor plan. With several robots
     you pick one.
   - **Enter the IP address and the token**: the token is shown by the
     [Xiaomi cloud tokens extractor](https://github.com/PiotrMachowski/Xiaomi-cloud-tokens-extractor).
     You can still log in for the floor plan afterwards.

A robot that announces itself on the network (mDNS, DHCP) also shows up under
**Discovered**.

Already installed through HACS? The Marketplace took the installation over in 2026.11. New
versions show up under **Settings > Updates** once they are published as a GitHub release.
<!-- ha-marketplace:exclude-end -->

### Coming from the YAML version

Nothing to do before the update. On the first start, the `vacuum:` entry with
`platform: viomi_vacuum_v8` is imported into a UI entry with the same name, so
`vacuum.viomi_vacuum_v8` and `sensor.viomi_vacuum_v8_battery` keep their entity IDs. A repair
then asks you to delete the YAML entry. The actions `viomi_vacuum_v8.clean_zone`,
`clean_area`, `clean_point`, `clean_segment`, `xiaomi_clean_zone` and `xiaomi_clean_point`
work as before; `repeats` is now optional.

The vacuum no longer carries the 24 raw robot properties as attributes. Their meaning is in
the new entities below. If a template needs a raw value, enable the disabled
**Raw status** sensor: its attributes hold every property as the robot reports it.

## Entities

| Entity | What it shows or does |
| --- | --- |
| Vacuum | Start, pause, resume, stop, return to dock, locate, spot cleaning (where it stands), fan speed (Silent, Standard, Medium, Turbo). State `error` when the robot needs help. Attributes `status`, `error`, `cleaned_area`, `cleaning_time`. |
| Status | What the robot does, in words: vacuuming, mopping, cleaning a zone, returning with low battery, charging, fully charged… |
| Error | The error in words, like "Wheels in the air" or "Stuck", "No error" otherwise. The attribute `code` has the number. |
| Battery, Charging | Battery level and whether it charges. |
| Cleaning time, Cleaned area | Of the current or last job. |
| Main brush, side brush, filter, mop left | Hours until replacement, with a **Reset** button each. |
| Cleaning mode | Vacuum, vacuum and mop, or mop. |
| Water level | Low, medium, high. |
| Clean twice | Every job twice. |
| Edge cleaning | The next job only cleans along the walls (vacuum mode). Can't change during a job. |
| Button lights | The lights of the buttons on the robot. |
| Voice volume | 0 (mute) to 10. |
| Mop attached, Dust bin, Water tank | What is installed. |
| Do not disturb, start, end | No automatic jobs and no voice in these hours. Only on robots that have them. |
| Mop route | S-shaped or Y-shaped. Only on robots that report it. |
| Map in use | The saved map (floor) in use. Only on robots with several maps. |
| Remember the map | Keep the map between jobs. Disabled by default. |
| Map | The map camera, see [Map](#map). |

Entities for features a robot doesn't have are not created. What the robot supports is
asked at setup and kept; if the robot was busy then, it's asked again later, and the new
entities appear by themselves.

### Why the old version showed "random codes"

The robot reports one number, `err_state`, for both errors (500-537, like 514 "stuck") and
notices (2101-2110, like 2105 "fully charged" or 2103 "charging"). The old version showed it
raw. This version turns errors into the **Error** sensor and the `error` state of the vacuum,
and notices into the **Status** sensor. A code that nobody has documented yet shows as
"Unknown error" with its number, without putting the vacuum into the error state, and is
logged once with the raw status, so it can be added.

## Errors

The **Error** sensor (`sensor.viomi_vacuum_v8_error`) has the error by name as its state,
for automations, and the number in its `code` attribute. Except for 527 and unknown codes,
the vacuum is in the `error` state too.

| Code | State | Shown as |
| --- | --- | --- |
| 500 | `lidar_timeout` | Laser distance sensor blocked |
| 501 | `wheels_suspended` | Wheels in the air, put the robot on the floor |
| 502, 518 | `low_battery` | Battery too low |
| 503, 528 | `dust_bin_missing` | Dust bin missing |
| 507 | `location_unknown` | Cannot find its position |
| 508 | `uneven_ground` | Uneven ground, move the robot to a flat floor |
| 509 | `cliff_sensor_error` | Cliff sensor error, wipe the sensors |
| 510 | `collision_sensor_error` | Bumper error, check the collision sensor |
| 511, 512 | `cannot_return_to_dock` | Could not return to the dock |
| 513 | `cannot_navigate` | Could not get there, remove obstacles |
| 514 | `stuck` | Stuck, remove obstacles |
| 515 | `charging_error` | Charging error, clean the charging contacts |
| 516 | `temperature_error` | Temperature error, let the robot cool down |
| 521 | `water_tank_missing` | Water tank missing |
| 522 | `mop_missing` | Mop missing |
| 525 | `water_tank_empty` | Not enough water in the tank |
| 527 | `remove_mop` | Remove the mop and the water tank |
| 529 | `mop_and_water_tank_missing` | Mop and water tank missing |
| 530 | `mop_and_box_missing` | Mop and 2-in-1 container missing |
| 531 | `box_missing` | 2-in-1 container missing |
| 537 | `do_not_disturb` | Not cleaning during do-not-disturb hours |
| other | `unknown_error` | Unknown error |

A notification when the robot needs help:

```yaml
alias: Vacuum needs help
triggers:
  - trigger: state
    entity_id: sensor.viomi_vacuum_v8_error
    not_to: [none, unknown, unavailable]
actions:
  - action: notify.notify
    data:
      message: >-
        Vacuum: {{ state_translated('sensor.viomi_vacuum_v8_error') }}
        (code {{ state_attr('sensor.viomi_vacuum_v8_error', 'code') }})
```

There's no need to send the robot home on an error: until someone helps it, it ignores
commands, and with a low battery it drives home by itself.

## It keeps working by itself

- **New IP address.** The robot is followed to its new address: Home Assistant's DHCP and
  mDNS discovery report it, the Xiaomi cloud knows it, and after two minutes without an
  answer the integration searches the network with a broadcast. Another device at the old
  address is recognized by its device ID. A fixed address in the router is not needed.
- **New token.** The token changes when the robot is reset or added to the Mi Home app
  again; the robot then answers but ignores commands. With the Xiaomi login, the new token is
  taken from the cloud. Without it, after two minutes Home Assistant asks for it
  (**Re-authenticate**: log in with the QR code, or enter the token). If the robot answers
  the old token again, the question goes away by itself.
- **Firmware differences.** The robots don't all react to the same pause, stop and dock
  commands. After each of them the integration checks that the robot reacted, tries the next
  known variant if it didn't, and remembers the one that worked, also across restarts.
- **Busy or offline robot.** Every request has a 3 s timeout and 2 retries, so a robot that
  is off never blocks Home Assistant. Two lost polls in a row keep the last state.

## Map

The robot has no map on its LAN API: it uploads the map to the Xiaomi cloud, where the Mi
Home app reads it. The **Map** camera (`camera.viomi_vacuum_v8_map`) combines two sources:

- **Floor plan, from the Xiaomi cloud.** Rooms in colors with their names, walls, no-go
  areas, virtual walls, zones, the dock and the cleaned path. Downloaded every 10 s while the
  robot cleans (before each download the robot is asked to upload a fresh map, like the app
  does), every 30 minutes while it rests, and right after a job starts or ends.
- **Live position, from the robot itself.** Read over the LAN every 2 s while it cleans, and
  drawn as a path on top. Without a Xiaomi login the camera shows only this path around the
  dock.

### Log in

During setup, or later in **Configure > Log in to the Xiaomi cloud for the map**: scan the QR
code with the camera of your phone, or open the login link on any device, and log in to the
Xiaomi account the robot belongs to. Two-factor checks and captchas happen on Xiaomi's page.
Home Assistant stores a session token, never your password, and uses it to download the map
file and to find the robot's address and token when they change. It renews itself; if
Xiaomi ends the session, Home Assistant asks you to scan a new code, and the robot keeps
working meanwhile. **Log out of the Xiaomi cloud** removes it.

### Show it on a dashboard

```yaml
type: picture-entity
entity: camera.viomi_vacuum_v8_map
camera_view: live   # refreshes every second; "auto" refreshes every 10 s
show_name: false
show_state: false
```

### Rotate, zoom, move

On the device page, under **Configuration**, or as entities on any dashboard:

| Entity | What it does |
| --- | --- |
| Map rotation | Degrees clockwise, -180 to 180. Any angle, not only 90° steps. |
| Map zoom | 1 shows the whole floor plan, up to 6. |
| Map offset X, Map offset Y | Moves the map right/down by a percentage of the picture (negative: left/up), to center an off-center map. |
| Map picture size | Longer side of the picture in pixels, 300 to 2000. |

The picture follows within a second and the values survive restarts. The floor plan is
cropped to the house automatically, so offsets are only needed for fine-tuning.

### Rooms

With the floor plan, the rooms of the map (ID and name) go to the vacuum entity by
themselves: in the vacuum entity's settings, map them to Home Assistant areas once, then use
`vacuum.clean_area`, also by voice. The camera has them in its `rooms` attribute;
`viomi_vacuum_v8.clean_segment` takes their IDs or names.

### Map cards

The camera has a `calibration_points` attribute (robot meters to picture pixels, in the format
of the [Xiaomi Vacuum Map Card](https://github.com/PiotrMachowski/lovelace-xiaomi-vacuum-map-card)).
An untested starting point for drawing zones with that card:

```yaml
type: custom:xiaomi-vacuum-map-card
entity: vacuum.viomi_vacuum_v8
map_source:
  camera: camera.viomi_vacuum_v8_map
calibration_source:
  camera: true
map_modes:
  - name: Clean zone
    icon: mdi:select-drag
    selection_type: MANUAL_RECTANGLE
    coordinates_rounding: false
    max_selections: 5
    repeats_type: EXTERNAL
    max_repeats: 3
    service_call_schema:
      service: viomi_vacuum_v8.clean_zone
      service_data:
        entity_id: "[[entity_id]]"
        zone: "[[selection]]"
        repeats: "[[repeats]]"
```

### Map options

**Configure > Settings**: how often the live position is read (default 2 s), how often the
floor plan is downloaded while cleaning (default 10 s), and whether the robot is asked to
upload its map before each download (default on).

## Options

**Settings > Devices & services > Viomi Vacuum V8 > Configure > Settings**

- **Match the cleaning mode to the container**: when you insert the dust bin, the water tank
  or the 2-in-1 container, or attach or remove the mop, the cleaning mode follows (vacuum,
  vacuum and mop, or mop). Only a change triggers it, so a mode you pick by hand afterwards
  stays. On by default, like the old version (which reset it every 30 seconds).
- **Rooms**: only without the Xiaomi login (which brings the rooms of the map):
  `10: Kitchen, 11: Living room`.

To change the IP address or the token by hand, use **Reconfigure** on the entry.

## Actions

| Action | Data |
| --- | --- |
| `viomi_vacuum_v8.clean_zone` | `zone: [[x1, y1, x2, y2], …]`, `repeats: 1-3` |
| `viomi_vacuum_v8.clean_area` | `area: [[x1, y1, x2, y2, x3, y3, x4, y4], …]`, `repeats: 1-3` |
| `viomi_vacuum_v8.clean_point` | `point: [x, y]` |
| `viomi_vacuum_v8.clean_segment` | `segments: [10, 11]`, `segments: ["Kitchen", "Hall"]` or `segments: 10`; `repeats: 1-3` cleans each room that often in a row |
| `viomi_vacuum_v8.rename_room` | `room: 10` or `room: Kitchen`, `name: Dining room` |
| `viomi_vacuum_v8.set_restrictions` | `walls: [[x1, y1, x2, y2], …]`, `zones: [[x1, y1, …, x4, y4], …]`; replaces all, empty removes all |
| `viomi_vacuum_v8.raw_command` | `command: get_prop`, `params: ["run_state"]`; returns the robot's answer |

Coordinates are meters in the robot's map frame, which has its origin where the map was
started (usually the dock).

```yaml
action: viomi_vacuum_v8.clean_segment
target:
  entity_id: vacuum.viomi_vacuum_v8
data:
  segments: [Kitchen, Hall]
```

## How it talks to the robot

- One UDP request per poll: every second while it cleans or returns, every 5 s while it
  pauses, every 30 s when it rests, and right after every command. A robot that answers
  slowly (over a second) or not at all is polled less often, up to every 5 s, and every
  second again after ten quick answers. Consumables, do-not-disturb hours and saved maps
  every 10 minutes.
- Command formats follow [Valetudo](https://github.com/Hypfer/Valetudo) (which runs on these
  robots), python-miio and homebridge-xiaomi-roborock-vacuum. In particular: pause uses
  operation 2, stop while returning uses `set_charge [0]`, and docking while docked is skipped
  (the robot would keep bumping into the dock).

## Troubleshooting

- **Download diagnostics** on the device page: it has the raw status, the decoded values,
  what the robot supports and which command variants it reacts to, without the token, the
  login or network details.
- Debug logging:

  ```yaml
  logger:
    logs:
      custom_components.viomi_vacuum_v8: debug
  ```

## Credits

Based on the work of [@nqkdev](https://github.com/nqkdev),
[@KrzysztofHajdamowicz](https://github.com/KrzysztofHajdamowicz) and
[@tykarol](https://github.com/tykarol). Protocol details from Valetudo, python-miio and
homebridge-xiaomi-roborock-vacuum. The map format follows Valetudo and the Xiaomi Cloud Map
Extractor; the cloud login, the device list and the request signing are adapted from the
Xiaomi Cloud Map Extractor and the Xiaomi Cloud Tokens Extractor by Piotr Machowski (MIT
License). The map test files come from Valetudo (Apache License 2.0).
