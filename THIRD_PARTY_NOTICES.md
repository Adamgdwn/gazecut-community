# Third-Party Notices

Last Updated: 2026-09-20

Status: development inventory; distribution review required

This inventory records dependencies used by the current GazeCut development
slice. It is not a commercial-distribution approval or a substitute for the
license texts that must accompany a packaged release.

## RootEncoder Android encoder, library, and RTMP modules

- Version: `2.8.0`; upstream tag commit
  `073be1db0b7bd69764f9f30e182b7dae4f32cc38`
- Source: https://github.com/pedroSG94/RootEncoder
- Reported license: Apache License 2.0
- Exact modules, artifact hashes, source audit, and approval boundary:
  `third_party/rootencoder/android-2.8.0.json`
- Use: experimental Android H.264 encoding and RTMP transport over the fixed
  local W3 development bridge behind GazeCut-owned Camera Link interfaces

Only the `encoder`, non-transitive `library`, `rtmp`, and required `common`
modules are selected. SRT and WHIP artifacts are excluded. The selected modules
add no native library to the APK. Their core manifests add no Android
permissions; GazeCut owns and tests the application permission allowlist.
BouncyCastle resolved by the Android lint/build tool is not an application
runtime dependency.

This dependency is approved only for the internal W3 transport spike. External
or store redistribution remains on hold pending complete transitive license,
notice, security, and packaged-artifact review.

## FFmpeg

- Pinned Windows build: `n8.1.2-50-g1a748fe2cd-20260831`
- Source/provider and immutable asset details:
  `third_party/ffmpeg/windows-x64.json`
- Reported license: GNU Lesser General Public License version 3 or later
- Build-policy checks: `--enable-version3` and `--enable-libopenh264` are
  required; GPL and nonfree flags, `libx264`, and `libx265` are forbidden by
  the development installer
- Use: local media diagnostics and synthetic preview

Redistribution remains on hold pending review of the exact build configuration,
source-offer obligations, notices, and bundled license text.
The Windows build script now copies `licenses/LGPL-3.0.txt` and
`licenses/GPL-3.0.txt` from GNU alongside the binary's own `-L` notice.
These texts do not provide the exact corresponding FFmpeg source or its
transitive component source and notices.

The first Linux candidate does not bundle `ffmpeg` or `ffprobe`. It requires the
supported host's system pair plus `pactl`; the reviewed Pop!_OS/Ubuntu 24.04
baseline and capability contract are recorded in
`third_party/ffmpeg/linux-system.json`. MediaPipe/OpenCV wheels do carry their
own multimedia shared libraries, which remain part of the transitive
redistribution review and are not represented as the system FFmpeg executable.

## Cisco OpenH264

- Build-recipe-pinned component revision:
  `98bc7cbbeb7381c94ef8f9a5d158327abbf6b8b9`
- Source: https://github.com/cisco/openh264
- Integration provenance: the exact BtbN release tag recorded in
  `third_party/ffmpeg/windows-x64.json` enables the statically linked library;
  its `scripts.d/50-openh264.sh` pins the revision above
- Reported license: BSD 2-Clause
- License text: `third_party/licenses/openh264.txt`, copied into the Windows
  package as `licenses/OpenH264-LICENSE.txt`
- Use: software H.264 fallback when NVENC, Quick Sync, and AMF are unavailable

This package-owned fallback prevents the Windows build from depending on a
tester having a supported GPU encoder. Redistribution remains within the same
held third-party review as the containing FFmpeg binary.

## Qt for Python / PySide6 Essentials and Linux Addons

- Packages: PySide6 Essentials 6.11.1, the Linux-only PySide6 Addons 6.11.1
  wheel, and matching shiboken6
- Project: Qt for Python
- Sources: https://pypi.org/project/PySide6-Essentials/ and
  https://pypi.org/project/PySide6-Addons/
- Exact Linux wheel hashes and selected-module boundary:
  `third_party/pyside6/linux-x86_64.json`
- Licensing option selected for GazeCut development: LGPL version 3
- Use: native Qt Widgets desktop application, BGR24 preview display, and the
  Linux Qt Multimedia XDG ScreenCast/PipeWire adapter

The Essentials distribution provides the required PySide6 QtCore, QtGui, and
QtWidgets namespace. Linux additionally imports only the Addons
`PySide6.QtMultimedia` module for native Wayland screen consent and transient
frames. The Addons wheel carries Qt's FFmpeg multimedia backend; the observed
runtime reports FFmpeg 7.1.3 under LGPL 2.1-or-later and the exact library names
are recorded in the Linux PySide6 manifest.
The held Windows frozen folder also contains QtDBus, QtNetwork, QtSvg and
plugins. Review the actual final native payload rather than treating imports
as a complete redistribution inventory.

