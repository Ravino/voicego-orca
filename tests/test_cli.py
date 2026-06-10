# SPDX-License-Identifier: AGPL-3.0-or-later
"""CLI tests — enable / disable / status / --debug dry-run.

Each test runs against a tmpdir-scoped orca-customizations.py path so
the real owner file is never touched. Runs under stdlib unittest.
"""

from __future__ import annotations

import contextlib
import io
import tempfile
import unittest
from pathlib import Path
from unittest import mock

from voicego_orca import cli


class _CLITestBase(unittest.TestCase):
    """Patches cli.ORCA_CUSTOMIZATIONS to a tmpdir-scoped path."""

    def setUp(self) -> None:
        self._tmpdir = tempfile.TemporaryDirectory()
        self.addCleanup(self._tmpdir.cleanup)
        tmp = Path(self._tmpdir.name)
        self.orca_dir = tmp / "orca"
        self.orca_dir.mkdir()
        self.customizations = self.orca_dir / "orca-customizations.py"
        self._patch = mock.patch.object(
            cli, "ORCA_CUSTOMIZATIONS", self.customizations
        )
        self._patch.start()
        self.addCleanup(self._patch.stop)

    def _capture_stdout(self, fn) -> str:
        buf = io.StringIO()
        with contextlib.redirect_stdout(buf):
            fn()
        return buf.getvalue()


# --------------------------------------------------------------------
# enable
# --------------------------------------------------------------------

class TestEnable(_CLITestBase):
    def test_enable_creates_file_with_block(self) -> None:
        self.assertFalse(self.customizations.exists())
        rc = cli.enable()
        self.assertEqual(rc, 0)
        self.assertTrue(self.customizations.exists())
        content = self.customizations.read_text()
        self.assertIn(cli.BEGIN_MARKER, content)
        self.assertIn(cli.END_MARKER, content)
        self.assertIn("voicego_orca", content)
        self.assertIn("SPEECH_FACTORY_MODULES", content)

    def test_enable_idempotent_no_duplicate_block(self) -> None:
        cli.enable()
        first_content = self.customizations.read_text()
        rc = cli.enable()
        self.assertEqual(rc, 0)
        second_content = self.customizations.read_text()
        # File unchanged on second call
        self.assertEqual(first_content, second_content)
        # Each marker appears EXACTLY once (not duplicated).
        self.assertEqual(second_content.count(cli.BEGIN_MARKER), 1)
        self.assertEqual(second_content.count(cli.END_MARKER), 1)

    def test_enable_preserves_existing_content(self) -> None:
        """Owner's existing performance patches must survive an enable."""
        existing = (
            "# Owner's existing customizations — performance patches\n"
            "import gc\n"
            "gc.set_threshold(2000, 100, 100)\n"
            "\n"
            "from orca.ax_object import AXObject\n"
            "# ... lots more patches ...\n"
        )
        self.customizations.write_text(existing)
        rc = cli.enable()
        self.assertEqual(rc, 0)
        content = self.customizations.read_text()
        # Every existing line still present.
        self.assertIn("import gc", content)
        self.assertIn("gc.set_threshold(2000, 100, 100)", content)
        self.assertIn("from orca.ax_object import AXObject", content)
        self.assertIn("# ... lots more patches ...", content)
        # And the voicego block is appended.
        self.assertIn(cli.BEGIN_MARKER, content)
        # Block appears AFTER owner's content (we appended, not prepended).
        owner_pos = content.find("# ... lots more patches ...")
        block_pos = content.find(cli.BEGIN_MARKER)
        self.assertGreater(block_pos, owner_pos)

    def test_enable_creates_backup_if_file_exists(self) -> None:
        original = "# pre-existing customizations\nimport sys\n"
        self.customizations.write_text(original)
        cli.enable()
        backups = list(
            self.orca_dir.glob(
                "orca-customizations.py.bak.before-voicego-orca-*"
            )
        )
        self.assertEqual(len(backups), 1)
        self.assertEqual(backups[0].read_text(), original)

    def test_enable_no_backup_if_file_does_not_exist(self) -> None:
        # Nothing to back up — file didn't exist before enable.
        cli.enable()
        backups = list(
            self.orca_dir.glob("orca-customizations.py.bak.*")
        )
        self.assertEqual(len(backups), 0)

    def test_enable_creates_parent_directory_if_missing(self) -> None:
        # Pretend ~/.local/share/orca doesn't exist yet (fresh install).
        self.orca_dir.rmdir()
        self.assertFalse(self.orca_dir.exists())
        rc = cli.enable()
        self.assertEqual(rc, 0)
        self.assertTrue(self.orca_dir.exists())
        self.assertTrue(self.customizations.exists())


# --------------------------------------------------------------------
# disable
# --------------------------------------------------------------------

