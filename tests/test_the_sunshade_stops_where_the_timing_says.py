"""The B10's shade only opens or closes, but stops when told the opposite (web/sunshade_timing.py).

The model is the measured one — ~6.2 % a second, ~0.2 s dead time between the two call starts — so
these tests pin the arithmetic and the sequence, not the car: the right direction first, the opposite
second, the planned gap between them, and nothing timed for an end stop or a step too small to see.
"""
import sunshade_timing as st


def test_only_measured_models_are_timed():
    assert st.supported("B10") and st.supported("b10")
    assert not st.supported("T03") and not st.supported("")


def test_the_plan_picks_direction_and_time():
    direction, gap = st.plan("B10", 30, 60)
    assert direction == 100 and abs(gap - (30 / 6.16 + 0.21)) < 1e-9
    direction, gap = st.plan("B10", 85, 55)
    assert direction == 0 and 5.0 < gap < 5.2


def test_end_stops_and_tiny_steps_are_not_timed():
    assert st.plan("B10", 40, 0) is None          # a plain close reaches it exactly
    assert st.plan("B10", 40, 100) is None
    assert st.plan("B10", 40, 43) is None         # under the car's 5 % step


def test_the_move_sends_direction_then_the_opposite_after_the_gap():
    sent, now = [], [0.0]
    def send(v):
        sent.append((v, round(now[0], 2)))
        now[0] += 0.6                              # a cloud call takes time
        return True, "ok"
    res = st.move("B10", 30, 60, send, sleep=lambda s: now.__setitem__(0, now[0] + s),
                  clock=lambda: now[0])
    assert [v for v, _ in sent] == [100, 0]
    assert abs(sent[1][1] - sent[0][1] - res["gap_planned_s"]) < 0.01
    assert res["moved"] and res["target"] == 60


def test_a_refused_first_command_sends_no_stop():
    sent = []
    res = st.move("B10", 30, 60, lambda v: (sent.append(v), (False, "no"))[1], sleep=lambda s: None)
    assert sent == [100] and not res["ok"]
