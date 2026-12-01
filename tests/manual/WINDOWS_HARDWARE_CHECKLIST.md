# Windows Hardware Feasibility Checklist

Status: partial physical baseline; sustained three-camera feasibility remains open

Owner: Project Owner

Last Updated: 2026-08-08T12:04:19-06:00

## Evidence header

- Windows version/build: Windows 11 Home x64, 10.0.26200 (build 26200)
- CPU/GPU: Intel Core i7-1165G7; Intel Iris Xe and Iris Xe MAX
- RAM: 16 GB installed
- Storage path and sustained write result: `C:` NTFS, 933.3 GiB total,
  682.8 GiB free; sustained-write test not run
- USB controller/topology notes: two controllers and 15 enumerated hubs;
  target-device topology is not mapped
- FFmpeg/FFprobe version and SHA-256:
  `n8.1.2-31-g8c9502e9b0-20260727`;
  FFmpeg `5065c5f9434aec9145950e34cf8c49940d2ecb507b5fbf69293c747ad9fc4f06`;
  FFprobe `88e77f80794b7ddd2f22ffbb6be2f924aa53a6bb2f65af64a7fb87ada25a4813`
- FFmpeg license/configuration: LGPL version 3 or later;
  `--enable-version3`, `--enable-libopenh264`, `--disable-libx264`,
  `--disable-libx265`; exact provenance and archive hash are in
  `third_party/ffmpeg/windows-x64.json`
- Camera names, stable identities, drivers, and selected modes: two video
  devices enumerated and both exposed alternative identities; selected modes
  were 1280 by 720 at 30 fps MJPEG and 1920 by 1080 at 30 fps MJPEG; names and
  identities are not retained
- Microphone identity, driver, channel layout, and selected mode: three audio
  endpoints enumerated and all exposed alternative identities; two reported
  usable modes and the bounded baseline used 48 kHz, 16-bit stereo without
  retaining its identity

## Level 0 inventory

- [x] `.\run.ps1 doctor --devices --json` exits `0`.
- [x] Required filters, DirectShow, AAC, and a tested H.264 encoder are present.
      NVENC was rejected after its synthetic test failed; Quick Sync passed and
      was selected.
- [ ] Every intended device has a stable alternative identity. All five
      enumerated endpoints do, but only two video devices are currently
      available against the three-camera target.
- [x] Duplicate friendly names are distinguishable. No duplicate group was
      present on this run; duplicate indexing remains unit-tested.
- [x] Every mode used by the bounded two-camera baseline was queried and
      explicitly reported by FFmpeg.

## Chunk Six bounded preview evidence

- [x] One owned FFmpeg process opened two cameras and one microphone without
      creating media or a session folder.
- [x] The ten-second measurement produced 110 complete preview frames at
      9.71 fps through the capacity-one handoff.
- [x] The process stopped cleanly and no owned FFmpeg process remained.
- [x] A later contention run attributed the failure to camera slot 2 being in
      use by another application, stopped within the bounded startup path, and
      left no owned FFmpeg process.
- [x] The exact desktop route subsequently opened two cameras and one
      microphone, produced 110 complete frames at 10.97 fps, and confirmed
      owned-process cleanup. Chunk Six is Task complete.

## Chunk Seven calibration evidence

- [x] The exact desktop route loaded the pinned local model off the Qt thread,
      restarted the same two-camera physical grid, and kept both preview and
      capacity-one observation workers live.
- [x] The bounded startup smoke published 26 calibration-preview frames and
      left no owned FFmpeg process after close.
- [x] The presenter completed Camera 1 and Camera 2 direction collection from
      the installed Desktop launcher without retry. Both targets supplied 16
      accepted samples with 0.9-degree and 1.1-degree spreads, passed
      pairwise separation, and were accepted by the then-current single-view
      director. This is historical Chunk Seven evidence; W7's later camera-local
      multi-view method supersedes that calibration contract and requires one
      new profile.
- [x] Selecting `Finish calibration` displayed the final cleanup state, and an
      independent process check found no owned FFmpeg process. Chunk Seven is
      Task complete.

## Chunk Eight recoverable recording evidence

- [x] The installed Desktop launcher retained a 24.021-second 1280-by-720
      H.264/AAC source and rendered a 24.000-second 640-by-360 H.264/AAC final.
      Both audio tracks are 48 kHz stereo.
