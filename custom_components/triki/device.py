"""Connection manager for one Triki token.

Lifecycle: the token sleeps a few seconds after it stops moving and only
advertises while awake (button press / motion). We listen for its
advertisements through Home Assistant's Bluetooth stack (local adapter or
ESPHome proxy), connect as soon as it shows up, start the IMU stream and turn
samples into events. After ``idle_timeout`` seconds without activity the link
stays up but the stream is re-started at ``IDLE_RATE`` (a fresh link is slow
and lossy for 10-20 s, so dropping it is the expensive path); the first motion
or press brings the configured rate back. Only after ``sleep_timeout`` seconds
is the link dropped so the token can sleep.
"""

from __future__ import annotations

import asyncio
import contextlib
import logging
import re
import time
from collections import deque
from collections.abc import Callable, Coroutine
from dataclasses import dataclass
from datetime import timedelta
from itertools import pairwise
from typing import Any

from bleak import BleakClient
from bleak.backends.device import BLEDevice
from bleak.exc import BleakError
from bleak_retry_connector import (
    BleakClientWithServiceCache,
    BleakNotFoundError,
    BleakOutOfConnectionSlotsError,
    establish_connection,
)
from homeassistant.components import bluetooth
from homeassistant.components.bluetooth import BaseHaRemoteScanner
from homeassistant.config_entries import ConfigEntry
from homeassistant.const import EVENT_HOMEASSISTANT_STARTED
from homeassistant.core import CALLBACK_TYPE, HomeAssistant, callback
from homeassistant.exceptions import HomeAssistantError
from homeassistant.helpers import device_registry as dr
from homeassistant.helpers import issue_registry as ir
from homeassistant.helpers import typing as ha_typing
from homeassistant.helpers.event import async_call_later, async_track_time_interval
from homeassistant.util import dt as dt_util

from .capture import Capture
from .const import (
    BATTERY_LOW_CLEAR_MARGIN,
    BATTERY_LOW_LEVEL,
    BATTERY_REFRESH_INTERVAL,
    BATTERY_SAVER_LEVEL,
    BUS_EVENT,
    DEFAULT_SLEEP_TIMEOUT,
    DOMAIN,
    EVENT_SINGLE_PRESS,
    IDLE_RATE,
    ISSUE_BATTERY_LOW,
    ISSUE_LINK_LOSSY,
    ISSUE_NOT_RESPONDING,
    TILT_PUBLISH_INTERVAL,
)
from .gestures import KNOB_EVENTS, GestureDetector
from .linkquality import LinkQuality
from .models import TrikiOptions
from .orientation import CalibrationError, Orientation
from .protocol import (
    BATTERY_LEVEL_UUID,
    CTRL_UUID,
    FIRMWARE_REV_UUID,
    HARDWARE_REV_UUID,
    NUS_RX_UUID,
    NUS_TX_UUID,
    FrameParser,
    Sample,
    led_command,
    start_command,
    stop_command,
)

_LOGGER = logging.getLogger(__name__)

# "leave this field alone" for the device registry. Home Assistant 2026.12
# renames the sentinel and warns about the old name; older cores have only that.
Undefined: Any = getattr(ha_typing, "Undefined", None)
if Undefined is None:
    Undefined = ha_typing.UNDEFINED

# An advertisement older than this is a replay from the cache, not a wake-up.
_FRESH_ADV_S = 10.0
_IDLE_CHECK_S = 2.0
_RECONNECT_BACKOFF_S = 3.0
# Right after Home Assistant starts, the proxies have not reported the token yet,
# so a wake-up heard only by the host's own adapter would link through it, often
# far weaker (−85 dBm on hci0 after a restart on 2026-11-18). An advert through a
# local adapter waits this long after the start for a proxy to hear it too.
_PROXY_GRACE_S = 30.0
_SHAKE_LOG_LEN = 3  # recorded shakes kept for diagnostics
# Home Assistant only calls advertisement callbacks when the advertised data
# changes. Triki always advertises the same payload, so after the first wake-up
# the callback goes silent for minutes. We therefore also poll the last seen
# advertisement: if it is this fresh, the token is awake right now.
_CONNECT_TIMEOUT_S = 12.0
_POLL_S = 1.0
_POLL_FRESH_S = 10.0
_ADVERT_HISTORY = 32  # advertisement timestamps kept for the cadence figures
_ADVERT_NOTIFY_S = 1.0  # rssi state writes and advert log lines at most this often
# The token can accept the connection but refuse to stream (start ack 21 01, no
# frames). Do not keep waking it in a loop.
_STREAM_WATCHDOG_S = 3.0
_STOP_TIMEOUT_S = 2.0  # the stop write must not hold up an idle/unload disconnect
_NO_STREAM_COOLDOWN_S = 60.0
_DUP_WINDOW_S = 0.003  # identical chunks closer than this are one notification
# After we drop the link on idle, the token keeps advertising for several more
# seconds. Reconnecting in that window resets its sleep timer, so it never sleeps
# and we reconnect forever. Instead wait until its advertisements go stale (it
# slept), then only reconnect on a genuinely fresh wake-up. This is how long with
# no advertisement counts as "asleep".
_IDLE_COOLDOWN_S = 10.0
# A reconnect sooner than this after a drop is a resume of the same awake session
# (a weak-signal link loss), not a fresh wake-up, so it must not re-emit "wake".
_WAKE_GAP_S = 5.0
# How long the token must stop advertising before we treat it as asleep and arm
# for the next wake-up. Must outlast the few seconds it keeps advertising after we
# drop the link, or we would reconnect to the same still-awake token.
_SLEEP_GAP_S = 15.0
# The token advertises this long after a dropped link before it sleeps, and a
# press meanwhile starts it over (firmware 3.2.1-A, 2026-11-23: neither the rate
# nor the payload of its adverts changes, so the press itself is not seen).
_DOZE_S = 180.0
# It never sleeps sooner than this after a drop (the doze measured 181 s): a
# silence before it is adverts Home Assistant missed (a weak link, or the token
# out of range for a while), not sleep. Taking such a silence for sleep made a
# press nobody pressed, and reconnected to a dozing token.
_DOZE_MIN_S = 165.0
# Readiness states, see TrikiDevice.readiness.
READINESS = ("connected", "dozing", "asleep", "not_responding")
# Only the button wakes the token (firmware 3.2.1-A: picking it up, shaking it or
# knocking the table did not, 2026-11-23), so a wake from real sleep is a press.
# "Real sleep" means we heard nothing from it for _SLEEP_GAP_S before the advert:
# after a Home Assistant start or a dropped link it keeps advertising instead.
# A press is reported only if the link came up this soon after that advert.
_WAKE_PRESS_MAX_S = 10.0
# The LED write fails now and then with a GATT error on a fresh link (seen by
# other clients too); a short retry is enough.
_LED_WRITE_TIMEOUT_S = 5.0
_LED_WRITE_RETRIES = 3
_LED_WRITE_RETRY_DELAY_S = 0.3
# Identify: enough blinks to catch the eye, short enough to cost the cell nothing
_IDENTIFY_BLINKS = 3
_IDENTIFY_ON_S = 0.3
_IDENTIFY_OFF_S = 0.3
# This many connect failures in a row for an awake token is worth one warning
# per outage: the entities only show "asleep", which looks normal, and the
# default log level hides anything below a warning.
_UNREACHABLE_AFTER = 3
# Battery: the token re-measures only while the stream is stopped and then pushes
# the value by notification (6 s after STOP on the test unit). The value read
# right after a connect is taken under load (27 % against 82 % at rest on the
# same cell) and never changes while the stream runs.
_BATTERY_REFRESH_WAIT_S = 10.0  # how long the stream may stay stopped for a measurement
# The first notification after STOP can still carry the loaded figure (27 % at
# 3.0 s, then 82 % at 4-6 s on the test unit): after a value, keep the pause
# open for a quiet spell this long and take the last one.
_BATTERY_SETTLE_S = 3.0
_BATTERY_CHECK_S = 60.0  # how often to look for an idle moment once a refresh is due
# After a link drops on its own a healthy token advertises for about three
# minutes. One that stays silent this long has locked up (seen with a weak
# cell: nothing until the cell is pulled) or was carried out of range.
_SILENT_AFTER_DROP_S = 60.0
CALIBRATION_KEY = "calibration"
_CHECK_TTL_S = 30.0  # a guided check ends unless its card renews it this often
# The sleep step waits out the doze with nothing to do in the card, often in a
# background tab whose timers the browser slows to one a minute: hold the check
# for the whole step from here.
_CHECK_SLEEP_TTL_S = 420.0
_BATTERY_IDLE_FOR_REFRESH_S = 30.0  # no presses or motion for this long before pausing
# Live motion for the card: at most this often, and only while someone listens.
LIVE_INTERVAL_S = 1 / 30
# The pose is integrated on the token's sample clock, not on arrival times. A proxy
# sometimes holds notifications back for a second or two and then delivers them in a
# burst; on arrival times that is one long gap (dropped by the filter) and then frames
# an instant apart, so the turn made meanwhile was lost. The sample clock steps one
# sample period per frame and only re-syncs to arrival time after a long silence.
CLOCK_RESYNC_S = 5.0
# The LSM6DSL runs about 2 % faster than its nominal rate (53.0 frames/s at 52 Hz on
# the owner's tokens); the factor is measured per token over windows of this length.
ODR_WINDOW_S = 20.0
ODR_SCALE_RANGE = (0.98, 1.06)


