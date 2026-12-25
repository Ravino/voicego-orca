# SPDX-License-Identifier: AGPL-3.0-or-later
"""Orca 48.1 compatibility tests.

Installed Debian 13 Orca 48.1 uses the legacy camelCase speech-server
factory API, `orca.settings.speechFactoryModules`, `SSML.markupText` and
SayAllContext's camelCase attributes. These tests pin that surface in
addition to the Orca >= 50 snake_case API exercised by the rest of the
suite.
"""

from __future__ import annotations

import json
import os
import tempfile
import unittest
from pathlib import Path
from unittest import mock

import speechd
from orca import speech_and_verbosity_manager
from orca import settings as orca_settings

from voicego_orca import cli, factory, fallback

from tests.test_factory import _FactoryTestBase, _FakeSSIPClient


class TestVoicegoAddress(unittest.TestCase):
    def setUp(self) -> None:
        self._env = mock.patch.dict(os.environ, {}, clear=False)
        self._env.start()
        for key in ("VOICEGO_SOCKET", "SPEECHD_ADDRESS"):
            os.environ.pop(key, None)

    def tearDown(self) -> None:
        self._env.stop()

    def test_default_is_flat_runtime_socket(self) -> None:
        with mock.patch.dict(os.environ, {"XDG_RUNTIME_DIR": "/run/user/123"}):
            self.assertEqual(
                factory._voicego_address(),
                "unix_socket:/run/user/123/voicego.sock",
            )

    def test_env_accepts_raw_path(self) -> None:
        os.environ["VOICEGO_SOCKET"] = "/tmp/test-voicego.sock"
        self.assertEqual(
            factory._voicego_address(),
            "unix_socket:/tmp/test-voicego.sock",
        )

    def test_env_accepts_full_address(self) -> None:
        os.environ["VOICEGO_SOCKET"] = "unix_socket:/tmp/test.sock"
        self.assertEqual(
            factory._voicego_address(),
            "unix_socket:/tmp/test.sock",
        )

    def test_speechd_address_fallback(self) -> None:
        os.environ["SPEECHD_ADDRESS"] = "unix:/tmp/from-speechd.sock"
        self.assertEqual(
            factory._voicego_address(),
            "unix_socket:/tmp/from-speechd.sock",
        )


class TestSpeechdConnectOptions(unittest.TestCase):
    def test_passes_address_and_disables_autospawn(self) -> None:
        import sys
        sys.path.insert(0, "tests")
        from test_factory import _FakeConn

        captured: dict = {}

        class Client:
            def __init__(self, name, component="default", address=None, autospawn=None):
                captured.update(
                    name=name,
                    component=component,
                    address=address,
                    autospawn=autospawn,
                )
                self._conn = _FakeConn(
                    {("X-ENGINES",): (282, "OK", ("espeak-ng enabled default",))}
                )

            def set_priority(self, p):
                pass

            def set_data_mode(self, d):
                pass

            def close(self):
                pass

        old = factory._SharedConnection._instance
        factory._SharedConnection._instance = None
        try:
            with mock.patch.object(factory.speechd, "SSIPClient", Client), \
                 mock.patch.dict(
                     os.environ, {"XDG_RUNTIME_DIR": "/run/user/123"}
                 ):
                os.environ.pop("VOICEGO_SOCKET", None)
                os.environ.pop("SPEECHD_ADDRESS", None)
                conn = factory._SharedConnection.get()
            self.assertIsNotNone(conn._client)
            self.assertEqual(captured["address"], "unix_socket:/run/user/123/voicego.sock")
            self.assertFalse(captured["autospawn"])
        finally:
            factory._SharedConnection._instance = old


