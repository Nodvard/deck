"""Gemeinsame Attrappen für Shield-Tests."""

from types import SimpleNamespace
from unittest.mock import AsyncMock


class FakeActions(SimpleNamespace):
    def __init__(self, **kwargs):
        super().__init__(check_permissions=AsyncMock(return_value=None), **kwargs)
