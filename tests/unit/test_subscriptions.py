from __future__ import annotations

import json
import struct
import sys
import threading
from itertools import pairwise
from pathlib import Path
from unittest.mock import Mock

import pytest
from PySide6.QtCore import Qt
from PySide6.QtWidgets import QApplication, QDialogButtonBox

from gazecut import describe, settings, subscriptions
from gazecut.subscriptions import SUBSCRIPTION_ROUTES, SubscriptionError
from gazecut.ui import llm_settings_dialog


def test_unconfigured_never_defaults_to_local_or_environment_api(monkeypatch):
    monkeypatch.setenv("OPENAI_API_KEY", "dummy")  # pragma: allowlist secret
    monkeypatch.setattr(describe, "_probe_ollama", Mock(side_effect=AssertionError))
    for preset in (None, "auto"):
        assert (
            describe.detect_provider(saved_settings=settings.ApplicationSettings(llm_preset=preset))
            is None
        )


@pytest.mark.parametrize("preset", SUBSCRIPTION_ROUTES)
def test_subscription_selection_has_no_api_key_or_credential_access(monkeypatch, preset):
    monkeypatch.setattr(
        "gazecut.credentials.NativeCredentialStore", Mock(side_effect=AssertionError)
    )
    source = settings.ApplicationSettings(
        llm_preset=preset,
        llm_api_key="dummy",  # pragma: allowlist secret
        llm_credential_ref="a" * 32,
        llm_key_migration_required=True,
    )
    selected = describe.detect_provider(saved_settings=settings.resolve_llm_settings(source))
    assert selected.name == preset
    assert selected.api_key == ""
    assert selected.base_url == SUBSCRIPTION_ROUTES[preset][2]


def test_child_environment_excludes_credentials_and_provider_overrides(monkeypatch):
    for name in (
        "OPENAI_API_KEY",
        "ANTHROPIC_API_KEY",
        "ANTHROPIC_AUTH_TOKEN",
        "CLAUDE_CODE_OAUTH_TOKEN",
        "CODEX_API_KEY",
        "CODEX_HOME",
        "CLAUDE_CONFIG_DIR",
        "ANTHROPIC_BASE_URL",
        "OPENAI_BASE_URL",
        "CLAUDE_CODE_USE_BEDROCK",
        "AWS_ACCESS_KEY_ID",
        "GITHUB_TOKEN",
        "CLAUDECODE",
    ):
        monkeypatch.setenv(name, "do-not-inherit")
    environment = subscriptions.subscription_environment()
    assert "do-not-inherit" not in environment.values()
    assert environment["CLAUDE_CODE_SAFE_MODE"] == "1"
    assert environment["CLAUDE_CODE_DISABLE_NONESSENTIAL_TRAFFIC"] == "1"


@pytest.mark.parametrize(
    "method", ["api_key", "api_key_helper", "third_party", "oauth_token", "none"]
)
def test_claude_requires_provider_owned_subscription_login(monkeypatch, method):
    monkeypatch.setattr(
        subscriptions,
        "_run",
        lambda *a, **k: (0, json.dumps({"loggedIn": True, "authMethod": method}), ""),
    )
    assert not subscriptions.subscription_connected("claude_subscription", helper=Path("helper"))


@pytest.mark.parametrize("payload", ["[]", "null", "not json", '{"loggedIn":false}'])
def test_invalid_auth_status_is_not_a_connected_subscription(monkeypatch, payload):
    monkeypatch.setattr(subscriptions, "_run", lambda *a, **k: (0, payload, ""))
    assert not subscriptions.subscription_connected("claude_subscription", helper=Path("helper"))


@pytest.mark.parametrize(
    "status",
    [
        "Logged in using an API key",
        "Not logged in",
        "Logged in using ChatGPT\nprivate extra diagnostic",
    ],
)
def test_chatgpt_refuses_api_or_unrecognised_auth_status(monkeypatch, status):
    monkeypatch.setattr(subscriptions, "_run", lambda *a, **k: (0, "", status))
    assert not subscriptions.subscription_connected("chatgpt_subscription", helper=Path("helper"))


@pytest.mark.parametrize("preset", SUBSCRIPTION_ROUTES)
def test_existing_subscription_does_not_restart_login(monkeypatch, preset):
    monkeypatch.setattr(subscriptions, "find_subscription_helper", lambda value: Path("native"))
    monkeypatch.setattr(subscriptions, "subscription_connected", lambda *a, **k: True)
    run = Mock(side_effect=AssertionError)
    monkeypatch.setattr(subscriptions, "_run", run)
    assert (
        subscriptions.connect_subscription(preset)
        == subscriptions.SubscriptionConnection.EXISTING_LOGIN
    )
    run.assert_not_called()


