"""RadarPattern drawing, under a fake clock and with reports injected."""

import numpy as np
import pytest

from ltp_radar_source import ld2410
from ltp_radar_source import source as radar_source
from ltp_radar_source.source import RadarPattern


class Clock:
    def __init__(self):
        self.t = 1000.0

    def __call__(self):
        return self.t


@pytest.fixture
def clock(monkeypatch):
    c = Clock()
    monkeypatch.setattr(radar_source.time, "monotonic", c)
    return c


def report(state=ld2410.STATE_MOVING, mov_cm=0, mov_e=100, sta_cm=0, sta_e=100, gates=None):
    r = ld2410.RadarReport(state, mov_cm, mov_e, sta_cm, sta_e, max(mov_cm, sta_cm))
    if gates is not None:
        mov, sta = gates
        r.engineering = True
        r.max_moving_gate = r.max_static_gate = len(mov) - 1
        r.moving_gate_energy, r.static_gate_energy = list(mov), list(sta)
    return r


def pattern(**params):
    return RadarPattern({"connect": False, "moving_color": "#FF0000", "static_color": "#0000FF", **params})


def run(p, clock, buf, seconds, step=0.02, feed=None):
    """Render for `seconds` of fake time, re-feeding a report each step (the
    radar reports about 10 Hz; feeding every frame keeps it fresh)."""
    for _ in range(round(seconds / step)):
        if feed is not None:
            p.on_report(feed)
        clock.t += step
        p.render(buf)
    return buf


def test_nothing_drawn_before_any_report(clock):
    buf = np.full((30, 3), 7, np.uint8)
    pattern(mode="presence").render(buf)
    assert not buf.any()


def test_presence_rises_quickly_and_fades_after_loss(clock):
    p = pattern(mode="presence", fade=1.0)
    buf = np.zeros((10, 3), np.uint8)
    run(p, clock, buf, 1.0, feed=report(ld2410.STATE_MOVING))
    assert (buf[:, 0] > 250).all() and not buf[:, 2].any()  # red: moving

    run(p, clock, buf, 0.5, feed=report(ld2410.STATE_NONE))
    assert buf[0, 0] in (127, 128)  # half way through a 1 s linear fade
    run(p, clock, buf, 5.0, feed=report(ld2410.STATE_NONE))
    assert not buf.any()


def test_stale_reports_count_as_no_target(clock):
    """If the link dies the last report must not keep the lights on."""
    p = pattern(mode="presence", fade=0.0)
    buf = np.zeros((4, 3), np.uint8)
    run(p, clock, buf, 0.5, feed=report(ld2410.STATE_STATIC))
    assert buf[:, 2].min() > 250
    run(p, clock, buf, radar_source.STALE_S + 0.1)  # no more reports
    assert not buf.any()


def test_distance_puts_blob_at_target_range(clock):
    p = pattern(mode="distance", max_range_m=6.0)
    buf = np.zeros((60, 3), np.uint8)
    run(p, clock, buf, 1.0, feed=report(ld2410.STATE_MOVING, mov_cm=300))  # half way
    assert int(np.argmax(buf[:, 0])) in (29, 30)
    assert not buf[:20].any() and not buf[40:].any()


def test_distance_blob_glides_to_a_new_range(clock):
    p = pattern(mode="distance", max_range_m=6.0)
    buf = np.zeros((60, 3), np.uint8)
    run(p, clock, buf, 1.0, feed=report(ld2410.STATE_MOVING, mov_cm=120))
    run(p, clock, buf, 0.1, feed=report(ld2410.STATE_MOVING, mov_cm=480))
    mid = int(np.argmax(buf[:, 0]))
    assert 12 < mid < 47  # on its way, not jumped
    run(p, clock, buf, 2.0, feed=report(ld2410.STATE_MOVING, mov_cm=480))
    assert int(np.argmax(buf[:, 0])) in (47, 48)


def test_reverse_mirrors_the_scale(clock):
    p = pattern(mode="distance", reverse=True)
    buf = np.zeros((60, 3), np.uint8)
    run(p, clock, buf, 1.0, feed=report(ld2410.STATE_MOVING, mov_cm=60))  # near end
    assert int(np.argmax(buf[:, 0])) >= 52


