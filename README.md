![Humiwell: Home Assistant integration and remote sensor control for Philips humidifiers](docs/header.svg)

A Home Assistant integration for **Philips humidifiers on the Air+ app** (cloud) with
**room control**: the fan level is decided from **room humidity sensors** of your choice
instead of the device's built-in sensor.

Tested with the HU5710 so far. Other Philips humidifiers on the Air+ app should work if they
use the same device keys; reports welcome.

This is an unofficial integration for a cloud without a public API: a new app version or a
change on Philips' side can break it at any time.

Needs Home Assistant 2026.10 or newer.

## Why
The built-in sensor sits next to the mist and reads well above the room. How far above
depends heavily on where the unit stands and on the air around it: a nearby radiator that
keeps the air moving helps, still air lets the mist linger around the unit. Then the
reading climbs, Auto stalls, and the room stays dry.

Humiwell started as a wish: *this humidifier's Auto mode should use an external sensor.* It
began as a small standalone program and became a Home Assistant integration, so any
humidity sensor in Home Assistant can be the room sensor.

**The humidifier and your room sensors act as one device:** one humidifier entity with the
room's humidity and the room's target, used like the device's Auto mode would be with its
sensor in the right place. That's why the controller is part of the integration and not a
generic thermostat or PID helper on top of a plain device. Good control needs the device's
internals:
- **Fan levels, not on/off:** up right away, down one level at a time, a command only when
  the level changes
- **Built-in sensor:** a short purge on high before the device's own 70 % cutoff, and a
  fallback when the room sensors drop out
- **Commands vs. buttons:** it knows which changes it sent, so a button press on the device
  means someone took over
- **Errors and pauses:** no build-up of demand while the tank is empty or the device is on
  manual; back on after the tank is refilled

**Both directions stay in sync:**
- The device's own modes can be chosen in Home Assistant as well as on the device
- A button press on the device switches the entity to manual and shows the mode
- Auto pressed on the device can hand control back to room control
- *Auto (device)* chosen in Home Assistant takes the entity's target
- Switched off on the device shows as off
- The **Control status** sensor says who is in charge

## What you get
- **Humidifier entity** (e.g. `humidifier.living_room_humidifier`): target humidity, room
  humidity, on/off and a mode:
  - *Room control*: the fan level is decided from the room sensors
  - *Auto (device)*, *Sleep*, *Medium*, *High*: the device's own modes, set here or with its
    buttons; room control stands aside. In *Auto (device)* the device regulates on its own
    sensor, with the entity's target. In the other modes there is no target
  - *Off*: turned off here or on the device; turning the entity on starts room control again
- **Control status** sensor: *Room control*, *Room control (built-in sensor)*, *Manual*,
  *Off: switched off on the device*, *Off in Home Assistant*, *Paused: device problem*,
  *Auto on the device: taking over*, *Holding: no room reading*, *No room sensors chosen*
- **Sensors:** room humidity (the value room control uses), device mode, built-in humidity,
  temperature, device target, fan level, drying progress
- **Binary sensors:** tank empty, not assembled, clean wick, drying wick, cloud connection,
  other error (error bits not decoded yet, raw code in its `error_code` attribute; please
  report it with what the device showed)
- **Light:** on/off, brightness (low or high) and effects: *Humidity* or the ambient effects
  *Warm*, *Dawn*, *Calm*, *Breath*
- **Keep key beep off** switch: the device turns its key beep back on whenever it's switched
  on or off; this turns it off again
- **Events** `humiwell_event` (`kind`, `message`, …): `error`/`resolved`, `drying`/`dried`,
  `purge`, `control`, `sensor`, `safety`, `target`

When the tank runs empty, the device dries its wick and switches itself off. Once the tank is
refilled, room control switches it on again.