@pytest.mark.parametrize("preset", SUBSCRIPTION_ROUTES)
def test_unconnected_subscription_cannot_generate_or_fall_back(monkeypatch, preset):
    monkeypatch.setattr(subscriptions, "find_subscription_helper", lambda value: Path("native"))
    monkeypatch.setattr(subscriptions, "subscription_connected", lambda *a, **k: False)
    run = Mock(side_effect=AssertionError)
    monkeypatch.setattr(subscriptions, "_run", run)
    with pytest.raises(SubscriptionError, match="Connect"):
        subscriptions.generate_subscription_text(preset, "chosen", "instructions", "private speech")
    run.assert_not_called()


@pytest.mark.parametrize("preset", SUBSCRIPTION_ROUTES)
def test_generation_is_bounded_uses_stdin_and_disables_agent_capabilities(monkeypatch, preset):
    monkeypatch.setattr(subscriptions, "find_subscription_helper", lambda value: Path("native"))
    monkeypatch.setattr(subscriptions, "subscription_connected", lambda *a, **k: True)
    answer = '{"description":"Council recap","titles":["Council recap"]}'
    run = Mock(
        return_value=(
            0,
            json.dumps({"result": answer}) if preset == "claude_subscription" else answer,
            "",
        )
    )
    monkeypatch.setattr(subscriptions, "_run", run)
    assert (
        subscriptions.generate_subscription_text(preset, "chosen", "instructions", "private speech")
        == answer
    )
    arguments = run.call_args.args[0]
    assert "private speech" not in " ".join(arguments)
    assert "private speech" in run.call_args.kwargs["input_text"]
    assert run.call_args.kwargs["timeout"] == 180
    if preset == "claude_subscription":
        assert arguments[arguments.index("--tools") + 1] == ""
        assert "--strict-mcp-config" in arguments and "--safe-mode" in arguments
        assert "--no-session-persistence" in arguments
    else:
        assert "--ignore-user-config" in arguments and "--ignore-rules" in arguments
        assert "shell_tool" in arguments and "multi_agent" in arguments
        assert "--ephemeral" in arguments and 'forced_login_method="chatgpt"' in arguments


@pytest.mark.parametrize("preset", SUBSCRIPTION_ROUTES)
def test_per_video_consent_precedes_any_subscription_helper(monkeypatch, preset):
    generate = Mock(side_effect=AssertionError)
    monkeypatch.setattr(subscriptions, "generate_subscription_text", generate)
    provider = describe.detect_provider(force_provider=preset)
    with pytest.raises(describe.DescribeError, match="confirm"):
        describe.generate_publishing_text("private transcript", provider)
    generate.assert_not_called()


@pytest.mark.parametrize("preset", SUBSCRIPTION_ROUTES)
def test_subscription_output_uses_shared_date_and_title_validation(monkeypatch, preset):
    generate = Mock(
        return_value=(
            '{"description":"October council recap","titles":["July recap","October recap"]}'
        )
    )
    monkeypatch.setattr(subscriptions, "generate_subscription_text", generate)
    provider = describe.detect_provider(force_provider=preset)
    result = describe.generate_publishing_text(
        "Council recap",
        provider,
        context="October 13, 2026",
        confirmed_destination=provider.base_url,
    )
    assert result.titles == ("October recap",)
    assert (
        json.loads(generate.call_args.args[3].split("\n", 1)[1])["reviewed_context"]
        == "October 13, 2026"
    )


def test_run_transfers_only_stdin_and_removes_private_working_directory():
    code, output, error = subscriptions._run(
        [sys.executable, "-c", "import os,sys; print(os.getcwd()); print(sys.stdin.read())"],
        timeout=5,
        input_text="fixture reviewed text",
    )
    assert code == 0 and error == ""
    directory, text = output.strip().splitlines()
    assert text == "fixture reviewed text" and not Path(directory).exists()


def test_cancel_and_timeout_stop_owned_process():
    cancel = threading.Event()
    cancel.set()
    with pytest.raises(SubscriptionError, match="cancelled"):
        subscriptions._run(
            [sys.executable, "-c", "import time; time.sleep(10)"], timeout=5, cancel=cancel
        )
    with pytest.raises(SubscriptionError, match="timed out"):
        subscriptions._run([sys.executable, "-c", "import time; time.sleep(10)"], timeout=0.05)