@dataclass(slots=True)
class LinkStats:
    """Counters since setup, exposed through diagnostics."""

    adverts: int = 0  # advertisements seen (every one on HA 2026.10+, changed ones before)
    connects: int = 0
    connect_failures: int = 0
    drops: int = 0  # the token (or the radio) closed the link, not us
    stream_refusals: int = 0  # connected, but no frames after the start command
    notifications: int = 0
    frames: int = 0
    rate_switches: int = 0  # idle <-> active stream rate changes over the live link
    led_write_retries: int = 0  # LED writes that needed a second (or third) try
    parser_dropped_bytes: int = 0
    last_source: str | None = None  # scanner the last link went through (the advert's until known)
    last_link_s: float | None = None  # time to establish the last link
    last_session_s: float | None = None  # how long the last link lasted


def _doze_memory(hass: HomeAssistant) -> dict[str, tuple[float, float]]:
    """Dozing tokens by address, kept across an entry reload (not a restart)."""
    data: dict[str, Any] = hass.data.setdefault(DOMAIN, {})
    memory: dict[str, tuple[float, float]] = data.setdefault("doze", {})
    return memory


class TrikiDevice:
    """State + BLE session for a single token."""

    def __init__(
        self,
        hass: HomeAssistant,
        address: str,
        name: str,
        options: TrikiOptions,
        *,
        entry: ConfigEntry,
    ) -> None:
        self.hass = hass
        self.entry = entry
        self.address = address
        self.name = name
        self.options = options
        self.stream_rate = options.rate  # what the token was last told to stream at
        self._rate_write_pending = False
        # BlueZ/bleak may deliver one notification several times (the count grew by
        # one per connection in captures): ignore other clients and repeats.
        self._stale_notifs = 0
        self._dup_notifs = 0
        self._last_chunk: bytes | None = None
        self._last_chunk_t = 0.0
        self.stats = LinkStats()
        self._session_t0 = 0.0

        self._parser = FrameParser()
        self._detector = GestureDetector(
            options.rate,
            knob_step_deg=options.knob_step,
            invert_rotation=options.invert_rotation,
            multi_press_window_s=options.multi_press_window,
            motion_gestures=options.motion_gestures,
            multi_press=options.multi_press,
            knob=options.knob,
            shake=options.shake,
            tilt=options.tilt,
            tilt_forward=options.tilt_forward,
            hand_knob=options.hand_knob,
        )
        self._capture = Capture(hass, name) if options.capture else None

        self._client: BleakClient | None = None
        self._lock = asyncio.Lock()
        self._stopping = False
        self._connecting = False
        self._expected_disconnect = False
        self._last_attempt = 0.0
        self._no_connect_until = 0.0
        self._await_sleep = False
        self._awake_seen = 0.0
        self._doze_started = 0.0  # the idle disconnect that started the doze
        # the last time the token was heard (advert) or known silent (link drop),
        # host monotonic seconds; a long gap before an advert means it had slept
        self._last_heard = 0.0
        self._slept_until: float | None = None  # the advert that ended a sleep
        self._wake_press_pending = False
        self._connect_task: asyncio.Task[Any] | None = None
        self._last_drop = 0.0
        self._last_skip: str | None = None
        self.every_advertisement = False  # the HA 2026.10 per-advertisement callback is in use
        self._advert_times: deque[float] = deque(maxlen=_ADVERT_HISTORY)
        self._last_advert_notify = 0.0
        self._fail_streak = 0
        self._unreachable_logged = False
        # monotonic time of the last stream pause for it; -inf so the first idle
        # switch refreshes even on a host whose monotonic clock is young
        self._battery_refreshed = float("-inf")
        self._battery_event = asyncio.Event()  # set by a battery notification
        self._battery_pause = False  # the stream is stopped for a measurement right now
        self._pause_level: int | None = None  # the highest level reported in this pause
        self._unsub_adv: CALLBACK_TYPE | None = None
        self._unsub_started: CALLBACK_TYPE | None = None
        self._proxy_grace_until = 0.0
        # the stream around each recent shake, for diagnostics (see SHAKE_RECORD_S)
        self.shake_log: deque[dict[str, Any]] = deque(maxlen=_SHAKE_LOG_LEN)
        self._unsub_poll: CALLBACK_TYPE | None = None
        self._unsub_idle: CALLBACK_TYPE | None = None
        self._unsub_battery: CALLBACK_TYPE | None = None
        self._unsub_watchdog: CALLBACK_TYPE | None = None
        self._unsub_silence: CALLBACK_TYPE | None = None
        self._unsub_doze: CALLBACK_TYPE | None = None
        self._streaming = False

        self._state_listeners: list[Callable[[], None]] = []
        # told when this device object goes away (entry reload or unload), so a
        # live card subscribes again to the new one instead of freezing
        self._gone_listeners: list[Callable[[], None]] = []
        # (callback, also while a guided check runs)
        self._event_listeners: list[tuple[Callable[[str, dict[str, Any]], None], bool]] = []
        # a guided check from the card: gestures reach only that card, the stream
        # stays at full rate and the link is not dropped as idle
        self._check_owner: str | None = None
        # the check's sleep step: the link was dropped as after idling, and this
        # check must not skip the wait for sleep that it is there to test
        self._check_sleeping = False
        self._check_until = 0.0
        self._unsub_check: CALLBACK_TYPE | None = None
        # live motion (the Lovelace card): called at most every LIVE_INTERVAL_S
        self._motion_listeners: list[Callable[[dict[str, Any]], None]] = []
        self._orientation = Orientation()
        self._clk_t: float | None = None  # sample-clock time of the last frame
        self._odr_scale = 1.0
        self.link_quality = LinkQuality()
        self._odr_anchor: tuple[float, int, int] | None = None  # (arrival, frames, rate)
        self._logo_angle: float | None = None
        self._load_calibration()
        self._last_sample: Sample | None = None
        self._last_live_pub = 0.0

        # public state
        self.connected = False
        # the link dropped on its own and the token has not been heard since
        self.unresponsive = False
        self.button = False
        # what Home Assistant last set during the current link, else unknown: the
        # token's CTRL reads back ff whatever the LED does (firmware 3.2.1-A)
        self.led_on: bool | None = None
        self._identify_lock = asyncio.Lock()  # one blink at a time
        # where the knob stands, 0-100: moved by turns, set by the number entity
        self.knob_position = 50.0
        self.battery: int | None = None
        # the last level measured during a stream pause in this process; the
        # restored and connect-time values may be loaded figures
        self.battery_rest: int | None = None
        self.rssi: int | None = None
        self.firmware: str | None = None
        self.hardware: str | None = None
        self.pitch: float | None = None
        self.roll: float | None = None
        self.face: str | None = None  # gestures.FACES
        self.device_id: str | None = None

        self._last_activity = 0.0
        self._last_motion_t = 0.0
        self._last_tilt_pub = 0.0

    # ------------------------------------------------------------ listeners
    @callback
    @callback
    def restore_battery(self, level: int) -> None:
        """Seed the level from the sensor's last state (a restart or reload).

        The connect-time read happens under load and shows 17-27 % on a token
        that rests at 80+; with a known level it is skipped and the next idle
        pause measures a fresh one.
        """
        if self.battery is None:
            self.battery = level

    def async_add_listener(self, cb: Callable[[], None]) -> CALLBACK_TYPE:
        self._state_listeners.append(cb)
        return lambda: self._state_listeners.remove(cb)

    @callback
    def async_add_event_listener(
        self, cb: Callable[[str, dict[str, Any]], None], *, during_check: bool = False
    ) -> CALLBACK_TYPE:
        """Gestures as they are recognised.

        While a guided check runs (see :meth:`start_check`) only listeners added
        with ``during_check`` hear them, and nothing goes on the bus: turning the
        token for the check must not dim the lights.
        """
        item = (cb, during_check)
        self._event_listeners.append(item)
        return lambda: self._event_listeners.remove(item)

    @property
    def link_source_name(self) -> str | None:
        """The name of the scanner (adapter or proxy) the current link went through."""
        source = self.stats.last_source
        if not self.connected or not source:
            return None
        scanner = bluetooth.async_scanner_by_source(self.hass, source)
        name = getattr(scanner, "name", None)
        if not name:
            return None  # an address alone says nothing to a person, and it is private
        # HA names scanners "hm-ble-esp32 (D0:EF:76:33:5A:0E)": keep the name only
        return re.sub(r"\s*\((?:[0-9A-Fa-f]{2}[:-]){5}[0-9A-Fa-f]{2}\)\s*$", "", name) or None

    # ------------------------------------------------------------ guided check
    @property
    def checking(self) -> bool:
        return self._check_owner is not None and time.monotonic() < self._check_until

    @property
    def check_owner(self) -> str | None:
        return self._check_owner if self.checking else None

    @callback
    def start_check(self, owner: str) -> bool:
        """Start or renew a guided check for ``owner`` (one card session).

        Returns False when another session holds a check that has not expired.
        A check ends by itself ``_CHECK_TTL_S`` after the last renewal, so a
        closed browser tab cannot leave the token silent.
        """
        if self.checking and self._check_owner != owner:
            return False
        started = not self.checking
        self._check_owner = owner
        self._hold_check(_CHECK_TTL_S)
        if started:
            _LOGGER.debug("%s: guided check started", self.name)
            self._last_activity = time.monotonic()
            if (
                self.connected
                and self.stream_rate != self.options.rate
                and not self._rate_write_pending
            ):
                self._create_task(self._async_set_rate(self.options.rate), "checkrate")
            self._notify()
        return True

    @callback
    def stop_check(self, owner: str) -> None:
        if self._check_owner != owner:
            return
        self._end_check()

    @callback
    def _check_expired(self, _now: Any) -> None:
        self._unsub_check = None
        if self._check_owner is not None and time.monotonic() >= self._check_until:
            _LOGGER.debug("%s: guided check expired", self.name)
            self._end_check()

    @callback
    def check_sleep(self, owner: str) -> bool:
        """The check's sleep step: drop the link now, as after idling."""
        if not self.checking or self._check_owner != owner or not self.connected:
            return False
        _LOGGER.debug("%s: the check asks it to sleep", self.name)
        self._check_sleeping = True
        self._hold_check(_CHECK_SLEEP_TTL_S)
        self._sleep_now()
        return True

    @callback
    def _hold_check(self, ttl: float, *, shorten: bool = False) -> None:
        """Keep the check for ``ttl`` more, never less than it already has
        unless ``shorten``."""
        until = time.monotonic() + ttl
        if not shorten:
            until = max(self._check_until, until)
        self._check_until = until
        self._cancel_timer("_unsub_check")
        self._unsub_check = async_call_later(
            self.hass, until - time.monotonic(), self._check_expired
        )

    @callback
    def _end_check(self) -> None:
        self._cancel_timer("_unsub_check")
        # _check_sleeping stays until the next link: a check that ends or lapses
        # mid-doze and starts again must not skip the wait it was testing
        self._check_owner = None
        self._check_until = 0.0
        self._last_activity = time.monotonic()  # idle timers count from the end of the check
        self._notify()

    @callback
    def async_add_motion_listener(self, cb: Callable[[dict[str, Any]], None]) -> CALLBACK_TYPE:
        """Live motion snapshots (see :meth:`motion_snapshot`) while frames arrive."""
        self._motion_listeners.append(cb)
        return lambda: self._motion_listeners.remove(cb)

    def motion_snapshot(self) -> dict[str, Any] | None:
        """Pose and the last frame, for the live card; None before any frame."""
        s = self._last_sample
        if s is None or not self._orientation.ready:
            return None
        bias = self._detector.gyro_bias or (0.0, 0.0, 0.0)
        roll, pitch, yaw = self._orientation.euler
        return {
            "quaternion": [round(c, 5) for c in self._orientation.quaternion],
            "euler": [round(roll, 1), round(pitch, 1), round(yaw, 1)],
            "gyro": [round(s.gx - bias[0], 1), round(s.gy - bias[1], 1), round(s.gz - bias[2], 1)],
            "accel": [round(s.ax, 3), round(s.ay, 3), round(s.az, 3)],
            "button": s.button,
            # for the guided check's link figures: frames since setup, the rate
            # asked for and the host's clock (frames over time = the real rate)
            "frames": self.stats.frames,
            "rate": self.stream_rate,
            "ts": round(time.monotonic(), 3),
        }

    # ------------------------------------------------------------ calibration
    def _load_calibration(self) -> None:
        cal = self.entry.data.get(CALIBRATION_KEY) or {}
        mount = cal.get("mount")
        if isinstance(mount, list) and len(mount) == 4:
            self._orientation.mount = (
                float(mount[0]),
                float(mount[1]),
                float(mount[2]),
                float(mount[3]),
            )
        logo = cal.get("logo")
        self._logo_angle = float(logo) if isinstance(logo, (int, float)) else None

    @property
    def logo_angle(self) -> float | None:
        """Degrees: how the metal logo is turned against the PCB on this token.

        The crown is crimped on at any angle, so this differs from token to token.
        It is set by the owner in the card (matching a picture to the real cap) and
        only used to draw the model.
        """
        return self._logo_angle

    @property
    def calibrated(self) -> bool:
        return self._orientation.mount != (1.0, 0.0, 0.0, 0.0)

    @callback
    def calibrate(self, step: str, angle: float | None = None) -> None:
        """The card's calibration: ``flat``, ``logo`` or ``clear``.

        ``flat`` (lying on the table) levels the cap on that table and zeroes the
        heading so the front points away from the viewer; it raises
        :class:`CalibrationError` when the token is not lying still. ``logo``
        stores the logo's angle in degrees. Both are kept in the config entry's data.
        """
        o = self._orientation
        if step == "clear":
            o.mount = (1.0, 0.0, 0.0, 0.0)
            self._logo_angle = None
        elif step == "logo":
            if angle is None:
                raise CalibrationError("no_angle")
            self._logo_angle = round((angle + 180.0) % 360.0 - 180.0, 1)
        elif not self.streaming:
            raise CalibrationError("asleep")
        elif step == "flat":
            o.calibrate_flat()
            o.reset_heading()
        else:
            raise CalibrationError("unknown_step")
        data = dict(self.entry.data)
        data[CALIBRATION_KEY] = {
            "mount": [round(c, 6) for c in o.mount],
            "logo": self._logo_angle,
        }
        self.hass.config_entries.async_update_entry(self.entry, data=data)
        self._notify()

    @property
    def waiting_for_sleep(self) -> bool:
        """Dropped on idle: no reconnect until the token has really slept."""
        return self._await_sleep and not self.connected

    @property
    def readiness(self) -> str:
        """Whether a press reaches Home Assistant now.

        connected: on the link, a press is an event. dozing: dropped on idle and
        still advertising; a press is not seen, it only starts the doze over.
        asleep: a press wakes it. not_responding: the link dropped by itself and
        the token has not been heard since.
        """
        if self.connected:
            return "connected"
        if self.unresponsive:
            return "not_responding"
        if self._await_sleep and not self._slept_now() and not self._check_wakes_it:
            return "dozing"
        return "asleep"

    @property
    def _check_wakes_it(self) -> bool:
        """An open check reconnects on a press while dozing (the owner presses it
        to wake it), except in its own sleep step, which waits for sleep."""
        return self.checking and not self._check_sleeping

    def _slept_now(self) -> bool:
        """Dropped on idle: the adverts stopped, and late enough to be sleep."""
        now = time.monotonic()
        return now - self._awake_seen >= _SLEEP_GAP_S and now - self._doze_started >= _DOZE_MIN_S

    @property
    def doze_left_s(self) -> int | None:
        """While dozing, seconds until it sleeps if nobody presses it (0 once
        overdue: a press made it doze on)."""
        if self.readiness != "dozing":
            return None
        return max(0, round(_DOZE_S - (time.monotonic() - self._doze_started)))

    @callback
    def _arm_doze_check(self) -> None:
        """Dozing turns into asleep with no event of its own: the adverts stop."""
        self._cancel_timer("_unsub_doze")
        now = time.monotonic()
        delay = max(
            _SLEEP_GAP_S - (now - self._awake_seen), _DOZE_MIN_S - (now - self._doze_started)
        )
        self._unsub_doze = async_call_later(self.hass, max(0.0, delay) + 0.5, self._doze_check)

    @callback
    def _doze_check(self, _now: Any) -> None:
        self._cancel_timer("_unsub_doze")
        if self._await_sleep and not self.connected and not self._slept_now():
            self._arm_doze_check()  # the gap is there, the doze is not over yet
        self._notify()

    @property
    def streaming(self) -> bool:
        """Frames are arriving on the current link."""
        return self._streaming

    @callback
    def reset_heading(self) -> None:
        """Make the token's current heading yaw 0 (it drifts: there is no compass)."""
        self._orientation.reset_heading()
        self._notify()  # the card drops its "direction unknown" hint

    @property
    def heading_known(self) -> bool:
        """Whether the model points the way the cap lies (see Orientation)."""
        return self._orientation.heading_known

    @callback
    def _notify(self) -> None:
        for cb in list(self._state_listeners):
            cb()

    @callback
    def _create_task(self, coro: Coroutine[Any, Any, Any], name: str) -> asyncio.Task[Any]:
        """Run a background task that dies with the config entry (unload cancels it)."""
        return self.entry.async_create_background_task(
            self.hass, coro, f"{DOMAIN}_{name}_{self.address}"
        )

    @callback
    def _emit(self, kind: str, data: dict[str, Any] | None = None) -> None:
        data = data or {}
        if kind in KNOB_EVENTS and not self.checking:
            # a full turn covers the whole range; clockwise is up
            turn = data.get("degrees", 0) / 360 * 100
            self.knob_position = min(
                100.0, max(0.0, self.knob_position + (turn if kind == "rotate_cw" else -turn))
            )
            data = {**data, "position": round(self.knob_position)}
        _LOGGER.debug("%s: event %s %s", self.name, kind, data)
        if self._capture:
            self._capture.write({"event": kind, "data": data})
        checking = self.checking
        for cb, during_check in list(self._event_listeners):
            if during_check or not checking:
                cb(kind, data)
        if checking:
            return
        self.hass.bus.async_fire(
            BUS_EVENT,
            {
                "device_id": self.device_id,
                "address": self.address,
                "type": kind,
                **data,
            },
        )

    # ------------------------------------------------------------ lifecycle
    @callback
    def async_start(self) -> None:
        self._stopping = False
        if not self.hass.is_running:
            # set up during the start: proxies get their grace once it is over
            self._proxy_grace_until = float("inf")
            self._unsub_started = self.hass.bus.async_listen_once(
                EVENT_HOMEASSISTANT_STARTED, self._on_ha_started
            )
        # Home Assistant 2026.10 delivers every advertisement of an address;
        # older versions only changed ones (the token's payload never changes),
        # which is why they also need the 1 s poll of the last advertisement.
        self._last_heard = bluetooth.MONOTONIC_TIME()  # a start is not a silence
        if (doze := _doze_memory(self.hass).pop(self.address, None)) is not None:
            self._await_sleep = True
            self._awake_seen, self._doze_started = doze
            self._arm_doze_check()
        register_every = getattr(bluetooth, "async_register_advertisement_callback", None)
        if register_every is not None:
            self.every_advertisement = True
            self._unsub_adv = register_every(self.hass, self._on_every_advertisement, self.address)
            return
        self._unsub_adv = bluetooth.async_register_callback(
            self.hass,
            self._on_advertisement,
            bluetooth.BluetoothCallbackMatcher(address=self.address, connectable=True),
            bluetooth.BluetoothScanningMode.ACTIVE,
        )
        self._unsub_poll = async_track_time_interval(
            self.hass, self._poll_awake, timedelta(seconds=_POLL_S)
        )

    @callback
    def _on_ha_started(self, _event: Any) -> None:
        self._unsub_started = None
        self._proxy_grace_until = time.monotonic() + _PROXY_GRACE_S

    def _local_source(self, source: str) -> bool:
        scanner = bluetooth.async_scanner_by_source(self.hass, source)
        return scanner is not None and not isinstance(scanner, BaseHaRemoteScanner)

    @callback
    def async_add_gone_listener(self, cb: Callable[[], None]) -> CALLBACK_TYPE:
        """Called once when this device object stops (the entry reloads or unloads)."""
        self._gone_listeners.append(cb)

        def remove() -> None:
            if cb in self._gone_listeners:
                self._gone_listeners.remove(cb)

        return remove

    async def async_stop(self) -> None:
        self._stopping = True
        for cb in list(self._gone_listeners):
            cb()
        self._gone_listeners.clear()
        if self._unsub_started is not None:
            self._unsub_started()
            self._unsub_started = None
        self._cancel_timer("_unsub_check")
        self._cancel_timer("_unsub_silence")
        self._cancel_timer("_unsub_doze")
        if self._await_sleep and not self.connected:
            # an entry reload (new options, Apply in the card) must not connect
            # the new instance to a token that is still dozing off
            _doze_memory(self.hass)[self.address] = (self._awake_seen, self._doze_started)
        for attr in ("_unsub_adv", "_unsub_poll"):
            unsub = getattr(self, attr)
            if unsub:
                unsub()
                setattr(self, attr, None)
        task = self._connect_task
        if task is not None and not task.done():
            # a connect in flight must finish or be undone before the entry is
            # gone, or its link outlives us until the next stale-link sweep
            task.cancel()
            with contextlib.suppress(asyncio.CancelledError):
                await task
        await self.async_disconnect()

    @callback
    def _poll_awake(self, _now: Any) -> None:
        """Catch wake-ups whose advertisement HA did not dispatch (unchanged data)."""
        if self._stopping or self.connected or self._lock.locked():
            return
        info = bluetooth.async_last_service_info(self.hass, self.address, connectable=True)
        if info is not None:
            self._heard(info.time)
            self._maybe_connect(info, _POLL_FRESH_S)

    @callback
    def _heard(self, t: float) -> None:
        """An advert at ``t``: after a silence of _SLEEP_GAP_S it ended a sleep,
        unless the token cannot have slept yet (see _DOZE_MIN_S)."""
        # _last_drop is 0 until the first drop; host monotonic time starts at boot,
        # so on a host up for less than _DOZE_MIN_S "0" must not read as a drop
        dozing = self._last_drop and t - self._last_drop < _DOZE_MIN_S
        if t - self._last_heard >= _SLEEP_GAP_S and not dozing:
            self._slept_until = t
        self._last_heard = max(self._last_heard, t)

    @callback
    def _on_every_advertisement(self, service_info: bluetooth.BluetoothServiceInfoBleak) -> None:
        if not service_info.connectable:
            return
        self._on_advertisement(service_info, None)

    @callback
    def _on_advertisement(
        self,
        service_info: bluetooth.BluetoothServiceInfoBleak,
        change: bluetooth.BluetoothChange | None,
    ) -> None:
        now = time.monotonic()
        self.stats.adverts += 1
        self._advert_times.append(service_info.time)
        self._heard(service_info.time)
        rssi_changed = service_info.rssi != self.rssi
        self.rssi = service_info.rssi
        # an awake token advertises several times a second: one state write and
        # one log line per second is plenty
        if now - self._last_advert_notify >= _ADVERT_NOTIFY_S:
            self._last_advert_notify = now
            if rssi_changed:
                self._notify()
            _LOGGER.debug(
                "%s: advert via %s rssi %s age %.1fs",
                self.name,
                service_info.source,
                service_info.rssi,
                bluetooth.MONOTONIC_TIME() - service_info.time,
            )
        self._maybe_connect(service_info, _FRESH_ADV_S)

    @property
    def measured_rate(self) -> float | None:
        """Frames per second actually received (diagnostics)."""
        if not self.connected:
            return None
        rate = self._detector.measured_rate
        return None if rate is None else round(rate, 1)

    @property
    def gyro_bias(self) -> list[float] | None:
        """Gyro zero offset learned at rest, °/s (diagnostics)."""
        b = self._detector.gyro_bias
        return None if b is None else [round(v, 2) for v in b]

    @property
    def advertisement_cadence(self) -> dict[str, Any]:
        """Recent advertisement timing for diagnostics (seconds)."""
        times = list(self._advert_times)
        gaps = sorted(b - a for a, b in pairwise(times))
        return {
            "every": self.every_advertisement,
            "recent": len(times),
            "last_age_s": round(bluetooth.MONOTONIC_TIME() - times[-1], 1) if times else None,
            "median_interval_s": round(gaps[len(gaps) // 2], 3) if gaps else None,
            "min_interval_s": round(gaps[0], 3) if gaps else None,
        }

    @callback
    def _maybe_connect(
        self, service_info: bluetooth.BluetoothServiceInfoBleak, max_age: float
    ) -> None:
        if self.unresponsive and service_info.time >= self._last_drop:
            self._set_unresponsive(False)
        if self._stopping or self.connected or self._connecting or self._lock.locked():
            return
        now = time.monotonic()
        age = bluetooth.MONOTONIC_TIME() - service_info.time
        reason = None
        if self._await_sleep and self._check_wakes_it:
            # a card is checking this token: the owner is pressing it to wake it
            _LOGGER.debug("%s: a check is open, reconnecting", self.name)
            self._await_sleep = False
            self._no_connect_until = 0.0
            self._notify()
        if self._await_sleep:
            # The token keeps advertising for a few seconds after we drop the link;
            # reconnecting then just resets its sleep timer. Only once its
            # advertisements have stopped for a stretch (it actually slept) do we arm
            # for the next genuine wake-up. A fresh advert keeps pushing that out.
            # The gap is judged before this advert refreshes the mark: with the
            # per-advertisement callback this call only ever sees fresh adverts,
            # and the first one after the gap *is* the wake-up to connect on.
            slept = self._slept_now()
            if age < max_age:
                self._awake_seen = now
                if not slept:
                    self._arm_doze_check()
            if slept:
                self._await_sleep = False
                self._notify()
            else:
                reason = "waiting for the token to sleep after an idle disconnect"
        if reason is None:
            if age > max_age:
                reason = f"advert too old ({age:.1f}s > {max_age:.0f}s)"
            elif service_info.time < self._last_drop:
                # advertisement from before the token fell asleep: it is gone now
                reason = "advert older than the last link drop"
            elif now < self._no_connect_until:
                reason = "idle cooldown"
            elif now - self._last_attempt < _RECONNECT_BACKOFF_S:
                reason = "reconnect backoff"
            elif now < self._proxy_grace_until and self._local_source(service_info.source):
                reason = "Home Assistant just started: waiting for a proxy to hear it"
        if reason:
            if reason.split(" (")[0] != self._last_skip:
                self._last_skip = reason.split(" (")[0]
                _LOGGER.debug(
                    "%s: not connecting: %s (source %s)", self.name, reason, service_info.source
                )
            return
        self._last_skip = None
        self._last_attempt = now
        self.stats.last_source = service_info.source
        # taken here, not inside the task: the lock is only acquired once the task
        # runs, and a second advertisement in between would queue a second attempt
        self._connecting = True
        self._connect_task = self._create_task(
            self._async_connect(service_info.device, service_info.time), "connect"
        )

    def _ble_device(self, fallback: BLEDevice) -> BLEDevice:
        return (
            bluetooth.async_ble_device_from_address(self.hass, self.address, connectable=True)
            or fallback
        )

    async def _async_connect(self, ble_device: BLEDevice, seen: float | None = None) -> None:
        try:
            await self._async_connect_locked(ble_device, seen)
        finally:
            self._connecting = False

    async def _async_connect_locked(self, ble_device: BLEDevice, seen: float | None) -> None:
        async with self._lock:
            if self.connected or self._stopping:
                return
            t0 = time.monotonic()
            adv_age = bluetooth.MONOTONIC_TIME() - seen if seen else -1.0
            try:
                # bleak_retry_connector may retry for a minute (20 s per attempt,
                # 4 s backoff on "no slot"). The token is awake for seconds only,
                # and the lock would swallow every wake-up meanwhile.
                async with asyncio.timeout(_CONNECT_TIMEOUT_S):
                    client = await establish_connection(
                        BleakClientWithServiceCache,
                        ble_device,
                        self.name,
                        disconnected_callback=self._on_disconnect,
                        max_attempts=2,
                        ble_device_callback=lambda: self._ble_device(ble_device),
                    )
            except (BleakNotFoundError, BleakOutOfConnectionSlotsError) as err:
                self._connect_failed("cannot connect", err)
                return
            except (BleakError, TimeoutError) as err:
                self._connect_failed("connect failed", err)
                return

            if self._stopping:  # unloaded while connecting: do not leave a live link
                await client.disconnect()
                return
            t_link = time.monotonic()
            old = self._client
            if old is not None and old is not client:
                # should not happen; never abandon a client that may still be linked
                self._create_task(old.disconnect(), "stale")
            self._client = client
            self._expected_disconnect = False
            try:
                d_notify, d_write = await self._async_session_setup(client)
            except (BleakError, TimeoutError) as err:
                _LOGGER.debug("%s: session setup failed: %s", self.name, err)
                self._expected_disconnect = True
                await client.disconnect()
                return
            except asyncio.CancelledError:
                # unloaded in the middle of the setup: do not leave a live link
                self._expected_disconnect = True
                self._client = None
                await client.disconnect()
                raise

            if self._stopping:
                self._expected_disconnect = True
                await client.disconnect()
                return
            # habluetooth picks the path itself at connect time, among every scanner
            # that heard the token: the advert's source is a guess until now.
            # `_connected_scanner` is habluetooth's own record of that path.
            source = getattr(getattr(client, "_connected_scanner", None), "source", None)
            if isinstance(source, str):
                self.stats.last_source = source
            self.connected = True
            if self._check_sleeping and self.checking:
                # it slept and woke: the sleep step is over, and so is the long
                # hold; a card that is gone must not keep the token from automations
                self._hold_check(_CHECK_TTL_S, shorten=True)
            self._check_sleeping = False
            self._last_activity = self._session_t0 = time.monotonic()
            self.stats.connects += 1
            self.stats.last_link_s = round(t_link - t0, 2)
            self._fail_streak = 0
            if self._unreachable_logged:
                self._unreachable_logged = False
                _LOGGER.info("%s: connected again (via %s)", self.name, self.stats.last_source)
            self._cancel_timer("_unsub_watchdog")
            self._unsub_watchdog = async_call_later(
                self.hass, _STREAM_WATCHDOG_S, self._stream_watchdog
            )
            self._schedule_idle_check()
            self._schedule_battery_check()
            _LOGGER.debug(
                "%s: connected via %s, streaming at %s Hz (advert age %.1fs, link %.1fs, setup %.1fs: notify %.1fs, write %.1fs)",
                self.name,
                self.link_source_name or "an unnamed scanner",
                self.options.rate,
                adv_age,
                t_link - t0,
                time.monotonic() - t_link,
                d_notify,
                d_write,
            )
            # The token drops the link on its own on a weak signal; reconnecting
            # right away is a resume, not a new wake-up. Only report "wake" if it was
            # gone long enough to have actually slept (or this is the first link).
            # Measured from the start of this attempt: a slow link must not turn a
            # resume into a wake.
            resumed = self._last_drop and t0 - self._last_drop < _WAKE_GAP_S
            slept_until, self._slept_until = self._slept_until, None
            if not resumed:
                self._emit("wake")
                if (
                    self.options.wake_as_press
                    and slept_until is not None
                    and bluetooth.MONOTONIC_TIME() - slept_until <= _WAKE_PRESS_MAX_S
                ):
                    # the press that woke the token is over before the link is up;
                    # reported on the first frame, unless the button is still held
                    # (then the stream reports the press itself)
                    self._wake_press_pending = True
            self._notify()
            self._create_task(self._async_read_info(client), "info")

    def _connect_failed(self, what: str, err: BaseException) -> None:
        self.stats.connect_failures += 1
        self._fail_streak += 1
        _LOGGER.debug("%s: %s: %s", self.name, what, err)
        if self._fail_streak == _UNREACHABLE_AFTER and not self._unreachable_logged:
            self._unreachable_logged = True
            _LOGGER.warning(
                "%s: %d connect attempts in a row failed (last: %s); it is seen but "
                "cannot be linked: the receiver is too far or has no free connection slot",
                self.name,
                self._fail_streak,
                err,
            )

    async def _async_read_info(self, client: BleakClient) -> None:
        """Read the slow, non-essential characteristics once the stream runs.

        The token goes back to sleep a few seconds after waking up, so nothing
        that is not needed to start the IMU stream may delay it.
        """
        try:
            if self.firmware is None or self.hardware is None:
                # each read is retried on later links until it succeeds once
                if self.firmware is None:
                    self.firmware = await self._read_str(client, FIRMWARE_REV_UUID)
                if self.hardware is None:
                    self.hardware = await self._read_str(client, HARDWARE_REV_UUID)
                self._update_device_registry()
            if self.battery is None:
                # taken under load right after the connect, so a low number; the
                # first stream pause replaces it. Better than nothing until then.
                await self._read_battery(client)
            # the measured value arrives by notification after a stream pause
            try:
                await client.start_notify(
                    BATTERY_LEVEL_UUID,
                    lambda _char, data: self._on_battery_notify(client, data),
                )
            except BleakError as err:
                _LOGGER.debug("%s: battery notify unavailable: %s", self.name, err)
        except (BleakError, TimeoutError) as err:
            _LOGGER.debug("%s: info read failed: %s", self.name, err)
        if self._client is client:
            self._notify()

    @callback
    def _on_battery_notify(self, client: BleakClient, data: bytearray) -> None:
        if client is not self._client or not data:
            return
        level = max(0, min(100, int(data[0])))
        _LOGGER.debug(
            "%s: battery notify %d%% (link age %.1fs, stream %s Hz, %s)",
            self.name,
            level,
            time.monotonic() - self._session_t0,
            self.stream_rate,
            "at rest" if self._battery_pause else "under load, ignored",
        )
        if not self._battery_pause:
            # the token also measures while streaming and reports the change;
            # that value is taken under load (27 % against 82 % at rest on the
            # same cell) and would make the sensor flap
            return
        # inside a pause the token has sent a low series (21-27 %) interleaved with
        # the real one (82-94 %) and the cell recovers upward: the pause keeps the
        # highest value and publishes it once at its end
        if self._pause_level is None or level > self._pause_level:
            self._pause_level = level
        self._battery_event.set()

    async def _async_session_setup(self, client: BleakClient) -> tuple[float, float]:
        if self._capture:
            self._capture.start(
                {
                    "name": self.name,
                    "rate": self.options.rate,
                    "platform": "homeassistant",
                    "firmware": self.firmware,
                    "battery": self.battery,
                }
            )
        self._parser.reset()
        self._detector.reset()
        # the last session may have ended at the idle rate; this one starts at full
        self._detector.set_rate(self.options.rate)
        self._last_motion_t = 0.0
        t = time.monotonic()
        self._stale_notifs = self._dup_notifs = 0
        self._last_chunk = None
        self._clk_t = None
        self._odr_anchor = None
        self._streaming = False
        self.stream_rate = self.options.rate
        self.link_quality.start(self.stream_rate * self._odr_scale)
        await client.start_notify(
            NUS_TX_UUID, lambda char, data: self._on_notify_from(client, char, data)
        )
        t_notify = time.monotonic()
        await client.write_gatt_char(NUS_RX_UUID, start_command(self.options.rate), response=True)
        return t_notify - t, time.monotonic() - t_notify

    @staticmethod
    async def _read_str(client: BleakClient, uuid: str) -> str | None:
        try:
            raw = await client.read_gatt_char(uuid)
        except BleakError:
            return None
        return bytes(raw).decode("utf-8", "replace").strip("\x00 ") or None

    async def _read_battery(self, client: BleakClient) -> None:
        try:
            raw = await client.read_gatt_char(BATTERY_LEVEL_UUID)
        except BleakError as err:
            _LOGGER.debug("%s: battery read failed: %s", self.name, err)
            return
        if raw:
            self.battery = max(0, min(100, int(raw[0])))
            _LOGGER.debug(
                "%s: battery read %d%% (link age %.1fs, stream %s Hz)",
                self.name,
                self.battery,
                time.monotonic() - self._session_t0,
                self.stream_rate,
            )

    @callback
    def _update_device_registry(self) -> None:
        if self.device_id is None:
            return
        dev_reg = dr.async_get(self.hass)
        # a failed read must not wipe a value stored by an earlier session
        dev_reg.async_update_device(
            self.device_id,
            sw_version=self.firmware if self.firmware is not None else Undefined,
            hw_version=self.hardware if self.hardware is not None else Undefined,
        )

    async def async_disconnect(self) -> None:
        client = self._client
        if client is None:
            return
        self._expected_disconnect = True
        if self.connected:
            # end the stream the way the app does; a token that is told to stop may
            # go to sleep sooner than one whose link just vanished
            try:
                async with asyncio.timeout(_STOP_TIMEOUT_S):
                    await client.write_gatt_char(NUS_RX_UUID, stop_command(), response=True)
            except (BleakError, TimeoutError) as err:
                _LOGGER.debug("%s: stop command failed: %s", self.name, err)
        try:
            await client.disconnect()
        except (BleakError, TimeoutError) as err:  # BlueZ gives up after 10 s
            _LOGGER.debug("%s: disconnect error: %r", self.name, err)
        finally:
            # an unload must not leave timers of a dead session behind
            self._handle_disconnected()

    def _on_disconnect(self, client: BleakClient | None) -> None:
        # bleak may call this from another thread on some backends
        self.hass.loop.call_soon_threadsafe(self._handle_disconnected, client)

    @callback
    def _handle_disconnected(self, client: BleakClient | None = None) -> None:
        if client is not None and client is not self._client:
            if self._client is not None:
                # a late drop report from an earlier client must not tear down the
                # current session (the next poll would then open a second link)
                _LOGGER.debug("%s: ignoring drop of an old client", self.name)
            # else: bleak echoing a disconnect we already handled ourselves
            return
        if self._client is None and not self.connected:
            return
        if not self._expected_disconnect:
            self.stats.drops += 1
            _LOGGER.debug("%s: link dropped (token asleep?)", self.name)
        if self.connected:
            self.stats.last_session_s = round(time.monotonic() - self._session_t0, 1)
        self._settle_link_quality()
        if self._stale_notifs or self._dup_notifs:
            _LOGGER.debug(
                "%s: dropped %d notifications from other clients, %d repeats",
                self.name,
                self._stale_notifs,
                self._dup_notifs,
            )
        self._client = None
        self._last_drop = bluetooth.MONOTONIC_TIME()
        # no adverts while linked: the silence before the next one counts from here
        self._last_heard = max(self._last_heard, self._last_drop)
        self._wake_press_pending = False
        self._battery_event.set()  # do not keep a stream pause waiting on a dead link
        was_connected = self.connected
        self.connected = False
        # the next link takes tilt from the accelerometer again; the heading is
        # carried over (a dozing token lies where it was), so a calibration lasts
        self._orientation.reset(keep_heading=True)
        self.led_on = None  # what the LED does while the token dozes and sleeps is not known
        self._last_sample = None
        for attr in ("_unsub_idle", "_unsub_battery", "_unsub_watchdog"):
            self._cancel_timer(attr)
        for ev in self._detector.flush():
            self._emit(ev.type, ev.data)
        if self._capture:
            self._capture.write({"disconnected": True, "expected": self._expected_disconnect})
            self._capture.stop()
        self.button = False
        self._cancel_timer("_unsub_silence")
        if was_connected and not self._expected_disconnect and not self._stopping:
            self._unsub_silence = async_call_later(
                self.hass, _SILENT_AFTER_DROP_S, self._check_silent_after_drop
            )
        if was_connected:
            self._notify()

    @callback
    def _check_silent_after_drop(self, _now: Any) -> None:
        """The link dropped on its own: has the token been heard since?"""
        self._cancel_timer("_unsub_silence")
        if self._stopping or self.connected or self._connecting:
            return
        info = bluetooth.async_last_service_info(self.hass, self.address, connectable=True)
        if info is not None and info.time >= self._last_drop:
            return
        self._set_unresponsive(True)

    @callback
    def _set_unresponsive(self, unresponsive: bool) -> None:
        if unresponsive == self.unresponsive:
            return
        self.unresponsive = unresponsive
        self._notify()  # readiness and the card's chip
        issue_id = f"{ISSUE_NOT_RESPONDING}_{self.entry.entry_id}"
        if not unresponsive:
            _LOGGER.info("%s: heard again", self.name)
            ir.async_delete_issue(self.hass, DOMAIN, issue_id)
            return
        level = self.battery_rest if self.battery_rest is not None else self.battery
        _LOGGER.warning(
            "%s: the link dropped and the token has been silent for %.0f s (battery %s). "
            "If a press next to the receiver does not bring it back, it has locked up: "
            "take the cell out for a few seconds",
            self.name,
            _SILENT_AFTER_DROP_S,
            f"{level} %" if level is not None else "unknown",
        )
        ir.async_create_issue(
            self.hass,
            DOMAIN,
            issue_id,
            is_fixable=False,
            severity=ir.IssueSeverity.WARNING,
            translation_key=ISSUE_NOT_RESPONDING,
            translation_placeholders={
                "name": self.name,
                "level": f"{level} %" if level is not None else "?",
            },
        )

    @callback
    def _settle_link_quality(self) -> None:
        """The session ended: keep its frame share; tell the owner when several
        in a row lost much of the stream, and take it back after a clean one."""
        pct = self.link_quality.end_session()
        if pct is None:
            return
        _LOGGER.debug("%s: %.1f %% of the frames arrived this session", self.name, pct)
        issue_id = f"{ISSUE_LINK_LOSSY}_{self.entry.entry_id}"
        if not self.link_quality.lossy:
            ir.async_delete_issue(self.hass, DOMAIN, issue_id)
            return
        ir.async_create_issue(
            self.hass,
            DOMAIN,
            issue_id,
            is_fixable=False,
            severity=ir.IssueSeverity.WARNING,
            translation_key=ISSUE_LINK_LOSSY,
            translation_placeholders={
                "name": self.name,
                "pct": f"{pct:.0f}",
                "sessions": str(self.link_quality.lossy_in_a_row),
                "via": self.link_source_name or "?",
                "rate": str(self.options.rate),
            },
        )

    # ------------------------------------------------------------ streaming
    @callback
    def _on_notify_from(self, client: BleakClient, char: Any, data: bytearray) -> None:
        if client is not self._client:
            self._stale_notifs += 1
            return
        now = time.monotonic()
        chunk = bytes(data)
        if chunk == self._last_chunk and now - self._last_chunk_t < _DUP_WINDOW_S:
            self._dup_notifs += 1
            return
        self._last_chunk, self._last_chunk_t = chunk, now
        self._on_notify(char, data)

    def _sample_clock(self, now: float) -> float:
        """The time of the next frame on the token's clock (see CLOCK_RESYNC_S)."""
        rate = self.stream_rate or self.options.rate
        anchor = self._odr_anchor
        if anchor is None or anchor[2] != rate:
            self._odr_anchor = (now, 0, rate)
        else:
            t0, n, _ = anchor
            n += 1
            if now - t0 >= ODR_WINDOW_S:
                est = n / ((now - t0) * rate)
                # a lossy window reads low: only plausible ones count
                if ODR_SCALE_RANGE[0] <= est <= ODR_SCALE_RANGE[1]:
                    self._odr_scale += 0.5 * (est - self._odr_scale)
                self._odr_anchor = (now, 0, rate)
            else:
                self._odr_anchor = (t0, n, rate)
        clk = self._clk_t
        if clk is None or now - clk > CLOCK_RESYNC_S:
            clk = now
        else:
            clk = min(clk + 1.0 / (rate * self._odr_scale), now)
        self._clk_t = clk
        return clk

    @callback
    def _on_notify(self, _char: Any, data: bytearray) -> None:
        if self._capture:
            self._capture.write({"hex": bytes(data).hex()})
        changed = False
        active = False
        self.stats.notifications += 1
        frames = list(self._parser.push(data))
        now = time.monotonic()
        dt = self._detector.frame_period
        for i, frame in enumerate(frames):
            self.stats.frames += 1
            self.link_quality.frame(now)
            if not self._streaming:
                self._streaming = True
                self._cancel_timer("_unsub_watchdog")
            sample = Sample.from_frame(frame)
            if self._wake_press_pending:
                self._wake_press_pending = False
                if not sample.button:
                    self._emit(EVENT_SINGLE_PRESS, {"source": "wake"})
                    active = True
            # frames of one notification arrived together: spread them one
            # sample period apart, ending at the arrival time
            t_frame = now - (len(frames) - 1 - i) * dt
            self._orientation.update(sample, self._sample_clock(now), self._detector.gyro_bias)
            self._last_sample = sample
            for ev in self._detector.update(sample, t_frame):
                active = True
                if ev.type == "shake" and self._detector.shake_window is not None:
                    self.shake_log.append(
                        {
                            "at": dt_util.utcnow().isoformat(timespec="seconds"),
                            "rate": self.stream_rate,
                            # s before the shake, ms since the previous arrival, |a| g,
                            # |gyro| °/s, button
                            "frames": self._detector.shake_window,
                        }
                    )
                self._emit(ev.type, ev.data)
            if sample.button != self.button:
                self.button = sample.button
                active = changed = True
        self.stats.parser_dropped_bytes = self._parser.dropped
        if self._detector.last_motion_t != self._last_motion_t:
            self._last_motion_t = self._detector.last_motion_t
            active = True

        now = time.monotonic()
        if active:
            self._last_activity = now
            if self.stream_rate != self.options.rate and not self._rate_write_pending:
                # the token is being used again: back to the configured rate (a
                # write in flight re-checks activity itself when it completes)
                self._create_task(self._async_set_rate(self.options.rate), "fullrate")
        if now - self._last_tilt_pub >= TILT_PUBLISH_INTERVAL:
            pr = self._detector.pitch_roll
            if pr is not None:
                pitch, roll = round(pr[0], 1), round(pr[1], 1)
                if (pitch, roll) != (self.pitch, self.roll):
                    self.pitch, self.roll = pitch, roll
                    changed = True
            face = self._detector.face
            if face != self.face:
                self.face = face
                changed = True
            self._last_tilt_pub = now
        if changed:
            self._notify()
        if self._motion_listeners and now - self._last_live_pub >= LIVE_INTERVAL_S:
            self._last_live_pub = now
            snap = self.motion_snapshot()
            if snap is not None:
                for cb in list(self._motion_listeners):
                    cb(snap)

    # ------------------------------------------------------------ timers
    @callback
    def _cancel_timer(self, attr: str) -> None:
        """Cancel one of the call_later timers, if armed.

        The timer callbacks call this on themselves first: cancelling the handle
        that is already running is a no-op, and a callback invoked by hand (the
        tests do) must not leave its own timer behind.
        """
        unsub = getattr(self, attr)
        if unsub is not None:
            unsub()
            setattr(self, attr, None)

    @callback
    def _stream_watchdog(self, _now: Any) -> None:
        self._cancel_timer("_unsub_watchdog")
        if not self.connected or self._streaming:
            return
        self.stats.stream_refusals += 1
        # not debug: this is the one failure the user cannot see from the entities
        _LOGGER.info(
            "%s: no frames %.0fs after start: the token refused to stream, backing off %.0fs",
            self.name,
            _STREAM_WATCHDOG_S,
            _NO_STREAM_COOLDOWN_S,
        )
        self._no_connect_until = time.monotonic() + _NO_STREAM_COOLDOWN_S
        self._create_task(self.async_disconnect(), "nostream")

    @callback
    def _schedule_idle_check(self) -> None:
        self._cancel_timer("_unsub_idle")
        if self.options.idle_timeout <= 0 and self.sleep_timeout <= 0:
            return
        self._unsub_idle = async_call_later(self.hass, _IDLE_CHECK_S, self._idle_check)

    @callback
    def _sleep_now(self) -> None:
        """Drop the link and let the token doze off and sleep before reconnecting."""
        self._await_sleep = True
        self._awake_seen = self._doze_started = time.monotonic()
        self._arm_doze_check()
        self._no_connect_until = time.monotonic() + _IDLE_COOLDOWN_S
        self._create_task(self.async_disconnect(), "idle")

    @callback
    def _idle_check(self, _now: Any) -> None:
        self._cancel_timer("_unsub_idle")
        if not self.connected:
            return
        idle = 0.0 if self.button or self.checking else time.monotonic() - self._last_activity
        sleep_timeout, idle_timeout = self.sleep_timeout, self.options.idle_timeout
        if 0 < sleep_timeout <= idle:
            _LOGGER.debug("%s: idle for %ss, disconnecting", self.name, sleep_timeout)
            self._sleep_now()
            return
        if (
            0 < idle_timeout <= idle
            and self.stream_rate != IDLE_RATE
            and not self._rate_write_pending
        ):
            # keep the link (a fresh one is slow for 10-20 s and the token would
            # advertise for minutes), just stop asking for a fast stream. The
            # token is idle anyway, so this is the moment for a battery refresh.
            self._create_task(
                self._async_set_rate(IDLE_RATE, refresh=self._battery_refresh_due()), "lowrate"
            )
        self._schedule_idle_check()

    def _battery_refresh_due(self) -> bool:
        return time.monotonic() - self._battery_refreshed >= BATTERY_REFRESH_INTERVAL

    @property
    def battery_saver(self) -> bool:
        """A "never" sleep timeout is overridden because the cell is running low."""
        return (
            self.options.sleep_timeout <= 0
            and self.battery_rest is not None
            and self.battery_rest <= BATTERY_SAVER_LEVEL
        )

    @property
    def sleep_timeout(self) -> int:
        """The sleep timeout in force: the option, unless the battery saver is on."""
        return DEFAULT_SLEEP_TIMEOUT if self.battery_saver else self.options.sleep_timeout

    @callback
    def _on_rest_level(self, level: int) -> None:
        saver_before = self.battery_saver
        self.battery_rest = level
        if self.battery_saver and not saver_before:
            _LOGGER.info(
                "%s: battery %d%% at rest: dropping the link after %ss idle although the "
                "sleep timeout is 0, so the token can sleep (a weak cell locks it up)",
                self.name,
                level,
                DEFAULT_SLEEP_TIMEOUT,
            )
            if self.connected:
                self._schedule_idle_check()  # may not be running with both timeouts at 0
        issue_id = f"{ISSUE_BATTERY_LOW}_{self.entry.entry_id}"
        if level <= BATTERY_LOW_LEVEL:
            ir.async_create_issue(
                self.hass,
                DOMAIN,
                issue_id,
                is_fixable=False,
                severity=ir.IssueSeverity.WARNING,
                translation_key=ISSUE_BATTERY_LOW,
                translation_placeholders={"name": self.name, "level": str(level)},
            )
        elif level >= BATTERY_LOW_LEVEL + BATTERY_LOW_CLEAR_MARGIN:
            ir.async_delete_issue(self.hass, DOMAIN, issue_id)

    async def _async_pause_for_battery(self, client: BleakClient) -> None:
        """Stop the stream until the token reports a fresh battery level.

        Presses and motion during the pause are not seen, which is why this only
        runs while the token has been idle for a while and rarely.
        """
        self._battery_event.clear()
        self._pause_level = None
        self._battery_pause = True
        self.link_quality.stop()
        try:
            async with asyncio.timeout(_STOP_TIMEOUT_S):
                await client.write_gatt_char(NUS_RX_UUID, stop_command(), response=True)
            t = time.monotonic()
            deadline = t + _BATTERY_REFRESH_WAIT_S
            values = 0
            while self._client is client:
                remaining = deadline - time.monotonic()
                if values:
                    remaining = min(remaining, _BATTERY_SETTLE_S)
                if remaining <= 0:
                    break
                try:
                    async with asyncio.timeout(remaining):
                        await self._battery_event.wait()
                except TimeoutError:
                    break
                self._battery_event.clear()
                values += 1
            if values and self._pause_level is not None:
                if self._pause_level != self.battery:
                    self.battery = self._pause_level
                    self._notify()
                self._on_rest_level(self.battery)
                _LOGGER.debug(
                    "%s: battery %s%% after a %.1fs stream pause (%d value%s)",
                    self.name,
                    self.battery,
                    time.monotonic() - t,
                    values,
                    "" if values == 1 else "s",
                )
            else:
                _LOGGER.debug(
                    "%s: no battery update within %.0fs of the stream pause",
                    self.name,
                    _BATTERY_REFRESH_WAIT_S,
                )
        finally:
            self._battery_pause = False
        self._battery_refreshed = time.monotonic()

    async def _async_set_rate(self, rate: int, *, refresh: bool = False) -> None:
        """Re-send START at another rate over the live link (no reconnect needed).

        Activity that arrives while the write is in flight cannot queue a second
        write (``_rate_write_pending`` gates the callers), so after a switch to
        the idle rate we re-check: if the token was used meanwhile, go straight
        back to the configured rate instead of waiting for the next frame.

        With ``refresh`` the stream is first stopped for a battery measurement.
        """
        if self._rate_write_pending:
            return
        self._rate_write_pending = True
        try:
            while True:
                client = self._client
                if client is None or not self.connected:
                    return
                activity_before = self._last_activity
                paused = False
                try:
                    if refresh:
                        refresh = False
                        paused = True
                        await self._async_pause_for_battery(client)
                        if self._client is not client:
                            return
                    async with asyncio.timeout(_STOP_TIMEOUT_S):
                        await client.write_gatt_char(
                            NUS_RX_UUID, start_command(rate), response=True
                        )
                except (BleakError, TimeoutError) as err:
                    _LOGGER.debug("%s: rate change to %s Hz failed: %s", self.name, rate, err)
                    if paused and self._client is client:
                        # the stream stays stopped after the battery pause: no
                        # frame, so no press, would ever come over this link.
                        # Let the token sleep; a press wakes it on a fresh one.
                        _LOGGER.info(
                            "%s: stream did not restart after the battery check, dropping the link",
                            self.name,
                        )
                        self._sleep_now()
                    return
                if self._client is not client:
                    return  # the link went away meanwhile
                self.stream_rate = rate
                self.link_quality.start(rate * self._odr_scale)
                self.stats.rate_switches += 1
                self._detector.set_rate(rate)
                if self._capture:
                    self._capture.write({"rate": rate})
                _LOGGER.debug(
                    "%s: stream now %s Hz (%s)",
                    self.name,
                    rate,
                    "idle" if rate != self.options.rate else "active",
                )
                if rate == self.options.rate or self._last_activity == activity_before:
                    return
                rate = self.options.rate  # used during the write: back to full rate
        finally:
            self._rate_write_pending = False

    @callback
    def _schedule_battery_check(self) -> None:
        self._cancel_timer("_unsub_battery")
        self._unsub_battery = async_call_later(self.hass, _BATTERY_CHECK_S, self._battery_check)

    @callback
    def _battery_check(self, _now: Any) -> None:
        """On a long link, refresh the battery at the next idle moment once due.

        The idle-rate switch already refreshes when it happens; this covers links
        that stay idle for hours and setups with the idle timeout off.
        """
        self._cancel_timer("_unsub_battery")
        if not self.connected or self._client is None:
            return
        idle = time.monotonic() - self._last_activity
        if (
            self._battery_refresh_due()
            and not self.button
            and not self.checking
            and idle >= _BATTERY_IDLE_FOR_REFRESH_S
            and not self._rate_write_pending
        ):
            self._create_task(self._async_set_rate(self.stream_rate, refresh=True), "battery")
        self._schedule_battery_check()

    # ------------------------------------------------------------ commands
    async def async_set_led(self, on: bool) -> None:
        await self._write_led(on)
        self.led_on = on
        self._last_activity = time.monotonic()
        self._notify()

    async def async_identify(self) -> None:
        """Blink the LED so a person can tell which cap this is.

        The LED ends as Home Assistant last set it (off when that is not known),
        and the LED switch does not flicker meanwhile. A press during a blink
        is ignored.
        """
        if self._identify_lock.locked():
            return
        async with self._identify_lock:
            lit = self.led_on is True
            for blink in range(_IDENTIFY_BLINKS):
                if blink:
                    await asyncio.sleep(_IDENTIFY_OFF_S)
                await self._write_led(not lit)
                await asyncio.sleep(_IDENTIFY_ON_S)
                await self._write_led(lit)
        self._last_activity = time.monotonic()
        if self.led_on is None:
            self.led_on = False  # known now: the last write turned it off
            self._notify()

    async def _write_led(self, on: bool) -> None:
        client = self._client
        if not self.connected or client is None:
            # a sleeping token is a device state, not bad input from the caller
            raise HomeAssistantError(
                translation_domain=DOMAIN,
                translation_key="asleep",
                translation_placeholders={"name": self.name},
            )
        for attempt in range(1, _LED_WRITE_RETRIES + 1):
            try:
                async with asyncio.timeout(_LED_WRITE_TIMEOUT_S):
                    await client.write_gatt_char(CTRL_UUID, led_command(on), response=True)
                break
            except (BleakError, TimeoutError) as err:
                # only a live link is worth another try; a timeout or a lost link
                # is reported right away
                if (
                    isinstance(err, TimeoutError)
                    or attempt == _LED_WRITE_RETRIES
                    or self._client is not client
                ):
                    raise HomeAssistantError(
                        translation_domain=DOMAIN,
                        translation_key="led_write_failed",
                        translation_placeholders={"error": str(err)},
                    ) from err
                self.stats.led_write_retries += 1
                _LOGGER.debug("%s: LED write %d failed (%s), retrying", self.name, attempt, err)
                await asyncio.sleep(_LED_WRITE_RETRY_DELAY_S)
