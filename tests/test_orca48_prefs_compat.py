# SPDX-License-Identifier: AGPL-3.0-or-later
"""Orca 48.1 Preferences compatibility shim tests.

Orca 48.1 saves a voice family's index as the remembered *language*
index in `OrcaSetupGUI._setSpeechFamiliesChoice`, which makes a later
`_setupVoices` raise IndexError for multi-voice engines such as nikolai
(voice family index 2, language list length 1). These tests exercise the
narrow runtime patch in `voicego_orca.orca48_compat`.
"""

from __future__ import annotations

import sys
import types
import unittest
from unittest import mock

from orca import speechserver

from voicego_orca import factory, orca48_compat


class _FakeWidget:
    def __init__(self) -> None:
        self.active = None

    def set_active(self, index: int) -> None:
        self.active = index


class _FakePrefsGUI:
    """Minimal stand-in for Orca 48.1's OrcaSetupGUI speech methods."""

    def __init__(self, families, languages, initial_language=None):
        self.speechFamilies = families
        self.speechLanguagesChoices = list(languages)
        self.speechLanguagesChoice = initial_language or (languages[0] if languages else None)
        self.speechFamiliesChoices = list(families)
        self.speechFamiliesChoice = None
        self.speechServersChoice = object()
        self.selectedLanguageChoices = {}
        self.selectedFamilyChoices = {}
        self.widgets = {
            "speechLanguages": _FakeWidget(),
            "speechFamilies": _FakeWidget(),
        }
        self.setup_voices_calls = 0
        self.raised_on_attempts = 0

    def get_widget(self, name):
        return self.widgets[name]

    def _setupFamilies(self):
        current = self.speechLanguagesChoice
        self.speechFamiliesChoices = [
            f for f in self.speechFamilies
            if (f["lang"] + ("-" + f["dialect"] if f["dialect"] else "")) == current
        ]
        self.speechFamiliesChoice = (
            self.speechFamiliesChoices[0] if self.speechFamiliesChoices else None
        )

    def _setupVoices(self):
        # Mirrors the failing line (803) in Orca 48.1's _setupVoices.
        selected = self.selectedLanguageChoices.get(self.speechServersChoice, 0)
        self.raised_on_attempts += 1
        self.speechLanguagesChoice = self.speechLanguagesChoices[selected]
        self.setup_voices_calls += 1

    def _setSpeechFamiliesChoice(self, familyName):
        raise AssertionError("original method should have been replaced")

    def _setVoiceSettingsForVoiceType(self, voiceType):
        pass


def _family(name, lang, dialect=""):
    vf = speechserver.VoiceFamily
    return {
        vf.NAME: name,
        vf.LANG: lang,
        vf.DIALECT: dialect,
        vf.VARIANT: None,
    }


class TestOrca48PrefsCompatPatch(unittest.TestCase):
    def _install_fake_module(self):
        # Fresh subclass per test so the runtime patch never leaks between
        # tests via the class attributes.
        fake_cls = type("FakePrefsGUI", (_FakePrefsGUI,), {})
        module = types.SimpleNamespace(OrcaSetupGUI=fake_cls)
        patcher = mock.patch.dict(sys.modules, {"orca.orca_gui_prefs": module})
        patcher.start()
        self.addCleanup(patcher.stop)
        return module, fake_cls

    def test_patch_replaces_method_and_is_idempotent(self) -> None:
        module, cls = self._install_fake_module()
        self.assertTrue(orca48_compat.patch_orca48_prefs())
        patched = cls._setSpeechFamiliesChoice
        wrapped_voices = cls._setupVoices
        self.assertTrue(orca48_compat.patch_orca48_prefs())
        self.assertIs(cls._setSpeechFamiliesChoice, patched)
        self.assertIs(cls._setupVoices, wrapped_voices)
        self.assertTrue(cls._voicego_orca_prefs_patched)

    def test_fixed_family_selection_records_language_not_family_index(self) -> None:
        _module, cls = self._install_fake_module()
        orca48_compat.patch_orca48_prefs()
        families = [
            _family("default", "en", "US"),
            _family("nikolai11", "ru"),
            _family("nikolai16", "ru"),
            _family("nikolai16ct", "ru"),
        ]
        gui = cls(families, ["en-US", "ru"], initial_language="en-US")
        # This is what Orca 48.1 does when restoring the saved nikolai16ct
        # voice during Preferences initialization.
        gui._setSpeechFamiliesChoice("nikolai16ct")
        self.assertEqual(gui.speechLanguagesChoice, "ru")
        self.assertEqual(gui.speechFamiliesChoice["name"], "nikolai16ct")
        # Family index is 3, while the language list has length 2.
        self.assertEqual(
            gui.selectedLanguageChoices[gui.speechServersChoice],
            gui.speechLanguagesChoices.index("ru"),
        )
        self.assertEqual(
            gui.selectedFamilyChoices[gui.speechServersChoice, "ru"], 2
        )

    def test_stale_language_index_is_cleared_and_retried_once(self) -> None:
        _module, cls = self._install_fake_module()
        orca48_compat.patch_orca48_prefs()
        families = [_family("default", "en", "US"), _family("nikolai16ct", "ru")]
        gui = cls(families, ["en-US", "ru"], initial_language="ru")
        # Simulate a stale remembered language index (2 >= len(languages)).
        gui.selectedLanguageChoices[gui.speechServersChoice] = 2
        gui._setupVoices()
        self.assertEqual(gui.setup_voices_calls, 1)
        self.assertNotIn(gui.speechServersChoice, gui.selectedLanguageChoices)
        self.assertEqual(gui.speechLanguagesChoice, "en-US")

    def test_not_installed_when_module_absent(self) -> None:
        old = sys.modules.pop("orca.orca_gui_prefs", None)
        try:
            self.assertFalse(orca48_compat.patch_orca48_prefs())
        finally:
            if old is not None:
                sys.modules["orca.orca_gui_prefs"] = old


class TestFactoryInstallsPrefsPatch(unittest.TestCase):
    def test_get_speech_servers_installs_compat_patch(self) -> None:
        old_conn = factory._SharedConnection._instance
        factory._SharedConnection._instance = None
        factory.SpeechServer._active_servers.clear()
        try:
            with mock.patch.object(
                orca48_compat, "patch_orca48_prefs"
            ) as patch_fn, mock.patch.object(
                factory, "is_voicego_reachable", return_value=False
            ):
                factory.SpeechServer.get_speech_servers()
            patch_fn.assert_called_once_with()
        finally:
            factory._SharedConnection._instance = old_conn
            factory.SpeechServer._active_servers.clear()


if __name__ == "__main__":
    unittest.main()
