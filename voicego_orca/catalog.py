# SPDX-License-Identifier: AGPL-3.0-or-later
"""X-verb hierarchical catalog wrapper.

voicego exposes three SSIP verbs (see voicego/SSIP_VERBS.md and
voicego/internal/server/session.go) for hierarchical engine →
language → voice listing:

    X-ENGINES                     → 282-<name> enabled[ default] / 282 OK
    X-LANGUAGES <engine>          → 283-<wire-code> <human-name>  / 283 OK
    X-VOICES <engine> <language>  → 284-<name> <gender> <load>[ quality=N]
                                                                 / 284 OK

This module exposes two layers:

  - Pure parsers (`parse_engines`, `parse_languages`, `parse_voices`) on the
    raw response data tuples. They are total functions on
    `Iterable[str]` and are trivially testable against text fixtures.
  - Live drivers (`fetch_engines`, `fetch_languages`, `fetch_voices`) that
    take a `speechd.SSIPClient` and drive the raw `send_command` through
    its inner `_conn`. They wrap `speechd.SSIPCommandError` (typically
    410 INVALID PARAM on a bad engine/language argument) and any
    transport error in `CatalogError`.

Empty result (e.g. 283 OK with no `283-` continuation lines) is not an
error per voicego §7.7 — a lazy engine before first spawn returns []
for languages; an engine without voices for a language returns [] for
voices.
"""

from __future__ import annotations

from dataclasses import dataclass
from typing import Any, Iterable


class CatalogError(Exception):
    """Raised when the server replies non-2xx to an X-verb, or when the
    underlying transport fails. The constructor message names the verb
    that failed so the caller can log / fall back informatively."""


@dataclass(frozen=True, slots=True)
class Engine:
    """One row of the X-ENGINES reply."""
    name: str
    default: bool  # True iff the line carried a trailing 'default' token


@dataclass(frozen=True, slots=True)
class Language:
    """One row of the X-LANGUAGES <engine> reply."""
    code: str  # wire code, e.g. 'en-US' / 'ru'
    name: str  # human-readable name (may contain spaces — "English (America)")


@dataclass(frozen=True, slots=True)
class Voice:
    """One row of the X-VOICES <engine> <language> reply.

    Per voicego v2 the load state is always 'lazy' and the quality token
    is omitted (the host carries no per-engine load metadata, §1.7); we
    parse the columns we see and stay forward-compatible — a future
    voicego that fills `quality` simply gives us a richer Voice with the
    parser unchanged.
    """
    name: str
    gender: str  # 'male' | 'female' | 'unknown'
    load_state: str = "lazy"


# --------------------------------------------------------------------
# Pure parsers — operate on the response data tuple speechd returns.
# --------------------------------------------------------------------

def parse_engines(lines: Iterable[str]) -> list[Engine]:
    """Parse the data tuple from X-ENGINES.

    Each line is '<name> enabled[ default]'. Only enabled engines are
    listed (an EXCLUDED engine never appears). The 'default' token is
    appended on the line that names voicego's [defaults].engine.
    """
    out: list[Engine] = []
    for line in lines:
        toks = line.split()
        if not toks:
            continue
        out.append(Engine(name=toks[0], default="default" in toks[1:]))
    return out


def parse_languages(lines: Iterable[str]) -> list[Language]:
    """Parse the data tuple from X-LANGUAGES <engine>.

    Each line is '<wire-code> <human-name>'. The wire code is the first
    whitespace-separated token; the name is everything after the first
    space (it may contain spaces, e.g. 'English (America)').
    """
    out: list[Language] = []
    for line in lines:
        code, sep, name = line.partition(" ")
        if not code:
            continue
        out.append(Language(code=code, name=name))
    return out


def parse_voices(lines: Iterable[str]) -> list[Voice]:
    """Parse the data tuple from X-VOICES <engine> <language>.

    Format per session.go::cmdXVoices:

        <name> <gender> <load_state>[ quality=N]

    `name` CAN contain spaces (real espeak-ng voice display names like
    `"English (America)"`); we therefore parse from the right. `gender`
    is one of male/female/unknown; `load_state` is 'lazy' in v2; an
    optional trailing `quality=N` (forward-compat) is stripped.
    """
    out: list[Voice] = []
    for line in lines:
        toks = line.split()
        if not toks:
            continue
        # Optional trailing quality=N (v2 doesn't emit it; future may).
        if toks[-1].startswith("quality="):
            toks = toks[:-1]
        if len(toks) >= 3:
            name = " ".join(toks[:-2])
            gender = toks[-2]
            load_state = toks[-1]
        elif len(toks) == 2:
            name, gender, load_state = toks[0], toks[1], "lazy"
        else:
            name, gender, load_state = toks[0], "unknown", "lazy"
        out.append(Voice(name=name, gender=gender, load_state=load_state))
    return out


# --------------------------------------------------------------------
# Live drivers — drive an open speechd.SSIPClient's inner _conn.
# --------------------------------------------------------------------

def _conn_of(client: Any) -> Any:
    """Return the inner SSIPConnection from a speechd.SSIPClient.

    speechd's high-level `SSIPClient` doesn't have a public method for
    voicego's X-verbs, but it owns a `_conn` attribute exposing
    `send_command(verb, *args)` which is what we need. The leading
    underscore is intentional in the library; we accept the boundary
    crossing rather than reimplement an SSIP framer.
    """
    return client._conn


def fetch_engines(client: Any) -> list[Engine]:
    """Drive `X-ENGINES` against `client` and return the parsed list.

    Empty list is permitted (a voicego with zero enabled engines is rare
    but not an error — the daemon refuses to start in that case, so it
    means we connected to a voicego that exposes no engines for some
    other reason).
    """
    try:
        _code, _msg, data = _conn_of(client).send_command("X-ENGINES")
    except Exception as e:  # noqa: BLE001 — wrap-and-rethrow on purpose
        raise CatalogError(f"X-ENGINES failed: {e}") from e
    return parse_engines(data)


def fetch_languages(client: Any, engine: str) -> list[Language]:
    """Drive `X-LANGUAGES <engine>`.

    A lazy engine before first spawn returns 283 OK with empty data
    per voicego §7.7 — we surface that as [] (no error).
    """
    try:
        _code, _msg, data = _conn_of(client).send_command("X-LANGUAGES", engine)
    except Exception as e:  # noqa: BLE001
        raise CatalogError(f"X-LANGUAGES {engine!r} failed: {e}") from e
    return parse_languages(data)


def fetch_voices(client: Any, engine: str, language: str) -> list[Voice]:
    """Drive `X-VOICES <engine> <language>`."""
    try:
        _code, _msg, data = _conn_of(client).send_command(
            "X-VOICES", engine, language
        )
    except Exception as e:  # noqa: BLE001
        raise CatalogError(
            f"X-VOICES {engine!r} {language!r} failed: {e}"
        ) from e
    return parse_voices(data)


def fetch_default_engine(engines: Iterable[Engine]) -> str | None:
    """Find the engine flagged as 'default' in an X-ENGINES list.

    Returns `None` if none of the engines is flagged (voicego always
    flags one, but a defensive caller may want to handle the absence).
    """
    for e in engines:
        if e.default:
            return e.name
    return None
