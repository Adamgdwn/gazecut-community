from __future__ import annotations

import math

import pytest

from gazecut.director import (
    RESPONSIVE_PRESET,
    STABLE_PRESET,
    CameraCalibration,
    CameraDirectionSample,
    DirectionSample,
    DirectorEngine,
    angular_distance_degrees,
)

FRONT = (0.0, 0.0, 1.0)
RIGHT = (0.5, 0.0, 0.8660254038)
LEFT = (-0.5, 0.0, 0.8660254038)


def _director(*, responsive: bool = False) -> DirectorEngine:
    return DirectorEngine(
        (
            CameraCalibration("camera_1", FRONT, 14.0),
            CameraCalibration("camera_2", RIGHT, 14.0),
            CameraCalibration("camera_3", LEFT, 14.0),
        ),
        default_camera_id="camera_1",
        preset=RESPONSIVE_PRESET if responsive else STABLE_PRESET,
    )


def _face(at_ms: int, direction=FRONT) -> DirectionSample:
    return DirectionSample(at_ms, True, direction)


def _view(
    camera_id: str,
    at_ms: int,
    direction=FRONT,
    *,
    detected: bool = True,
) -> CameraDirectionSample:
    return CameraDirectionSample(
        camera_id,
        DirectionSample(at_ms, detected, direction if detected else None),
    )


def test_presets_match_product_timing_contract() -> None:
    assert STABLE_PRESET.name == "Stable"
    assert STABLE_PRESET.dwell_ms == 800
    assert STABLE_PRESET.minimum_shot_ms == 3000
    assert RESPONSIVE_PRESET.name == "Responsive"
    assert RESPONSIVE_PRESET.dwell_ms == 500
    assert RESPONSIVE_PRESET.minimum_shot_ms == 1800
    assert STABLE_PRESET.automatic_cut_lead_ms == 950
    assert RESPONSIVE_PRESET.automatic_cut_lead_ms == 650


def test_automatic_switch_waits_for_dwell_and_minimum_shot() -> None:
    director = _director()
    start = director.start()

    updates = [director.observe(_face(at_ms, RIGHT)) for at_ms in range(100, 3100, 100)]
    events = [update.event for update in updates if update.event is not None]

    assert start.event is not None
    assert start.event.reason == "session_start"
    assert len(events) == 1
    assert events[0].at_ms == 3000
    assert events[0].camera_id == "camera_2"
    assert events[0].reason == "automatic"


def test_brief_glance_candidate_change_ambiguity_and_radius_do_not_cut() -> None:
    director = _director()
    director.start()

    for at_ms in range(100, 700, 100):
        assert director.observe(_face(at_ms, RIGHT)).event is None
    assert director.observe(_face(700, LEFT)).status.pending_camera_id == "camera_3"
    assert director.observe(_face(800, FRONT)).status.pending_camera_id is None

    halfway = (math.sin(math.radians(15)), 0.0, math.cos(math.radians(15)))
    ambiguous = director.observe(_face(900, halfway))
    outside = director.observe(_face(1000, (0.0, 1.0, 0.0)))

    assert ambiguous.status.ambiguous
    assert ambiguous.status.pending_camera_id is None
    assert outside.status.ambiguous
    assert outside.status.pending_camera_id is None
    assert director.status.current_camera_id == "camera_1"


def test_face_loss_holds_then_falls_back_after_minimum_shot() -> None:
    director = _director()
    director.start()
    manual = director.manual_cut("camera_2", 0)

    held = director.observe(DirectionSample(100, False, None))
    still_held = director.observe(DirectionSample(1600, False, None))
    fallback = director.observe(DirectionSample(3100, False, None))

    assert manual.event is not None and manual.event.reason == "manual"
    assert held.event is None
    assert still_held.event is None
    assert still_held.status.smoothing_reset_required
    assert fallback.event is not None
    assert fallback.event.reason == "fallback"
    assert fallback.event.camera_id == "camera_1"


def test_manual_lock_and_auto_resume_require_a_fresh_dwell() -> None:
    director = _director()
    director.start()
    director.set_auto(False, 0)

    for at_ms in range(100, 4100, 100):
        assert director.observe(_face(at_ms, RIGHT)).event is None
    manual = director.manual_cut("camera_3", 4000)
    resumed = director.set_auto(True, 4000)
    pending = director.observe(_face(4000, RIGHT))

    assert manual.event is not None and manual.event.camera_id == "camera_3"
    assert resumed.smoothing_reset_required
    assert pending.event is None
    assert pending.status.pending_progress == 0

    event = None
    for at_ms in range(4100, 7100, 100):
        update = director.observe(_face(at_ms, RIGHT))
        event = update.event or event
    assert event is not None
    assert event.at_ms == 7000
    assert event.camera_id == "camera_2"


def test_analysis_gap_resets_candidate_and_rejects_timestamp_regression() -> None:
    director = _director(responsive=True)
    director.start()
    director.observe(_face(100, RIGHT))
    director.observe(_face(500, RIGHT))

    gap = director.observe(DirectionSample.gap(600))
    restarted = director.observe(_face(700, RIGHT))
    before_dwell = director.observe(_face(1100, RIGHT))
    switched = director.observe(_face(1800, RIGHT))

    assert gap.status.smoothing_reset_required
    assert gap.status.pending_camera_id is None
    assert restarted.status.pending_progress == 0
    assert before_dwell.event is None
    assert switched.event is not None
    assert switched.event.at_ms == 1800
    with pytest.raises(ValueError, match="regressed"):
        director.observe(_face(1700, FRONT))


