# SPDX-License-Identifier: AGPL-3.0-or-later
"""Orca SpeechServer factory for voicego.

Architecture (transplanted from the prior attempt at
`voicego/contrib/orca/voicegofactory.py`, snapshot in
`~/orca-voicego-attempt-archive/`):

  - **One `_SharedConnection` singleton** (single SSIPClient → voicego
    socket). All `SpeechServer` instances share it; picking a different
    one in Orca's Synthesis dropdown calls `set_output_module` on the
    shared client — no second connection.
  - **One `SpeechServer` per voicego engine** (X-ENGINES) plus a
    `default` pseudo-server (leaves voicego on its configured default).
  - **say_all** bridges `speechd` callbacks (BEGIN/CANCEL/END/INDEX_MARK)
    into Orca progress events via `GLib.idle_add`.
  - **SSML markup** via Orca's `SSML.markup_text` + `SSMLCapabilities.MARK`.

Differences from the prior attempt:

  - **Reachability probe at factory init** (`fallback.is_voicego_reachable`).
    Gate-2 stub returns True so normal operation continues; Gate 3 wires
    the real probe + the speech-dispatcher fallback. Owner-critical.
  - **X-verb-driven catalog** via `voicego_orca.catalog`. The Synthesis
    dropdown is populated from `X-ENGINES`; voice families per server
    come from `X-LANGUAGES` + `X-VOICES`. The prior attempt used the
    standard SSIP `list_synthesis_voices`, which returns a flat list
    without the engine grouping voicego exposes natively.
"""

from __future__ import annotations

import functools
import gc
import inspect
import os
import sys
import time
import traceback
from typing import TYPE_CHECKING, Any, ClassVar

from gi.repository import GLib

from orca import debug, guilabels, speechserver
from orca.acss import ACSS
from orca.ssml import SSML, SSMLCapabilities

try:
    from orca import messages as orca_messages
except Exception:  # pragma: no cover — always present in Orca 48+
    orca_messages = None

try:
    from orca import settings as orca_settings
except Exception:  # pragma: no cover — always present in Orca 48+
    orca_settings = None

# Orca 48.x exposes the legacy camelCase factory API and settings constants;
# Orca >= 50 uses snake_case methods and PunctuationStyle/CapitalizationStyle
# enums.  Import the enums when present, otherwise fall back to the Orca 48
# settings constants (mapped by the punct helper below).
try:
    from orca.speechserver import CapitalizationStyle, PunctuationStyle
except ImportError:  # Orca 48.x
    CapitalizationStyle = None  # type: ignore[assignment]
    PunctuationStyle = None  # type: ignore[assignment]

ORCA_LEGACY_48 = hasattr(speechserver.SpeechServer, "getFactoryName")

from voicego_orca import catalog, orca48_compat
from voicego_orca.diag import diag_warn  # L2 visibility channel
from voicego_orca.fallback import (
    fallback_to_speech_dispatcher,
    is_voicego_reachable,
    reconnect_with_backoff,
)

# P1 footgun-disarm (2026-06-09): the legacy "any exception → permanent
# rewrite of user-settings.conf" path turned a transient Python error
# (TypeError, AttributeError, …) into a destructive, on-disk flip away
# from voicego that survived a full Orca restart. Forensics on the
# owner's box found 50 silent rewrites Jun 5–9 in `.bak` files alone,
# none of which were caused by voicego being down. The fix here is to
# split "transient session degrade" (no disk) from "voicego truly gone"
# (writes disk) and to gate every persistent-fallback call on a live
# reachability probe.
#
# Public contract (factory module):
#   _SharedConnection._session_degraded  — process-local flag, never
#       persisted. Set by `_session_fallback`. Cleared by `reset()` and
#       absent from a fresh process (next `orca` start = clean slate).
#   _SharedConnection._session_fallback(reason)  — LOUD diag log, mark
#       session degraded, NO disk write. Owner recovers next session.
#   _SharedConnection._persistent_fallback_if_unreachable(reason)  —
#       probes voicego (bounded timeout); writes disk only if the probe
#       says voicego is unreachable. Owner-critical: this is the ONLY
#       path that may rewrite user-settings.conf.
#   _SharedConnection._trigger_silent_fallback(reason)  — back-compat
#       alias that defaults to the SESSION-only path. Pre-disarm code
#       paths that used this name now degrade in-process rather than
#       writing disk, matching the new safety contract.
#
# Opt-in override (advanced operators only — do not document for
# end-users): `VOICEGO_ORCA_PERSIST_ON_ANY_EXCEPTION=1` restores the
# pre-disarm behaviour so a single Python exception in `_safe` writes
# user-settings.conf to disk. DEFAULT IS OFF and must stay OFF; the
# only legitimate users are post-mortem reproductions of the original
# footgun against an isolated XDG_DATA_HOME.
_PERSIST_ON_ANY_EXCEPTION_ENV = "VOICEGO_ORCA_PERSIST_ON_ANY_EXCEPTION"


def _opt_in_persist_on_any_exception() -> bool:
    """Read the opt-in env var at call time (tests may toggle it)."""
    return os.environ.get(_PERSIST_ON_ANY_EXCEPTION_ENV, "").strip() in (
        "1", "true", "yes", "on",
    )


# P3 back-pressure handling (2026-06-09): voicegod returns
# `502 ERR QUEUE FULL` when a per-triple dispatcher queue saturates
# under fast lang/voice flipping (38 voice/lang tuples × no cancel ≈
# 41 active triples). speechd raises `SSIPCommandError(502, ...)` on
# any non-2xx reply; pre-P3 our catch-all routed that into
# `_session_fallback`, which then put the whole session into degraded
# mode — owner observed it as a flip to spd. The correct response is
# bounded retry (most pressure resolves within 50–200ms because the
# dispatcher drains), and on exhaustion drop ONLY this utterance
# without marking the session degraded.
_QUEUE_FULL_CODE = 502
_QUEUE_FULL_RETRY_ATTEMPTS = 3          # initial + 2 retries
_QUEUE_FULL_RETRY_BASE_SECONDS = 0.05   # 50 ms × 2^n: 50, 100, 200 ms ceiling

# Diag rate limit (per-process, per-_SharedConnection). The pre-P3
# observation was 251 diag lines for one fast-nav burst; the contract
# is: log the FIRST few events verbatim, then summarise once per
# window. Burst window matches the human-perceptible "session" of
# rapid keys. Numbers picked to keep the diag log greppable rather
# than to defend a SLO.
_QUEUE_FULL_DIAG_BURST_LOG = 3      # first N events log verbatim
_QUEUE_FULL_DIAG_WINDOW_SECONDS = 60.0
_QUEUE_FULL_DIAG_SUMMARY_THRESHOLD = 10  # over which we summarise per window

if TYPE_CHECKING:
    from collections.abc import Callable, Iterator

    from orca import input_event
    from orca.speechserver import VoiceFamily

try:
    import speechd
except Exception:  # pragma: no cover — speechd is the standard Orca dep
    _SPEECHD_AVAILABLE = False
else:
    _SPEECHD_AVAILABLE = True


_LOG = "VOICEGO"


def _normalize_voicego_address(value: str) -> str:
    """Accept either a raw socket path or a speechd-style address."""
    value = value.strip()
    scheme, sep, rest = value.partition(":")
    if sep and scheme in ("unix_socket", "unix", "inet_socket", "inet"):
        if scheme == "unix":
            scheme = "unix_socket"
        elif scheme == "inet":
            scheme = "inet_socket"
        return f"{scheme}:{rest}"
    return f"unix_socket:{value}"


def _voicego_address() -> str:
    """Return the speechd-style address voicego listens on.

    Precedence:
      1. `VOICEGO_SOCKET` — a raw socket path or full speechd address;
      2. `SPEECHD_ADDRESS` — the standard libspeechd override;
      3. `unix_socket:$XDG_RUNTIME_DIR/voicego.sock` — the flat socket used
         by the live voicegod service (the nested `voicego/voicego.sock`
         path is still reachable by setting VOICEGO_SOCKET explicitly).
    """
    env = os.environ.get("VOICEGO_SOCKET") or os.environ.get("SPEECHD_ADDRESS")
    if env:
        return _normalize_voicego_address(env)
    runtime = os.environ.get("XDG_RUNTIME_DIR", f"/run/user/{os.getuid()}")
    return f"unix_socket:{runtime}/voicego.sock"


def _ssml_markup(text: str) -> str:
    """Call whichever SSML markup helper this Orca release exposes."""
    markup = getattr(SSML, "markup_text", None) or getattr(SSML, "markupText", None)
    if markup is None:
        return text
    return markup(text, SSMLCapabilities.MARK)


