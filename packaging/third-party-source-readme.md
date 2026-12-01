# GazeCut third-party source

These source archives and build scripts accompany the signed Windows and Linux
GazeCut packages. Their exact application source commits and package archive
hashes are in `SOURCE_INDEX.json`. This bundle provides source and build
material for the FFmpeg, Qt, PySide and OpenCV components listed below. Other
components are identified in the packages' notices. GazeCut's own application
source is not part of this archive. See `SOURCE_INDEX.json` for each archive's URL,
byte count and SHA-256. The signed packages also carry their third-party
notices and GNU license texts in `licenses/`. The `notices/` directory adds
the CPython licence, an Apache 2.0 copy for FlatBuffers and the MediaPipe
face model, and the three official face model cards.

| Packaged component | Source and build material in this archive |
|---|---|
| Windows `bin/ffmpeg.exe` and `bin/ffprobe.exe` | `FFmpeg-1a748fe2cd43e3ead22fafb1b5b7d77f153898a8.tar.gz`, `FFmpeg-Builds-8267213e26c1031621e6e1210fe3aa4867214f6a.tar.gz`, and the pinned dependency and submodule archives listed in `SOURCE_INDEX.json`. The build recipe contains its AOM and aribb24 patches. |
| Windows OpenCV FFmpeg plugin `cv2/opencv_videoio_ffmpeg500_64.dll` | `ffmpeg-7.1.tar.xz`, `opencv-ffmpeg-build-scripts-06dc20ca.zip`, `opencv-plugin-a0a660fc.tar.gz`, `openh264-v2.5.0-8c7008ae.tar.gz`, `libvpx-v1.16.0-04def0a0.tar.gz`, and `libaom-3.14.1.tar.gz`. The scripts name the source tags and the Docker and MinGW build steps. |
| Linux Qt Multimedia FFmpeg shared libraries | `ffmpeg-7.1.3.tar.xz` and the Qt 6.11.1 sources below. |
| Linux OpenCV FFmpeg shared libraries | `ffmpeg-8.1.1.tar.xz`, `opencv-python-93.tar.gz`, `opencv-wheel-40738fb1.tar.gz`, and `opencv-contrib-wheel-755e5067.tar.gz`. The pinned wheel recipe contains its manylinux Dockerfile and FFmpeg configuration. |
| Windows and Linux Qt 6 / PySide6 / Shiboken6 | `qtbase-everywhere-src-6.11.1.tar.xz`, `qtsvg-everywhere-src-6.11.1.tar.xz`, `qtimageformats-everywhere-src-6.11.1.tar.xz`, `qtmultimedia-everywhere-src-6.11.1.tar.xz`, `qttranslations-everywhere-src-6.11.1.tar.xz`, and `pyside-setup-everywhere-src-6.11.1.tar.xz`. The corrected Linux payload also includes Qt Quick, Wayland Client and PDF libraries; their `qtdeclarative`, `qtwayland` and `qtwebengine` 6.11.1 source archives are here. Qt Virtual Keyboard is excluded from the corrected Linux package because it is GPLv3-only under open-source terms. |
| Linux OpenCV Qt 5 shared libraries | `qtbase-everywhere-opensource-src-5.15.19.tar.xz` and `opencv-python-93.tar.gz`. The pinned manylinux Dockerfile records the `QtOpenCVPython` namespace and Qt build configuration. |

The GazeCut application calls its Windows FFmpeg tools as separate programs.
They can be replaced as a matching pair in the installed `bin/` directory.
Qt and FFmpeg shared libraries are separate files in the installed application
tree. The matching upstream source and build scripts above are provided for
building modified versions. Use ABI-compatible versions and preserve the
names and locations expected by the Python extension modules. On Linux the
OpenCV wheel renames shared libraries during wheel repair, so its pinned
wheel build process is the starting point for a replacement.

The LGPL terms permit modification, replacement and reverse engineering
needed to debug changes to covered libraries. GazeCut's purchase terms do not
withdraw those rights. For help locating a packaged library, build material,
or the notices, email `support@gazecut.com`.

The Windows package has a separate FFmpeg 8.1.2-based BtbN build and an
OpenCV plugin built against FFmpeg 7.1. The Linux package has Qt Multimedia
FFmpeg 7.1.3 and OpenCV FFmpeg 8.1.1. Do not substitute one of these source
trees for another. The source index and this map identify the intended
component for each archive.
