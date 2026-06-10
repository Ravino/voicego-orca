# SPDX-License-Identifier: AGPL-3.0-or-later
"""P1 footgun-disarm regression tests — OWNER-CRITICAL.

Background. Forensics on the owner's box found 50 silent rewrites of
`~/.local/share/orca/user-settings.conf` between Jun 5 and Jun 9, all
caused by `_safe` catching a single Python exception (TypeError,
AttributeError, etc.) and routing through
`fallback_to_speech_dispatcher`, which writes the spd factory name to
disk. Every rewrite flipped the owner permanently off voicego across
Orca restarts — the bug masqueraded as "voicego doesn't work" when in
fact voicego was healthy throughout.

This file pins the disarmed contract. The four owner-critical
invariants:

  I1. A single Python exception inside `_safe` MUST NOT rewrite
      `user-settings.conf` (no disk side effect).
  I2. Fifty transient exceptions in a row MUST NOT rewrite
      `user-settings.conf` (the failure was once-per-exception in the
      pre-disarm code; the new path is once-per-session AT MOST and
      ONLY when voicego is also unreachable).
  I3. Only a genuine unreachable signal (probe returns False) may
      rewrite the disk, and even then exactly once per session.
  I4. The session-degraded flag is per-process — a fresh `_SharedConnection`
      (e.g. next `orca` start) has it False, so the owner cleanly
      recovers across restarts without rolling back any disk file.

The tests use an isolated `XDG_DATA_HOME` so a misbehaving test cannot
touch the owner's real `~/.local/share/orca/user-settings.conf`. The
owner is BLIND; touching boevoy state would destroy their working
configuration.
"""
from __future__ import annotations

import json
import os
import tempfile
import unittest
from unittest import mock

from voicego_orca import factory

from tests.test_factory import _FactoryTestBase


# --------------------------------------------------------------------
# Isolated-XDG fixture: own user-settings.conf in a tempdir
# --------------------------------------------------------------------

class _IsolatedSettingsFixture:
    """Owns a temp XDG_DATA_HOME with a seed user-settings.conf inside.

    The point is to make EVERY assertion against a fresh mtime, so a
    spurious disk write fired by a test would visibly bump it.
    """

    def __init__(self) -> None:
        self._tmp = tempfile.TemporaryDirectory(prefix="voicego-orca-footgun-")
        self.xdg_data_home = self._tmp.name
        self.orca_dir = os.path.join(self.xdg_data_home, "orca")
        os.makedirs(self.orca_dir, exist_ok=True)
        self.settings_path = os.path.join(self.orca_dir, "user-settings.conf")
        with open(self.settings_path, "w", encoding="utf-8") as f:
            json.dump(
                {
                    "general": {
                        "enableSpeech": True,
                        "speechServerFactory": "voicegofactory",
                        "speechServerInfo": None,
                    },
                },
                f,
                indent=4,
            )
        # Snapshot the original bytes + mtime so tests can prove "no
        # write happened" by exact equality on both.
        self.original_bytes = self._read_bytes()
        self.original_mtime_ns = os.stat(self.settings_path).st_mtime_ns

    def _read_bytes(self) -> bytes:
        with open(self.settings_path, "rb") as f:
            return f.read()

    def assert_unchanged(self, test_case: unittest.TestCase) -> None:
        test_case.assertEqual(
            self._read_bytes(),
            self.original_bytes,
            "user-settings.conf bytes changed unexpectedly",
        )
        test_case.assertEqual(
            os.stat(self.settings_path).st_mtime_ns,
            self.original_mtime_ns,
            "user-settings.conf mtime bumped unexpectedly",
        )

    def list_backups(self) -> list[str]:
        return [
            f for f in os.listdir(self.orca_dir)
            if f.startswith("user-settings.conf.bak.")
        ]

    def cleanup(self) -> None:
        self._tmp.cleanup()


