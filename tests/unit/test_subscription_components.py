from __future__ import annotations

import hashlib
import io
import struct
import tarfile
import threading
import time
from unittest.mock import Mock

import pytest
from PySide6.QtCore import QTimer
from PySide6.QtWidgets import QApplication, QMessageBox

from gazecut import subscription_components as components
from gazecut import subscriptions
from gazecut.ui import llm_settings_dialog


def native_bytes(target="linux-x86_64"):
    header = bytearray(128)
    if target == "linux-x86_64":
        header[:6] = b"\x7fELF\x02\x01"
        struct.pack_into("<H", header, 18, 62)
    elif target == "windows-x64":
        header[:2] = b"MZ"
        struct.pack_into("<I", header, 60, 64)
        header[64:70] = b"PE\x00\x00\x64\x86"
    else:
        header[:4] = b"\xcf\xfa\xed\xfe"
        struct.pack_into("<I", header, 4, 0x0100000C)
    return bytes(header)


@pytest.fixture
def release(monkeypatch):
    value = {
        "name": "codex",
        "version": "0.160.1",
        "target": "linux-x86_64",
        "url": "https://releases.openai.com/codex/pinned",
        "sha256": hashlib.sha256(native_bytes()).hexdigest(),
        "size": 128,
        "format": "binary",
        "member": None,
        "setup_url": "https://developers.openai.com/codex/cli",
    }
    monkeypatch.setattr(components, "component_release", lambda preset: value)
    monkeypatch.setattr(subscriptions, "_run", Mock(return_value=(0, "codex-cli 0.160.1", "")))
    return value


@pytest.fixture
def network(monkeypatch):
    response = io.BytesIO(native_bytes())
    response.status = 200
    response.headers = {"Content-Length": "128"}
    opener = Mock()
    opener.open.return_value = response
    factory = Mock(return_value=opener)
    monkeypatch.setattr(components.urllib.request, "build_opener", factory)
    return response, opener, factory


def test_setup_requires_permission_before_network_or_storage(tmp_path, release, network):
    with pytest.raises(components.SubscriptionError, match="Confirm"):
        components.install_subscription_component("chatgpt_subscription", root=tmp_path / "new")
    assert not (tmp_path / "new").exists()
    network[2].assert_not_called()


def test_verified_download_activates_once_and_corruption_requires_repair(
    tmp_path, release, network
):
    messages = []
    installed = components.install_subscription_component(
        "chatgpt_subscription", root=tmp_path, consent=True, progress=messages.append
    )
    assert installed.read_bytes() == native_bytes()
    assert (
        components.managed_subscription_helper("chatgpt_subscription", root=tmp_path) == installed
    )
    assert any("Downloading" in message for message in messages)
    assert not list(installed.parent.glob(".setup-*"))
    network[2].reset_mock()
    assert (
        components.install_subscription_component(
            "chatgpt_subscription", root=tmp_path, consent=True
        )
        == installed
    )
    network[2].assert_not_called()
    installed.write_bytes(b"corruption")
    with pytest.raises(components.SubscriptionError, match="repair"):
        components.managed_subscription_helper("chatgpt_subscription", root=tmp_path)


@pytest.mark.parametrize("failure", ["checksum", "truncated", "too-large", "version", "cpu"])
def test_failed_setup_never_activates_or_leaves_downloads(
    tmp_path, monkeypatch, release, network, failure
):
    if failure == "checksum":
        release["sha256"] = "0" * 64
    elif failure == "truncated":
        release["size"] += 1
    elif failure == "too-large":
        monkeypatch.setattr(components, "MAX_DOWNLOAD_BYTES", 127)
    elif failure == "version":
        monkeypatch.setattr(subscriptions, "_run", lambda *a, **k: (0, "unexpected", ""))
    else:
        monkeypatch.setattr(components, "native_component_matches", lambda *a: False)
    with pytest.raises(components.SubscriptionError):
        components.install_subscription_component(
            "chatgpt_subscription", root=tmp_path, consent=True
        )
    assert not list(tmp_path.rglob("integrity.json"))
    assert not list(tmp_path.rglob(".setup-*"))
    assert not list(tmp_path.rglob("download"))