class TestOrca48CamelCaseFactory(_FactoryTestBase):
    def test_factory_name_and_servers(self) -> None:
        self.assertEqual(factory.SpeechServer.getFactoryName(), "voicego")
        servers = factory.SpeechServer.getSpeechServers()
        self.assertEqual(
            [s._id for s in servers],
            ["default", "espeakng", "rhvoice", "piper"],
        )
        self.assertIs(
            factory.SpeechServer.get_speech_server(
                ["Default Synthesizer", "default"]
            ),
            servers[0],
        )

    def test_shutdown_active_servers_via_instance(self) -> None:
        servers = factory.SpeechServer.getSpeechServers()
        # Orca 48.1's refresh_speech calls this on the server instance.
        servers[0].shutdownActiveServers()
        self.assertEqual(factory.SpeechServer._active_servers, {})

    def test_unreachable_get_speech_server_returns_none(self) -> None:
        old = factory._SharedConnection._instance
        factory._SharedConnection._instance = None
        factory.SpeechServer._active_servers.clear()
        try:
            class Boom:
                def __init__(self, *a, **kw):
                    raise OSError("no voicego")

            with mock.patch.object(factory.speechd, "SSIPClient", Boom):
                srv = factory.SpeechServer.get_speech_server(
                    ["Default Synthesizer", "default"]
                )
            self.assertIsNone(srv)
            self.assertEqual(factory.SpeechServer._active_servers, {})
        finally:
            factory._SharedConnection._instance = old

    def test_get_voice_families_camel_alias(self) -> None:
        self._default_responses.update({
            ("X-LANGUAGES", "espeakng"): (283, "OK", ("en-US English (America)",)),
            ("X-VOICES", "espeakng", "en-US"): (
                284, "OK", ("English (America) male lazy",),
            ),
        })
        servers = factory.SpeechServer.getSpeechServers()
        espeakng = next(s for s in servers if s._id == "espeakng")
        families = espeakng.getVoiceFamilies()
        self.assertEqual(len(families), 1)
        self.assertEqual(families[0]["name"], "English (America)")

    def test_output_module_camel_aliases(self) -> None:
        servers = factory.SpeechServer.getSpeechServers()
        espeakng = next(s for s in servers if s._id == "espeakng")
        self.assertEqual(espeakng.getOutputModule(), "espeakng")
        self.assertEqual(
            factory.SpeechServer.getSpeechServers()[0].list_output_modules(),
            ("espeakng", "rhvoice", "piper"),
        )
        espeakng.setOutputModule("rhvoice")
        conn = factory._SharedConnection.get()
        self.assertEqual(conn.active_module, "rhvoice")

    def test_punctuation_and_capitalization_no_arg(self) -> None:
        servers = factory.SpeechServer.getSpeechServers()
        espeakng = next(s for s in servers if s._id == "espeakng")
        client = _FakeSSIPClient.instances[0]
        old_style = orca_settings.capitalizationStyle
        old_punct = orca_settings.verbalizePunctuationStyle
        try:
            orca_settings.capitalizationStyle = "icon"
            orca_settings.verbalizePunctuationStyle = (
                orca_settings.PUNCTUATION_STYLE_SOME
            )
            espeakng.updateCapitalizationStyle()
            espeakng.updatePunctuationLevel()
        finally:
            orca_settings.capitalizationStyle = old_style
            orca_settings.verbalizePunctuationStyle = old_punct
        caps = [c for c in client.calls if c[0] == "set_cap_let_recogn"]
        puncts = [c for c in client.calls if c[0] == "set_punctuation"]
        self.assertEqual(caps[-1][1][0], "icon")
        self.assertEqual(puncts[-1][1][0], speechd.PunctuationMode.SOME)

    def test_legacy_hotkey_updates_settings_voice_and_speaks(self) -> None:
        servers = factory.SpeechServer.getSpeechServers()
        espeakng = next(s for s in servers if s._id == "espeakng")
        client = _FakeSSIPClient.instances[0]
        voices = orca_settings.voices
        default_voice = voices.get(orca_settings.DEFAULT_VOICE)
        saved = dict(default_voice) if isinstance(default_voice, dict) else None
        try:
            if isinstance(default_voice, dict):
                default_voice[factory.ACSS.RATE] = 50
            espeakng.increaseSpeechRate()
            self.assertEqual(default_voice[factory.ACSS.RATE], 55)
        finally:
            if saved is not None:
                default_voice.clear()
                default_voice.update(saved)
        speaks = [c for c in client.calls if c[0] == "speak"]
        self.assertTrue(speaks)


