"""Große Paketlisten und sichtbare Teilstände."""

from __future__ import annotations

import asyncio
import json
from contextlib import asynccontextmanager
from types import SimpleNamespace
from unittest.mock import AsyncMock

import httpx
import pytest
from test_ext_proxmox import (  # noqa: F401
    _auth_header,
    _cleanup_sys_path,
    _setup_proxmox,
    mock_proxmox,
    proxmox_connector_module,
)


@pytest.mark.asyncio
async def test_proxmox_checks_10000_packages(client, db_session, test_settings, mock_proxmox):  # noqa: F811
    base_url, state = mock_proxmox
    state["apt_updates"] = [
        {"Package": f"paket-{i:05}", "Title": "Paketbeschreibung " * 20,
         "OldVersion": "1.0", "Version": "2.0", "Origin": "Proxmox"}
        for i in range(10_000)
    ]
    assert len(json.dumps({"data": state["apt_updates"]}).encode()) > 2 * 1024 * 1024
    token = await _setup_proxmox(client, db_session, test_settings, base_url)
    headers = _auth_header(token)
    response = await client.get("/api/v1/ext/proxmox/updates", headers=headers)
    assert response.status_code == 200
    assert not response.json()["errors"]
    nodes = response.json()["nodes"]
    assert [node["node"] for node in nodes] == ["pve1"]
    for node in nodes:
        assert node["count"] == node["total"] == len(node["packages"]) == 10_000
        assert node["complete"] is True
        assert node["error"] is None
        assert node["packages"][-1]["package"] == "paket-09999"
    widget = await client.get("/api/v1/ext/proxmox/widgets/updates", headers=headers)
    assert widget.status_code == 200
    rows = widget.json()["data"]
    assert [row["node"] for row in rows] == ["pve1"]
    assert rows[0]["count"] == 10_000 and "10000" in rows[0]["summary"]


@pytest.mark.asyncio
@pytest.mark.parametrize("large", [False, True])
async def test_widget_and_large_updates_keep_the_available_snapshot(
    client, db_session, test_settings, mock_proxmox, large,  # noqa: F811
):
    base_url, state = mock_proxmox
    headers = _auth_header(await _setup_proxmox(client, db_session, test_settings, base_url))
    url = "/api/v1/ext/proxmox/updates"
    first = (await client.get(url, headers=headers)).json()["nodes"][0]
    if large:
        state["apt_updates"] = [
            {"Package": f"paket-{i}", "Title": "Paketbeschreibung" * 1000}
            for i in range(20)
        ]
        latest = (await client.get(url, headers=headers)).json()["nodes"][0]
        assert latest["complete"] and latest["count"] == 20
    else:
        response = await client.get("/api/v1/ext/proxmox/widgets/updates", headers=headers)
        latest = response.json()["data"][0]
        assert "packages" not in latest
    state["apt_updates_error"] = True
    stale = (await client.get(url, headers=headers)).json()["nodes"][0]
    assert stale["stale"] and stale["error"]
    assert stale["observed_at"] == latest["observed_at"]
    assert stale["count"] == latest["count"]
    assert stale["reboot_pending"] == latest["reboot_pending"]
    assert stale["complete"] is not large
    assert stale["packages"] == ([] if large else first["packages"])
    assert stale["packages_observed_at"] == (None if large else first["observed_at"])