@pytest.mark.parametrize("failure", ["cancel", "timeout", "network"])
def test_bounded_attempts_keep_settings_and_no_component(
    tmp_path, monkeypatch, release, network, failure
):
    cancel = threading.Event()
    if failure == "cancel":
        cancel.set()
    elif failure == "timeout":
        monkeypatch.setattr(components, "SETUP_SECONDS", -1)
    else:
        network[1].open.side_effect = OSError("private diagnostics")
    with pytest.raises(components.SubscriptionError) as error:
        components.install_subscription_component(
            "chatgpt_subscription", root=tmp_path, consent=True, cancel=cancel
        )
    assert "private diagnostics" not in str(error.value)
    assert not list(tmp_path.rglob("integrity.json"))


@pytest.mark.parametrize(
    "url",
    [
        "http://releases.openai.com/codex/file",
        "https://example.com/file",
        "https://releases.openai.com:444/file",
        "https://user@releases.openai.com/file",
        "https://releases.openai.com/file?token=x",
    ],
)
def test_download_rejects_unapproved_addresses_before_network(tmp_path, release, network, url):
    release["url"] = url
    with pytest.raises(components.SubscriptionError, match="address"):
        components.install_subscription_component(
            "chatgpt_subscription", root=tmp_path, consent=True
        )
    network[2].assert_not_called()


def test_redirect_refused_and_proxy_environment_not_used(tmp_path, release, network):
    components.install_subscription_component("chatgpt_subscription", root=tmp_path, consent=True)
    handlers = network[2].call_args.args
    assert handlers[0].proxies == {}
    with pytest.raises(components.SubscriptionError, match="redirected"):
        handlers[1].redirect_request(None, None, 302, "", {}, "https://example.com")


@pytest.mark.parametrize("kind", ["file", "symlink", "traversal", "oversize"])
def test_archive_extracts_only_expected_regular_bounded_binary(tmp_path, release, kind):
    release.update(format="tar.gz", member="codex-release")
    archive = tmp_path / "download"
    with tarfile.open(archive, "w:gz") as bundle:
        member = tarfile.TarInfo("../escape" if kind == "traversal" else "codex-release")
        payload = native_bytes()
        member.size = len(payload)
        if kind == "symlink":
            member.type = tarfile.SYMTYPE
            member.linkname = "../escape"
            member.size = 0
        elif kind == "oversize":
            member.size = components.MAX_BINARY_BYTES + 1
        bundle.addfile(member, io.BytesIO(payload) if kind in {"file", "traversal"} else None)
    binary = tmp_path / "component"
    if kind == "file":
        components._extract(release, archive, binary, cancel=None, deadline=time.monotonic() + 3)
        assert binary.read_bytes() == payload
    else:
        with pytest.raises(components.SubscriptionError):
            components._extract(
                release, archive, binary, cancel=None, deadline=time.monotonic() + 3
            )
        assert not binary.exists()
    assert not (tmp_path.parent / "escape").exists()


@pytest.mark.parametrize("target", ["linux-x86_64", "windows-x64", "macos-arm64"])
def test_architecture_check_rejects_other_cpu_and_wrappers(tmp_path, target):
    binary = tmp_path / "native"
    binary.write_bytes(native_bytes(target))
    assert components.native_component_matches(binary, target)
    binary.write_bytes(b"#!/bin/sh\n")
    assert not components.native_component_matches(binary, target)
    damaged = bytearray(native_bytes(target))
    offset = {"linux-x86_64": 18, "windows-x64": 68, "macos-arm64": 4}[target]
    damaged[offset] = 0
    binary.write_bytes(damaged)
    assert not components.native_component_matches(binary, target)


