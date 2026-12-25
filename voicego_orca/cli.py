# SPDX-License-Identifier: AGPL-3.0-or-later
"""voicego-orca install/uninstall CLI.

The proper install path for voicego-orca: Orca exposes a customizations
hook at `~/.local/share/orca/orca-customizations.py` that it executes at
startup. Modifying `speech_manager.SPEECH_FACTORY_MODULES` from there
makes Orca surface voicego_orca in its dropdown AND lets the loader pick
it up — no dconf hack, no upstream Orca patch.

Surface:

  voicego-orca enable   [--debug]    Register voicego_orca with Orca
  voicego-orca disable  [--debug]    Unregister voicego_orca
  voicego-orca status                Show current registration state

`--debug` is a dry-run mode: shows the file path, current state, backup
that would be created, and the action that would be taken — without
touching disk. Owner-critical (blind user verification before changes).

Invariants:
  - **Preserves** existing content in orca-customizations.py. The block
    is fenced between markers; only the fenced block is modified.
  - **Backup before write.** Timestamped sibling backup, never
    overwritten if the timestamp collides (suffix added).
  - **Idempotent.** Running enable twice does NOT duplicate the block;
    running disable on a not-enabled state is a clean no-op.
  - **No dependence on Orca being installed** — the CLI only touches a
    plain text file; importing orca is the loader's job at Orca startup.
"""

from __future__ import annotations

import argparse
import os
import sys
from datetime import datetime
from pathlib import Path


def _default_customizations_path() -> Path:
    data_home = os.environ.get("XDG_DATA_HOME") or str(
        Path.home() / ".local" / "share"
    )
    return Path(data_home) / "orca" / "orca-customizations.py"


ORCA_CUSTOMIZATIONS = _default_customizations_path()

BEGIN_MARKER = (
    "# === voicego-orca registration begin "
    "(managed by `voicego-orca enable/disable`) ==="
)
END_MARKER = "# === voicego-orca registration end ==="


def _package_root() -> Path:
    """The directory that must be on sys.path to import voicego_orca."""
    return Path(__file__).resolve().parent.parent


def _registration_block() -> str:
    root = str(_package_root())
    return f"""{BEGIN_MARKER}
# Auto-added by voicego-orca. Do not edit between markers.
# Orca 48.x imports speech factories as `orca.<module>` and reads
# `orca.settings.speechFactoryModules`; Orca >= 50 reads
# `orca.speech_manager.SPEECH_FACTORY_MODULES`. Register both ways and
# expose the package on sys.path so a source checkout works without pip.
import importlib as _importlib
import os as _os
import sys as _sys

_root = {root!r}
if _root not in _sys.path:
    _sys.path.insert(0, _root)

try:
    _voicego_orca = _importlib.import_module("voicego_orca")
    import orca as _orca
    _sys.modules["orca.voicego_orca"] = _voicego_orca
    setattr(_orca, "voicego_orca", _voicego_orca)
    try:
        from orca import settings as _orca_settings
        if "voicego_orca" not in _orca_settings.speechFactoryModules:
            _orca_settings.speechFactoryModules.append("voicego_orca")
    except Exception:
        pass
    try:
        from orca import speech_manager as _speech_manager
        if "voicego_orca" not in _speech_manager.SPEECH_FACTORY_MODULES:
            _speech_manager.SPEECH_FACTORY_MODULES.append("voicego_orca")
    except Exception:
        pass
    try:
        from orca import settings as _orca_settings
        _default = _os.environ.get("ORCA_VOICEGO_ORCA_DEFAULT", "1").strip().lower()
        if _default not in ("0", "false", "no", "off"):
            _orca_settings.speechServerFactory = "voicego_orca"
    except Exception:
        pass
except Exception:
    pass
{END_MARKER}
"""


# Kept for backwards compatibility with external scripts that imported
# the constant; new code uses _registration_block() (embeds the checkout
# path computed at call time).
REGISTRATION_BLOCK = _registration_block()


def _timestamp() -> str:
    return datetime.now().strftime("%Y%m%d-%H%M%S")


