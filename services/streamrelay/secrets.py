"""Stream keys at rest: AES-256-GCM with a server key (SR_KEY_ENCRYPTION_KEY, 32 bytes, base64).

The key never leaves the server's process: the API stores it encrypted and never returns it,
and the fan-out decrypts it only to pass it to its forwarder as an argument (ADR 0006).
The destination id is the associated data, so a ciphertext copied onto another row won't open.
"""
from __future__ import annotations

import base64
import os
import uuid

from cryptography.hazmat.primitives.ciphers.aead import AESGCM


class ConfigError(Exception):
    pass


def load_key(b64: str | None) -> bytes | None:
    if not b64:
        return None
    k = base64.b64decode(b64)
    if len(k) != 32:
        raise ConfigError("SR_KEY_ENCRYPTION_KEY must be 32 bytes, base64")
    return k


def seal(key: bytes, destination_id: uuid.UUID, stream_key: str) -> tuple[bytes, bytes]:
    nonce = os.urandom(12)
    return AESGCM(key).encrypt(nonce, stream_key.encode(), destination_id.bytes), nonce


def open_(key: bytes, destination_id: uuid.UUID, enc: bytes, nonce: bytes) -> str:
    return AESGCM(key).decrypt(nonce, bytes(enc), destination_id.bytes).decode()


def redact(text: str, *secrets: str) -> str:
    """Replaces every secret, raw and URL-encoded, with ***."""
    from urllib.parse import quote
    for s in secrets:
        if not s:
            continue
        for form in {s, quote(s, safe=""), quote(s)}:
            text = text.replace(form, "***")
    return text
