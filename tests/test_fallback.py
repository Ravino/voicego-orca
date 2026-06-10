# SPDX-License-Identifier: AGPL-3.0-or-later
"""Fallback tests — OWNER-CRITICAL.

Strategy: drive the fallback module against temp settings.conf
fixtures + a mock reload function. The probe code path connects to a
real test socket so the connect/close semantics are exercised
end-to-end. No mocking of socket internals.

All public functions are asserted to NEVER raise — this is the
load-bearing invariant for "never leave Orca silent".
"""

from __future__ import annotations

import json
import os
import socket
import tempfile
import threading
import time
import unittest
from unittest import mock

from voicego_orca import fallback


# --------------------------------------------------------------------
# is_voicego_reachable
# --------------------------------------------------------------------

class _UnixListener:
    """Threaded UNIX socket listener for connect-probe tests."""

    def __init__(self, path: str) -> None:
        self.path = path
        self._s = socket.socket(socket.AF_UNIX, socket.SOCK_STREAM)
        self._s.bind(path)
        self._s.listen(8)
        self._stop = False
        self._thread = threading.Thread(target=self._serve, daemon=True)
        self._thread.start()

    def _serve(self) -> None:
        while not self._stop:
            try:
                conn, _ = self._s.accept()
            except Exception:
                return
            try:
                conn.close()
            except Exception:
                pass

    def close(self) -> None:
        self._stop = True
        try:
            self._s.close()
        except Exception:
            pass
        try:
            os.unlink(self.path)
        except Exception:
            pass


class TestIsVoicegoReachable(unittest.TestCase):
    def setUp(self) -> None:
        # Owner spec: ~/ paths not /tmp, but a unittest TemporaryDirectory
        # uses TMPDIR which is acceptable for a test fixture (real probes
        # in production use the owner's stable socket path).
        self._tmp = tempfile.TemporaryDirectory(prefix="voicego-orca-fallback-")
        self._sock_path = os.path.join(self._tmp.name, "v.sock")

    def tearDown(self) -> None:
        self._tmp.cleanup()

    def test_returns_true_when_socket_accepts(self) -> None:
        listener = _UnixListener(self._sock_path)
        try:
            self.assertTrue(
                fallback.is_voicego_reachable(f"unix_socket:{self._sock_path}")
            )
        finally:
            listener.close()

    def test_returns_false_when_socket_path_missing(self) -> None:
        self.assertFalse(
            fallback.is_voicego_reachable(f"unix_socket:{self._sock_path}")
        )

    def test_accepts_raw_filesystem_path(self) -> None:
        listener = _UnixListener(self._sock_path)
        try:
            self.assertTrue(fallback.is_voicego_reachable(self._sock_path))
        finally:
            listener.close()

    def test_returns_false_for_empty_address(self) -> None:
        self.assertFalse(fallback.is_voicego_reachable(""))

    def test_returns_false_for_unrecognised_scheme(self) -> None:
        self.assertFalse(fallback.is_voicego_reachable("inet_socket:host:1234"))

    def test_never_raises_on_pathological_input(self) -> None:
        for bad in (None, 12345, [], {}, object()):  # type: ignore[arg-type]
            self.assertFalse(fallback.is_voicego_reachable(bad))  # type: ignore[arg-type]


# --------------------------------------------------------------------
# reconnect_with_backoff
# --------------------------------------------------------------------