@pytest.mark.parametrize("preset", SUBSCRIPTION_ROUTES)
def test_real_connection_controls_hide_keys_and_save_only_verified_choice(
    qtbot, monkeypatch, tmp_path, preset
):
    path = tmp_path / "settings.json"
    monkeypatch.setattr(llm_settings_dialog, "load_settings", lambda: settings.load_settings(path))
    monkeypatch.setattr(
        llm_settings_dialog,
        "save_llm_settings",
        lambda *a, **k: settings.save_llm_settings(*a, path=path, **k),
    )
    connect = Mock()
    monkeypatch.setattr(llm_settings_dialog, "connect_subscription", connect)
    dialog = llm_settings_dialog.LLMSettingsDialog()
    qtbot.addWidget(dialog)
    dialog.show()
    index = next(i for i, (_, value) in enumerate(llm_settings_dialog._PRESETS) if value == preset)
    dialog._preset_combo.setCurrentIndex(index)
    assert dialog._connect_button.isVisible() and not dialog._key_edit.isVisible()
    assert dialog._form_settings() is None
    qtbot.mouseClick(dialog._connect_button, Qt.MouseButton.LeftButton)
    qtbot.waitUntil(lambda: not dialog._busy)
    assert dialog._connected_preset == preset
    dialog._save()
    qtbot.waitUntil(lambda: not dialog._busy)
    saved = settings.load_settings(path).settings
    assert saved.llm_preset == preset and saved.llm_api_key is None
    assert saved.llm_credential_ref is None
    connect.assert_called_once()


@pytest.mark.parametrize("platform", ["win32", "darwin", "linux"])
def test_native_child_lifecycle_options_for_all_three_platforms(monkeypatch, platform):
    created = []

    def launch(arguments, **kwargs):
        created.append(kwargs)
        kwargs["stdout"].write(b"fixture answer")
        child = Mock()
        child.returncode = 0
        child.poll.return_value = 0
        return child

    monkeypatch.setattr(subscriptions.sys, "platform", platform)
    monkeypatch.setattr(subscriptions.subprocess, "CREATE_NEW_PROCESS_GROUP", 512, raising=False)
    monkeypatch.setattr(subscriptions.subprocess, "CREATE_NO_WINDOW", 0x08000000, raising=False)
    monkeypatch.setattr(subscriptions.subprocess, "Popen", launch)
    assert subscriptions._run(["native"], timeout=2)[1] == "fixture answer"
    assert created[0]["start_new_session"] is (platform != "win32")
    assert created[0]["creationflags"] == (512 | 0x08000000 if platform == "win32" else 0)


def test_helper_launch_failure_is_safe_and_actionable(monkeypatch, caplog):
    def fail(*args, **kwargs):
        raise OSError("private helper path and sensitive diagnostic")

    monkeypatch.setattr(subscriptions.subprocess, "Popen", fail)
    with pytest.raises(SubscriptionError, match="could not start") as error:
        subscriptions._run(["private path"], timeout=2, input_text="private transcript")

    assert "private" not in str(error.value)
    assert "private" not in caplog.text


def test_helper_discovery_refuses_shell_wrappers(tmp_path):
    wrapper = tmp_path / "codex"
    wrapper.write_text("#!/bin/sh\nexit 0\n")
    assert not subscriptions._is_native(wrapper)


@pytest.mark.parametrize(
    "platform,magic", [("linux", b"\x7fELF"), ("win32", b"MZ00"), ("darwin", b"\xcf\xfa\xed\xfe")]
)
def test_discovery_accepts_only_the_current_platform_binary(monkeypatch, tmp_path, platform, magic):
    from gazecut import subscription_components

    candidate = tmp_path / "component"
    monkeypatch.setattr(subscriptions.sys, "platform", platform)
    monkeypatch.setattr(
        subscription_components.platform,
        "machine",
        lambda: "arm64" if platform == "darwin" else "AMD64",
    )
    header = bytearray(128)
    header[:4] = magic
    if platform == "linux":
        header[4:6] = b"\x02\x01"
        struct.pack_into("<H", header, 18, 62)
    elif platform == "win32":
        struct.pack_into("<I", header, 60, 64)
        header[64:70] = b"PE\x00\x00\x64\x86"
    else:
        struct.pack_into("<I", header, 4, 0x0100000C)
    candidate.write_bytes(header)
    assert subscriptions._is_native(candidate)
    candidate.write_bytes(b"\x7fELF" if platform != "linux" else b"MZ00")
    assert not subscriptions._is_native(candidate)


