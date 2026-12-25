# SPDX-License-Identifier: AGPL-3.0-or-later
"""Safety fallback to speech-dispatcher — OWNER-CRITICAL.

When voicego is unreachable or its connection drops mid-session, this
module routes Orca back to speech-dispatcher so the user is never left
in silence.

Surface:

  is_voicego_reachable(address, timeout_s=2.0) -> bool
      Probe the socket. Never raises.

  reconnect_with_backoff(address, ...) -> bool
      Retry the probe 3 times with 1s / 2s / 4s backoffs. True iff one
      attempt succeeded; False if every attempt failed.

  fallback_to_speech_dispatcher(reason, settings_path=...) -> bool
      Read ~/.local/share/orca/user-settings.conf, back it up with a
      timestamp (never overwrites an existing backup), atomically
      rewrite it to point at the speech-dispatcher factory, and reload
      Orca's speech server via the speech_manager API. Returns True
      iff the settings rewrite succeeded — the speech reload is
      best-effort (if Orca's runtime isn't reachable from here, the
      settings change still takes effect on the next Orca restart).
      NEVER raises.

Invariants:
  - speech-dispatcher is untouched during normal operation. Only this
    module modifies Orca settings, and only on a real fallback trigger.
  - A backup of user-settings.conf is ALWAYS created before any write.
    The backup filename follows owner's existing convention
    (`<settings>.bak.before-<descriptor>-<timestamp>`); a collision
    appends a numeric suffix so an existing backup is never overwritten.
  - Writes are atomic: data lands in a same-directory tmp file, fsync,
    then `os.rename` over the target. Crash mid-rename leaves the
    original intact.
  - Every public function NEVER raises.
"""

from __future__ import annotations

import datetime as _dt
import json
import os
import shutil
import socket
import sys
import tempfile
import time
from typing import Callable

# Defaults
# -------

def _default_user_settings() -> str:
    """Resolve Orca's user-settings.conf under the active XDG data dir."""
    data_home = os.environ.get("XDG_DATA_HOME") or os.path.expanduser(
        "~/.local/share"
    )
    return os.path.join(data_home, "orca", "user-settings.conf")


_DEFAULT_USER_SETTINGS = _default_user_settings()
_SPD_FACTORY_NAME = "speechdispatcherfactory"
# Reconnect-backoff cadence + probe timeout, tuned for SCREEN-READER latency.
# A blind user navigating Orca must NOT wait ~7 s for the fallback to fire
# when voicego dies — every extra second of silence between cursor moves
# is painful and disorienting.
#
# The previous cadence (1.0, 2.0, 4.0) + 2 s probe summed to ~7 s by
# design (resilient to transient restarts), measured at 7.02 s in the
# isolate-callbacks harness on a real kill-voicego.
#
# Current cadence (0.3 s, 0.7 s) + 0.5 s probe → measured ~1.0 s
# (isolate-callbacks 2026-06-04) before the fallback path rewrites
# user-settings.conf and Orca's refresh_speech swaps the running session
# over to speech-dispatcher (live, not next-restart).
#
# PENDING owner decision (NOT yet confirmed as of 2026-06-04): the new
# 1 s envelope assumes that a brief transient voicego hiccup is rare on
# the owner's box (systemd restart cooldown handles most cases). If
# voicego restarts and recovers between ~1 s and ~3 s, these backoffs
# will MISS the recovery and drop straight to spd. The previous 7 s
# window caught those. Without an auto-reconnect watcher (design
# sketched 2026-06-04, NOT yet implemented), every drop is one-way:
# fallback fires, Orca switches to spd, and the user must run
# `voicego-orca enable` (+ gsettings dconf reset) to come back to
# voicego after the next Orca refresh. Re-evaluate once the watcher
# lands or after the first live navigation session reports tolerance.
_RECONNECT_BACKOFFS_S: tuple[float, ...] = (0.3, 0.7)
_PROBE_TIMEOUT_S = 0.5


def is_voicego_reachable(
    address: str, timeout_s: float = _PROBE_TIMEOUT_S
) -> bool:
    """Return True iff voicego accepts a TCP/UDS connect at `address`.

    `address` is a speechd-style address — `unix_socket:<path>` (the
    typical case for voicego) or a raw filesystem path. Anything else
    is treated as unreachable (returns False).

    Implementation deliberately stops at connect+close — we do NOT
    drive the speechd handshake here. A successful connect proves
    voicego is listening; the handshake is the factory's job. This
    keeps the probe to a single syscall and the worst-case latency
    bounded by `timeout_s`.

    Never raises.
    """
    path = _socket_path_from_address(address)
    if not path:
        return False
    s: socket.socket | None = None
    try:
        s = socket.socket(socket.AF_UNIX, socket.SOCK_STREAM)
        s.settimeout(max(0.01, timeout_s))
        s.connect(path)
        return True
    except Exception:
        return False
    finally:
        if s is not None:
            try:
                s.close()
            except Exception:
                pass


