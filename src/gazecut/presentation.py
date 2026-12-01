from __future__ import annotations

import math
from dataclasses import dataclass
from enum import StrEnum
from itertools import pairwise
from typing import Any

from gazecut.media.preview import PreviewSpec

DEFAULT_OVERLAY_WIDTH_FRACTION = 0.151875
DEFAULT_OVERLAY_MARGIN_PX = 40
MAX_PROGRAM_VIEW_EVENTS = 10_000
_FRAME_STYLES = frozenset({"fifties-screen", "plain"})
PRESENTATION_PROGRAM_SPEC = PreviewSpec(width=1920, height=1080, fps=30)


class OverlayPosition(StrEnum):
    TOP_LEFT = "top-left"
    TOP_RIGHT = "top-right"
    BOTTOM_LEFT = "bottom-left"
    BOTTOM_RIGHT = "bottom-right"


class ProgramView(StrEnum):
    SCREEN_WITH_CAMERA = "screen-with-camera"
    FULL_CAMERA = "full-camera"


@dataclass(frozen=True)
class OverlayGeometry:
    x: int
    y: int
    width: int
    height: int
    border_px: int


@dataclass(frozen=True)
class OverlayLayout:
    """One fixed, identity-free presentation overlay contract."""

    position: OverlayPosition
    width_fraction: float
    margin_px: int
    frame_style: str
    aspect_ratio: str = "4:3"

    def __post_init__(self) -> None:
        try:
            position = OverlayPosition(self.position)
        except ValueError as exc:
            raise ValueError(f"Unsupported overlay position: {self.position}") from exc
        object.__setattr__(self, "position", position)
        if (
            isinstance(self.width_fraction, bool)
            or not isinstance(self.width_fraction, (int, float))
            or not math.isfinite(self.width_fraction)
            or not 0 < self.width_fraction <= 0.5
        ):
            raise ValueError("Overlay width fraction must be greater than zero and at most 0.5.")
        object.__setattr__(self, "width_fraction", float(self.width_fraction))
        if (
            isinstance(self.margin_px, bool)
            or not isinstance(self.margin_px, int)
            or self.margin_px < 0
        ):
            raise ValueError("Overlay margin must be a non-negative integer.")
        if self.frame_style not in _FRAME_STYLES:
            raise ValueError(f"Unsupported overlay frame style: {self.frame_style}")
        if self.aspect_ratio not in ("4:3", "1:1"):
            raise ValueError(f"Unsupported overlay aspect ratio: {self.aspect_ratio}")

    def geometry(self, program_spec: PreviewSpec) -> OverlayGeometry:
        """Derive an encoder-friendly viewport from the saved layout."""
        # Margins are authored against the 1080p preview. Preserve that framing
        # when the final is UHD; smaller legacy fixtures keep their pixel margins.
        margin = round(self.margin_px * max(1.0, program_spec.width / 1920))
        width = max(32, round(program_spec.width * self.width_fraction / 32) * 32)
        height = width if self.aspect_ratio == "1:1" else width * 3 // 4
        if width + (2 * margin) > program_spec.width or (
            height + (2 * margin) > program_spec.height
        ):
            raise ValueError("The selected overlay layout does not fit the program frame.")
        x = (
            margin
            if self.position in {OverlayPosition.TOP_LEFT, OverlayPosition.BOTTOM_LEFT}
            else program_spec.width - margin - width
        )
        y = (
            margin
            if self.position in {OverlayPosition.TOP_LEFT, OverlayPosition.TOP_RIGHT}
            else program_spec.height - margin - height
        )
        border_px = max(2, round(height / 96))
        return OverlayGeometry(x=x, y=y, width=width, height=height, border_px=border_px)


@dataclass(frozen=True)
class ProgramViewEvent:
    """One operator-selected program view on the source-media clock."""

    at_ms: int
    view: ProgramView

    def __post_init__(self) -> None:
        if isinstance(self.at_ms, bool) or not isinstance(self.at_ms, int) or self.at_ms < 0:
            raise ValueError("Program view event time must be a non-negative integer.")
        try:
            view = ProgramView(self.view)
        except ValueError as exc:
            raise ValueError(f"Unsupported program view: {self.view}") from exc
        object.__setattr__(self, "view", view)