@pytest.mark.asyncio
@pytest.mark.parametrize("partial", [False, True])
async def test_stale_details_keep_the_newer_reboot_status(proxmox_connector_module, monkeypatch, partial):  # noqa: F811
    from nodvard_deck_ext_proxmox import package_list, updates

    clock = SimpleNamespace(now=100.0)
    monkeypatch.setattr(updates, "time", SimpleNamespace(time=lambda: clock.now))
    api = SimpleNamespace(
        list_nodes=AsyncMock(return_value=[{"node": "pve", "status": "online"}]),
        apt_updates=AsyncMock(return_value=[]),
        node_status=AsyncMock(return_value={"current-kernel": {"release": "6.8.12-3-pve"}}),
        apt_versions=AsyncMock(return_value=[]),
        node_tasks=AsyncMock(return_value=[]),
    )
    snapshots = {}
    ctx = SimpleNamespace()
    monkeypatch.setattr(updates, "build_connectors", AsyncMock(return_value={"lab": api}))

    (first,) = (await updates.collect_updates(ctx, details=True, previous=snapshots))["nodes"]
    assert first["count"] == 0 and not first["reboot_pending"]
    clock.now = 200.0
    if partial:
        packages = package_list.PackageList([{"Package": "sample"}])
        packages.complete, packages.total = False, 2
        api.apt_updates.return_value = packages
    api.apt_versions.return_value = [{"Package": "proxmox-kernel-6.8.12-4-pve", "CurrentState": "Installed"}]
    (widget,) = (await updates.collect_updates(ctx, details=False, previous=snapshots))["nodes"]
    assert widget["count"] == int(partial) and widget["reboot_pending"]
    api.list_nodes.return_value = [{"node": "pve", "status": "offline"}]

    (stale,) = (await updates.collect_updates(ctx, details=True, previous=snapshots))["nodes"]
    assert stale["stale"] and stale["reboot_pending"]
    assert "Neustart ausstehend" in stale["summary"]
    assert stale["observed_at"] == (first["observed_at"] if partial else widget["observed_at"])
    assert stale["kernel_observed_at"] == widget["kernel_observed_at"]
    assert stale["packages_observed_at"] == first["observed_at"]
    assert ("Kernel-Stand vom" if partial else "Paketliste vom") in stale["summary"]
    assert stale["packages"] == []


class PackageStream(httpx.AsyncByteStream):
    def __init__(self, chunks, *, stalled=False):
        self.chunks = chunks
        self.stalled = stalled
        self.closed = False
        self.reads = 0

    async def __aiter__(self):
        for chunk in self.chunks:
            self.reads += 1
            yield chunk
        if self.stalled:
            await asyncio.Event().wait()

    async def aclose(self):
        self.closed = True


@asynccontextmanager
async def package_api(module, stream):
    transport = httpx.MockTransport(lambda _request: httpx.Response(200, stream=stream))
    async with httpx.AsyncClient(transport=transport) as client:
        class Http:
            def stream(self, method, url, **kwargs):
                kwargs.pop("insecure_tls", None)
                return client.stream(method, url, **kwargs)

        yield module.ProxmoxConnector(SimpleNamespace(http=Http()), base_url="https://pve", token_id="a", token_secret="b")


@pytest.mark.asyncio
@pytest.mark.parametrize("kind", ["memory", "bytes", "time"])
async def test_package_budgets_keep_results_and_close_stream(proxmox_connector_module, monkeypatch, kind):  # noqa: F811
    from nodvard_deck_ext_proxmox import package_list, updates

    wire = json.dumps({"total": 2, "data": [{"Package": "erstes"}, {"Package": "letztes"}]}).encode()
    if kind == "memory":
        monkeypatch.setattr(package_list, "MAX_MEMORY", 1200)
        stream = PackageStream([wire])
    else:
        prefix = wire[:wire.index(b', {"Package": "letztes"}') + 1]
        prefix += b" " * (65536 - len(prefix))
        stream = PackageStream([prefix, wire[len(prefix.rstrip()):]], stalled=kind == "time")
        if kind == "bytes":
            monkeypatch.setattr(package_list, "MAX_BYTES", 65536)
        else:
            stream.chunks = [prefix]
            monkeypatch.setattr(package_list, "READ_SECONDS", 0.02)
    async with package_api(proxmox_connector_module, stream) as api:
        result = await api.apt_updates("pve")
        assert result == [{"Package": "erstes"}]
        assert result.complete is False
        reason = "Zeitlimit für die Paketliste erreicht." if kind == "time" else "Größenlimit für die Paketliste erreicht."
        retry = " Versuch es später erneut." if kind == "time" else ""
        assert result.note == f"{reason} 1 von 2 Paketen gelesen.{retry}"
        api.apt_updates = AsyncMock(return_value=result)
        api.node_status = AsyncMock(return_value={})
        api.apt_versions = AsyncMock(return_value=[])
        api.node_tasks = AsyncMock(return_value=[])
        row = await updates._node_updates(api, "lab", "pve", details=True)
    assert stream.closed
    assert row["count"] == len(row["packages"]) == 1
    assert row["total"] == 2 and row["complete"] is False
    assert row["summary"] == result.note
    assert row["tone"] == "warn" and row["error"] is None


