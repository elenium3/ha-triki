# Development

## Setup

```bash
git clone https://github.com/elenium3/ha-triki
cd ha-triki
scripts/setup          # .venv with requirements_test.txt and the Bluetooth component's requirements
. .venv/bin/activate
pre-commit install     # optional: ruff, whitespace, yaml/json, codespell on every commit
```

`requirements_test.txt` pins the toolchain; `pytest-homeassistant`, published with
every Home Assistant release since 2026.11, in turn pins the Home Assistant version the tests run against (Dependabot bumps
both monthly). The Bluetooth component imports `usb`, whose pinned requirements
are not installed by the test package; `scripts/setup` and CI take them from the
installed Home Assistant's manifests.

## Checks

```bash
scripts/check          # what CI runs: ruff check + format, mypy, pytest with the 95 % gate
```

The ruff rule set is the subset of Home Assistant core's that applies to a custom
integration plus the `S` (bandit) rules; mypy runs strict. Both are configured
in `pyproject.toml`. The security workflow additionally runs zizmor on the
workflows, Gitleaks and CodeQL. CI also runs weekly on a schedule so that
hassfest and HACS validation catch upstream rule changes between releases.

## Layout

```
custom_components/triki/
  __init__.py      entry setup, migration, platform forwarding
  config_flow.py   discovery, manual pick, options
  device.py        TrikiDevice: advertisements, link, stream, idle/sleep timers
  gestures.py      GestureDetector: pure-Python state machine, no HA imports
  protocol.py      GATT UUIDs, commands, frame parser, Sample (no HA imports)
  models.py        TrikiOptions parsed once from the entry
  capture.py       optional raw session recorder
  entity.py        base entity, device info
  event.py, binary_sensor.py, switch.py, sensor.py
  diagnostics.py
tests/             pytest-homeassistant, mocked bleak client
tools/
  triki_probe.py   standalone probe: scan, info, LED, record, guided capture
  replay.py        run a capture through the parser and gesture detector
blueprints/automation/triki/   automation blueprints (light remote, action per gesture)
site/
  build.py         the reference page about the cap: template and texts (en, pl, ru)
  src/             its styles, scripts, images and the recording the card replays
```

`protocol.py` and `gestures.py` deliberately have no Home Assistant imports so
that the tools and the tests can use them directly. See
[Architecture](architecture.md) for how the pieces interact.

## Working with a real token

`tools/triki_probe.py` needs only `bleak` and a local adapter:

```bash
python tools/triki_probe.py scan                      # find the token (press its button)
python tools/triki_probe.py info                      # firmware, battery, services
python tools/triki_probe.py led                       # blink the LED
python tools/triki_probe.py record --rate 52 --seconds 20 --label shake
python tools/triki_probe.py guided                    # prompts for a series of gestures
```

`record` and `guided` write `captures/*.jsonl` and print what the parser and the
detector make of the stream, live. The same format is produced by the
integration's *Record raw sessions* option.

Replay a capture after changing a threshold in `gestures.py`:

```bash
python tools/replay.py captures/20261029-shake.jsonl
python tools/replay.py captures/20261029-shake.jsonl --frames   # dump every decoded frame
```

The output lists, per labelled segment, the events the detector produces now
next to the events that were recorded live.

## Tests

- `test_protocol.py`: frame parsing, re-sync on garbage, commands.
- `test_gestures.py`: the detector on synthetic streams (presses, turns, shake,
  start-up discard, button/knob interaction).
- `test_init.py`, `test_device_errors.py`: end-to-end through Home Assistant
  with a mocked bleak client: discovery, connect, stream, entities, bus events,
  every failure path, migration.
- `test_idle.py`: idle rate switch, activity during a rate write, sleep
  disconnect.
- `test_config_flow.py`, `test_diagnostics.py`.
- `test_blueprints.py`: both blueprints and the README's example automation
  run in Home Assistant, including a restart (unavailable and back).
- `test_handling_replay.py`, `test_session_replay.py`: recorded sessions in
  `tests/fixtures` run through the detector.
- `tests/js/*.test.mjs` (`node --test`): the card's strings, angles, hints and
  config defaults.

`tests/conftest.py` provides `setup` (a loaded entry for a sleeping token) and
`connect()` (one fresh advertisement, a mocked client, the notify callback).
`tests/helpers.py::frame()` builds a 14-byte frame from physical units.

CI also runs the suite on the oldest supported core and on the newest release.
The oldest one has only the predecessor of `pytest-homeassistant`, so tests
import Home Assistant's helpers from `tests/ha_testing.py`, which picks the
package that is installed. The job for the newest release fails when the test
package has not followed a monthly release within 14 days
(`scripts/check_core_is_current.py`).

## Releasing

1. Update `CHANGELOG.md`: move *Unreleased* into a new version section.
2. Tag `vX.Y.Z` and publish a GitHub release with that section as the notes
   (`gh release create vX.Y.Z --notes-file …`). The release workflow stamps the
   version into `manifest.json` and attaches `triki.zip`, which the Marketplace and HACS
   install.

## The reference page

<https://elenium3.github.io/ha-triki/> is built from `site/` by the *Pages*
workflow on every push to `main` that touches the page, the card or
`docs/images/`. It shows the integration's own card replaying a recording, so
the card files are copied in at build time. To look at it locally:

```
python3 site/build.py
python3 -m http.server -d site/_site 8000
```

The Polish and Russian texts are written for their readers, not translated
line by line; keep the three languages to the same sections.

## Branch protection

`.github/rulesets/main.json` is the ruleset for `main`: no deletion or force
push, changes only through a pull request with resolved threads, required
checks test, lint, hassfest, hacs, zizmor and Gitleaks. Create it once, then
push changes to the existing one (its id is in `gh api repos/elenium3/ha-triki/rulesets`):

```bash
gh api -X POST repos/elenium3/ha-triki/rulesets --input .github/rulesets/main.json
gh api -X PUT repos/elenium3/ha-triki/rulesets/<id> --input .github/rulesets/main.json
```

## Conventions

- Commit messages: imperative, one topic, body explains *why*.
- Hardware observations go into the docs with numbers and conditions (adapter or
  proxy, distance, RSSI), not into code comments alone.
- Do not add gestures without a capture that shows them.
