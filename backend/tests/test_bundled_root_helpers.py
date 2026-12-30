"""Die mitgelieferten Hilfsskripte (`extensions/<id>/root-helper/<id>-root.sh`): Der Kern nimmt sie an, sie laufen mit
`sh` und `dash`, kennen nur ihre festen Unterbefehle, und jede Änderung am Text braucht eine neue Version.

Liest nur Dateien und Manifeste (kein Import der Module)."""

from __future__ import annotations

import shutil
import subprocess
import sys
from pathlib import Path

import pytest
from nodvard_deck.ext import discovery
from nodvard_deck.ext.root_helpers import (
    MAX_HELPER_BYTES,
    RootHelperFile,
    read_root_helper,
)

REPO_EXTENSIONS_DIR = Path(__file__).resolve().parents[2] / "extensions"

PINNED = {
    ("docker", 1): "6106247478608e47ce207d1e4788994e6d22cbaa06ffd6b87b0b910487db3798",
    ("docker", 2): "5f63ab05bc8dc3f55a3527363ab07cad9ff4863fcc0c3092e6e1e788db8cee36",
    ("docker", 3): "ef0679f8778cb9e8d9e0b2c90ea43e55fd0b4f79d73ab136a910d8a547fe1209",
    ("docker", 4): "ec2dc296c37cf95391dd14d447285faa9d42b7bb8936c633ac051e3440204a92",
    ("docker", 5): "c991c4369b51738a58fefc83794b42f902408750d87e74f56ce634477bf18920",
    ("docker", 6): "116e1056dd41d18ab4b64f43ed931793753aa54c7813e3a9b24dc6e66cddc461",
    ("docker", 7): "37d23adfedfc91e4f9e1d6fb27cba48b03f133f9b34ed17c7090fbbb4b288d4b",
    ("docker", 8): "ae726a943ba83eefc57e0890a1935ae1dcd1fb10ad07222696b12c11e9aa6974",
    ("docker", 9): "235fa1ddc7863f1db0a474f3c4f1a12141e51848ede7c394629029634752a1b1",
    ("shield", 1): "56f2bbd11188f6321d2ecca26d84db614bcf7c0814326f262d687b90264652ef",
    ("shield", 2): "06cbf646edf4ee9bc9e265b226b56d4d71822c2ee67d9a9d5d61c7f234c58d14",
    ("shield", 3): "40ba30ad425c6b28600a2838a844a122305911c9533f7df98784c4ae59ce004b",
    ("shield", 4): "2b9bffc8917b4e577b182b0ea74c6df6695a027debee5b23260a749cd7f55fde",
    ("shield", 5): "cac87e20526537fae116290cdf4617b1022a63fd75b2affd5bdca043bde3a47f",
    ("shield", 6): "4baf012fb416bb379a1daa7a86a37b4e224c73c106809766ec8b6e1513089d82",
    ("shield", 7): "54770d1dcd354a8128de17ae3bfa9921f94d798ef4b002fd45037a462d7429cd",
    ("shield", 8): "71831cb3321faed7a0e8eeed95738a7f3dc9b5ca35b0b93601c421377798343b",
    ("shield", 9): "e43e74ef220bfef0688ce445dad1dcb132e082879b124b58445e87e142e7bdb1",
    ("shield", 10): "fe89e36676a35c5d79b60b0a487304b9ff2d16771bb2101a04204304f5c71c60",
    ("shield", 11): "1874a17edd615a3b28d5b7d98ec9114df96ce5ac09085a4636887a870764ce2c",
    ("shield", 12): "1dcd2653cde62af3ea611f97f268f0f421df5e488553f24d6a6daa23e095f886",
    ("shield", 13): "9b24a3da3355d3daf1a47370df5e8cf3912e85ac7540432e0940e736ff78b4cb",
    ("shield", 14): "d41c9c5a3fcc99f382843e39b0186f63759a3f57931528935a5bcd74ca0dff4e",
    ("shield", 15): "d1a5a9963ab8196c9a57a44c916a723ca2d500dc34ffce2eb63a0bf1e01b3e70",
    ("shield", 16): "3cce326a354a17f5be53a36f79a53503e2685b704b7ab64cee2cfd5ab7e22370",
    ("shield", 17): "0e87b96d55042c35c721fceeb4fd2b643b490fa5ab2cc15ec31acdfb93784022",
    ("shield", 18): "18b2428d10d3924e630063807aeee20c54459b63183633fab2c4ce38538bc5a2",
    ("shield", 19): "d7879005a264341639ab5806b72e051e77fc3b21069ad744652ee2ad8988bbd0",
    ("shield", 20): "434c219f50a56eb154f07b0d0623486ac84dec73cf75e4184aa1883c63ef4acd",
    ("shield", 21): "1e5c6da4f1d9763ae6a08bf52d04da6fba92ff59f928d6d056103176e975963d",
    ("shield", 22): "22812fb14f86db16b45575e527b38988055686d14377b853478146446a4511d6",
    ("shield", 23): "2fd9e30dbc3b1798d3de5efd97ee99e2c1fef1a6fad84c43a797951b3877a7b3",
    ("shield", 24): "553bf85e5c17a7d69ce7b95e057ba81480cdb1792392d2920987a3972e60f864",
    ("shield", 25): "4810fc947715c3e5eb86fc2b058085d997b16d59a963a2148be1f0a41c1f854f",
    ("shield", 26): "936ebf9cd119e7299070dcba2d0a352a710743a9969a5f8db37be65129f7d3f1",
    ("shield", 27): "b6bd3f37a16e2fa03d0868af413c9d05867d32221ba8b7a62dfd73d2aa5c47d4",
    ("shield", 28): "fd61282af406c814381eddd24be8a123d79a3f51d07c83640c93f082a4b7ddb1",
    ("shield", 29): "586db6fc85a8779539fa607a27e5f8d34c129ea9ebd6b1bb87bed25818f9da91",
    ("shield", 30): "ce893253a84404cc496dd9fb0d93f1d8cdab9f114815ef0d36a824982bfd55d5",
    ("shield", 31): "97b957bc450f0c9fec6db3f4a4f6618e39994fa35242e1c56a0b4486d6a13724",
    ("shield", 32): "18ad2caa97ba4209e114409730e77e27e0863a5561d00388e5b3143223d00617",
    ("shield", 34): "386853c83d39575d604ab94fef0f5287af5cd82f14610e0d928a4262a22e5397",
    ("shield", 35): "84912122584917a3bdc2879db7149e6617229594ed18e00cfffc6d6bc555cf48",
    ("shield", 36): "c59c629a0fbbb447beedf58c0c58e74b6f48335479e94cb48296cd00b7d32272",
    ("shield", 37): "2c4ce78e30587d2284461eca518875636e812b1bf4bcb3ecfe2a6528a694463c",
    ("shield", 38): "22006f963a63cb8dbbc20c99aacb795e28408d32c8f725ddbd82931c00da8b5e",
    ("shield", 39): "f78fb995db612a2b11a97dbc75d8e22a49b3bd676d4ff6f104b2ef0ffbec8b6f",
    ("shield", 40): "22710f104436034180793c20a5146d5b18ce1348b97bf01375f9a062c8d16758",
    ("shield", 41): "de2d78fd5bef7812109634e2a50c83cf8821fcbe34764aac59eb9f0321c733bc",
    ("shield", 42): "69d049ca85508508864e8803bbb97b0234efcb45239e18d6f6b1f16ceb245da4",
    ("shield", 43): "0148c39140979ee17f94a9450823393e102976f63807798c23592c80fbe238a7",
    ("shield", 44): "4e13b1940b2887d11732025ea872b2e17948a6b7e6d7c62d1d8b5994095d8e93",
    ("shield", 45): "bdf4b3a233afd9b3a257b8578fa9c2df8efa2ff5a7127510a69eb21b83a0ac36",
    ("shield", 46): "0fcb7c27613eefe7e0617a46c628a84adea94df7712b997c5da2b82a11d899b0",
    ("shield", 47): "6203a24353f2ef5ec2d3c83f38cb6b51c8a8ea56cba840a4b155d7976c2833d3",
    ("shield", 48): "7ae58a5e01fbac9e567df5384d4639a7ce4f45e927d19e958d9660bce0fe00bc",
    ("shield", 49): "736aa01eaba1eef99f895b94c67b42d538d21888d80ff301f36b914e054862da",
    ("system", 1): "dbae0a1432917b084dbe06cf43a155bfc0d7de38dfa06342267e545e09004368",
    ("system", 2): "116c19ce9b50057456f4cd1b35091564f6d7ce327aea086f9c965e3c2330c994",
    ("system", 3): "36ab4f91a5986b375570e7150b47be513c04ee588e70668a7a8bbf17523d051c",
}
"""Prüfsumme je (Modul, Version). Ein Server mit Version n hat genau diesen Text; ein geänderter Text mit derselben Zahl
würde dort nie als veraltet erkannt. Also: Text geändert → `HELPER_VERSION` im Skript und `version` in `extension.toml`
um eins erhöhen und hier eine neue Zeile eintragen (alte Zeilen bleiben stehen)."""

