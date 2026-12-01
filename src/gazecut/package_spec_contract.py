from __future__ import annotations

import hashlib
from pathlib import Path

PACKAGE_SPEC_CONTRACT_RELATIVE_PATH = Path("packaging/package-spec-contract.json")
_REPOSITORY_ROOT = Path(__file__).resolve().parents[2]


def package_spec_contract_sha256() -> str:
    """Return the digest of the shared package inputs and payload policy."""
    contract_path = _REPOSITORY_ROOT / PACKAGE_SPEC_CONTRACT_RELATIVE_PATH
    return hashlib.sha256(contract_path.read_bytes()).hexdigest()
