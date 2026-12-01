from __future__ import annotations

import errno
import unicodedata
from pathlib import Path
from types import SimpleNamespace
from unittest.mock import MagicMock

import pytest
from PySide6.QtCore import Qt
from PySide6.QtGui import QGuiApplication
from PySide6.QtWidgets import QLabel, QLineEdit, QPushButton
from test_desktop import FakePreviewSession

from gazecut import describe
from gazecut.desktop import APPLICATION_STYLE, GazeCutWindow
from gazecut.session import RecordingNameError, ensure_available_video_name
from gazecut.ui.describe_dialog import DescribeDialog
from gazecut.ui.publishing_dialog import PublishingDialog


@pytest.fixture(autouse=True)
def _isolate_publishing_settings(tmp_path, monkeypatch):
    for name in ("APPDATA", "XDG_CONFIG_HOME", "XDG_STATE_HOME", "XDG_CACHE_HOME"):
        monkeypatch.setenv(name, str(tmp_path / "application-data" / name))


def button(dialog, text):
    return next(b for b in dialog.findChildren(QPushButton) if b.text() == text)


def test_two_takes_only_show_their_own_files_without_writes(tmp_path, qtbot, monkeypatch):
    first, second = (tmp_path / f"Café take {i}.mp4" for i in (1, 2))
    first.write_bytes(b"first final")
    second.write_bytes(b"second final")
    first.with_suffix(".srt").write_text("Existing captions")
    first.with_name(first.stem + "_describe.txt").write_text("Earlier text")
    before = {p.name: p.read_bytes() for p in tmp_path.iterdir()}
    opener = MagicMock(return_value=True)
    monkeypatch.setattr("gazecut.ui.publishing_dialog.QDesktopServices.openUrl", opener)
    tmp_path.chmod(0o500)
    try:
        for video, present in ((first, 3), (second, 1)):
            dialog = PublishingDialog(video)
            qtbot.addWidget(dialog)
            dialog.setStyleSheet(APPLICATION_STYLE)
            dialog.resize(560, 560)
            dialog.show()
            qtbot.waitExposed(dialog)
            labels = [label.text() for label in dialog.findChildren(QLabel)]
            assert sum(text.endswith("· File present") for text in labels) == present
            fields = dialog.findChildren(QLineEdit)
            assert [field.text() for field in fields] == [
                str(video),
                str(video.with_suffix(".srt")),
                str(video.with_name(video.stem + "_describe.txt")),
            ]
            copies = [b for b in dialog.findChildren(QPushButton) if b.text() == "Copy path"]
            for field, copy in zip(fields, copies, strict=True):
                copy.setFocus()
                qtbot.keyClick(copy, Qt.Key.Key_Space)
                assert QGuiApplication.clipboard().text() == field.text()
            button(dialog, "Open folder").click()
            assert Path(opener.call_args.args[0].toLocalFile()) == tmp_path
            button(dialog, "Open YouTube Studio").click()
            url = opener.call_args.args[0]
            assert url.toString() == "https://studio.youtube.com/"
            assert not url.query() and not url.fragment() and not url.userInfo()
            assert "No files were sent" in dialog._status.text()
            qtbot.waitUntil(
                lambda current=dialog: all(
                    label.height() >= label.heightForWidth(label.width())
                    for label in current.findChildren(QLabel)
                    if label.wordWrap()
                )
            )
            assert dialog.width() <= 700 and dialog.height() <= 700
            for control in dialog.findChildren(QPushButton):
                assert dialog.rect().contains(control.geometry())
            qtbot.keyClick(dialog, Qt.Key.Key_Escape)
            assert not dialog.isVisible()
        assert {p.name: p.read_bytes() for p in tmp_path.iterdir()} == before
    finally:
        tmp_path.chmod(0o700)


@pytest.mark.parametrize("kind", ["missing", "empty", "directory", "denied"])
def test_missing_files_and_opener_failure_leave_manual_guidance(kind, tmp_path, qtbot, monkeypatch):
    video = tmp_path / "Video 1.mp4"
    if kind == "empty":
        video.touch()
    elif kind == "directory":
        video.mkdir()
    elif kind == "denied":
        monkeypatch.setattr(Path, "stat", MagicMock(side_effect=PermissionError()))
    opener = MagicMock(return_value=False)
    monkeypatch.setattr("gazecut.ui.publishing_dialog.QDesktopServices.openUrl", opener)
    dialog = PublishingDialog(video)
    qtbot.addWidget(dialog)
    dialog.show()
    assert not any(x.text().endswith("· File present") for x in dialog.findChildren(QLabel))
    opener.assert_not_called()
    button(dialog, "Open YouTube Studio").click()
    assert "open https://studio.youtube.com/ manually" in dialog._status.text().lower()
    assert button(dialog, "Open YouTube Studio").isEnabled()
    button(dialog, "Open folder").click()
    assert "reconnect" in dialog._status.text()
    assert str(tmp_path) in dialog._status.text()
    qtbot.waitUntil(
        lambda: dialog._status.height() >= dialog._status.heightForWidth(dialog._status.width())
    )


