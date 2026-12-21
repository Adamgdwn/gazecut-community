# GazeCut

**Look toward the camera. GazeCut directs the edit.**

GazeCut helps a solo presenter, educator or creator record with up to four
cameras. Calibrate your face directions, record, and let GazeCut select the
camera you face. It renders a local MP4 and retains the source for recovery.
This is calibrated face-direction switching, rather than precision eye tracking.

Source version: **0.1.0b7**. Original project material in this repository is
licensed under **GPL-3.0-only**. This repository provides source and offers no
new official installer. Three card illustrations were regenerated for the
initial source release. See [artwork provenance](docs/artwork-provenance.md).

## Unreleased source changes

- AI connection settings fit smaller windows even with long provider names.
- Publishing research can read replies with extra text or a list of sources.
  It checks up to six video links and still requires three verified examples.
  If research fails, GazeCut keeps your draft and explains what to try next.
- Captions and chapters stay available when the last speech segment starts
  inside the video but ends too late. GazeCut trims the final cue to the
  video length and leaves the saved transcript timing unchanged.

Supported connections, sign-in and consent requirements remain the same.

## What you can do

- Record with multiple cameras or Screen + camera and one selected microphone.
- Pause the final video while the recoverable source continues recording.
- Make another video using the same checked cameras and calibration.
- Transcribe locally and review optional publishing text before manual upload.

Recording, rendering and local transcription use your computer. Recording and
manual publishing need no hosted AI connection. Optional hosted text uses your
own supported Claude or ChatGPT subscription sign-in and per-video consent.
Review the destination and text before sending. Provider setup is separate;
no provider executable or model weight is included in this source tree.

## Watch it in use

[![GazeCut walkthrough: automatic camera changes, non-destructive pause, and the finished local file](docs/assets/walkthrough-poster.png)](https://github.com/Adamgdwn/gazecut-community/releases/download/v0.1.0b7-source.1/gazecut-walkthrough.mp4)

**[Play the 55-second walkthrough](https://github.com/Adamgdwn/gazecut-community/releases/download/v0.1.0b7-source.1/gazecut-walkthrough.mp4)** (MP4, 6 MB) - calibrate your
camera positions once, turn toward a camera and GazeCut cuts to it while you
keep talking, pause without the pause reaching the final video, and finish with
a local file plus timed captions and draft publishing text.

The recording interface is real. The camera tiles are sample footage and are
labelled as such on screen, and the narration is synthesised. See the platform
matrix for the validation scope of the current source candidate.

## Start here

| You want to | Read |
|---|---|
| Run from source | [Setup and first recording](docs/getting-started.md) |
| Check your platform or look for an installer | [Platform and download status](docs/platform-status.md) |
| Report a bug or get purchase help | [Support](docs/support.md) |
| Improve the project | [Contributing](CONTRIBUTING.md) |
| Report a security concern privately | [Security](SECURITY.md) |

The source targets Windows x64, Linux x86_64 and Apple Silicon macOS 15.5+.
The matrix distinguishes automated source checks, owner use and exact-package
acceptance. No new official binary is offered by this repository. Older commercial
packages and their purchase terms are separate from this source release.

## Privacy and limits

There is no automatic desktop telemetry or recording upload. Setup downloads
models and dependencies. Explicit update checks request public version metadata;
opening help visits the website. Optional AI can send reviewed text and an
explicitly reviewed public research topic to the selected service after consent.
Diagnostics are prepared locally for your review and are not automatically sent.

Hardware compatibility and sustained performance depend on the cameras,
microphone, USB connections and computer. Check a short take with sound before
an important recording. macOS physical capture uses an explicit source launch
option described in setup. This snapshot excludes the unfinished output-format
feature. It provides no livestreaming or multi-person active-speaker promise.

## Licence and contributions

The original-work notice is Copyright (C) 2026 Guided AI Labs Ltd.
Read [LICENSE](LICENSE), [COPYRIGHT.md](COPYRIGHT.md),
[third-party notices](THIRD_PARTY_NOTICES.md) and [brand terms](TRADEMARKS.md).
Separate components retain their own terms. Contributions retain their authors'
copyright and use the [DCO](DCO.txt). This source licence does not change prior package
terms or existing customer commitments. The initial open source transition
made no application functionality changes.
