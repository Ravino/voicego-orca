# SPDX-License-Identifier: AGPL-3.0-or-later
"""W1 release-blocker regression: Ctrl+A in a text-heavy app must not
crash voicego_orca.

The owner-visible crash (2026-06-08): in a text-heavy app under Orca
with voicego-orca + rhvoice, pressing Ctrl+A triggered Orca to speak
the entire selection. voicego_orca's `speak()` / `apply()` /
`_say_all_step` had several unguarded code paths that raised through
into Orca's main loop:

  - `_SharedConnection.speak()` called `len(text)` before stringifying;
    a non-str shape (None, int, bytes) crashed with TypeError.
  - `SSML.markup_text` could raise on un-stringifiable input.
  - `_SharedConnection.apply()` called `min(99, rate)` with no type
    coercion; a string rate (transient ACSS shape during burst speak)
    crashed with TypeError.
  - The `on_event` callback (runs in speechd's communication thread)
    parsed `int(parts[0])` on the index mark with no guard; a malformed
    mark from a rejecting engine (rhvoice's
    "RHVoice_new_message returned NULL" path was actively firing in the
    journal at crash time) would kill the speechd communication thread,
    leaving every subsequent SSIP call to raise SSIPCommunicationError.

Fix (factory.py):
  1. `_SharedConnection.apply()` — per-property coercion via
     `_coerce_acss_number`, wrapped in a backstop try/except.
  2. `_SharedConnection.speak()` — text-shape coercion, SSML-build
     fallback to plain text, callback wrapping via `_wrap_callback`,
     and a backstop try/except.
  3. `_wrap_callback` — every Orca-supplied speech callback wrapped to
     catch exceptions before they reach speechd's communication thread.
  4. `_safe` decorator on every Orca-facing `SpeechServer` method.

This file pins those guarantees with focused unit tests; the broader
test_factory.py suite already pins the happy-path wire shape.
"""
from __future__ import annotations

import threading
import unittest
from unittest import mock

import speechd
from orca.acss import ACSS

from voicego_orca import factory


# Reuse the test fixtures from test_factory.
from tests.test_factory import _FakeConn, _FakeSSIPClient, _FactoryTestBase


class _W1Base(_FactoryTestBase):
    """Same as _FactoryTestBase but with rhvoice as the X-ENGINES
    default — reflects the owner's production config at crash time."""

    def setUp(self) -> None:
        super().setUp()
        self._default_responses[("X-ENGINES",)] = (
            282,
            "OK ENGINE LIST SENT",
            ("rhvoice enabled default", "espeak-ng enabled", "piper enabled"),
        )

    def _server(self, sid: str = "rhvoice") -> factory.SpeechServer:
        servers = factory.SpeechServer.get_speech_servers()
        return next(s for s in servers if s._id == sid)


# --------------------------------------------------------------------
# Big-text → SpeechServer.speak must not raise
# --------------------------------------------------------------------

class TestSelectAllBigText(_W1Base):
    """A select-all on a text-heavy document yields 10-200KB strings.
    Every size must round-trip through speak() without raising."""

    def test_speak_50kb_reaches_wire_without_raising(self) -> None:
        rhv = self._server("rhvoice")
        text = ("Lorem ipsum dolor sit amet. " * 1000)[:50_000]
        # Must NOT raise.
        rhv.speak(text)
        client = _FakeSSIPClient.instances[0]
        speaks = [c for c in client.calls if c[0] == "speak"]
        self.assertEqual(len(speaks), 1)
        # SSML grew (mark tags between words) but text reached wire.
        self.assertGreater(len(speaks[0][1][0]), 50_000)

    def test_speak_200kb_does_not_raise(self) -> None:
        rhv = self._server("rhvoice")
        rhv.speak("word " * 50_000)  # 250KB
        client = _FakeSSIPClient.instances[0]
        self.assertEqual(
            len([c for c in client.calls if c[0] == "speak"]), 1
        )

    def test_speak_huge_word_count_completes_quickly(self) -> None:
        # SSML.markup_text emits a mark per word; many marks => big
        # output. Sanity check that the fix's stringify path does not
        # explode time/memory.
        import time
        rhv = self._server("rhvoice")
        text = " ".join(f"w{i}" for i in range(20_000))
        t0 = time.monotonic()
        rhv.speak(text)
        self.assertLess(time.monotonic() - t0, 5.0)


# --------------------------------------------------------------------
# Non-string text shapes — must degrade silently
# --------------------------------------------------------------------

class TestSpeakBadTextShape(_W1Base):
    """If Orca or AT-SPI ever hands us non-str selection contents (bytes,
    int, None, a list, a mock), we must NOT raise. Drop the utterance
    and log, but keep the script alive."""

    def test_speak_none_at_shared_layer_does_not_raise(self) -> None:
        # SpeechServer.speak filters None up front, but the deeper layer
        # must also be defended for the say_all path.
        factory._SharedConnection.get().speak(None)  # type: ignore[arg-type]

    def test_speak_bytes_does_not_raise(self) -> None:
        factory._SharedConnection.get().speak(b"binary garbage")  # type: ignore[arg-type]

    def test_speak_int_does_not_raise(self) -> None:
        self._server("rhvoice").speak(42)  # type: ignore[arg-type]

    def test_speak_list_does_not_raise(self) -> None:
        self._server("rhvoice").speak(["not", "a", "string"])  # type: ignore[arg-type]


