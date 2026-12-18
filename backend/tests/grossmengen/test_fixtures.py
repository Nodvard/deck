import asyncio
import socket
from types import SimpleNamespace

import pytest


async def test_zeitmessung_protokolliert_timeout(measured_get, request):
    async def hakt(_route):
        await asyncio.Future()

    route = "/antwortet-nicht"
    with pytest.raises(TimeoutError):
        await measured_get(SimpleNamespace(get=hakt), route, budget=0.01)

    [(name, seconds)] = request.node.user_properties
    assert name == f"{route} Sekunden"
    assert seconds > 0


async def test_netzsperre_blockiert_namensaufloesung(monkeypatch):
    def resolver(*args, **kwargs):
        pytest.fail("Der Test hat den Systemresolver erreicht.")

    # Auch bei fehlender Sperre darf die Gegenprobe keine DNS-Anfrage auslösen.
    monkeypatch.setattr(socket._socket, "getaddrinfo", resolver)
    with pytest.raises(pytest.fail.Exception, match="keine Namensauflösung"):
        await asyncio.get_running_loop().getaddrinfo("beispiel.invalid", 443)