def test_duplicate_manual_selection_does_not_create_an_event() -> None:
    director = _director()
    director.start()

    update = director.manual_cut("camera_1", 0)

    assert update.event is None
    assert update.status.current_camera_id == "camera_1"


def test_camera_local_views_choose_the_most_frontal_detected_camera() -> None:
    director = DirectorEngine(
        (
            CameraCalibration("camera_1", FRONT, 22.0),
            CameraCalibration("camera_2", FRONT, 22.0),
            CameraCalibration("camera_3", FRONT, 22.0),
        ),
        default_camera_id="camera_1",
        preset=STABLE_PRESET,
    )
    director.start()

    update = director.observe_camera_views(
        (
            _view("camera_1", 100, RIGHT),
            _view("camera_2", 100, (0.17, 0.0, 0.985)),
            _view("camera_3", 100, FRONT),
        )
    )

    assert update.status.face_detected
    assert update.status.accepted_camera_id == "camera_3"
    assert update.status.best_angle_degrees == pytest.approx(0.0)
    assert update.status.second_best_angle_degrees == pytest.approx(9.79, abs=0.1)


def test_camera_local_views_use_visible_frontalness_not_a_bad_saved_pose() -> None:
    director = DirectorEngine(
        (
            CameraCalibration("camera_1", RIGHT, 22.0),
            CameraCalibration("camera_2", LEFT, 22.0),
        ),
        default_camera_id="camera_1",
        preset=STABLE_PRESET,
    )
    director.start()

    update = director.observe_camera_views(
        (
            _view("camera_1", 100, RIGHT),
            _view("camera_2", 100, FRONT),
        )
    )

    assert update.status.accepted_camera_id == "camera_2"
    assert update.status.best_angle_degrees == pytest.approx(0.0)
    assert update.status.second_best_angle_degrees == pytest.approx(30.0, abs=0.1)


def test_camera_local_views_do_not_require_the_designated_view_to_see_the_face() -> None:
    director = DirectorEngine(
        (
            CameraCalibration("camera_1", FRONT, 22.0),
            CameraCalibration("camera_2", FRONT, 22.0),
            CameraCalibration("camera_3", FRONT, 22.0),
        ),
        default_camera_id="camera_1",
        preset=STABLE_PRESET,
    )
    director.start()

    update = director.observe_camera_views(
        (
            _view("camera_1", 100, detected=False),
            _view("camera_2", 100, detected=False),
            _view("camera_3", 100, FRONT),
        )
    )

    assert update.status.face_detected
    assert update.status.accepted_camera_id == "camera_3"
    assert not update.status.ambiguous


def test_camera_local_views_hold_when_two_views_are_equally_frontal() -> None:
    director = DirectorEngine(
        (
            CameraCalibration("camera_1", FRONT, 22.0),
            CameraCalibration("camera_2", FRONT, 22.0),
        ),
        default_camera_id="camera_1",
        preset=STABLE_PRESET,
    )
    director.start()

    update = director.observe_camera_views(
        (
            _view("camera_1", 100, FRONT),
            _view("camera_2", 100, FRONT),
        )
    )

    assert update.status.ambiguous
    assert update.status.accepted_camera_id is None
    assert update.status.current_camera_id == "camera_1"


def test_camera_local_views_accept_a_decisive_face_inside_live_view_tolerance() -> None:
    director = DirectorEngine(
        (
            CameraCalibration("camera_1", FRONT, 22.0),
            CameraCalibration("camera_2", FRONT, 22.0),
        ),
        default_camera_id="camera_1",
        preset=RESPONSIVE_PRESET,
    )
    director.start()
    camera_1 = (math.sin(math.radians(50)), 0.0, math.cos(math.radians(50)))
    camera_2 = (math.sin(math.radians(25)), 0.0, math.cos(math.radians(25)))

    pending = director.observe_camera_views(
        (_view("camera_1", 1_800, camera_1), _view("camera_2", 1_800, camera_2))
    )
    switched = director.observe_camera_views(
        (_view("camera_1", 2_300, camera_1), _view("camera_2", 2_300, camera_2))
    )

    assert pending.status.pending_camera_id == "camera_2"
    assert switched.event is not None
    assert switched.event.camera_id == "camera_2"


def test_camera_local_views_reject_a_face_outside_live_view_tolerance() -> None:
    director = DirectorEngine(
        (
            CameraCalibration("camera_1", FRONT, 22.0),
            CameraCalibration("camera_2", FRONT, 22.0),
        ),
        default_camera_id="camera_1",
        preset=RESPONSIVE_PRESET,
    )
    director.start()
    camera_1 = (math.sin(math.radians(50)), 0.0, math.cos(math.radians(50)))
    camera_2 = (math.sin(math.radians(30)), 0.0, math.cos(math.radians(30)))

    update = director.observe_camera_views(
        (_view("camera_1", 1_800, camera_1), _view("camera_2", 1_800, camera_2))
    )

    assert update.status.ambiguous
    assert update.status.accepted_camera_id is None
    assert update.status.pending_camera_id is None


def test_angular_distance_normalizes_inputs_and_rejects_zero_vector() -> None:
    assert angular_distance_degrees((0.0, 0.0, 2.0), FRONT) == pytest.approx(0.0)
    assert angular_distance_degrees((1.0, 0.0, 0.0), FRONT) == pytest.approx(90.0)
    with pytest.raises(ValueError, match="zero magnitude"):
        angular_distance_degrees((0.0, 0.0, 0.0), FRONT)
