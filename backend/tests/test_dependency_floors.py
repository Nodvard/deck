"""Wer ohne `deploy/constraints.txt` installiert, bekommt keine Fassung ohne die bekannten Sicherheitskorrekturen."""

from __future__ import annotations

import tomllib
from importlib.metadata import version
from pathlib import Path

import pytest
from packaging.requirements import Requirement
from packaging.version import Version

PYPROJECT = Path(__file__).resolve().parents[1] / "pyproject.toml"
CONSTRAINTS = PYPROJECT.parents[1] / "deploy" / "constraints.txt"
TARGET_CHECK_LIBRARIES = ("httpx", "httpcore", "websockets")

SECURITY_FLOORS = {"dulwich": "1.2.19"}


def _requirements() -> dict[str, Requirement]:
    data = tomllib.loads(PYPROJECT.read_text(encoding="utf-8"))
    reqs = (Requirement(line) for line in data["project"]["dependencies"])
    return {req.name.lower(): req for req in reqs}


def test_security_fixes_are_the_lower_bound():
    reqs = _requirements()
    for name, floor in SECURITY_FLOORS.items():
        lower = [Version(s.version) for s in reqs[name].specifier if s.operator in (">=", ">", "==", "~=")]
        assert lower and max(lower) >= Version(floor), f"{name}: Untergrenze unter {floor}"


def _constraints() -> dict[str, Requirement]:
    reqs = (Requirement(line) for line in CONSTRAINTS.read_text(encoding="utf-8").splitlines()
            if line.strip() and not line.startswith("#"))
    return {req.name.lower(): req for req in reqs}


@pytest.mark.parametrize("name", TARGET_CHECK_LIBRARIES)
def test_target_checks_only_allow_the_version_from_constraints(name):
    assert _requirements()[name].specifier == _constraints()[name].specifier


def test_constraints_fit_the_project_requirements():
    reqs = _requirements()
    for name, constraint in _constraints().items():
        if name in reqs:
            pin, = constraint.specifier
            assert pin.operator == "=="
            assert pin.version in reqs[name].specifier, name


def test_source_installation_requires_constraints():
    docs = (PYPROJECT.parents[1] / "docs" / "13-INSTALLATION.md").read_text(encoding="utf-8")
    assert "Installationen ohne Constraints werden nicht unterstützt." in docs
    assert "pip install -c deploy/constraints.txt -e sdk/python -e backend" in docs
    assert "Bei Sicherheitsprüfungen müssen die tatsächlich getesteten Bibliotheksversionen im Urteil stehen." in docs


@pytest.mark.asyncio
async def test_target_check_hooks_exist_in_the_installed_versions(record_property):
    import httpcore
    from nodvard_deck.ext.context import (
        _CheckedBackend,
        _direct_transport,
        _websocket_connect_class,
    )
    from websockets.asyncio.client import connect

    for name in TARGET_CHECK_LIBRARIES:
        installed = version(name)
        record_property(name, installed)
        assert installed in _constraints()[name].specifier, f"{name}=={installed}"

    async def check_address(host, port):
        return ["192.0.2.1"]

    transport = _direct_transport(check_address)
    try:
        backend = transport._pool._network_backend
        assert isinstance(backend, _CheckedBackend)
        assert isinstance(backend._inner, httpcore.AsyncNetworkBackend)
        assert callable(backend._inner.connect_tcp)
    finally:
        await transport.aclose()
    assert callable(connect.open_tcp_connection)
    assert issubclass(_websocket_connect_class(), connect)