def test_output_limit_is_enforced_on_fast_process_exit(monkeypatch):
    monkeypatch.setattr(subscriptions, "MAX_OUTPUT_BYTES", 8)
    with pytest.raises(SubscriptionError, match="limit"):
        subscriptions._run([sys.executable, "-c", "print('x'*100)"], timeout=3)


@pytest.mark.parametrize("preset", SUBSCRIPTION_ROUTES)
def test_subscription_consent_names_the_signed_in_route_without_a_popup(qtbot, preset):
    from gazecut.ui.describe_dialog import DescribeDialog

    provider = describe.detect_provider(force_provider=preset)
    dialog = DescribeDialog(describe.DescribeResult("Reviewed words", "", "", None))
    qtbot.addWidget(dialog)
    dialog._connection_checked(provider, "Verified selected login")
    text = dialog._generation_notice_label.text()
    name = SUBSCRIPTION_ROUTES[preset][0].removesuffix(" subscription")
    assert SUBSCRIPTION_ROUTES[preset][0] in text
    assert f"signed-in {name} subscription" in text
    assert "No API billing fallback" in text
    assert dialog._generate_btn.text() == f"Send to {name} and generate"
    assert not dialog._generate_btn.autoDefault()
    assert not dialog._busy


@pytest.mark.parametrize("preset", SUBSCRIPTION_ROUTES)
def test_new_login_uses_subscription_route_and_checks_result(monkeypatch, preset):
    monkeypatch.setattr(subscriptions, "find_subscription_helper", lambda value: Path("native"))
    monkeypatch.setattr(subscriptions, "subscription_connected", Mock(side_effect=[False, True]))
    run = Mock(return_value=(0, "", ""))
    monkeypatch.setattr(subscriptions, "_run", run)
    assert (
        subscriptions.connect_subscription(preset) == subscriptions.SubscriptionConnection.NEW_LOGIN
    )
    arguments = run.call_args.args[0]
    if preset == "claude_subscription":
        assert arguments == ["native", "auth", "login", "--claudeai"]
    else:
        assert 'forced_login_method="chatgpt"' in arguments and arguments[-1] == "login"
    assert run.call_args.kwargs["timeout"] == 300


@pytest.mark.parametrize("preset", SUBSCRIPTION_ROUTES)
def test_failed_login_is_not_reported_as_connected(monkeypatch, preset):
    monkeypatch.setattr(subscriptions, "find_subscription_helper", lambda value: Path("native"))
    monkeypatch.setattr(subscriptions, "subscription_connected", lambda *a, **k: False)
    monkeypatch.setattr(subscriptions, "_run", Mock(return_value=(1, "private diagnostic", "")))
    with pytest.raises(SubscriptionError, match="did not complete") as caught:
        subscriptions.connect_subscription(preset)
    assert "private diagnostic" not in str(caught.value)


@pytest.mark.parametrize("preset", SUBSCRIPTION_ROUTES)
@pytest.mark.parametrize("outcome", list(subscriptions.SubscriptionConnection))
def test_connection_success_names_provider_explains_login_and_next_action(
    qtbot, monkeypatch, preset, outcome
):
    monkeypatch.setattr(llm_settings_dialog, "connect_subscription", Mock(return_value=outcome))
    save = Mock(side_effect=AssertionError("Connecting must not save settings"))
    monkeypatch.setattr(llm_settings_dialog, "save_llm_settings", save)
    dialog = llm_settings_dialog.LLMSettingsDialog(session_settings=settings.ApplicationSettings())
    qtbot.addWidget(dialog)
    dialog.show()
    index = next(i for i, (_, value) in enumerate(llm_settings_dialog._PRESETS) if value == preset)
    dialog._preset_combo.setCurrentIndex(index)
    assert "connection not checked" in dialog._connection_status.text()
    dialog._connect_subscription()
    assert "Checking" in dialog._connection_status.text()
    qtbot.waitUntil(lambda: not dialog._busy)
    text = dialog._connection_status.text()
    assert f"Connected to {SUBSCRIPTION_ROUTES[preset][0]}" in text
    assert "Next: Save connected subscription" in text
    if outcome == subscriptions.SubscriptionConnection.EXISTING_LOGIN:
        assert "existing login was verified" in text and "No new browser sign-in" in text
    else:
        assert "Sign-in was completed and verified" in text
    assert dialog._connect_button.text() == "Check connection again"
    assert dialog._buttons.button(QDialogButtonBox.StandardButton.Save).text() == (
        "Save connected subscription"
    )
    assert dialog._form_settings().llm_preset == preset
    save.assert_not_called()
    dialog._preset_combo.setCurrentIndex(1 if index == 2 else 2)
    assert dialog._connected_preset is None
    assert "connection not checked" in dialog._connection_status.text()
    assert dialog._form_settings() is None
    assert dialog._buttons.button(QDialogButtonBox.StandardButton.Save).text() == "Save"
    assert dialog._connect_button.text() == "Connect subscription…"