The packaged application must preserve dynamic-linking and relinking rights,
include the applicable LGPL and Qt notices, document modifications if any, and
receive a dedicated Qt and bundled-FFmpeg packaging/license/source review
before distribution.
Both Windows and Linux build scripts now copy the GNU LGPL 3.0 and GPL 3.0
texts. They also copy LGPL 2.1 for the observed Linux Qt Multimedia FFmpeg
backend. Final package contents remain to be checked.
The installed PySide6/Shiboken wheels provide only a commercial-license text;
the separately bundled GNU texts do not establish Qt's full source, notice or
relinking obligations.

## pytest-qt

- Package: pytest-qt 4.5.0
- Source: https://pypi.org/project/pytest-qt/
- License: MIT
- Use: desktop UI and lifecycle tests only

## MediaPipe Face Landmarker

- Package: MediaPipe 0.10.32
- Package source, exact Windows wheel hash, privacy selection, and rejected
  versions: `third_party/mediapipe/windows-x64.json`
- Exact Linux x86_64 wheel hash and local-only/privacy gate:
  `third_party/mediapipe/linux-x86_64.json`
- Exact Apple Silicon wheel hash and complete macOS 13+ transitive environment:
  `requirements-macos-lock.txt`; Mac binary/privacy runtime audit not yet run
- Project: https://github.com/google-ai-edge/mediapipe
- Package release: https://pypi.org/project/mediapipe/0.10.32/
- Reported package license: Apache License 2.0
- Use: on-device face landmarks and facial transformation matrices

MediaPipe 0.10.35 and 1.0.0 are not approved for GazeCut because their Windows
binary contains a Clearcut uploader and Google logging endpoint. Version
0.10.32 is pinned because its binary and runtime gates contain no such uploader,
initialize correctly on Windows, have valid wheel metadata, and pass the
dependency vulnerability scan.

The official model bundle is downloaded from Google's MediaPipe model storage,
not committed, and verified against
`third_party/mediapipe/face-landmarker.json`. The official Face Landmarker page
identifies the bundle's Face Detector, Face Mesh V2, and Blendshape models, and
each linked official component model card reports Apache License 2.0. Retain
those model cards and the Apache 2.0 license text as release evidence. Final
bundled-notice and human license review remain required before external
redistribution.

## NumPy

- Package: NumPy 2.4.6
- Source: https://pypi.org/project/numpy/2.4.6/
- License: BSD 3-Clause
- Use: RGB frame arrays and the isolated pose-vector matrix operation

## MediaPipe transitive Python packages

These exact versions are locked because the official MediaPipe wheel declares
them, directly or transitively. GazeCut does not use OpenCV or matplotlib as an
application API.

| Package | Version | Reported license |
|---|---:|---|
| absl-py | 2.5.0 | Apache-2.0 |
| cffi | 2.1.0 | MIT |
| contourpy | 1.3.3 | BSD-3-Clause |
| cycler | 0.12.1 | BSD-3-Clause |
| flatbuffers | 25.12.19 | Apache-2.0 |
| fonttools | 4.63.0 | MIT |
| kiwisolver | 1.5.0 | BSD-3-Clause |
| matplotlib | 3.11.1 | PSF-based Matplotlib license |
| opencv-contrib-python | 5.0.0.93 | Apache-2.0 |
| Pillow | 12.3.0 | MIT-CMU |
| pycparser | 3.0 | BSD-3-Clause |
| pyparsing | 3.3.2 | MIT |
| PyYAML | 6.0.3 | MIT |
| python-dateutil | 2.9.0.post0 | Apache-2.0 or BSD-3-Clause |
| six | 1.17.0 | MIT |
| sounddevice | 0.5.5 | MIT |
| typing-extensions | 4.16.0 | PSF-2.0 |

The packaged release must include the applicable license texts and notices and
receive a complete transitive redistribution review.

## OpenAI Whisper local transcription runtime

- Package: openai-whisper 20250625
- Source: https://github.com/openai/whisper
- Reported license: MIT
- Use: local audio transcription shared by every AI description provider
- Bundled model: OpenAI Whisper `base`, 145,262,807 bytes
- Model provenance: `third_party/openai-whisper/base-model.json`

GazeCut calls provider APIs with its built-in HTTP client. OpenAI, Anthropic,
OpenRouter, Ollama, and custom OpenAI-compatible choices therefore do not need
separate Python SDKs. They all use the same local Whisper transcript. The
default model is installed with a pinned SHA-256 during development bootstrap
and included in native packages, so the customer path requires no model download
on first use. The platform dependency locks also pin the following Whisper
runtime packages:

