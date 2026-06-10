# SPDX-License-Identifier: AGPL-3.0-or-later
"""voicego-orca diagnostic log channel — bypasses Orca's debugLevel filter.

L2 (v16) found that `debug.print_message(LEVEL_WARNING, ...)` in factory.py
and fallback.py vanishes at runtime: Orca's default `debugLevel` is
`LEVEL_SEVERE` (1000), so any `LEVEL_WARNING` (900) message is dropped
*before* any I/O happens. Owner ran bare `orca`, fd 1+2 → /dev/null. Result:
S4's "loud log" promise was structurally false in production — 50+ silent
fallback rewrites of `~/.local/share/orca/user-settings.conf` happened
between Jun 5 and Jun 9 with ZERO log lines anywhere.

This module provides a dedicated voicego-orca diagnostic log written to
`$XDG_STATE_HOME/voicego-orca/diagnostic.log` (default
`~/.local/state/voicego-orca/diagnostic.log`), with simple size-based
rotation. The file is created lazily on first write; if anything fails
(disk full, permission, ...), we silently fall back to writing to
`sys.stderr` so we don't make the situation worse for the owner.

`diag_warn(msg)` ALSO calls `debug.print_message(LEVEL_WARNING, ...)` so
operators who DO run Orca with `--debug-file` still see the message in
the standard Orca channel.

Format per line:
    ISO8601-utc \t WARN \t pid=PID \t msg

Rotation: file is renamed to `.1` and a fresh file is started when the
current file crosses ROTATE_BYTES (default 1 MiB). One generation kept.
"""

from __future__ import annotations

import os
import sys
import threading
from datetime import datetime, timezone
from pathlib import Path

_LOG = "VOICEGO"
_ROTATE_BYTES = 1 << 20  # 1 MiB
_LOCK = threading.Lock()


def _state_dir() -> Path:
    base = os.environ.get("XDG_STATE_HOME") or str(Path.home() / ".local" / "state")
    return Path(base) / "voicego-orca"


def diag_log_path() -> Path:
    """Return the absolute path of the diagnostic log."""
    return _state_dir() / "diagnostic.log"


def _maybe_rotate(p: Path) -> None:
    try:
        if p.exists() and p.stat().st_size >= _ROTATE_BYTES:
            backup = p.with_suffix(p.suffix + ".1")
            try:
                backup.unlink()
            except FileNotFoundError:
                pass
            os.replace(p, backup)
    except Exception:  # noqa: BLE001 — diagnostic must never raise
        pass


def _write_file(level: str, msg: str) -> bool:
    try:
        p = diag_log_path()
        p.parent.mkdir(parents=True, exist_ok=True, mode=0o700)
        with _LOCK:
            _maybe_rotate(p)
            ts = datetime.now(timezone.utc).isoformat(timespec="milliseconds")
            with p.open("a", encoding="utf-8") as f:
                f.write(f"{ts}\t{level}\tpid={os.getpid()}\t{msg}\n")
        return True
    except Exception:  # noqa: BLE001
        return False


def _write_stderr(level: str, msg: str) -> None:
    try:
        ts = datetime.now(timezone.utc).isoformat(timespec="milliseconds")
        print(f"{ts}\t{level}\tpid={os.getpid()}\t{msg}", file=sys.stderr, flush=True)
    except Exception:  # noqa: BLE001
        pass


def diag_warn(msg: str) -> None:
    """Write a WARN-level diagnostic line, bypassing Orca's debugLevel filter.

    Always writes to `diag_log_path()` (with rotation). Falls back to
    `sys.stderr` if the file write fails. Additionally calls
    `debug.print_message(LEVEL_WARNING, ...)` so operators running Orca
    with `--debug-file` see the message in the standard Orca channel.
    """
    text = f"{_LOG}: {msg}"
    if not _write_file("WARN", text):
        _write_stderr("WARN", text)
    try:
        # Best-effort echo to Orca's debug channel — dropped if debugLevel
        # filter is above WARNING (default in production), but cheap to try.
        from orca import debug as orca_debug  # noqa: PLC0415
        orca_debug.print_message(orca_debug.LEVEL_WARNING, text, True)
    except Exception:  # noqa: BLE001
        pass


def diag_info(msg: str) -> None:
    """Write an INFO-level diagnostic line."""
    text = f"{_LOG}: {msg}"
    if not _write_file("INFO", text):
        _write_stderr("INFO", text)
    try:
        from orca import debug as orca_debug  # noqa: PLC0415
        orca_debug.print_message(orca_debug.LEVEL_INFO, text, True)
    except Exception:  # noqa: BLE001
        pass
