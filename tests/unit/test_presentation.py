from __future__ import annotations

import pytest

from gazecut.media.preview import PreviewSpec
from gazecut.presentation import (
    LAYOUT_BOTTOM_LEFT,
    LAYOUT_BOTTOM_RIGHT,
    LAYOUT_TOP_LEFT,
    LAYOUT_TOP_RIGHT,
    OverlayLayout,
    OverlayPosition,
    ProgramView,
    ProgramViewEvent,
    overlay_layout_from_manifest,
    presentation_manifest_payload,
    program_view_events_from_manifest,
    program_view_events_payload,
)


def test_baked_in_layouts_cover_each_corner_with_shared_safe_geometry() -> None:
    program = PreviewSpec(width=1920, height=1080, fps=30)
    layouts = (
        LAYOUT_TOP_LEFT,
        LAYOUT_TOP_RIGHT,
        LAYOUT_BOTTOM_LEFT,
        LAYOUT_BOTTOM_RIGHT,
    )

    geometries = tuple(layout.geometry(program) for layout in layouts)

    assert {layout.position for layout in layouts} == set(OverlayPosition)
    assert {(geometry.width, geometry.height) for geometry in geometries} == {(288, 288)}
    assert [(geometry.x, geometry.y) for geometry in geometries] == [
        (40, 40),
        (1592, 40),
        (40, 752),
        (1592, 752),
    ]
    assert {geometry.border_px for geometry in geometries} == {3}


@pytest.mark.parametrize(
    ("keyword", "value", "message"),
    [
        ("position", "middle", "position"),
        ("width_fraction", 0.0, "width fraction"),
        ("width_fraction", float("nan"), "width fraction"),
        ("margin_px", -1, "margin"),
        ("frame_style", "television", "frame style"),
        ("aspect_ratio", "16:9", "aspect ratio"),
    ],
)
def test_overlay_layout_rejects_unsupported_geometry(keyword, value, message) -> None:
    arguments = {
        "position": OverlayPosition.BOTTOM_RIGHT,
        "width_fraction": 0.27,
        "margin_px": 40,
        "frame_style": "fifties-screen",
    }
    arguments[keyword] = value

    with pytest.raises(ValueError, match=message):
        OverlayLayout(**arguments)


def test_overlay_layout_rejects_a_program_too_small_for_its_margin() -> None:
    layout = OverlayLayout(OverlayPosition.BOTTOM_RIGHT, 0.5, 400, "plain")

    with pytest.raises(ValueError, match="does not fit"):
        layout.geometry(PreviewSpec(width=640, height=360, fps=30))


def test_presentation_manifest_round_trip_retains_no_display_identity() -> None:
    events = (
        ProgramViewEvent(0, ProgramView.SCREEN_WITH_CAMERA),
        ProgramViewEvent(2_000, ProgramView.FULL_CAMERA),
    )
    manifest = {
        "presentation": presentation_manifest_payload(LAYOUT_TOP_LEFT),
        "program_view_events": program_view_events_payload(events),
    }

    assert overlay_layout_from_manifest(manifest) == LAYOUT_TOP_LEFT
    assert program_view_events_from_manifest(manifest) == events
    assert set(manifest["presentation"]) == {
        "enabled",
        "position",
        "width_fraction",
        "margin_px",
        "frame_style",
        "aspect_ratio",
    }
    assert "display" not in repr(manifest).casefold()
    assert "monitor" not in repr(manifest).casefold()


def test_legacy_presentation_manifest_keeps_original_geometry() -> None:
    payload = {
        "enabled": True,
        "position": "bottom-right",
        "width_fraction": 0.2025,
        "margin_px": 40,
        "frame_style": "fifties-screen",
    }
    layout = overlay_layout_from_manifest({"presentation": payload})

    assert layout is not None
    geometry = layout.geometry(PreviewSpec(1920, 1080, 30))
    assert (geometry.x, geometry.y, geometry.width, geometry.height) == (1496, 752, 384, 288)
    assert presentation_manifest_payload(layout) == payload


def test_program_view_events_require_ordered_non_redundant_values() -> None:
    with pytest.raises(ValueError, match="media-time order"):
        program_view_events_payload(
            (
                ProgramViewEvent(0, ProgramView.SCREEN_WITH_CAMERA),
                ProgramViewEvent(100, ProgramView.FULL_CAMERA),
                ProgramViewEvent(50, ProgramView.SCREEN_WITH_CAMERA),
            )
        )

    with pytest.raises(ValueError, match="duplicate consecutive"):
        program_view_events_payload(
            (
                ProgramViewEvent(0, ProgramView.SCREEN_WITH_CAMERA),
                ProgramViewEvent(100, ProgramView.SCREEN_WITH_CAMERA),
            )
        )


def test_program_view_event_rejects_unknown_view() -> None:
    with pytest.raises(ValueError, match="program view"):
        ProgramViewEvent(0, "camera-only")


def test_uhd_overlay_matches_hd_preview_framing():
    for layout in (LAYOUT_TOP_LEFT, LAYOUT_TOP_RIGHT, LAYOUT_BOTTOM_LEFT, LAYOUT_BOTTOM_RIGHT):
        hd = layout.geometry(PreviewSpec(1920, 1080, 30))
        uhd = layout.geometry(PreviewSpec(3840, 2160, 30))
        assert (uhd.x, uhd.y, uhd.width, uhd.height, uhd.border_px) == tuple(
            value * 2 for value in (hd.x, hd.y, hd.width, hd.height, hd.border_px)
        )
