from __future__ import annotations

import html
import logging
import threading
from datetime import datetime

from PySide6.QtCore import QObject, Qt, QUrl, Signal
from PySide6.QtGui import QCloseEvent, QDesktopServices, QGuiApplication
from PySide6.QtWidgets import (
    QCheckBox,
    QDialog,
    QHBoxLayout,
    QLabel,
    QLayout,
    QLineEdit,
    QMessageBox,
    QProgressBar,
    QPushButton,
    QScrollArea,
    QTabWidget,
    QTextBrowser,
    QTextEdit,
    QVBoxLayout,
    QWidget,
)

from gazecut.describe import (
    SPEECH_LANGUAGES,
    DescribeError,
    DescribeResult,
    ProviderConfig,
    destination_requires_confirmation,
    publishing_draft_notice,
    publishing_source_hash,
    save_srt,
    validate_publishing_context,
)
from gazecut.publishing_package import (
    chapter_text_notice,
    readable_transcript,
    timed_speech,
    timestamp,
)
from gazecut.settings import ApplicationSettings
from gazecut.subscriptions import SUBSCRIPTION_ROUTES

_NO_DESCRIPTION_MESSAGE = (
    "No description generated yet. Connect Claude or ChatGPT, then choose Generate. "
    "To write your own text, continue to step 3."
)
logger = logging.getLogger("gazecut.publishing")


class _CaptionSignals(QObject):
    finished = Signal(bool, str)


class _ReviewSignals(QObject):
    checked = Signal(object, str)
    prepared = Signal(object, str)
    generated = Signal(object, str)
    saved = Signal(object, str)
    progress = Signal(str)


def confirm_transcript_review(parent=None) -> bool:
    dialog = QMessageBox(parent)
    dialog.setWindowTitle("Prepare publishing review")
    dialog.setTextFormat(Qt.TextFormat.PlainText)
    dialog.setText(
        "Review the transcript before generating a description. "
        "A saved review reopens without transcription."
    )
    dialog.setInformativeText(
        "The saved review retains its original speech settings and edits. Reopening does "
        "not transcribe again. Listen to the video and review names and technical terms. "
        "Description settings do not improve speech recognition. "
        "Choose and confirm a description model after review. "
        "No provider is needed to record or review; video and audio stay on this computer. "
        "Optional publishing text does not change your saved video."
    )
    review = dialog.addButton("Prepare or reopen review", QMessageBox.ButtonRole.AcceptRole)
    cancel = dialog.addButton(QMessageBox.StandardButton.Cancel)
    dialog.setDefaultButton(cancel)
    dialog.setEscapeButton(cancel)
    dialog.exec()
    return dialog.clickedButton() is review


