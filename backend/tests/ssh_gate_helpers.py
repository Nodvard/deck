"""Gemeinsame Hilfen und Fixtures für die SSH-Freigabetests."""

import asyncio

import test_ssh_api_access as api_fixtures

_login = api_fixtures._login
docker_api = api_fixtures.docker_api
extension_imports = api_fixtures.extension_imports
shield_api = api_fixtures.shield_api
ssh_api = api_fixtures.ssh_api


async def _until(predicate):
    async with asyncio.timeout(10):
        while not predicate():
            await asyncio.sleep(0.01)