def _layout(position: OverlayPosition) -> OverlayLayout:
    return OverlayLayout(
        position=position,
        width_fraction=DEFAULT_OVERLAY_WIDTH_FRACTION,
        margin_px=DEFAULT_OVERLAY_MARGIN_PX,
        frame_style="fifties-screen",
        aspect_ratio="1:1",
    )


LAYOUT_TOP_LEFT = _layout(OverlayPosition.TOP_LEFT)
LAYOUT_TOP_RIGHT = _layout(OverlayPosition.TOP_RIGHT)
LAYOUT_BOTTOM_LEFT = _layout(OverlayPosition.BOTTOM_LEFT)
LAYOUT_BOTTOM_RIGHT = _layout(OverlayPosition.BOTTOM_RIGHT)
OVERLAY_LAYOUTS = (
    LAYOUT_TOP_LEFT,
    LAYOUT_TOP_RIGHT,
    LAYOUT_BOTTOM_LEFT,
    LAYOUT_BOTTOM_RIGHT,
)


def presentation_manifest_payload(layout: OverlayLayout) -> dict[str, object]:
    """Return only non-identifying settings needed to reproduce the composition."""
    payload = {
        "enabled": True,
        "position": layout.position.value,
        "width_fraction": layout.width_fraction,
        "margin_px": layout.margin_px,
        "frame_style": layout.frame_style,
    }
    if layout.aspect_ratio != "4:3":
        payload["aspect_ratio"] = layout.aspect_ratio
    return payload


def overlay_layout_from_manifest(manifest: dict[str, Any]) -> OverlayLayout | None:
    raw = manifest.get("presentation")
    if raw is None:
        return None
    if not isinstance(raw, dict):
        raise ValueError("Session presentation settings must be an object.")
    expected_fields = {
        "enabled",
        "position",
        "width_fraction",
        "margin_px",
        "frame_style",
    }
    if set(raw) not in (expected_fields, expected_fields | {"aspect_ratio"}):
        raise ValueError("Session presentation settings contain unsupported fields.")
    if raw.get("enabled") is not True:
        raise ValueError("Session presentation settings must be explicitly enabled.")
    try:
        return OverlayLayout(
            position=OverlayPosition(raw["position"]),
            width_fraction=raw["width_fraction"],
            margin_px=raw["margin_px"],
            frame_style=raw["frame_style"],
            aspect_ratio=raw.get("aspect_ratio", "4:3"),
        )
    except (KeyError, TypeError, ValueError) as exc:
        raise ValueError(f"Session presentation layout is invalid: {exc}") from exc


def program_view_events_payload(
    events: tuple[ProgramViewEvent, ...],
) -> list[dict[str, object]]:
    _validate_program_view_events(events)
    return [{"at_ms": event.at_ms, "view": event.view.value} for event in events]


def program_view_events_from_manifest(
    manifest: dict[str, Any],
) -> tuple[ProgramViewEvent, ...]:
    raw_events = manifest.get("program_view_events", [])
    if not isinstance(raw_events, list):
        raise ValueError("Session program view events must be a list.")
    events: list[ProgramViewEvent] = []
    for index, raw in enumerate(raw_events):
        if not isinstance(raw, dict) or set(raw) != {"at_ms", "view"}:
            raise ValueError(f"Session program view event {index + 1} is invalid.")
        try:
            events.append(ProgramViewEvent(at_ms=raw["at_ms"], view=raw["view"]))
        except (TypeError, ValueError) as exc:
            raise ValueError(f"Session program view event {index + 1} is invalid: {exc}") from exc
    result = tuple(events)
    _validate_program_view_events(result)
    return result


def _validate_program_view_events(events: tuple[ProgramViewEvent, ...]) -> None:
    if len(events) > MAX_PROGRAM_VIEW_EVENTS:
        raise ValueError(
            f"A recording can contain at most {MAX_PROGRAM_VIEW_EVENTS} program view events."
        )
    if events and events[0].at_ms != 0:
        raise ValueError("The first program view event must start at media time zero.")
    for previous, event in pairwise(events):
        if event.at_ms < previous.at_ms:
            raise ValueError("Program view events must be in media-time order.")
        if event.view == previous.view:
            raise ValueError("Program view events cannot contain duplicate consecutive views.")
