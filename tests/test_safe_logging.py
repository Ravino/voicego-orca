# SPDX-License-Identifier: AGPL-3.0-or-later
"""S4 regression: the `_safe` decorator MUST log LOUD when it catches.

Background — W1 (release-blocker for owner's Ctrl+A crash) added a
blanket `_safe` decorator to every Orca-facing SpeechServer method, plus
five defensive guards on inspected unguarded paths. The OWNER's EXACT
crash signature was NOT reproduced in the W1 test harness; the fix is a
defensive guard plus inspection. The owner's live select-all confirms
which (if any) of those five was the original trigger.

The risk: a blanket catch-all is the right degradation
(audible-fallback over silent-crash) but can MASK a future, different
crash signature in journal noise. S4 pins the LOUD-log invariant so a
future masked bug cannot disappear:

  - WARN level
  - method name in the message
  - exception type name
  - exception message
  - full `traceback.format_exc()` payload
  - the literal phrase "falling back to speech-dispatcher" so a journal
    grep surfaces every masked exception

If a future contributor refactors `_safe` and accidentally drops the
traceback (`logger.warning(e)` instead of `logger.exception(e)`, or
removes the explicit `traceback.format_exc()`), these tests fail.
"""
from __future__ import annotations

import unittest
from unittest import mock

from voicego_orca import factory

# Reuse the W1 base which sets rhvoice as the default engine — matches
# the owner's production config at crash time.
from tests.test_select_all import _W1Base


class _CapturingDebug:
    """Drop-in replacement for `factory.debug.print_message` that
    records every call. We patch the bound symbol on `factory.debug` so
    only this module's logs are captured (other test modules' logs are
    not affected because each test patches its own scope)."""

    def __init__(self) -> None:
        self.calls: list[tuple[int, str, bool]] = []

    def __call__(
        self,
        level: int,
        text: str,
        timestamp: bool = False,
        stack: bool = False,
    ) -> None:
        self.calls.append((level, text, timestamp))

    def warns(self) -> list[str]:
        from orca import debug as orca_debug
        return [
            text for (level, text, _ts) in self.calls
            if level == orca_debug.LEVEL_WARNING
        ]

    def joined_warns(self) -> str:
        return "\n".join(self.warns())


