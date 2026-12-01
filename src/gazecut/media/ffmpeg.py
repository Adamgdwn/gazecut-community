from __future__ import annotations

import os
import re
import shutil
import subprocess
from collections.abc import Callable, Mapping, Sequence
from dataclasses import asdict, dataclass, replace
from pathlib import Path

from gazecut.runtime_paths import runtime_root

REQUIRED_FILTERS = frozenset(
    {
        "anullsink",
        "color",
        "crop",
        "format",
        "fps",
        "pad",
        "realtime",
        "scale",
        "sendcmd",
        "smptebars",
        "split",
        "testsrc",
        "testsrc2",
        "xstack",
    }
)
H264_ENCODER_PREFERENCE = (
    "h264_nvenc",
    "h264_qsv",
    "h264_amf",
    "h264_videotoolbox",
    "libx264",
    "libopenh264",
)

_DEVICE_LISTING_PATTERN = re.compile(
    r"^\s*(?P<demux>[D.])(?P<mux>[E.])?\s+(?P<names>[A-Za-z0-9_,]+)\s+",
    re.MULTILINE,
)
_FILTER_LISTING_PATTERN = re.compile(
    r"^\s*[TSC.]{2,3}\s+(?P<name>[A-Za-z0-9_]+)\s+",
    re.MULTILINE,
)
_ENCODER_LISTING_PATTERN = re.compile(
    r"^\s*[VAS.][F.][S.][X.][B.][D.]\s+(?P<name>[A-Za-z0-9_]+)\s+",
    re.MULTILINE,
)
_VERSION_PATTERN = re.compile(r"^(?:ffmpeg|ffprobe) version (?P<version>\S+)")


class FfmpegNotFoundError(RuntimeError):
    """Raised when a matching FFmpeg and FFprobe pair cannot be located."""


@dataclass(frozen=True)
class FfmpegExecutables:
    ffmpeg: Path
    ffprobe: Path
    source: str


@dataclass(frozen=True)
class CapabilityReport:
    dshow_available: bool
    available_filters: tuple[str, ...]
    missing_filters: tuple[str, ...]
    available_h264_encoders: tuple[str, ...]
    tested_h264_encoders: tuple[str, ...]
    h264_encoder_test_failures: tuple[str, ...]
    selected_h264_encoder: str | None
    aac_available: bool
    available_input_formats: tuple[str, ...] = ()
    srt_available: bool = False
    available_input_protocols: tuple[str, ...] = ()
    available_output_protocols: tuple[str, ...] = ()

    @property
    def ready(self) -> bool:
        return (
            self.dshow_available
            and not self.missing_filters
            and self.selected_h264_encoder is not None
            and self.aac_available
        )

    @property
    def synthetic_ready(self) -> bool:
        return (
            not self.missing_filters
            and self.selected_h264_encoder is not None
            and self.aac_available
        )

    @property
    def problems(self) -> tuple[str, ...]:
        return self._problems(require_directshow=True)

    @property
    def synthetic_problems(self) -> tuple[str, ...]:
        return self._problems(require_directshow=False)

    def _problems(self, *, require_directshow: bool) -> tuple[str, ...]:
        problems: list[str] = []
        if require_directshow and not self.dshow_available:
            problems.append("FFmpeg does not expose the DirectShow (dshow) input.")
        if self.missing_filters:
            problems.append(f"Missing required filters: {', '.join(self.missing_filters)}.")
        if self.selected_h264_encoder is None:
            if self.available_h264_encoders:
                problems.append(
                    "Every listed H.264 encoder failed its synthetic encode test: "
                    f"{', '.join(self.available_h264_encoders)}."
                )
            else:
                problems.append(
                    f"No supported H.264 encoder was found ({', '.join(H264_ENCODER_PREFERENCE)})."
                )
        if not self.aac_available:
            problems.append("The AAC audio encoder is unavailable.")
        return tuple(problems)


