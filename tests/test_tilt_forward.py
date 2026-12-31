"""Tilt forward and back: the far edge down is tilt_forward, the near edge tilt_back."""

import math

from custom_components.triki.gestures import (
    KNOB_HOLD_S,
    LEAN_EVENTS,
    TILT_CONFIRM_S,
    TILT_REPEAT_S,
    GestureDetector,
)
from custom_components.triki.protocol import Sample

from .helpers import frame

RATE = 104


def secs(x):
    return round(x * RATE)


def feed(d, n, **kw):
    out = []
    s = Sample.from_frame(frame(**kw))
    for _ in range(n):
        out.extend(d.update(s))
    return out


def lean(forward=0.0, right=0.0, cap_up=True):
    """Accel of a token held with the stripe towards the owner, leaned ``forward``
    degrees (negative: back) and ``right`` degrees (negative: left)."""
    f, r = math.radians(forward), math.radians(right)
    z = math.cos(f) * math.cos(r)
    y = -math.sin(f)  # the sensor's y axis points away from the owner on either face
    x = math.sin(r) * math.cos(f)
    if cap_up:  # cap up: the sensor z axis points down
        return {"ax": x, "ay": y, "az": -z}
    return {"ax": -x, "ay": y, "az": z}


LEVEL = lean()
SETTLE = secs(KNOB_HOLD_S + 0.1)  # lean steps wait out the knob's hold too


def det(**kw):
    kw.setdefault("tilt_forward", True)
    d = GestureDetector(RATE, knob_step_deg=30, startup_discard=0, **kw)
    feed(d, secs(0.5), **LEVEL)  # held level: armed
    return d


def leans(events):
    return [e.type for e in events if e.type in LEAN_EVENTS]


def test_a_lean_forward_is_one_tilt_forward():
    d = det()
    ev = feed(d, secs(TILT_CONFIRM_S + 0.1), **lean(40)) + feed(d, SETTLE, **LEVEL)
    assert leans(ev) == ["tilt_forward"]
    step = next(e for e in ev if e.type in LEAN_EVENTS)
    assert step.data == {"repeat": False}


def test_a_lean_back_is_one_tilt_back():
    d = det()
    ev = feed(d, secs(TILT_CONFIRM_S + 0.1), **lean(-40)) + feed(d, SETTLE, **LEVEL)
    assert leans(ev) == ["tilt_back"]


def test_the_other_face_up_reads_the_same_way():
    d = GestureDetector(RATE, knob_step_deg=30, startup_discard=0, tilt_forward=True)
    feed(d, secs(0.5), **lean(cap_up=False))
    ev = feed(d, secs(TILT_CONFIRM_S + 0.1), **lean(40, cap_up=False))
    ev += feed(d, SETTLE, **lean(cap_up=False))
    assert leans(ev) == ["tilt_forward"]


def test_held_forward_it_repeats():
    d = det()
    ev = feed(d, secs(TILT_CONFIRM_S + 2 * TILT_REPEAT_S + 0.1), **lean(40))
    ev += feed(d, SETTLE, **LEVEL)
    assert leans(ev) == ["tilt_forward"] * 3
    assert [e.data["repeat"] for e in ev if e.type in LEAN_EVENTS] == [False, True, True]


def test_off_by_default():
    d = det(tilt_forward=False, tilt=True)
    ev = feed(d, secs(TILT_CONFIRM_S + 0.1), **lean(40)) + feed(d, SETTLE, **LEVEL)
    assert leans(ev) == []


def test_it_does_not_need_the_side_tilt_option():
    d = det(tilt=False)
    ev = feed(d, secs(TILT_CONFIRM_S + 0.1), **lean(0, 40)) + feed(d, SETTLE, **LEVEL)
    assert leans(ev) == []
    ev = feed(d, secs(TILT_CONFIRM_S + 0.1), **lean(40)) + feed(d, SETTLE, **LEVEL)
    assert leans(ev) == ["tilt_forward"]


def test_a_side_lean_is_not_a_lean_forward():
    d = det(tilt=True)
    ev = feed(d, secs(TILT_CONFIRM_S + 0.1), **lean(0, 40)) + feed(d, SETTLE, **LEVEL)
    assert leans(ev) == ["tilt_right"]
    ev = feed(d, secs(TILT_CONFIRM_S + 0.1), **lean(40)) + feed(d, SETTLE, **LEVEL)
    assert leans(ev) == ["tilt_forward"]


def test_a_diagonal_lean_is_neither_forward_nor_back():
    d = det()
    ev = feed(d, secs(TILT_CONFIRM_S + 0.3), **lean(40, 40)) + feed(d, SETTLE, **LEVEL)
    assert leans(ev) == []


def test_the_next_lean_needs_a_return_to_level():
    d = det()
    ev = feed(d, secs(TILT_CONFIRM_S + 0.1), **lean(40))
    ev += feed(d, secs(0.3), **lean(-40))  # straight over to the other side
    ev += feed(d, SETTLE, **LEVEL)
    assert leans(ev) == ["tilt_forward"]