CALLS_ANY_VERSION_CHECKED: dict[str, int] = {}
"""Module mit `calls_any_version` und die Version, bis zu der geprüft ist, dass jede ältere Fassung alle ihre Aufrufe
beantwortet. Neue Version mit neuem Unterbefehl: Merkmal überdenken, dann hier eintragen."""

USAGE_EXIT = 64


def _helpers() -> dict[str, RootHelperFile]:
    found = [d for d in discovery.scan_directory(REPO_EXTENSIONS_DIR) if d.ok]
    with_spec = [d for d in found if d.manifest.root_helper is not None]
    helpers = {d.id: read_root_helper(d) for d in with_spec}
    assert all(helpers.values()), f"vom Kern abgelehnt: {[k for k, v in helpers.items() if v is None]}"
    return helpers  # type: ignore[return-value]


def test_every_module_calling_any_version_was_checked_at_its_current_version():
    found = {ext_id: helper.version for ext_id, helper in _helpers().items() if helper.calls_any_version}
    assert found == CALLS_ANY_VERSION_CHECKED


def test_docker_declares_partial_compatibility():
    helper = _helpers()["docker"]
    assert not helper.calls_any_version
    assert helper.features_since == {"Boot-ID prüfen": 4, "Container stoppen": 7}


def test_only_docker_works_without_the_full_rule_fallback():
    assert {ext_id for ext_id, helper in _helpers().items() if not helper.sudo_fallback} == {"docker"}