class TestReconnectWithBackoff(unittest.TestCase):
    def test_returns_true_when_first_probe_after_wait_succeeds(self) -> None:
        results = iter([True])
        sleeps: list[float] = []
        ok = fallback.reconnect_with_backoff(
            "unix_socket:/tmp/x",
            backoffs_s=(1.0, 2.0, 4.0),
            sleep=lambda s: sleeps.append(s),
            probe=lambda addr: next(results),
        )
        self.assertTrue(ok)
        self.assertEqual(sleeps, [1.0])

    def test_returns_false_after_all_attempts_fail(self) -> None:
        sleeps: list[float] = []
        ok = fallback.reconnect_with_backoff(
            "unix_socket:/tmp/x",
            backoffs_s=(1.0, 2.0, 4.0),
            sleep=lambda s: sleeps.append(s),
            probe=lambda _: False,
        )
        self.assertFalse(ok)
        # All three backoffs were attempted.
        self.assertEqual(sleeps, [1.0, 2.0, 4.0])

    def test_returns_true_on_second_attempt_after_first_fails(self) -> None:
        results = iter([False, True])
        sleeps: list[float] = []
        ok = fallback.reconnect_with_backoff(
            "unix_socket:/tmp/x",
            backoffs_s=(1.0, 2.0, 4.0),
            sleep=lambda s: sleeps.append(s),
            probe=lambda _: next(results),
        )
        self.assertTrue(ok)
        self.assertEqual(sleeps, [1.0, 2.0])

    def test_probe_that_raises_is_treated_as_miss(self) -> None:
        # Defensive: a misbehaving probe must not break recovery; it
        # contributes a miss and the loop continues.
        results = iter([RuntimeError("boom"), True])

        def probe(_: str) -> bool:
            r = next(results)
            if isinstance(r, Exception):
                raise r
            return r

        sleeps: list[float] = []
        ok = fallback.reconnect_with_backoff(
            "unix_socket:/tmp/x",
            backoffs_s=(0.0, 0.0, 0.0),
            sleep=lambda s: sleeps.append(s),
            probe=probe,
        )
        self.assertTrue(ok)
        self.assertEqual(sleeps, [0.0, 0.0])


# --------------------------------------------------------------------
# fallback_to_speech_dispatcher — fixtures
# --------------------------------------------------------------------

class _SettingsFixture:
    """Owns a temp dir containing a user-settings.conf JSON file."""

    def __init__(self, initial: dict | None = None) -> None:
        self._tmp = tempfile.TemporaryDirectory(prefix="voicego-orca-settings-")
        self.path = os.path.join(self._tmp.name, "user-settings.conf")
        with open(self.path, "w", encoding="utf-8") as f:
            json.dump(
                initial
                or {
                    "general": {
                        "enableSpeech": True,
                        "speechServerFactory": "voicegofactory",
                        "speechServerInfo": None,
                    },
                    "other": {"untouched": True},
                },
                f,
                indent=4,
            )

    def cleanup(self) -> None:
        self._tmp.cleanup()

    def read(self) -> dict:
        with open(self.path, encoding="utf-8") as f:
            return json.load(f)

    def list_backups(self) -> list[str]:
        d = os.path.dirname(self.path)
        base = os.path.basename(self.path)
        return sorted(
            f for f in os.listdir(d)
            if f.startswith(f"{base}.bak.before-voicego-fallback-")
        )


