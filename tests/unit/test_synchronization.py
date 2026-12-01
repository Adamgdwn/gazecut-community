from __future__ import annotations

import pytest

from gazecut.media.preview import PreviewFrame, PreviewSpec
from gazecut.synchronization import (
    MAX_FEATURE_SAMPLES,
    NumericFeature,
    SyncFeatureCollector,
    SyncGuidePhase,
    SyncMeasurementError,
    assess_sync_features,
    sync_guide_state_at,
)


def _features(
    *,
    baseline: float,
    peaks: tuple[tuple[int, float], ...],
) -> tuple[NumericFeature, ...]:
    peak_values = dict(peaks)
    return tuple(
        NumericFeature(at_ms, peak_values.get(at_ms, baseline)) for at_ms in range(1_000, 9_001, 50)
    )


def _three_claps(
    *,
    baseline: float,
    clap_times_ms: tuple[int, int, int] = (2_400, 4_000, 5_600),
    peak: float,
) -> tuple[NumericFeature, ...]:
    return _features(
        baseline=baseline,
        peaks=tuple((at_ms, peak) for at_ms in clap_times_ms),
    )


@pytest.mark.parametrize(
    ("elapsed_ms", "phase", "countdown", "clap_number", "progress"),
    (
        (0, SyncGuidePhase.HOLD_STILL, 2, None, 0),
        (999, SyncGuidePhase.HOLD_STILL, 2, None, 9),
        (1_000, SyncGuidePhase.HOLD_STILL, 1, None, 9),
        (1_999, SyncGuidePhase.HOLD_STILL, 1, None, 19),
        (2_000, SyncGuidePhase.CLAP_NOW, None, 1, 19),
        (2_899, SyncGuidePhase.CLAP_NOW, None, 1, 27),
        (3_299, SyncGuidePhase.CLAP_NOW, None, 1, 31),
        (3_300, SyncGuidePhase.RESET_HANDS, None, 2, 31),
        (3_999, SyncGuidePhase.RESET_HANDS, None, 2, 38),
        (4_000, SyncGuidePhase.CLAP_NOW, None, 2, 38),
        (5_300, SyncGuidePhase.RESET_HANDS, None, 3, 50),
        (6_000, SyncGuidePhase.CLAP_NOW, None, 3, 57),
        (7_300, SyncGuidePhase.FINISHING, None, None, 69),
        (9_500, SyncGuidePhase.FINISHING, None, None, 90),
        (10_499, SyncGuidePhase.FINISHING, None, None, 99),
        (10_500, SyncGuidePhase.ANALYZING, None, None, 100),
        (11_000, SyncGuidePhase.ANALYZING, None, None, 100),
    ),
)
def test_sync_guide_schedule_has_clear_bounded_phases(
    elapsed_ms: int,
    phase: SyncGuidePhase,
    countdown: int | None,
    clap_number: int | None,
    progress: int,
) -> None:
    state = sync_guide_state_at(elapsed_ms)

    assert state.phase is phase
    assert state.countdown_seconds == countdown
    assert state.clap_number == clap_number
    assert state.progress_percent == progress


def test_sync_guide_rejects_negative_time() -> None:
    with pytest.raises(ValueError, match="cannot be negative"):
        sync_guide_state_at(-1)


def test_guided_clap_rejects_capture_that_ends_before_late_camera_motion() -> None:
    with pytest.raises(SyncMeasurementError, match="ended before") as error:
        assess_sync_features(
            ("camera_1",),
            _three_claps(baseline=-65.0, peak=-5.0),
            {
                "camera_1": _three_claps(
                    baseline=2.0,
                    clap_times_ms=(2_600, 4_200, 5_800),
                    peak=45.0,
                )
            },
            duration_ms=8_550,
        )

    assert error.value.operator_heading == "SYNC TEST INCOMPLETE"