def _shells() -> list[str]:
    shells = [path for name in ("sh", "dash") if (path := shutil.which(name))]
    if sys.platform == "win32" or not shells:
        pytest.skip("braucht eine POSIX-Shell")
    return shells


def test_exactly_the_modules_with_root_commands_bring_a_helper():
    assert sorted(_helpers()) == ["docker", "shield", "system"]


def test_every_helper_is_pinned_to_its_version():
    for ext_id, helper in _helpers().items():
        pinned = PINNED.get((ext_id, helper.version))
        assert pinned is not None, f"{ext_id}: neue Version {helper.version}, Prüfsumme {helper.sha256} in PINNED eintragen"
        assert helper.sha256 == pinned, (
            f"{ext_id}: Text geändert, aber Version {helper.version} gleich geblieben. HELPER_VERSION im Skript und "
            "root_helper.version in extension.toml erhöhen, dann die neue Prüfsumme in PINNED eintragen."
        )


@pytest.mark.parametrize(("version", "sha"), [
    (32, "18ad2caa97ba4209e114409730e77e27e0863a5561d00388e5b3143223d00617"),
    (34, "386853c83d39575d604ab94fef0f5287af5cd82f14610e0d928a4262a22e5397"),
    (35, "84912122584917a3bdc2879db7149e6617229594ed18e00cfffc6d6bc555cf48"),
    (36, "c59c629a0fbbb447beedf58c0c58e74b6f48335479e94cb48296cd00b7d32272"),
    (37, "2c4ce78e30587d2284461eca518875636e812b1bf4bcb3ecfe2a6528a694463c"),
    (38, "22006f963a63cb8dbbc20c99aacb795e28408d32c8f725ddbd82931c00da8b5e"),
    (39, "f78fb995db612a2b11a97dbc75d8e22a49b3bd676d4ff6f104b2ef0ffbec8b6f"),
    (40, "22710f104436034180793c20a5146d5b18ce1348b97bf01375f9a062c8d16758"),
    (41, "de2d78fd5bef7812109634e2a50c83cf8821fcbe34764aac59eb9f0321c733bc"),
    (42, "69d049ca85508508864e8803bbb97b0234efcb45239e18d6f6b1f16ceb245da4"),
    (43, "0148c39140979ee17f94a9450823393e102976f63807798c23592c80fbe238a7"),
    (44, "4e13b1940b2887d11732025ea872b2e17948a6b7e6d7c62d1d8b5994095d8e93"),
    (45, "bdf4b3a233afd9b3a257b8578fa9c2df8efa2ff5a7127510a69eb21b83a0ac36"),
])
def test_shield_keeps_released_helper_checksums(version, sha):
    assert PINNED[("shield", version)] == sha


