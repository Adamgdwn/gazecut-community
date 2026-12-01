"""Offline licence verification. This module never contacts a licensing server."""

from __future__ import annotations

import base64
import json
from collections.abc import Mapping
from datetime import date
from importlib.resources import files
from pathlib import Path
from uuid import UUID, uuid4

from cryptography.exceptions import InvalidSignature
from cryptography.hazmat.primitives.asymmetric.ed25519 import Ed25519PublicKey

from gazecut.application_directories import (
    ensure_private_application_directory,
    resolve_application_directories,
    write_private_application_text,
)

MAX_LICENCE_BYTES = 16384
DOMAIN = b"GazeCut offline licence v1\x00"


class LicenceError(ValueError):
    """A licence cannot be trusted or does not cover this installation."""


def canonical(payload: dict) -> bytes:
    return json.dumps(payload, sort_keys=True, separators=(",", ":"), ensure_ascii=True).encode()


def unique_object(pairs: list[tuple]) -> dict:
    result = {}
    for key, value in pairs:
        if key in result:
            raise LicenceError("The licence contains duplicate fields.")
        result[key] = value
    return result


def read_json(raw: bytes) -> dict:
    if len(raw) > MAX_LICENCE_BYTES:
        raise LicenceError("The licence file is too large.")
    try:
        value = json.loads(raw, object_pairs_hook=unique_object)
    except (ValueError, UnicodeError, RecursionError) as error:
        raise LicenceError("The licence file is not valid.") from error
    if not isinstance(value, dict):
        raise LicenceError("The licence file is not valid.")
    return value


def valid_id(value: object) -> bool:
    try:
        return isinstance(value, str) and str(UUID(value)) == value
    except ValueError:
        return False


def licence_directory() -> Path:
    return resolve_application_directories().config / "licensing"


def installation_id(directory: Path) -> str:
    """A random installation code, not a hardware fingerprint or device inventory."""
    ensure_private_application_directory(directory)
    path = directory / "installation-id.txt"
    try:
        # Exclusive creation preserves identity across concurrent first launches.
        with path.open("x", encoding="ascii") as stream:
            stream.write(str(uuid4()))
    except FileExistsError:
        pass
    value = path.read_text(encoding="ascii").strip()
    if not valid_id(value):
        raise LicenceError("The installation code is damaged. Contact support@gazecut.com.")
    return value


def trusted_keys() -> dict:
    # Trust is packaged with the application. Licence files cannot supply their own key.
    return read_json(files("gazecut").joinpath("resources/licence-keys.json").read_bytes())


def verify_licence(
    raw: bytes,
    *,
    installation: str,
    major_version: int,
    keys: Mapping[str, str],
    mode: str = "live",
) -> dict:
    try:
        envelope = read_json(raw)
        if set(envelope) != {"payload", "signature"}:
            raise LicenceError("The licence format is not supported.")
        payload = envelope["payload"]
        fields = {
            "schema",
            "product",
            "key_id",
            "mode",
            "licence_id",
            "installation_id",
            "major_version",
            "issued_on",
            "support_until",
            "activation_slot",
        }
        if not isinstance(payload, dict) or set(payload) != fields:
            raise LicenceError("The licence format is not supported.")
        if payload["schema"] != 1 or type(payload["schema"]) is not int:
            raise LicenceError("The licence format is not supported.")
        if payload["product"] != "gazecut" or payload["mode"] != mode:
            raise LicenceError("This licence is not for this GazeCut edition.")
        if not valid_id(payload["licence_id"]) or not valid_id(payload["installation_id"]):
            raise LicenceError("The licence identifiers are invalid.")
        if payload["installation_id"] != installation:
            raise LicenceError("This licence is for another installation. Contact support.")
        if type(payload["major_version"]) is not int or payload["major_version"] != major_version:
            raise LicenceError("This licence is for another major version of GazeCut.")
        if type(payload["activation_slot"]) is not int or payload["activation_slot"] not in (1, 2):
            raise LicenceError("The activation slot is invalid.")
        date.fromisoformat(payload["support_until"])
        date.fromisoformat(payload["issued_on"])
        # A replacement activation can be issued after support has ended.
        key_id = payload["key_id"]
        if not isinstance(key_id, str) or key_id not in keys:
            raise LicenceError("The licence signing key is not trusted by this build.")
        key = Ed25519PublicKey.from_public_bytes(base64.b64decode(keys[key_id], validate=True))
        key.verify(
            base64.b64decode(envelope["signature"], validate=True), DOMAIN + canonical(payload)
        )
        # No wall-clock expiry: support expiry does not disable the purchased major version.
        return payload
    except LicenceError:
        raise
    except (ValueError, TypeError, KeyError, InvalidSignature, RecursionError) as error:
        raise LicenceError("The licence signature or contents could not be verified.") from error


def import_licence(source: Path, directory: Path, *, major_version: int) -> dict:
    with source.open("rb") as stream:
        raw = stream.read(MAX_LICENCE_BYTES + 1)
    payload = verify_licence(
        raw,
        installation=installation_id(directory),
        major_version=major_version,
        keys=trusted_keys(),
    )
    write_private_application_text(directory / "licence.json", raw.decode("utf-8"))
    return payload


def installed_licence(directory: Path, *, major_version: int) -> dict | None:
    path = directory / "licence.json"
    if not path.exists():
        return None
    with path.open("rb") as stream:
        raw = stream.read(MAX_LICENCE_BYTES + 1)
    return verify_licence(
        raw,
        installation=installation_id(directory),
        major_version=major_version,
        keys=trusted_keys(),
    )