class TestSafeLogsLoud(_W1Base):
    """Every `_safe` catch must surface in the journal at WARN with
    method name + exc type + exc message + full traceback + the
    'falling back to speech-dispatcher' marker."""

    def _force_speak_to_raise(self, exc: BaseException) -> None:
        """Make the underlying SSIP `speak` call raise so the inner
        `_send` catch-all + `_safe` blanket run. We raise from the
        bottom of the stack (the SSIP client) rather than monkey-patching
        `_SharedConnection.speak` so the traceback has real frames worth
        logging."""
        from tests.test_factory import _FakeSSIPClient
        client = _FakeSSIPClient.instances[0]

        def raising(text, callback=None, event_types=None):
            raise exc

        client.speak = raising

    def test_safe_catch_logs_method_name(self) -> None:
        rhv = self._server("rhvoice")
        # Force the failure path inside SpeechServer.speak by making the
        # _SharedConnection.speak itself raise — that bypasses _send's
        # own catch-all and surfaces in _safe directly.
        with mock.patch.object(
            rhv._conn, "speak", side_effect=TypeError("boom")
        ):
            cap = _CapturingDebug()
            with mock.patch.object(factory.debug, "print_message", cap):
                # Patch the fallback module so the test does NOT touch
                # user-settings.conf on disk.
                with mock.patch.object(
                    factory, "fallback_to_speech_dispatcher"
                ):
                    rhv.speak("hello world")
            joined = cap.joined_warns()
        self.assertIn("SpeechServer.speak", joined)

    def test_safe_catch_logs_exception_type_and_message(self) -> None:
        rhv = self._server("rhvoice")
        with mock.patch.object(
            rhv._conn, "speak", side_effect=ValueError("uniqe-value-error-msg-7f3")
        ):
            cap = _CapturingDebug()
            with mock.patch.object(factory.debug, "print_message", cap):
                with mock.patch.object(
                    factory, "fallback_to_speech_dispatcher"
                ):
                    rhv.speak("hello world")
            joined = cap.joined_warns()
        self.assertIn("ValueError", joined)
        self.assertIn("uniqe-value-error-msg-7f3", joined)

    def test_safe_catch_logs_full_traceback(self) -> None:
        """`traceback.format_exc()` output includes the literal
        'Traceback (most recent call last):' header and a `File "..."`
        frame. Assert both so a refactor that drops to `repr(e)` fails."""
        rhv = self._server("rhvoice")
        with mock.patch.object(
            rhv._conn, "speak", side_effect=RuntimeError("frames matter")
        ):
            cap = _CapturingDebug()
            with mock.patch.object(factory.debug, "print_message", cap):
                with mock.patch.object(
                    factory, "fallback_to_speech_dispatcher"
                ):
                    rhv.speak("hello world")
            joined = cap.joined_warns()
        self.assertIn("Traceback (most recent call last):", joined)
        self.assertIn("File \"", joined)

    def test_safe_catch_logs_fallback_marker(self) -> None:
        """The verbatim 'falling back to speech-dispatcher' phrase is the
        journal-grep handle. Without it, masked bugs disappear into noise."""
        rhv = self._server("rhvoice")
        with mock.patch.object(
            rhv._conn, "speak", side_effect=RuntimeError("phrase test")
        ):
            cap = _CapturingDebug()
            with mock.patch.object(factory.debug, "print_message", cap):
                with mock.patch.object(
                    factory, "fallback_to_speech_dispatcher"
                ):
                    rhv.speak("hello world")
            joined = cap.joined_warns()
        self.assertIn("falling back to speech-dispatcher", joined)

    def test_safe_catch_routes_through_session_fallback(self) -> None:
        """P1 footgun-disarm contract: the catch MUST route through the
        session-only degrade (`_session_fallback`), NOT through the
        disk-rewriting `fallback_to_speech_dispatcher`. The LOUD log
        trail comes from `diag_warn` calls in both `_safe` and
        `_session_fallback` — `_session_degraded` flips to True; no
        disk path is reached."""
        rhv = self._server("rhvoice")
        with mock.patch.object(
            rhv._conn, "speak", side_effect=RuntimeError("trigger test")
        ):
            cap = _CapturingDebug()
            with mock.patch.object(factory.debug, "print_message", cap):
                # Patch fallback_to_speech_dispatcher to assert it's
                # NEVER called from this path (the new contract).
                with mock.patch.object(
                    factory, "fallback_to_speech_dispatcher"
                ) as fb:
                    rhv.speak("hello world")
            joined = cap.joined_warns()
        # Disk path was NOT reached — the disarm contract.
        self.assertEqual(fb.call_count, 0)
        # In-memory degrade flag flipped.
        self.assertTrue(rhv._conn._session_degraded)
        # The LOUD journal-grep marker is still emitted (operators
        # running --debug-file expect to see this string).
        self.assertIn("falling back to speech-dispatcher", joined)


class TestSafeLogIsWarnOrSevere(_W1Base):
    """LOUD means at least WARN. INFO would be too quiet to surface in a
    normal journal view; assert the level explicitly."""

    def test_level_is_warning_not_info(self) -> None:
        from orca import debug as orca_debug
        rhv = self._server("rhvoice")
        with mock.patch.object(
            rhv._conn, "speak", side_effect=RuntimeError("level test")
        ):
            cap = _CapturingDebug()
            with mock.patch.object(factory.debug, "print_message", cap):
                with mock.patch.object(
                    factory, "fallback_to_speech_dispatcher"
                ):
                    rhv.speak("hello world")
        # Among captured calls, at least one with the fallback marker
        # must be at LEVEL_WARNING (or higher: SEVERE).
        loud_levels = [
            level for (level, text, _ts) in cap.calls
            if "falling back to speech-dispatcher" in text
        ]
        self.assertTrue(loud_levels, "no fallback-marker log captured")
        for lvl in loud_levels:
            self.assertGreaterEqual(lvl, orca_debug.LEVEL_WARNING)


if __name__ == "__main__":
    unittest.main()
