#!/usr/bin/env bash

set -euo pipefail

if [[ $# -lt 1 || $# -gt 3 ]]; then
    echo "Usage: verify-linux-candidate.sh ARCHIVE [SIGSTORE_BUNDLE] [SHA256_FILE]" >&2
    exit 2
fi

archive="$1"
bundle="${2:-$archive.sigstore.json}"
checksum="${3:-$archive.sha256}"
certificate_identity="https://github.com/Adamgdwn/gazecut/.github/workflows/linux-package-candidate.yml@refs/heads/main"
oidc_issuer="https://token.actions.githubusercontent.com"

command -v cosign >/dev/null 2>&1 || {
    echo "cosign is required to verify the GazeCut Linux candidate." >&2
    echo "Install it from https://docs.sigstore.dev/cosign/system_config/installation/" >&2
    exit 2
}
command -v sha256sum >/dev/null 2>&1 || {
    echo "sha256sum is required to verify the GazeCut Linux candidate." >&2
    exit 2
}

for item in "$archive" "$bundle" "$checksum"; do
    [[ -f "$item" && ! -L "$item" ]] || {
        echo "Verification input must be a regular, non-link file: $item" >&2
        exit 2
    }
done
[[ "${bundle##*/}" == "${archive##*/}.sigstore.json" ]] || {
    echo "The Sigstore bundle must be named after the exact archive." >&2
    exit 2
}
[[ "${checksum##*/}" == "${archive##*/}.sha256" ]] || {
    echo "The checksum file must be named after the exact archive." >&2
    exit 2
}
[[ $(stat -c '%s' -- "$bundle") -le 131072 ]] || {
    echo "The Sigstore bundle is unexpectedly large." >&2
    exit 2
}

cosign verify-blob \
    --bundle "$bundle" \
    --certificate-identity "$certificate_identity" \
    --certificate-oidc-issuer "$oidc_issuer" \
    "$archive"

expected_line="$(<"$checksum")"
expected_name="${archive##*/}"
[[ "$expected_line" =~ ^[0-9a-f]{64}\ \ .+ ]] || {
    echo "The checksum file is malformed." >&2
    exit 2
}
[[ "${expected_line:66}" == "$expected_name" ]] || {
    echo "The checksum file does not name the exact archive." >&2
    exit 2
}
expected_hash="${expected_line:0:64}"
actual_hash="$(sha256sum -- "$archive" | cut -d' ' -f1)"
[[ "$actual_hash" == "$expected_hash" ]] || {
    echo "The archive checksum does not match." >&2
    exit 2
}

echo "GazeCut Linux candidate signature and checksum verified."
echo "Signer identity: $certificate_identity"
echo "This proves artifact provenance; it is not a Linux app-store endorsement."
