"""Knob in the hand: the token pinched by its faces and spun about its own axis."""

import math

import pytest

from custom_components.triki.gestures import (
    HAND_DEADBAND_DPS,
    KNOB_EVENTS,
    KNOB_HOLD_S,
    GestureDetector,
)
from custom_components.triki.protocol import Sample

from .helpers import frame

RATE = 52
DT = 1.0 / RATE


def secs(x):
    return round(x * RATE)


class Hand:
    """Feeds a detector the frames of a token whose own axis lies level (edge-on),
    spun about that axis: gravity goes round in the sensor's x-y plane."""

    def __init__(self, off_level=0.0, **kw):
        kw.setdefault("hand_knob", True)
        self.level = math.cos(math.radians(off_level))  # the axis this far off level
        self.az = math.sin(math.radians(off_level))
        self.d = GestureDetector(RATE, knob_step_deg=30, startup_discard=0, **kw)
        self.angle = 0.0
        self.hold(0.6)  # edge-on and still long enough to count as lifted

    def _feed(self, n, gz=0.0, **kw):
        out = []
        for _ in range(n):
            self.angle += gz * DT
            r = math.radians(self.angle)
            kw.setdefault("button", False)
            out.extend(
                self.d.update(
                    Sample.from_frame(
                        frame(
                            gz=gz,
                            ax=self.level * math.cos(r),
                            ay=-self.level * math.sin(r),
                            az=self.az,
                            **kw,
                        )
                    )
                )
            )
        return out

    def hold(self, s):
        return self._feed(secs(s))

    def spin(self, deg, dps=300.0, **kw):
        """Turn by ``deg`` about the token's axis, then hold still until the steps are out."""
        n = round(abs(deg) / dps * RATE)
        return self._feed(n, gz=math.copysign(dps, deg), **kw) + self.hold(KNOB_HOLD_S + 0.2)


def turns(events):
    return [(e.type, e.data.get("source")) for e in events if e.type in KNOB_EVENTS]


def degrees(events, kind):
    return sum(e.data["degrees"] for e in events if e.type == kind)


def test_a_spin_in_the_hand_makes_knob_steps_marked_as_hand():
    ev = Hand().spin(95)
    assert set(turns(ev)) == {("rotate_ccw", "hand")}
    assert degrees(ev, "rotate_ccw") == 90
    assert all(e.data["speed"] > 200 for e in ev if e.type in KNOB_EVENTS)


def test_the_other_way_is_the_other_event():
    ev = Hand().spin(-95)
    assert set(turns(ev)) == {("rotate_cw", "hand")}
    assert degrees(ev, "rotate_cw") == 90


def test_invert_rotation_swaps_it_as_for_the_table_knob():
    ev = Hand(invert_rotation=True).spin(95)
    assert set(turns(ev)) == {("rotate_cw", "hand")}


@pytest.mark.parametrize("off_level", [-30, -20, 20, 30])
@pytest.mark.parametrize("dps", [300, 500, 900])
def test_a_brisk_spin_with_the_axis_off_level_keeps_its_steps(off_level, dps):
    """No hand holds the cap exactly on edge. Its up direction then goes round in
    the sensor's x-y plane faster than the gravity estimate follows; the estimate
    leaned onto the cap's axis, the cap read as lying flat and the steps stopped."""
    ev = Hand(off_level=off_level).spin(1085, dps)
    assert set(turns(ev)) == {("rotate_ccw", "hand")}
    assert degrees(ev, "rotate_ccw") >= 1050


def test_the_last_step_survives_the_tremble_after_the_spin():
    h = Hand()
    ev = h._feed(round(125 / 500 * RATE), gz=500.0)  # stops dead just after a step
    for i in range(secs(KNOB_HOLD_S + 0.2)):  # then the hand trembles
        ev += h._feed(1, gx=40.0 * (-1) ** i)
    assert degrees(ev, "rotate_ccw") == 120