def reconnect_with_backoff(
    address: str,
    backoffs_s: tuple[float, ...] = _RECONNECT_BACKOFFS_S,
    sleep: Callable[[float], None] = time.sleep,
    probe: Callable[[str], bool] = is_voicego_reachable,
) -> bool:
    """Probe `address` repeatedly with the configured backoffs.

    Returns True on the first successful probe, False if every probe
    fails. `sleep` and `probe` are injectable for tests.

    Never raises.
    """
    try:
        for wait in backoffs_s:
            try:
                sleep(wait)
            except Exception:
                # A buggy clock or interrupted sleep must not break recovery.
                pass
            try:
                if probe(address):
                    return True
            except Exception:
                # The probe contract is "never raises"; a buggy probe
                # is still recoverable — just count this attempt as
                # a miss and move on.
                continue
        return False
    except Exception:
        return False


def fallback_to_speech_dispatcher(
    reason: str,
    settings_path: str | None = None,
    reload_speech: Callable[[], None] | None = None,
    dconf_writer: Callable[[], bool] | None = None,
) -> bool:
    """Rewrite Orca settings to point at speech-dispatcher and reload speech.

    Returns True iff the settings file was successfully rewritten. The
    dconf-write and speech-reload steps are best-effort: a failure there
    is logged but does not flip the return value (the on-disk settings
    are durable; the next Orca restart will pick them up regardless).

    Order:
      1. Read settings JSON. Failure -> log + return False.
      2. Backup to a timestamped sibling. Failure -> log + return False.
      3. Modify in-memory: speechServerFactory = speechdispatcherfactory,
         speechServerInfo = null.
      4. Atomic write (tmp + fsync + rename). Failure -> log + return False.
      4.5 dev7 — Write `speechdispatcherfactory` to Orca's runtime dconf
          (`/org/gnome/orca/default/speech/speech-server-factory`). Without
          this the current Orca session's `refresh_speech` reads the OLD
          factory from dconf via `gsettings_registry.layered_lookup` and
          reloads the same voicego_orca factory the fallback was trying
          to switch away from (Bug #2 from real-Orca testing
          2026-05-30). Best-effort.
      5. Reload Orca speech (best effort; see above).

    `reload_speech` is injectable for tests (default uses
    `orca.speech_manager.get_manager().refresh_speech`).
    `dconf_writer` is injectable for tests (default uses
    `_rewrite_orca_dconf_to_spd` which talks to Gio.Settings).

    Never raises.
    """
    try:
        if settings_path is None:
            settings_path = _default_user_settings()
        _log_warn(f"fallback_to_speech_dispatcher: {reason}")

        # Step 1 — read settings.
        try:
            with open(settings_path, encoding="utf-8") as f:
                settings = json.load(f)
        except FileNotFoundError:
            _log_warn(f"fallback: settings missing at {settings_path}")
            return False
        except Exception as e:
            _log_warn(f"fallback: cannot read {settings_path}: {e}")
            return False

        # Step 2 — backup with collision-safe timestamped suffix.
        ts = _dt.datetime.now().strftime("%Y%m%d-%H%M%S")
        backup_path = f"{settings_path}.bak.before-voicego-fallback-{ts}"
        i = 1
        while os.path.exists(backup_path):
            backup_path = (
                f"{settings_path}.bak.before-voicego-fallback-{ts}.{i}"
            )
            i += 1
        try:
            shutil.copy2(settings_path, backup_path)
            _log_info(f"fallback: backup at {backup_path}")
        except Exception as e:
            _log_warn(f"fallback: cannot create backup {backup_path}: {e}")
            return False

        # Step 3 — modify in-memory.
        # Orca reads `speechServerFactory` from the ACTIVE profile, not
        # `general`. To survive any profile selection we rewrite the key
        # in `general` AND in every profile under `profiles.*`. The
        # `general` block is the install-time defaults; the profiles are
        # what Orca actually consults at runtime.
        for block in _all_settings_blocks(settings):
            block["speechServerFactory"] = _SPD_FACTORY_NAME
            block["speechServerInfo"] = None

        # Step 4 — atomic write.
        if not _atomic_write_json(settings_path, settings):
            return False

        # Step 4.5 (dev7) — also write the runtime dconf value so the
        # current Orca session's refresh_speech actually picks up
        # speechdispatcherfactory. Without this the JSON rewrite alone
        # leaves the session reloading whatever was in dconf — usually
        # the same voicego_orca the fallback was trying to escape.
        # Best-effort: a failure here is logged but does NOT flip the
        # overall return value (the JSON write is the durable contract;
        # the dconf write is "make the switch land in THIS session").
        writer = dconf_writer if dconf_writer is not None else _rewrite_orca_dconf_to_spd
        try:
            if writer():
                _log_info(
                    "fallback: dconf speech-server-factory set to "
                    "speechdispatcherfactory (current session will switch)"
                )
            else:
                _log_warn(
                    "fallback: dconf write failed; user-settings.conf "
                    "was rewritten but refresh_speech in the current "
                    "Orca session may not switch factory until Orca is "
                    "restarted (the on-disk JSON is durable)"
                )
        except Exception as e:
            # Defensive — writer is contracted "never raises" but third-
            # party stacks (Gio, mocks) might not always honour that.
            _log_warn(f"fallback: dconf writer raised: {e}")

        # Step 5 — reload Orca speech (best effort).
        try:
            _do_reload_speech(reload_speech)
            _log_info("fallback: Orca speech reloaded")
        except Exception as e:
            _log_warn(
                "fallback: settings rewritten but speech reload failed "
                f"({e}); restart Orca to pick up the change. "
                "See docs/TROUBLESHOOTING.md."
            )
            # Settings ARE durable; the rewrite is the contract.
            return True
        return True
    except Exception as e:
        # Defense in depth — the contract is no public function raises.
        _log_warn(f"fallback: unexpected error ({e})")
        return False