@dataclass(frozen=True)
class CommandResult:
    returncode: int
    stdout: str
    stderr: str

    @property
    def combined_output(self) -> str:
        return "\n".join(part for part in (self.stdout, self.stderr) if part)


CommandRunner = Callable[[Sequence[str], float], CommandResult]


@dataclass(frozen=True)
class DoctorReport:
    executables: FfmpegExecutables
    ffmpeg_version: str
    ffprobe_version: str
    capabilities: CapabilityReport
    errors: tuple[str, ...]
    warnings: tuple[str, ...]

    @property
    def ready(self) -> bool:
        return self.capabilities.ready and not self.errors

    @property
    def problems(self) -> tuple[str, ...]:
        return self.errors + self.capabilities.problems

    @property
    def synthetic_ready(self) -> bool:
        return self.capabilities.synthetic_ready and not self.errors

    @property
    def synthetic_problems(self) -> tuple[str, ...]:
        return self.errors + self.capabilities.synthetic_problems

    def to_dict(self) -> dict[str, object]:
        return {
            "ready": self.ready,
            "executables": {
                "ffmpeg": str(self.executables.ffmpeg),
                "ffprobe": str(self.executables.ffprobe),
                "source": self.executables.source,
            },
            "versions": {
                "ffmpeg": self.ffmpeg_version,
                "ffprobe": self.ffprobe_version,
            },
            "capabilities": {
                **asdict(self.capabilities),
                "ready": self.capabilities.ready,
            },
            "problems": list(self.problems),
            "warnings": list(self.warnings),
        }


def locate_ffmpeg(
    explicit_directory: Path | None = None,
    *,
    environment: Mapping[str, str] | None = None,
    repository_root: Path | None = None,
) -> FfmpegExecutables:
    """Locate a paired FFmpeg/FFprobe installation in deterministic priority order."""
    environment = os.environ if environment is None else environment
    repository_root = runtime_root() if repository_root is None else repository_root

    directory_candidates: list[tuple[str, Path]] = []
    if explicit_directory is not None:
        directory_candidates.append(("command line", explicit_directory))

    configured_directory = environment.get("GAZECUT_FFMPEG_DIR")
    if configured_directory:
        directory_candidates.append(("GAZECUT_FFMPEG_DIR", Path(configured_directory)))

    directory_candidates.append(("repository bin", repository_root / "bin"))

    checked: list[str] = []
    for source, directory in directory_candidates:
        pair = _pair_from_directory(directory)
        checked.append(str(directory.resolve(strict=False)))
        if pair is not None:
            return FfmpegExecutables(*pair, source=source)

    ffmpeg_path = shutil.which("ffmpeg", path=environment.get("PATH", ""))
    ffprobe_path = shutil.which("ffprobe", path=environment.get("PATH", ""))
    if ffmpeg_path and ffprobe_path:
        return FfmpegExecutables(Path(ffmpeg_path), Path(ffprobe_path), "PATH")

    checked.append("PATH")
    raise FfmpegNotFoundError(
        "A matching FFmpeg and FFprobe pair was not found. "
        "Place both executables in the repository bin directory, set "
        "GAZECUT_FFMPEG_DIR, or add them to PATH. Checked: " + ", ".join(checked)
    )


def _pair_from_directory(directory: Path) -> tuple[Path, Path] | None:
    name_pairs = (("ffmpeg.exe", "ffprobe.exe"), ("ffmpeg", "ffprobe"))
    for ffmpeg_name, ffprobe_name in name_pairs:
        ffmpeg_path = directory / ffmpeg_name
        ffprobe_path = directory / ffprobe_name
        if ffmpeg_path.is_file() and ffprobe_path.is_file():
            return ffmpeg_path.resolve(), ffprobe_path.resolve()
    return None