def test_guided_clap_features_produce_safe_nonnegative_delay_plan() -> None:
    measurement = assess_sync_features(
        ("camera_1", "camera_2"),
        _three_claps(baseline=-65.0, peak=-5.0),
        {
            "camera_1": _three_claps(
                baseline=2.0,
                clap_times_ms=(3_050, 4_700, 6_350),
                peak=48.0,
            ),
            "camera_2": _three_claps(
                baseline=2.0,
                clap_times_ms=(2_450, 4_100, 5_750),
                peak=44.0,
            ),
        },
        duration_ms=9_800,
    )

    assert [camera.video_lag_ms for camera in measurement.cameras] == [700, 100]
    assert measurement.delay_plan.audio_delay_ms == 700
    assert measurement.delay_plan.camera_delay_ms == (
        ("camera_1", 0),
        ("camera_2", 600),
    )
    assert all(camera.confidence >= 0.5 for camera in measurement.cameras)


def test_guided_clap_uses_contact_before_stronger_hand_reset_on_every_camera() -> None:
    measurement = assess_sync_features(
        ("camera_1", "camera_2"),
        _three_claps(baseline=-65.0, peak=-5.0),
        {
            "camera_1": _features(
                baseline=2.0,
                peaks=(
                    (2_700, 25.0),
                    (3_400, 60.0),
                    (4_300, 25.0),
                    (5_000, 60.0),
                    (5_900, 25.0),
                    (6_600, 60.0),
                ),
            ),
            "camera_2": _features(
                baseline=2.0,
                peaks=(
                    (2_500, 20.0),
                    (3_200, 55.0),
                    (4_100, 20.0),
                    (4_800, 55.0),
                    (5_700, 20.0),
                    (6_400, 55.0),
                ),
            ),
        },
        duration_ms=9_800,
    )

    assert [camera.video_lag_ms for camera in measurement.cameras] == [300, 100]
    assert measurement.delay_plan.camera_delay_ms == (
        ("camera_1", 0),
        ("camera_2", 200),
    )
    assert measurement.delay_plan.audio_delay_ms == 300


def test_guided_clap_uses_median_lag_instead_of_fractional_frame_precision() -> None:
    measurement = assess_sync_features(
        ("camera_1",),
        _three_claps(baseline=-65.0, peak=-5.0),
        {
            "camera_1": _three_claps(
                baseline=2.0,
                clap_times_ms=(2_500, 4_100, 5_800),
                peak=45.0,
            )
        },
        duration_ms=9_800,
    )

    assert measurement.cameras[0].video_lag_ms == 100


def test_guided_clap_rejects_contact_readings_more_than_two_frames_apart() -> None:
    with pytest.raises(SyncMeasurementError, match="150 ms spread; 100 ms maximum"):
        assess_sync_features(
            ("camera_1",),
            _three_claps(baseline=-65.0, peak=-5.0),
            {
                "camera_1": _three_claps(
                    baseline=2.0,
                    clap_times_ms=(2_500, 4_100, 5_850),
                    peak=45.0,
                )
            },
            duration_ms=9_800,
        )


def test_guided_clap_treats_each_short_audio_burst_as_one_event() -> None:
    audio = list(_three_claps(baseline=-65.0, peak=-5.0))
    audio[audio.index(NumericFeature(2_800, -65.0))] = NumericFeature(2_800, -6.0)

    measurement = assess_sync_features(
        ("camera_1",),
        tuple(audio),
        {
            "camera_1": _three_claps(
                baseline=2.0,
                clap_times_ms=(2_600, 4_200, 5_800),
                peak=45.0,
            )
        },
        duration_ms=9_800,
    )

    assert measurement.audio_peak_at_ms == 2_400


def test_guided_clap_does_not_merge_transitive_activity_across_prompts() -> None:
    audio = list(
        _features(
            baseline=-68.0,
            peaks=((2_400, -5.0), (4_400, -5.0), (6_400, -5.0)),
        )
    )
    for at_ms in (2_850, 3_300, 3_750, 3_950, 4_850, 5_300, 5_750, 6_200):
        audio[audio.index(NumericFeature(at_ms, -68.0))] = NumericFeature(at_ms, -20.0)

    measurement = assess_sync_features(
        ("camera_1",),
        tuple(audio),
        {
            "camera_1": _features(
                baseline=2.0,
                peaks=((2_500, 45.0), (4_500, 45.0), (6_500, 45.0)),
            )
        },
        duration_ms=9_800,
    )

    assert measurement.cameras[0].video_lag_ms == 100