class TestDisable(_CLITestBase):
    def test_disable_removes_block_only(self) -> None:
        existing = (
            "# Owner's customizations\n"
            "import sys\n"
        )
        self.customizations.write_text(existing)
        cli.enable()
        # Sanity — block present after enable.
        self.assertIn(cli.BEGIN_MARKER, self.customizations.read_text())
        rc = cli.disable()
        self.assertEqual(rc, 0)
        content = self.customizations.read_text()
        self.assertNotIn(cli.BEGIN_MARKER, content)
        self.assertNotIn(cli.END_MARKER, content)
        # No voicego references survive the disable.
        self.assertNotIn("voicego_orca", content)

    def test_disable_preserves_existing_content(self) -> None:
        existing_lines = [
            "# Owner's customizations\n",
            "import gc\n",
            "gc.set_threshold(2000, 100, 100)\n",
            "from orca.ax_object import AXObject\n",
            "# more patches\n",
        ]
        self.customizations.write_text("".join(existing_lines))
        cli.enable()
        cli.disable()
        content = self.customizations.read_text()
        for line in existing_lines:
            self.assertIn(line.rstrip(), content)

    def test_disable_idempotent_when_not_enabled(self) -> None:
        # File doesn't even exist; disable should be clean no-op.
        rc = cli.disable()
        self.assertEqual(rc, 0)

    def test_disable_idempotent_after_first_disable(self) -> None:
        cli.enable()
        cli.disable()
        # Second disable should be a clean no-op.
        rc = cli.disable()
        self.assertEqual(rc, 0)

    def test_disable_deletes_empty_file(self) -> None:
        # No pre-existing content; enable creates a block-only file;
        # disable removes the block — nothing left → file is deleted.
        cli.enable()
        self.assertTrue(self.customizations.exists())
        cli.disable()
        self.assertFalse(self.customizations.exists())

    def test_disable_creates_backup(self) -> None:
        cli.enable()
        # Remove the enable-time backup so we count the disable one alone.
        for bak in self.orca_dir.glob(
            "orca-customizations.py.bak.before-voicego-orca-*"
        ):
            bak.unlink()
        cli.disable()
        backups = list(
            self.orca_dir.glob(
                "orca-customizations.py.bak.before-voicego-orca-*"
            )
        )
        self.assertGreaterEqual(len(backups), 1)


# --------------------------------------------------------------------
# status
# --------------------------------------------------------------------

class TestStatus(_CLITestBase):
    def test_status_when_file_missing(self) -> None:
        out = self._capture_stdout(cli.status)
        self.assertIn("disabled", out)

    def test_status_when_block_present(self) -> None:
        cli.enable()
        out = self._capture_stdout(cli.status)
        self.assertIn("enabled", out)
        self.assertNotIn("disabled", out)

    def test_status_when_file_exists_but_no_block(self) -> None:
        self.customizations.write_text("# Owner content only — no voicego\n")
        out = self._capture_stdout(cli.status)
        self.assertIn("disabled", out)


# --------------------------------------------------------------------
# --debug dry-run
# --------------------------------------------------------------------

class TestDryRun(_CLITestBase):
    def test_enable_dry_run_does_not_create_file(self) -> None:
        self.assertFalse(self.customizations.exists())
        rc = cli.enable(dry_run=True)
        self.assertEqual(rc, 0)
        self.assertFalse(self.customizations.exists())

    def test_enable_dry_run_on_existing_file_does_not_modify(self) -> None:
        existing = "# my customizations\nimport sys\n"
        self.customizations.write_text(existing)
        rc = cli.enable(dry_run=True)
        self.assertEqual(rc, 0)
        # File contents unchanged.
        self.assertEqual(self.customizations.read_text(), existing)
        # No backup created.
        backups = list(self.orca_dir.glob("*.bak.*"))
        self.assertEqual(len(backups), 0)

    def test_enable_dry_run_when_already_enabled_reports_no_op(self) -> None:
        cli.enable()
        before = self.customizations.read_text()
        rc = cli.enable(dry_run=True)
        self.assertEqual(rc, 0)
        self.assertEqual(self.customizations.read_text(), before)

    def test_disable_dry_run_does_not_modify(self) -> None:
        cli.enable()
        before = self.customizations.read_text()
        backups_before = sorted(self.orca_dir.glob("*.bak.*"))
        rc = cli.disable(dry_run=True)
        self.assertEqual(rc, 0)
        self.assertEqual(self.customizations.read_text(), before)
        # No NEW backup written by the dry-run.
        backups_after = sorted(self.orca_dir.glob("*.bak.*"))
        self.assertEqual(backups_before, backups_after)

    def test_disable_dry_run_when_not_enabled_reports_no_op(self) -> None:
        rc = cli.disable(dry_run=True)
        self.assertEqual(rc, 0)
        self.assertFalse(self.customizations.exists())


# --------------------------------------------------------------------
# main / argparse
# --------------------------------------------------------------------

class TestMainArgparse(_CLITestBase):
    def test_main_enable(self) -> None:
        rc = cli.main(["enable"])
        self.assertEqual(rc, 0)
        self.assertTrue(self.customizations.exists())

    def test_main_enable_debug(self) -> None:
        rc = cli.main(["enable", "--debug"])
        self.assertEqual(rc, 0)
        self.assertFalse(self.customizations.exists())

    def test_main_disable_after_enable(self) -> None:
        cli.main(["enable"])
        rc = cli.main(["disable"])
        self.assertEqual(rc, 0)
        self.assertFalse(self.customizations.exists())

    def test_main_status_routes_correctly(self) -> None:
        out = self._capture_stdout(lambda: cli.main(["status"]))
        self.assertIn("disabled", out)


if __name__ == "__main__":
    unittest.main()
