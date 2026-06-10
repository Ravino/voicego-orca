# SPDX-License-Identifier: AGPL-3.0-or-later
"""Catalog unit tests — pure parsers against text fixtures + live drivers
against a recording fake SSIPClient.

Runs under stdlib unittest (`python3 -m unittest tests.test_catalog`) so
the gate doesn't depend on an extra apt/pip install. The shape and
coverage are identical to a pytest-style version; pyproject.toml keeps
pytest as an optional dependency for developers who prefer it.
"""

from __future__ import annotations

import unittest

from voicego_orca.catalog import (
    CatalogError,
    Engine,
    Language,
    Voice,
    fetch_default_engine,
    fetch_engines,
    fetch_languages,
    fetch_voices,
    parse_engines,
    parse_languages,
    parse_voices,
)


# --------------------------------------------------------------------
# Pure parsers
# --------------------------------------------------------------------

class TestParseEngines(unittest.TestCase):
    def test_typical_v2_lineup(self) -> None:
        lines = [
            "espeakng enabled default",
            "rhvoice enabled",
            "piper enabled",
            "espeak enabled",
        ]
        self.assertEqual(
            parse_engines(lines),
            [
                Engine(name="espeakng", default=True),
                Engine(name="rhvoice", default=False),
                Engine(name="piper", default=False),
                Engine(name="espeak", default=False),
            ],
        )

    def test_empty_data_is_empty_list(self) -> None:
        self.assertEqual(parse_engines([]), [])

    def test_skips_blank_and_whitespace_lines(self) -> None:
        self.assertEqual(
            parse_engines(["espeakng enabled default", "", "   "]),
            [Engine(name="espeakng", default=True)],
        )

    def test_default_must_be_token_not_substring(self) -> None:
        # An engine named 'default-engine' should NOT be flagged
        # default just because 'default' appears in its name. The flag
        # is true only when the literal token follows.
        self.assertEqual(
            parse_engines(["default-engine enabled"]),
            [Engine(name="default-engine", default=False)],
        )


class TestParseLanguages(unittest.TestCase):
    def test_typical_multi_word_names(self) -> None:
        lines = [
            "en-US English (America)",
            "ru Russian",
            "de-DE German",
        ]
        self.assertEqual(
            parse_languages(lines),
            [
                Language(code="en-US", name="English (America)"),
                Language(code="ru", name="Russian"),
                Language(code="de-DE", name="German"),
            ],
        )

    def test_lazy_engine_returns_empty_not_error(self) -> None:
        # voicego §7.7: a lazy engine before first spawn returns 283 OK
        # with empty data. parse_languages([]) is the right shape.
        self.assertEqual(parse_languages([]), [])


class TestParseVoices(unittest.TestCase):
    def test_v2_lazy_load_format(self) -> None:
        lines = [
            "Alan male lazy",
            "Irina female lazy",
            "en_US-amy-low unknown lazy",
        ]
        self.assertEqual(
            parse_voices(lines),
            [
                Voice(name="Alan", gender="male", load_state="lazy"),
                Voice(name="Irina", gender="female", load_state="lazy"),
                Voice(name="en_US-amy-low", gender="unknown", load_state="lazy"),
            ],
        )

    def test_forward_compat_with_quality(self) -> None:
        # A future voicego may emit 'quality=N' as the 4th column; we
        # accept the line and ignore the trailing token.
        self.assertEqual(
            parse_voices(["Alan male lazy quality=5"]),
            [Voice(name="Alan", gender="male", load_state="lazy")],
        )

    def test_short_lines_default_columns(self) -> None:
        # An over-trimmed line still parses with sane defaults instead
        # of crashing the catalog refresh.
        self.assertEqual(
            parse_voices(["soloname"]),
            [Voice(name="soloname", gender="unknown", load_state="lazy")],
        )
        self.assertEqual(
            parse_voices(["Alan male"]),
            [Voice(name="Alan", gender="male", load_state="lazy")],
        )

    def test_multi_word_voice_name(self) -> None:
        # Real espeak-ng catalog: 'English (America)' is one voice with a
        # space in its display name. Parse from the right so gender +
        # load_state are the last two tokens and the name joins the rest.
        self.assertEqual(
            parse_voices(["English (America) male lazy"]),
            [Voice(name="English (America)", gender="male", load_state="lazy")],
        )
        # ...with trailing quality= stripped first.
        self.assertEqual(
            parse_voices(["English (America) male lazy quality=5"]),
            [Voice(name="English (America)", gender="male", load_state="lazy")],
        )

    def test_empty_is_empty(self) -> None:
        self.assertEqual(parse_voices([]), [])