def test_weak_echo_still_visible(clock):
    p = pattern(mode="distance")
    buf = np.zeros((60, 3), np.uint8)
    run(p, clock, buf, 1.0, feed=report(ld2410.STATE_STATIC, sta_cm=205, sta_e=3))  # on pixel 20's centre
    assert buf[:, 2].max() >= int(255 * radar_source.MIN_BLOB_LEVEL) - 2


def test_gates_strip_one_segment_per_gate(clock):
    mov = [100, 0, 0, 0, 0, 0, 0, 0, 50]
    sta = [0, 0, 0, 0, 100, 0, 0, 0, 0]
    p = pattern(mode="gates")
    buf = np.zeros((18, 3), np.uint8)  # 2 pixels per gate
    run(p, clock, buf, 0.1, feed=report(ld2410.STATE_BOTH, gates=(mov, sta)))
    assert buf[0].tolist() == [255, 0, 0] and buf[1].tolist() == [255, 0, 0]
    assert buf[8].tolist() == [0, 0, 255] and buf[9].tolist() == [0, 0, 255]
    assert buf[16, 0] in (127, 128) and not buf[2:8].any()


def test_gates_without_engineering_data_draws_nothing(clock):
    p = pattern(mode="gates")
    buf = np.zeros((18, 3), np.uint8)
    run(p, clock, buf, 0.1, feed=report(ld2410.STATE_BOTH))
    assert not buf.any()


def test_gates_on_a_matrix_are_bars(clock):
    mov = [100, 50, 0, 0, 0, 0, 0, 0, 0]
    sta = [0] * 9
    p = pattern(mode="gates")
    buf = np.zeros((8, 9, 3), np.uint8)  # height 8, width 9
    run(p, clock, buf, 0.1, feed=report(ld2410.STATE_MOVING, gates=(mov, sta)))
    assert buf[:, 0, 0].tolist() == [255] * 8  # full column
    assert buf[:, 1, 0].tolist() == [0] * 4 + [255] * 4  # half, from the bottom
    assert not buf[:, 2:].any()


def test_presence_on_a_matrix_fills_every_row(clock):
    p = pattern(mode="presence")
    buf = np.zeros((4, 5, 3), np.uint8)
    run(p, clock, buf, 1.0, feed=report(ld2410.STATE_MOVING))
    assert (buf[..., 0] > 250).all()


def test_controls_round_trip(clock):
    p = pattern()
    ids = {c["id"] for c in p.get_controls()}
    assert ids == {
        "mode", "max_range_m", "moving_color", "static_color", "fade", "reverse", "near_m", "far_m"
    }
    p.set_param("mode", "gates")
    p.set_param("mode", "nonsense")  # ignored
    p.set_param("moving_color", "#00ff00")
    values = {c["id"]: c["value"] for c in p.get_controls()}
    assert values["mode"] == "gates" and values["moving_color"] == "#00FF00"


PARAMS = ld2410.RadarParams(
    8, 8, 6, [50, 50, 40, 30, 20, 15, 15, 15, 15], [0, 0, 40, 40, 30, 30, 20, 20, 20], 5
)


def test_gates_below_threshold_are_dark(clock):
    """An empty room: energies under the radar's thresholds draw nothing.
    (Noise levels like those seen on the radar on 2026-12-08.)"""
    p = pattern(mode="gates")
    p.on_params(PARAMS)
    buf = np.zeros((18, 3), np.uint8)
    noise = ([9, 6, 7, 3, 2, 3, 4, 2, 5], [0, 0, 27, 12, 13, 11, 9, 6, 7])
    run(p, clock, buf, 0.1, feed=report(ld2410.STATE_NONE, gates=noise))
    assert not buf.any()


def test_gates_scale_from_threshold_to_full(clock):
    p = pattern(mode="gates")
    p.on_params(PARAMS)
    buf = np.zeros((9, 3), np.uint8)  # one pixel per gate
    mov = [100, 75, 40, 0, 0, 0, 0, 0, 0]  # thresholds 50, 50, 40
    sta = [0, 0, 0, 0, 0, 0, 0, 100, 0]  # gate 7 is beyond the static max gate 6
    run(p, clock, buf, 0.1, feed=report(ld2410.STATE_BOTH, gates=(mov, sta)))
    assert buf[0, 0] == 255  # energy 100
    assert buf[1, 0] in (127, 128)  # half way from threshold 50 to 100
    assert buf[2, 0] == 0  # exactly at the threshold
    assert not buf[7].any()  # unused gate stays dark however strong


