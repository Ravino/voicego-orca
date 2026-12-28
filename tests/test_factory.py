# SPDX-License-Identifier: AGPL-3.0-or-later
"""Factory unit tests — mocked speechd.SSIPClient.

Covers:
  - shared-connection singleton: one SSIPClient instance is shared by
    every SpeechServer wrapper across calls.
  - get_speech_servers returns the default + one wrapper per engine
    pulled from X-ENGINES.
  - set_output_module on a wrapper calls the shared client's
    set_output_module (no second connection opened).
  - speak / char / cancel route through the shared client.
  - per-engine wrapper's get_voice_families pulls from X-LANGUAGES +
    X-VOICES, not the standard SSIP list_synthesis_voices.

Runs under stdlib unittest. speechd is imported by factory.py at module
load — system-installed; we patch the SSIPClient class on the factory
module so no real socket connect happens.
"""

from __future__ import annotations

import unittest
from unittest import mock

from voicego_orca import factory


# --------------------------------------------------------------------
# Fakes — only the speechd surface factory.py actually touches.
# --------------------------------------------------------------------

class _FakeConn:
    """The speechd._conn surface — `send_command` only."""

    def __init__(self, responses):
        self._responses = responses
        self.calls = []

    def send_command(self, command, *args):
        self.calls.append((command, args))
        key = (command,) + args
        if key not in self._responses:
            # Stand in for speechd.SSIPCommandError; catalog wraps it.
            raise RuntimeError(f"410 INVALID PARAM: no response for {key}")
        return self._responses[key]


class _FakeSSIPClient:
    """The speechd.SSIPClient surface factory._SharedConnection drives.

    We record set_priority/set_data_mode/set_output_module/speak/char/
    cancel calls so tests can assert on them; the rest is best-effort.
    """

    instances: list[_FakeSSIPClient] = []

    def __init__(self, *args, **kwargs):
        # Record construction (lets tests assert "only one client ever made").
        _FakeSSIPClient.instances.append(self)
        self.init_args = args
        self.init_kwargs = kwargs
        self.calls: list[tuple] = []
        # XEngines/XLanguages/XVoices stubbed via _FakeConn responses
        # provided by the test fixture.
        self._conn = None  # populated by test setUp

    def _record(self, name, *args, **kwargs):
        self.calls.append((name, args, kwargs))

    def set_priority(self, p):
        self._record("set_priority", p)

    def set_data_mode(self, m):
        self._record("set_data_mode", m)

    def set_output_module(self, m):
        self._record("set_output_module", m)

    def set_synthesis_voice(self, v):
        self._record("set_synthesis_voice", v)

    def set_language(self, l):
        self._record("set_language", l)

    def set_rate(self, r):
        self._record("set_rate", r)

    def set_pitch(self, p):
        self._record("set_pitch", p)

    def set_volume(self, v):
        self._record("set_volume", v)

    def set_punctuation(self, p):
        self._record("set_punctuation", p)

    def set_cap_let_recogn(self, m):
        self._record("set_cap_let_recogn", m)

    def speak(self, text, callback=None, event_types=None):
        self._record("speak", text, callback=callback, event_types=event_types)

    def char(self, c):
        self._record("char", c)

    def cancel(self):
        self._record("cancel")

    def close(self):
        self._record("close")


# --------------------------------------------------------------------
# Shared fixture
# --------------------------------------------------------------------