class TestFetchDefaultEngine(unittest.TestCase):
    def test_returns_flagged_name(self) -> None:
        engines = [
            Engine(name="espeakng", default=True),
            Engine(name="rhvoice", default=False),
        ]
        self.assertEqual(fetch_default_engine(engines), "espeakng")

    def test_returns_none_when_none_flagged(self) -> None:
        self.assertIsNone(fetch_default_engine([Engine(name="rhvoice", default=False)]))


# --------------------------------------------------------------------
# Live drivers — recording fake SSIPClient
# --------------------------------------------------------------------

class _FakeSSIPConnection:
    """Records every `send_command` call; returns from a pre-loaded map.

    A missing entry raises a stand-in for `speechd.SSIPCommandError`. We
    use a generic Exception so the test file doesn't depend on speechd
    being installed in the test environment — the catalog wraps any
    Exception into `CatalogError`.
    """

    def __init__(self, responses):
        # responses: dict[tuple, tuple[int, str, tuple[str, ...]]]
        self._responses = responses
        self.calls = []

    def send_command(self, command, *args):
        self.calls.append((command, args))
        key = (command,) + args
        if key not in self._responses:
            raise RuntimeError(f"410 INVALID PARAM: no response for {key}")
        return self._responses[key]


class _FakeSSIPClient:
    """The speechd.SSIPClient surface the catalog uses (._conn only)."""

    def __init__(self, conn):
        self._conn = conn


class TestFetchEngines(unittest.TestCase):
    def test_drives_xengines_and_parses(self) -> None:
        conn = _FakeSSIPConnection({
            ("X-ENGINES",): (
                282,
                "OK ENGINE LIST SENT",
                ("espeakng enabled default", "rhvoice enabled"),
            ),
        })
        client = _FakeSSIPClient(conn)
        self.assertEqual(
            fetch_engines(client),
            [
                Engine(name="espeakng", default=True),
                Engine(name="rhvoice", default=False),
            ],
        )
        self.assertEqual(conn.calls, [("X-ENGINES", ())])

    def test_410_invalid_param_wraps_as_catalog_error(self) -> None:
        conn = _FakeSSIPConnection({})
        client = _FakeSSIPClient(conn)
        with self.assertRaises(CatalogError) as cm:
            fetch_engines(client)
        self.assertIn("X-ENGINES", str(cm.exception))


class TestFetchLanguages(unittest.TestCase):
    def test_drives_xlanguages_with_engine_arg(self) -> None:
        conn = _FakeSSIPConnection({
            ("X-LANGUAGES", "espeakng"): (
                283,
                "OK LANGUAGE LIST SENT",
                ("en-US English (America)", "ru Russian"),
            ),
        })
        client = _FakeSSIPClient(conn)
        self.assertEqual(
            fetch_languages(client, "espeakng"),
            [
                Language(code="en-US", name="English (America)"),
                Language(code="ru", name="Russian"),
            ],
        )
        self.assertEqual(conn.calls, [("X-LANGUAGES", ("espeakng",))])

    def test_lazy_engine_returns_empty_list(self) -> None:
        conn = _FakeSSIPConnection({
            ("X-LANGUAGES", "piper"): (283, "OK", ()),
        })
        client = _FakeSSIPClient(conn)
        self.assertEqual(fetch_languages(client, "piper"), [])


class TestFetchVoices(unittest.TestCase):
    def test_drives_xvoices_with_both_args(self) -> None:
        conn = _FakeSSIPConnection({
            ("X-VOICES", "rhvoice", "en"): (
                284,
                "OK VOICE LIST SENT",
                ("Alan male lazy", "BDL male lazy"),
            ),
        })
        client = _FakeSSIPClient(conn)
        self.assertEqual(
            fetch_voices(client, "rhvoice", "en"),
            [
                Voice(name="Alan", gender="male", load_state="lazy"),
                Voice(name="BDL", gender="male", load_state="lazy"),
            ],
        )
        self.assertEqual(conn.calls, [("X-VOICES", ("rhvoice", "en"))])

    def test_unknown_engine_or_language_wraps_error_with_args(self) -> None:
        conn = _FakeSSIPConnection({})
        client = _FakeSSIPClient(conn)
        with self.assertRaises(CatalogError) as cm:
            fetch_voices(client, "piper", "xx-ZZ")
        msg = str(cm.exception)
        self.assertIn("X-VOICES", msg)
        self.assertIn("piper", msg)
        self.assertIn("xx-ZZ", msg)

    def test_empty_data_returns_empty_list(self) -> None:
        conn = _FakeSSIPConnection({
            ("X-VOICES", "piper", "en-US"): (284, "OK", ()),
        })
        client = _FakeSSIPClient(conn)
        self.assertEqual(fetch_voices(client, "piper", "en-US"), [])


if __name__ == "__main__":
    unittest.main()