def _punctuation_mode_map() -> dict[Any, Any]:
    """Map Orca punct styles (enum for >= 50, ints for 48.x) to speechd."""
    if not _SPEECHD_AVAILABLE:
        return {}
    modes = speechd.PunctuationMode
    most = getattr(modes, "MOST", modes.SOME)
    named = {
        "ALL": modes.ALL,
        "MOST": most,
        "SOME": modes.SOME,
        "NONE": modes.NONE,
    }
    out: dict[Any, Any] = {}
    if PunctuationStyle is not None:
        for name, mode in named.items():
            member = getattr(PunctuationStyle, name, None)
            if member is not None:
                out[member] = mode
    if orca_settings is not None:
        for attr, name in (
            ("PUNCTUATION_STYLE_ALL", "ALL"),
            ("PUNCTUATION_STYLE_MOST", "MOST"),
            ("PUNCTUATION_STYLE_SOME", "SOME"),
            ("PUNCTUATION_STYLE_NONE", "NONE"),
        ):
            value = getattr(orca_settings, attr, None)
            if value is not None:
                out[value] = named[name]
    for name, mode in named.items():
        out[name.lower()] = mode
    return out


def _legacy_capitalization_mode() -> str:
    """Orca 48 stores capitalizationStyle as 'none'/'spell'/'icon'."""
    style = getattr(orca_settings, "capitalizationStyle", "none") if orca_settings else "none"
    if style == "icon":
        return "icon"
    if style == "spell":
        return "spell"
    return "none"


def _ctx_get(ctx: Any, snake: str, camel: str, default: Any = None) -> Any:
    """Read SayAllContext attrs across Orca 48 (camelCase) and >= 50."""
    if hasattr(ctx, snake):
        return getattr(ctx, snake)
    return getattr(ctx, camel, default)


def _ctx_set(ctx: Any, value: Any, snake: str, camel: str) -> None:
    if hasattr(ctx, snake):
        setattr(ctx, snake, value)
    else:
        setattr(ctx, camel, value)


# --------------------------------------------------------------------
# Shared connection — singleton SSIPClient + state cache
# --------------------------------------------------------------------