def test_shield_helper_has_no_intermediate_versions():
    assert _helpers()["shield"].version == 49
    assert {version for ext_id, version in PINNED if ext_id == "shield" and version > 32} == set(range(34, 50))


def test_shield_helper_fits_the_installation_limit():
    script = REPO_EXTENSIONS_DIR / "shield" / "root-helper" / "shield-root.sh"
    assert script.stat().st_size == len(_helpers()["shield"].text.encode("ascii")) <= MAX_HELPER_BYTES


def test_shield_helper_replaces_version_35():
    assert _helpers()["shield"].version > 35


def test_shield_pins_only_released_helpers_and_the_bundled_version():
    bundled_version = _helpers()["shield"].version
    versions = {version for ext_id, version in PINNED if ext_id == "shield"}
    assert versions == set(range(1, bundled_version + 1)) - {33}


@pytest.mark.parametrize(("installed", "sha"), [
    *((version, PINNED[("docker", version)]) for version in range(2, 9)),
    # Die Vorabfassungen aus PR #1020 hatten dieselben Versionsnummern wie die Helfer auf main.
    (4, "694945a6870791def5b4af4fe6e28cc27b4dab60c9bb719d090c48977093d79b"),
    (5, "4d37715f720086a09da7dcf1d692a5019b6a7c7df47d57ac603771a47d38db5f"),
    ("current", None),
])
def test_docker_helper_upgrade_keeps_root_access(installed, sha):
    from nodvard_deck.services import host_check

    helper = _helpers()["docker"]
    older = installed != "current"
    version = installed if older else helper.version
    if not older:
        sha = helper.sha256
    output = (
        f"@@nd-path {helper.install_path}\n@@nd-version {version}\n@@nd-sha {sha}\n"
        f"@@nd-owner ok\n@@nd-sudo\n(root) NOPASSWD: {helper.install_path}\n"
    )
    seen = host_check.parse_helper_check(output, [helper])
    sudo_lines = host_check.split_sudo_lines(output)
    state = host_check._State()
    state.sudo_full = False
    state.helper_rules = True

    host_check._step_helpers(state, "deck", [helper], host_check._HelperAnswer(seen, sudo_lines))

    assert host_check._helper_ready(helper, seen[helper.install_path])
    assert state.items[0].status == ("warn" if older else "ok")
    assert state.helper_stale == ({"docker": helper.version} if older else {})
    assert state.helper_still_used == (["docker"] if older else [])
    if older:
        assert f"Veraltet: Version {version} auf dem Server, dieses Dashboard bringt Version {helper.version} mit." in (
            state.items[0].detail
        )
        assert ("teilweise nutzbar" in state.items[0].detail) is (version < 7)
        assert ("Container stoppen ab Version 7" in state.items[0].detail) is (version < 7)
        assert ("Boot-ID prüfen ab Version 4" in state.items[0].detail) is (version < 4)


