"""Portainer-Ersatz: Container-Details, Docker-Speicher, Aufräumen.

Die df-/images-Zeilen sind echte Ausgaben von Docker 29.8 auf einem Raspberry Pi,
nur die Image-Liste gekürzt."""

from __future__ import annotations

import sys

import pytest
from docker_stack_fakes import EXT_DIR


@pytest.fixture(autouse=True, scope="module")
def _ext_docker_on_path():
    with pytest.MonkeyPatch.context() as mp:
        mp.syspath_prepend(str(EXT_DIR / "src"))
        yield
    for name in list(sys.modules):
        if name.startswith("nodvard_deck_ext_docker"):
            del sys.modules[name]


def _mod():
    from nodvard_deck_ext_docker import docker_details

    return docker_details


DF = """{"Active":"5","Reclaimable":"393.1MB (10%)","Size":"3.866GB","TotalCount":"7","Type":"Images"}
{"Active":"5","Reclaimable":"0B (0%)","Size":"131MB","TotalCount":"5","Type":"Containers"}
{"Active":"1","Reclaimable":"155.1MB (97%)","Size":"159MB","TotalCount":"4","Type":"Local Volumes"}
{"Active":"0","Reclaimable":"9.113GB","Size":"10.15GB","TotalCount":"388","Type":"Build Cache"}
"""

IMAGES = """{"Containers":"1","CreatedSince":"2 minutes ago","ID":"f6ded99b9c2f","Repository":"lattice","Size":"658MB","Tag":"latest"}
{"Containers":"0","CreatedSince":"7 days ago","ID":"87b0f9cd90fc","Repository":"lattice","Size":"379MB","Tag":"pi-test"}
{"Containers":"0","CreatedSince":"7 days ago","ID":"294b683cb724","Repository":"alpine","Size":"13.6MB","Tag":"latest"}
{"Containers":"0","CreatedSince":"3 weeks ago","ID":"0badc0ffee00","Repository":"<none>","Size":"1.2GB","Tag":"<none>"}
kaputte Zeile
"""


def test_system_df_shows_size_and_what_can_be_freed():
    rows = {r["type"]: r for r in _mod().parse_system_df(DF)}
    assert rows["Build Cache"] == {
        "type": "Build Cache", "label": "Build-Cache", "total": 388, "active": 0,
        "size": 10_150_000_000, "reclaimable": 9_113_000_000,
    }
    assert rows["Images"]["reclaimable"] == 393_100_000
    assert rows["Containers"]["reclaimable"] == 0
    assert rows["Local Volumes"]["label"] == "Volumes"


def test_images_unused_first_largest_first_and_old_docker_without_counts():
    images = _mod().parse_images(IMAGES)
    assert [(i["name"], i["in_use"]) for i in images] == [
        (None, False), ("lattice:pi-test", False), ("alpine:latest", False), ("lattice:latest", True),
    ]
    assert images[0]["dangling"] is True and images[0]["size"] == 1_200_000_000
    old = _mod().parse_images('{"Containers":"N/A","ID":"abc","Repository":"nginx","Size":"187MB","Tag":"1.27"}')
    assert old[0]["in_use"] is None


NAMED_29 = (
    '{"Containers":"1","CreatedAt":"2026-10-12 23:11:32 +0200 CEST","CreatedSince":"4 weeks ago","Digest":"<none>",'
    '"ID":"f6ded99b9c2f","Repository":"app-a","SharedSize":"N/A","Size":"658MB","Tag":"latest","UniqueSize":"N/A"}\n'
)
DANGLING_29 = (
    '{"Containers":"0","CreatedAt":"2026-10-12 23:11:32 +0200 CEST","CreatedSince":"4 weeks ago","Digest":"<none>",'
    '"ID":"368f633203d4","Repository":"<none>","SharedSize":"N/A","Size":"11.3MB","Tag":"<none>","UniqueSize":"N/A"}\n'
    '{"Containers":"0","CreatedAt":"2026-10-12 23:10:02 +0200 CEST","CreatedSince":"4 weeks ago","Digest":"<none>",'
    '"ID":"0badc0ffee00","Repository":"<none>","SharedSize":"N/A","Size":"141MB","Tag":"<none>","UniqueSize":"N/A"}\n'
)


def test_dangling_images_come_from_the_filtered_list():
    images = _mod().parse_images(NAMED_29, DANGLING_29)
    assert [(i["id"], i["name"], i["dangling"]) for i in images] == [
        ("0badc0ffee00", None, True), ("368f633203d4", None, True), ("f6ded99b9c2f", "app-a:latest", False),
    ]
    assert _mod().parse_images(NAMED_29) == [images[2]]


def test_dangling_images_listed_twice_count_once():
    images = _mod().parse_images(NAMED_29 + DANGLING_29, DANGLING_29)
    assert sorted(i["id"] for i in images) == ["0badc0ffee00", "368f633203d4", "f6ded99b9c2f"]


