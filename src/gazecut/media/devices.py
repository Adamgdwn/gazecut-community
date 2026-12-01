from __future__ import annotations

import re
from collections.abc import Sequence
from dataclasses import dataclass, field, replace
from enum import StrEnum
from typing import Literal

MediaKind = Literal["video", "audio"]
MINIMUM_RECORDING_CAMERA_FPS = 10.0
_CALIBRATION_IDENTITY_PATTERN = re.compile(r"^[0-9a-f]{64}$")


class DeviceCapabilityState(StrEnum):
    DISCOVERED = "discovered"
    MODES_AVAILABLE = "modes_available"


class MediaModeError(RuntimeError):
    """Raised when a backend cannot produce a usable explicit media mode."""


@dataclass(frozen=True)
class MediaDevice:
    """Transient local endpoint identity shared by platform media backends."""

    kind: MediaKind
    display_label: str
    backend_name: str
    backend_identifier: str | None = None
    input_reference: str | None = None
    duplicate_index: int = 0
    capability_state: DeviceCapabilityState = DeviceCapabilityState.DISCOVERED
    is_system_default: bool = False
    calibration_identity: str | None = field(default=None, repr=False)

    def __post_init__(self) -> None:
        if self.kind not in ("video", "audio"):
            raise ValueError("A media device must be a video or audio endpoint.")
        if not self.display_label.strip():
            raise ValueError("A media device requires a display label.")
        if not self.backend_name.strip():
            raise ValueError("A media device requires a backend name.")
        if self.duplicate_index < 0:
            raise ValueError("A media device duplicate index cannot be negative.")
        if self.calibration_identity is not None and (
            _CALIBRATION_IDENTITY_PATTERN.fullmatch(self.calibration_identity) is None
        ):
            raise ValueError("A calibration identity must be a lowercase SHA-256-sized value.")

    @property
    def stable_id(self) -> str:
        if self.backend_identifier:
            return self.backend_identifier
        return f"{self.kind}:{self.display_label}:{self.duplicate_index}"

    @property
    def calibration_stable_id(self) -> str:
        """Identity used only inside the one-way calibration compatibility digest."""
        return self.calibration_identity or self.stable_id

    @property
    def selector(self) -> str:
        return self.input_reference or self.display_label

    @property
    def friendly_name(self) -> str:
        """Compatibility name for the previous DirectShow-shaped shared model."""
        return self.display_label

    @property
    def alternative_name(self) -> str | None:
        """Compatibility identity for existing Windows fixtures and redaction."""
        return self.backend_identifier


@dataclass(frozen=True)
class VideoMode:
    width: int
    height: int
    fps: float
    codec: str | None = None
    pixel_format: str | None = None

    def __post_init__(self) -> None:
        if self.width <= 0 or self.height <= 0 or self.fps <= 0:
            raise ValueError("Video mode dimensions and frame rate must be positive.")
        if (self.codec is None) == (self.pixel_format is None):
            raise ValueError("A video mode needs exactly one codec or pixel format.")

    @property
    def format_name(self) -> str:
        return self.codec or self.pixel_format or "unknown"

    @property
    def label(self) -> str:
        return (
            f"{self.width} x {self.height} · {_format_rate(self.fps)} fps · "
            f"{self.format_name.upper()}"
        )


@dataclass(frozen=True)
class AudioMode:
    channels: int
    bits_per_sample: int
    sample_rate_hz: int

    def __post_init__(self) -> None:
        if self.channels <= 0 or self.bits_per_sample <= 0 or self.sample_rate_hz <= 0:
            raise ValueError("Audio mode values must be positive.")

    @property
    def label(self) -> str:
        channel_label = "mono" if self.channels == 1 else f"{self.channels} channels"
        return f"{self.sample_rate_hz / 1000:g} kHz · {self.bits_per_sample}-bit · {channel_label}"


@dataclass(frozen=True)
class CameraInput:
    device: MediaDevice
    mode: VideoMode

    def __post_init__(self) -> None:
        if self.device.kind != "video":
            raise ValueError("Camera input requires a video device.")


@dataclass(frozen=True)
class MicrophoneInput:
    device: MediaDevice
    mode: AudioMode

    def __post_init__(self) -> None:
        if self.device.kind != "audio":
            raise ValueError("Microphone input requires an audio device.")


MediaInput = CameraInput | MicrophoneInput


@dataclass(frozen=True)
class PhysicalInputSelection:
    cameras: tuple[CameraInput, ...]
    microphone: MicrophoneInput
    director_camera_index: int = 0

    def __post_init__(self) -> None:
        if not 1 <= len(self.cameras) <= 4:
            raise ValueError("Select between one and four cameras.")
        if not 0 <= self.director_camera_index < len(self.cameras):
            raise ValueError("The reference camera must be one of the selected cameras.")
        stable_ids = [camera.device.stable_id for camera in self.cameras]
        if len(set(stable_ids)) != len(stable_ids):
            raise ValueError("The same physical camera cannot fill more than one slot.")


@dataclass(frozen=True)
class DeviceModeCatalog:
    device: MediaDevice
    video_modes: tuple[VideoMode, ...] = ()
    audio_modes: tuple[AudioMode, ...] = ()

    def __post_init__(self) -> None:
        if self.device.kind == "video":
            if not self.video_modes or self.audio_modes:
                raise ValueError("A video catalog requires only video modes.")
        elif not self.audio_modes or self.video_modes:
            raise ValueError("An audio catalog requires only audio modes.")