@pytest.mark.parametrize(("version", "sha"), [
    (32, "18ad2caa97ba4209e114409730e77e27e0863a5561d00388e5b3143223d00617"),
    (34, PINNED[("shield", 34)]),
    (35, PINNED[("shield", 35)]),
    (36, PINNED[("shield", 36)]),
    (37, PINNED[("shield", 37)]),
    (38, PINNED[("shield", 38)]),
    (39, PINNED[("shield", 39)]),
    (40, PINNED[("shield", 40)]),
    (41, PINNED[("shield", 41)]),
    (42, PINNED[("shield", 42)]),
    (43, PINNED[("shield", 43)]),
    (44, PINNED[("shield", 44)]),
    (45, PINNED[("shield", 45)]),
    (46, PINNED[("shield", 46)]),
    (47, PINNED[("shield", 47)]),
    (48, PINNED[("shield", 48)]),
])
def test_shield_helper_upgrade_replaces_older_versions(version, sha):
    from nodvard_deck.services import host_check

    helper = _helpers()["shield"]
    assert helper.version > version
    output = (
        f"@@nd-path {helper.install_path}\n@@nd-version {version}\n@@nd-sha {sha}\n"
        f"@@nd-owner ok\n@@nd-sudo\n(root) NOPASSWD: {helper.install_path}\n"
    )
    seen = host_check.parse_helper_check(output, [helper])
    sudo_lines = host_check.split_sudo_lines(output)
    state = host_check._State()
    state.sudo_full = False
    state.helper_rules = True

    host_check._step_helpers(state, "deck", [helper], host_check._HelperAnswer(seen, sudo_lines))

    assert state.items[0].status == "warn"
    assert state.helper_stale == {"shield": helper.version}


def test_shield_ssh_settings_helper_replaces_version_21():
    assert _helpers()["shield"].version > 21


@pytest.mark.parametrize("installed_version", [28, 30, 32, 34, 35, 36, 37, 38, 39, 40, 41, 42, 43, 44, 45])
@pytest.mark.asyncio
async def test_shield_upgrade_restores_a_dismissed_setup_hint(db_session, installed_version):
    from nodvard_deck.models import Host
    from nodvard_deck.services import helper_hints, host_check

    helper = _helpers()["shield"]
    host = Host(name="shield-server", address="127.0.0.1")
    db_session.add(host)
    await db_session.flush()

    def helpers_for(_host):
        return [helper]

    dismissed_version = 44 if installed_version == 44 else 31
    await helper_hints.record(db_session, host.id, {"shield": dismissed_version}, without_root=True)
    assert await helper_hints.dismiss(db_session, host.id)
    assert await helper_hints.current_hints(db_session, helpers_for) == []

    output = (
        f"@@nd-path {helper.install_path}\n@@nd-version {installed_version}\n"
        f"@@nd-sha {PINNED[('shield', installed_version)]}\n@@nd-owner ok\n"
        f"@@nd-sudo\n(root) NOPASSWD: {helper.install_path}\n"
    )
    seen = host_check.parse_helper_check(output, [helper])
    state = host_check._State()
    state.sudo_full = False
    state.helper_rules = True
    host_check._step_helpers(
        state, "deck", [helper], host_check._HelperAnswer(seen, host_check.split_sudo_lines(output)),
    )
    await helper_hints.record(db_session, host.id, state.helper_stale, without_root=state.helper_without_root)
    hints = await helper_hints.current_hints(db_session, helpers_for)

    assert [(hint.host_id, hint.modules, hint.without_root) for hint in hints] == [
        (host.id, [helper.ext_name], True),
    ]
    assert state.items[0].status == "warn"
    assert f"Veraltet: Version {installed_version} auf dem Server" in state.items[0].detail


def test_shield_setup_includes_the_bundled_helper_without_full_sudo():
    from nodvard_deck.services.host_setup import build_setup_script

    helper = _helpers()["shield"]
    key = "ssh-ed25519 AAAAC3NzaC1lZDI1NTE5AAAAIPlatzhalterPlatzhalterPlatzhalterPlatzhalter deck@pi"
    script, _ = build_setup_script("deck", key, sudo=True, full_sudo=False, helpers=[helper])
    assert "shield-root" in script
    assert helper.sha256 in script
    assert "NOPASSWD: ALL" not in script