def _backup_path(path: Path) -> Path:
    """Timestamped sibling backup. Collision-safe — appends a numeric
    suffix if the timestamped path already exists (sub-second rate)."""
    base = path.with_suffix(f".py.bak.before-voicego-orca-{_timestamp()}")
    if not base.exists():
        return base
    i = 1
    while True:
        candidate = base.with_name(f"{base.name}.{i}")
        if not candidate.exists():
            return candidate
        i += 1


def _has_block(content: str) -> bool:
    return BEGIN_MARKER in content and END_MARKER in content


def _remove_block(content: str) -> str:
    """Strip the fenced voicego-orca block from `content`, preserving
    everything else verbatim. Removes both marker lines and every line
    between them. Lines outside the block keep their original whitespace
    and line endings."""
    if not _has_block(content):
        return content
    lines = content.splitlines(keepends=True)
    in_block = False
    out: list[str] = []
    for line in lines:
        if BEGIN_MARKER in line:
            in_block = True
            continue
        if END_MARKER in line:
            in_block = False
            continue
        if not in_block:
            out.append(line)
    return "".join(out)


def _read_existing(path: Path) -> str:
    if not path.exists():
        return ""
    return path.read_text(encoding="utf-8")


def _planned_after_enable(existing: str) -> str:
    """Return the post-enable file content for an `existing` snapshot.

    Idempotent — if the block is already present, returns `existing`
    unchanged."""
    if _has_block(existing):
        return existing
    block = _registration_block()
    if existing.strip():
        # Preserve existing content; separate with a blank line.
        return existing.rstrip() + "\n\n" + block
    return block


def _planned_after_disable(existing: str) -> str:
    """Return the post-disable file content for an `existing` snapshot.

    Returns the empty string if the file would be empty after removing
    the block — caller deletes the file in that case."""
    stripped = _remove_block(existing).rstrip()
    if not stripped:
        return ""
    return stripped + "\n"


# --------------------------------------------------------------------
# enable / disable / status
# --------------------------------------------------------------------

def enable(*, dry_run: bool = False) -> int:
    path = ORCA_CUSTOMIZATIONS
    existing = _read_existing(path)
    has = _has_block(existing)
    backup = _backup_path(path) if path.exists() else None

    if dry_run:
        print("DRY RUN: voicego-orca enable", file=sys.stderr)
        print(f"  file:    {path}", file=sys.stderr)
        if path.exists():
            print(f"  exists:  yes ({len(existing)} bytes)", file=sys.stderr)
        else:
            print("  exists:  no", file=sys.stderr)
        print(
            f"  block:   {'already present (idempotent no-op)' if has else 'not present'}",
            file=sys.stderr,
        )
        print(
            f"  backup:  {backup if backup else '(none — file does not exist)'}",
            file=sys.stderr,
        )
        if has:
            print("  action:  no-op (already enabled)", file=sys.stderr)
        elif existing.strip():
            print(
                f"  action:  append registration block "
                f"(preserves existing {len(existing)} bytes)",
                file=sys.stderr,
            )
        else:
            print(
                "  action:  create file with registration block",
                file=sys.stderr,
            )
        print("", file=sys.stderr)
        print("Run without --debug to apply.", file=sys.stderr)
        return 0

    if has:
        print(f"voicego-orca already enabled in {path}", file=sys.stderr)
        return 0

    path.parent.mkdir(parents=True, exist_ok=True)
    if backup is not None:
        backup.write_text(existing, encoding="utf-8")
        print(f"backup: {backup}", file=sys.stderr)

    after = _planned_after_enable(existing)
    path.write_text(after, encoding="utf-8")
    print(f"voicego-orca enabled in {path}", file=sys.stderr)
    print("Run: orca --replace", file=sys.stderr)
    return 0


