from __future__ import annotations

import hmac
import re
import secrets

_PAIRING_ALPHABET = "ABCDEFGHJKLMNPQRSTUVWXYZ23456789"
_PAIRING_CODE_KEY_CONTEXT = b"multiclaw.im-pairing-code.v1"
DEFAULT_PAIRING_CODE_LENGTH = 8
MAX_PAIRING_ATTEMPTS = 5


def normalize_pairing_code(raw: str) -> str:
    return re.sub(r"[^A-Z0-9]", "", raw.strip().upper())


def generate_pairing_code(length: int = DEFAULT_PAIRING_CODE_LENGTH) -> str:
    if length < 6 or length > 32:
        raise ValueError("pairing code length must be between 6 and 32")
    raw = "".join(secrets.choice(_PAIRING_ALPHABET) for _ in range(length))
    if length == 8:
        return f"{raw[:4]}-{raw[4:]}"
    return raw


def derive_pairing_code_digest(
    signing_key: bytes,
    *,
    gateway_id: str,
    code: str,
) -> str:
    if not signing_key:
        raise ValueError("signing_key must not be empty")
    normalized = normalize_pairing_code(code)
    digest_key = hmac.digest(signing_key, _PAIRING_CODE_KEY_CONTEXT, "sha256")
    message = f"{gateway_id}\0{normalized}".encode("utf-8")
    return hmac.new(digest_key, message, "sha256").hexdigest()


def pairing_digests_match(expected: str, actual: str) -> bool:
    return hmac.compare_digest(expected, actual)
