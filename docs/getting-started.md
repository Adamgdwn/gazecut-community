# Run GazeCut from source

This guide accompanies source version 0.1.0b7. Use a dedicated Git
checkout of the complete reviewed tree. A wheel or standalone Python source
archive does not contain all setup and package-build materials. Do not replace
your everyday installation or copy settings into a public issue.

## Before setup

Use Git and native 64-bit CPython 3.12. The documented targets are Windows 11
x64, Ubuntu/Pop!_OS 24.04 x86_64, and Apple Silicon macOS 15.5+. Other platforms
are unverified. Check the [platform matrix](platform-status.md).

Bootstrap creates `.venv`, installs pinned dependencies, and downloads the
checksum-pinned Face Landmarker and Whisper base models. Model manifests and
terms are under `third_party/`. Setup requires internet access and disk space;
normal recording does not need an AI account. Run commands from the source root.
Preserve any existing environment and media before setting up a separate checkout.

## Windows

Use PowerShell with Git installed and CPython 3.12 x64 available through `py`.
Run these commands from the folder where you want to keep GazeCut. If you
already cloned the repository, open that checkout and start with `bootstrap.ps1`.

```powershell
git clone https://github.com/Adamgdwn/gazecut-community.git
cd gazecut-community
.\scripts\bootstrap.ps1 -PythonVersion 3.12
.\scripts\install-ffmpeg.ps1
.\.venv\Scripts\python.exe -m gazecut --version
.\.venv\Scripts\python.exe -m gazecut
```

The FFmpeg installer downloads the pinned FFmpeg/FFprobe pair into `bin` after
verification. Keep Windows security enabled. If a security warning blocks a
component, stop and report the exact warning to support; do not disable protection.

## Linux

Use a graphical desktop with working PipeWire/PulseAudio compatibility, V4L2
camera access and CPython 3.12. On the documented Ubuntu/Pop!_OS target, the
native prerequisites used by the existing checks are:

```bash
sudo apt-get update
sudo apt-get install ffmpeg pulseaudio-utils libegl1 python3-dbus python3-gi desktop-file-utils strace
./scripts/bootstrap-linux.sh
.venv/bin/python -m gazecut --version
.venv/bin/python -m gazecut
```

The existing pinned alternative for demanding multi-camera development is
`.venv/bin/python scripts/install-ffmpeg-linux.py`. It verifies the manifest
and preserves a different existing `bin` runtime. This optional development
runtime is separate from the distro runtime used by Linux packages.

## Apple Silicon macOS

Use native arm64 CPython 3.12. Building the reviewed FFmpeg runtime needs Apple's
command-line developer tools and internet access. The existing build script
compiles its pinned source and capture patch into the path below. It does not
sign or notarize a GazeCut package.

```bash
./scripts/build-macos-ffmpeg.sh
export PATH="$HOME/.local/share/gazecut-macos-media/9.0.2-gazecut1/bin:$PATH"
./scripts/bootstrap-macos.sh
.venv/bin/python -m gazecut --version
.venv/bin/python -m gazecut --macos-physical-preview
```

Allow camera and microphone access in macOS when prompted. The physical-preview
option is the existing explicit real-device source route. The default launch
must not be presented as equivalent physical capture. Exact beta.7 owner
recording/playback acceptance on Mac remains open.

## Make a first video

1. Select the cameras and one microphone. Keep the computer and cameras fixed.
2. Follow the calibration prompts for each camera direction. Run **Test my setup**.
3. Record a short spoken take, look toward each camera and finish the video.
4. Play the resulting MP4. Check the cuts and audible speech before a long take.
5. Keep the recoverable source. Local transcription and publishing-text review
   are optional next steps; upload manually through your chosen browser route.

For hosted AI, connect a supported Claude or ChatGPT subscription first. Review
the public topic, transcript/context and destination and give per-video consent.
No connection selects no automatic API billing or local model. A failure stops
on the chosen route. If research fails, the creator can explicitly choose an
unresearched draft through that same provider and the normal consent checks.
Native provider-component availability and package trust remain platform gates.

## Checks and builds

Use a Git checkout because native checks and builders inspect tracked files.
From the native platform, run its checker after setup and media preparation:

| Platform | Command | Current public-tree evidence |
|---|---|---|
| Windows | `.\scripts\check.ps1` | Native execution pending |
| Linux | `./scripts/check-linux.sh` | Native execution pending |
| macOS | `./scripts/check-macos.sh` | All gates pass in the existing local environment |

The checkers cover tests, Ruff, local vision/media, dependency integrity and
secret scanning. The application suite is also available with the environment's
`python -m pytest`. Eight private website/operator/workflow test modules are
outside this curated tree. Retained test bodies are unchanged. Private business
governance is reviewed separately. No separate type checker is configured.

Native builder entry points are `scripts/build.ps1`,
`scripts/bootstrap-linux-package.sh` plus `scripts/build-linux-package.sh`, and
`scripts/build-macos-package.sh`. They have additional native runtime, notice
and provenance prerequisites. They are not a beginner installation path. No
native package from this source tree has yet passed release acceptance. Signing,
notarization and distribution are separate operations. This repository includes no
GitHub workflow and supplies no automated publishing path.

If setup stops, retain the error, check which step failed and use
[Support](support.md). Do not erase a recording, settings directory or provider
session to troubleshoot installation.