@pytest.mark.asyncio
async def test_stream_handles_utf8_and_json_separators_in_package_text(proxmox_connector_module):  # noqa: F811
    packages = [{"Package": "größe", "Title": '\"data\": [ }, ö'}]
    wire = json.dumps({"before": {"a": []}, "data": packages, "after": True}, ensure_ascii=False).encode()
    stream = PackageStream([wire[i:i + 1] for i in range(len(wire))])
    async with package_api(proxmox_connector_module, stream) as api:
        result = await api.apt_updates("pve")
    assert result == packages
    assert result.complete and result.total == 1
    assert stream.closed


@pytest.mark.asyncio
async def test_package_stream_decodes_utf8_across_blocks(proxmox_connector_module):  # noqa: F811
    prefix = b'{"data":[{"Package":"test","Title":"'
    title = "x" * (65535 - len(prefix)) + "ö"
    wire = prefix + title.encode() + b'"}]}'
    stream = PackageStream([wire[i:i + 4096] for i in range(0, len(wire), 4096)])
    async with package_api(proxmox_connector_module, stream) as api:
        result = await api.apt_updates("pve")
    assert result == [{"Package": "test", "Title": title}]
    assert result.complete


@pytest.mark.asyncio
@pytest.mark.parametrize("prefix", [b"1e", b"1e+", b"-1."])
async def test_package_stream_reads_a_number_across_blocks(proxmox_connector_module, prefix):  # noqa: F811
    first = b'{"elapsed":'
    first += b" " * (65536 - len(first) - len(prefix)) + prefix
    stream = PackageStream([first, b'2,"data":[{"Package":"test"}]}'])
    async with package_api(proxmox_connector_module, stream) as api:
        packages = await api.apt_updates("pve")
    assert packages == [{"Package": "test"}]
    assert packages.complete and stream.closed


@pytest.mark.asyncio
@pytest.mark.parametrize("response_limit", [False, True])
async def test_partial_packages_keep_reboot_information(
    proxmox_connector_module, monkeypatch, response_limit,  # noqa: F811
):
    from nodvard_deck_ext_proxmox import package_list, updates

    packages = package_list.PackageList([{"Package": "erstes"}])
    packages.complete = response_limit
    packages.total = 1 if response_limit else 2
    api = SimpleNamespace(
        list_nodes=AsyncMock(return_value=[{"node": "pve"}]),
        apt_updates=AsyncMock(return_value=packages),
        node_status=AsyncMock(return_value={"current-kernel": {"release": "6.8.12-3-pve"}}),
        apt_versions=AsyncMock(return_value=[
            {"Package": "proxmox-kernel-6.8.12-4-pve", "CurrentState": "Installed"},
        ]),
        node_tasks=AsyncMock(return_value=[]),
    )
    monkeypatch.setattr(updates, "build_connectors", AsyncMock(return_value={"lab": api}))
    if response_limit:
        monkeypatch.setattr(updates, "MAX_RESPONSE_PACKAGE_BYTES", 0)
    snapshots = {}
    ctx = SimpleNamespace()
    (row,) = (await updates.collect_updates(ctx, details=True, previous=snapshots))["nodes"]
    assert row["reboot_pending"] and not row["complete"]
    assert ("0 von 1 Paket gelesen" if response_limit else "1 von 2 Paketen gelesen") in row["summary"]
    assert "Neustart ausstehend" in row["summary"]
    assert "Neustart" in row["badge"] and "unvollständig" in row["badge"]

    api.list_nodes.return_value = [{"node": "pve", "status": "offline"}]
    (stale,) = (await updates.collect_updates(ctx, details=True, previous=snapshots))["nodes"]
    assert stale["stale"] and stale["reboot_pending"]
    assert stale["kernel_observed_at"] == row["kernel_observed_at"]
    assert "Neustart ausstehend" in stale["summary"]