class _FootgunBase(_FactoryTestBase):
    """Isolated settings dir + a real (un-mocked)
    `fallback_to_speech_dispatcher` so we can prove the disk file is
    untouched even when the persistent path is genuinely reachable
    from the code."""

    def setUp(self) -> None:
        super().setUp()
        self.fx = _IsolatedSettingsFixture()
        # Point the fallback module's settings path at our isolated
        # tempdir for the duration of the test. We patch by replacing
        # the module-level default via a patched
        # `fallback_to_speech_dispatcher` that injects our path AND
        # disables the dconf writer + the speech reload (both of those
        # are owner-environment side effects we never want in unit
        # tests). This also exercises the REAL on-disk write path so
        # the assertions are meaningful.
        from voicego_orca import fallback as _fb

        self._real_fb = _fb.fallback_to_speech_dispatcher

        def isolated(reason: str) -> bool:
            return self._real_fb(
                reason,
                settings_path=self.fx.settings_path,
                reload_speech=lambda: None,
                dconf_writer=lambda: True,
            )

        self._fb_patch = mock.patch.object(
            factory, "fallback_to_speech_dispatcher", isolated
        )
        self._fb_patch.start()

    def tearDown(self) -> None:
        self._fb_patch.stop()
        self.fx.cleanup()
        super().tearDown()


# --------------------------------------------------------------------
# I1. A single transient exception MUST NOT rewrite the disk
# --------------------------------------------------------------------

class TestSingleExceptionDoesNotTouchDisk(_FootgunBase):
    def test_single_exception_via_safe_decorator(self) -> None:
        """The _safe decorator on `SpeechServer.speak` catches a
        TypeError. The pre-disarm code rewrote user-settings.conf
        immediately. The disarmed code degrades in-process only."""
        servers = factory.SpeechServer.get_speech_servers()
        rhv = next(s for s in servers if s._id != "default")
        # Force a TypeError out of the bottom of speak() so _safe sees it.
        with mock.patch.object(
            rhv._conn, "speak", side_effect=TypeError("transient bug")
        ):
            rhv.speak("hello world")
        self.fx.assert_unchanged(self)
        self.assertEqual(self.fx.list_backups(), [])
        # In-memory degrade is visible.
        self.assertTrue(rhv._conn._session_degraded)

    def test_single_exception_via_send_catch_all(self) -> None:
        """`_send`'s `except Exception` catch-all on a non-SSIP error.
        Same disarm contract: no disk write."""
        conn = factory._SharedConnection.get()

        def boom(*args: object, **kwargs: object) -> None:
            raise RuntimeError("boom")

        conn._send(boom)
        self.fx.assert_unchanged(self)
        self.assertEqual(self.fx.list_backups(), [])
        self.assertTrue(conn._session_degraded)


# --------------------------------------------------------------------
# I2. 50 transient exceptions in a row MUST leave the disk untouched
# --------------------------------------------------------------------

class TestFiftyTransientExceptionsLeaveDiskUntouched(_FootgunBase):
    """This is the EXACT shape of the owner's Jun 5–9 incident.
    Pre-disarm: 50 silent rewrites + 50 .bak files. Post-disarm: 0
    rewrites, 0 .bak files."""

    def test_fifty_safe_catches_no_disk_write(self) -> None:
        servers = factory.SpeechServer.get_speech_servers()
        rhv = next(s for s in servers if s._id != "default")
        with mock.patch.object(
            rhv._conn, "speak", side_effect=AttributeError("fifty transient")
        ):
            for _ in range(50):
                rhv.speak("doc loaded")
        self.fx.assert_unchanged(self)
        self.assertEqual(self.fx.list_backups(), [])
        self.assertTrue(rhv._conn._session_degraded)

    def test_fifty_send_catch_all_no_disk_write(self) -> None:
        conn = factory._SharedConnection.get()

        def boom(*args: object, **kwargs: object) -> None:
            raise RuntimeError("fifty")

        for _ in range(50):
            conn._send(boom)
        self.fx.assert_unchanged(self)
        self.assertEqual(self.fx.list_backups(), [])
        self.assertTrue(conn._session_degraded)