class _FactoryTestBase(unittest.TestCase):
    """Patches speechd.SSIPClient with a recording fake + resets the
    factory singletons before each test."""

    def setUp(self) -> None:
        # Reset both singletons; otherwise tests leak state into each other.
        factory._SharedConnection._instance = None
        factory.SpeechServer._active_servers.clear()
        _FakeSSIPClient.instances.clear()

        # Patch the SSIPClient symbol on the factory module so
        # _SharedConnection._connect() builds our fake.
        self._client_patch = mock.patch.object(
            factory.speechd, "SSIPClient", _FakeSSIPClient
        )
        self._client_patch.start()

        # Make the reachability probe a no-op True so the factory
        # proceeds to construct the shared connection. (TestGetSpeechServers
        # overrides this in its own test to verify the False branch.)
        self._probe_patch = mock.patch.object(
            factory, "is_voicego_reachable", return_value=True
        )
        self._probe_patch.start()

        # The catalog's fetch_engines call drives client._conn.send_command;
        # populate a default X-ENGINES response. Per-test methods may
        # override _conn before triggering connect.
        self._default_responses = {
            ("X-ENGINES",): (
                282,
                "OK ENGINE LIST SENT",
                ("espeakng enabled default", "rhvoice enabled", "piper enabled"),
            ),
        }
        # Intercept _FakeSSIPClient.__init__ to also attach a _conn that
        # uses self._responses.
        original_init = _FakeSSIPClient.__init__
        test_self = self

        def init_with_conn(client_self, *args, **kwargs):
            original_init(client_self, *args, **kwargs)
            client_self._conn = _FakeConn(test_self._default_responses)

        self._init_patch = mock.patch.object(
            _FakeSSIPClient, "__init__", init_with_conn
        )
        self._init_patch.start()

    def tearDown(self) -> None:
        self._init_patch.stop()
        self._probe_patch.stop()
        self._client_patch.stop()
        factory._SharedConnection._instance = None
        factory.SpeechServer._active_servers.clear()


# --------------------------------------------------------------------
# Tests
# --------------------------------------------------------------------

class TestSharedConnectionSingleton(_FactoryTestBase):
    def test_first_call_opens_one_ssipclient(self) -> None:
        conn = factory._SharedConnection.get()
        self.assertIsNotNone(conn)
        self.assertEqual(len(_FakeSSIPClient.instances), 1)

    def test_second_call_reuses_singleton(self) -> None:
        c1 = factory._SharedConnection.get()
        c2 = factory._SharedConnection.get()
        self.assertIs(c1, c2)
        self.assertEqual(len(_FakeSSIPClient.instances), 1)

    def test_engines_cached_from_xengines_at_connect(self) -> None:
        conn = factory._SharedConnection.get()
        self.assertEqual(
            tuple(e.name for e in conn.engines()),
            ("espeakng", "rhvoice", "piper"),
        )
        self.assertEqual(conn.default_engine_name(), "espeakng")

    def test_empty_xengines_is_not_fatal(self) -> None:
        # voicego up, but no enabled engines — _SharedConnection still
        # initialises; .engines() is (); factory will surface
        # default-only later.
        self._default_responses[("X-ENGINES",)] = (282, "OK ENGINE LIST SENT", ())
        conn = factory._SharedConnection.get()
        self.assertEqual(conn.engines(), ())
        self.assertIsNone(conn.default_engine_name())


class TestGetSpeechServers(_FactoryTestBase):
    def test_returns_default_plus_one_per_engine(self) -> None:
        servers = factory.SpeechServer.get_speech_servers()
        ids = [s._id for s in servers]
        # default first, then engines in X-ENGINES order.
        self.assertEqual(ids, ["default", "espeakng", "rhvoice", "piper"])

    def test_one_shared_client_across_all_wrappers(self) -> None:
        factory.SpeechServer.get_speech_servers()
        # Even though there are 4 SpeechServer wrappers, exactly one
        # SSIPClient was constructed.
        self.assertEqual(len(_FakeSSIPClient.instances), 1)

    def test_idempotent_reuses_active_servers(self) -> None:
        s1 = factory.SpeechServer.get_speech_servers()
        s2 = factory.SpeechServer.get_speech_servers()
        self.assertEqual([id(x) for x in s1], [id(x) for x in s2])

    def test_unreachable_voicego_returns_empty(self) -> None:
        # When fallback.is_voicego_reachable returns False the factory
        # short-circuits to []. (Gate 3 hooks the real fallback here.)
        with mock.patch.object(factory, "is_voicego_reachable", return_value=False):
            self.assertEqual(factory.SpeechServer.get_speech_servers(), [])