| Package | Windows/Linux version | macOS version | Reported license |
|---|---:|---:|---|
| PyTorch | 2.14.0 CPU | 2.11.0 | BSD-3-Clause |
| numba | 0.67.0 | 0.67.0 | BSD-2-Clause |
| llvmlite | 0.49.0 | 0.49.0 | BSD-2-Clause |
| tiktoken | 0.14.0 | 0.14.0 | MIT |
| regex | 2026.9.3 | 2026.9.3 | Apache-2.0 and CNRI-Python |
| more-itertools | 11.1.0 | 11.1.0 | MIT |
| tqdm | 4.70.0 | 4.70.0 | MPL-2.0 and MIT |
| filelock | 3.32.5 | 3.32.5 | Unlicense |
| fsspec | 2026.7.0 | 2026.7.0 | BSD-3-Clause |
| Jinja2 | 3.1.6 | 3.1.6 | BSD-3-Clause |
| MarkupSafe | 3.0.3 | 3.0.3 | BSD-3-Clause |
| NetworkX | 3.6.1 | 3.6.1 | BSD-3-Clause |
| SymPy | 1.14.0 | 1.14.0 | BSD-3-Clause |
| mpmath | 1.3.0 | 1.3.0 | BSD-3-Clause |
| Triton | 3.8.0 | Not applicable | MIT |

The Linux environment installs Triton because it is declared by Whisper, but
the CPU-only packaged runtime excludes it because GazeCut does not execute the
CUDA path. Exact package metadata and license files are copied into the Windows
bundle. External redistribution remains held for the existing complete
third-party review, including this newly bundled runtime.

## PyInstaller

- Package: PyInstaller 6.21.0
- Exact Windows wheel and build-tool dependency hashes:
  `third_party/pyinstaller/windows-x64.json`
- Exact Linux x86_64 wheel and build-tool dependency hashes:
  `third_party/pyinstaller/linux-x86_64.json`
- Exact Apple Silicon/universal build-tool wheel hashes:
  `requirements-macos-lock.txt`
- Source and documentation: https://pyinstaller.org/
- Reported license: GPL version 2 or later with the PyInstaller bootloader
  exception; selected files are Apache 2.0
- Use: build-time creation of Windows and Linux one-folder executable bundles

The bootloader exception permits distribution of the generated application
under the application's chosen license, subject to the licenses of every
bundled dependency. GazeCut does not modify PyInstaller. The internal package
includes the wheel-supplied license/metadata files collected by
`scripts/build.ps1`.

The Mac build dependency set additionally includes `macholib` 1.16.4, reported
under the MIT license. It is locked for development proof only; no Mac bundle
has been built or approved for distribution.

## Native provider credential storage

September 20: cryptography 50.0.1 is also a direct desktop dependency for
Ed25519 offline licence verification on Windows and macOS. The existing Linux
version/hash is reused unchanged. Windows and Apple Silicon pins are added;
native cryptography/OpenSSL metadata, licences and package-size checks remain
part of the held release review. No custom cryptographic implementation is used.

T4 adds keyring 25.7.0 (MIT), jaraco.classes 3.4.0 (MIT), jaraco.context
6.1.2 (MIT), and jaraco.functools 4.6.0 (MIT). Linux additionally uses
SecretStorage 3.5.0 (BSD-3-Clause), Jeepney 0.9.0 (MIT), and cryptography
50.0.1 (Apache-2.0 OR BSD-3-Clause, with bundled component notices).
Existing more-itertools, cffi and pycparser dependencies are reused; Windows
reuses pywin32-ctypes. These additions use the platform credential APIs and do
not add a hosted service. Python 3.12 wheel versions are pinned in the platform
locks, with exact wheel hashes on Linux/Mac. Package specs include the added
wheel metadata/license directories. Native bundle license and dependency
inspection remains a release gate, including cryptography's bundled OpenSSL.

Upstream: [keyring](https://github.com/jaraco/keyring),
[SecretStorage](https://github.com/mitya57/secretstorage),
[Jeepney](https://gitlab.com/takluyver/jeepney),
[cryptography](https://github.com/pyca/cryptography).
The [T4 decision](docs/2026-09-05%20-%20T4%20credential%20storage%20evidence.md)
records backend selection and support limits. No redistribution approval is added.

## Packaging status

The bounded one-folder build may be used for internal clean-machine testing.
Public or commercial distribution remains on hold until the complete
transitive license bundle, the documented Apache-2.0 Face Landmarker component
model evidence, Qt LGPL relinking obligations, and FFmpeg source/notice
obligations receive human legal or license review. A keyless signature proves
the origin and integrity of the Linux archive; it does not satisfy these
license obligations.