def run_command(arguments: Sequence[str], timeout_seconds: float) -> CommandResult:
    """Run one bounded media command without shell interpolation."""
    creation_flags = subprocess.CREATE_NO_WINDOW if os.name == "nt" else 0
    completed = subprocess.run(
        list(arguments),
        capture_output=True,
        check=False,
        creationflags=creation_flags,
        encoding="utf-8",
        errors="replace",
        shell=False,
        text=True,
        timeout=timeout_seconds,
    )
    return CommandResult(completed.returncode, completed.stdout, completed.stderr)


def parse_capabilities(
    devices_output: str,
    filters_output: str,
    encoders_output: str,
    protocols_output: str = "",
) -> CapabilityReport:
    device_names = {
        name
        for match in _DEVICE_LISTING_PATTERN.finditer(devices_output)
        if match.group("demux") == "D"
        for name in match.group("names").split(",")
    }
    filter_names = set(_FILTER_LISTING_PATTERN.findall(filters_output))
    encoder_names = set(_ENCODER_LISTING_PATTERN.findall(encoders_output))
    input_protocols, output_protocols = _parse_protocols(protocols_output)

    available_h264_encoders = tuple(
        encoder for encoder in H264_ENCODER_PREFERENCE if encoder in encoder_names
    )
    available_filters = tuple(sorted(REQUIRED_FILTERS & filter_names))
    missing_filters = tuple(sorted(REQUIRED_FILTERS - filter_names))

    return CapabilityReport(
        dshow_available="dshow" in device_names,
        available_filters=available_filters,
        missing_filters=missing_filters,
        available_h264_encoders=available_h264_encoders,
        tested_h264_encoders=(),
        h264_encoder_test_failures=(),
        selected_h264_encoder=None,
        aac_available="aac" in encoder_names,
        available_input_formats=tuple(sorted(device_names)),
        srt_available="srt" in input_protocols and "srt" in output_protocols,
        available_input_protocols=tuple(sorted(input_protocols)),
        available_output_protocols=tuple(sorted(output_protocols)),
    )


def probe_ffmpeg(
    executables: FfmpegExecutables,
    *,
    runner: CommandRunner = run_command,
    timeout_seconds: float = 20.0,
) -> DoctorReport:
    """Probe the executable pair and return diagnostics without recording media."""
    errors: list[str] = []
    warnings: list[str] = []

    ffmpeg_version = _version_line(
        _run_probe(
            "FFmpeg version",
            [str(executables.ffmpeg), "-hide_banner", "-version"],
            runner,
            timeout_seconds,
            errors,
        )
    )
    ffprobe_version = _version_line(
        _run_probe(
            "FFprobe version",
            [str(executables.ffprobe), "-hide_banner", "-version"],
            runner,
            timeout_seconds,
            errors,
        )
    )
    ffmpeg_version_id = _version_id(ffmpeg_version)
    ffprobe_version_id = _version_id(ffprobe_version)
    if (
        ffmpeg_version_id is not None
        and ffprobe_version_id is not None
        and ffmpeg_version_id != ffprobe_version_id
    ):
        errors.append(
            "FFmpeg and FFprobe versions do not match: "
            f"{ffmpeg_version_id} != {ffprobe_version_id}."
        )
    devices_output = _run_probe(
        "FFmpeg device list",
        [str(executables.ffmpeg), "-hide_banner", "-devices"],
        runner,
        timeout_seconds,
        errors,
    )
    filters_output = _run_probe(
        "FFmpeg filter list",
        [str(executables.ffmpeg), "-hide_banner", "-filters"],
        runner,
        timeout_seconds,
        errors,
    )
    encoders_output = _run_probe(
        "FFmpeg encoder list",
        [str(executables.ffmpeg), "-hide_banner", "-encoders"],
        runner,
        timeout_seconds,
        errors,
    )
    optional_protocol_errors: list[str] = []
    protocols_output = _run_probe(
        "FFmpeg protocol probe",
        [str(executables.ffmpeg), "-hide_banner", "-protocols"],
        runner,
        timeout_seconds,
        optional_protocol_errors,
    )
    warnings.extend(f"optional {error}" for error in optional_protocol_errors)
    if optional_protocol_errors:
        protocols_output = ""
    capabilities = parse_capabilities(
        devices_output,
        filters_output,
        encoders_output,
        protocols_output,
    )
    selected_encoder, tested_encoders, encoder_failures = _select_h264_encoder(
        executables.ffmpeg,
        capabilities.available_h264_encoders,
        runner,
        timeout_seconds,
    )
    capabilities = replace(
        capabilities,
        tested_h264_encoders=tested_encoders,
        h264_encoder_test_failures=encoder_failures,
        selected_h264_encoder=selected_encoder,
    )
    warnings.extend(f"H.264 encoder test failed: {failure}" for failure in encoder_failures)

    return DoctorReport(
        executables=executables,
        ffmpeg_version=ffmpeg_version,
        ffprobe_version=ffprobe_version,
        capabilities=capabilities,
        errors=tuple(errors),
        warnings=tuple(warnings),
    )