class TestCleanedCatalogAndStaleServerInfo(_FactoryTestBase):
    """Current voicego lineup + a saved Orca settings entry naming a
    removed engine (e.g. ['nikolai', 'nikolai'])."""

    def setUp(self) -> None:
        super().setUp()
        self._default_responses[("X-ENGINES",)] = (
            282,
            "OK ENGINE LIST SENT",
            (
                "espeak-ng enabled default",
                "granit enabled",
                "lumen enabled",
                "newfon enabled",
                "piper enabled",
                "vesper enabled",
                "zarya enabled",
            ),
        )
        self._default_responses.update({
            ("X-LANGUAGES", "granit"): (283, "OK", ("ru Russian",)),
            ("X-VOICES", "granit", "ru"): (
                284, "OK",
                (
                    "miron11 male lazy",
                    "miron16 male lazy",
                    "miron16ct male lazy",
                ),
            ),
            ("X-LANGUAGES", "lumen"): (283, "OK", ("ru Russian",)),
            ("X-VOICES", "lumen", "ru"): (
                284, "OK",
                (
                    "kira female lazy",
                    "kira_premium female lazy",
                    "mila female lazy",
                    "mila_premium female lazy",
                    "yar male lazy",
                    "yar_premium male lazy",
                ),
            ),
            ("X-LANGUAGES", "vesper"): (283, "OK", ("ru Russian",)),
            ("X-VOICES", "vesper", "ru"): (
                284, "OK", ("mark male lazy", "taya female lazy"),
            ),
            ("X-LANGUAGES", "zarya"): (283, "OK", ("ru Russian",)),
            ("X-VOICES", "zarya", "ru"): (284, "OK", ("sonya female lazy",)),
        })

    def test_new_engines_are_exposed_dynamically(self) -> None:
        servers = factory.SpeechServer.get_speech_servers()
        ids = [s._id for s in servers]
        self.assertEqual(
            ids,
            [
                "default", "espeak-ng", "granit", "lumen",
                "newfon", "piper", "vesper", "zarya",
            ],
        )
        lumen = next(s for s in servers if s._id == "lumen")
        voices = [
            name for name, _lang, _variant in
            lumen.get_voice_families_for_language("ru", "RU")
        ]
        self.assertIn("yar_premium", voices)
        self.assertIn("mila_premium", voices)
        zarya = next(s for s in servers if s._id == "zarya")
        self.assertEqual(
            zarya.get_voice_families_for_language("ru", "RU")[0][0], "sonya"
        )

    def test_stale_saved_speech_server_info_falls_back_to_default(self) -> None:
        srv = factory.SpeechServer.get_speech_server(["nikolai", "nikolai"])
        self.assertIsNotNone(srv)
        self.assertEqual(srv._id, "default")
        self.assertNotIn("nikolai", factory.SpeechServer._active_servers)
        client = _FakeSSIPClient.instances[0]
        self.assertFalse(
            [c for c in client.calls if c[0] == "set_output_module"
             and c[1][0] == "nikolai"]
        )

    def test_valid_saved_speech_server_info_is_kept(self) -> None:
        srv = factory.SpeechServer.get_speech_server(["lumen", "lumen"])
        self.assertIsNotNone(srv)
        self.assertEqual(srv._id, "lumen")

    def test_get_speech_servers_refreshes_engine_catalog(self) -> None:
        first = [s._id for s in factory.SpeechServer.get_speech_servers()]
        self.assertIn("lumen", first)
        # A plugin is installed on the live daemon while Orca stays open.
        self._default_responses[("X-ENGINES",)] = (
            282, "OK ENGINE LIST SENT",
            (
                "espeak-ng enabled default",
                "granit enabled",
                "lumen enabled",
                "zarya enabled",
                "zephyr enabled",
            ),
        )
        ids = [s._id for s in factory.SpeechServer.get_speech_servers()]
        self.assertIn("zephyr", ids)
        # A removed plugin disappears from the list too.
        self._default_responses[("X-ENGINES",)] = (
            282, "OK ENGINE LIST SENT",
            ("espeak-ng enabled default", "granit enabled"),
        )
        ids = [s._id for s in factory.SpeechServer.get_speech_servers()]
        self.assertEqual(ids, ["default", "espeak-ng", "granit"])

    def test_refresh_failure_keeps_cached_engines(self) -> None:
        factory.SpeechServer.get_speech_servers()
        del self._default_responses[("X-ENGINES",)]
        ids = [s._id for s in factory.SpeechServer.get_speech_servers()]
        self.assertIn("lumen", ids)
        self.assertIn("zarya", ids)