# --------------------------------------------------------------------
# I3. Unreachable voicego writes once — and only once
# --------------------------------------------------------------------

class TestUnreachableSocketCallsPersistentFallbackOnce(_FootgunBase):
    """When the probe says voicego is unreachable, the persistent
    fallback MAY write the disk. It must do so exactly once even with
    fifty subsequent triggers."""

    def test_unreachable_writes_disk_once(self) -> None:
        # Override the per-class probe stub: this scenario simulates a
        # truly-dead voicego.
        with mock.patch.object(
            factory, "is_voicego_reachable", return_value=False
        ):
            conn = factory._SharedConnection.get()
            conn._persistent_fallback_if_unreachable("simulated outage")
            # Disk file now points at speech-dispatcher.
            with open(self.fx.settings_path, encoding="utf-8") as f:
                rewritten = json.load(f)
            self.assertEqual(
                rewritten["general"]["speechServerFactory"],
                "speechdispatcherfactory",
            )
            # Exactly one .bak created (the once-per-session guard).
            self.assertEqual(len(self.fx.list_backups()), 1)

            # Fifty further unreachable signals must be no-ops.
            backups_before = self.fx.list_backups()
            with open(self.fx.settings_path, "rb") as bf:
                bytes_before = bf.read()
            for _ in range(50):
                conn._persistent_fallback_if_unreachable("burst signal")
            self.assertEqual(self.fx.list_backups(), backups_before)
            with open(self.fx.settings_path, "rb") as af:
                self.assertEqual(af.read(), bytes_before)


# --------------------------------------------------------------------
# Diag.log MUST capture every masked exception
# --------------------------------------------------------------------

class TestDiagWarnCalledPerException(_FootgunBase):
    """The loud-log invariant (S4) survives the disarm: every masked
    exception lands in `diag_log_path()` so the owner can grep for
    the footgun-disarm symptom even though no disk write fires."""

    def setUp(self) -> None:
        super().setUp()
        # Isolate the diag log to a tempdir via XDG_STATE_HOME so we
        # don't pollute the owner's real ~/.local/state file.
        self._state_tmp = tempfile.TemporaryDirectory(
            prefix="voicego-orca-diag-"
        )
        self._env_patch = mock.patch.dict(
            os.environ, {"XDG_STATE_HOME": self._state_tmp.name}
        )
        self._env_patch.start()

    def tearDown(self) -> None:
        self._env_patch.stop()
        self._state_tmp.cleanup()
        super().tearDown()

    def test_fifty_transient_exceptions_yield_diag_lines(self) -> None:
        from voicego_orca.diag import diag_log_path

        servers = factory.SpeechServer.get_speech_servers()
        rhv = next(s for s in servers if s._id != "default")
        with mock.patch.object(
            rhv._conn, "speak", side_effect=RuntimeError("trace me")
        ):
            for _ in range(50):
                rhv.speak("anything")

        log_path = diag_log_path()
        self.assertTrue(log_path.exists(), "diag log not created")
        lines = log_path.read_text(encoding="utf-8").splitlines()
        # _safe emits at least one line per catch ("falling back to
        # speech-dispatcher") AND `_session_fallback` emits one
        # ("session degrade (no disk write)"). Either alone proves the
        # invariant; expect at least 50 lines total.
        self.assertGreaterEqual(len(lines), 50)
        joined = "\n".join(lines)
        # The journal-grep marker is preserved.
        self.assertIn("falling back to speech-dispatcher", joined)
        # The new disarm marker.
        self.assertIn("session degrade (no disk write)", joined)


# --------------------------------------------------------------------
# I4. Session-degrade does NOT persist across process restart
# --------------------------------------------------------------------