- [x] The first run exposed an endpoint that opened but captured effective
      silence. GazeCut now requires a microphone peak at or above -60 dBFS in
      both device and recorded-source validation. A spoken retest measured
      -11.0 dBFS in the source and -11.3 dBFS in the final.
- [x] Aggregate-only signal probes found two distinct non-black active camera
      tiles. The monotonic timeline recorded events at 0, 3000, 12200, and
      16700 ms with three automatic switches spanning both cameras.
- [x] The manifest loaded in `complete` state with complete source and render
      results. Persisted session diagnostics contained no endpoint identity,
      calibration vector, or transformation-matrix pattern, and capture/render
      logs contained no error tokens.
- [x] Seventy-five two-second samples measured GazeCut CPU at 1.2% average and
      5.0% peak, FFmpeg at 2.3% average and 13.0% peak, and respective
      working-set peaks of 221.3 MB and 265.5 MB. Total system CPU averaged
      52.3% and briefly reached 100%.
- [x] Windows exposed no trusted CPU-temperature source, which the monitor
      recorded as unavailable rather than inferred. No FFmpeg or monitor
      process remained after the gate. Chunk Eight is Task complete.

## Chunk Ten synchronization and response evidence

- [ ] From the installed Desktop route, choose `Responsive · faster cuts` after
      calibration and confirm the setup panel reports `READY TO FILM` with no
      clap, frame, early/late, or timing-reset controls.
- [ ] Make a short recording with ordinary visible speech while facing each
      camera.
- [ ] Review the retained source and final locally. Confirm visible speech is
      acceptably synchronized on both camera shots and Responsive switching is
      materially faster without unstable cuts.
- [ ] Confirm `session.json` records `Responsive`, `capture_timestamps`, and
      identity-redacted frame corrections/delays but no endpoint identities,
      frames, audio samples, direction vectors, or transformation matrices.
- [ ] Stop/close and independently confirm no GazeCut-owned FFmpeg or monitoring
      process remains.

## W7 camera-local directing evidence

- [x] Two local cameras plus the first-party phone provider completed a new
      three-camera compatibility-v3 calibration and retained only aggregate
      centers/quality in the named `Home 3 Cams` profile.
- [x] The first 46.278-second live take retained all three views and audio, but
      its timeline contained only the opening Camera 1 event. Replaying that
      exact retained source and calibration offline produced five automatic
      cuts, isolating the failure from calibration and camera recognition.
- [x] Source now treats capacity-one preview replacements as ordinary
      backpressure and analyzes the newest frame. Ninety focused tests pass,
      including a cut with every other preview sequence replaced. The exact
      owner source also produces the same five cuts at simulated 5 fps. The
      broad Windows unit run has 520 passes, seven skips, and the same eleven
      Windows-inapplicable POSIX/Linux guard failures.
- [x] The owner relaunched the editable desktop, reused the v3 calibration,
      exercised the repaired live directing, and accepted it with "we're good
      there" on 2026-08-08. Completing that calibration also accepted the
      scaled calibration workspace.

## B1 exact packaged-candidate acceptance

Automated evidence:

- Source commit: `b36799536de0d050abedab6954c43196b60ee855`.
- Manual workflow run `30725638373` passed native package construction and a
  second fresh Windows runner that downloaded the retained ZIP, verified its
  checksum/status/manifest, removed system Python from `PATH`, reran the
  OpenH264 synthetic record/render and bundled vision checks, launched the
  offscreen desktop smoke, found no retained media, and left no FFmpeg/FFprobe
  process.
- Private owner handoff: `L:\GazeCut-Windows-B1-b367995`. Copy the ZIP and its
  adjacent checksum to a local Windows folder before extracting; do not execute
  the package over the shared drive.
- This is unsigned `0.1.0.dev0` internal evidence. It is not a tester release.

Owner Windows 11 route:

- [ ] Compare `Get-FileHash .\GazeCut-0.1.0.dev0-windows-x64.zip -Algorithm
      SHA256` with the adjacent `.sha256` record, then extract the ZIP locally.
- [ ] Launch `GazeCut.exe`; record only whether Windows permits, warns, or
      blocks the unsigned internal candidate.
- [ ] Confirm the existing calibrated setup can select every intended camera
      and the explicit microphone, and that the microphone meter responds.