@pytest.mark.parametrize("cancelled", [False, True])
def test_reverification_failure_or_cancel_clears_old_success(qtbot, monkeypatch, cancelled):
    monkeypatch.setattr(
        llm_settings_dialog,
        "connect_subscription",
        Mock(return_value=subscriptions.SubscriptionConnection.EXISTING_LOGIN),
    )
    dialog = llm_settings_dialog.LLMSettingsDialog(
        session_settings=settings.ApplicationSettings(llm_preset="chatgpt_subscription")
    )
    qtbot.addWidget(dialog)
    dialog._connect_subscription()
    qtbot.waitUntil(lambda: not dialog._busy)
    assert dialog._connected_preset == "chatgpt_subscription"
    entered = threading.Event()
    release = threading.Event()

    def fail(*args, cancel, **kwargs):
        entered.set()
        if cancelled:
            assert cancel.wait(2)
        else:
            assert release.wait(2)
        raise SubscriptionError("Sign-in could not be verified. Please retry.")

    monkeypatch.setattr(llm_settings_dialog, "connect_subscription", fail)
    dialog._connect_subscription()
    qtbot.waitUntil(entered.is_set)
    assert dialog._connected_preset is None
    assert "Checking" in dialog._connection_status.text()
    assert not dialog._buttons.button(QDialogButtonBox.StandardButton.Save).isEnabled()
    if cancelled:
        dialog.reject()
    else:
        release.set()
    qtbot.waitUntil(lambda: not dialog._busy)
    assert dialog._connected_preset is None
    assert dialog._form_settings() is None
    assert (
        "cancelled" in dialog._connection_status.text()
        if cancelled
        else ("not connected" in dialog._connection_status.text())
    )
    assert "Connected to" not in dialog._connection_status.text()


@pytest.mark.parametrize("width,height", [(520, 350), (600, 430), (900, 700)])
def test_styled_connection_content_scrolls_without_overlapping_and_save_stays_visible(
    qtbot, monkeypatch, width, height
):
    from gazecut.desktop import APPLICATION_STYLE

    monkeypatch.setattr(
        llm_settings_dialog,
        "connect_subscription",
        Mock(return_value=subscriptions.SubscriptionConnection.EXISTING_LOGIN),
    )
    dialog = llm_settings_dialog.LLMSettingsDialog(
        session_settings=settings.ApplicationSettings(llm_preset="chatgpt_subscription")
    )
    qtbot.addWidget(dialog)
    dialog.setStyleSheet(APPLICATION_STYLE)
    dialog.resize(width, height)
    dialog.show()
    QApplication.processEvents()
    dialog._scroll.verticalScrollBar().setValue(dialog._scroll.verticalScrollBar().maximum())
    dialog._connect_subscription()
    qtbot.waitUntil(lambda: not dialog._busy)
    assert dialog._scroll.verticalScrollBar().value() == 0
    qtbot.waitUntil(lambda: dialog._model_edit.height() >= 38)
    controls = [
        dialog._preset_combo,
        dialog._model_edit,
        dialog._connection_status,
        dialog._hint_label,
        dialog._connect_button,
        dialog._setup_button,
        dialog._destination_label,
        dialog._key_notice,
    ]
    for previous, following in pairwise(controls):
        assert previous.geometry().bottom() < following.geometry().top()
    assert dialog.rect().contains(dialog._buttons.geometry())
    assert dialog._scroll.geometry().bottom() < dialog._buttons.geometry().top()
    assert dialog._buttons.button(QDialogButtonBox.StandardButton.Save).isVisible()
    if height < 500:
        assert dialog._scroll.verticalScrollBar().maximum() > 0
    assert dialog._scroll.horizontalScrollBar().maximum() == 0