class DescribeDialog(QDialog):
    def __init__(
        self,
        result: DescribeResult,
        parent=None,
        *,
        session_settings: ApplicationSettings | None = None,
    ) -> None:
        super().__init__(parent)
        self.setWindowTitle("Prepare for YouTube")
        self.setMinimumSize(620, 520)
        screen = QGuiApplication.primaryScreen()
        if screen is not None:
            available = screen.availableGeometry()
            self.resize(
                min(980, max(620, available.width() - 80)),
                min(820, max(520, available.height() - 80)),
            )
        self._result = result
        self.session_settings = session_settings
        # A source app can finish an in-flight transcription after its files
        # have been updated. Keep that old result usable until a normal restart.
        if not hasattr(result, "video_duration_seconds"):
            fallback = QVBoxLayout(self)
            notice = QLabel(
                "Your transcript is ready. GazeCut was updated while this window was open. "
                "Close and reopen GazeCut to use the new publishing review. Your saved video "
                "and transcript review are kept. You can copy this transcript now."
            )
            notice.setWordWrap(True)
            fallback.addWidget(notice)
            transcript = QTextEdit()
            transcript.setReadOnly(True)
            transcript.setPlainText(result.transcript)
            fallback.addWidget(transcript)
            copy = QPushButton("Copy transcript")
            copy.clicked.connect(lambda: QGuiApplication.clipboard().setText(result.transcript))
            fallback.addWidget(copy)
            close = QPushButton("Close")
            close.clicked.connect(lambda: QDialog.done(self, QDialog.DialogCode.Accepted))
            fallback.addWidget(close)
            self._busy = self._caption_busy = self._dirty = False
            return
        self._busy = False
        self._dirty = False
        self._saved_in_dialog = False
        self._close_after_save = False
        self._review_worker: threading.Thread | None = None
        self._review_signals = _ReviewSignals(self)
        self._review_signals.prepared.connect(self._provider_prepared)
        self._review_signals.generated.connect(self._description_generated)
        self._review_signals.saved.connect(self._review_saved)
        self._review_signals.checked.connect(self._connection_checked)
        self._review_signals.progress.connect(self._activity_label_progress)
        self._generation_cancel = threading.Event()
        self._connection_verified = False
        self._disclosed_provider: ProviderConfig | None = None
        self._consented_provider: ProviderConfig | None = None
        self._caption_busy = False
        self._caption_worker: threading.Thread | None = None
        self._caption_signals = _CaptionSignals(self)
        self._caption_signals.finished.connect(self._caption_saved)

        layout = QVBoxLayout(self)
        layout.setSpacing(8)
        layout.setContentsMargins(16, 16, 16, 12)

        self._publishing_notice_label = QLabel()
        self._publishing_notice_label.setTextFormat(Qt.TextFormat.PlainText)
        self._publishing_notice_label.setWordWrap(True)
        layout.addWidget(self._publishing_notice_label)

        self._connection_summary = QLabel()
        self._connection_summary.setTextFormat(Qt.TextFormat.PlainText)
        self._connection_summary.setWordWrap(True)
        self._connection_summary.setStyleSheet(
            "font-weight: 600; border: 1px solid #cdc8bc; border-radius: 6px; padding: 8px;"
        )
        layout.addWidget(self._connection_summary)
        self._activity_label = QLabel("No AI request is running.")
        self._activity_label.setTextFormat(Qt.TextFormat.PlainText)
        self._activity_label.setWordWrap(True)
        self._activity_label.setAccessibleName("Publishing activity and next action")
        layout.addWidget(self._activity_label)
        self._progress = QProgressBar()
        self._progress.setRange(0, 0)
        self._progress.setAccessibleName("Publishing operation in progress")
        self._progress.hide()
        layout.addWidget(self._progress)

        self._save_notice_label = QLabel(result.save_notice)
        self._save_notice_label.setTextFormat(Qt.TextFormat.PlainText)
        self._save_notice_label.setWordWrap(True)
        layout.addWidget(self._save_notice_label)
        self._model_label = QLabel(result.transcription_model)
        self._model_label.setTextFormat(Qt.TextFormat.PlainText)
        self._model_label.setWordWrap(True)
        self._draft_notice_label = QLabel(publishing_draft_notice(result))
        self._draft_notice_label.setTextFormat(Qt.TextFormat.PlainText)
        self._draft_notice_label.setWordWrap(True)
        self._steps = QTabWidget()
        self._steps.setAccessibleName("Publishing steps")
        layout.addWidget(self._steps, 1)
        transcript_layout = self._add_step("1. Review transcript")
        connection_layout = self._add_step("2. Create publishing draft")
        draft_layout = self._add_step("3. Review and copy")
        draft_layout.addWidget(self._draft_notice_label)

        self._caption_notice_label = QLabel(result.caption_notice or "Captions unavailable.")
        self._caption_notice_label.setTextFormat(Qt.TextFormat.PlainText)
        self._caption_notice_label.setWordWrap(True)
        self._caption_notice_label.setTextInteractionFlags(
            Qt.TextInteractionFlag.TextSelectableByMouse
        )
        if result.video_path is not None:
            self._caption_notice_label.setToolTip(str(result.video_path.with_suffix(".srt")))
        caption_bar = QHBoxLayout()
        self._save_captions_btn = QPushButton("Save captions (.srt)")
        self._save_captions_btn.setEnabled(bool(result.captions and result.video_path))
        self._save_captions_btn.clicked.connect(self._save_captions)
        caption_bar.addWidget(self._save_captions_btn)
        self._copy_captions_btn = QPushButton("Copy captions")
        self._copy_captions_btn.setEnabled(bool(result.captions))
        self._copy_captions_btn.clicked.connect(
            lambda: QGuiApplication.clipboard().setText(result.captions)
        )
        caption_bar.addWidget(self._copy_captions_btn)
        self._files_button = QPushButton("Publishing files…")
        self._files_button.setEnabled(result.video_path is not None)
        self._files_button.clicked.connect(self._open_publishing_files)
        caption_bar.addStretch()
        text_layout = transcript_layout

        text_layout.addWidget(self._section_label("TRANSCRIPT"))
        transcript_hint = QLabel(
            "Check names, technical terms and anything the speech recognition misheard. "
            "Your AI uses this corrected text to write the publishing draft."
        )
        transcript_hint.setWordWrap(True)
        text_layout.addWidget(transcript_hint)
        self._transcript_edit = self._make_text_edit(
            readable_transcript(result.transcript, result.segments), min_height=220
        )
        self._transcript_edit.setAccessibleName("Review and correct your transcript")
        text_layout.addWidget(self._transcript_edit, 1)
        self._facts_toggle = QPushButton("Add facts, exact names or context (optional)")
        self._facts_toggle.setCheckable(True)
        self._facts_toggle.setChecked(bool(result.publishing_context))
        text_layout.addWidget(self._facts_toggle)
        self._facts_panel = QWidget()
        facts_layout = QVBoxLayout(self._facts_panel)
        facts_layout.setContentsMargins(0, 0, 0, 0)

        context_label = self._section_label("REVIEWED CONTEXT (OPTIONAL)")
        facts_layout.addWidget(context_label)
        context_hint = QLabel(
            "Add facts you know, such as the recording date, speaker, place and exact names. "
            "Check them yourself. Up to 4,000 characters. This text is saved with your review "
            "and sent with the transcript only when you confirm generation."
        )
        context_hint.setWordWrap(True)
        facts_layout.addWidget(context_hint)
        self._context_edit = self._make_text_edit(result.publishing_context, min_height=70)
        self._context_edit.setAccessibleName("Reviewed publishing context")
        context_label.setBuddy(self._context_edit)
        self._context_edit.setPlaceholderText("Optional verified date, names and other context")
        facts_layout.addWidget(self._context_edit)
        self._facts_panel.setVisible(bool(result.publishing_context))
        self._facts_toggle.toggled.connect(self._facts_panel.setVisible)
        text_layout.addWidget(self._facts_panel)

        self._caption_details_toggle = QPushButton("Captions and original speech timestamps")
        self._caption_details_toggle.setCheckable(True)
        transcript_layout.addWidget(self._caption_details_toggle)
        self._caption_details = QWidget()
        caption_details_layout = QVBoxLayout(self._caption_details)
        caption_details_layout.setContentsMargins(0, 0, 0, 0)
        caption_details_layout.addWidget(self._model_label)
        caption_details_layout.addWidget(self._caption_notice_label)
        caption_details_layout.addLayout(caption_bar)
        self._timed_reference = self._make_text_edit(
            "\n\n".join(
                f"{timestamp(segment.start)} {segment.text}"
                for segment in timed_speech(result.segments, result.video_duration_seconds)
            ),
            min_height=120,
        )
        self._timed_reference.setReadOnly(True)
        self._timed_reference.setAccessibleName(
            "Original timed speech reference, not topic chapters"
        )
        caption_details_layout.addWidget(self._timed_reference)
        self._caption_details.hide()
        self._caption_details_toggle.toggled.connect(self._caption_details.setVisible)
        transcript_layout.addWidget(self._caption_details)

        connection_hint = QLabel(
            "Create a complete YouTube draft: a strong opening, important points, topic "
            "chapters, relevant hashtags and title choices. Research uses real public video "
            "descriptions as style examples. Your draft uses your own facts and wording."
        )
        connection_hint.setWordWrap(True)
        connection_layout.addWidget(connection_hint)
        self._settings_btn = QPushButton("Connect or change AI…")
        self._settings_btn.clicked.connect(self._open_settings)
        connection_actions = QHBoxLayout()
        connection_actions.addWidget(self._settings_btn)
        self._check_connection_btn = QPushButton("Check selected connection")
        self._check_connection_btn.clicked.connect(self._check_connection)
        connection_actions.addWidget(self._check_connection_btn)
        connection_layout.addLayout(connection_actions)
        self._research_checkbox = QCheckBox(
            "Research similar videos and adapt their description style"
        )
        self._research_checkbox.setChecked(True)
        connection_layout.addWidget(self._research_checkbox)
        self._research_topic = QLineEdit(result.research_topic)
        self._research_topic.setMaxLength(200)
        self._research_topic.setPlaceholderText(
            "e.g. Beginner camera and microphone setup for YouTube"
        )
        self._research_topic.setAccessibleName("Public video topic for YouTube research")
        self._research_topic_label = QLabel("Public video topic (used for web searches)")
        self._research_topic_label.setBuddy(self._research_topic)
        connection_layout.addWidget(self._research_topic_label)
        connection_layout.addWidget(self._research_topic)
        self._research_hint = QLabel(
            "Use a short topic you're comfortable searching publicly. Only this topic is sent "
            "for public research, not your transcript or private facts. The app checks public "
            "descriptions and view counts, then adapts their structure using your selected AI."
        )
        self._research_hint.setWordWrap(True)
        connection_layout.addWidget(self._research_hint)
        self._research_checkbox.toggled.connect(self._research_choice_changed)
        self._research_topic.textChanged.connect(self._research_choice_changed)
        self._generation_notice_label = QLabel(
            result.description_notice
            or (
                "Saved draft. Review for accuracy; regenerate if you change the transcript."
                if result.description
                else _NO_DESCRIPTION_MESSAGE
            )
        )
        self._generation_notice_label.setTextFormat(Qt.TextFormat.PlainText)
        self._generation_notice_label.setWordWrap(True)
        connection_layout.addWidget(self._generation_notice_label)
        self._generate_btn = QPushButton("Generate description and titles…")
        self._generate_btn.setEnabled(False)
        self._generate_btn.setProperty("buttonRole", "primary")
        self._generate_btn.clicked.connect(self._generate_description)
        connection_layout.addStretch()

        text_layout = draft_layout
        draft_hint = QLabel(
            "Review the complete draft below. Copy Description includes the important points, "
            "chapters and hashtags. Save review keeps your edits beside the video."
        )
        draft_hint.setWordWrap(True)
        text_layout.addWidget(draft_hint)
        self._handoff_toggle = QPushButton("Upload steps and saved review location")
        self._handoff_toggle.setCheckable(True)
        text_layout.addWidget(self._handoff_toggle)
        self._handoff_details = QWidget()
        handoff_layout = QVBoxLayout(self._handoff_details)
        handoff_layout.setContentsMargins(0, 0, 0, 0)
        self._handoff_details.hide()
        self._handoff_toggle.toggled.connect(self._handoff_details.setVisible)
        text_layout.addWidget(self._handoff_details)
        self._finish_notice_label = QLabel()
        self._finish_notice_label.setTextFormat(Qt.TextFormat.PlainText)
        self._finish_notice_label.setWordWrap(True)
        self._finish_notice_label.setAccessibleName("Save and publish next steps")
        handoff_layout.addWidget(self._finish_notice_label)
        folder_label = QLabel("Review location on this computer (beside your video)")
        handoff_layout.addWidget(folder_label)
        self._review_folder_field = QLineEdit(
            str(result.video_path.absolute().parent) if result.video_path else "No saved video"
        )
        self._review_folder_field.setReadOnly(True)
        self._review_folder_field.setAccessibleName("Review save folder")
        self._review_folder_field.setToolTip(self._review_folder_field.text())
        self._review_folder_field.setCursorPosition(len(self._review_folder_field.text()))
        folder_label.setBuddy(self._review_folder_field)
        handoff_layout.addWidget(self._review_folder_field)
        text_layout.addWidget(self._section_label("YOUTUBE DESCRIPTION"))
        self._desc_edit = self._make_text_edit(result.description, min_height=280)
        self._desc_edit.setPlaceholderText(
            "Generate after reviewing the transcript, or write your own."
        )
        text_layout.addWidget(self._desc_edit, 1)

        self._description_limit = QLabel()
        self._description_limit.setWordWrap(True)
        text_layout.addWidget(self._description_limit)
        self._chapter_heading = self._section_label("TOPIC CHAPTERS (INCLUDED IN THE DESCRIPTION)")
        text_layout.addWidget(self._chapter_heading)
        self._chapters_edit = self._make_text_edit(result.chapters, min_height=75)
        self._chapters_edit.setReadOnly(True)
        self._chapters_edit.setAccessibleName(
            "Topic chapters, edit them in the complete description above"
        )
        text_layout.addWidget(self._chapters_edit)
        self._chapter_notice_label = QLabel()
        self._chapter_notice_label.setWordWrap(True)
        text_layout.addWidget(self._chapter_notice_label)
        self._research_evidence_toggle = QPushButton("Research behind this draft")
        self._research_evidence_toggle.setCheckable(True)
        text_layout.addWidget(self._research_evidence_toggle)
        self._research_evidence = QTextBrowser()
        self._research_evidence.setOpenExternalLinks(True)
        self._research_evidence.setMinimumHeight(150)
        self._research_evidence.setAccessibleName(
            "Verified public description examples and view counts"
        )
        self._research_evidence.hide()
        self._research_evidence_toggle.toggled.connect(self._research_evidence.setVisible)
        text_layout.addWidget(self._research_evidence)
        self._style_notes_label = QLabel()
        self._style_notes_label.setWordWrap(True)
        text_layout.addWidget(self._style_notes_label)
        text_layout.addWidget(self._section_label("TITLE SUGGESTIONS"))
        title_notice = (
            "Edit a suggestion, then copy it for YouTube. Review it for accuracy. "
            "Save review keeps your edits beside the video. "
            "Your video name stays unchanged."
            if result.titles
            else result.title_notice
            or "No title suggestions available. "
            "You can use your recording name or write your own title."
        )
        self._title_notice_label = QLabel(title_notice)
        self._title_notice_label.setTextFormat(Qt.TextFormat.PlainText)
        self._title_notice_label.setWordWrap(True)
        text_layout.addWidget(self._title_notice_label)
        self._title_edits: list[QLineEdit] = []
        self._copy_title_buttons: list[QPushButton] = []
        self._title_rows = QVBoxLayout()
        text_layout.addLayout(self._title_rows)
        self._set_titles(result.titles)
        self._checked_btn = QPushButton("I checked the description and titles")
        self._checked_btn.setToolTip(
            "Confirm you reviewed and updated the draft against the current transcript and context."
        )
        self._checked_btn.clicked.connect(self._confirm_draft_checked)
        text_layout.addWidget(self._checked_btn)

        layout.addWidget(self._generate_btn)
        self._cancel_generation_btn = QPushButton("Cancel generation")
        self._cancel_generation_btn.clicked.connect(self._cancel_generation)
        self._cancel_generation_btn.hide()
        layout.addWidget(self._cancel_generation_btn)

        review_bar = QHBoxLayout()
        self._back_step_btn = QPushButton("Back")
        self._back_step_btn.clicked.connect(
            lambda: self._steps.setCurrentIndex(self._steps.currentIndex() - 1)
        )
        review_bar.addWidget(self._back_step_btn)
        self._next_step_btn = QPushButton("Next: connect and generate")
        self._next_step_btn.setProperty("buttonRole", "primary")
        self._next_step_btn.clicked.connect(
            lambda: self._steps.setCurrentIndex(self._steps.currentIndex() + 1)
        )
        review_bar.addWidget(self._next_step_btn, 1)
        self._save_review_btn = QPushButton("Save review")
        self._save_review_btn.setEnabled(result.video_path is not None)
        self._save_review_btn.clicked.connect(self._save_review)
        review_bar.addWidget(self._save_review_btn)
        layout.addLayout(review_bar)

        button_bar = QHBoxLayout()
        button_bar.setSpacing(8)

        copy_transcript_btn = QPushButton("Copy Transcript")
        copy_transcript_btn.clicked.connect(self._copy_transcript)
        transcript_actions = QHBoxLayout()
        transcript_actions.addWidget(copy_transcript_btn)
        self._review_video_btn = QPushButton("Open video to check transcript")
        self._review_video_btn.setEnabled(result.video_path is not None)
        self._review_video_btn.clicked.connect(self._open_review_video)
        transcript_actions.addWidget(self._review_video_btn)
        transcript_layout.addLayout(transcript_actions)

        self._copy_chapters_btn = QPushButton("Copy chapters")
        self._copy_chapters_btn.clicked.connect(self._copy_chapters)
        draft_layout.addWidget(self._copy_chapters_btn)

        self._copy_desc_btn = QPushButton("Copy Description")
        self._copy_desc_btn.setEnabled(bool(result.description))
        self._copy_desc_btn.clicked.connect(self._copy_description)
        button_bar.addWidget(self._copy_desc_btn)

        self._folder_btn = QPushButton("Open video folder")
        self._folder_btn.setEnabled(result.video_path is not None)
        self._folder_btn.clicked.connect(self._open_video_folder)
        button_bar.addWidget(self._folder_btn)

        copy_all_btn = QPushButton("Copy All")
        copy_all_btn.clicked.connect(self._copy_all)
        draft_layout.addWidget(copy_all_btn)

        button_bar.addWidget(self._files_button)
        button_bar.addStretch()
        self._close_btn = QPushButton("Close")
        self._close_btn.clicked.connect(self.accept)
        button_bar.addWidget(self._close_btn)
        layout.addLayout(button_bar)
        for edit in (
            self._transcript_edit,
            self._context_edit,
            self._desc_edit,
        ):
            if edit is not None:
                edit.textChanged.connect(self._mark_dirty)
        self._refresh_package_details()
        self._refresh_model_label()
        self._refresh_draft_notice()
        self._show_selected_connection()
        self._steps.currentChanged.connect(self._step_changed)
        self._step_changed(2 if result.description or result.titles else 0)
        for button in self.findChildren(QPushButton):
            button.setAutoDefault(False)

    def _add_step(self, title: str) -> QVBoxLayout:
        scroll = QScrollArea()
        scroll.setWidgetResizable(True)
        panel = QWidget()
        content = QVBoxLayout(panel)
        content.setSizeConstraint(QLayout.SizeConstraint.SetMinimumSize)
        content.setContentsMargins(8, 8, 8, 8)
        content.setSpacing(8)
        scroll.setWidget(panel)
        self._steps.addTab(scroll, title)
        return content

    def _step_changed(self, index: int) -> None:
        if self._steps.currentIndex() != index:
            self._steps.setCurrentIndex(index)
            return
        self._back_step_btn.setEnabled(index > 0 and not self._busy)
        self._next_step_btn.setVisible(index < 2)
        self._generate_btn.setVisible(index == 1)
        self._copy_desc_btn.setVisible(index == 2)
        self._folder_btn.setVisible(index == 2)
        self._next_step_btn.setText(
            "Next: connect and generate" if index == 0 else "Skip AI: write my own"
        )
        self._next_step_btn.setProperty("buttonRole", "primary" if index == 0 else "secondary")
        self._next_step_btn.style().unpolish(self._next_step_btn)
        self._next_step_btn.style().polish(self._next_step_btn)
        if index == 1 and not self._connection_verified and not self._busy:
            self._check_connection()
        elif index == 1 and not self._busy and self._disclosed_provider is not None:
            self._show_generation_choice(self._disclosed_provider)
        elif not self._busy:
            self._activity_label.setText(
                (
                    "Step 1 of 3: Review the transcript. Next: connect and generate.",
                    "Step 2 of 3: Generate text, or continue to write your own.",
                    "Step 3 of 3: Review the description and titles, then Save review.",
                )[index]
            )
            if index == 2 and not (
                self._desc_edit.toPlainText().strip()
                or any(edit.text().strip() for edit in self._title_edits)
            ):
                self._activity_label.setText(
                    "Step 3 of 3: Write your own text, or return to step 2 to generate it."
                )
        self._refresh_workflow_summary()
        self._refresh_finish_notice()

    def _refresh_finish_notice(self) -> None:
        has_draft = bool(self._desc_edit.toPlainText().strip()) or any(
            edit.text().strip() for edit in self._title_edits
        )
        if self._saved_in_dialog:
            lead = "Review saved. You can close this window safely."
        elif self._dirty:
            lead = "Unsaved edits. Choose Save review to keep your changes."
        else:
            lead = "Review your text, then choose Save review to keep it here."
        copy_step = (
            "1. Copy Description and a title (if wanted). Paste them into your upload page.\n"
            if self._desc_edit.toPlainText().strip()
            else "1. No description yet. Write one here or return to step 2 to generate text.\n"
        )
        self._finish_notice_label.setText(
            f"{lead}\n"
            f"{copy_step}2. Open video folder, then select the MP4 to upload.\n"
            "3. Close this window when finished. Reopen this saved review with Prepare for YouTube "
            "for this video.\n"
            "GazeCut does not upload or publish for you."
        )
        self._close_btn.setText("Done" if self._saved_in_dialog else "Close")
        if self._steps.currentIndex() == 2 and self._saved_in_dialog and not self._busy:
            self._activity_label.setText(
                "Review saved beside your video. Next: copy your text and upload the MP4. "
                "Choose Done to close."
                if has_draft
                else "Transcript review saved. Next: return to step 2 to generate a description, "
                "or write your own text here. Choose Done to close."
            )
        elif self._steps.currentIndex() == 2 and self._dirty and not self._busy:
            self._activity_label.setText("Unsaved edits. Next: Save review, then copy your text.")

    def _refresh_workflow_summary(self) -> None:
        has_draft = bool(self._desc_edit.toPlainText().strip()) or any(
            edit.text().strip() for edit in self._title_edits
        )
        self._publishing_notice_label.setText(
            "Video saved. Transcript ready. "
            + ("Text draft available." if has_draft else "Description not generated.")
            + " Nothing has been uploaded to YouTube."
        )

    def _show_selected_connection(self) -> None:
        from gazecut.settings import load_settings

        self._connection_verified = False
        self._clear_generation_choice()
        try:
            selected = self.session_settings or load_settings().settings
            preset = selected.llm_preset
        except Exception:
            preset = "auto"
        if preset in SUBSCRIPTION_ROUTES:
            text = f"{SUBSCRIPTION_ROUTES[preset][0]} selected. Login not checked here yet."
        elif preset in (None, "auto", "none"):
            text = "AI not connected. Step 2: connect Claude or ChatGPT to generate text."
        else:
            text = "Optional AI route selected. Step 2: check it before generating text."
        self._connection_summary.setText(text)

    def _check_connection(self) -> None:
        if self._busy or self._caption_busy:
            return
        self._connection_verified = False
        self._clear_generation_choice()
        self._connection_summary.setText("Checking your selected AI connection…")
        self._activity_label.setText("Checking login only. No transcript text is being sent.")
        self._set_busy(True)
        selected, signals = self.session_settings, self._review_signals

        def check() -> None:
            from gazecut.describe import detect_provider
            from gazecut.settings import load_settings, resolve_llm_settings
            from gazecut.subscriptions import SubscriptionError, subscription_connected

            try:
                provider = detect_provider(
                    saved_settings=resolve_llm_settings(selected or load_settings().settings)
                )
                if provider is None:
                    signals.checked.emit(None, "AI not connected. Choose Connect or change AI.")
                elif provider.name in SUBSCRIPTION_ROUTES:
                    label = SUBSCRIPTION_ROUTES[provider.name][0]
                    if subscription_connected(provider.name):
                        signals.checked.emit(
                            provider,
                            f"Connected to {label}. Login verified. Model: {provider.model}.",
                        )
                    else:
                        signals.checked.emit(
                            None, f"{label} is not signed in. Choose Connect or change AI."
                        )
                else:
                    signals.checked.emit(
                        provider,
                        "Optional AI route selected. Availability is checked when you generate.",
                    )
            except SubscriptionError as exc:
                signals.checked.emit(None, f"Connection not verified. {exc}")
            except Exception:
                signals.checked.emit(
                    None, "Connection not verified. Open Connect or change AI, then retry."
                )

        self._review_worker = threading.Thread(
            target=check, name="gazecut-review-connection", daemon=True
        )
        self._review_worker.start()

    def _connection_checked(self, provider: ProviderConfig | None, message: str) -> None:
        self._connection_verified = provider is not None and provider.name in SUBSCRIPTION_ROUTES
        self._connection_summary.setText(message)
        self._disclosed_provider = provider
        if provider is not None:
            self._show_generation_choice(provider)
        else:
            self._generation_notice_label.setText(message)
            self._activity_label.setText(
                "Check the connection message above. You can also continue to write your own."
            )
        self._set_busy(False)

    def _clear_generation_choice(self) -> None:
        self._disclosed_provider = None
        self._consented_provider = None
        self._generate_btn.setText("Check connection before generating")
        self._generate_btn.setEnabled(False)

    def _show_generation_choice(self, provider: ProviderConfig) -> None:
        """Disclose the selected text transfer before the explicit generation action."""
        hosted = destination_requires_confirmation(provider.base_url)
        service = SUBSCRIPTION_ROUTES.get(provider.name, (provider.name,))[0]
        name = service.removesuffix(" subscription")
        billing = (
            f"This uses your signed-in {name} subscription. No API billing fallback."
            if provider.name in SUBSCRIPTION_ROUTES
            else "This explicitly selected service's terms and charges apply."
            if hosted
            else "This uses your selected local AI service."
        )
        self._generation_notice_label.setText(
            f"Where the text goes: {service}\n"
            f"Service address: {provider.base_url}\nModel: {provider.model}\n\n"
            "Clicking the button below sends this video's reviewed transcript, any context "
            "you entered and writing instructions to this service to create a description "
            "and title suggestions. Your video, audio, camera details and logs stay here.\n\n"
            f"{billing} Nothing is sent until you click."
        )
        self._generate_btn.setText(
            f"Send to {name} and generate" if hosted else "Generate with local AI"
        )
        if self._research_checkbox.isChecked():
            self._generation_notice_label.setText(
                self._generation_notice_label.text()
                + "\n\nResearch is ON. Your public topic goes to the selected AI's web-search "
                "service. GazeCut reads the resulting public YouTube pages. Your reviewed "
                "transcript, facts and timed speech go to the same selected AI only for drafting."
            )
            if provider.name not in SUBSCRIPTION_ROUTES:
                self._generation_notice_label.setText(
                    "Research needs Claude or ChatGPT subscription sign-in. Choose one, "
                    "or turn research off to use your explicitly selected connection."
                )
                self._generate_btn.setEnabled(False)
        else:
            self._generation_notice_label.setText(
                self._generation_notice_label.text()
                + "\n\nResearch is OFF. The draft uses your reviewed material "
                "without public-video research."
            )
        self._generate_btn.setAccessibleName(self._generate_btn.text())
        self._activity_label.setText(
            f"Ready. Next: {self._generate_btn.text()}. No AI request is running."
        )

    def _set_titles(self, titles: tuple[str, ...]) -> None:
        while self._title_rows.count():
            row = self._title_rows.takeAt(0).layout()
            while row.count():
                row.takeAt(0).widget().deleteLater()
        self._title_edits.clear()
        self._copy_title_buttons.clear()
        for number, title in enumerate(titles or ("",), start=1):
            row = QHBoxLayout()
            label = QLabel(f"Title {number}")
            edit = QLineEdit(title)
            edit.setMaxLength(max(100, len(title)))
            edit.setPlaceholderText("Write your own title, or generate suggestions")
            edit.setAccessibleName(f"Title suggestion {number}")
            label.setBuddy(edit)
            copy_btn = QPushButton(f"Copy title {number}")
            copy_btn.setEnabled(bool(title.strip()))
            copy_btn.clicked.connect(
                lambda checked=False, field=edit: QGuiApplication.clipboard().setText(
                    field.text().strip()
                )
            )
            edit.textChanged.connect(
                lambda text, button=copy_btn: button.setEnabled(bool(text.strip()))
            )
            row.addWidget(label)
            row.addWidget(edit, 1)
            row.addWidget(copy_btn)
            self._title_rows.addLayout(row)
            self._title_edits.append(edit)
            self._copy_title_buttons.append(copy_btn)
            edit.textChanged.connect(self._mark_dirty)

    def _activity_label_progress(self, message: str) -> None:
        if self._busy and not self._generation_cancel.is_set():
            self._activity_label.setText(message)

    def _cancel_generation(self) -> None:
        self._generation_cancel.set()
        self._cancel_generation_btn.setEnabled(False)
        self._activity_label.setText(
            "Cancelling generation. Your earlier draft and video are kept…"
        )

    def _research_choice_changed(self, *_args) -> None:
        if self._busy:
            return
        checked = self._research_checkbox.isChecked()
        self._research_topic.setVisible(checked)
        self._research_topic_label.setVisible(checked)
        self._research_hint.setVisible(checked)
        if self._disclosed_provider is not None:
            self._generate_btn.setEnabled(True)
            self._show_generation_choice(self._disclosed_provider)

    def _description_chapters(self) -> str:
        lines = self._desc_edit.toPlainText().splitlines()
        if "Chapters:" not in lines:
            return ""
        chapter_lines = []
        for line in lines[lines.index("Chapters:") + 1 :]:
            if not line.strip():
                break
            chapter_lines.append(line)
        return "\n".join(chapter_lines)

    def _refresh_package_details(self) -> None:
        from gazecut.publishing_research import ResearchError, validate_saved_sources

        description = self._desc_edit.toPlainText()
        valid = (
            bool(description.strip())
            and len(description) <= 5000
            and not any(c in description for c in "<>")
        )
        self._description_limit.setText(
            f"{len(description):,}/5,000 characters. Copy Description includes important points, "
            "chapters and hashtags when generated."
            if len(description) <= 5000
            else "Description is over 5,000 characters. Shorten it before copying."
        )
        self._copy_desc_btn.setEnabled(valid)
        chapters = self._description_chapters()
        chapter_error = (
            chapter_text_notice(chapters, self._result.video_duration_seconds)
            if "Chapters:" in description.splitlines()
            else ""
        )
        if chapter_error:
            self._copy_desc_btn.setEnabled(False)
        self._chapters_edit.setPlainText(chapters)
        self._chapter_heading.setVisible(bool(chapters))
        self._chapters_edit.setVisible(bool(chapters))
        self._copy_chapters_btn.setEnabled(bool(chapters) and not chapter_error)
        self._copy_chapters_btn.setVisible(bool(chapters))
        if chapter_error:
            notice = chapter_error
        elif chapters and chapters != self._result.chapters:
            notice = "Chapter timing rules checked. Check your edited topics against the video."
        elif self._result.chapter_kind in ("topics", "none"):
            notice = self._result.chapter_notice
        else:
            notice = (
                "Create a fresh publishing draft for topic chapters. Earlier speech excerpts "
                "are preserved in your saved review."
            )
        self._chapter_notice_label.setText(notice)
        self._chapter_notice_label.setTextFormat(Qt.TextFormat.PlainText)
        self._style_notes_label.setText(self._result.style_notes)
        self._style_notes_label.setTextFormat(Qt.TextFormat.PlainText)
        self._style_notes_label.setVisible(bool(self._result.style_notes))
        try:
            sources = validate_saved_sources(self._result.research_sources)
        except ResearchError:
            sources = ()
        self._research_evidence_toggle.setText(
            f"Research behind this draft ({len(sources)} videos)"
            if sources
            else "No public-video research for this draft"
        )
        self._research_evidence_toggle.setEnabled(bool(sources))
        blocks = [html.escape(self._result.research_notice)]
        for source in sources:
            checked = (
                datetime.fromisoformat(source["checked_at"])
                .astimezone()
                .strftime("%b %d, %Y %I:%M %p")
            )
            blocks.append(
                f'<p><a href="{html.escape(source["url"], quote=True)}">'
                f"{html.escape(source['title'])}</a><br>"
                f"{html.escape(source['channel'])} · {source['views']:,} views · published "
                f"{html.escape(source['published_at'])}<br>"
                f"Checked {html.escape(checked)}</p>"
            )
        self._research_evidence.setHtml("\n".join(blocks))

    def _edited_result(self) -> DescribeResult:
        transcript = self._transcript_edit.toPlainText()
        changed = " ".join(transcript.split()) != " ".join(self._result.transcript.split())
        if not changed:
            transcript = self._result.transcript
        return self._result._replace(
            transcript=transcript,
            publishing_context=self._context_edit.toPlainText(),
            description=self._desc_edit.toPlainText(),
            chapters=(
                self._description_chapters()
                if "Chapters:" in self._desc_edit.toPlainText().splitlines()
                else self._result.chapters
                if self._result.chapter_kind == "excerpts"
                else ""
            ),
            chapter_kind=(
                "topics"
                if "Chapters:" in self._desc_edit.toPlainText().splitlines()
                else "excerpts"
                if self._result.chapter_kind == "excerpts"
                else "none"
            ),
            titles=tuple(edit.text().strip() for edit in self._title_edits if edit.text().strip()),
            captions="" if changed else self._result.captions,
            caption_notice=(
                "Transcript edited. Earlier caption files are unchanged and may contain old words. "
                "Correct their text and timing in a subtitle editor before publishing. "
                "Prose edits cannot safely realign captions."
                if changed
                else self._result.caption_notice
            ),
        )

    def _mark_dirty(self) -> None:
        self._dirty = True
        self._saved_in_dialog = False
        self._refresh_finish_notice()
        self._save_notice_label.setText("Unsaved edits. Choose Save review to keep them.")
        self._refresh_package_details()
        self._refresh_draft_notice()
        self._refresh_caption_actions()
        self._refresh_workflow_summary()

    def _refresh_draft_notice(self) -> None:
        current = self._edited_result()
        self._draft_notice_label.setText(publishing_draft_notice(current))
        self._checked_btn.setEnabled(
            not self._busy and bool(current.description.strip() or current.titles)
        )

    def _confirm_draft_checked(self) -> None:
        if self._busy or self._caption_busy:
            return
        current = self._edited_result()
        self._result = current._replace(
            description_source_hash=publishing_source_hash(
                current.transcript, current.publishing_context
            )
        )
        self._mark_dirty()
        self._generation_notice_label.setText(
            "You confirmed reviewing the description and titles against these inputs. Save review."
        )

    def _refresh_caption_actions(self) -> None:
        current = self._edited_result()
        self._caption_notice_label.setText(current.caption_notice or "Captions unavailable.")
        ready = not self._busy and not self._caption_busy
        self._save_captions_btn.setEnabled(bool(ready and current.captions and current.video_path))
        self._copy_captions_btn.setEnabled(bool(ready and current.captions))

    def _set_busy(self, busy: bool) -> None:
        self._busy = busy
        self._progress.setVisible(busy)
        self._steps.tabBar().setEnabled(not busy)
        self._back_step_btn.setEnabled(not busy and self._steps.currentIndex() > 0)
        self._next_step_btn.setEnabled(not busy)
        self._generate_btn.setEnabled(
            not busy
            and self._disclosed_provider is not None
            and (
                not self._research_checkbox.isChecked()
                or self._disclosed_provider.name in SUBSCRIPTION_ROUTES
            )
        )
        self._research_checkbox.setEnabled(not busy)
        self._research_topic.setReadOnly(busy)
        for widget in (self._settings_btn, self._check_connection_btn):
            widget.setEnabled(not busy)
        self._files_button.setEnabled(not busy and self._result.video_path is not None)
        self._folder_btn.setEnabled(not busy and self._result.video_path is not None)
        self._close_btn.setEnabled(not busy)
        self._save_review_btn.setEnabled(not busy and self._result.video_path is not None)
        for edit in (
            self._transcript_edit,
            self._context_edit,
            self._desc_edit,
        ):
            if edit is not None:
                edit.setReadOnly(busy)
        for edit in self._title_edits:
            edit.setReadOnly(busy)
        self._refresh_caption_actions()
        self._refresh_draft_notice()

    def _refresh_model_label(self) -> None:
        text = f"Speech: {self._result.transcription_model}"
        language_names = {code or "auto": label for label, code in SPEECH_LANGUAGES}
        language = self._result.transcription_language
        text += f"\nSpeech language: {language_names.get(language, language)}"
        if self._result.transcription_vocabulary:
            text += " (local spelling hints were supplied)"
        if self._result.description_model:
            provider = SUBSCRIPTION_ROUTES.get(
                self._result.provider_name, (self._result.provider_name,)
            )[0]
            text += f"\nLast description: {provider} / {self._result.description_model}"
        else:
            text += "\nDescription model will be shown for confirmation before generation."
        self._model_label.setText(text)

    def _open_settings(self) -> None:
        from gazecut.ui.llm_settings_dialog import LLMSettingsDialog

        if self._busy or self._caption_busy:
            return
        dialog = LLMSettingsDialog(self, session_settings=self.session_settings)
        if dialog.exec() or dialog.session_cleared:
            self.session_settings = dialog.session_settings
        self._show_selected_connection()
        self._check_connection()

    def _generate_description(self) -> None:
        logger.info("Publishing generation action selected")
        if self._busy or self._caption_busy:
            logger.info("Publishing generation ignored while busy")
            return
        if self._disclosed_provider is None:
            logger.info("Publishing generation awaiting connection check")
            if self._steps.currentIndex() != 1:
                self._steps.setCurrentIndex(1)
            else:
                self._check_connection()
            return
        if not self._transcript_edit.toPlainText().strip():
            message = "Review or enter a transcript before generating."
            self._generation_notice_label.setText(message)
            self._activity_label.setText(message)
            logger.info("Publishing generation needs a transcript")
            return
        try:
            validate_publishing_context(self._context_edit.toPlainText())
        except DescribeError as exc:
            self._generation_notice_label.setText(str(exc))
            self._activity_label.setText(str(exc))
            logger.info("Publishing generation rejected invalid context")
            return
        if self._research_checkbox.isChecked():
            from gazecut.publishing_research import ResearchError, public_topic

            try:
                public_topic(self._research_topic.text())
            except ResearchError as exc:
                self._generation_notice_label.setText(str(exc))
                self._activity_label.setText(str(exc))
                logger.info("Publishing generation needs a public topic")
                self._research_topic.setFocus()
                return
        current = self._edited_result()
        if (current.description.strip() or current.titles) and not self._confirm_replacement():
            self._generation_notice_label.setText("Generation cancelled. Your draft is unchanged.")
            self._activity_label.setText("Generation cancelled. Your draft is unchanged.")
            logger.info("Publishing generation replacement cancelled")
            return
        self._pending_review = self._edited_result()
        self._pending_research_topic = (
            self._research_topic.text().strip() if self._research_checkbox.isChecked() else None
        )
        self._generation_cancel.clear()
        self._consented_provider = self._disclosed_provider
        self._set_busy(True)
        self._steps.setCurrentIndex(1)
        self._generation_notice_label.setText("Checking your selected description model…")
        self._activity_label.setText(
            "Checking your chosen connection before sending the reviewed text…"
        )
        selected, signals = self.session_settings, self._review_signals

        def prepare() -> None:
            from gazecut.credentials import CredentialStoreError
            from gazecut.describe import detect_provider
            from gazecut.settings import load_settings, resolve_llm_settings
            from gazecut.subscriptions import SubscriptionError, subscription_connected

            try:
                logger.info("Publishing connection verification started")
                settings = resolve_llm_settings(selected or load_settings().settings)
                provider = detect_provider(saved_settings=settings)
                if provider is None:
                    raise DescribeError(
                        "No AI connection selected. Open connection settings with Connect or "
                        "change AI to connect Claude or ChatGPT. Your transcript is kept."
                    )
                if not provider.model:
                    raise DescribeError(
                        "No description model selected. Open connection settings with Connect "
                        "or change AI and choose a model. Your transcript is kept."
                    )
                if provider.name in SUBSCRIPTION_ROUTES and not subscription_connected(
                    provider.name
                ):
                    raise DescribeError(
                        f"{SUBSCRIPTION_ROUTES[provider.name][0]} is not signed in. "
                        "Choose Connect or change AI, then retry. No text sent."
                    )
            except (DescribeError, CredentialStoreError, SubscriptionError) as exc:
                logger.warning("Publishing connection verification failed (%s)", type(exc).__name__)
                signals.prepared.emit(None, str(exc))
            except Exception as exc:
                logger.warning("Publishing connection verification failed (%s)", type(exc).__name__)
                signals.prepared.emit(None, "Could not read description settings. No text sent.")
            else:
                signals.prepared.emit(provider, "")

        self._review_worker = threading.Thread(
            target=prepare, name="gazecut-review-settings", daemon=True
        )
        self._review_worker.start()

    def _confirm_replacement(self) -> bool:
        dialog = QMessageBox(self)
        dialog.setWindowTitle("Replace this publishing draft?")
        dialog.setText("Generating again will replace the description and title fields on success.")
        dialog.setInformativeText(
            "Save review or use Copy All first if you want to keep this draft. "
            "If generation fails, the current text is kept. Your video stays unchanged."
        )
        replace = dialog.addButton("Replace draft", QMessageBox.ButtonRole.AcceptRole)
        cancel = dialog.addButton(QMessageBox.StandardButton.Cancel)
        dialog.setDefaultButton(cancel)
        dialog.setEscapeButton(cancel)
        dialog.exec()
        return dialog.clickedButton() is replace

    def _provider_prepared(self, provider, error: str) -> None:
        if error or provider is None:
            self._generation_notice_label.setText(error)
            self._activity_label.setText(f"Not generated. {error}")
            self._connection_verified = False
            self._connection_summary.setText(
                "Connection not verified. Check step 2 before retrying."
            )
            self._clear_generation_choice()
            self._set_busy(False)
            return
        if provider != self._consented_provider:
            self._connection_verified = False
            self._connection_summary.setText("Selection changed. Review the service below.")
            self._disclosed_provider = provider
            self._show_generation_choice(provider)
            self._generation_notice_label.setText(
                "Your selected service or model changed. Review the updated destination below. "
                "No text sent.\n\n" + self._generation_notice_label.text()
            )
            self._activity_label.setText(
                "Selection changed. No text sent. Review the destination and click its button."
            )
            self._set_busy(False)
            return
        snapshot, signals = self._pending_review, self._review_signals
        self._cancel_generation_btn.show()
        self._cancel_generation_btn.setEnabled(True)
        label = SUBSCRIPTION_ROUTES.get(provider.name, (provider.name,))[0]
        self._generation_notice_label.setText(f"Generating with {label} / {provider.model}…")
        self._activity_label.setText(
            f"Generating description and titles with {label}. Please wait."
        )

        def generate() -> None:
            from gazecut.describe import generate_publishing_text, publishing_duration

            def report_progress(message: str) -> None:
                if message.startswith("Researching related public YouTube"):
                    logger.info("Publishing research started")
                elif message.startswith("Checking public descriptions"):
                    logger.info("Publishing research checking public examples")
                elif message.startswith("Writing your description"):
                    logger.info("Publishing draft generation started")
                signals.progress.emit(message)

            try:
                duration = snapshot.video_duration_seconds
                if not duration and snapshot.segments and snapshot.video_path is not None:
                    from gazecut.media.ffmpeg import locate_ffmpeg

                    duration = publishing_duration(snapshot.video_path, locate_ffmpeg().ffprobe)
                publishing = generate_publishing_text(
                    snapshot.transcript,
                    provider,
                    confirmed_destination=provider.base_url,
                    context=snapshot.publishing_context,
                    segments=snapshot.segments,
                    duration_seconds=duration,
                    research_topic=self._pending_research_topic,
                    complete_package=True,
                    progress=report_progress,
                    cancel=self._generation_cancel,
                )
                result = snapshot._replace(
                    description=publishing.description,
                    titles=publishing.titles,
                    title_notice=publishing.title_notice,
                    chapters=publishing.chapters,
                    chapter_notice=publishing.chapter_notice,
                    chapter_kind="topics" if publishing.chapters else "none",
                    video_duration_seconds=duration,
                    research_sources=publishing.research_sources,
                    research_topic=self._pending_research_topic or "",
                    research_notice=publishing.research_notice,
                    style_notes=publishing.style_notes,
                    publishing_prompt_version=publishing.prompt_version,
                    description_notice="",
                    provider_name=provider.name,
                    description_model=provider.model,
                    description_source_hash=publishing_source_hash(
                        snapshot.transcript, snapshot.publishing_context
                    ),
                )
            except DescribeError as exc:
                logger.warning("Publishing draft failed (%s)", type(exc).__name__)
                signals.generated.emit(None, str(exc))
            except Exception as exc:
                logger.warning("Publishing draft failed unexpectedly (%s)", type(exc).__name__)
                signals.generated.emit(None, "Description generation failed. Review kept; retry.")
            else:
                logger.info("Publishing draft generated")
                signals.generated.emit(result, "")

        self._review_worker = threading.Thread(
            target=generate, name="gazecut-reviewed-description", daemon=True
        )
        self._review_worker.start()

    def _description_generated(self, result, error: str) -> None:
        self._cancel_generation_btn.hide()
        cancelled = self._generation_cancel.is_set()
        if cancelled:
            result, error = None, "Generation cancelled. Your earlier draft is kept."
        if result is not None:
            self._result = result
            self._desc_edit.setPlainText(result.description)
            self._set_titles(result.titles)
            self._refresh_package_details()
            self._title_notice_label.setText(
                result.title_notice or "Review titles, then Save review."
            )
            self._refresh_model_label()
            self._mark_dirty()
        self._generation_notice_label.setText(
            error or "Draft generated. Review for accuracy, then save."
        )
        self._set_busy(False)
        if result is not None:
            self._steps.setCurrentIndex(2)
            self._activity_label.setText(
                "Text generated. Next: review the description and titles, then Save review."
            )
            if result.provider_name in SUBSCRIPTION_ROUTES:
                label = SUBSCRIPTION_ROUTES[result.provider_name][0]
                self._connection_verified = True
                self._connection_summary.setText(
                    f"Connected to {label}. Used {result.description_model} for this draft."
                )
        else:
            if self._disclosed_provider is not None:
                self._show_generation_choice(self._disclosed_provider)
                self._generation_notice_label.setText(
                    (f"{error}\n\n" if cancelled else f"Generation failed. {error}\n\n")
                    + self._generation_notice_label.text()
                )
            self._activity_label.setText(
                "Generation cancelled. Your draft is kept. Ready when you want to try again."
                if cancelled
                else f"Generation failed. {error} Your draft is kept. Retry or write your own."
            )
            if not cancelled:
                self._connection_verified = False
                self._connection_summary.setText(
                    "Connection needs rechecking after the failed request."
                )

    def _save_review(self) -> None:
        from gazecut.publishing_review import save_review

        if self._busy or self._caption_busy:
            return
        snapshot, signals = self._edited_result(), self._review_signals
        self._saved_in_dialog = False
        self._refresh_finish_notice()
        self._set_busy(True)
        self._save_notice_label.setText("Saving review…")
        self._activity_label.setText("Saving your text beside the video…")

        def save() -> None:
            try:
                saved = save_review(snapshot)
            except DescribeError as exc:
                signals.saved.emit(None, str(exc))
            except Exception:
                signals.saved.emit(None, "Review was not saved. Use Copy All and check the folder.")
            else:
                signals.saved.emit(saved, "")

        self._review_worker = threading.Thread(target=save, name="gazecut-review-save", daemon=True)
        self._review_worker.start()

    def _review_saved(self, result, error: str) -> None:
        if result is not None:
            self._result = result
            self._dirty = False
        self._saved_in_dialog = result is not None and not error
        self._save_notice_label.setText(error or result.save_notice)
        self._set_busy(False)
        self._activity_label.setText(
            "Review not saved. Check the save message above, then retry."
            if error
            else (
                "Review saved beside your video. Next: Copy Description or open Publishing files."
                if result.description.strip() or result.titles
                else "Transcript review saved. Next: connect and generate, or write your own text."
            )
        )
        self._refresh_finish_notice()
        if error:
            self._activity_label.setText(
                "Save needs attention. Check the save message above, then retry Save review. "
                "Copy All keeps your current edits."
            )
        elif self._steps.currentIndex() == 2:
            self._steps.widget(2).verticalScrollBar().setValue(0)
        if self._close_after_save and not error:
            super().done(QDialog.DialogCode.Accepted)
        self._close_after_save = False

    def _open_publishing_files(self) -> None:
        from gazecut.ui.publishing_dialog import PublishingDialog

        if self._result.video_path is not None and not self._caption_busy and not self._busy:
            PublishingDialog(self._result.video_path, self).exec()

    def _open_video_folder(self) -> None:
        if self._busy or self._caption_busy or self._result.video_path is None:
            return
        folder = self._result.video_path.absolute().parent
        try:
            opened = folder.is_dir() and QDesktopServices.openUrl(QUrl.fromLocalFile(str(folder)))
        except OSError:
            opened = False
        self._activity_label.setText(
            "Video folder sent to your file manager. Select the MP4 to upload; "
            "paste your copied description and title into the upload page."
            if opened
            else "The video folder could not be opened. Copy the Review location in step 3 "
            "into your file manager, or reconnect its drive. Your edits are still here."
        )

    def _open_review_video(self) -> None:
        video = self._result.video_path
        if self._busy or self._caption_busy or video is None:
            return
        try:
            opened = (
                video.is_file()
                and video.stat().st_size > 0
                and QDesktopServices.openUrl(QUrl.fromLocalFile(str(video.absolute())))
            )
        except OSError:
            opened = False
        self._activity_label.setText(
            "Video sent to your player. Listen and check the transcript before creating your draft."
            if opened
            else "Could not open the video. Check its folder or drive. Your transcript is kept."
        )

    def _save_captions(self) -> None:
        if (
            self._busy
            or self._caption_busy
            or not self._edited_result().captions
            or self._result.video_path is None
        ):
            return
        self._caption_busy = True
        self._set_busy(True)
        self._save_captions_btn.setEnabled(False)
        self._files_button.setEnabled(False)
        self._caption_notice_label.setText("Saving captions. Please wait before closing.")
        self._activity_label.setText("Saving captions beside your video…")
        self._fit_caption_notice()
        result, signals = self._result, self._caption_signals

        def save() -> None:
            try:
                path = save_srt(result.video_path, result.captions)
                message = (
                    f"Captions saved beside your video: {path.name}\n"
                    "Review the words and timing with your video."
                )
                success = True
            except DescribeError as exc:
                message, success = str(exc), False
            signals.finished.emit(success, message)

        self._caption_worker = threading.Thread(
            target=save, name="gazecut-caption-save", daemon=True
        )
        self._caption_worker.start()

    def _caption_saved(self, success: bool, message: str) -> None:
        self._caption_busy = False
        self._set_busy(False)
        self._files_button.setEnabled(self._result.video_path is not None)
        self._caption_notice_label.setText(message)
        self._activity_label.setText(
            "Captions saved. Continue through the publishing steps when ready."
            if success
            else "Captions not saved. Check the caption message in step 1, then retry."
        )
        self._fit_caption_notice()
        self._save_captions_btn.setEnabled(not success)
        if not success:
            self._save_captions_btn.setFocus()

    def _fit_caption_notice(self) -> None:
        label = self._caption_notice_label
        label.setMinimumHeight(max(0, label.heightForWidth(label.width())))

    def done(self, result: int) -> None:
        if self._caption_busy or self._busy:
            return
        if self._dirty:
            choice = QMessageBox.question(
                self,
                "Keep your review?",
                "Save your edits before closing?",
                QMessageBox.StandardButton.Save
                | QMessageBox.StandardButton.Discard
                | QMessageBox.StandardButton.Cancel,
                QMessageBox.StandardButton.Cancel,
            )
            if choice == QMessageBox.StandardButton.Save:
                self._close_after_save = True
                self._save_review()
                return
            if choice != QMessageBox.StandardButton.Discard:
                return
        super().done(result)

    def closeEvent(self, event: QCloseEvent) -> None:
        if self._caption_busy or self._busy:
            event.ignore()
        else:
            super().closeEvent(event)

    @staticmethod
    def _section_label(text: str) -> QLabel:
        lbl = QLabel(text)
        lbl.setObjectName("Subtitle")
        return lbl

    @staticmethod
    def _make_text_edit(text: str, *, min_height: int = 100) -> QTextEdit:
        edit = QTextEdit()
        edit.setAcceptRichText(False)
        edit.setPlainText(text)
        edit.setMinimumHeight(min_height)
        return edit

    def _copy_transcript(self) -> None:
        QGuiApplication.clipboard().setText(self._transcript_edit.toPlainText())

    def _copy_chapters(self) -> None:
        QGuiApplication.clipboard().setText(
            self._chapters_edit.toPlainText() if self._chapters_edit else ""
        )

    def _copy_description(self) -> None:
        QGuiApplication.clipboard().setText(self._desc_edit.toPlainText())

    def _copy_all(self) -> None:
        current = self._edited_result()
        parts = [f"── TRANSCRIPT ──\n\n{current.transcript}"]
        if current.publishing_context:
            parts.append(f"── REVIEWED CONTEXT ──\n\n{current.publishing_context}")
        draft_notice = publishing_draft_notice(current)
        if draft_notice:
            parts.append(f"── PUBLISHING DRAFT REVIEW ──\n\n{draft_notice}")
        if current.chapters:
            heading = (
                "TOPIC CHAPTERS" if current.chapter_kind == "topics" else "ORIGINAL SPEECH EXCERPTS"
            )
            parts.append(f"{heading}\n\n{current.chapters}")
        if self._result.chapter_notice:
            parts.append(f"── CHAPTER REVIEW ──\n\n{self._result.chapter_notice}")
        if current.description:
            parts.append(f"── YOUTUBE DESCRIPTION ──\n\n{current.description}")
        titles = [edit.text().strip() for edit in self._title_edits if edit.text().strip()]
        if titles:
            parts.append("── TITLE SUGGESTIONS (REVIEW BEFORE USE) ──\n\n" + "\n".join(titles))
        QGuiApplication.clipboard().setText("\n\n".join(parts))