@pytest.mark.asyncio
async def test_provider_keeps_partial_package_coverage(proxmox_connector_module, monkeypatch):  # noqa: F811
    from nodvard_deck_ext_proxmox import capabilities, package_list

    packages = package_list.PackageList([{"Package": "erstes"}])
    packages.total = 10000
    monkeypatch.setattr(capabilities, "build_connector", AsyncMock(return_value=SimpleNamespace(
        apt_updates=AsyncMock(return_value=packages),
    )))
    provider = capabilities.ProxmoxHostProvider(SimpleNamespace())
    names = await provider.host_updates("lab/node/pve")
    assert names == ["erstes"]
    assert names.note == "Paketliste unvollständig. 1 von 10000 Paketen gelesen."


@pytest.mark.asyncio
async def test_package_item_budget_keeps_previous_packages(proxmox_connector_module, monkeypatch):  # noqa: F811
    monkeypatch.setattr(proxmox_connector_module, "_APT_UPDATES_MAX_BYTES", 100)
    wire = json.dumps({"data": [{"Package": "erstes"}, {"Package": "groß", "Title": "x" * 1000}]}).encode()
    async with package_api(proxmox_connector_module, PackageStream([wire])) as api:
        packages = await api.apt_updates("pve")
    assert packages == [{"Package": "erstes"}]
    assert packages.note == "Größenlimit für die Paketliste erreicht. 1 Paket gelesen."


@pytest.mark.asyncio
@pytest.mark.parametrize("wire", [b'{"data":[{"Package":"a"},]}', b'{"data":[{}]}', b'{"data":[]}x', b'{"data":[]', b'{"other":[]}'])
async def test_invalid_package_stream_is_still_an_error(proxmox_connector_module, wire):  # noqa: F811
    async with package_api(proxmox_connector_module, PackageStream([wire])) as api:
        with pytest.raises(proxmox_connector_module.ProxmoxApiError, match="ungültige Paketliste"):
            await api.apt_updates("pve")


@pytest.mark.asyncio
@pytest.mark.parametrize("details", [False, True])
async def test_cluster_package_details_are_bounded(proxmox_connector_module, monkeypatch, details):  # noqa: F811
    from nodvard_deck_ext_proxmox import updates

    packages = [{"Package": "kernel", "Title": "Beschreibung" * 100}]
    api = SimpleNamespace(
        list_nodes=AsyncMock(return_value=[{"node": "pve1"}, {"node": "pve2"}]),
        apt_updates=AsyncMock(return_value=packages),
        node_status=AsyncMock(return_value={}),
        apt_versions=AsyncMock(return_value=[]),
        node_tasks=AsyncMock(return_value=[]),
    )
    snapshots = {}
    monkeypatch.setattr(updates, "build_connectors", AsyncMock(return_value={"lab": api}))
    monkeypatch.setattr(updates, "MAX_RESPONSE_PACKAGE_BYTES", 8000, raising=False)
    first, second = (await updates.collect_updates(SimpleNamespace(), details=details, previous=snapshots))["nodes"]

    if details:
        assert first["complete"] and len(first["packages"]) == 1
        assert not second["complete"] and second["packages"] == []
        assert second["total"] == 1 and second["tone"] == "warn"
        assert second["summary"] == (
            "Größenlimit für die Paketliste erreicht. 0 von 1 Paket gelesen."
        )
        api.list_nodes.return_value[1]["status"] = "offline"
        _, stale = (await updates.collect_updates(SimpleNamespace(), details=True, previous=snapshots))["nodes"]
        assert stale["stale"] and not stale["complete"] and stale["packages"] == []
        assert stale["badge"] == "unvollständig (alt)"
    else:
        assert first["count"] == second["count"] == 1
        assert all(snapshot.details is None and "packages" not in snapshot.summary for snapshot in snapshots.values())
