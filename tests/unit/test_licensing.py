import base64
import json
from uuid import uuid4

import pytest
from cryptography.hazmat.primitives.asymmetric.ed25519 import Ed25519PrivateKey

from gazecut import licensing
from gazecut.licensing import DOMAIN, LicenceError, canonical, verify_licence


@pytest.fixture
def signed():
    key = Ed25519PrivateKey.generate()
    payload = {
        "schema": 1,
        "product": "gazecut",
        "mode": "live",
        "key_id": "test",
        "licence_id": str(uuid4()),
        "installation_id": str(uuid4()),
        "major_version": 0,
        "issued_on": "2000-01-01",
        "support_until": "2001-01-01",
        "activation_slot": 1,
    }
    keys = {"test": base64.b64encode(key.public_key().public_bytes_raw()).decode()}

    def encode(changes=None):
        value = {**payload, **(changes or {})}
        return json.dumps(
            {
                "payload": value,
                "signature": base64.b64encode(key.sign(DOMAIN + canonical(value))).decode(),
            }
        ).encode()

    return payload, keys, encode


def test_perpetual_major_version_survives_support_expiry_and_offline(signed, monkeypatch):
    import socket

    monkeypatch.setattr(socket, "socket", lambda *a, **k: pytest.fail("Network access"))
    payload, keys, encode = signed
    assert (
        verify_licence(
            encode(), installation=payload["installation_id"], major_version=0, keys=keys
        )
        == payload
    )


@pytest.mark.parametrize(
    "changes",
    [
        {"mode": "sandbox"},
        {"product": "another-product"},
        {"schema": True},
        {"schema": 2},
        {"key_id": "unknown"},
        {"key_id": []},
        {"major_version": True},
        {"major_version": 1},
        {"installation_id": str(uuid4())},
        {"licence_id": "bad"},
        {"activation_slot": 3},
        {"activation_slot": True},
        {"support_until": "1999-99-99"},
        {"issued_on": "bad"},
        {"support_until": None},
        {"extra": "injected"},
    ],
)
def test_signed_but_invalid_claims_fail(signed, changes):
    payload, keys, encode = signed
    with pytest.raises(LicenceError):
        verify_licence(
            encode(changes), installation=payload["installation_id"], major_version=0, keys=keys
        )


@pytest.mark.parametrize(
    "raw", [b"[]", b"{", b"\xff", b"x" * 16385, b'{"payload":{},"payload":{}}', b"[" * 2000]
)
def test_malformed_input_is_safe(raw):
    with pytest.raises(LicenceError):
        verify_licence(raw, installation=str(uuid4()), major_version=0, keys={})


def test_tampering_and_untrusted_key_rejected(signed):
    payload, keys, encode = signed
    value = json.loads(encode())
    value["payload"]["activation_slot"] = 2
    with pytest.raises(LicenceError):
        verify_licence(
            json.dumps(value).encode(),
            installation=payload["installation_id"],
            major_version=0,
            keys=keys,
        )
    with pytest.raises(LicenceError):
        verify_licence(encode(), installation=payload["installation_id"], major_version=0, keys={})


def test_import_persists_and_invalid_replacement_preserves_previous(signed, tmp_path, monkeypatch):
    payload, keys, encode = signed
    directory = tmp_path / "private"
    directory.mkdir()
    (directory / "installation-id.txt").write_text(payload["installation_id"])
    source = tmp_path / "licence.json"
    source.write_bytes(encode())
    monkeypatch.setattr(licensing, "trusted_keys", lambda: keys)
    licensing.import_licence(source, directory, major_version=0)
    assert licensing.installed_licence(directory, major_version=0) == payload
    source.write_bytes(b"invalid")
    with pytest.raises(LicenceError):
        licensing.import_licence(source, directory, major_version=0)
    assert licensing.installed_licence(directory, major_version=0) == payload


def test_installation_code_stable_and_corruption_not_silently_replaced(tmp_path):
    first = licensing.installation_id(tmp_path)
    assert licensing.installation_id(tmp_path) == first
    (tmp_path / "installation-id.txt").write_text("bad")
    with pytest.raises(LicenceError):
        licensing.installation_id(tmp_path)


def test_late_activation_does_not_renew_support_or_lose_perpetual_right(signed):
    payload, keys, encode = signed
    verified = verify_licence(
        encode({"issued_on": "2026-09-20"}),
        installation=payload["installation_id"],
        major_version=0,
        keys=keys,
    )
    assert verified["support_until"] == "2001-01-01"


def test_dialog_can_replace_corrupt_saved_licence(qtbot, monkeypatch, tmp_path):
    from gazecut.ui import licence_dialog

    (tmp_path / "licence.json").write_text("corrupt")
    monkeypatch.setattr(licence_dialog, "licence_directory", lambda: tmp_path)
    dialog = licence_dialog.LicenceDialog()
    qtbot.addWidget(dialog)
    assert "cannot be verified" in dialog.status.text()
    assert dialog.import_button.isEnabled()


def test_dialog_imports_signed_licence_and_reopens_offline(signed, qtbot, monkeypatch, tmp_path):
    from gazecut.ui import licence_dialog

    payload, keys, encode = signed
    (tmp_path / "installation-id.txt").write_text(payload["installation_id"])
    source = tmp_path / "received.json"
    source.write_bytes(encode())
    monkeypatch.setattr(licence_dialog, "licence_directory", lambda: tmp_path)
    monkeypatch.setattr(licensing, "trusted_keys", lambda: keys)
    monkeypatch.setattr(licence_dialog.QFileDialog, "getOpenFileName", lambda *a: (str(source), ""))
    dialog = licence_dialog.LicenceDialog()
    qtbot.addWidget(dialog)
    dialog.choose_licence()
    assert "Licence verified" in dialog.status.text()
    reopened = licence_dialog.LicenceDialog()
    qtbot.addWidget(reopened)
    assert "without a licence expiry" in reopened.status.text()


def test_dialog_shows_code_and_can_recover_from_invalid_import(qtbot, monkeypatch, tmp_path):
    from gazecut.ui import licence_dialog

    monkeypatch.setattr(licence_dialog, "licence_directory", lambda: tmp_path)
    dialog = licence_dialog.LicenceDialog()
    qtbot.addWidget(dialog)
    assert licensing.valid_id(dialog.code.text())
    assert "evaluation" in dialog.status.text()
    bad = tmp_path / "bad.json"
    bad.write_text("not a licence")
    monkeypatch.setattr(licence_dialog.QFileDialog, "getOpenFileName", lambda *a: (str(bad), ""))
    dialog.choose_licence()
    assert "not valid" in dialog.status.text()
    assert dialog.import_button.isEnabled()
