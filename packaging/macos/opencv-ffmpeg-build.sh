#!/usr/bin/env bash
# Run from the checksum-verified FFmpeg 7.1.1 source directory.
# Replacement shared libraries for the Mac OpenCV 5.0.0.93 wheel.
set -euo pipefail
[[ "$(uname -s)" == Darwin && "$(uname -m)" == arm64 ]] || exit 2
[[ $# == 1 && "$1" == /* && "$1" != *" "* && -f configure ]] || {
    echo "Usage (from FFmpeg 7.1.1 source): opencv-ffmpeg-build.sh /absolute/install/prefix" >&2
    exit 2
}
export PATH=/usr/bin:/bin:/usr/sbin:/sbin
./configure --prefix="$1" --disable-autodetect --disable-static --enable-shared \
    --disable-gpl --disable-nonfree --disable-version3 --disable-debug \
    --disable-doc --disable-programs --enable-videotoolbox --enable-audiotoolbox \
    --enable-avfoundation --enable-zlib --extra-cflags=-mmacosx-version-min=13.0 \
    --extra-ldflags=-mmacosx-version-min=13.0
make -j4
make install