def _write_dconf_to_spd_with_summary(*, dry_run: bool) -> tuple[bool, str]:
    """Flip the runtime dconf key
    `/org/gnome/orca/default/speech/speech-server-factory` to
    `speechdispatcherfactory`. Returns (ok, summary_for_user).

    On `dry_run=True` we read the current value and report what would
    change, without touching dconf. On a real run we set the key and
    verify the read-back.

    Required to make `voicego-orca disable` a ONE-COMMAND headless
    escape hatch: without the dconf flip the running Orca session's
    next refresh_speech still reads the previous (voicego_orca) factory
    from dconf and the user stays stuck. With the flip, refresh_speech
    picks up speechdispatcherfactory in the same session.

    Same Gio.Settings path as fallback._rewrite_orca_dconf_to_spd; kept
    inline (not imported) so the CLI's only runtime dependency outside
    stdlib is python3-gi, which is already a hard dep for Orca itself.
    """
    try:
        import gi
        gi.require_version("Gio", "2.0")
        from gi.repository import Gio
    except Exception as e:  # noqa: BLE001
        return False, f"  dconf:   (gi import failed: {e})"

    try:
        schema = None
        for d in (
            os.path.expanduser("~/.local/share/glib-2.0/schemas"),
            "/usr/share/glib-2.0/schemas",
        ):
            if not os.path.isdir(d):
                continue
            try:
                source = Gio.SettingsSchemaSource.new_from_directory(
                    d, Gio.SettingsSchemaSource.get_default(), False
                )
                schema = source.lookup("org.gnome.Orca.Speech", True)
                if schema is not None:
                    break
            except Exception:  # noqa: BLE001
                continue
        if schema is None:
            try:
                src = Gio.SettingsSchemaSource.get_default()
                if src is not None:
                    schema = src.lookup("org.gnome.Orca.Speech", True)
            except Exception:  # noqa: BLE001
                pass
        if schema is None:
            # Orca 48 uses the JSON backend (user-settings.conf) and ships no
            # org.gnome.Orca.Speech GSettings schema; nothing to flip.
            return True, (
                "  dconf:   org.gnome.Orca.Speech schema not registered "
                "(Orca 48 JSON settings; no dconf change needed)"
            )
        settings = Gio.Settings.new_full(
            schema, None, "/org/gnome/orca/default/speech/"
        )
        cur = settings.get_string("speech-server-factory")
        if dry_run:
            target = "speechdispatcherfactory"
            if cur == target:
                return True, f"  dconf:   already {target!r} (no change)"
            return True, (
                f"  dconf:   would set speech-server-factory: "
                f"{cur!r} → {target!r}"
            )
        settings.set_string("speech-server-factory",
                            "speechdispatcherfactory")
        Gio.Settings.sync()
        actual = settings.get_string("speech-server-factory")
        if actual != "speechdispatcherfactory":
            return False, (
                f"  dconf:   verify failed (got {actual!r})"
            )
        return True, (
            f"  dconf:   speech-server-factory set to "
            f"'speechdispatcherfactory' (was {cur!r})"
        )
    except Exception as e:  # noqa: BLE001
        return False, f"  dconf:   write failed ({e})"