def test_handling_right_after_a_turn_still_drops_its_held_steps():
    h = Hand()
    ev = h._feed(round(125 / 500 * RATE), gz=500.0)
    ev += h._feed(secs(0.4), gx=400.0) + h.hold(0.6)
    assert degrees(ev, "rotate_ccw") < 120


def test_off_by_default():
    assert turns(Hand(hand_knob=False).spin(95)) == []


def test_it_does_not_need_the_table_knob_option():
    ev = Hand(knob=False).spin(95)
    assert set(turns(ev)) == {("rotate_ccw", "hand")}


def test_lying_flat_it_stays_the_table_knob_and_steps_come_once():
    d = GestureDetector(RATE, knob_step_deg=30, startup_discard=0, hand_knob=True)
    flat = Sample.from_frame(frame(az=1.0))
    spin = Sample.from_frame(frame(gz=300.0, az=1.0))
    ev = []
    for s, n in ((flat, secs(0.6)), (spin, round(95 / 300 * RATE)), (flat, secs(0.6))):
        for _ in range(n):
            ev.extend(d.update(s))
    assert set(turns(ev)) == {("rotate_ccw", None)}
    assert degrees(ev, "rotate_ccw") == 90


def test_turning_about_another_axis_is_not_a_spin():
    h = Hand()
    ev = h._feed(secs(0.4), gx=300.0) + h.hold(0.6)
    assert turns(ev) == []


def test_handling_that_turns_about_several_axes_is_not_a_spin():
    h = Hand()
    ev = h._feed(secs(0.4), gz=250.0, gx=250.0) + h.hold(0.6)
    assert turns(ev) == []


def test_a_press_twists_the_token_and_makes_no_steps():
    h = Hand()
    ev = h._feed(secs(0.3), gz=300.0, button=True) + h._feed(secs(0.3), gz=300.0) + h.hold(0.6)
    assert turns(ev) == []


def test_a_trembling_hand_makes_no_steps():
    h = Hand()
    ev = []
    for _ in range(40):  # 0.1 s each way, below the deadband
        ev += h._feed(secs(0.1), gz=HAND_DEADBAND_DPS - 5)
        ev += h._feed(secs(0.1), gz=-(HAND_DEADBAND_DPS - 5))
    assert turns(ev + h.hold(0.6)) == []


def test_steps_still_held_go_out_on_a_disconnect():
    h = Hand()
    h._feed(round(65 / 300 * RATE), gz=300.0)  # two steps, not yet released
    assert set(turns(h.d.flush())) == {("rotate_ccw", "hand")}


def _hand_steps(name: str) -> int:
    import gzip
    import json
    import pathlib

    from custom_components.triki.protocol import FrameParser

    det = GestureDetector(52, knob=True, shake=True, tilt=True, hand_knob=True)
    parser = FrameParser()
    steps = 0
    with gzip.open(pathlib.Path(__file__).parent / "fixtures" / name, "rt") as fh:
        for line in fh:
            rec = json.loads(line)
            if "hex" not in rec:
                continue
            for raw in parser.push(bytes.fromhex(rec["hex"])):
                for ev in det.update(Sample.from_frame(raw), rec["t"]):
                    if ev.type in KNOB_EVENTS and ev.data.get("source") == "hand":
                        steps += ev.data["steps"]
    return steps


def test_recorded_handling_makes_no_hand_steps():
    """Pick-ups, leans, a pick-up onto the edge and slow turns on the table, as
    recorded on hardware: none of it is a spin in the hand."""
    for name in (
        "handling-2026-11-23.jsonl.gz",
        "check-handle-lean-2026-11-23.jsonl.gz",
        "pickup-edge-2026-11-24.jsonl.gz",
        "slow-turns-2026-11-18.jsonl.gz",
    ):
        assert _hand_steps(name) == 0, name
    # a session of taps, knocks, shakes, tosses and a fast spin on the table
    assert _hand_steps("session-2026-10-29.jsonl.gz") <= 1