def test_gates_draw_raw_energy_until_thresholds_are_known(clock):
    p = pattern(mode="gates")
    buf = np.zeros((9, 3), np.uint8)
    run(p, clock, buf, 0.1, feed=report(ld2410.STATE_NONE, gates=([50] + [0] * 8, [0] * 9)))
    assert buf[0, 0] in (127, 128)


# --- inputs for controller rules ---------------------------------------------


class Inputs:
    """Records what the pattern reports through set_input."""

    def __init__(self, p):
        self.values = {i: inp["value"] for i, inp in enumerate(p.get_inputs())}
        self.changes = []
        p.attach_inputs(self.set)

    def set(self, input_id, value):
        if self.values[input_id] != value:
            self.values[input_id] = value
            self.changes.append((input_id, value))

    def named(self):
        names = ("presence", "moving", "still", "zone", "distance")
        return {names[i]: v for i, v in self.values.items()}


def seen(state, detect_cm):
    r = report(state, mov_cm=detect_cm, sta_cm=detect_cm)
    r.detection_distance_cm = detect_cm
    return r


def test_inputs_follow_the_radars_target_state(clock):
    p = pattern()
    inp = Inputs(p)
    assert inp.named() == {
        "presence": False, "moving": False, "still": False, "zone": "none", "distance": 0
    }
    p.on_report(seen(ld2410.STATE_MOVING, 250))
    assert inp.named() == {
        "presence": True, "moving": True, "still": False, "zone": "middle", "distance": 250
    }
    p.on_report(seen(ld2410.STATE_STATIC, 250))
    assert (inp.named()["moving"], inp.named()["still"]) == (False, True)
    p.on_report(seen(ld2410.STATE_NONE, 392))  # the radar repeats old distances
    assert inp.named() == {
        "presence": False, "moving": False, "still": False, "zone": "none", "distance": 0
    }


def test_zone_has_hysteresis_at_its_boundaries(clock):
    p = pattern(near_m=1.0, far_m=3.0)
    inp = Inputs(p)
    zones = []
    for cm in (80, 105, 112, 95, 118, 290, 310, 320, 290, 284):
        p.on_report(seen(ld2410.STATE_MOVING, cm))
        zones.append(inp.values[3])
    # 105 and 112 stay "near" (within 15 cm past 1 m); 118 is beyond that.
    # Leaving "middle" works the same: 310 stays, 320 is "far"; then 290
    # stays "far" and 284 (16 cm inside 3 m) is "middle" again.
    assert zones == [
        "near", "near", "near", "near", "middle", "middle", "middle", "far", "far", "middle"
    ]


def test_zone_boundaries_are_controls(clock):
    p = pattern()
    inp = Inputs(p)
    p.set_param("near_m", 2.0)
    p.on_report(seen(ld2410.STATE_MOVING, 150))
    assert inp.values[3] == "near"


def test_distance_input_is_throttled(clock):
    p = pattern()
    inp = Inputs(p)
    p.on_report(seen(ld2410.STATE_MOVING, 200))
    assert inp.values[4] == 200  # first sighting at once
    clock.t += 0.1
    p.on_report(seen(ld2410.STATE_MOVING, 260))
    assert inp.values[4] == 200  # too soon
    clock.t += 0.5
    p.on_report(seen(ld2410.STATE_MOVING, 205))
    assert inp.values[4] == 200  # under 10 cm from what was sent
    p.on_report(seen(ld2410.STATE_MOVING, 240))
    assert inp.values[4] == 240
    p.on_report(seen(ld2410.STATE_NONE, 240))
    assert inp.values[4] == 0  # nobody: at once


def test_inputs_clear_when_reports_stop(clock):
    p = pattern()
    inp = Inputs(p)
    buf = np.zeros((4, 3), np.uint8)
    p.on_report(seen(ld2410.STATE_BOTH, 150))
    assert inp.values[0] is True
    run(p, clock, buf, radar_source.STALE_S + 0.2)  # render, no reports
    assert inp.named() == {
        "presence": False, "moving": False, "still": False, "zone": "none", "distance": 0
    }
