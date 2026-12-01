# GazeCut Mac beta: third-party source and build material

This packet accompanies the exact Apple Silicon DMG identified in SOURCE_INDEX.json.
The source archives have retained SHA-256 pins. GazeCut's proprietary application
source is not included. Application licence terms do not restrict the modification,
replacement or reverse engineering needed to debug changes to LGPL libraries.

- GazeCut's separate FFmpeg and FFprobe tools use FFmpeg 9.0.2, LGPL 2.1 or later,
  with the included AVFoundation frame-consumption patch. The included
  build-macos-ffmpeg.sh is the native recipe. GPL/nonfree and autodetection are
  disabled. Replace the tools as a matching pair inside Contents/Frameworks/bin.
- The OpenCV 5.0.0.93 Mac wheel originally bundled a GPL-enabled Homebrew FFmpeg.
  That runtime is replaced in this package with ABI-matched FFmpeg 7.1.1 shared
  libraries, built with GPL/nonfree disabled. The source, opencv-ffmpeg-build.sh,
  preparation script and OpenCV-FFmpeg-modifications.json explain the replacement.
  Run the recipe from extracted FFmpeg source on Apple Silicon, then prepare an
  isolated copy of the original OpenCV wheel. The wheel build sources are included.
- The packaged Qt frameworks (Core, Gui, Widgets, Network, DBus, Svg), image
  plugins and PySide6/Shiboken6 use 6.11.1. Qt base, SVG, image formats,
  translations and PySide setup sources are included. Qt remains dynamically
  linked and replaceable. Preserve framework structure and ABI-compatible names
  under Contents/Frameworks/PySide6. Qt source archives contain their own build
  instructions and third-party notices. No Qt Virtual Keyboard is included.
- Wheel notices, model notices, CPython and GNU licence texts are in notices/.
  The application carries the same notice set. The runtime inspection report
  records native payload and excludes private media and external dependencies.

Modified libraries invalidate the original bundle signatures and notarization.
Replacement rights remain available. Do not disable system security to run a modified app;
contact support for help preparing a replacement build or finding a library.

Contact Adam: support@gazecut.com. Do not send passwords, licence files or media.
