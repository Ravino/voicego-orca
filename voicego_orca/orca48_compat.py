# SPDX-License-Identifier: AGPL-3.0-or-later
"""Runtime compatibility shims for Orca 48.x's Preferences dialog.

Orca 48.1 has a bug in ``OrcaSetupGUI._setSpeechFamiliesChoice``
(``orca_gui_prefs.py``): the function reuses the loop variable ``i`` while
searching the voice-family combo box and then saves that family index as
the remembered **language** index::

    self.selectedLanguageChoices[self.speechServersChoice] = i

When the user selects a voice whose family index is >= the number of
languages advertised by that speech server (for example, voice
``nikolai16ct`` is the third ``ru`` voice of a server that only publishes
one language), a second ``_setupVoices`` call (Apply / window close) does::

    self.speechLanguagesChoice = self.speechLanguagesChoices[selectedIndex]

and raises ``IndexError: list index out of range``, taking Orca down.

We cannot change the system-installed module, so the factory installs a
narrow, idempotent patch on ``OrcaSetupGUI`` the first time Orca asks the
factory for its speech servers (which happens inside Preferences before
the buggy method runs). The patch:

  * records the real language index in ``_setSpeechFamiliesChoice``;
  * guards ``_setupVoices`` against a stale remembered index by dropping
    the entry for the current server and retrying once.

It is only installed for Orca's legacy (48.x) preferences implementation
and only when the expected methods are present.
"""

from __future__ import annotations

import functools
import sys
from typing import Any

from orca import debug, speechserver


def _log(level: int, message: str, include_stack: bool = False) -> None:
    try:
        debug.print_message(level, message, include_stack)
    except Exception:
        pass


def _fixed_set_speech_families_choice(self: Any, familyName: str) -> None:
    """Corrected Orca 48.1 ``_setSpeechFamiliesChoice``.

    Behaves like the stock method, but remembers the selected *language*
    index instead of the shadowed family index.
    """
    if len(self.speechFamilies) == 0:
        return

    vf = speechserver.VoiceFamily
    language_set = False
    family_set = False
    language_index = 0

    for family in self.speechFamilies:
        if family[vf.NAME] != familyName:
            continue
        lang = family[vf.LANG]
        dialect = family[vf.DIALECT]
        language = f"{lang}-{dialect}" if dialect else lang

        for idx, language_choice in enumerate(self.speechLanguagesChoices):
            if language_choice != language:
                continue
            self.get_widget("speechLanguages").set_active(idx)
            self.speechLanguagesChoice = self.speechLanguagesChoices[idx]
            language_set = True
            language_index = idx
            self._setupFamilies()
            for fi, family_choice in enumerate(self.speechFamiliesChoices):
                if family_choice[vf.NAME] != familyName:
                    continue
                self.get_widget("speechFamilies").set_active(fi)
                self.speechFamiliesChoice = self.speechFamiliesChoices[fi]
                family_set = True
                self.selectedFamilyChoices[
                    self.speechServersChoice, self.speechLanguagesChoice
                ] = fi
                break
            break
        break

    if not language_set:
        try:
            debug.print_tokens(
                debug.LEVEL_INFO,
                ["PREFERENCES DIALOG: Could not find speech language match for", familyName],
                True,
            )
        except Exception:
            pass
        self.get_widget("speechLanguages").set_active(0)
        self.speechLanguagesChoice = self.speechLanguagesChoices[0]
    else:
        # The actual fix: language index, never the family index.
        self.selectedLanguageChoices[self.speechServersChoice] = language_index

    if not family_set:
        try:
            debug.print_tokens(
                debug.LEVEL_INFO,
                ["PREFERENCES DIALOG: Could not find speech family match for", familyName],
                True,
            )
        except Exception:
            pass
        self.get_widget("speechFamilies").set_active(0)
        if self.speechFamiliesChoices:
            self.speechFamiliesChoice = self.speechFamiliesChoices[0]
            self.selectedFamilyChoices[
                self.speechServersChoice, self.speechLanguagesChoice
            ] = 0
        else:
            self.speechFamiliesChoice = None


def _wrap_setup_voices(original: Any) -> Any:
    """Guard ``_setupVoices`` against a stale remembered language index."""

    @functools.wraps(original)
    def setup_voices(self: Any) -> Any:
        try:
            return original(self)
        except IndexError:
            # A stale index can exist in memory (or be written by an
            # unpatched helper); forget it for this server and retry once.
            try:
                self.selectedLanguageChoices.pop(self.speechServersChoice, None)
            except Exception:
                pass
            _log(
                debug.LEVEL_WARNING,
                "VOICEGO: cleared stale Orca 48 speech-language selection and retrying",
                True,
            )
            return original(self)

    return setup_voices


def patch_orca48_prefs() -> bool:
    """Install the Orca 48.1 Preferences compatibility patch, if applicable.

    Safe to call repeatedly and from any factory entry point. Returns True
    if the patch is installed (already or now), False if this is not an
    Orca 48.x preferences module.
    """
    try:
        if not hasattr(speechserver.SpeechServer, "getFactoryName"):
            return False
    except Exception:
        return False

    module = sys.modules.get("orca.orca_gui_prefs")
    if module is None:
        return False
    cls = getattr(module, "OrcaSetupGUI", None)
    if cls is None:
        return False
    if getattr(cls, "_voicego_orca_prefs_patched", False):
        return True
    required = (
        "_setupVoices",
        "_setSpeechFamiliesChoice",
        "_setupFamilies",
        "_setVoiceSettingsForVoiceType",
    )
    if not all(hasattr(cls, name) for name in required):
        return False

    try:
        cls._setupVoices = _wrap_setup_voices(cls._setupVoices)
        cls._setSpeechFamiliesChoice = _fixed_set_speech_families_choice
        cls._voicego_orca_prefs_patched = True
    except Exception as exc:  # pragma: no cover - defensive
        _log(
            debug.LEVEL_WARNING,
            f"VOICEGO: could not install Orca 48 prefs compatibility patch: {exc}",
            True,
        )
        return False
    _log(
        debug.LEVEL_INFO,
        "VOICEGO: installed Orca 48.1 Preferences language-index compatibility patch",
        True,
    )
    return True
