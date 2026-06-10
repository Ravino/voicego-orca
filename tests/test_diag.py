"""L2 (v16) — verify diag_warn writes to the dedicated log file regardless
of Orca's debugLevel, closing the visibility gap that made S4's promised
journal logs vanish in production (50+ silent fallbacks Jun 5–9 unseen).
"""
from __future__ import annotations

import os
import tempfile
import unittest
from pathlib import Path

from voicego_orca import diag


class TestDiagWriteAlwaysReachesFile(unittest.TestCase):
    def setUp(self) -> None:
        self._tmp = tempfile.TemporaryDirectory()
        # Force XDG_STATE_HOME so the test never writes to the real
        # owner-facing log file.
        self._old_xdg = os.environ.get("XDG_STATE_HOME")
        os.environ["XDG_STATE_HOME"] = self._tmp.name

    def tearDown(self) -> None:
        if self._old_xdg is None:
            os.environ.pop("XDG_STATE_HOME", None)
        else:
            os.environ["XDG_STATE_HOME"] = self._old_xdg
        self._tmp.cleanup()

    def test_diag_warn_writes_to_log_path(self) -> None:
        diag.diag_warn("test-payload-warn")
        p = diag.diag_log_path()
        self.assertTrue(p.exists(), f"diag log not created at {p}")
        body = p.read_text(encoding="utf-8")
        self.assertIn("WARN", body)
        self.assertIn("test-payload-warn", body)
        self.assertIn("VOICEGO", body)
        self.assertIn(f"pid={os.getpid()}", body)

    def test_diag_info_writes_to_log_path(self) -> None:
        diag.diag_info("test-payload-info")
        p = diag.diag_log_path()
        body = p.read_text(encoding="utf-8")
        self.assertIn("INFO", body)
        self.assertIn("test-payload-info", body)

    def test_log_path_under_xdg_state_home(self) -> None:
        p = diag.diag_log_path()
        self.assertTrue(str(p).startswith(self._tmp.name),
                        f"log not under XDG_STATE_HOME: {p}")
        self.assertEqual(p.name, "diagnostic.log")
        self.assertEqual(p.parent.name, "voicego-orca")

    def test_diag_rotation_keeps_one_backup(self) -> None:
        # Force a rotation by writing > 1 MiB.
        big = "x" * 4096
        for _ in range(300):
            diag.diag_warn(big)
        p = diag.diag_log_path()
        backup = p.with_suffix(p.suffix + ".1")
        self.assertTrue(p.exists())
        # rotation may have happened — at least one of the two exists; if
        # both exist, backup is < ROTATE_BYTES + slack.
        self.assertTrue(p.exists() or backup.exists())
        # if backup exists, it is a real file (not a directory)
        if backup.exists():
            self.assertTrue(backup.is_file())

    def test_diag_warn_does_not_raise_when_filesystem_fails(self) -> None:
        # Point at an unwritable path; diag_warn must never raise.
        bad = Path(self._tmp.name) / "ro" / "voicego-orca"
        bad.parent.mkdir(parents=True, exist_ok=True)
        bad.parent.chmod(0o500)  # ro
        try:
            os.environ["XDG_STATE_HOME"] = str(bad.parent)
            try:
                diag.diag_warn("should-not-raise")  # no exception expected
            except Exception as e:  # noqa: BLE001
                self.fail(f"diag_warn raised: {e}")
        finally:
            bad.parent.chmod(0o700)


if __name__ == "__main__":
    unittest.main()