class _LegacyCtx:
    """SayAllContext shape from Orca 48.1 (camelCase attributes)."""

    def __init__(self) -> None:
        self.utterance = "Hello world"
        self.startOffset = 0
        self.endOffset = 11
        self.currentOffset = -1
        self.currentEndOffset = None

    def copy(self):
        new = _LegacyCtx()
        new.utterance = self.utterance
        new.startOffset = self.startOffset
        new.endOffset = self.endOffset
        new.currentOffset = self.currentOffset
        new.currentEndOffset = self.currentEndOffset
        return new


class TestOrca48SayAll(_FactoryTestBase):
    def test_legacy_context_offsets_are_updated(self) -> None:
        from gi.repository import GLib

        servers = factory.SpeechServer.getSpeechServers()
        espeakng = next(s for s in servers if s._id == "espeakng")
        client = _FakeSSIPClient.instances[0]
        captured: dict = {}

        def fake_speak(text, callback=None, event_types=None):
            captured["cb"] = callback

        client.speak = fake_speak
        ctx = _LegacyCtx()
        espeakng.say_all(iter([(ctx, {})]), lambda c, t: None)
        mctx = GLib.MainContext.default()
        for _ in range(10):
            if not mctx.iteration(False):
                break
        on_event = captured["cb"]
        on_event(speechd.CallbackType.INDEX_MARK, index_mark="0:5")
        self.assertEqual(ctx.currentOffset, 0)
        self.assertEqual(ctx.currentEndOffset, 5)
        on_event(speechd.CallbackType.END)
        self.assertEqual(ctx.currentOffset, 11)
        self.assertIsNone(ctx.currentEndOffset)


class TestFallbackOrca48Reload(unittest.TestCase):
    def test_do_reload_speech_uses_48_manager_and_updates_settings(self) -> None:
        old_factory = orca_settings.speechServerFactory
        old_info = orca_settings.speechServerInfo
        mgr = mock.MagicMock()
        try:
            with mock.patch.object(
                speech_and_verbosity_manager, "get_manager", return_value=mgr
            ):
                fallback._do_reload_speech(None)
            self.assertEqual(
                orca_settings.speechServerFactory, "speechdispatcherfactory"
            )
            self.assertIsNone(orca_settings.speechServerInfo)
            mgr.refresh_speech.assert_called_once()
        finally:
            orca_settings.speechServerFactory = old_factory
            orca_settings.speechServerInfo = old_info

    def test_default_settings_path_respects_xdg_data_home(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            orca_dir = Path(tmp) / "orca"
            orca_dir.mkdir()
            settings_path = orca_dir / "user-settings.conf"
            settings_path.write_text(
                json.dumps({"general": {"speechServerFactory": "voicego_orca"}}),
                encoding="utf-8",
            )
            with mock.patch.dict(os.environ, {"XDG_DATA_HOME": tmp}):
                ok = fallback.fallback_to_speech_dispatcher(
                    "xdg-test",
                    reload_speech=lambda: None,
                    dconf_writer=lambda: True,
                )
            self.assertTrue(ok)
            data = json.loads(settings_path.read_text(encoding="utf-8"))
            self.assertEqual(
                data["general"]["speechServerFactory"], "speechdispatcherfactory"
            )


class TestCliOrca48Registration(unittest.TestCase):
    def test_block_registers_orca48_module_and_factory_list(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            path = Path(tmp) / "orca" / "orca-customizations.py"
            with mock.patch.object(cli, "ORCA_CUSTOMIZATIONS", path):
                cli.enable()
            content = path.read_text(encoding="utf-8")
            self.assertIn('sys.modules["orca.voicego_orca"]', content)
            self.assertIn("speechFactoryModules", content)
            self.assertIn("speechServerFactory", content)
            self.assertIn(str(cli._package_root()), content)


if __name__ == "__main__":
    unittest.main()
