"""Compatibility imports for the Windows DirectShow media backend.

Shared code imports platform-neutral models from :mod:`gazecut.media.devices`.
The implementation remains importable here so existing Windows fixture contracts
keep their stable entry points while the desktop migrates to the backend protocol.
"""

from gazecut.media.devices import (
    AudioMode,
    CameraInput,
    DeviceModeCatalog,
    MicrophoneInput,
    PhysicalInputSelection,
    VideoMode,
    select_preferred_audio_mode,
    select_preferred_video_mode,
    select_resource_efficient_video_mode,
)
from gazecut.media.windows_media import (
    DirectShowDevice,
    DirectShowModeError,
    WindowsMediaBackend,
    directshow_input_arguments,
    parse_audio_modes,
    parse_directshow_devices,
    parse_video_modes,
    probe_directshow_modes,
)

__all__ = [
    "AudioMode",
    "CameraInput",
    "DeviceModeCatalog",
    "DirectShowDevice",
    "DirectShowModeError",
    "MicrophoneInput",
    "PhysicalInputSelection",
    "VideoMode",
    "WindowsMediaBackend",
    "directshow_input_arguments",
    "parse_audio_modes",
    "parse_directshow_devices",
    "parse_video_modes",
    "probe_directshow_modes",
    "select_preferred_audio_mode",
    "select_preferred_video_mode",
    "select_resource_efficient_video_mode",
]