class _SharedConnection:
    """One SSIPClient + cached engine/voice state shared by all wrappers."""

    _instance: _SharedConnection | None = None

    @classmethod
    def get(cls) -> _SharedConnection:
        if cls._instance is None:
            cls._instance = cls()
        return cls._instance

    @classmethod
    def shutdown(cls) -> None:
        if cls._instance is not None:
            cls._instance._close()
            cls._instance = None

    def __init__(self) -> None:
        self._client: Any = None
        self._active_module: str | None = None
        self._current_voice: str | None = None
        self._current_lang: str | None = None
        self._current_rate: int | None = None
        self._current_pitch: int | None = None
        self._current_volume: int | None = None
        # Engine catalog cached at connect; refreshed on reset(). Empty
        # tuple if voicego has no enabled engines OR the X-ENGINES call
        # failed — both cases are non-fatal here (callers handle empty).
        self._engines: tuple[catalog.Engine, ...] = ()
        # Once-per-session guard for the PERSISTENT fallback path. A
        # burst of unreachable-probe events must not thrash
        # user-settings.conf with repeated rewrites + .bak files; the
        # first one rewrites, the rest log + return. Cleared on reset()
        # — a real reconnect is a fresh session.
        self._fallback_triggered: bool = False
        # P1 footgun-disarm: in-process "voicego is acting up this
        # session" flag. Set by `_session_fallback` when an exception
        # in `_safe` would previously have rewritten disk. NEVER
        # persisted. Owner recovers on next `orca` start (the singleton
        # is rebuilt). Read by callers/tests to confirm the in-memory
        # degrade fired without any disk side effect.
        self._session_degraded: bool = False
        # P3 back-pressure rate-limit state (see _QUEUE_FULL_* module
        # constants). `_q_full_window_start` is monotonic seconds of the
        # current diag window; `_q_full_window_count` is how many 502s
        # landed in that window. Reset on `reset()` (a real reconnect
        # is a fresh session — owner-visible nav burst boundary).
        self._q_full_window_start: float = 0.0
        self._q_full_window_count: int = 0
        self._punct_map: dict[Any, Any] = {}
        self._cb_map: dict[Any, Any] = {}
        if _SPEECHD_AVAILABLE:
            self._punct_map = _punctuation_mode_map()
            self._cb_map = {
                speechd.CallbackType.BEGIN: speechserver.SayAllContext.PROGRESS,
                speechd.CallbackType.CANCEL: speechserver.SayAllContext.INTERRUPTED,
                speechd.CallbackType.END: speechserver.SayAllContext.COMPLETED,
                speechd.CallbackType.INDEX_MARK: speechserver.SayAllContext.PROGRESS,
            }
            self._connect()

    # ---- connection ----

    def _connect(self) -> None:
        if not _SPEECHD_AVAILABLE:
            self._client = None
            return
        address = _voicego_address()
        kwargs: dict[str, Any] = {"component": "shared"}
        try:
            params = inspect.signature(speechd.SSIPClient).parameters
        except (TypeError, ValueError):
            params = {}
        prev: str | None = None
        if "address" in params:
            kwargs["address"] = address
            if "autospawn" in params:
                # Never let upstream speech-dispatcher spawn on voicego's
                # socket path when voicego is down/restarting.
                kwargs["autospawn"] = False
        else:  # old python3-speechd: fall back to SPEECHD_ADDRESS
            prev = os.environ.get("SPEECHD_ADDRESS")
            os.environ["SPEECHD_ADDRESS"] = address
        try:
            self._client = speechd.SSIPClient("Orca-VoiceGo", **kwargs)
        except Exception as e:  # noqa: BLE001
            debug.print_message(debug.LEVEL_SEVERE, f"{_LOG}: connect failed: {e}", True)
            self._client = None
            return
        finally:
            if not ("address" in params):
                if prev is None:
                    os.environ.pop("SPEECHD_ADDRESS", None)
                else:
                    os.environ["SPEECHD_ADDRESS"] = prev
        self._client.set_priority(speechd.Priority.TEXT)
        self._client.set_data_mode(speechd.DataMode.SSML)
        # Cache the X-ENGINES list once per connection; we refresh on reset.
        # An empty list is NOT fatal — it means voicego is up but has no
        # enabled engines, which the factory still surfaces as the
        # default-only server (the user picks it; SET OUTPUT_MODULE keeps
        # voicego's TOML default in play).
        try:
            self._engines = tuple(catalog.fetch_engines(self._client))
        except catalog.CatalogError as e:
            debug.print_message(debug.LEVEL_WARNING, f"{_LOG}: X-ENGINES failed: {e}", True)
            self._engines = ()
        debug.print_message(
            debug.LEVEL_INFO,
            f"{_LOG}: connected, engines={tuple(e.name for e in self._engines)}",
            True,
        )

    def _close(self) -> None:
        try:
            if self._client is not None:
                self._client.close()
        except Exception:  # noqa: BLE001
            pass
        self._client = None
        gc.collect()

    def reset(self) -> None:
        """Drop the connection and reconnect; clear cached state."""
        self._close()
        self._current_voice = None
        self._current_lang = None
        self._current_rate = None
        self._current_pitch = None
        self._current_volume = None
        self._active_module = None
        self._engines = ()
        self._fallback_triggered = False
        self._session_degraded = False
        self._q_full_window_start = 0.0
        self._q_full_window_count = 0
        self._connect()

    def _ensure_connected(self) -> bool:
        if self._client is not None:
            return True
        if not _SPEECHD_AVAILABLE:
            return False
        try:
            self._connect()
        except Exception as e:  # noqa: BLE001
            debug.print_message(debug.LEVEL_WARNING, f"{_LOG}: lazy connect failed: {e}", True)
            return False
        return self._client is not None

    def _invoke(self, fn_or_attr: Any, *args: Any, **kwargs: Any) -> Any:
        """Call `fn_or_attr` against `self._client` — bound method or
        attribute-name. Factored out so the 502 retry path can re-call
        without duplicating the dispatch logic."""
        if isinstance(fn_or_attr, str):
            return getattr(self._client, fn_or_attr)(*args, **kwargs)
        return fn_or_attr(*args, **kwargs)

    def _rebind(self, fn_or_attr: Any) -> Any:
        """After a reconnect, rebind `fn_or_attr` through the fresh
        client object so the retry hits the new socket."""
        if isinstance(fn_or_attr, str):
            return fn_or_attr
        name = getattr(fn_or_attr, "__name__", None)
        if name and hasattr(self._client, name):
            return getattr(self._client, name)
        return fn_or_attr

    def _record_queue_full(self, where: str) -> None:
        """Rate-limited diag emission for a 502 burst.

        Contract: first `_QUEUE_FULL_DIAG_BURST_LOG` events per window
        log verbatim; after `_QUEUE_FULL_DIAG_SUMMARY_THRESHOLD` we
        emit ONE summary at the end of the window. The pre-P3 path
        produced 251 lines for one fast-nav burst — the rate-limit
        defends the diag log's grep-ability without losing the signal.
        """
        now = time.monotonic()
        # Roll the window if expired. The summary line below covers
        # the *previous* window's tail count so no event is silently
        # discarded.
        if (
            self._q_full_window_start == 0.0
            or (now - self._q_full_window_start) > _QUEUE_FULL_DIAG_WINDOW_SECONDS
        ):
            prev_count = self._q_full_window_count
            if prev_count > _QUEUE_FULL_DIAG_SUMMARY_THRESHOLD:
                diag_warn(
                    f"queue-full back-pressure (502): "
                    f"{prev_count} events in last window "
                    f"(>{_QUEUE_FULL_DIAG_WINDOW_SECONDS:.0f}s) — "
                    f"summary on window roll"
                )
            self._q_full_window_start = now
            self._q_full_window_count = 0

        self._q_full_window_count += 1
        if self._q_full_window_count <= _QUEUE_FULL_DIAG_BURST_LOG:
            diag_warn(
                f"queue-full back-pressure (502) at {where}: "
                f"voicegod triple queue saturated; retrying with bounded "
                f"backoff (event {self._q_full_window_count})"
            )

    def _send(self, fn_or_attr: Any, *args: Any, **kwargs: Any) -> Any:
        """Send through the shared client with one reconnect retry on
        SSIP communication failure. Accepts either a bound method (the
        usual case) or an attribute name (string) so a reconnect can
        rebind through the fresh client object.

        Mid-session disconnect recovery (owner spec, Gate 3):
          1. SSIPCommunicationError → probe voicego with backoff
             (1s / 2s / 4s).
          2. If voicego comes back, reconnect and retry the call.
          3. If voicego stays dead, hand off to
             `fallback.fallback_to_speech_dispatcher` (settings
             rewrite + Orca speech reload). Returns None — the current
             call quietly no-ops; subsequent Orca speech routes
             through speech-dispatcher.

        Back-pressure handling (P3, 2026-06-09):
          - `SSIPCommandError(502, ...)` is voicegod telling us a
            per-triple queue is full. NOT a fatal error; do bounded
            retries (3 × 50/100/200 ms) and on exhaustion drop ONLY
            this utterance — do NOT set _session_degraded.
          - Other `SSIPCommandError` codes are session-degrade signals
            and route through `_session_fallback` (in-process; no disk
            write — the P1 contract still holds).
        """
        if not self._ensure_connected():
            return None
        try:
            return self._invoke(fn_or_attr, *args, **kwargs)
        except speechd.SSIPCommandError as e:
            code = e.code() if callable(getattr(e, "code", None)) else None
            if code == _QUEUE_FULL_CODE:
                return self._send_with_queue_full_backoff(
                    fn_or_attr, e, args, kwargs
                )
            # Non-502 SSIPCommandError: a genuine server-side problem
            # for this session. Degrade in-process; do NOT rewrite disk
            # (P1 contract). Drop this utterance and let the next one
            # try again — voicegod may recover.
            self._session_fallback(
                f"SSIPCommandError code={code} msg={e!s}"
            )
            return None
        except speechd.SSIPCommunicationError as e:
            debug.print_message(
                debug.LEVEL_INFO, f"{_LOG}: SSIP comm lost ({e}); probing", True
            )
            # Drop the dead client before any backoff probe so a probe
            # success means voicego is really up (not a half-state).
            self._close()
            if not reconnect_with_backoff(_voicego_address()):
                # Reachability backoff already proved voicego is gone;
                # the persistent path may rewrite disk now. The probe
                # inside `_persistent_fallback_if_unreachable` is a
                # belt-and-braces re-check — voicego could have just
                # come back between the last backoff slot and here, in
                # which case we degrade session-only.
                self._persistent_fallback_if_unreachable(
                    "voicego SSIP connection lost mid-session"
                )
                return None
            self.reset()
            if not self._ensure_connected():
                self._persistent_fallback_if_unreachable(
                    "voicego reachable on probe but reconnect failed"
                )
                return None
            try:
                return self._invoke(self._rebind(fn_or_attr), *args, **kwargs)
            except Exception as e2:  # noqa: BLE001
                debug.print_message(
                    debug.LEVEL_WARNING, f"{_LOG}: retry failed: {e2}", True
                )
                return None
        except Exception as e:  # noqa: BLE001
            # P1 footgun-disarm: an unexpected exception inside `_send`
            # (anything that isn't a clean SSIPCommunicationError or a
            # known SSIPCommandError) is a TRANSIENT bug, not evidence
            # voicego is gone. Mark the session degraded but DO NOT
            # rewrite user-settings.conf. Owner recovers on next
            # utterance / next Orca start.
            self._session_fallback(
                f"unexpected SSIP send error: {e}"
            )
            return None

    def _send_with_queue_full_backoff(
        self,
        fn_or_attr: Any,
        first_exc: speechd.SSIPCommandError,
        args: tuple,
        kwargs: dict,
    ) -> Any:
        """Retry an SSIP call that just got `502 ERR QUEUE FULL`.

        Schedule: 50 ms / 100 ms / 200 ms exponential. Total cap
        ≤ 350 ms — short enough that even if every retry costs the
        full slot the owner doesn't perceive a stutter.

        Outcome:
          - Any non-502 reply on retry returns its result (success).
          - A non-502 SSIPCommandError on retry is treated like a
            first-shot non-502 — session degrade, drop, return None.
          - SSIPCommunicationError on retry falls through to the
            normal disconnect-recovery path of the next caller (we
            do NOT try to handle it here — it means the connection
            dropped MID-burst and the right action is a fresh _send
            with the standard backoff/probe).
          - All retries exhausted with 502 → drop THIS utterance,
            return None. The session is NOT marked degraded —
            back-pressure is transient, not evidence voicego is
            unhealthy.
        """
        self._record_queue_full("first attempt")
        last_exc: speechd.SSIPCommandError = first_exc
        # Attempts indexed from 1: attempt 1 already happened (raised
        # `first_exc`); attempts 2..N are the retries.
        for retry_idx in range(1, _QUEUE_FULL_RETRY_ATTEMPTS):
            time.sleep(_QUEUE_FULL_RETRY_BASE_SECONDS * (2 ** (retry_idx - 1)))
            try:
                return self._invoke(fn_or_attr, *args, **kwargs)
            except speechd.SSIPCommandError as e:
                code = e.code() if callable(getattr(e, "code", None)) else None
                if code != _QUEUE_FULL_CODE:
                    # A different command-error on retry: treat as a
                    # normal session-degrade signal (matches the
                    # first-shot non-502 branch in `_send`).
                    self._session_fallback(
                        f"SSIPCommandError code={code} on 502 retry: {e!s}"
                    )
                    return None
                last_exc = e
                self._record_queue_full(f"retry {retry_idx}")
        # All retries exhausted with 502. Drop this utterance only.
        # Do NOT call _session_fallback — back-pressure is not a
        # session-degrade signal (owner is just nav'ing fast). The
        # "exhausted" diag line is also rate-limited via the same
        # window counter that gates `_record_queue_full`, so a 50-
        # utterance burst doesn't produce 50 "exhausted" lines.
        if self._q_full_window_count <= _QUEUE_FULL_DIAG_BURST_LOG:
            diag_warn(
                f"queue-full back-pressure (502) exhausted after "
                f"{_QUEUE_FULL_RETRY_ATTEMPTS} attempts; dropping this "
                f"utterance (session stays healthy): {last_exc!s}"
            )
        return None

    # ---- fallback ----

    def _session_fallback(self, reason: str) -> None:
        """In-process degrade. Sets `_session_degraded`. NO disk write.

        Owner-critical safety contract (P1 footgun-disarm 2026-06-09):
        a Python exception in an Orca-facing path is NOT evidence that
        voicego is gone — it is evidence of a transient bug or rare
        edge case. The pre-disarm behaviour rewrote
        `~/.local/share/orca/user-settings.conf` to disk and survived
        an Orca restart; forensics found 50 such rewrites Jun 5–9 with
        voicego healthy throughout. The new contract:

        - log LOUD via `diag_warn` so the masked exception is greppable
          in `~/.local/state/voicego-orca/diagnostic.log`;
        - mark `_session_degraded = True` so callers/tests can observe
          the degrade fired;
        - return. The current utterance is dropped; the next utterance
          retries voicego unchanged. Owner gets a "bad day" session,
          full recovery on next `orca` start (the singleton is rebuilt
          and `_session_degraded` is implicitly False again).

        This method NEVER touches `user-settings.conf`. Only
        `_persistent_fallback_if_unreachable` (gated on a live probe)
        may do that.
        """
        # Always log — even repeat calls — so the diagnostic log
        # reflects every masked exception. The session-degraded flag is
        # set on the first call; subsequent calls are idempotent.
        diag_warn(
            f"session degrade (no disk write): {reason} "
            f"[session_degraded was {self._session_degraded}]"
        )
        self._session_degraded = True

    def _persistent_fallback_if_unreachable(self, reason: str) -> None:
        """Rewrite `user-settings.conf` ONLY if voicego truly answers
        no on a live probe. Otherwise falls back to `_session_fallback`.

        Owner-critical: this is the SOLE entry point that may rewrite
        Orca settings to point at speech-dispatcher. Every other path
        in this module must go through `_session_fallback` instead.

        Guards (defence in depth):
          1. Live probe — `is_voicego_reachable(_voicego_address())`
             with the fallback module's bounded timeout. If the probe
             says "voicego is up", we DEMOTE to a session-only degrade
             — no disk write, no .bak file, no spd factory flip.
          2. Once-per-session — `_fallback_triggered` ensures a burst
             of unreachable signals (probe race, several pending
             speaks) rewrites disk at most once. Cleared by `reset()`.
          3. Defensive `try/except` around the probe itself: a buggy
             probe must not panic the caller into doing a disk write
             "to be safe" (that would re-arm the footgun).
        """
        if self._fallback_triggered:
            debug.print_message(
                debug.LEVEL_INFO,
                f"{_LOG}: {reason} (persistent fallback already triggered earlier this session)",
                True,
            )
            return

        try:
            reachable = is_voicego_reachable(_voicego_address())
        except Exception as probe_exc:  # noqa: BLE001
            # The probe contract is "never raises" but a buggy patch
            # in tests or a broken `socket` stack could violate it.
            # On probe failure default to SAFE (session-only) rather
            # than re-arming the footgun.
            diag_warn(
                f"reachability probe raised "
                f"{type(probe_exc).__name__}: {probe_exc}; "
                f"treating as 'reachable' to avoid spurious disk write"
            )
            reachable = True

        if reachable:
            # voicego is up — the symptom that brought us here was
            # transient (a config mismatch, a None client racing a
            # reconnect, etc.). Degrade in-process; do NOT touch disk.
            self._session_fallback(
                f"{reason} (voicego reachable on re-probe — session-only degrade)"
            )
            return

        # voicego truly is unreachable. The persistent rewrite is now
        # the right action.
        self._fallback_triggered = True
        diag_warn(
            f"voicego unreachable on re-probe — rewriting "
            f"user-settings.conf to speech-dispatcher: {reason}"
        )
        debug.print_message(
            debug.LEVEL_WARNING,
            f"{_LOG}: {reason} — triggering fallback to speech-dispatcher",
            True,
        )
        fallback_to_speech_dispatcher(reason)

    def _trigger_silent_fallback(self, reason: str) -> None:
        """Back-compat alias — DEFAULTS TO SESSION-ONLY.

        Pre-disarm callers (`select_module` unknown engine, `apply()`
        with no client, `speak()` with no client, `_safe` blanket) all
        used to route through here and hit `fallback_to_speech_dispatcher`
        unconditionally. The new contract is:

          - default path: `_session_fallback` (no disk write);
          - opt-in via `VOICEGO_ORCA_PERSIST_ON_ANY_EXCEPTION=1`:
            `_persistent_fallback_if_unreachable` (probe-gated disk
            write — still never an unconditional rewrite).

        The name is preserved so external callers and a small handful
        of dev5-era tests keep working while routing through the safer
        contract. New code should call `_session_fallback` or
        `_persistent_fallback_if_unreachable` directly to make intent
        explicit.
        """
        if _opt_in_persist_on_any_exception():
            self._persistent_fallback_if_unreachable(reason)
        else:
            self._session_fallback(reason)

    # ---- catalog access ----

    def engines(self) -> tuple[catalog.Engine, ...]:
        """The X-ENGINES list cached at connect time."""
        return self._engines

    def refresh_engines(self) -> tuple[catalog.Engine, ...]:
        """Re-fetch X-ENGINES on the open connection.

        Keeps the cached tuple if the call fails (for example while
        voicegod is restarting) so transient errors never empty the
        engine list.
        """
        if self._client is None:
            return self._engines
        try:
            self._engines = tuple(catalog.fetch_engines(self._client))
        except catalog.CatalogError as e:
            debug.print_message(
                debug.LEVEL_WARNING, f"{_LOG}: X-ENGINES refresh failed: {e}", True
            )
        return self._engines

    def available_modules(self) -> tuple[str, ...]:
        return tuple(e.name for e in self._engines)

    def default_engine_name(self) -> str | None:
        return catalog.fetch_default_engine(self._engines)

    def languages_for(self, engine: str) -> list[catalog.Language]:
        if self._client is None:
            return []
        try:
            return catalog.fetch_languages(self._client, engine)
        except catalog.CatalogError as e:
            debug.print_message(debug.LEVEL_WARNING, f"{_LOG}: X-LANGUAGES {engine!r}: {e}", True)
            return []

    def voices_for(self, engine: str, language: str) -> list[catalog.Voice]:
        if self._client is None:
            return []
        try:
            return catalog.fetch_voices(self._client, engine, language)
        except catalog.CatalogError as e:
            debug.print_message(
                debug.LEVEL_WARNING,
                f"{_LOG}: X-VOICES {engine!r} {language!r}: {e}",
                True,
            )
            return []

    # ---- module selection ----

    def select_module(self, module: str | None) -> None:
        """Activate `module` on the shared client.

        A name not in the X-ENGINES catalog is an owner-critical failure
        (the blind user would otherwise sit in silence — see STATUS.md
        Blocker 3). First occurrence triggers `fallback_to_speech_dispatcher`;
        subsequent occurrences in the same session log + return (the
        guard avoids thrashing `user-settings.conf` with repeated
        rewrites if Orca queues several speaks before its `refresh_speech`
        observes the swap).
        """
        if not module:
            return
        modules = self.available_modules()
        if modules and module not in modules:
            # Catalog mismatch is a CONFIG bug (engine rename, stale
            # cache), not evidence voicego is down. Route through the
            # probe-gated persistent path: if voicego answers the
            # re-probe (it almost always will, since we just got a
            # catalog from it), we degrade session-only and do NOT
            # rewrite disk. Pre-disarm this path rewrote
            # user-settings.conf on every unknown module call — the
            # exact footgun.
            self._persistent_fallback_if_unreachable(
                f"voicego catalog missing module {module!r} "
                f"(known: {modules}) — engine name mismatch suspected "
                f"(see voicego v2.0.2 espeakng → espeak-ng rename)"
            )
            return
        if module == self._active_module:
            return
        self._send(self._client.set_output_module, module)
        self._active_module = module
        # Voice/lang/rate/pitch/volume are module-scoped on the voicegod
        # side; forget cached values so the next apply() re-sends them.
        self._current_voice = None
        self._current_lang = None
        self._current_rate = None
        self._current_pitch = None
        self._current_volume = None

    @property
    def active_module(self) -> str | None:
        return self._active_module

    # ---- speak + apply ----

    @staticmethod
    def _coerce_acss_number(value: Any, name: str) -> float | None:
        """Best-effort numeric coercion of an ACSS rate/pitch/gain value.

        Orca normally hands us a float, but a transient or buggy ACSS dict
        can carry a string ("fast"), None, or some other shape. Returning
        None here makes apply() skip the property instead of raising
        TypeError mid-stream and propagating into Orca core (see W1
        regression: Ctrl+A in a text-heavy app crashed voicego-orca when a
        downstream apply() call hit `min(99, rate)` with a non-numeric
        rate). Silent skip is the right move — the previously cached value
        on voicegod stays in effect; the blind user keeps speaking."""
        if value is None:
            return None
        if isinstance(value, (int, float)) and not isinstance(value, bool):
            return float(value)
        try:
            return float(value)
        except (TypeError, ValueError):
            debug.print_message(
                debug.LEVEL_INFO,
                f"{_LOG}: apply() ignoring non-numeric ACSS.{name}={value!r}",
                True,
            )
            return None

    def apply(self, defaults: dict[str, Any], acss: dict[str, Any] | None) -> None:
        """Delta-apply voice/lang/rate/pitch/volume to the shared client.

        Every property is best-effort: a bad value for one property must
        NOT prevent the others (and must NOT raise into Orca's main loop).
        The outer try/except is the W1 backstop: select-all in a
        text-heavy app pumps ACSS dicts with transient shapes through
        here at high frequency; any uncaught TypeError/ValueError used
        to climb out into Orca's speech_manager and crash the script.
        Now: log + silent-fallback, never raise.
        """
        if self._client is None:
            # Post-disconnect state. The probe-gated path will rewrite
            # disk only if voicego is actually unreachable; otherwise
            # we degrade in-process and the next `_send` retry will
            # `_ensure_connected()` and recover transparently.
            self._persistent_fallback_if_unreachable(
                "apply() called with no SSIP client — voice/lang/rate "
                "settings cannot reach voicego"
            )
            return
        try:
            merged: dict[str, Any] = dict(defaults) if defaults else {}
            if acss:
                merged.update(acss)

            family = merged.get(ACSS.FAMILY) or {}
            if not isinstance(family, dict):
                family = {}
            name = family.get(speechserver.VoiceFamily.NAME) or ""
            if name and isinstance(name, str) and name != self._current_voice:
                self._send(self._client.set_synthesis_voice, name)
                self._current_voice = name

            lang = family.get(speechserver.VoiceFamily.LANG) or ""
            dialect = family.get(speechserver.VoiceFamily.DIALECT) or ""
            if not isinstance(lang, str):
                lang = ""
            if not isinstance(dialect, str):
                dialect = ""
            full_lang = f"{lang}-{dialect}" if (lang and dialect) else lang
            if full_lang and full_lang != self._current_lang:
                self._send(self._client.set_language, full_lang)
                self._current_lang = full_lang

            rate = self._coerce_acss_number(merged.get(ACSS.RATE), "RATE")
            if rate is not None:
                r = int(2 * max(0, min(99, rate)) - 98)
                if r != self._current_rate:
                    self._send(self._client.set_rate, r)
                    self._current_rate = r

            pitch = self._coerce_acss_number(merged.get(ACSS.AVERAGE_PITCH), "AVERAGE_PITCH")
            if pitch is not None:
                p = int(20 * max(0, min(9, pitch)) - 90)
                if p != self._current_pitch:
                    self._send(self._client.set_pitch, p)
                    self._current_pitch = p

            gain = self._coerce_acss_number(merged.get(ACSS.GAIN), "GAIN")
            if gain is not None:
                v = int(15 * max(0, min(9, gain)) - 35)
                if v != self._current_volume:
                    self._send(self._client.set_volume, v)
                    self._current_volume = v
        except Exception as e:  # noqa: BLE001
            # Backstop. Any unexpected shape escaping the per-property
            # guards above lands here; we log and continue. NEVER raise
            # into the Orca main loop (W1 release-blocker).
            debug.print_message(
                debug.LEVEL_WARNING,
                f"{_LOG}: apply() swallowed {type(e).__name__}: {e}; "
                f"voice settings may be stale this turn",
                True,
            )

    def speak(
        self,
        text: str,
        callback: Callable[..., Any] | None = None,
        event_types: list[Any] | None = None,
    ) -> None:
        """Speak text via the shared SSIP client.

        Defensive on three fronts (W1):
          1. text-shape: coerce to str so a stray None/int/bytes/list
             from Orca core cannot crash `len(text)` / `SSML.markup_text`.
          2. SSML build: a TypeError/ValueError inside `markup_text`
             (malformed unicode, surrogate pair, etc.) is caught here
             and the raw text is sent as a graceful degradation.
          3. callback: if Orca handed us an `on_event` closure, wrap it
             so an exception inside the speechd communication thread
             cannot silently kill that thread (which would leave every
             subsequent SSIP call raising SSIPCommunicationError until
             reset()). See `_wrap_callback`.
        Outer try/except is the absolute backstop — speak() must NEVER
        propagate to Orca core (release-blocker invariant).
        """
        if self._client is None:
            # Post-disconnect state. As with `apply()`, route through
            # the probe-gated persistent path so a transient race (a
            # speak landing between `_close()` and `_connect()`) does
            # NOT rewrite user-settings.conf — the owner-critical
            # footgun. If voicego truly is gone, the probe inside
            # `_persistent_fallback_if_unreachable` returns False and
            # the disk rewrite proceeds (once-per-session guarded).
            self._persistent_fallback_if_unreachable(
                "speak() called with no SSIP client — every speech "
                "request would be silent (owner-critical)"
            )
            return
        try:
            # Coerce to str so non-string inputs (a regression in Orca
            # core or AT-SPI returning a non-str selection) degrade
            # gracefully instead of raising in `len()` / SSML.
            if text is None:
                return
            if not isinstance(text, str):
                try:
                    text = str(text)
                except Exception:  # noqa: BLE001
                    debug.print_message(
                        debug.LEVEL_WARNING,
                        f"{_LOG}: speak() given un-stringifiable {type(text).__name__}; "
                        f"dropping this utterance",
                        True,
                    )
                    return
            if not text:
                return
            if len(text) == 1:
                self._send(self._client.char, text)
                return
            try:
                ssml = _ssml_markup(text)
            except Exception as e:  # noqa: BLE001
                # SSML markup failure on large/odd text must not kill
                # speech. Fall back to plain text — voicegod accepts
                # both modes; SSML_MODE on means the engine treats
                # plain text as a degenerate SSML doc with no marks
                # (no progress callbacks, but speech still happens).
                debug.print_message(
                    debug.LEVEL_WARNING,
                    f"{_LOG}: SSML markup failed ({type(e).__name__}: {e}); "
                    f"sending raw text (len={len(text)})",
                    True,
                )
                ssml = text
            if callback is not None:
                wrapped = self._wrap_callback(callback)
                self._send(
                    self._client.speak,
                    ssml,
                    callback=wrapped,
                    event_types=event_types or [],
                )
            else:
                self._send(self._client.speak, ssml)
        except Exception as e:  # noqa: BLE001
            # Absolute backstop. _send already catches SSIP-level
            # errors and triggers fallback; this catches anything left
            # (e.g. a synchronous exception out of `_wrap_callback`
            # construction, an OOM during the SSML degradation path).
            debug.print_message(
                debug.LEVEL_WARNING,
                f"{_LOG}: speak() swallowed {type(e).__name__}: {e}; "
                f"text-len={len(text) if isinstance(text, str) else '?'}",
                True,
            )

    @staticmethod
    def _wrap_callback(cb: Callable[..., Any]) -> Callable[..., Any]:
        """Wrap an Orca on_event closure so any exception is caught.

        The wrapped callable runs in speechd's `_communication` thread
        (see speechd/client.py: `self._callback(msg_id, client_id, ...)`).
        An uncaught exception there silently kills that thread; after
        which every subsequent `_recv_response` raises
        SSIPCommunicationError because `is_alive()` is False — the
        observed select-all crash signature.
        """
        @functools.wraps(cb)
        def _safe_cb(*args: Any, **kwargs: Any) -> Any:
            try:
                return cb(*args, **kwargs)
            except Exception as e:  # noqa: BLE001
                debug.print_message(
                    debug.LEVEL_WARNING,
                    f"{_LOG}: speech callback swallowed "
                    f"{type(e).__name__}: {e}\n{traceback.format_exc()}",
                    True,
                )
                return None
        return _safe_cb

    def char(self, c: str) -> None:
        if self._client is None:
            return
        self._send(self._client.char, c)

    def cancel(self) -> None:
        if self._client is None:
            return
        self._send(self._client.cancel)

    def set_punctuation(self, level: PunctuationStyle) -> None:
        if self._client is None or level not in self._punct_map:
            return
        self._send(self._client.set_punctuation, self._punct_map[level])

    def set_cap_let_recogn(self, mode: str) -> None:
        if self._client is None:
            return
        self._send(self._client.set_cap_let_recogn, mode)

    # ---- callback mapping (used by say_all) ----

    def callback_map(self) -> dict[Any, Any]:
        return self._cb_map