# --------------------------------------------------------------------
# apply() must tolerate broken ACSS values
# --------------------------------------------------------------------

class TestApplyBadAcss(_W1Base):
    """Orca's burst-speak during select-all can produce a transient
    ACSS dict whose properties have unexpected types. apply() must
    coerce-or-skip and never propagate TypeError."""

    def test_apply_string_rate_is_skipped(self) -> None:
        rhv = self._server("rhvoice")
        rhv.speak("Hello", acss={ACSS.RATE: "fast"})  # was TypeError
        # The speak still reaches the wire — the bad rate is just
        # ignored, not catastrophic.
        client = _FakeSSIPClient.instances[0]
        self.assertGreaterEqual(
            len([c for c in client.calls if c[0] == "speak"]), 1
        )

    def test_apply_none_in_every_property_is_safe(self) -> None:
        rhv = self._server("rhvoice")
        rhv.speak(
            "Hello",
            acss={
                ACSS.RATE: None,
                ACSS.AVERAGE_PITCH: None,
                ACSS.GAIN: None,
                ACSS.FAMILY: None,
            },
        )

    def test_apply_non_dict_family_is_safe(self) -> None:
        rhv = self._server("rhvoice")
        # Family is supposed to be a dict; a list/string must NOT crash.
        rhv.speak("Hello", acss={ACSS.FAMILY: "not-a-dict"})

    def test_apply_numeric_string_is_coerced(self) -> None:
        # "5" -> 5 is the merciful coercion; the wire SET_RATE still fires.
        rhv = self._server("rhvoice")
        rhv.speak("Hello", acss={ACSS.RATE: "50"})
        client = _FakeSSIPClient.instances[0]
        sets = [c for c in client.calls if c[0] == "set_rate"]
        self.assertEqual(len(sets), 1)


# --------------------------------------------------------------------
# on_event callback must never kill the speechd communication thread
# --------------------------------------------------------------------

class TestSayAllCallbackIsolated(_W1Base):
    """speechd invokes `on_event` from its internal `_communication`
    thread (see speechd/client.py). An uncaught exception there
    silently kills that thread; the next `_recv_response()` raises
    SSIPCommunicationError ("communication thread not alive"). The
    user-visible symptom matches the W1 report: voicego-orca goes
    silent after select-all + a chunk-with-broken-context burst.

    We exercise the callback path directly with a torn-context iterator
    + verify the wrapped callback swallows the exception."""

    def _drain_glib_idle(self) -> None:
        from gi.repository import GLib
        ctx = GLib.MainContext.default()
        for _ in range(10):
            if not ctx.iteration(False):
                break

    def test_torn_ctx_copy_does_not_propagate(self) -> None:
        rhv = self._server("rhvoice")
        client = _FakeSSIPClient.instances[0]

        captured: dict = {}

        def fake_speak(text, callback=None, event_types=None):
            captured["cb"] = callback
            captured["text"] = text

        client.speak = fake_speak

        bad_ctx = mock.MagicMock()
        bad_ctx.copy.side_effect = RuntimeError("orca ctx torn mid-burst")
        bad_ctx.start_offset = 0
        bad_ctx.utterance = "Hello world from the test"
        items = iter([(bad_ctx, {})])

        rhv.say_all(items, lambda c, t: None)
        self._drain_glib_idle()
        self.assertIn("cb", captured)
        on_event = captured["cb"]
        # Simulate the speechd communication thread firing the callback.
        # Pre-fix this RAISED into the speechd thread and killed it.
        on_event(speechd.CallbackType.BEGIN)
        on_event(speechd.CallbackType.INDEX_MARK, index_mark="3:8")
        on_event(speechd.CallbackType.END)

    def test_malformed_index_mark_does_not_propagate(self) -> None:
        rhv = self._server("rhvoice")
        client = _FakeSSIPClient.instances[0]
        captured: dict = {}

        def fake_speak(text, callback=None, event_types=None):
            captured["cb"] = callback

        client.speak = fake_speak
        ctx = mock.MagicMock()
        ctx.start_offset = 0
        ctx.end_offset = 100
        ctx.utterance = "Hello world this is a multi-word phrase"
        rhv.say_all(iter([(ctx, {})]), lambda c, t: None)
        self._drain_glib_idle()
        cb = captured["cb"]
        # Index mark with garbage text → pre-fix int() raised ValueError.
        cb(speechd.CallbackType.INDEX_MARK, index_mark="not:numeric")
        cb(speechd.CallbackType.INDEX_MARK, index_mark="lone-no-colon")
        cb(speechd.CallbackType.INDEX_MARK, index_mark="")

    def test_callback_runs_on_simulated_speechd_thread(self) -> None:
        # Belt-and-braces: invoke the wrapped callback from a real
        # background thread (mimics speechd's `_communication` thread).
        # If anything escapes, the test thread captures and re-raises.
        rhv = self._server("rhvoice")
        client = _FakeSSIPClient.instances[0]
        captured: dict = {}

        def fake_speak(text, callback=None, event_types=None):
            captured["cb"] = callback

        client.speak = fake_speak
        bad = mock.MagicMock()
        bad.copy.side_effect = ZeroDivisionError("from speechd thread")
        bad.start_offset = 0
        bad.utterance = "hello from a worker thread"
        rhv.say_all(iter([(bad, {})]), lambda c, t: None)
        self._drain_glib_idle()
        cb = captured["cb"]

        thread_exc: list[BaseException] = []

        def worker() -> None:
            try:
                cb(speechd.CallbackType.BEGIN)
            except BaseException as e:  # noqa: BLE001
                thread_exc.append(e)

        t = threading.Thread(target=worker)
        t.start()
        t.join(timeout=2.0)
        self.assertFalse(t.is_alive(), "callback thread hung")
        self.assertEqual(
            thread_exc, [], "exception leaked out of wrapped callback"
        )