- [ ] Confirm automatic timestamp synchronization and ordinary visible speech
      playback are acceptable without retaining device labels, paths, or raw
      media in this checklist. No manual frame diagnosis is expected.
- [ ] Create a named first video, exercise Pause and Resume, finish it, and play
      the distinct final locally.
- [ ] Without changing hardware/calibration, create a differently named second
      video in the same application session; confirm both final MP4 files exist
      in one session folder and neither overwrote the other.
- [ ] Close GazeCut and confirm Task Manager shows no GazeCut-owned FFmpeg or
      FFprobe helper.
- [ ] Preserve recordings/settings, remove only the extracted application
      version with its packaged `Uninstall-GazeCut.ps1`, and confirm the action
      is understandable, bounded, and leaves recordings/settings intact.
- [ ] Report only aggregate outcome, camera count, microphone connection class,
      sync/cut/playback judgment, warning/failure category, and cleanup result.

This route can close exact-package physical evidence. It does not replace the
separate clean Windows 11 install/removal, code-signing, redistribution, or
human approval gates.

## Editable Windows picture-in-picture acceptance

Observed 2026-08-08: the first live screen-capture take reached directing, but
opened on Full camera and its final was not created. The retained
`source_grid.mkv` was zero bytes. Its private capture log showed an epoch-scale
`gdigrab` timestamp causing roughly 53.6 billion duplicate-frame attempts and
preventing the screen encoder from opening. The editable repair starts in PIP,
normalizes the display timeline independently, fails fast on the same
signature, and reports a zero-byte source honestly. Automated reproduction now
passes; owner retest remains open.

- [ ] Relaunch the repaired editable build; arm one display and confirm the
      recording workspace initially shows that screen with the directed camera
      in the selected corner.
- [ ] In `Scenes`, select `Full camera`, then `Screen + camera`; confirm the
      active choice stays highlighted and both visible changes occur without
      locking or disabling automatic directing.
- [ ] Confirm the corner camera frame is 4:3, faces are center-cropped without
      squeezing, all four screen edges bow continuously without a flat top or
      bottom, and the 5 fps operator screen monitor is usable.
- [ ] Change the selected camera setup and confirm the profile screen says that
      screen/PIP controls come next, the disabled action points to that step,
      and an intentional camera-only take is labelled `no screen` / `REC ·
      CAMERA ONLY` before and during capture.
- [ ] Stop and create the video; confirm FFprobe validation succeeds and play
      the final through PIP → Full camera → PIP.
- [ ] In a separate take, exercise Pause/Resume and confirm the same interval
      is removed from screen, camera, and microphone in the final.
- [ ] In a separate failure take, change or disconnect the selected display;
      confirm attributable failure, truthful recovery availability, and no
      surviving GazeCut-owned FFmpeg/FFprobe helper.

## Broader physical feasibility sequence

- [ ] One camera and the microphone run for ten minutes.
- [ ] Two cameras and the microphone run for ten minutes.
- [ ] Three target cameras and the microphone run for ten minutes.
- [ ] The target source-grid resolution encodes in real time.
- [ ] Preview remains within cadence tolerance with a deliberately slow UI
      consumer.
- [ ] No input or preview queue grows without a bound.
- [ ] Camera start offset is measured.
- [ ] A/V drift is measured over the target long-session duration.
- [ ] Dropped/duplicated frames and FFmpeg warnings are recorded.
- [ ] CPU, GPU, memory, disk throughput, and thermal behavior are recorded.
- [ ] Disconnecting each camera produces an attributable failure.
- [ ] Stopping leaves no FFmpeg process.

## Result

Outcome: Partial

Observed limits: Windows enumerates two local video devices, and the first-party
phone provider supplies the third target view. Short three-camera capture and
offline direction replay pass, but the repaired live directing loop and
sustained ten-minute load still need owner acceptance. NVENC is present in the
binary but unavailable on this Intel workstation; Quick Sync passes a short
synthetic encode.

Required changes: complete the repaired live directing pass, map USB topology,
and complete sustained load, drift, disconnect, and recording evidence.

Evidence paths: this checklist, `third_party/ffmpeg/windows-x64.json`,
`tests/unit/test_ffmpeg.py`, and reproducible `doctor --devices --json` output.
Full device-identifying JSON was not retained in source control.

Reviewer: pending