def _select_h264_encoder(
    ffmpeg: Path,
    available_encoders: Sequence[str],
    runner: CommandRunner,
    timeout_seconds: float,
) -> tuple[str | None, tuple[str, ...], tuple[str, ...]]:
    tested: list[str] = []
    failures: list[str] = []

    for encoder in available_encoders:
        tested.append(encoder)
        arguments = [
            str(ffmpeg),
            "-hide_banner",
            "-loglevel",
            "error",
            "-f",
            "lavfi",
            "-i",
            "testsrc2=size=320x180:rate=30:duration=0.25",
            "-frames:v",
            "1",
            "-an",
            "-c:v",
            encoder,
            "-f",
            "null",
            "-",
        ]
        try:
            result = runner(arguments, timeout_seconds)
        except (OSError, subprocess.SubprocessError) as exc:
            failures.append(f"{encoder}: could not run ({exc})")
            continue

        if result.returncode == 0:
            return encoder, tuple(tested), tuple(failures)

        detail = _first_nonempty_line(result.combined_output)
        failures.append(f"{encoder}: {detail}")

    return None, tuple(tested), tuple(failures)


def _run_probe(
    label: str,
    arguments: Sequence[str],
    runner: CommandRunner,
    timeout_seconds: float,
    errors: list[str],
) -> str:
    try:
        result = runner(arguments, timeout_seconds)
    except (OSError, subprocess.SubprocessError) as exc:
        errors.append(f"{label} could not run: {exc}")
        return ""

    if result.returncode != 0:
        detail = _last_nonempty_line(result.combined_output)
        errors.append(f"{label} failed with exit code {result.returncode}: {detail}")
    return result.combined_output


def _version_line(output: str) -> str:
    return next((line.strip() for line in output.splitlines() if line.strip()), "unknown")


def _parse_protocols(output: str) -> tuple[set[str], set[str]]:
    input_protocols: set[str] = set()
    output_protocols: set[str] = set()
    current: set[str] | None = None

    for line in output.splitlines():
        value = line.strip()
        if value == "Input:":
            current = input_protocols
            continue
        if value == "Output:":
            current = output_protocols
            continue
        if current is not None and re.fullmatch(r"[A-Za-z0-9+_.-]+", value):
            current.add(value)

    return input_protocols, output_protocols


def _version_id(version_line: str) -> str | None:
    match = _VERSION_PATTERN.match(version_line)
    return match.group("version") if match else None


def _last_nonempty_line(output: str) -> str:
    lines = [line.strip() for line in output.splitlines() if line.strip()]
    return lines[-1] if lines else "no diagnostic output"


def _first_nonempty_line(output: str) -> str:
    lines = [line.strip() for line in output.splitlines() if line.strip()]
    return lines[0] if lines else "no diagnostic output"