class TestSetOutputModuleRoutesThroughShared(_FactoryTestBase):
    def test_per_engine_wrapper_calls_shared_set_output_module(self) -> None:
        servers = factory.SpeechServer.get_speech_servers()
        # The engine wrappers (after the 'default') activate themselves on init.
        # Each construction emits exactly one set_output_module call.
        client = _FakeSSIPClient.instances[0]
        calls = [c for c in client.calls if c[0] == "set_output_module"]
        self.assertEqual([c[1][0] for c in calls], ["espeakng", "rhvoice", "piper"])
        # No second client was opened.
        self.assertEqual(len(_FakeSSIPClient.instances), 1)

    def test_set_output_module_idempotent_on_same_active(self) -> None:
        factory.SpeechServer.get_speech_servers()
        client = _FakeSSIPClient.instances[0]
        active_before = len([c for c in client.calls if c[0] == "set_output_module"])
        # Re-select the already-active module — should NOT emit again.
        factory._SharedConnection.get().select_module("piper")
        active_after = len([c for c in client.calls if c[0] == "set_output_module"])
        self.assertEqual(active_after, active_before)


class TestSpeakRoutesThroughShared(_FactoryTestBase):
    def test_speak_calls_shared_client_speak_with_ssml(self) -> None:
        import re
        servers = factory.SpeechServer.get_speech_servers()
        client = _FakeSSIPClient.instances[0]
        espeakng = next(s for s in servers if s._id == "espeakng")
        espeakng.speak("Document loaded.")
        speaks = [c for c in client.calls if c[0] == "speak"]
        self.assertEqual(len(speaks), 1)
        # SSML markup wraps the text with <mark name="..."/> tags between
        # words (for INDEX MARK progress callbacks). The text reappears
        # after stripping element tags.
        text_arg = speaks[0][1][0]
        self.assertIn("<speak>", text_arg)
        stripped = re.sub(r"<[^>]+>", "", text_arg)
        self.assertIn("Document loaded.", stripped)

    def test_single_char_routes_to_char_not_speak(self) -> None:
        servers = factory.SpeechServer.get_speech_servers()
        client = _FakeSSIPClient.instances[0]
        espeakng = next(s for s in servers if s._id == "espeakng")
        espeakng.speak("A")
        chars = [c for c in client.calls if c[0] == "char"]
        self.assertEqual(len(chars), 1)
        self.assertEqual(chars[0][1][0], "A")

    def test_stop_calls_cancel(self) -> None:
        servers = factory.SpeechServer.get_speech_servers()
        client = _FakeSSIPClient.instances[0]
        servers[0].stop()
        cancels = [c for c in client.calls if c[0] == "cancel"]
        self.assertEqual(len(cancels), 1)