class TestFallbackToSpeechDispatcher(unittest.TestCase):
    def setUp(self) -> None:
        self.fx = _SettingsFixture()
        self.reload_calls: list[None] = []

        def reload_ok() -> None:
            self.reload_calls.append(None)

        self.reload_ok = reload_ok

    def tearDown(self) -> None:
        self.fx.cleanup()

    # ---- happy path ----

    def test_settings_rewritten_with_spd_factory(self) -> None:
        ok = fallback.fallback_to_speech_dispatcher(
            "test", settings_path=self.fx.path, reload_speech=self.reload_ok
        )
        self.assertTrue(ok)
        s = self.fx.read()
        self.assertEqual(s["general"]["speechServerFactory"], "speechdispatcherfactory")
        self.assertIsNone(s["general"]["speechServerInfo"])
        # untouched keys remain
        self.assertEqual(s["other"]["untouched"], True)
        self.assertEqual(s["general"]["enableSpeech"], True)
        self.assertEqual(len(self.reload_calls), 1)

    def test_backup_created_with_timestamped_suffix(self) -> None:
        fallback.fallback_to_speech_dispatcher(
            "first", settings_path=self.fx.path, reload_speech=self.reload_ok
        )
        backups = self.fx.list_backups()
        self.assertEqual(len(backups), 1)
        # Pattern: <base>.bak.before-voicego-fallback-YYYYMMDD-HHMMSS
        self.assertRegex(backups[0], r"\.bak\.before-voicego-fallback-\d{8}-\d{6}$")

    def test_two_fallbacks_within_same_second_dont_overwrite_backup(self) -> None:
        # Force the timestamp to collide so the collision-suffix path runs.
        fixed = mock.Mock()
        fixed.now.return_value.strftime.return_value = "20260529-130000"
        with mock.patch.object(fallback._dt, "datetime", fixed):
            fallback.fallback_to_speech_dispatcher(
                "first", settings_path=self.fx.path, reload_speech=self.reload_ok
            )
            fallback.fallback_to_speech_dispatcher(
                "second", settings_path=self.fx.path, reload_speech=self.reload_ok
            )
        backups = self.fx.list_backups()
        self.assertEqual(len(backups), 2)
        # The second backup gains a numeric suffix.
        self.assertTrue(any(b.endswith("-130000.1") for b in backups))

    # ---- error tolerance — never raises ----

    def test_returns_false_when_settings_missing(self) -> None:
        ok = fallback.fallback_to_speech_dispatcher(
            "missing",
            settings_path="/nonexistent/dir/user-settings.conf",
            reload_speech=self.reload_ok,
        )
        self.assertFalse(ok)
        self.assertEqual(self.reload_calls, [])

    def test_returns_false_when_settings_unparseable(self) -> None:
        with open(self.fx.path, "w", encoding="utf-8") as f:
            f.write("{ this is not json")
        ok = fallback.fallback_to_speech_dispatcher(
            "bad-json", settings_path=self.fx.path, reload_speech=self.reload_ok
        )
        self.assertFalse(ok)
        self.assertEqual(self.reload_calls, [])

    def test_returns_true_even_when_reload_speech_raises(self) -> None:
        def reload_boom() -> None:
            raise RuntimeError("orca runtime not ready")

        ok = fallback.fallback_to_speech_dispatcher(
            "reload-fails",
            settings_path=self.fx.path,
            reload_speech=reload_boom,
        )
        # Settings are durable — Orca will pick up on next restart.
        self.assertTrue(ok)
        s = self.fx.read()
        self.assertEqual(s["general"]["speechServerFactory"], "speechdispatcherfactory")

    def test_never_raises_on_pathological_inputs(self) -> None:
        # Any combination of inputs must return False, never raise.
        for path in ("", "/", "/dev/null", "/proc/self/mem"):
            try:
                result = fallback.fallback_to_speech_dispatcher(
                    f"pathological:{path}",
                    settings_path=path,
                    reload_speech=self.reload_ok,
                )
            except Exception as e:
                self.fail(f"fallback raised on {path!r}: {e}")
            self.assertFalse(result)

    # ---- atomic write — crash-safety ----

    def test_atomic_write_leaves_original_intact_on_rename_failure(self) -> None:
        original_bytes = open(self.fx.path, "rb").read()
        # Force os.rename to fail to simulate a crash mid-write.
        with mock.patch("os.rename", side_effect=OSError("simulated crash")):
            ok = fallback.fallback_to_speech_dispatcher(
                "rename-fails",
                settings_path=self.fx.path,
                reload_speech=self.reload_ok,
            )
        self.assertFalse(ok)
        # Original file unchanged.
        self.assertEqual(open(self.fx.path, "rb").read(), original_bytes)
        # No tmp leftovers in the dir (besides the original + any backup).
        leftovers = [
            f for f in os.listdir(os.path.dirname(self.fx.path))
            if f.endswith(".tmp")
        ]
        self.assertEqual(leftovers, [])

    def test_settings_changes_partially_when_reload_fails_but_atomic_holds(self) -> None:
        # Reload failure should NOT roll back the settings file; the
        # contract is the rewrite is durable.
        def reload_boom() -> None:
            raise RuntimeError("orca runtime not ready")

        fallback.fallback_to_speech_dispatcher(
            "reload-fails",
            settings_path=self.fx.path,
            reload_speech=reload_boom,
        )
        s = self.fx.read()
        self.assertEqual(s["general"]["speechServerFactory"], "speechdispatcherfactory")


# --------------------------------------------------------------------
# Sanity — public functions never raise (defense in depth)
# --------------------------------------------------------------------

