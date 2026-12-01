#!/usr/bin/env bash

# Development media runtime with only Apple system-library dependencies.
# This is build provenance, not approval for customer redistribution.
set -euo pipefail

version=9.0.2
source_sha256=8c3850283eb25fa026482078a04051e0be17347b09ef81a0849bec15a96e002e
runtime_revision="$version-gazecut1"
prefix="${1:-$HOME/.local/share/gazecut-macos-media/$runtime_revision}"
script_dir="$(cd -- "$(dirname -- "${BASH_SOURCE[0]}")" && pwd)"
capture_patch="$script_dir/../packaging/macos/patches/ffmpeg-avfoundation-frame-consumption.patch"
patch_sha256=ce4b8ae9a3b96b2885346eba881698f49d4907a0512ef5d2624f7722b419b632
jobs="${GAZECUT_BUILD_JOBS:-4}"
if [[ $# -gt 1 || "$prefix" != /* || "$prefix" =~ [[:space:]] ]]; then
    echo "Usage: build-macos-ffmpeg.sh [absolute-install-prefix-without-spaces]" >&2
    exit 2
fi
if [[ "$(uname -s)" != Darwin || "$(uname -m)" != arm64 ]]; then
    echo "This media runtime must be built on Apple Silicon macOS." >&2
    exit 2
fi
if [[ ! "$jobs" =~ ^[1-9][0-9]?$ ]]; then
    echo "GAZECUT_BUILD_JOBS must be between 1 and 99." >&2
    exit 2
fi

# Do not accidentally discover package-manager codecs or link their libraries.
export PATH=/usr/bin:/bin:/usr/sbin:/sbin
xcrun --find clang >/dev/null
workspace="$(mktemp -d "${TMPDIR:-/tmp}/gazecut-ffmpeg.XXXXXX")"
trap 'rm -rf -- "$workspace"' EXIT
archive="$workspace/ffmpeg-$version.tar.xz"
curl --fail --location --retry 2 \
    "https://ffmpeg.org/releases/ffmpeg-$version.tar.xz" --output "$archive"
actual_sha256="$(shasum -a 256 "$archive" | cut -d' ' -f1)"
[[ "$actual_sha256" == "$source_sha256" ]] || {
    echo "FFmpeg source checksum does not match the reviewed pin." >&2
    exit 2
}
tar -xJf "$archive" -C "$workspace"
cd "$workspace/ffmpeg-$version"
[[ "$(shasum -a 256 "$capture_patch" | cut -d' ' -f1)" == "$patch_sha256" ]] || {
    echo "The AVFoundation capture patch does not match the reviewed pin." >&2
    exit 2
}
patch --batch --fuzz=0 -p1 < "$capture_patch"
./configure \
    --prefix="$prefix" \
    --disable-autodetect --disable-shared --enable-static \
    --disable-gpl --disable-nonfree --disable-debug --disable-doc --disable-ffplay \
    --enable-videotoolbox --enable-audiotoolbox --enable-avfoundation \
    --enable-zlib --enable-indev=avfoundation \
    --extra-cflags=-mmacosx-version-min=13.0 \
    --extra-ldflags=-mmacosx-version-min=13.0
make -j "$jobs"
make install
mkdir -p "$prefix/provenance"
cp "$archive" "$prefix/provenance/"
cp COPYING.LGPLv2.1 LICENSE.md ffbuild/config.log "$prefix/provenance/"
cp "$capture_patch" "$prefix/provenance/"
printf '%s  ffmpeg-%s.tar.xz\n' "$source_sha256" "$version" \
    > "$prefix/provenance/SHA256SUMS"
printf '%s  %s\n' "$patch_sha256" "$(basename "$capture_patch")" \
    >> "$prefix/provenance/SHA256SUMS"
"$prefix/bin/ffmpeg" -version
"$prefix/bin/ffprobe" -version
if ! "$prefix/bin/ffmpeg" -hide_banner -devices 2>&1 | \
    awk '$1 ~ /D/ && $2 == "avfoundation" { found=1 } END { exit !found }'; then
    echo "The native runtime is missing AVFoundation capture." >&2
    exit 2
fi
otool -L "$prefix/bin/ffmpeg" "$prefix/bin/ffprobe"
echo "Native development media runtime: $prefix/bin"
echo "Use this directory first on PATH when running build-macos-package.sh."
