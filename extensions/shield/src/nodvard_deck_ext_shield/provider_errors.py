from ipaddress import ip_address

from nodvard_sdk.errors import TargetAddressBlocked


def blocked_target_message(exc: TargetAddressBlocked) -> str:
    try:
        loopback = ip_address(exc.address).is_loopback
    except ValueError:
        return str(exc)
    if not loopback:
        return str(exc)
    return (
        "Nutze 127.0.0.1 oder ::1, wenn der Dienst dort aus Sicht von Deck läuft. "
        f"Verwende im Heimnetz HTTPS. Shield sperrt {exc.address}."
    )
