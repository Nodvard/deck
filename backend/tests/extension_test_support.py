import sys
from pathlib import Path

import pytest
from httpx import AsyncClient, Response


def extension_path(*ext_ids: str):
    """Begrenzt den Suchpfad und die geladenen Erweiterungsmodule auf einen Test."""
    extensions = Path(__file__).resolve().parents[2] / "extensions"

    @pytest.fixture(autouse=True)
    def _extension_path(monkeypatch):
        for ext_id in ext_ids:
            monkeypatch.syspath_prepend(str(extensions / ext_id / "src"))
        prefixes = ("nodvard_deck_ext_", "lattice_ext_")
        previous = {name: sys.modules.pop(name) for name in list(sys.modules) if name.startswith(prefixes)}
        yield
        for name in list(sys.modules):
            if name.startswith(prefixes):
                del sys.modules[name]
        sys.modules.update(previous)

    return _extension_path


async def enable_module(client: AsyncClient, path: str, *, headers: dict[str, str]) -> Response:
    """Bestätigt die vom echten API-Endpunkt gemeldeten offenen Rechte."""
    module = await client.get(path.removesuffix("/enable"), headers=headers)
    if module.is_success and (pending := module.json()["pending_permissions"]):
        return await client.post(path, headers=headers, json={"confirmed_permissions": pending})
    return await client.post(path, headers=headers)