# --------------------------------------------------------------------
# Internals
# --------------------------------------------------------------------

def _all_settings_blocks(settings: dict) -> list[dict]:
    """Return every settings block that may carry `speechServerFactory`.

    Orca's user-settings.conf layers a top-level `general` block (the
    install-time defaults) and a `profiles` dict whose entries are
    per-profile overrides. The ACTIVE profile's `speechServerFactory`
    is what Orca uses at runtime; `general` is the fallback when no
    profile defines the key. To make a settings-rewrite take effect
    regardless of which profile is selected, we rewrite ALL of them.
    """
    blocks: list[dict] = []
    if isinstance(settings, dict):
        general = settings.setdefault("general", {})
        if isinstance(general, dict):
            blocks.append(general)
        profiles = settings.get("profiles")
        if isinstance(profiles, dict):
            for value in profiles.values():
                if isinstance(value, dict):
                    blocks.append(value)
    return blocks


def _socket_path_from_address(address: object) -> str | None:
    """Extract a filesystem path from a speechd-style address.

    `unix_socket:/path/to/sock` → `/path/to/sock`
    `/path/to/sock`              → `/path/to/sock`
    anything else                → None

    Defensive: a non-str input (the probe's contract is "never raises")
    returns None rather than chasing `str.startswith` on whatever the
    caller handed us.
    """
    if not isinstance(address, str) or not address:
        return None
    prefix = "unix_socket:"
    if address.startswith(prefix):
        return address[len(prefix):] or None
    if address.startswith("/"):
        return address
    return None


def _atomic_write_json(path: str, data: object) -> bool:
    """Write JSON to `path` via a same-directory tmp file + rename.

    Returns True on success. On failure logs and returns False; the
    original file is untouched.
    """
    try:
        directory = os.path.dirname(path) or "."
        os.makedirs(directory, exist_ok=True)
        # NamedTemporaryFile in the target directory so rename is atomic
        # (POSIX rename(2) is atomic on the same filesystem).
        with tempfile.NamedTemporaryFile(
            mode="w",
            encoding="utf-8",
            dir=directory,
            delete=False,
            prefix=os.path.basename(path) + ".",
            suffix=".tmp",
        ) as tf:
            json.dump(data, tf, indent=4)
            tf.flush()
            os.fsync(tf.fileno())
            tmp_path = tf.name
        os.rename(tmp_path, path)
        return True
    except Exception as e:
        _log_warn(f"fallback: atomic write to {path} failed: {e}")
        try:
            os.unlink(tmp_path)  # type: ignore[name-defined]
        except Exception:
            pass
        return False