def test_inspect_is_a_whitelist_env_values_never_leave():
    raw = {
        "Name": "/nextcloud-db",
        "Image": "sha256:5f3a9c1b7d4e8f00112233445566778899aabbccddeeff",
        "Created": "2026-09-01T10:00:00.000Z",
        "RestartCount": 2,
        "State": {"Running": True, "StartedAt": "2026-09-24T07:00:00Z", "FinishedAt": "0001-01-01T00:00:00Z",
                  "ExitCode": 0, "OOMKilled": False, "Health": {"Status": "healthy"}},
        "Config": {
            "Image": "postgres:16",
            "Env": ["POSTGRES_PASSWORD=GEHEIM", "DATABASE_URL=postgres://u:" + "GEHEIM@db/x", "TZ=Europe/Berlin", "PATH=/usr/bin"],
            "Cmd": ["postgres", "--password=GEHEIM"],
            "Labels": {"com.docker.compose.project": "nextcloud", "com.docker.compose.service": "db",
                       "com.docker.compose.project.working_dir": "/opt/nextcloud"},
        },
        "HostConfig": {"RestartPolicy": {"Name": "unless-stopped"}, "Privileged": False, "NetworkMode": "nextcloud_default", "Memory": 0},
        "NetworkSettings": {
            "Ports": {"5432/tcp": [{"HostIp": "0.0.0.0", "HostPort": "5432"}, {"HostIp": "::", "HostPort": "5432"}],
                      "9187/tcp": None},
            "Networks": {"nextcloud_default": {"IPAddress": "172.20.0.2"}},
        },
        "Mounts": [
            {"Type": "volume", "Name": "nextcloud_db", "Source": "/var/lib/docker/volumes/nextcloud_db/_data", "Destination": "/var/lib/postgresql/data", "RW": True},
            {"Type": "bind", "Source": "/etc/localtime", "Destination": "/etc/localtime", "RW": False},
        ],
    }
    out = _mod().summarize_inspect(raw)
    assert "GEHEIM" not in repr(out), "weder Env-Werte noch Befehlszeile duerfen die Extension verlassen"
    assert out["env_keys"] == ["DATABASE_URL", "PATH", "POSTGRES_PASSWORD", "TZ"]
    assert out["name"] == "nextcloud-db"
    assert out["image_id"] == "5f3a9c1b7d4e"
    assert (out["finished_at"], out["exit_code"], out["health"]) == (None, None, "healthy")
    assert (out["restart_policy"], out["restart_count"], out["memory_limit"]) == ("unless-stopped", 2, None)
    assert out["ports"] == [{"container": "5432/tcp", "published": ["5432"]}, {"container": "9187/tcp", "published": []}]
    assert out["mounts"] == [
        {"type": "volume", "source": "nextcloud_db", "destination": "/var/lib/postgresql/data", "read_only": False},
        {"type": "bind", "source": "/etc/localtime", "destination": "/etc/localtime", "read_only": True},
    ]
    assert out["networks"] == [{"name": "nextcloud_default", "ip": "172.20.0.2"}]
    assert out["compose"] == {"project": "nextcloud", "service": "db", "working_dir": "/opt/nextcloud"}


def test_stopped_container_shows_exit_and_oom():
    out = _mod().summarize_inspect({
        "State": {"Running": False, "StartedAt": "2026-09-24T07:00:00Z", "FinishedAt": "2026-09-24T08:00:00Z", "ExitCode": 137, "OOMKilled": True},
        "Config": {}, "HostConfig": {}, "NetworkSettings": {},
    })
    assert (out["finished_at"], out["exit_code"], out["oom_killed"], out["compose"]) == ("2026-09-24T08:00:00Z", 137, True, None)


@pytest.mark.parametrize("ports", [None, {}, {"80/tcp": None}])
def test_stopped_details_use_configured_port_bindings(ports):
    out = _mod().summarize_inspect({
        "State": {"Running": False},
        "HostConfig": {"PortBindings": {"80/tcp": [{"HostIp": "127.0.0.1", "HostPort": "8080"}]}},
        "NetworkSettings": {"Ports": ports},
    })
    assert out["ports"] == [{"container": "80/tcp", "published": ["127.0.0.1:8080"]}]


def test_operate_details_include_configured_ports():
    assert '"PortBindings":{{json .PortBindings}}' in _mod().DETAILS_FORMAT


def test_digest_image_without_tag_shows_repository():
    images = _mod().parse_images('{"ID":"abcdef123456","Repository":"app","Tag":"<none>"}')
    assert images[0]["name"] == "app"


@pytest.mark.parametrize("running,host_config,unknown", [
    (False, {}, True),
    (False, {"PortBindings": None}, False),
    (False, {"PortBindings": {}}, False),
    (True, {}, False),
    (False, {"NetworkMode": "host"}, False),
])
def test_details_distinguish_unknown_ports_from_empty_ports(running, host_config, unknown):
    out = _mod().summarize_inspect({
        "State": {"Running": running}, "HostConfig": host_config, "NetworkSettings": {"Ports": {}},
    })
    assert out["ports"] == []
    assert out["ports_unknown"] is unknown
