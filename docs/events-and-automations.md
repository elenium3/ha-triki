# Events and automations

Every gesture is published twice: as a state change of the `event` entity and as
a bus event `triki_event`. Use whichever fits. The entity is easier in the UI;
the bus event carries `device_id` and `address` and is convenient for
device-independent automations.

## Event types

| `event_type` | Data | When |
|---|---|---|
| `wake` | | The token woke up and the link is established. Not emitted on a quick resume after a weak-signal drop. |
| `single_press` | `source: wake` for the press that woke the token | One short press: on release, or after the multi-press window if that option is on. |
| `multi_press` | `press_count`: 2 or 3 | Multi-press option on: a double or triple press. More than three presses count as three. |
| `long_press_start` | | Button held for 0.8 s. Reported while still held. |
| `long_press_end` | | Button released after a long press, or the link dropped while it was held. The release does not produce a `single_press`. |
| `rotate_cw`, `rotate_ccw` | `steps`, `degrees`, `speed`, `position` | Turned around the vertical axis by at least one knob step, flat on a surface or held within 40° of level. Once the token goes edge-on (picked up off the table, say), the knob is off until it lies still again. Not while the token is being picked up or handled: when less than 65 % of its turning over the last 0.5 s is about the vertical, the knob does not count. Several steps can arrive in one event after a fast turn. Muted while the button is down and for 0.8 s after release, and for 0.5 s after a jolt, a shake or free fall. |
| `rotate_cw`, `rotate_ccw` with `source: hand` | `steps`, `degrees`, `speed`, `position`, `source` | *Knob in the hand* (off by default): the token held edge-on and spun about its own axis. The same events as the knob, so a knob automation follows the hand too; check `source` to tell them apart. |
| `tilt_right`, `tilt_left` | `repeat` | *Tilt in the hand* option: the token held level and leaned right or left by more than 25°; one event with `repeat: false`, then one every 0.4 s with `repeat: true` while it stays leaned. |
| `tilt_forward`, `tilt_back` | `repeat` | *Tilt forward and back* option (off by default): the same hold, leaned away from you or towards you by more than 25°; the same `repeat`. Not yet checked on hardware. |
| `shake` | | Several quick back-and-forth swings. One event per episode. |
| `tap` | | A jolt on a token that is at rest: a finger tap on the table, a light knock. Reported once the token is still again (up to 0.4 s). Motion gestures option. |
| `throw` | | Free fall of at least 60 ms: a toss or a drop. Motion gestures option. |
| `flip` | | Turned upside down and held still for 0.3 s; the way back is a flip too. Motion gestures option. |

### Gesture status

What has been confirmed on hardware (firmware 3.2.1-A, through an ESPHome proxy
and a Raspberry Pi 5 adapter):

| Gesture | Status |
|---|---|
| wake, press, long press, double and triple press | Reliable. |
| rotate | Reliable flat on a surface or held level. On the 29 Oct 2026 session a brisk back-and-forth spin on the table reported 85 % of the turned angle, between the fingers 65–70 % (the rest is the remainder dropped at every reversal and pause). A press twists the token in the hand; those false rotations are filtered. A token that went edge-on on the way up does not turn the knob until it lies still again. |
| shake | Confirmed: 4 of 4 through a proxy, one event per shake about a second after it starts, no false taps or rotations while swinging. Timed on the frames' arrival clock, so lost frames and the 26 Hz idle rate only delay it. |
| tap | Confirmed on the table: 4 of 5 finger taps. Not detected when the token is knocked against something while being moved in the hand (by design: it must be at rest before the jolt). |
| throw | Confirmed: 3 tosses and a drop gave 5 events, a catch can count twice. |
| flip | Confirmed on a real turn-over. Also fires when the token is held upside down in the hand for 0.3 s. |
| tilt in the hand | Confirmed: 5 steps right and 5 left in the card's check, no wrong side; no false steps from knocks or tosses on the recorded sessions. |

## Bus event

```yaml
event_type: triki_event
data:
  device_id: 1a2b3c…
  address: C4:43:28:XX:XX:XX
  type: rotate_cw
  steps: 1
  degrees: 30.0
  speed: 42
```

`speed` is the mean turning rate in °/s over the frames that made up the step,
pauses left out. On hardware a slow hand turn reads 25-40, a normal one 40-150,
a flick of the wrist several hundred.