def test_guided_clap_ignores_incidental_strong_sound_outside_best_prompt_triplet() -> None:
    audio = list(_three_claps(baseline=-65.0, peak=-5.0))
    audio[audio.index(NumericFeature(7_000, -65.0))] = NumericFeature(7_000, -6.0)

    measurement = assess_sync_features(
        ("camera_1",),
        tuple(audio),
        {
            "camera_1": _three_claps(
                baseline=2.0,
                clap_times_ms=(2_600, 4_200, 5_800),
                peak=45.0,
            )
        },
        duration_ms=9_800,
    )

    assert measurement.cameras[0].video_lag_ms == 200


def test_guided_clap_requires_all_three_microphone_events() -> None:
    with pytest.raises(SyncMeasurementError, match="heard 2 of 3") as error:
        assess_sync_features(
            ("camera_1",),
            _features(baseline=-65.0, peaks=((2_400, -5.0), (4_000, -5.0))),
            {
                "camera_1": _three_claps(
                    baseline=2.0,
                    clap_times_ms=(2_600, 4_200, 5_800),
                    peak=45.0,
                )
            },
            duration_ms=9_800,
        )

    assert error.value.operator_heading == "THREE MICROPHONE CLAPS NEEDED"


def test_guided_clap_requires_one_microphone_event_in_each_numbered_prompt() -> None:
    with pytest.raises(SyncMeasurementError, match="around each numbered") as error:
        assess_sync_features(
            ("camera_1",),
            _three_claps(
                baseline=-65.0,
                clap_times_ms=(1_500, 4_000, 5_600),
                peak=-5.0,
            ),
            {
                "camera_1": _three_claps(
                    baseline=2.0,
                    clap_times_ms=(1_700, 4_200, 5_800),
                    peak=45.0,
                )
            },
            duration_ms=9_800,
        )

    assert error.value.operator_heading == "CLAP PROMPTS MISSED"


def test_guided_clap_reports_safe_microphone_levels_when_clap_is_too_quiet() -> None:
    with pytest.raises(SyncMeasurementError) as error:
        assess_sync_features(
            ("camera_1",),
            _three_claps(baseline=-80.0, peak=-70.0),
            {
                "camera_1": _three_claps(
                    baseline=2.0,
                    clap_times_ms=(2_600, 4_200, 5_800),
                    peak=45.0,
                )
            },
            duration_ms=9_800,
        )

    assert error.value.operator_heading == "THREE MICROPHONE CLAPS NEEDED"
    assert "loudest sync sound was -70.0 dBFS" in str(error.value)
    assert "10.0 dB above the room level" in str(error.value)
    assert "needs at least -66.0 dBFS and 4.0 dB" in str(error.value)
    assert "Change hardware" in str(error.value)


def test_guided_clap_accepts_live_low_gain_claps_near_prompt_edges() -> None:
    measurement = assess_sync_features(
        ("camera_1",),
        _features(
            baseline=-68.0,
            peaks=((3_200, -61.0), (5_000, -60.2), (6_800, -62.0)),
        ),
        {
            "camera_1": _features(
                baseline=2.0,
                peaks=((3_300, 45.0), (5_100, 45.0), (6_900, 45.0)),
            )
        },
        duration_ms=9_800,
    )

    assert measurement.cameras[0].video_lag_ms == 100


def test_guided_clap_threshold_events_have_acceptable_confidence() -> None:
    measurement = assess_sync_features(
        ("camera_1",),
        _three_claps(baseline=-70.0, peak=-66.0),
        {
            "camera_1": _three_claps(
                baseline=4.0,
                clap_times_ms=(2_500, 4_100, 5_700),
                peak=10.0,
            )
        },
        duration_ms=9_800,
    )

    assert measurement.cameras[0].confidence == 0.35


def test_guided_clap_accepts_weak_motion_separated_from_hand_resets() -> None:
    measurement = assess_sync_features(
        ("camera_1",),
        _features(
            baseline=-68.0,
            peaks=((2_400, -55.0), (4_400, -55.0), (6_400, -55.0)),
        ),
        {
            "camera_1": _features(
                baseline=3.0,
                peaks=(
                    (2_500, 7.0),
                    (3_350, 9.0),
                    (4_500, 7.0),
                    (5_350, 9.0),
                    (6_500, 7.0),
                ),
            )
        },
        duration_ms=9_800,
    )

    assert measurement.cameras[0].video_lag_ms == 100