def _rewrite_orca_dconf_to_spd() -> bool:
    """Write `speech-server-factory='speechdispatcherfactory'` to Orca's
    runtime dconf at `/org/gnome/orca/default/speech/`. Returns True iff
    the write succeeded AND the written value reads back correctly.
    NEVER raises.

    Required to make the fallback take effect in the CURRENT Orca
    session, not just on the next restart. `speech_manager.refresh_speech`
    reads the factory via `gsettings_registry.layered_lookup`, which
    reads dconf, not the on-disk `user-settings.conf` JSON. Bug #2 from
    real-Orca testing 2026-05-30.

    Best-effort layering: we try the user-local compiled schema dir
    first (`~/.local/share/glib-2.0/schemas`), then the system-wide
    one, then Gio's default source. Returns False (logged) on any
    failure — the caller will note that the in-session switch may not
    take effect, but the JSON write remains the durable contract.
    """
    try:
        import gi
        gi.require_version("Gio", "2.0")
        from gi.repository import Gio
    except Exception as e:  # noqa: BLE001 — gi import can fail many ways
        _log_warn(f"fallback: gi import for dconf write failed: {e}")
        return False

    try:
        schema = None
        candidate_dirs = (
            os.path.expanduser("~/.local/share/glib-2.0/schemas"),
            "/usr/share/glib-2.0/schemas",
        )
        for d in candidate_dirs:
            if not os.path.isdir(d):
                continue
            try:
                source = Gio.SettingsSchemaSource.new_from_directory(
                    d, Gio.SettingsSchemaSource.get_default(), False
                )
                schema = source.lookup("org.gnome.Orca.Speech", True)
                if schema is not None:
                    break
            except Exception:  # noqa: BLE001 — keep trying other dirs
                continue
        if schema is None:
            try:
                default_source = Gio.SettingsSchemaSource.get_default()
                if default_source is not None:
                    schema = default_source.lookup(
                        "org.gnome.Orca.Speech", True
                    )
            except Exception:  # noqa: BLE001
                pass
        if schema is None:
            _log_warn(
                "fallback: org.gnome.Orca.Speech schema not registered; "
                "cannot write dconf"
            )
            return False

        settings = Gio.Settings.new_full(
            schema, None, "/org/gnome/orca/default/speech/"
        )
        settings.set_string("speech-server-factory", _SPD_FACTORY_NAME)
        Gio.Settings.sync()

        actual = settings.get_string("speech-server-factory")
        if actual != _SPD_FACTORY_NAME:
            _log_warn(
                f"fallback: dconf write verify failed; "
                f"got {actual!r}, expected {_SPD_FACTORY_NAME!r}"
            )
            return False
        return True
    except Exception as e:  # noqa: BLE001
        _log_warn(f"fallback: dconf write unexpected error: {e}")
        return False


def _do_reload_speech(reload_speech: Callable[[], None] | None) -> None:
    """Invoke the Orca speech-reload entry point (or the override).

    Orca >= 50: `speech_manager.get_manager().refresh_speech()`.
    Orca 48.x: no `speech_manager` module exists; update the runtime
    factory setting (so `speech.init()` does not re-read the old value)
    and call `speech_and_verbosity_manager.get_manager().refresh_speech()`.
    May raise; the caller handles best-effort semantics.
    """
    if reload_speech is not None:
        reload_speech()
        return
    try:
        from orca import speech_manager  # Orca >= 50
    except ImportError:
        speech_manager = None
    if speech_manager is not None:
        speech_manager.get_manager().refresh_speech()
        return
    try:
        from orca import settings as orca_settings
        orca_settings.speechServerFactory = _SPD_FACTORY_NAME
        orca_settings.speechServerInfo = None
    except Exception:  # noqa: BLE001 — best effort; refresh may still work
        pass
    from orca import speech_and_verbosity_manager
    speech_and_verbosity_manager.get_manager().refresh_speech()


def _log_warn(msg: str) -> None:
    # L2 (v16): route through diag.diag_warn so Orca's debugLevel filter
    # (default LEVEL_SEVERE) cannot drop the message before any I/O. The
    # diagnostic log at ~/.local/state/voicego-orca/diagnostic.log is the
    # durable owner-visible channel for silent-fallback events. diag_warn
    # also echoes to debug.print_message for --debug-file operators.
    try:
        from voicego_orca.diag import diag_warn  # local import: avoid cycles
        diag_warn(msg)
    except Exception:  # noqa: BLE001
        print(f"VOICEGO WARN: {msg}", file=sys.stderr)


def _log_info(msg: str) -> None:
    try:
        from voicego_orca.diag import diag_info  # local import: avoid cycles
        diag_info(msg)
    except Exception:  # noqa: BLE001
        print(f"VOICEGO INFO: {msg}", file=sys.stderr)