def test_enter_on_file_path_does_not_launch_browser(tmp_path, qtbot, monkeypatch):
    opener = MagicMock()
    monkeypatch.setattr("gazecut.ui.publishing_dialog.QDesktopServices.openUrl", opener)
    dialog = PublishingDialog(tmp_path / "Video.mp4")
    qtbot.addWidget(dialog)
    dialog.show()
    field = dialog.findChildren(QLineEdit)[0]
    field.setFocus()
    qtbot.keyClick(field, Qt.Key.Key_Return)
    opener.assert_not_called()


def test_completion_and_result_dialog_handoff_use_selected_final(tmp_path, qtbot, monkeypatch):
    seen = []
    monkeypatch.setattr(PublishingDialog, "exec", lambda self: seen.append(self._video_path))
    window = GazeCutWindow(FakePreviewSession(), auto_start=False)
    qtbot.addWidget(window)
    window.resize(1100, 700)
    window.show()
    videos = [tmp_path / f"Video {i}.mp4" for i in (1, 2)]
    for video in videos:
        video.write_bytes(b"final")
        window._remember_completed_video(
            SimpleNamespace(render=SimpleNamespace(output_path=video, duration_seconds=12))
        )
    for index in (0, 1, 0):
        window.completed_videos_combo.setCurrentIndex(index)
        window.publishing_files_button.click()
    assert seen == [videos[0], videos[1], videos[0]]
    dialog = DescribeDialog(
        describe.DescribeResult("Transcript", "", "", None, video_path=videos[1])
    )
    qtbot.addWidget(dialog)
    dialog._files_button.click()
    assert seen[-1] == videos[1]
    dialog._caption_busy = True
    dialog._open_publishing_files()
    assert len(seen) == 4
    dialog._caption_busy = False
    window.close()


@pytest.mark.parametrize("suffix", [".mp4", ".srt", "_describe.txt", "_publishing_review.json"])
@pytest.mark.parametrize("decomposed", [False, True])
def test_new_take_cannot_inherit_or_replace_old_publishing_files(tmp_path, suffix, decomposed):
    name = "CAFÉ take" + suffix
    if decomposed:
        name = unicodedata.normalize("NFD", name)
    existing = tmp_path / name
    existing.write_bytes(b"keep")
    with pytest.raises(RecordingNameError, match="already exists"):
        ensure_available_video_name(tmp_path, "Café take")
    assert existing.read_bytes() == b"keep"
    assert ensure_available_video_name(tmp_path, "Café next take") == "Café next take"


@pytest.fixture
def final_timing(monkeypatch):
    info = SimpleNamespace(
        has_video=True, has_audio=True, audio_start_time_seconds=0, duration_seconds=90.0
    )
    monkeypatch.setattr(describe, "probe_media", lambda *args: info)
    return info


def chapters(starts, gap=30):
    return describe.prepare_chapters(
        Path("Video.mp4"),
        [{"start": s, "text": f"Topic {i}"} for i, s in enumerate(starts)],
        Path("ffprobe"),
        min_gap_seconds=gap,
    )


@pytest.mark.parametrize(
    "starts,duration,gap,valid",
    [
        ([0, 30, 60], 70, 30, True),
        ([0, 10, 20], 30, 10, True),
        ([0, 10, 20], 29.999, 10, False),
        ([0, 30, 60], 69.9, 30, False),
        ([1, 30, 60], 90, 10, False),
        ([0, 9, 20], 90, 1, False),
        ([0, 30], 90, 30, False),
        ([0, 30, 90], 80, 30, False),
        ([], 90, 30, False),
        ([0], 12, 30, False),
        ([0, 1800, 3600], 3610, 30, True),
    ],
)
def test_chapters_check_displayed_timing_including_last_interval(
    final_timing, starts, duration, gap, valid
):
    final_timing.duration_seconds = duration
    result = chapters(starts, gap)
    assert bool(result.text) is valid
    assert ("account" if valid else "No qualifying") in result.notice


@pytest.mark.parametrize(
    "attribute,value",
    [
        ("audio_start_time_seconds", None),
        ("audio_start_time_seconds", 0.25),
        ("has_video", False),
        ("has_audio", False),
        ("duration_seconds", float("nan")),
        ("duration_seconds", float("inf")),
        ("duration_seconds", 0),
    ],
)
def test_unproven_final_clock_omits_chapters(final_timing, attribute, value):
    setattr(final_timing, attribute, value)
    result = chapters([0, 30, 60])
    assert not result.text and "unavailable" in result.notice


def test_failed_probe_and_bad_segments_keep_optional_chapters_safe(final_timing, monkeypatch):
    result = describe.prepare_chapters(Path("x"), [{"start": None}], Path("ffprobe"))
    assert not result.text
    monkeypatch.setattr(
        describe, "probe_media", MagicMock(side_effect=OSError(errno.EACCES, "private"))
    )
    result = chapters([0, 30, 60])
    assert not result.text and "private" not in result.notice