class TestVoiceCatalogueUsesXVerbs(_FactoryTestBase):
    def setUp(self) -> None:
        super().setUp()
        self._default_responses.update({
            ("X-LANGUAGES", "espeakng"): (
                283,
                "OK",
                ("en-US English (America)",),
            ),
            ("X-VOICES", "espeakng", "en-US"): (
                284,
                "OK",
                ("English (America) male lazy",),
            ),
        })

    def test_get_voice_families_pulls_from_xlanguages_xvoices(self) -> None:
        servers = factory.SpeechServer.get_speech_servers()
        espeakng = next(s for s in servers if s._id == "espeakng")
        families = espeakng.get_voice_families()
        self.assertEqual(len(families), 1)
        from orca import speechserver as orca_ss
        fam = families[0]
        self.assertEqual(fam[orca_ss.VoiceFamily.NAME], "English (America)")
        self.assertEqual(fam[orca_ss.VoiceFamily.LANG], "en")
        self.assertEqual(fam[orca_ss.VoiceFamily.DIALECT], "US")

    def test_default_server_uses_xengines_default_engine(self) -> None:
        # The default pseudo-server reports voices of the engine
        # flagged 'default' in X-ENGINES (espeakng in our fixture) when
        # no module has been explicitly selected on the shared
        # connection. We materialize ONLY the default server (not via
        # get_speech_servers, which constructs per-engine wrappers that
        # would each call select_module and leave the shared
        # active_module pointing at the last one created — see Orca
        # SDF parity in `_effective_engine`).
        default = factory.SpeechServer._get_speech_server(
            factory.SpeechServer.DEFAULT_SERVER_ID
        )
        self.assertIsNotNone(default)
        families = default.get_voice_families()
        # Same content as the espeakng wrapper would report.
        self.assertEqual(len(families), 1)

    def test_default_server_stays_on_catalog_default_after_wrappers_constructed(self) -> None:
        # get_speech_servers constructs per-engine wrappers; each wrapper
        # activates its module on the shared connection. The default
        # pseudo-server must still report the X-ENGINES default engine's
        # voices, not whatever wrapper happened to be constructed last.
        servers = factory.SpeechServer.get_speech_servers()
        default = next(s for s in servers if s._id == "default")
        families = default.get_voice_families()
        from orca import speechserver as orca_ss
        names = [f[orca_ss.VoiceFamily.NAME] for f in families]
        self.assertEqual(names, ["English (America)"])

    def test_default_server_follows_explicit_output_module(self) -> None:
        # Orca's Voice Family dropdown calls set_output_module on the
        # current server with the user's pick; the next
        # get_voice_families call must surface THAT engine's voices,
        # not the X-ENGINES default. Mirrors Orca SDF behavior
        # (speechdispatcherfactory.py:187-198).
        # Register catalog for rhvoice so the assertion is meaningful.
        self._default_responses.update({
            ("X-LANGUAGES", "rhvoice"): (
                283, "OK", ("ru Russian",),
            ),
            ("X-VOICES", "rhvoice", "ru"): (
                284, "OK", ("Aleksandr male lazy", "Anna female lazy"),
            ),
        })
        default = factory.SpeechServer._get_speech_server(
            factory.SpeechServer.DEFAULT_SERVER_ID
        )
        # User picks rhvoice in the Synthesis dropdown.
        default.set_output_module("rhvoice")
        families = default.get_voice_families()
        from orca import speechserver as orca_ss
        names = [f[orca_ss.VoiceFamily.NAME] for f in families]
        self.assertEqual(names, ["Aleksandr", "Anna"])


class TestSelectModuleUnknownTriggersFallback(_FactoryTestBase):
    """Owner-critical safety + P1 footgun-disarm contract.

    Pre-disarm (Jun 5–9): select_module on an unknown name called
    `fallback_to_speech_dispatcher` UNCONDITIONALLY, rewriting
    `~/.local/share/orca/user-settings.conf` on disk every single time.
    Forensics: 50 silent rewrites in 4 days with voicego up.

    Post-disarm (2026-06-09): the path now goes through
    `_persistent_fallback_if_unreachable`, which gates the disk write
    on a live reachability probe. With voicego reachable (the normal
    case for a catalog mismatch — voicego JUST handed us the catalog!)
    we DEGRADE in-process and do NOT rewrite disk. Only when voicego
    is also actually unreachable does the disk rewrite fire.

    See STATUS.md Blocker 3, and the P1 disarm rationale in factory.py.
    """

    def test_unknown_module_with_reachable_voicego_does_not_write_disk(self) -> None:
        """The standard catalog-mismatch case (voicego up, just a stale
        engine name) MUST NOT rewrite user-settings.conf. The probe is
        already patched to True via _FactoryTestBase.setUp."""
        with mock.patch.object(factory, "fallback_to_speech_dispatcher") as fb:
            conn = factory._SharedConnection.get()
            conn.select_module("nonexistent-engine")
            # NO disk write — probe says voicego is reachable.
            self.assertEqual(fb.call_count, 0)
            # But the in-process degrade fired.
            self.assertTrue(conn._session_degraded)

    def test_unknown_module_with_unreachable_voicego_writes_disk_once(self) -> None:
        """Only when voicego truly is gone (probe = False) may the
        persistent path rewrite user-settings.conf — and even then,
        exactly once per session."""
        with mock.patch.object(factory, "fallback_to_speech_dispatcher") as fb, \
             mock.patch.object(factory, "is_voicego_reachable", return_value=False):
            conn = factory._SharedConnection.get()
            conn.select_module("nonexistent-engine")
            self.assertEqual(fb.call_count, 1)
            reason = fb.call_args[0][0]
            self.assertIn("nonexistent-engine", reason)
            self.assertIn("voicego catalog missing module", reason)

    def test_second_unknown_does_not_re_trigger_persistent_path(self) -> None:
        """Once the persistent fallback has fired this session, the
        once-per-session guard must NOT re-trigger (no .bak thrash)."""
        with mock.patch.object(factory, "fallback_to_speech_dispatcher") as fb, \
             mock.patch.object(factory, "is_voicego_reachable", return_value=False):
            conn = factory._SharedConnection.get()
            conn.select_module("nonexistent-engine")
            conn.select_module("another-unknown")
            conn.select_module("third-unknown")
            self.assertEqual(fb.call_count, 1)

    def test_reset_clears_fallback_guard(self) -> None:
        """A real reconnect is a fresh session — both the
        once-per-session disk guard AND the session-degraded flag clear."""
        with mock.patch.object(factory, "fallback_to_speech_dispatcher") as fb, \
             mock.patch.object(factory, "is_voicego_reachable", return_value=False):
            conn = factory._SharedConnection.get()
            conn.select_module("nonexistent-engine")
            self.assertEqual(fb.call_count, 1)
            self.assertTrue(conn._fallback_triggered)
            conn.reset()
            self.assertFalse(conn._fallback_triggered)
            self.assertFalse(conn._session_degraded)
            conn.select_module("another-unknown")
            self.assertEqual(fb.call_count, 2)

    def test_known_module_does_not_trigger_fallback(self) -> None:
        # Sanity: the fallback path must not fire on legitimate modules.
        with mock.patch.object(factory, "fallback_to_speech_dispatcher") as fb:
            conn = factory._SharedConnection.get()
            conn.select_module("piper")  # in the fixture's X-ENGINES
            self.assertEqual(fb.call_count, 0)
            self.assertFalse(conn._session_degraded)

    def test_empty_module_name_does_not_trigger_fallback(self) -> None:
        # select_module("") / select_module(None) are no-ops, not errors.
        with mock.patch.object(factory, "fallback_to_speech_dispatcher") as fb:
            conn = factory._SharedConnection.get()
            conn.select_module(None)
            conn.select_module("")
            self.assertEqual(fb.call_count, 0)
            self.assertFalse(conn._session_degraded)