# --------------------------------------------------------------------
# SSIP-layer failure (the most common real crash) must not propagate
# --------------------------------------------------------------------

class TestSsipLayerFailuresAreSwallowed(_W1Base):
    """When the underlying SSIP call raises mid-speak — be it a 500
    DATA TOO LONG from speech-dispatcher, an EPIPE on the unix socket,
    or a random TypeError from a buggy speechd patch — SpeechServer.speak
    must not propagate to Orca."""

    def _make_speak_raise(self, exc: BaseException) -> None:
        client = _FakeSSIPClient.instances[0]

        def raising(text, callback=None, event_types=None):
            raise exc

        client.speak = raising

    def test_ssip_data_error_swallowed(self) -> None:
        rhv = self._server("rhvoice")
        self._make_speak_raise(
            speechd.SSIPDataError(305, "DATA TOO LONG", "...")
        )
        # Must not raise.
        rhv.speak("a" * 50_000)

    def test_ssip_communication_error_swallowed(self) -> None:
        rhv = self._server("rhvoice")
        # Forces _send's reconnect path; on the FakeSSIPClient the
        # reconnect succeeds (singleton) so retry path runs.
        self._make_speak_raise(
            speechd.SSIPCommunicationError("Speech Dispatcher connection lost.")
        )
        # Patch the fallback module so the test does NOT touch
        # user-settings.conf even on disk. P1 disarm: the disk write is
        # gated by `_persistent_fallback_if_unreachable`, which
        # re-probes voicego. To trigger the disk path we must ALSO
        # patch the probe to False — backoff alone is not enough.
        with mock.patch.object(factory, "reconnect_with_backoff", return_value=False), \
             mock.patch.object(factory, "is_voicego_reachable", return_value=False), \
             mock.patch.object(factory, "fallback_to_speech_dispatcher") as fb:
            rhv.speak("hello world")
            # The reconnect path declined AND the re-probe confirmed
            # voicego is unreachable → fallback hands off to spd.
            self.assertGreaterEqual(fb.call_count, 1)

    def test_unexpected_typeerror_swallowed(self) -> None:
        rhv = self._server("rhvoice")
        self._make_speak_raise(TypeError("speechd internal type bug"))
        # Without the W1 _safe decorator + _send catch-all this used to
        # crash Orca.
        rhv.speak("hello world")


# --------------------------------------------------------------------
# Backstop: every Orca-facing SpeechServer method tolerates rubbish input
# --------------------------------------------------------------------

class TestSpeechServerPublicMethodsDoNotRaise(_W1Base):
    """The @_safe decorator backstops every method on Orca's API
    surface. We brute-force test that no public method propagates."""

    def test_speak_with_unstringifiable_object_does_not_raise(self) -> None:
        class Boom:
            def __str__(self) -> str:
                raise RuntimeError("no str for you")
            def __len__(self) -> int:
                raise RuntimeError("no len for you")
        rhv = self._server("rhvoice")
        rhv.speak(Boom())  # type: ignore[arg-type]

    def test_set_voice_family_with_broken_dict_does_not_raise(self) -> None:
        rhv = self._server("rhvoice")
        class WeirdDict(dict):
            def __iter__(self):
                raise RuntimeError("iteration boom")
        wd = WeirdDict({"a": 1})
        rhv.set_voice_family(wd)  # type: ignore[arg-type]

    def test_hotkey_bumps_with_string_default_do_not_raise(self) -> None:
        rhv = self._server("rhvoice")
        # _default_voice could end up with a bad shape if Orca handed us
        # one. Force the bad shape directly then bump.
        rhv._default_voice = {ACSS.RATE: "not-a-number"}  # type: ignore[assignment]
        rhv.increase_speech_rate()
        rhv.decrease_speech_rate()
        rhv.increase_speech_pitch()
        rhv.decrease_speech_pitch()
        rhv.increase_speech_volume()
        rhv.decrease_speech_volume()


if __name__ == "__main__":
    unittest.main()