def test_guided_clap_accepts_distinct_low_gain_microphone_event() -> None:
    measurement = assess_sync_features(
        ("camera_1",),
        _three_claps(baseline=-67.3, peak=-57.8),
        {
            "camera_1": _three_claps(
                baseline=2.0,
                clap_times_ms=(2_600, 4_200, 5_800),
                peak=45.0,
            )
        },
        duration_ms=9_800,
    )

    assert measurement.audio_peak_dbfs == -57.8
    assert measurement.cameras[0].confidence >= 0.35


def test_guided_clap_rejects_camera_without_all_three_distinct_motions() -> None:
    with pytest.raises(SyncMeasurementError, match="Camera 2 saw 2 of 3"):
        assess_sync_features(
            ("camera_1", "camera_2"),
            _three_claps(baseline=-65.0, peak=-5.0),
            {
                "camera_1": _three_claps(
                    baseline=2.0,
                    clap_times_ms=(2_600, 4_200, 5_800),
                    peak=45.0,
                ),
                "camera_2": _features(
                    baseline=2.0,
                    peaks=((2_600, 45.0), (4_200, 45.0)),
                ),
            },
            duration_ms=9_800,
        )


def test_guided_clap_treats_each_bounded_motion_burst_as_one_event() -> None:
    camera_motion = list(
        _three_claps(
            baseline=2.0,
            clap_times_ms=(2_700, 4_300, 5_900),
            peak=50.0,
        )
    )
    camera_motion[camera_motion.index(NumericFeature(3_200, 2.0))] = NumericFeature(3_200, 49.0)

    measurement = assess_sync_features(
        ("camera_1",),
        _three_claps(baseline=-65.0, peak=-5.0),
        {"camera_1": tuple(camera_motion)},
        duration_ms=9_800,
    )

    assert measurement.cameras[0].video_lag_ms == 300


def test_guided_clap_rejects_inconsistent_camera_timing_across_three_claps() -> None:
    with pytest.raises(SyncMeasurementError, match="did not agree closely enough"):
        assess_sync_features(
            ("camera_1",),
            _three_claps(baseline=-65.0, peak=-5.0),
            {
                "camera_1": _three_claps(
                    baseline=2.0,
                    clap_times_ms=(2_600, 4_700, 5_800),
                    peak=50.0,
                )
            },
            duration_ms=9_800,
        )


def test_guided_clap_rejects_delay_spread_that_cannot_be_buffered_safely() -> None:
    with pytest.raises(SyncMeasurementError, match="spread exceeds"):
        assess_sync_features(
            ("camera_1", "camera_2"),
            _three_claps(baseline=-65.0, peak=-5.0),
            {
                "camera_1": _three_claps(
                    baseline=2.0,
                    clap_times_ms=(4_400, 6_000, 7_600),
                    peak=45.0,
                ),
                "camera_2": _three_claps(
                    baseline=2.0,
                    clap_times_ms=(1_900, 3_500, 5_100),
                    peak=45.0,
                ),
            },
            duration_ms=9_800,
        )


def test_sync_collector_bounds_numeric_diagnostic_features() -> None:
    spec = PreviewSpec(width=64, height=36, fps=20)
    collector = SyncFeatureCollector(("camera_1",), preview_spec=spec)
    collector.observe_frame(PreviewFrame(0, 0.0, bytes(spec.frame_size)))

    for index in range(MAX_FEATURE_SAMPLES + 200):
        collector.observe_audio_diagnostic(f"frame:{index} pts:{index} pts_time:{index / 50}")
        collector.observe_audio_diagnostic("lavfi.astats.Overall.Peak_level=-55.0")

    assert collector.retained_feature_count == MAX_FEATURE_SAMPLES