# --------------------------------------------------------------------
# dev5 defense-in-depth: every silent-return site routes through fallback
# --------------------------------------------------------------------

class TestSendCatchAllTriggersFallback(_FactoryTestBase):
    """P1 footgun-disarm contract for `_send`'s catch-all.

    Pre-disarm: `_send`'s `except Exception` catch-all routed through
    `_trigger_silent_fallback` which unconditionally rewrote
    `user-settings.conf`. A single unexpected exception (a TypeError
    deep inside a 3rd-party stack, an AttributeError on a transient
    None) flipped the owner off voicego permanently.

    Post-disarm: the catch-all routes through `_session_fallback` —
    in-memory `_session_degraded = True`, NO disk write. The next
    `_send` call retries voicego unchanged. SSIPCommunicationError is
    still the legitimate "voicego is gone" signal and follows the
    persistent path (gated on a probe).
    """

    def test_unexpected_exception_in_send_session_degrades_only(self) -> None:
        """A surprise RuntimeError inside _send MUST NOT touch disk.
        The flag MUST be flipped so callers/tests can observe the
        degrade fired."""
        with mock.patch.object(factory, "fallback_to_speech_dispatcher") as fb:
            conn = factory._SharedConnection.get()

            def boom(*args: object, **kwargs: object) -> None:
                raise RuntimeError("boom — unexpected wire error")

            conn._send(boom, "anything")
            # No disk write — this is a transient bug, not an outage.
            self.assertEqual(fb.call_count, 0)
            # In-process degrade fired.
            self.assertTrue(conn._session_degraded)

    def test_fifty_unexpected_exceptions_do_not_touch_disk(self) -> None:
        """Owner forensics: 50 silent rewrites Jun 5–9. Disarm contract:
        50 transient exceptions = 0 disk writes. The in-memory flag
        stays True (idempotent set), and the disk path is never reached."""
        with mock.patch.object(factory, "fallback_to_speech_dispatcher") as fb:
            conn = factory._SharedConnection.get()

            def boom(*args: object, **kwargs: object) -> None:
                raise RuntimeError("boom")

            for _ in range(50):
                conn._send(boom)
            self.assertEqual(fb.call_count, 0)
            self.assertTrue(conn._session_degraded)