def disable(*, dry_run: bool = False) -> int:
    """Remove the voicego-orca registration block from
    orca-customizations.py AND flip the runtime dconf key
    `org.gnome.Orca.Speech.speech-server-factory` to
    `speechdispatcherfactory`. With both halves done, a single
    `voicego-orca disable` (over SSH, no DISPLAY) is a complete
    headless escape hatch.
    """
    path = ORCA_CUSTOMIZATIONS
    dconf_ok, dconf_summary = _write_dconf_to_spd_with_summary(
        dry_run=dry_run
    )

    if not path.exists():
        if dry_run:
            print("DRY RUN: voicego-orca disable", file=sys.stderr)
            print(f"  file:    {path}", file=sys.stderr)
            print("  exists:  no", file=sys.stderr)
            print("  action:  no-op (nothing to disable)", file=sys.stderr)
            print(dconf_summary, file=sys.stderr)
            return 0
        print(
            "voicego-orca not enabled "
            f"({path} does not exist — nothing to disable)",
            file=sys.stderr,
        )
        print(dconf_summary, file=sys.stderr)
        return 0 if dconf_ok else 1

    existing = _read_existing(path)
    has = _has_block(existing)

    if not has:
        if dry_run:
            print("DRY RUN: voicego-orca disable", file=sys.stderr)
            print(f"  file:    {path}", file=sys.stderr)
            print(f"  exists:  yes ({len(existing)} bytes)", file=sys.stderr)
            print("  block:   not present", file=sys.stderr)
            print(
                "  action:  no-op (block not in file — nothing to remove)",
                file=sys.stderr,
            )
            print(dconf_summary, file=sys.stderr)
            return 0
        print(
            f"voicego-orca not enabled "
            f"(no block in {path} — nothing to disable)",
            file=sys.stderr,
        )
        print(dconf_summary, file=sys.stderr)
        return 0 if dconf_ok else 1

    after = _planned_after_disable(existing)
    backup = _backup_path(path)

    if dry_run:
        print("DRY RUN: voicego-orca disable", file=sys.stderr)
        print(f"  file:    {path}", file=sys.stderr)
        print(f"  exists:  yes ({len(existing)} bytes)", file=sys.stderr)
        print("  block:   present", file=sys.stderr)
        print(f"  backup:  {backup}", file=sys.stderr)
        if after:
            print(
                f"  action:  remove block "
                f"(preserve other content, {len(after)} bytes remain)",
                file=sys.stderr,
            )
        else:
            print(
                "  action:  remove block "
                "(file becomes empty — will be deleted)",
                file=sys.stderr,
            )
        print(dconf_summary, file=sys.stderr)
        print("", file=sys.stderr)
        print("Run without --debug to apply.", file=sys.stderr)
        return 0

    backup.write_text(existing, encoding="utf-8")
    print(f"backup: {backup}", file=sys.stderr)

    if after:
        path.write_text(after, encoding="utf-8")
        print(
            f"voicego-orca disabled in {path} "
            "(removed block; preserved other content)",
            file=sys.stderr,
        )
    else:
        path.unlink()
        print(
            f"voicego-orca disabled "
            f"(removed block; {path} became empty and was deleted)",
            file=sys.stderr,
        )
    print(dconf_summary, file=sys.stderr)
    if dconf_ok:
        print(
            "Current Orca session: refresh_speech will read dconf and "
            "switch to speech-dispatcher. No restart needed.",
            file=sys.stderr,
        )
    else:
        print(
            "WARNING: orca-customizations.py block removed but dconf "
            "write failed; the current Orca session may still load "
            "voicego_orca until you also set "
            "/org/gnome/orca/default/speech/speech-server-factory to "
            "'speechdispatcherfactory' manually (gsettings or dconf).",
            file=sys.stderr,
        )
    return 0 if dconf_ok else 1


def status() -> int:
    path = ORCA_CUSTOMIZATIONS
    if not path.exists():
        print(f"disabled — {path} does not exist")
        return 0
    existing = _read_existing(path)
    if _has_block(existing):
        print(f"enabled — block present in {path}")
        return 0
    print(f"disabled — no voicego-orca block in {path}")
    return 0


# --------------------------------------------------------------------
# main / argparse
# --------------------------------------------------------------------

def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(
        prog="voicego-orca",
        description=(
            "Install or uninstall voicego-orca into Orca's customizations "
            "hook. Edits ~/.local/share/orca/orca-customizations.py to "
            "register voicego_orca as a speech-server factory."
        ),
    )
    sub = parser.add_subparsers(dest="cmd", required=True)

    enable_p = sub.add_parser(
        "enable", help="Register voicego_orca with Orca (idempotent)"
    )
    enable_p.add_argument(
        "--debug",
        action="store_true",
        help="Dry run — show what would happen without writing to disk",
    )

    disable_p = sub.add_parser(
        "disable", help="Unregister voicego_orca from Orca (idempotent)"
    )
    disable_p.add_argument(
        "--debug",
        action="store_true",
        help="Dry run — show what would happen without writing to disk",
    )

    sub.add_parser("status", help="Show current registration state")

    args = parser.parse_args(argv)
    if args.cmd == "enable":
        return enable(dry_run=args.debug)
    if args.cmd == "disable":
        return disable(dry_run=args.debug)
    if args.cmd == "status":
        return status()
    return 1  # pragma: no cover — argparse `required=True` blocks this


if __name__ == "__main__":
    sys.exit(main())