## Installation
[![Open your Home Assistant instance and open this repository in HACS.](https://my.home-assistant.io/badges/hacs_repository.svg)](https://my.home-assistant.io/redirect/hacs_repository/?owner=michiwend&repository=ha-humiwell&category=integration)

Or in HACS: ⋮ → Custom repositories → `https://github.com/michiwend/ha-humiwell`, type
Integration. Then download Humiwell and restart Home Assistant.

Without HACS: copy `custom_components/humiwell` into your Home Assistant's
`config/custom_components` and restart.

## Setup
1. **Signing value:** the Air+ cloud signs every request with a value built into the
   Philips Air+ Android app, the same for every user of an app version. Download the app's
   APK (`com.philips.ph.homecare`, `.apk`, `.apkm` or `.xapk`), download
   [`tools/extract_signing_value.py`](tools/extract_signing_value.py) and run
   ```sh
   python3 extract_signing_value.py Philips_Air.apk
   ```
   It prints a value like `a_0123…` and sends nothing anywhere
2. **Add the integration:**

   [![Open your Home Assistant instance and start setting up Humiwell.](https://my.home-assistant.io/badges/config_flow_start.svg)](https://my.home-assistant.io/redirect/config_flow_start/?domain=humiwell)

   or Settings → Devices & services → Add → Humiwell. Paste the signing value, enter your
   Philips account e-mail and the one-time code, pick the humidifier
3. **Choose room sensors** under **Configure**. Until one is chosen, the humidifier is left
   alone
4. **Set the target** on the humidifier entity

The Air+ app keeps working alongside.

## How room control works
Every control interval, and right away on a new reading, the room humidity is compared with
the target:
- **Gap:** each % below target asks for one more fan level
- **History:** a gap that persists builds up extra push; it shrinks again above target
- **Demand** = gap + history, rounded to a fan level: up right away, down only once clearly
  lower, one level at a time
- **Purge:** just before the built-in sensor reaches the device's 70 % cutoff, a short run on
  high dries the sensor's pocket

**Buttons on the device** switch to manual until you choose *Room control*, turn the entity
on, or press Auto on the device (see the setting).

**Without room readings** it controls on the built-in sensor, minus how far that read above
the room at each fan level over the last hour. Good at off, sleep and medium, less so on high.

**Target changes** take effect 3 s after the last change, so dragging the dial doesn't step
the fan through every value.

**Attributes** of the humidifier entity: `level`, `sending`, `gap`, `history`, `demand`,
`builtin_offset`, `sensors_used`, `purge_left`, `handover_target`, `safety_off`.

## Settings (Configure)

| Setting | Default | What it does |
|---|---|---|
| Room humidity sensors | none | Humidity sensors in the room, away from the mist; several are averaged |
| Lowest level while controlling | off | Off: switches off once the room is well above target. Sleep: never switches off on its own |
| Safety switch-off | on | With lowest level sleep: switch off anyway when the room gets far too humid, back to sleep 1 % below the limit |
| Safety switch-off above target by | 5 % | Where that limit is |
| Auto button on the device | resumes room control | After 5 s on Auto: **resume room control**, **resume with the target set on the device**, or **pause room control** like any other button |

**Room sensors** (collapsed)

| Setting | Default | What it does |
|---|---|---|
| Averaging window | 300 s | Averages each sensor over this time, weighted by how long each value stood. Smooths fast, noisy sensors; 0 for sensors that only report changes |
| Sensor timeout | 60 min | Leaves out a sensor that hasn't reported for this long. For sensors with a heartbeat, about 3× the heartbeat |
| Fall back to the built-in sensor | on | Off: keep the current level until a room sensor is back |

**Control tuning** (collapsed; the defaults work well in a living room)

| Setting | Default | What it does |
|---|---|---|
| Gain | 1.0 | Fan levels per % below target. Lower if it overshoots |
| History build-up time | 10 min | Time for a steady gap to add its own size again. Lower if the room settles below target, higher if it overshoots |
| Switch off above target by | 3 % | With lowest level off: switch off right away this far above target |
| Step-down margin | 0.4 | How far demand must drop below a level before stepping down |
| Step-down interval | 180 s | At most one level down per this time |
| Control interval | 60 s | How often the level is decided |

**Built-in sensor purge** (collapsed)

| Setting | Default | What it does |
|---|---|---|
| Purge at built-in humidity | 69 % | When the purge starts |
| Purge duration | 240 s | How long it runs on high; 0 = never |

## Automations
Automations change the target or the mode. For example, laundry dries faster in drier air:
lower the target for a few hours after the washing machine is done.

```yaml
automation:
  - alias: Laundry drying
    mode: restart
    triggers:
      - trigger: state
        entity_id: sensor.washing_machine_status
        to: finished
    actions:
      - action: humidifier.set_humidity
        target:
          entity_id: humidifier.living_room_humidifier
        data:
          humidity: 40
      - delay: "06:00:00"
      - action: humidifier.set_humidity
        target:
          entity_id: humidifier.living_room_humidifier
        data:
          humidity: 55
```

## Troubleshooting
Turn on **Enable debug logging** on the integration's page (Settings → Devices & services
→ Humiwell). The log then includes every raw message to and from the cloud; turning it off
again downloads the log. It contains the device ID but no login data.

## Development
```sh
python3 -m venv .venv && .venv/bin/pip install -r requirements_test.txt
.venv/bin/python -m pytest -q
```

## Attributions
- The Air+ cloud protocol (air-matters cloud, AWS IoT shadow) is adapted from
  [Yooork/HA_Philips_Air_Plus](https://github.com/Yooork/HA_Philips_Air_Plus) (MIT)
- [ShorMeneses/philips-airplus-homeassistant](https://github.com/ShorMeneses/philips-airplus-homeassistant)
  showed how the Air+ app talks to the cloud
- Built with the help of [Claude Code](https://claude.com/claude-code)

## License
MIT, see [LICENSE](LICENSE).

## Trademarks
Philips is a trademark of Koninklijke Philips N.V. This project is not affiliated with or
endorsed by Philips or Versuni.