class TestApplyClientNoneTriggersFallback(_FactoryTestBase):
    """P1 footgun-disarm contract for `apply(client=None)`.

    The `_client is None` state appears in two distinct situations:
      (a) voicego just died and `_close()` set it to None; or
      (b) a transient race — a speak landed between `_close()` and
          `_connect()` during a normal reconnect.

    Only (a) justifies a disk rewrite of user-settings.conf. The new
    path goes through `_persistent_fallback_if_unreachable` which
    probes voicego to disambiguate (a) from (b) — if voicego answers,
    we degrade in-process and the next `_send` will `_ensure_connected`
    and recover transparently.
    """

    def test_apply_with_none_client_reachable_voicego_no_disk(self) -> None:
        """Case (b): voicego is reachable (test fixture stubs probe to
        True). The persistent path demotes to session-only — no disk
        write, no .bak file."""
        with mock.patch.object(factory, "fallback_to_speech_dispatcher") as fb:
            conn = factory._SharedConnection.get()
            conn._client = None  # simulate post-disconnect race
            conn.apply({}, None)
            self.assertEqual(fb.call_count, 0)
            self.assertTrue(conn._session_degraded)

    def test_apply_with_none_client_unreachable_voicego_writes_disk(self) -> None:
        """Case (a): voicego is truly gone. Disk rewrite fires once."""
        with mock.patch.object(factory, "fallback_to_speech_dispatcher") as fb, \
             mock.patch.object(factory, "is_voicego_reachable", return_value=False):
            conn = factory._SharedConnection.get()
            conn._client = None
            conn.apply({}, None)
            self.assertEqual(fb.call_count, 1)
            reason = fb.call_args[0][0]
            self.assertIn("apply()", reason)
            self.assertIn("no SSIP client", reason)

    def test_second_apply_with_none_client_does_not_re_trigger(self) -> None:
        """Once-per-session guard: even with voicego unreachable on
        every call, the disk path runs at most once."""
        with mock.patch.object(factory, "fallback_to_speech_dispatcher") as fb, \
             mock.patch.object(factory, "is_voicego_reachable", return_value=False):
            conn = factory._SharedConnection.get()
            conn._client = None
            conn.apply({}, None)
            conn.apply({}, None)
            self.assertEqual(fb.call_count, 1)


class TestSpeakClientNoneTriggersFallback(_FactoryTestBase):
    """P1 footgun-disarm contract for `speak(client=None)`.

    Same disambiguation as TestApplyClientNoneTriggersFallback:
    `_client is None` is a transient state during a reconnect race AND
    a permanent state when voicego is gone. The probe inside
    `_persistent_fallback_if_unreachable` tells them apart and only
    rewrites disk in the permanent case.
    """

    def test_speak_with_none_client_reachable_voicego_no_disk(self) -> None:
        """Reachable voicego → session-only degrade → no disk."""
        with mock.patch.object(factory, "fallback_to_speech_dispatcher") as fb:
            conn = factory._SharedConnection.get()
            conn._client = None
            conn.speak("hello world")
            self.assertEqual(fb.call_count, 0)
            self.assertTrue(conn._session_degraded)

    def test_speak_with_none_client_unreachable_voicego_writes_disk(self) -> None:
        """Unreachable voicego → persistent fallback fires once."""
        with mock.patch.object(factory, "fallback_to_speech_dispatcher") as fb, \
             mock.patch.object(factory, "is_voicego_reachable", return_value=False):
            conn = factory._SharedConnection.get()
            conn._client = None
            conn.speak("hello world")
            self.assertEqual(fb.call_count, 1)
            reason = fb.call_args[0][0]
            self.assertIn("speak()", reason)
            self.assertIn("no SSIP client", reason)
            self.assertIn("silent", reason)

    def test_single_char_speak_with_none_client_unreachable_writes_disk_once(self) -> None:
        """speak("A") hits the client-None guard before the single-char
        branch; with voicego unreachable the disk rewrite fires once."""
        with mock.patch.object(factory, "fallback_to_speech_dispatcher") as fb, \
             mock.patch.object(factory, "is_voicego_reachable", return_value=False):
            conn = factory._SharedConnection.get()
            conn._client = None
            conn.speak("A")
            self.assertEqual(fb.call_count, 1)

    def test_second_speak_with_none_client_does_not_re_trigger(self) -> None:
        """Once-per-session guard holds across multiple speaks with
        voicego permanently unreachable."""
        with mock.patch.object(factory, "fallback_to_speech_dispatcher") as fb, \
             mock.patch.object(factory, "is_voicego_reachable", return_value=False):
            conn = factory._SharedConnection.get()
            conn._client = None
            conn.speak("first")
            conn.speak("second")
            conn.speak("third")
            self.assertEqual(fb.call_count, 1)