# --------------------------------------------------------------------
# SpeechServer — one wrapper per engine + a default pseudo-server
# --------------------------------------------------------------------

def _safe(method: Callable[..., Any]) -> Callable[..., Any]:
    """Absolute top-level guard for Orca-facing SpeechServer methods.

    Orca's speech_manager calls into this module from its main loop with
    no try/except of its own. A propagated exception used to take down
    the Orca script for the focused app, leaving the blind owner without
    speech (W1 release-blocker: real-Orca Ctrl+A on text-heavy content
    crashed voicego-orca).

    Per-property guards inside `_SharedConnection.apply`/`speak` are the
    first line of defence; this decorator is the second — anything that
    slips past (e.g. an exception during `_activate` / `select_module`
    paths, or during the catalog refresh on a stale module) is caught
    here and logged. The owner-critical invariant: a method called by
    Orca MUST return without raising. The cost of a missed utterance is
    bounded; a crashed Orca script is not.

    W1 caveat (S4): the W1 audit reproduced the OWNER's EXACT crash
    signature only by inspection — five unguarded select-all paths were
    fixed defensively plus this blanket guard. The owner's live select-all
    confirms which (if any) of those five was the original trigger.
    Because the blanket would otherwise mask a future, different crash
    signature in journal noise, every catch here logs LOUD: WARN level,
    method name, exception type, exception message, AND full
    `traceback.format_exc()`. The phrase
    "falling back to speech-dispatcher" appears verbatim so a journal
    `grep` surfaces every masked bug.

    P1 footgun-disarm (2026-06-09): the pre-disarm version of this
    decorator called `_trigger_silent_fallback` on every catch, which
    unconditionally rewrote `~/.local/share/orca/user-settings.conf`
    to the speech-dispatcher factory. Forensics found 50 such rewrites
    Jun 5–9 — one per masked exception, every one of which left the
    owner permanently flipped off voicego across Orca restarts. The
    new contract: a single transient exception is a SESSION-only
    degrade (in-memory `_session_degraded = True`, no disk write).
    Only true unreachability — observed by `_send`'s
    SSIPCommunicationError + backoff path or a probe inside
    `_persistent_fallback_if_unreachable` — may rewrite disk, and only
    once per session. Owner can OPT IN to the legacy behaviour via the
    `VOICEGO_ORCA_PERSIST_ON_ANY_EXCEPTION=1` env var for diagnostic
    reproductions; default is OFF.
    """
    @functools.wraps(method)
    def _wrapped(self: SpeechServer, *args: Any, **kwargs: Any) -> Any:
        try:
            return method(self, *args, **kwargs)
        except Exception as e:  # noqa: BLE001
            tb = traceback.format_exc()
            # L2 (v16): write via diag_warn so the message ALWAYS reaches
            # ~/.local/state/voicego-orca/diagnostic.log — Orca's default
            # debugLevel = LEVEL_SEVERE drops LEVEL_WARNING before any I/O,
            # which is why the W1/S4 promise of a loud journal log was
            # structurally false in production (50+ silent fallback rewrites
            # of user-settings.conf went un-logged Jun 5–9). diag_warn also
            # echoes to debug.print_message for owners running --debug-file.
            #
            # The phrase "falling back to speech-dispatcher" is preserved
            # verbatim so the existing journal-grep contract holds; what
            # CHANGED is that the fallback is now SESSION-only by default
            # (no disk write) — see `_session_fallback` for the contract.
            diag_warn(
                f"SpeechServer.{method.__name__} caught unexpected "
                f"exception, falling back to speech-dispatcher: "
                f"{type(e).__name__}: {e}\n{tb}"
            )
            # Route through the session-only degrade by default. The
            # opt-in env var (`VOICEGO_ORCA_PERSIST_ON_ANY_EXCEPTION=1`)
            # restores the pre-disarm behaviour for diagnostic
            # reproductions — it routes through the probe-gated
            # persistent path so even with the opt-in, a healthy voicego
            # is not punished with a disk rewrite.
            try:
                conn = getattr(self, "_conn", None)
                if conn is not None:
                    if _opt_in_persist_on_any_exception():
                        conn._persistent_fallback_if_unreachable(  # noqa: SLF001
                            f"SpeechServer.{method.__name__} raised "
                            f"{type(e).__name__}: {e}"
                        )
                    else:
                        conn._session_fallback(  # noqa: SLF001
                            f"SpeechServer.{method.__name__} raised "
                            f"{type(e).__name__}: {e}"
                        )
            except Exception as inner:  # noqa: BLE001
                # Even the degrade hook raised — log it, do NOT
                # re-raise. Orca's main loop is the absolute boundary.
                diag_warn(
                    f"SpeechServer.{method.__name__} fallback "
                    f"trigger itself raised {type(inner).__name__}: "
                    f"{inner}\n{traceback.format_exc()}"
                )
            return None
    return _wrapped