@pytest.mark.parametrize(
    "platform,machine,target",
    [
        ("linux", "x86_64", "linux-x86_64"),
        ("win32", "AMD64", "windows-x64"),
        ("darwin", "arm64", "macos-arm64"),
    ],
)
def test_each_native_package_has_pinned_provider_releases(monkeypatch, platform, machine, target):
    monkeypatch.setattr(components.sys, "platform", platform)
    monkeypatch.setattr(components.platform, "machine", lambda: machine)
    for preset in subscriptions.SUBSCRIPTION_ROUTES:
        release = components.component_release(preset)
        assert release["target"] == target
        assert len(release["sha256"]) == 64
        assert "latest" not in release["url"]
        assert release["url"].startswith("https://")


@pytest.mark.parametrize("preset", subscriptions.SUBSCRIPTION_ROUTES)
def test_setup_confirmation_defaults_to_cancel_and_sends_nothing(qtbot, monkeypatch, preset):
    install = Mock(side_effect=AssertionError)
    monkeypatch.setattr(llm_settings_dialog, "install_subscription_component", install)
    dialog = llm_settings_dialog.LLMSettingsDialog()
    qtbot.addWidget(dialog)
    dialog._preset_combo.setCurrentIndex(
        next(i for i, (_, value) in enumerate(llm_settings_dialog._PRESETS) if value == preset)
    )

    def cancel():
        modal = QApplication.activeModalWidget()
        assert isinstance(modal, QMessageBox)
        assert modal.defaultButton().text() == "Cancel"
        assert "No transcript" in modal.informativeText()
        modal.reject()

    QTimer.singleShot(0, cancel)
    dialog._setup_subscription()
    install.assert_not_called()
    assert dialog._connected_preset is None


def test_setup_worker_completes_without_claiming_login(qtbot, monkeypatch):
    install = Mock()
    monkeypatch.setattr(llm_settings_dialog, "install_subscription_component", install)
    dialog = llm_settings_dialog.LLMSettingsDialog()
    qtbot.addWidget(dialog)
    dialog._preset_combo.setCurrentIndex(2)

    def accept():
        modal = QApplication.activeModalWidget()
        next(b for b in modal.buttons() if b.text() == "Download component").click()

    QTimer.singleShot(0, accept)
    dialog._setup_subscription()
    qtbot.waitUntil(lambda: not dialog._busy)
    assert install.call_args.kwargs["consent"] is True
    assert dialog._connected_preset is None
    assert "Connect subscription" in dialog._key_notice.text()


def test_cancel_during_download_cleans_staging_without_activation(tmp_path, release, network):
    cancel = threading.Event()
    with pytest.raises(components.SubscriptionError, match="cancelled"):
        components.install_subscription_component(
            "chatgpt_subscription",
            root=tmp_path,
            consent=True,
            cancel=cancel,
            progress=lambda message: cancel.set() if message.startswith("Downloading") else None,
        )
    assert not list(tmp_path.rglob("integrity.json"))
    assert not list(tmp_path.rglob(".setup-*"))


def test_ui_cancel_stops_setup_worker_without_saving_connection(qtbot, monkeypatch):
    entered = threading.Event()

    def setup(preset, *, cancel, **kwargs):
        entered.set()
        assert cancel.wait(2)
        raise components.SubscriptionError("Subscription setup cancelled.")

    monkeypatch.setattr(llm_settings_dialog, "install_subscription_component", setup)
    save = Mock(side_effect=AssertionError)
    monkeypatch.setattr(llm_settings_dialog, "save_llm_settings", save)
    dialog = llm_settings_dialog.LLMSettingsDialog()
    qtbot.addWidget(dialog)
    dialog._preset_combo.setCurrentIndex(2)

    def accept():
        modal = QApplication.activeModalWidget()
        next(b for b in modal.buttons() if b.text() == "Download component").click()

    QTimer.singleShot(0, accept)
    dialog._setup_subscription()
    qtbot.waitUntil(entered.is_set)
    assert not dialog._preset_combo.isEnabled()
    dialog.reject()
    qtbot.waitUntil(lambda: not dialog._busy)
    assert dialog._connected_preset is None
    assert "cancelled" in dialog._key_notice.text()
    assert dialog._preset_combo.isEnabled()
    save.assert_not_called()