class TestSetOutputModuleDefaultSentinel(_FactoryTestBase):
    """Bug #3 (real-Orca testing 2026-05-30): the "default" pseudo-server
    ID is a sentinel meaning "use voicegod's TOML default engine", not a
    real engine name. `SpeechServer.set_output_module("default")` must
    NOT reach `_conn.select_module` — that path would treat "default" as
    an unknown module name and false-positive trigger the dev5 fallback
    to speech-dispatcher, breaking the install end-to-end.
    """

    def test_set_output_module_default_skipped(self) -> None:
        factory.SpeechServer.get_speech_servers()
        conn = factory._SharedConnection.get()
        with mock.patch.object(conn, "select_module") as sm:
            default_server = next(
                s for s in factory.SpeechServer.get_speech_servers()
                if s._id == "default"
            )
            default_server.set_output_module("default")
            sm.assert_not_called()

    def test_set_output_module_real_module_calls_select(self) -> None:
        factory.SpeechServer.get_speech_servers()
        conn = factory._SharedConnection.get()
        with mock.patch.object(conn, "select_module") as sm:
            srv = next(
                s for s in factory.SpeechServer.get_speech_servers()
                if s._id == "espeakng"
            )
            srv.set_output_module("rhvoice")
            sm.assert_called_once_with("rhvoice")

    def test_set_output_module_default_does_not_trigger_fallback(self) -> None:
        # Negative test: the bug we're fixing manifested as a false-
        # positive fallback. Verify NO fallback fires for "default".
        with mock.patch.object(factory, "fallback_to_speech_dispatcher") as fb:
            factory.SpeechServer.get_speech_servers()
            default_server = next(
                s for s in factory.SpeechServer.get_speech_servers()
                if s._id == "default"
            )
            default_server.set_output_module("default")
            self.assertEqual(fb.call_count, 0)


class TestSilentFallbackGuardSharedAcrossSites(_FactoryTestBase):
    """The `_fallback_triggered` guard is a single flag on the shared
    connection — once any persistent-fallback site fires, every other
    site that reaches the same guard logs + returns without re-writing
    disk. Prevents user-settings.conf thrash when multiple paths fire
    in close succession (e.g. apply() then speak() in the same Orca
    speech turn).

    P1 disarm note: the guard only applies to the PERSISTENT path. The
    session-only path is intentionally unguarded (every transient
    exception MUST log) but is also incapable of touching disk.
    """

    def test_select_module_then_apply_only_one_disk_write(self) -> None:
        """All three paths converge on `_persistent_fallback_if_unreachable`
        with voicego unreachable; the once-per-session guard pins disk
        writes to exactly one."""
        with mock.patch.object(factory, "fallback_to_speech_dispatcher") as fb, \
             mock.patch.object(factory, "is_voicego_reachable", return_value=False):
            conn = factory._SharedConnection.get()
            conn.select_module("nonexistent")
            conn._client = None
            conn.apply({}, None)
            conn.speak("hello")
            self.assertEqual(fb.call_count, 1)

    def test_reset_clears_guard_across_all_sites(self) -> None:
        with mock.patch.object(factory, "fallback_to_speech_dispatcher") as fb, \
             mock.patch.object(factory, "is_voicego_reachable", return_value=False):
            conn = factory._SharedConnection.get()
            conn.select_module("nonexistent")
            self.assertEqual(fb.call_count, 1)
            conn.reset()  # fresh session, guard clears
            conn._client = None  # reset() reconnects, but we re-null for the test
            conn.speak("after-reset")
            self.assertEqual(fb.call_count, 2)


if __name__ == "__main__":
    unittest.main()