class SpeechServer(speechserver.SpeechServer):
    """Per-engine Orca SpeechServer wrapper sharing one SSIPClient."""

    _LOG_PREFIX: ClassVar[str] = _LOG
    _active_servers: ClassVar[dict[str, SpeechServer]] = {}
    DEFAULT_SERVER_ID = "default"
    _SERVER_NAMES: ClassVar[dict[str, str]] = {DEFAULT_SERVER_ID: guilabels.DEFAULT_SYNTHESIZER}

    @staticmethod
    def get_factory_name() -> str:
        return "voicego"

    @staticmethod
    def get_speech_servers() -> list[SpeechServer]:
        """Return the default + one per voicego engine.

        Consults the reachability probe (`fallback.is_voicego_reachable`)
        first; Gate-2 stub always returns True so normal flow continues.
        At Gate 3 a False result hands off to the fallback module before
        returning an empty list to Orca."""
        # Orca 48.1 Preferences calls this while building its speech
        # widgets; install the narrow GUI compatibility shim before its
        # buggy language/family index bookkeeping runs.
        orca48_compat.patch_orca48_prefs()
        if not is_voicego_reachable(_voicego_address()):
            debug.print_message(
                debug.LEVEL_WARNING,
                f"{_LOG}: voicego unreachable; Gate 3 fallback would fire here",
                True,
            )
            return []
        conn = _SharedConnection.get()
        # Refresh the cached X-ENGINES list: plugins can be installed,
        # updated or removed on the live daemon without restarting Orca.
        # A failed refresh keeps the last known catalog.
        conn.refresh_engines()
        out: list[SpeechServer] = []
        d = SpeechServer._get_speech_server(SpeechServer.DEFAULT_SERVER_ID)
        if d is not None:
            out.append(d)
        for module in conn.available_modules():
            s = SpeechServer._get_speech_server(module)
            if s is not None and s not in out:
                out.append(s)
        return out

    @staticmethod
    def get_speech_server(info: list[str] | None = None) -> SpeechServer | None:
        orca48_compat.patch_orca48_prefs()
        sid = (
            info[1]
            if info is not None and len(info) > 1 and info[1]
            else SpeechServer.DEFAULT_SERVER_ID
        )
        if sid != SpeechServer.DEFAULT_SERVER_ID:
            conn = _SharedConnection.get()
            modules = conn.available_modules()
            if modules and sid not in modules:
                # A saved speechServerInfo can name an engine that was
                # removed or renamed since Orca last wrote its settings.
                # Constructing a wrapper for that unknown id would mark
                # the session degraded and leave the voice catalog empty;
                # fall back to the default synthesizer instead so speech
                # keeps working and Orca Preferences opens on a valid
                # entry. The user can pick a current engine/voice there.
                debug.print_message(
                    debug.LEVEL_WARNING,
                    f"{_LOG}: saved speechServerInfo selects engine {sid!r}, "
                    f"not in the voicego catalog {modules}; "
                    f"using default synthesizer",
                    True,
                )
                sid = SpeechServer.DEFAULT_SERVER_ID
        return SpeechServer._get_speech_server(sid)

    @classmethod
    def _get_speech_server(cls, sid: str) -> SpeechServer | None:
        if sid not in cls._active_servers:
            cls(sid)
        return cls._active_servers.get(sid)

    @staticmethod
    def shutdown_active_servers() -> None:
        for s in list(SpeechServer._active_servers.values()):
            s.shutdown()
        _SharedConnection.shutdown()

    # ---- Orca 48.x camelCase factory API ----
    # Orca 48's speech.py / orca_gui_prefs.py / speech_and_verbosity_manager.py
    # call these names; Orca >= 50 uses the snake_case forms above.
    @staticmethod
    def getFactoryName() -> str:
        return SpeechServer.get_factory_name()

    @staticmethod
    def getSpeechServers() -> list[SpeechServer]:
        return SpeechServer.get_speech_servers()

    @staticmethod
    def shutdownActiveServers() -> None:
        SpeechServer.shutdown_active_servers()

    def __init__(self, sid: str) -> None:
        super().__init__()
        self._id = sid
        self._conn = _SharedConnection.get()
        self._default_voice: dict[str, Any] = {}
        # Only the 'default' pseudo-server uses this: the engine the user
        # explicitly selected via set_output_module on it. Kept per
        # wrapper so constructing/activating per-engine wrappers (which
        # share one SSIP connection) cannot silently change what
        # 'Default Synthesizer' lists or speaks with.
        self._selected_module: str | None = None
        # Orca 48's speech.init() calls get_speech_server() before
        # getSpeechServers(); if voicego is unreachable the connection is
        # None and we must return None so Orca can fall through to its
        # next configured factory (speech-dispatcher).
        if self._conn._client is None:  # noqa: SLF001
            self._conn._ensure_connected()
        if self._conn._client is None:  # noqa: SLF001
            return
        # Activate this server's module immediately, except for the
        # 'default' pseudo-server which leaves voicegod on its TOML default.
        if sid != SpeechServer.DEFAULT_SERVER_ID:
            self._conn.select_module(sid)
        SpeechServer._active_servers[sid] = self

    # ---- speak / say_all ----

    def _activate(self) -> None:
        engine = self._effective_engine()
        if engine:
            self._conn.select_module(engine)

    @_safe
    def speak(
        self,
        text: str | None = None,
        acss: dict[str, Any] | None = None,
        interrupt: bool = True,
    ) -> None:
        if not text:
            return
        self._activate()
        self._conn.apply(self._default_voice, acss)
        self._conn.speak(text)

    @_safe
    def speak_character(
        self,
        character: str,
        acss: dict[str, Any] | None = None,
        cap_style: Any = None,
    ) -> None:
        self._activate()
        self._conn.apply(self._default_voice, acss)
        spell = (
            CapitalizationStyle is not None
            and cap_style == CapitalizationStyle.SPELL
        )
        if spell:
            self._conn.set_cap_let_recogn("spell")
            self._conn.char(character)
            self._conn.set_cap_let_recogn("none")
            return
        self._conn.char(character)

    @_safe
    def speak_key_event(
        self,
        event: input_event.KeyboardEvent,
        acss: dict[str, Any] | None = None,
    ) -> None:
        name = event.get_key_name()
        locking = event.get_locking_state_string()
        s = f"{name} {locking}".strip()
        if len(s) == 1:
            self.speak_character(s, acss=acss)
        else:
            self.speak(s, acss=acss)

    @_safe
    def say_all(
        self,
        utterance_iterator: Iterator[tuple[speechserver.SayAllContext, dict[str, Any]]],
        progress_callback: Callable[[speechserver.SayAllContext, int], None],
    ) -> None:
        GLib.idle_add(self._say_all_step, utterance_iterator, progress_callback)

    def _say_all_step(
        self,
        it: Iterator[tuple[speechserver.SayAllContext, dict[str, Any]]],
        cb: Callable[[speechserver.SayAllContext, int], None],
    ) -> bool:
        try:
            ctx, acss = next(it)
        except StopIteration:
            return False
        except Exception as e:  # noqa: BLE001
            # An exhausted-or-broken iterator handed to us by Orca's
            # say_all machinery must not crash the GLib idle pump.
            debug.print_message(
                debug.LEVEL_WARNING,
                f"{_LOG}: _say_all_step iterator raised "
                f"{type(e).__name__}: {e}; stopping say_all",
                True,
            )
            return False
        self._activate()
        self._conn.apply(self._default_voice, acss)

        cb_map = self._conn.callback_map()

        def on_event(callback_type: Any, index_mark: str | None = None) -> None:
            # Runs in speechd's communication thread. Every branch must
            # be exception-safe — see `_SharedConnection._wrap_callback`
            # for the outer try/except. We additionally narrow the index
            # parsing because a malformed mark name from a buggy or
            # exotic engine (rhvoice was observed emitting NULL synth
            # results around large SSML payloads — journal 2026-06-08
            # 18:38ff) used to climb out as ValueError and kill this
            # very thread.
            kind = cb_map.get(callback_type)
            if kind is None:
                return
            if kind == speechserver.SayAllContext.PROGRESS and index_mark:
                parts = index_mark.split(":")
                if len(parts) >= 2:
                    try:
                        start = int(parts[0])
                        end = int(parts[1])
                    except (TypeError, ValueError):
                        debug.print_message(
                            debug.LEVEL_INFO,
                            f"{_LOG}: skipping non-numeric index mark "
                            f"{index_mark!r}",
                            True,
                        )
                    else:
                        start_offset = _ctx_get(ctx, "start_offset", "startOffset", 0)
                        _ctx_set(ctx, start_offset + start, "current_offset", "currentOffset")
                        _ctx_set(
                            ctx,
                            start_offset + end,
                            "current_end_offset",
                            "currentEndOffset",
                        )
            elif kind == speechserver.SayAllContext.COMPLETED:
                end_offset = _ctx_get(ctx, "end_offset", "endOffset", 0)
                _ctx_set(ctx, end_offset, "current_offset", "currentOffset")
                _ctx_set(ctx, None, "current_end_offset", "currentEndOffset")
            GLib.idle_add(cb, ctx.copy(), kind)
            if kind == speechserver.SayAllContext.COMPLETED:
                GLib.idle_add(self._say_all_step, it, cb)

        self._conn.speak(ctx.utterance, callback=on_event, event_types=list(cb_map.keys()))
        return False

    # ---- voice catalogue (X-verbs) ----

    def _effective_engine(self) -> str | None:
        """The engine whose voices this wrapper should expose.

        For per-engine wrappers it's the wrapper's id. For the 'default'
        pseudo-server the precedence mirrors Orca's canonical
        speechdispatcherfactory `_init` (line ~189): an explicitly
        selected output module (`_conn.active_module`, set whenever
        Orca calls `set_output_module(name)` on the Voice Family
        dropdown) wins over the X-ENGINES default. Without this, the
        owner-visible bug is: user picks rhvoice/piper in Orca's
        Synthesis dropdown, the wire `SET SELF OUTPUT_MODULE` succeeds,
        but `get_voice_families()` keeps returning espeak/espeak-ng
        voices because the X-ENGINES default never moved.

        See Orca SDF speechdispatcherfactory.py:187-198 — that file
        consults `self._output_module` first, then falls back to the
        server id, and (per its comment) the output module "takes
        precedence because it reflects what was explicitly configured."
        """
        if self._id == SpeechServer.DEFAULT_SERVER_ID:
            # Explicit selection via set_output_module on this wrapper
            # wins; otherwise fall back to the catalog default. Do NOT
            # use the shared connection's active_module: per-engine
            # wrappers share that connection and legitimately switch it
            # whenever they are constructed or activated.
            return self._selected_module or self._conn.default_engine_name()
        return self._id

    def get_voice_families(self) -> list[speechserver.VoiceFamily]:
        """All voices for this server's effective engine, across every
        language it advertises (X-LANGUAGES → X-VOICES).

        Owner-visible fix (2026-06-05): LANG / DIALECT in the returned
        VoiceFamily are derived from the engine's X-LANGUAGES wire
        spelling: a code that contains a '-' (espeak-ng "en-us",
        piper "en-US") is split on the first dash; a bare code (rhvoice
        "ru") yields LANG=code, DIALECT="". This is what Orca matches
        against in the per-language filter — previously we always
        partitioned on '-' regardless of whether the engine actually
        uses one, which collapsed every rhvoice language to DIALECT="".
        """
        self._activate()
        engine = self._effective_engine()
        if not engine:
            return []
        out: list[speechserver.VoiceFamily] = []
        for lang in self._conn.languages_for(engine):
            lp, _, dp = lang.code.partition("-")
            for v in self._conn.voices_for(engine, lang.code):
                out.append(
                    speechserver.VoiceFamily(
                        {
                            speechserver.VoiceFamily.NAME: v.name,
                            speechserver.VoiceFamily.LANG: lp,
                            speechserver.VoiceFamily.DIALECT: dp,
                            # VARIANT must be None — Orca's speech_manager
                            # uses it as the display name for the Person
                            # dropdown if set ("if variant: display_name =
                            # variant"). Pre-2026-06-06 we put the gender
                            # here ("male"/"female"), which made Orca show
                            # "male" instead of voice names like "Aleksandr"
                            # / "Anna". The speechd canonical client (Orca's
                            # speechdispatcherfactory.py) also leaves
                            # VARIANT empty unless the engine's
                            # LIST SYNTHESIS_VOICES emits an explicit
                            # variant token; voicego's X-VOICES doesn't.
                            speechserver.VoiceFamily.VARIANT: None,
                        }
                    )
                )
        return out

    def get_voice_families_for_language(
        self,
        language: str,
        dialect: str = "",
        variant: str | None = None,
        maximum: int | None = None,
    ) -> list[tuple[str, str, str | None]]:
        # Owner-visible fix (2026-06-05): voicego engines disagree on
        # how they spell language codes in X-LANGUAGES / X-VOICES. Each
        # engine answers X-VOICES <engine> <lang> with 410 INVALID PARAM
        # unless `lang` EXACTLY matches one of its catalog codes:
        #
        #   espeak-ng — full BCP-47 variants ('en-us', 'ru', 'ru-cl', …)
        #   espeak (vanilla) — bare codes ('af', 'ca', 'en' is NOT in the
        #     catalogue — Orca asks for 'en' and gets 410)
        #   piper — code-VARIANT ('en-US', 'ru-RU' — case-sensitive)
        #   rhvoice — bare codes ('en', 'ru')
        #
        # Orca calls us with language="ru" dialect="RU" — there is no
        # single wire formulation that works on every engine. The
        # previous code unconditionally built wire="ru-RU", which 410'd
        # rhvoice (no language 'ru-RU') and returned empty: Orca then
        # showed the Person dropdown with NO voices for the selected
        # language, surfacing the "all engines/languages → just 'male'"
        # symptom (the symbolic Voice-type dropdown is the OTHER half,
        # fixed by the voicego LIST VOICES patch landed earlier today).
        #
        # Strategy: try the engine's advertised codes in
        # most-specific-first order against the cached X-LANGUAGES, then
        # fall back to the bare codes the engine actually accepts. The
        # returned VoiceFamily carries (language, dialect) as Orca asked
        # for them — the matching is wire-only, the dropdown display is
        # unchanged.
        if not language:
            debug.print_message(
                debug.LEVEL_INFO,
                f"{_LOG}: get_voice_families_for_language called with empty language",
                True,
            )
            return []
        self._activate()
        engine = self._effective_engine()
        if not engine:
            debug.print_message(
                debug.LEVEL_INFO,
                f"{_LOG}: no effective engine for language {language!r}; "
                f"returning empty voice list (Orca handles)",
                True,
            )
            return []
        # Build the candidate wire-code chain. Most-specific first so an
        # engine that DOES carry 'en-US' (piper) takes that branch; an
        # engine that only carries 'en' (rhvoice) falls through to the
        # bare-code arm.
        full = f"{language}-{dialect}" if dialect else ""
        # Most engines use lower-case BCP-47 ('en-us'); piper is the
        # exception that uses upper-case region ('en-US'). Try both so
        # case-sensitivity does not lose a match.
        full_lower = full.lower() if full else ""
        candidates = []
        for c in (full, full_lower, language, language.lower()):
            if c and c not in candidates:
                candidates.append(c)

        voices = []
        wire_used = None
        for wire in candidates:
            v = self._conn.voices_for(engine, wire)
            if v:
                voices = v
                wire_used = wire
                break
        if not voices:
            debug.print_message(
                debug.LEVEL_INFO,
                f"{_LOG}: no voices for engine={engine!r} language={language!r} "
                f"dialect={dialect!r} (tried {candidates})",
                True,
            )
            return []
        # Tuple format mirrors speechdispatcherfactory: (name, lang,
        # variant) where variant is the SD-canonical symbolic variant
        # token (commonly None for engines whose voice catalogues do
        # not advertise per-name variants). DO NOT put gender here —
        # Orca's speech_manager._populate_families_for_voice_type uses
        # the third tuple element as the display string for the Person
        # dropdown, so emitting "male"/"female" would surface those
        # tokens instead of the voice name (the owner-visible 2026-06-06
        # "Person = male" regression).
        out = [(v.name, wire_used or language, None) for v in voices]
        if maximum is not None:
            out = out[:maximum]
        return out

    # ---- Orca 48.x camelCase speech-server API ----

    def getVoiceFamilies(self) -> list[speechserver.VoiceFamily]:
        return self.get_voice_families()

    def getVoiceFamiliesForLanguage(
        self,
        language: str,
        dialect: str = "",
        maximum: int | None = None,
    ) -> list[tuple[str, str, str | None]]:
        return self.get_voice_families_for_language(
            language, dialect, variant=None, maximum=maximum
        )

    def getLanguage(self) -> str:
        return self._conn._current_lang or ""  # noqa: SLF001

    def setLanguage(self, language: str, dialect: str = "") -> None:
        if not language:
            return
        self._activate()
        lang = language.lower()
        self._conn.apply(
            self._default_voice,
            {
                ACSS.FAMILY: {
                    speechserver.VoiceFamily.LANG: lang,
                    speechserver.VoiceFamily.DIALECT: (dialect or "").lower(),
                    speechserver.VoiceFamily.NAME: "",
                }
            },
        )

    def shouldChangeVoiceForLanguage(self, language: str, dialect: str = "") -> bool:
        current_language, current_dialect = self._normalized_language_and_dialect(
            self.getLanguage()
        )
        other_language, other_dialect = self._normalized_language_and_dialect(
            language, dialect
        )
        if current_language == other_language and current_dialect == other_dialect:
            return False
        self.get_voice_families_for_language(
            other_language, other_dialect, maximum=1
        )
        return True

    @staticmethod
    def _normalized_language_and_dialect(language: str, dialect: str = "") -> tuple[str, str]:
        language = language or ""
        dialect = dialect or ""
        if "-" in language:
            left, right = language.split("-", 1)
            return left.lower(), right.lower()
        return language.lower(), dialect.lower()

    def getVoiceFamily(self) -> VoiceFamily:
        return self.get_voice_family()

    def setVoiceFamily(self, family: VoiceFamily) -> None:
        self.set_voice_family(family)

    def getOutputModule(self) -> str:
        return self.get_output_module()

    def setOutputModule(self, module_id: str) -> None:
        self.set_output_module(module_id)

    def setDefaultVoice(self, default_voice: dict[str, Any]) -> None:
        self.set_default_voice(default_voice)

    def clearVoiceFamiliesCache(self) -> None:
        self.clear_voice_families_cache()

    def clearCachedVoiceProperties(self) -> None:
        self.clear_cached_voice_properties()

    @_safe
    def updatePunctuationLevel(self) -> None:
        level = None
        if orca_settings is not None:
            level = getattr(orca_settings, "verbalizePunctuationStyle", None)
        if level is not None:
            self._conn.set_punctuation(level)

    @_safe
    def updateCapitalizationStyle(self) -> None:
        self._conn.set_cap_let_recogn(_legacy_capitalization_mode())

    def _change_legacy_default(
        self,
        key: Any,
        step: float,
        hi: float,
        lo: float,
        default: float,
        message_attr: str,
    ) -> None:
        acss = None
        if orca_settings is not None:
            voices = getattr(orca_settings, "voices", None)
            if isinstance(voices, dict):
                acss = voices.get(getattr(orca_settings, "DEFAULT_VOICE", "default"))
        if not isinstance(acss, dict):
            acss = dict(self._default_voice)
        cur = acss.get(key, default)
        try:
            cur = float(cur)
        except (TypeError, ValueError):
            cur = default
        acss[key] = max(lo, min(hi, cur + step))
        self._conn.apply(self._default_voice, acss)
        msg = getattr(orca_messages, message_attr, None) if orca_messages else None
        if msg:
            self.speak(msg, acss=acss)

    @_safe
    def increaseSpeechRate(self, step: int = 5) -> None:
        self._change_legacy_default(ACSS.RATE, step, 99, 0, 50, "SPEECH_FASTER")

    @_safe
    def decreaseSpeechRate(self, step: int = 5) -> None:
        self._change_legacy_default(ACSS.RATE, -step, 99, 0, 50, "SPEECH_SLOWER")

    @_safe
    def increaseSpeechPitch(self, step: float = 0.5) -> None:
        self._change_legacy_default(ACSS.AVERAGE_PITCH, step, 9, 0, 5, "SPEECH_HIGHER")

    @_safe
    def decreaseSpeechPitch(self, step: float = 0.5) -> None:
        self._change_legacy_default(ACSS.AVERAGE_PITCH, -step, 9, 0, 5, "SPEECH_LOWER")

    @_safe
    def increaseSpeechVolume(self, step: float = 0.5) -> None:
        self._change_legacy_default(ACSS.GAIN, step, 9, 0, 10, "SPEECH_LOUDER")

    @_safe
    def decreaseSpeechVolume(self, step: float = 0.5) -> None:
        self._change_legacy_default(ACSS.GAIN, -step, 9, 0, 10, "SPEECH_SOFTER")

    def get_voice_family(self) -> VoiceFamily:
        # The shared connection's _current_voice/_current_lang reflect
        # whatever we last SET on the wire; surface them.
        cv = self._conn._current_voice or ""  # noqa: SLF001
        cl = self._conn._current_lang or ""  # noqa: SLF001
        lp, _, dp = cl.partition("-")
        return speechserver.VoiceFamily(
            {
                speechserver.VoiceFamily.NAME: cv,
                speechserver.VoiceFamily.LANG: lp,
                speechserver.VoiceFamily.DIALECT: dp,
                speechserver.VoiceFamily.VARIANT: None,
            }
        )

    @_safe
    def set_voice_family(self, family: VoiceFamily) -> None:
        if not family:
            return
        self._activate()
        self._conn.apply(self._default_voice, {ACSS.FAMILY: dict(family)})

    # ---- output module dropdown ----

    def list_output_modules(self) -> tuple[str, ...]:
        return self._conn.available_modules()

    def get_output_module(self) -> str:
        if self._id == SpeechServer.DEFAULT_SERVER_ID:
            return self._effective_engine() or ""
        return self._id

    @_safe
    def set_output_module(self, module_id: str) -> None:
        if module_id == SpeechServer.DEFAULT_SERVER_ID:
            # Pseudo-server sentinel — leave voicegod on its
            # TOML-configured default engine. Calling
            # `select_module("default")` would route through the dev5
            # unknown-module fallback path and false-positive trigger
            # a speech-dispatcher fallback (Bug #3 from real-Orca
            # testing 2026-05-30; see dev7 commit body).
            return
        self._conn.select_module(module_id)
        if self._id == SpeechServer.DEFAULT_SERVER_ID:
            modules = self._conn.available_modules()
            if not modules or module_id in modules:
                self._selected_module = module_id

    # ---- defaults + hotkey nudges ----

    def set_default_voice(self, default_voice: dict[str, Any]) -> None:
        self._default_voice = dict(default_voice) if default_voice else {}

    def _bump(self, key: Any, step: float, hi: float, lo: float = 0.0) -> None:
        cur = self._default_voice.get(key, (hi + lo) / 2)
        try:
            cur = float(cur)
        except (TypeError, ValueError):
            cur = (hi + lo) / 2
        new = max(lo, min(hi, cur + step))
        self._default_voice[key] = new
        self._conn.apply(self._default_voice, None)

    @_safe
    def increase_speech_rate(self, step: int = 5) -> None:
        self._bump(ACSS.RATE, step, 99)

    @_safe
    def decrease_speech_rate(self, step: int = 5) -> None:
        self._bump(ACSS.RATE, -step, 99)

    @_safe
    def increase_speech_pitch(self, step: float = 0.5) -> None:
        self._bump(ACSS.AVERAGE_PITCH, step, 9)

    @_safe
    def decrease_speech_pitch(self, step: float = 0.5) -> None:
        self._bump(ACSS.AVERAGE_PITCH, -step, 9)

    @_safe
    def increase_speech_volume(self, step: float = 0.5) -> None:
        self._bump(ACSS.GAIN, step, 9)

    @_safe
    def decrease_speech_volume(self, step: float = 0.5) -> None:
        self._bump(ACSS.GAIN, -step, 9)

    # ---- punctuation / capitalization ----

    @_safe
    def update_punctuation_level(self, level: Any = None) -> None:
        if level is None and orca_settings is not None:
            level = getattr(orca_settings, "verbalizePunctuationStyle", None)
        if level is not None:
            self._conn.set_punctuation(level)

    @_safe
    def update_capitalization_style(self, style: Any = None) -> None:
        raw = getattr(style, "value", style) if style is not None else None
        if isinstance(raw, str):
            sd = "icon" if raw == "icon" else ("spell" if raw == "spell" else "none")
        else:
            sd = _legacy_capitalization_mode()
        self._conn.set_cap_let_recogn(sd)

    # ---- caches (no-op — the shared connection is authoritative) ----

    def clear_voice_families_cache(self) -> None:
        pass

    def clear_cached_voice_properties(self) -> None:
        self._conn._current_voice = None  # noqa: SLF001
        self._conn._current_lang = None  # noqa: SLF001
        self._conn._current_rate = None  # noqa: SLF001
        self._conn._current_pitch = None  # noqa: SLF001
        self._conn._current_volume = None  # noqa: SLF001

    # ---- misc ----

    def get_info(self) -> list[str]:
        name = self._SERVER_NAMES.get(self._id, self._id)
        return [name, self._id]

    @_safe
    def stop(self) -> None:
        self._conn.cancel()

    def shutdown(self) -> None:
        SpeechServer._active_servers.pop(self._id, None)

    def reset(self, text: str | None = None, acss: dict[str, Any] | None = None) -> None:
        self._conn.reset()