## Blueprints

Two blueprints cover the usual cases without YAML. Import one, then create an
automation from it and pick the cap's Action entity.

| Blueprint | What it does | |
|---|---|---|
| Light remote | Press toggles a light, the knob dims it (never below 1 %, so it does not switch off), long press sets a brightness (100 % by default). The step per knob notch is an input. | [![Import](https://my.home-assistant.io/badges/blueprint_import.svg)](https://my.home-assistant.io/redirect/blueprint_import/?blueprint_url=https%3A%2F%2Fgithub.com%2Felenium3%2Fha-triki%2Fblob%2Fmain%2Fblueprints%2Fautomation%2Ftriki%2Ftriki_light.yaml) |
| An action for each gesture | One action field per gesture: press, double, triple and long press, both knob directions, tilt right, left, forward and back, shake, flip. Empty fields do nothing. In knob actions `{{ steps }}` is the number of notches. | [![Import](https://my.home-assistant.io/badges/blueprint_import.svg)](https://my.home-assistant.io/redirect/blueprint_import/?blueprint_url=https%3A%2F%2Fgithub.com%2Felenium3%2Fha-triki%2Fblob%2Fmain%2Fblueprints%2Fautomation%2Ftriki%2Ftriki_actions.yaml) |

Both ignore the event entity coming back from unavailable after a restart.
The source is in [`blueprints/automation/triki`](../blueprints/automation/triki).

The examples below use `event.triki_action`. A real cap's entities carry its
number, for example `event.triki_1234567890_action`,
`sensor.triki_1234567890_face_up` and `switch.triki_1234567890_led`: put your
own in. An example with a wrong entity id saves without an error and never
runs.

## Example: button toggles a light, knob dims it, long press for full warm white

This is the setup the integration was developed with. It is split into three
automations on purpose. A fast turn produces many `rotate` events per second; if
they queue up behind a slow light, presses get stuck in the queue. Giving the
rotation its own automation in `restart` mode means only the latest step is
acted on and presses are handled immediately.

```yaml
automation:
  - alias: "Triki: press toggles the ceiling light"
    mode: queued
    max: 3
    triggers:
      - trigger: state
        entity_id: event.triki_action
        not_from: unavailable  # a restart restores the last event
    conditions:
      - condition: template
        value_template: >-
          {{ trigger.to_state.state not in ['unavailable', 'unknown']
             and trigger.to_state.attributes.event_type == 'single_press' }}
    actions:
      - action: light.toggle
        target:
          entity_id: light.ceiling

  - alias: "Triki: knob dims the ceiling light"
    mode: restart
    triggers:
      - trigger: state
        entity_id: event.triki_action
        not_from: unavailable  # a restart restores the last event
    conditions:
      - condition: template
        value_template: >-
          {{ trigger.to_state.state not in ['unavailable', 'unknown']
             and trigger.to_state.attributes.event_type in ['rotate_cw', 'rotate_ccw'] }}
      - condition: state
        entity_id: light.ceiling
        state: "on"
    actions:
      - action: light.turn_on
        target:
          entity_id: light.ceiling
        data:
          # clamped to 1 %: brightness_step_pct would switch the light off at the
          # bottom, and the knob then needs a press to bring it back
          brightness_pct: >-
            {% set cur = (state_attr('light.ceiling', 'brightness') | int(0)) * 100 / 255 %}
            {% set delta = 8 * (trigger.to_state.attributes.steps | default(1) | int)
               * (1 if trigger.to_state.attributes.event_type == 'rotate_cw' else -1) %}
            {{ [1, [100, (cur + delta) | round(0)] | min] | max | int }}

  - alias: "Triki: long press = full warm white"
    mode: single
    triggers:
      - trigger: state
        entity_id: event.triki_action
        not_from: unavailable  # a restart restores the last event
    conditions:
      - condition: template
        value_template: >-
          {{ trigger.to_state.state not in ['unavailable', 'unknown']
             and trigger.to_state.attributes.event_type == 'long_press_start' }}
    actions:
      - action: light.turn_on
        target:
          entity_id: light.ceiling
        data:
          brightness_pct: 100
          color_temp_kelvin: 2700
```

## Example: hold to brighten, let go to stop

`long_press_start` arrives while the cap is still held and `long_press_end`
when it is let go. In `restart` mode any new event ends the running loop, so
the release stops the dimming; the repeat count is only a safety limit.

```yaml
automation:
  - alias: "Triki: hold to brighten"
    mode: restart
    triggers:
      - trigger: state
        entity_id: event.triki_action
        not_from: unavailable  # a restart restores the last event
    actions:
      - condition: template
        value_template: >-
          {{ trigger.to_state.state not in ['unavailable', 'unknown']
             and trigger.to_state.attributes.event_type == 'long_press_start' }}
      - repeat:
          count: 20
          sequence:
            - action: light.turn_on
              target:
                entity_id: light.ceiling
              data:
                brightness_step_pct: 5
                transition: 0.2
            - delay: 0.2
```

## Example: the knob sets the brightness directly

Every knob event carries `position`, 0 to 100: one full turn covers the whole
range and it stops at the ends. The same value is the entity
`number.<name>_knob_position`, kept across restarts; set it from an automation
(to the lamp's current brightness, say) and the next turn goes on from there.

```yaml
automation:
  - alias: "Triki: the knob is the brightness"
    mode: restart
    triggers:
      - trigger: state
        entity_id: event.triki_action
        not_from: unavailable  # a restart restores the last event
    conditions:
      - condition: template
        value_template: >-
          {{ trigger.to_state.state not in ['unavailable', 'unknown']
             and trigger.to_state.attributes.event_type in ['rotate_cw', 'rotate_ccw'] }}
    actions:
      - action: light.turn_on
        target:
          entity_id: light.ceiling
        data:
          brightness_pct: "{{ trigger.to_state.attributes.position }}"
```

## Example: a fast turn changes the volume in bigger steps

```yaml
  - alias: "Triki: knob sets the volume"
    mode: restart
    triggers:
      - trigger: state
        entity_id: event.triki_action
        not_from: unavailable  # a restart restores the last event
    conditions:
      - condition: template
        value_template: >-
          {{ trigger.to_state.state not in ['unavailable', 'unknown']
             and trigger.to_state.attributes.event_type in ['rotate_cw', 'rotate_ccw'] }}
    actions:
      - action: media_player.volume_set
        target:
          entity_id: media_player.kitchen
        data:
          volume_level: >-
            {% set a = trigger.to_state.attributes %}
            {% set step = 0.05 if a.speed | default(0) | int >= 150 else 0.01 %}
            {% set delta = step * (a.steps | default(1) | int)
               * (1 if a.event_type == 'rotate_cw' else -1) %}
            {% set cur = state_attr('media_player.kitchen', 'volume_level') | float(0) %}
            {{ [0, [1, cur + delta] | min] | max | round(2) }}
```

## Example: the side that is up picks the mode

Lying green side up, the knob dims the bedroom; metal side up, the living room.
Add a condition on `sensor.triki_face_up` to each knob automation:

```yaml
      - condition: state
        entity_id: sensor.triki_face_up
        state: pcb_up
```

## Example: double press cycles colour presets

```yaml
  - alias: "Triki: double press = next preset"
    mode: single
    triggers:
      - trigger: state
        entity_id: event.triki_action
        not_from: unavailable  # a restart restores the last event
    conditions:
      - condition: template
        value_template: >-
          {{ trigger.to_state.state not in ['unavailable', 'unknown']
             and trigger.to_state.attributes.event_type == 'multi_press'
             and trigger.to_state.attributes.press_count == 2 }}
    actions:
      - variables:
          presets: [2700, 4000, 6500]
          current: "{{ state_attr('light.ceiling', 'color_temp_kelvin') | int(4000) }}"
          next: >-
            {% set ns = namespace(i=0) %}
            {% for k in presets %}{% if k == current %}{% set ns.i = loop.index %}{% endif %}{% endfor %}
            {{ presets[ns.i % presets | count] }}
      - action: light.turn_on
        target:
          entity_id: light.ceiling
        data:
          color_temp_kelvin: "{{ next }}"
```

## Example: triple press or shake starts a light effect

Looping effects should run as scripts in `restart` mode and stop themselves when
the light goes off. If several lamps are involved and one of them is slow (Wi‑Fi
bulbs often are), give every lamp its own loop instead of one group call per
step; otherwise the whole effect waits for the slowest lamp.

```yaml
  - alias: "Triki: triple press or shake toggles the police lights"
    mode: single
    triggers:
      - trigger: state
        entity_id: event.triki_action
        not_from: unavailable  # a restart restores the last event
    conditions:
      - condition: template
        value_template: >-
          {{ trigger.to_state.state not in ['unavailable', 'unknown']
             and (trigger.to_state.attributes.event_type == 'shake'
                  or (trigger.to_state.attributes.event_type == 'multi_press'
                      and trigger.to_state.attributes.press_count == 3)) }}
    actions:
      - if:
          - condition: state
            entity_id: script.police_lights
            state: "on"
        then:
          - action: script.turn_off
            target:
              entity_id: script.police_lights
          - action: light.turn_on
            target:
              entity_id: light.ceiling
            data:
              color_temp_kelvin: 2700
              brightness_pct: 100
        else:
          - action: script.turn_on
            target:
              entity_id: script.police_lights
```

## Example: media player — press pauses, knob is the volume, double press skips

The volume automation uses `restart` mode for the same reason as the dimmer:
a fast turn must not queue twenty service calls behind a slow receiver.

```yaml
  - alias: "Triki: press toggles playback"
    mode: queued
    max: 3
    triggers:
      - trigger: state
        entity_id: event.triki_action
        not_from: unavailable  # a restart restores the last event
    conditions:
      - condition: template
        value_template: >-
          {{ trigger.to_state.state not in ['unavailable', 'unknown']
             and trigger.to_state.attributes.event_type == 'single_press' }}
    actions:
      - action: media_player.media_play_pause
        target:
          entity_id: media_player.kitchen

  - alias: "Triki: knob sets the volume"
    mode: restart
    triggers:
      - trigger: state
        entity_id: event.triki_action
        not_from: unavailable  # a restart restores the last event
    conditions:
      - condition: template
        value_template: >-
          {{ trigger.to_state.state not in ['unavailable', 'unknown']
             and trigger.to_state.attributes.event_type in ['rotate_cw', 'rotate_ccw'] }}
    actions:
      - action: media_player.volume_set
        target:
          entity_id: media_player.kitchen
        data:
          volume_level: >-
            {% set v = state_attr('media_player.kitchen', 'volume_level') | float(0.3) %}
            {% set step = 0.03 * (trigger.to_state.attributes.steps | default(1) | int) %}
            {{ [0, [1, v + (step if trigger.to_state.attributes.event_type == 'rotate_cw' else -step)] | min] | max }}

  - alias: "Triki: double press skips the track"
    mode: single
    triggers:
      - trigger: state
        entity_id: event.triki_action
        not_from: unavailable  # a restart restores the last event
    conditions:
      - condition: template
        value_template: >-
          {{ trigger.to_state.state not in ['unavailable', 'unknown']
             and trigger.to_state.attributes.event_type == 'multi_press'
             and trigger.to_state.attributes.press_count == 2 }}
    actions:
      - action: media_player.media_next_track
        target:
          entity_id: media_player.kitchen
```

## Example: thermostat — knob moves the set point by 0.5 °C

```yaml
  - alias: "Triki: knob sets the bedroom temperature"
    mode: restart
    triggers:
      - trigger: state
        entity_id: event.triki_action
        not_from: unavailable  # a restart restores the last event
    conditions:
      - condition: template
        value_template: >-
          {{ trigger.to_state.state not in ['unavailable', 'unknown']
             and trigger.to_state.attributes.event_type in ['rotate_cw', 'rotate_ccw'] }}
    actions:
      - action: climate.set_temperature
        target:
          entity_id: climate.bedroom
        data:
          temperature: >-
            {% set t = state_attr('climate.bedroom', 'temperature') | float(20) %}
            {% set step = 0.5 * (trigger.to_state.attributes.steps | default(1) | int) %}
            {{ [16, [26, t + (step if trigger.to_state.attributes.event_type == 'rotate_cw' else -step)] | min] | max }}
```

## Example: blinds — press toggles, long press stops, knob sets the position

```yaml
  - alias: "Triki: blinds"
    mode: restart
    triggers:
      - trigger: state
        entity_id: event.triki_action
        not_from: unavailable  # a restart restores the last event
    conditions:
      - condition: template
        value_template: "{{ trigger.to_state.state not in ['unavailable', 'unknown'] }}"
    actions:
      - variables:
          kind: "{{ trigger.to_state.attributes.event_type }}"
      - choose:
          - conditions: "{{ kind == 'single_press' }}"
            sequence:
              - action: cover.toggle
                target:
                  entity_id: cover.living_room
          - conditions: "{{ kind == 'long_press_start' }}"
            sequence:
              - action: cover.stop_cover
                target:
                  entity_id: cover.living_room
          - conditions: "{{ kind in ['rotate_cw', 'rotate_ccw'] }}"
            sequence:
              - action: cover.set_cover_position
                target:
                  entity_id: cover.living_room
                data:
                  position: >-
                    {% set p = state_attr('cover.living_room', 'current_position') | int(50) %}
                    {% set step = 10 * (trigger.to_state.attributes.steps | default(1) | int) %}
                    {{ [0, [100, p + (step if kind == 'rotate_cw' else -step)] | min] | max }}
```

## Example: triple press calls for help

A bedside or bathroom use: three quick presses send a notification to every
phone and flash the hallway light. `shake` works as a second trigger for people
who cannot find the button.

```yaml
  - alias: "Triki: triple press calls for help"
    mode: single
    triggers:
      - trigger: state
        entity_id: event.triki_action
        not_from: unavailable  # a restart restores the last event
    conditions:
      - condition: template
        value_template: >-
          {{ trigger.to_state.state not in ['unavailable', 'unknown']
             and (trigger.to_state.attributes.event_type == 'shake'
                  or (trigger.to_state.attributes.event_type == 'multi_press'
                      and trigger.to_state.attributes.press_count == 3)) }}
    actions:
      - action: notify.notify
        data:
          title: "Triki"
          message: "Help requested from the bedroom at {{ now().strftime('%H:%M') }}"
      - repeat:
          count: 5
          sequence:
            - action: light.toggle
              target:
                entity_id: light.hallway
            - delay: "00:00:01"
```

## Example: the LED as a status light

The LED can only be written while the token is linked, so set it on `wake`,
right after the link comes up. Here it shows whether a window is open.

```yaml
  - alias: "Triki: LED shows an open window"
    mode: single
    triggers:
      - trigger: state
        entity_id: event.triki_action
        not_from: unavailable  # a restart restores the last event
    conditions:
      - condition: template
        value_template: >-
          {{ trigger.to_state.state not in ['unavailable', 'unknown']
             and trigger.to_state.attributes.event_type == 'wake' }}
    actions:
      - action: >-
          switch.turn_{{ 'on' if is_state('binary_sensor.window', 'on') else 'off' }}
        target:
          entity_id: switch.triki_led
        continue_on_error: true
```

## Example: low battery warning

The battery sensor updates at most every 30 minutes while the token is idle, so
a plain numeric state trigger is enough.

```yaml
  - alias: "Triki: battery low"
    triggers:
      - trigger: numeric_state
        entity_id: sensor.triki_battery
        below: 20
        for: "01:00:00"
    actions:
      - action: notify.notify
        data:
          message: "Triki battery at {{ states('sensor.triki_battery') }} %: time for a CR2032."
```

## Using the device trigger UI

In the automation editor: *Add trigger → Device → your Triki*, then pick a
gesture (*Press*, *Double press*, *Long press*, *Knob clockwise*…). The list shows the gestures
turned on for the cap. Double and triple press are separate triggers here
(`double_press`, `triple_press`), although the entity reports both as
`multi_press`. Knob events carry `steps` in
`trigger.event.data.steps`.

```yaml
triggers:
  - trigger: device
    domain: triki
    device_id: 0123456789abcdef0123456789abcdef
    type: single_press
```

Device triggers listen to the `triki_event` bus event, so a restart does not
fire them. The State trigger on `event.<name>_action` used in the examples
above works too; it needs the template condition on `event_type` and
`not_from: unavailable`.

## Tips

- Multi-press delays single presses by the window (0.5 s by default). If you do not use
  double or triple press, leave the option off and presses are instant.
- The press that wakes a sleeping token arrives as `wake` and then `single_press` with
  `source: wake` (*Count the wake-up as a press*, on by default). Use `single_press` for
  "the button was pressed"; `wake` alone also fires after a Home Assistant
  restart or a dropped link, when nobody pressed anything.
- Holding the link (sleep timeout 0) makes the token react at any time but costs
  battery; see [Configuration](configuration.md#idle-and-sleep-how-the-link-behaves).
