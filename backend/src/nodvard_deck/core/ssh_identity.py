"""Stabile Kennung eines SSH-Ziels und seines Zugangs."""

import hashlib
import json


def ssh_identity(address: str, account: tuple[str, int, str] | None, keys: dict[str, str]) -> str | None:
    if not keys:
        return None
    port = account[1] if account is not None else None
    endpoint = hashlib.sha256(json.dumps([address, port, sorted(keys.items())]).encode()).hexdigest()
    login = hashlib.sha256(json.dumps(account).encode()).hexdigest()
    return f"{endpoint}.{login}"