class TestDconfWrite(unittest.TestCase):
    """Bug #2 dev7 (real-Orca testing 2026-05-30): fallback must write
    Orca's runtime dconf at `/org/gnome/orca/default/speech/` so the
    CURRENT Orca session's `refresh_speech` actually switches factory.
    The user-settings.conf JSON write alone leaves the running Orca
    reading dconf (via `gsettings_registry.layered_lookup`) which still
    points at voicego_orca — causing the observed infinite fallback
    loop. Production code uses `_rewrite_orca_dconf_to_spd` (Gio-backed)
    by default; tests inject a stub via `dconf_writer` to keep unit
    tests deterministic.
    """

    def setUp(self) -> None:
        self.fx = _SettingsFixture()
        self.reload_calls: list[None] = []

        def reload_ok() -> None:
            self.reload_calls.append(None)

        self.reload_ok = reload_ok

    def tearDown(self) -> None:
        self.fx.cleanup()

    def test_dconf_rewrite_attempted_after_user_settings_rewrite(self) -> None:
        # The writer is called AFTER the JSON file has been rewritten —
        # capture the file content at the moment of call to verify
        # ordering.
        writer_observations: list[str] = []

        def tracker() -> bool:
            with open(self.fx.path, encoding="utf-8") as f:
                writer_observations.append(f.read())
            return True

        ok = fallback.fallback_to_speech_dispatcher(
            "test",
            settings_path=self.fx.path,
            reload_speech=self.reload_ok,
            dconf_writer=tracker,
        )
        self.assertTrue(ok)
        self.assertEqual(len(writer_observations), 1)
        # By the time dconf_writer fires, the JSON already shows the
        # new factory — proves the call ordering.
        self.assertIn("speechdispatcherfactory", writer_observations[0])

    def test_dconf_rewrite_failure_does_not_break_overall_fallback(self) -> None:
        ok = fallback.fallback_to_speech_dispatcher(
            "test",
            settings_path=self.fx.path,
            reload_speech=self.reload_ok,
            dconf_writer=lambda: False,
        )
        # JSON write succeeded; overall fallback is still True (durable
        # contract — dconf is best-effort current-session layer).
        self.assertTrue(ok)
        # And the JSON content is correct.
        s = self.fx.read()
        self.assertEqual(
            s["general"]["speechServerFactory"], "speechdispatcherfactory"
        )

    def test_dconf_writer_exception_does_not_break_overall_fallback(self) -> None:
        # The writer contract says "never raises" but defense-in-depth:
        # if it DOES raise, fallback must log and continue, not propagate.
        def boom() -> bool:
            raise RuntimeError("simulated Gio failure")

        ok = fallback.fallback_to_speech_dispatcher(
            "test",
            settings_path=self.fx.path,
            reload_speech=self.reload_ok,
            dconf_writer=boom,
        )
        self.assertTrue(ok)

    def test_full_fallback_returns_true_even_if_dconf_fails(self) -> None:
        # Explicit semantic: JSON write is the durable contract. dconf
        # write is best-effort layer for current-session switch. Owner
        # documented as the v0.1.0 acceptance criterion (a fallback
        # that fails its dconf write must not appear to have failed
        # — the next Orca restart will pick up the JSON).
        ok = fallback.fallback_to_speech_dispatcher(
            "test",
            settings_path=self.fx.path,
            reload_speech=self.reload_ok,
            dconf_writer=lambda: False,
        )
        self.assertTrue(ok)

    def test_default_dconf_writer_is_the_real_gio_function(self) -> None:
        # When dconf_writer is omitted, the function must fall back to
        # `_rewrite_orca_dconf_to_spd` (the Gio-backed production code).
        # We patch that module-level symbol and verify it's invoked.
        # The real function's Gio interactions are out of unit-test
        # scope — they're exercised by the real-Orca install acceptance.
        with mock.patch.object(
            fallback, "_rewrite_orca_dconf_to_spd", return_value=True
        ) as default_writer:
            ok = fallback.fallback_to_speech_dispatcher(
                "test",
                settings_path=self.fx.path,
                reload_speech=self.reload_ok,
                # dconf_writer omitted — wires to default
            )
            self.assertTrue(ok)
            default_writer.assert_called_once()


class TestPublicFunctionsNeverRaise(unittest.TestCase):
    def test_is_voicego_reachable_swallows_all_errors(self) -> None:
        with mock.patch(
            "socket.socket", side_effect=RuntimeError("env hates us")
        ):
            self.assertFalse(
                fallback.is_voicego_reachable("unix_socket:/tmp/x")
            )

    def test_reconnect_with_backoff_swallows_all_errors(self) -> None:
        # Even when sleep AND probe both raise, the function returns False.
        def boom_sleep(_: float) -> None:
            raise RuntimeError("clock broken")

        def boom_probe(_: str) -> bool:
            raise RuntimeError("probe broken")

        self.assertFalse(
            fallback.reconnect_with_backoff(
                "unix_socket:/tmp/x",
                backoffs_s=(0.1, 0.1, 0.1),
                sleep=boom_sleep,
                probe=boom_probe,
            )
        )


if __name__ == "__main__":
    unittest.main()