class TestSessionDegradeDoesNotPersistAcrossProcess(_FootgunBase):
    """We cannot fork a new Python process in a unit test, but we can
    simulate a fresh process by tearing down the singleton and rebuilding
    it. After rebuild the `_session_degraded` flag MUST be False — i.e.
    no on-disk persistence."""

    def test_singleton_rebuild_resets_session_degraded(self) -> None:
        conn = factory._SharedConnection.get()

        def boom(*args: object, **kwargs: object) -> None:
            raise RuntimeError("boom")

        conn._send(boom)
        self.assertTrue(conn._session_degraded)

        # Simulate "next orca start": drop the singleton, rebuild.
        factory._SharedConnection.shutdown()
        new_conn = factory._SharedConnection.get()
        self.assertIsNot(new_conn, conn)
        self.assertFalse(new_conn._session_degraded)
        # And no disk side effect from any of the above.
        self.fx.assert_unchanged(self)


# --------------------------------------------------------------------
# Reachability probe defensiveness: a buggy probe MUST NOT re-arm the
# footgun by accidentally writing disk "to be safe".
# --------------------------------------------------------------------

class TestBuggyProbeDoesNotReArmFootgun(_FootgunBase):
    def test_probe_that_raises_treated_as_reachable(self) -> None:
        """If the reachability probe itself raises, the safe behaviour
        is to assume voicego is reachable (i.e. session-only degrade,
        no disk write). The footgun is "any exception → disk rewrite";
        we MUST NOT recreate it via the probe."""
        def angry_probe(_addr: str) -> bool:
            raise OSError("probe socket exploded")

        with mock.patch.object(
            factory, "is_voicego_reachable", side_effect=angry_probe
        ):
            conn = factory._SharedConnection.get()
            conn._persistent_fallback_if_unreachable("probe-raises")
        self.fx.assert_unchanged(self)
        self.assertEqual(self.fx.list_backups(), [])
        self.assertTrue(conn._session_degraded)


# --------------------------------------------------------------------
# Opt-in env var: pre-disarm behaviour available for diagnostic repro
# --------------------------------------------------------------------

class TestOptInEnvVarRestoresPersistentBehaviour(_FootgunBase):
    """`VOICEGO_ORCA_PERSIST_ON_ANY_EXCEPTION=1` re-enables the
    pre-disarm path for diagnostic reproductions — BUT even with the
    opt-in, the persistent path is still probe-gated so a healthy
    voicego is not punished."""

    def test_opt_in_with_reachable_voicego_still_no_disk(self) -> None:
        # The probe stub returns True (voicego reachable). The opt-in
        # changes which path runs but the gate inside that path STILL
        # demotes to session-only.
        with mock.patch.dict(
            os.environ, {"VOICEGO_ORCA_PERSIST_ON_ANY_EXCEPTION": "1"}
        ):
            servers = factory.SpeechServer.get_speech_servers()
            rhv = next(s for s in servers if s._id != "default")
            with mock.patch.object(
                rhv._conn, "speak", side_effect=RuntimeError("opt-in")
            ):
                rhv.speak("hello")
        self.fx.assert_unchanged(self)

    def test_opt_in_with_unreachable_voicego_writes_disk(self) -> None:
        # Build the per-engine wrapper while the probe still says
        # reachable (otherwise get_speech_servers short-circuits to
        # []). Then flip the probe to False before triggering the
        # exception so the opt-in path takes the disk-write branch.
        servers = factory.SpeechServer.get_speech_servers()
        rhv = next(s for s in servers if s._id != "default")
        with mock.patch.dict(
            os.environ, {"VOICEGO_ORCA_PERSIST_ON_ANY_EXCEPTION": "1"}
        ), mock.patch.object(
            factory, "is_voicego_reachable", return_value=False
        ):
            with mock.patch.object(
                rhv._conn, "speak", side_effect=RuntimeError("opt-in-outage")
            ):
                rhv.speak("hello")
        # Disk WAS rewritten — the opt-in unlocks the (still
        # probe-gated) path.
        self.assertEqual(len(self.fx.list_backups()), 1)


if __name__ == "__main__":
    unittest.main()
