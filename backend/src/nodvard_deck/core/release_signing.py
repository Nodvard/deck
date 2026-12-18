"""Signaturprüfung der Release-Freigaben."""

from __future__ import annotations

import hashlib
import json

from cryptography.exceptions import InvalidSignature
from cryptography.hazmat.primitives.asymmetric.ed25519 import Ed25519PublicKey

from .release_keys import TRUSTED_KEYS


def verify(grant: dict, sig: str) -> bool:
    public = next((key for key in TRUSTED_KEYS if hashlib.sha256(key).hexdigest()[:16] == grant.get("key_id")), None)
    if public is None:
        return False
    raw = json.dumps(grant, sort_keys=True, separators=(",", ":"), ensure_ascii=True).encode("ascii")
    try:
        Ed25519PublicKey.from_public_bytes(public).verify(bytes.fromhex(sig), raw)
    except (InvalidSignature, ValueError):
        return False
    return True
