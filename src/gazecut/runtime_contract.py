from __future__ import annotations

import hashlib
import json
from typing import Final

BUILD_MANIFEST_SCHEMA_VERSION: Final = 2
RUNTIME_CONTRACT_SCHEMA_VERSION: Final = 1
APPLICATION_ENTRYPOINT: Final = "gazecut.__main__"

# These are user-visible capabilities implemented by the shared application
# layer. Platform media discovery and process mechanics may differ, but a
# Windows or Linux distribution cannot claim parity unless its packaged
# self-test reports this exact contract.
CROSS_PLATFORM_RUNTIME_FEATURES: Final = (
    "local_device_discovery_and_selection",
    "automatic_capture_timeline_synchronization",
    "live_multicamera_preview",
    "named_video_recording",
    "pause_resume_with_pause_removal",
    "gaze_direction_observation",
    "deferred_automatic_edit",
    "final_video_playback",
    "same_session_repeat_recording",
    "source_media_preservation",
    "offline_transcription",
    "local_only_recording_and_directing",
)


def runtime_contract_payload() -> dict[str, object]:
    return {
        "schema_version": RUNTIME_CONTRACT_SCHEMA_VERSION,
        "entrypoint": APPLICATION_ENTRYPOINT,
        "features": list(CROSS_PLATFORM_RUNTIME_FEATURES),
    }


def runtime_contract_sha256() -> str:
    rendered = json.dumps(
        runtime_contract_payload(),
        ensure_ascii=True,
        separators=(",", ":"),
        sort_keys=True,
    ).encode("ascii")
    return hashlib.sha256(rendered).hexdigest()
