"""Sunshade to any percent by timing — the B10's shade has only "open" and "close" (cmd 240 accepts
value 0 or 10), but a moving shade STOPS when it is told the opposite. So: send the direction, wait,
send the opposite, and it rests where it was at that moment.

Measured on a B10, 20/12/2026 — nine runs, both directions, 2.6–6.7 s between the two commands:
the shade moves about 6.2 % a second either way (a full travel ≈ 16 s), and the time between the
STARTS of the two cloud calls predicts the distance with a dead time of only ~0.2 s — the cloud
delays both commands alike, so it cancels out. Error mostly within ±3 %, worst 7 %; the car itself
reports the position in 5 % steps.

  open   3.12 s → +20    3.76 s → +15    4.67 s → +30    6.12 s → +35    6.66 s → +40
  close  2.61 s → −15    4.16 s → −25    4.60 s → −30    6.74 s → −40

Only models listed in RATES are moved this way; anything else stays open/close.
"""
from __future__ import annotations

import time

# car type → (% per second, dead time in s between the two call starts)
RATES = {"B10": (6.16, 0.21)}
MIN_STEP = 5                          # the car reports in 5 % steps; less is not a move


def supported(car_type: str) -> bool:
    return (car_type or "").upper() in RATES


def plan(car_type: str, current: float, target: float):
    """(command value 0/100 for the direction, seconds between the two call starts), or None when the
    target is an end stop (a plain command reaches it exactly) or within one step of where it is."""
    target = max(0, min(100, int(round(target))))
    if target in (0, 100):
        return None
    delta = target - float(current or 0)
    if abs(delta) < MIN_STEP:
        return None
    rate, dead = RATES[(car_type or "").upper()]
    return (100 if delta > 0 else 0), abs(delta) / rate + dead


def move(car_type: str, current: float, target: float, send, sleep=time.sleep, clock=time.time) -> dict:
    """Run the timed move with `send(value)` → (ok, message) for value 0 or 100. Never raises."""
    p = plan(car_type, current, target)
    if p is None:
        return {"ok": True, "moved": False, "note": "nothing to time (end stop or already there)"}
    direction, gap = p
    started = clock()
    ok, msg = send(direction)
    if not ok:
        return {"ok": False, "moved": False, "message": msg}
    sleep(max(0.0, gap - (clock() - started)))
    stop_started = clock()
    ok2, msg2 = send(0 if direction == 100 else 100)
    return {"ok": bool(ok2), "moved": True, "message": msg2, "direction": direction,
            "gap_planned_s": round(gap, 2), "gap_s": round(stop_started - started, 2),
            "stop_sent_at": clock(), "from": current, "target": int(round(target))}