def test_all_helpers_fit_into_one_setup_command():
    """Alle Skripte reisen base64-kodiert in einem Einrichtungsbefehl mit, der als ein Argument an `sh -c` geht (Linux
    erlaubt 128 KiB je Argument). Mit etwas Luft für weitere Unterbefehle."""
    from nodvard_deck.services.host_setup import MAX_ONE_LINER, build_setup_script

    key = "ssh-ed25519 AAAAC3NzaC1lZDI1NTE5AAAAIPlatzhalterPlatzhalterPlatzhalterPlatzhalter deck@pi"
    _, one_liner = build_setup_script("deck", key, sudo=True, helpers=list(_helpers().values()))
    assert len(one_liner.encode()) <= MAX_ONE_LINER * 0.8
    assert all(len(h.text) <= MAX_HELPER_BYTES for h in _helpers().values())


@pytest.mark.parametrize("full_sudo", [True, False], ids=["volle-regel", "nur-hilfsskripte"])
def test_setup_command_length_with_shield(capsys, full_sudo):
    from nodvard_deck.services.host_setup import build_setup_script

    helpers = _helpers()
    assert "shield" in helpers
    key = "ssh-ed25519 AAAAC3NzaC1lZDI1NTE5AAAAIPlatzhalterPlatzhalterPlatzhalterPlatzhalter deck@pi"
    _, command = build_setup_script("deck", key, sudo=True, full_sudo=full_sudo, helpers=list(helpers.values()))
    size = len(command.encode("utf-8"))
    with capsys.disabled():
        print(f"Einrichtungsbefehl (full_sudo={full_sudo}): {len(command)} Zeichen, {size} Bytes (UTF-8)")
    assert size <= 77_000


def test_the_file_name_matches_the_place_on_the_server():
    for ext_id, helper in _helpers().items():
        assert helper.install_path == f"/usr/local/lib/nodvard-deck/{ext_id}-root"
        assert (REPO_EXTENSIONS_DIR / ext_id / "root-helper" / f"{ext_id}-root.sh").is_file()


def test_no_eval_and_no_foreign_text_for_a_shell():
    for ext_id, helper in _helpers().items():
        code = [line.strip() for line in helper.text.splitlines() if not line.lstrip().startswith("#")]
        for line in code:
            assert "eval" not in line.split(), (ext_id, line)
            assert "sh -c" not in line and "bash -c" not in line, (ext_id, line)
        assert "PATH=/usr/sbin:/usr/bin:/sbin:/bin" in code, ext_id
        assert "set -eu" in code, ext_id


def _run(shell: str, script: str, *args: str) -> subprocess.CompletedProcess[str]:
    # Fremder PATH, fremde Trennzeichen und Sprache: Das Skript setzt alles selbst. Die Sprache über LANG, nicht LC_ALL:
    # Eine bash als `sh` warnt sonst schon beim Start auf stderr, wenn es die Sprache dort nicht gibt.
    return subprocess.run(
        [shell, script, *args], capture_output=True, text=True, timeout=30, check=False,
        env={"PATH": "/nicht-da", "IFS": "x", "LANG": "de_DE.UTF-8"},
    )


def test_the_helpers_run_in_every_posix_shell():
    for shell in _shells():
        for ext_id, helper in _helpers().items():
            script = str(REPO_EXTENSIONS_DIR / ext_id / "root-helper" / f"{ext_id}-root.sh")
            syntax = subprocess.run([shell, "-n", script], capture_output=True, text=True, timeout=30, check=False)
            assert syntax.returncode == 0, (shell, ext_id, syntax.stderr)

            version = _run(shell, script, "version")
            assert (version.returncode, version.stdout, version.stderr) == (0, f"{helper.version}\n", ""), (shell, ext_id)

            for args in ([], ["version", "x"], ["gibt-es-nicht"], ["VERSION"], ["version;id"], ["--help"]):
                refused = _run(shell, script, *args)
                assert refused.returncode == USAGE_EXIT, (shell, ext_id, args, refused.stdout, refused.stderr)
                assert refused.stdout == "", (shell, ext_id, args)
                assert refused.stderr.startswith(f"{ext_id}-root: "), (shell, ext_id, args, refused.stderr)
