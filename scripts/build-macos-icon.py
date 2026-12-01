from __future__ import annotations

import argparse
import hashlib
import io
from pathlib import Path

from PIL import Image

REPOSITORY_ROOT = Path(__file__).resolve().parents[1]
SOURCE_ICON = REPOSITORY_ROOT / "src" / "gazecut" / "resources" / "gazecut-icon.png"
MACOS_ICON = REPOSITORY_ROOT / "src" / "gazecut" / "resources" / "gazecut.icns"
REQUIRED_REPRESENTATIONS = frozenset(
    {
        (512, 512, 2),
        (512, 512, 1),
        (256, 256, 2),
        (256, 256, 1),
        (128, 128, 2),
        (128, 128, 1),
        (32, 32, 2),
        (16, 16, 2),
    }
)


def build_parser() -> argparse.ArgumentParser:
    parser = argparse.ArgumentParser(
        description="Build or verify GazeCut's Mac icon from the product PNG."
    )
    parser.add_argument(
        "--check",
        action="store_true",
        help="verify the checked-in ICNS without replacing it",
    )
    return parser


def main() -> int:
    args = build_parser().parse_args()
    rendered = _render_icon()
    _validate_icon(rendered)
    if args.check:
        if not MACOS_ICON.is_file():
            raise SystemExit("The checked-in Mac icon is missing.")
        checked_in = MACOS_ICON.read_bytes()
        _validate_icon(checked_in)
        if _representation_digests(checked_in) != _representation_digests(rendered):
            raise SystemExit("The checked-in Mac icon pixels do not match gazecut-icon.png.")
        print(f"GazeCut Mac icon is current: {MACOS_ICON}")
        return 0
    MACOS_ICON.write_bytes(rendered)
    MACOS_ICON.chmod(0o644)
    print(f"Built GazeCut Mac icon: {MACOS_ICON}")
    return 0


def _render_icon() -> bytes:
    with Image.open(SOURCE_ICON) as source:
        if source.width != source.height or source.width < 1024:
            raise ValueError("The GazeCut product icon must be square and at least 1024 pixels.")
        rgba = source.convert("RGBA")
        output = io.BytesIO()
        rgba.save(output, format="ICNS")
    return output.getvalue()


def _validate_icon(payload: bytes) -> None:
    with Image.open(io.BytesIO(payload)) as icon:
        representations = frozenset(icon.info.get("sizes", ()))
        if icon.format != "ICNS" or not REQUIRED_REPRESENTATIONS.issubset(representations):
            raise ValueError("The generated Mac icon is missing required representations.")


def _representation_digests(payload: bytes) -> dict[tuple[int, int, int], str]:
    with Image.open(io.BytesIO(payload)) as icon:
        icns_reader = getattr(icon, "icns", None)
        if icns_reader is None:
            raise ValueError("The Mac icon has no readable ICNS representation table.")
        digests = {}
        for representation in sorted(REQUIRED_REPRESENTATIONS):
            image = icns_reader.getimage(representation).convert("RGBA")
            expected_size = (
                representation[0] * representation[2],
                representation[1] * representation[2],
            )
            if image.size != expected_size:
                raise ValueError("The Mac icon contains an invalid representation size.")
            digests[representation] = hashlib.sha256(image.tobytes()).hexdigest()
        return digests


if __name__ == "__main__":
    raise SystemExit(main())
