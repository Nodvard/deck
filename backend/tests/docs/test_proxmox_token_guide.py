import shlex
import unittest
from pathlib import Path


GUIDE = Path(__file__).resolve().parents[3] / "docs/en/PROXMOX-TOKEN.md"
GERMAN_GUIDE = GUIDE.parents[1] / "10-PROXMOX-TOKEN.md"


def test_german_certificate_step_keeps_list_indentation():
    guide = GERMAN_GUIDE.read_text(encoding="utf-8")
    step = guide.split("\n3. **Fingerabdruck vergleichen.**", 1)[1].split("\n4. ", 1)[0]
    for line in step.splitlines()[1:]:
        if line.strip():
            assert line.startswith("   "), line


class TestProxmoxTokenGuide(unittest.TestCase):
    @classmethod
    def setUpClass(cls):
        guide = GUIDE.read_text(encoding="utf-8")
        cls.quick_setup = guide.split("## Quick way: connect with a password\n", 1)[1].split("\n## ", 1)[0]
        cls.quick_text = " ".join(cls.quick_setup.split())

    def test_password_setup_recommends_https_to_deck(self):
        before_steps = self.quick_text.split("1. Page", 1)[0]
        self.assertIn("Open Nodvard Deck over HTTPS before entering", before_steps)
        self.assertIn("unencrypted from your browser to Nodvard Deck", before_steps)
        self.assertIn("[manual API token setup](#which-variant)", before_steps)

    def test_new_storage_command_uses_the_current_backup_token(self):
        command = next(
            line for line in self.quick_setup.splitlines()
            if line.startswith("pveum acl modify /storage/") and "--tokens" in line
        )
        active_token = "nodvard-backup@pve!deck-2"
        args = shlex.split(command.replace("BACKUP_TOKEN_ID", active_token))
        self.assertEqual(args[args.index("--tokens") + 1], active_token)
        self.assertIn("**API token ID**", self.quick_text)
        self.assertIn("**Settings → Extensions → Proxmox-Backups → Configure**", self.quick_text)

    def test_new_storage_commands_are_limited_to_automatic_control_access(self):
        before_commands = self.quick_text.split("If you add another backup storage later,", 1)[1]
        before_commands = before_commands.split("```bash", 1)[0]
        self.assertIn("only if the current backup token was automatically set up with", before_commands)
        self.assertIn('"View and control"', before_commands)
        self.assertIn("token belongs to `nodvard-backup@pve`", before_commands)

    def test_old_token_list_warns_about_manually_created_tokens(self):
        old_tokens = self.quick_text.split("**Old tokens.**", 1)[1].split("**Undo:", 1)[0]
        self.assertIn("`deck` or `deck-` followed by", old_tokens)
        self.assertIn("manually created tokens", old_tokens)
        self.assertIn("Before deleting a token", old_tokens)
        self.assertIn("scripts or other Nodvard Deck instances", old_tokens)

    def test_existing_users_can_keep_password_access(self):
        self.assertIn("creates `nodvard@pve` without a password", self.quick_text)
        self.assertIn("re-enabling a disabled account can restore password-based sign-in", self.quick_text)
        self.assertIn("`nodvard-backup@pve` (same password and reactivation rules", self.quick_text)

    def test_vault_conflicts_distinguish_new_existing_and_backup_connections(self):
        self.assertIn("a new Proxmox connection with a short name you enter", self.quick_text)
        self.assertIn("stops before sending the password to Proxmox", self.quick_text)
        self.assertIn("an existing connection, Deck detects the conflict when saving", self.quick_text)
        self.assertIn("HTTP 409", self.quick_text)
        self.assertIn("HTTP 200 with a warning, without saving a backup connection", self.quick_text)

    def test_vault_conflict_name_change_is_limited_to_new_connections(self):
        advice = next(line for line in self.quick_setup.splitlines() if "The message explains how" in line)
        self.assertIn("new connection", advice)
        self.assertIn("existing connection", advice)
        self.assertIn("keep its short name", advice)