@dataclass(frozen=True)
class DeviceInventory:
    video_catalogs: tuple[DeviceModeCatalog, ...]
    audio_catalogs: tuple[DeviceModeCatalog, ...]
    unavailable_video_devices: int = 0
    unavailable_audio_devices: int = 0
    selected_h264_encoder: str | None = None
    ffmpeg_version: str = ""

    def __post_init__(self) -> None:
        if any(catalog.device.kind != "video" for catalog in self.video_catalogs):
            raise ValueError("Video inventory contains a non-video device.")
        if any(catalog.device.kind != "audio" for catalog in self.audio_catalogs):
            raise ValueError("Audio inventory contains a non-audio device.")
        if self.unavailable_video_devices < 0 or self.unavailable_audio_devices < 0:
            raise ValueError("Unavailable device counts cannot be negative.")


def recording_device_inventory(inventory: DeviceInventory) -> DeviceInventory:
    """Exclude advertised modes too slow to supply the live recording preview.

    Advertising a mode does not prove it opens, or that a combination fits the
    USB bus. The selected setup still needs the full physical capacity check.
    """
    catalogs: list[DeviceModeCatalog] = []
    skipped = 0
    for catalog in inventory.video_catalogs:
        modes = tuple(
            mode for mode in catalog.video_modes if mode.fps >= MINIMUM_RECORDING_CAMERA_FPS
        )
        if modes:
            catalogs.append(replace(catalog, video_modes=modes))
        else:
            skipped += 1
    if not catalogs:
        raise MediaModeError(
            "No camera reported a recording mode at 10 fps or faster. "
            "Connect a camera with a faster video mode and check again."
        )
    return replace(
        inventory,
        video_catalogs=tuple(catalogs),
        unavailable_video_devices=inventory.unavailable_video_devices + skipped,
    )


def select_preferred_video_mode(modes: Sequence[VideoMode]) -> VideoMode:
    if not modes:
        raise MediaModeError("The camera reported no usable video modes.")
    return min(modes, key=_video_mode_rank)


def select_uhd_video_mode(modes: Sequence[VideoMode]) -> VideoMode | None:
    """Choose an advertised UHD input, preferring compressed 30 fps."""
    candidates = [mode for mode in modes if mode.width == 3840 and mode.height == 2160]
    return min(
        candidates,
        key=lambda mode: (mode.codec is None, abs(mode.fps - 30.0)),
        default=None,
    )


def select_resource_efficient_video_mode(modes: Sequence[VideoMode]) -> VideoMode:
    """Prefer an input that bounds USB and decode work for a loaded camera grid."""
    if not modes:
        raise MediaModeError("The camera reported no usable video modes.")
    return min(modes, key=_resource_efficient_video_mode_rank)


def select_preferred_audio_mode(modes: Sequence[AudioMode]) -> AudioMode:
    if not modes:
        raise MediaModeError("The microphone reported no usable audio modes.")

    def rank(mode: AudioMode) -> tuple[int, int, int, int]:
        exact = int(
            not (mode.sample_rate_hz == 48000 and mode.channels == 2 and mode.bits_per_sample == 16)
        )
        return (
            exact,
            abs(mode.sample_rate_hz - 48000),
            abs(mode.channels - 2),
            abs(mode.bits_per_sample - 16),
        )

    return min(modes, key=rank)


def _video_mode_rank(mode: VideoMode) -> tuple[int, int, float, int]:
    compressed = mode.codec is not None
    near_30 = abs(mode.fps - 30.0)
    if mode.width == 1920 and mode.height == 1080 and compressed and near_30 <= 0.05:
        tier = 0
    elif mode.width == 1920 and mode.height == 1080 and mode.fps >= 29.9:
        tier = 1
    elif mode.width == 1280 and mode.height == 720 and mode.fps >= 29.9:
        tier = 2
    elif mode.height >= 720 and mode.fps >= 24:
        tier = 3
    else:
        tier = 4
    target_pixels = 1920 * 1080
    pixels = mode.width * mode.height
    return (tier, abs(target_pixels - pixels), near_30, int(not compressed))


def _resource_efficient_video_mode_rank(mode: VideoMode) -> tuple[int, int, float, int]:
    compressed = mode.codec is not None
    near_30 = abs(mode.fps - 30.0)
    exact_720p = mode.width == 1280 and mode.height == 720
    within_hd = 1280 <= mode.width <= 1920 and 720 <= mode.height <= 1080
    usable_rate = mode.fps >= 24.0

    if exact_720p and compressed and near_30 <= 0.05:
        tier = 0
    elif compressed and within_hd and near_30 <= 0.05:
        tier = 1
    elif exact_720p and not compressed and near_30 <= 0.05:
        tier = 2
    elif exact_720p and compressed and usable_rate:
        tier = 3
    elif compressed and within_hd and usable_rate:
        tier = 4
    elif not compressed and within_hd and near_30 <= 0.05:
        tier = 5
    elif compressed and mode.height >= 720 and usable_rate:
        tier = 6
    elif mode.height >= 720 and usable_rate:
        tier = 7
    elif compressed:
        tier = 8
    else:
        tier = 9

    target_pixels = 1280 * 720
    pixels = mode.width * mode.height
    return (tier, abs(target_pixels - pixels), near_30, int(not compressed))


def _format_rate(value: float) -> str:
    return f"{value:.3f}".rstrip("0").rstrip(".")