def test_sync_collector_rebases_audio_after_slow_camera_startup() -> None:
    spec = PreviewSpec(width=64, height=36, fps=20)
    collector = SyncFeatureCollector(("camera_1",), preview_spec=spec)
    black = bytes(spec.frame_size)

    for sequence in range(41):
        collector.observe_audio_diagnostic(
            f"frame:{sequence} pts:{sequence} pts_time:{sequence / spec.fps}"
        )
        collector.observe_audio_diagnostic("lavfi.astats.Overall.Peak_level=-65.0")

    assert collector.retained_feature_count == 0

    for sequence in range(201):
        frame_data = black
        if any(start <= sequence < start + 4 for start in (50, 82, 114)):
            frame_data = b"\xff" * spec.frame_size
        collector.observe_frame(PreviewFrame(sequence, float(sequence), frame_data))
        audio_sequence = sequence + 40
        collector.observe_audio_diagnostic(
            f"frame:{audio_sequence} pts:{audio_sequence} pts_time:{audio_sequence / spec.fps}"
        )
        peak = -5.0 if sequence in {48, 80, 112} else -65.0
        collector.observe_audio_diagnostic(f"lavfi.astats.Overall.Peak_level={peak}")

    measurement = collector.assess()

    assert measurement.audio_peak_at_ms == 2_400
    assert measurement.cameras[0].video_lag_ms == 100


def test_sync_collector_maps_audio_and_each_grid_tile_without_media_output() -> None:
    spec = PreviewSpec(width=64, height=36, fps=20)
    collector = SyncFeatureCollector(("camera_1", "camera_2"), preview_spec=spec)
    black = bytes(spec.frame_size)

    for sequence in range(201):
        frame_data = black
        camera_holds = {
            0: (62, 94, 126),
            1: (50, 82, 114),
        }
        active_cameras = tuple(
            camera_index
            for camera_index, starts in camera_holds.items()
            if any(start <= sequence < start + 4 for start in starts)
        )
        if active_cameras:
            pixels = bytearray(black)
            for camera_index in active_cameras:
                x0 = (camera_index % 2) * spec.tile_width
                y0 = (camera_index // 2) * spec.tile_height
                for y in range(y0, y0 + spec.tile_height):
                    row_start = (y * spec.width + x0) * 3
                    row_end = row_start + spec.tile_width * 3
                    pixels[row_start:row_end] = b"\xff" * (spec.tile_width * 3)
            frame_data = bytes(pixels)
        collector.observe_frame(PreviewFrame(sequence, float(sequence), frame_data))
        collector.observe_audio_diagnostic(
            f"frame:{sequence} pts:{sequence} pts_time:{sequence / spec.fps}"
        )
        peak = -5.0 if sequence in {48, 80, 112} else -65.0
        collector.observe_audio_diagnostic(f"lavfi.astats.Overall.Peak_level={peak}")

    measurement = collector.assess()

    assert [camera.video_lag_ms for camera in measurement.cameras] == [700, 100]
    assert collector.retained_feature_count == 0


def test_sync_collector_detects_small_clap_in_three_distant_camera_tiles() -> None:
    spec = PreviewSpec(width=160, height=90, fps=20)
    collector = SyncFeatureCollector(
        ("camera_1", "camera_2", "camera_3"),
        preview_spec=spec,
    )
    black = bytes(spec.frame_size)

    for sequence in range(201):
        frame_data = black
        if any(start <= sequence < start + 4 for start in (50, 82, 114)):
            pixels = bytearray(black)
            for camera_index in range(3):
                row, column = divmod(camera_index, 2)
                x0 = column * spec.tile_width + 16
                y0 = row * spec.tile_height + 16
                for y in range(y0, y0 + 4):
                    row_start = (y * spec.width + x0) * 3
                    row_end = row_start + 4 * 3
                    pixels[row_start:row_end] = b"\xb4" * (4 * 3)
            frame_data = bytes(pixels)
        collector.observe_frame(PreviewFrame(sequence, float(sequence), frame_data))
        collector.observe_audio_diagnostic(
            f"frame:{sequence} pts:{sequence} pts_time:{sequence / spec.fps}"
        )
        peak = -5.0 if sequence in {48, 80, 112} else -65.0
        collector.observe_audio_diagnostic(f"lavfi.astats.Overall.Peak_level={peak}")

    measurement = collector.assess()

    assert [camera.video_lag_ms for camera in measurement.cameras] == [100, 100, 100]
    assert collector.retained_feature_count == 0
