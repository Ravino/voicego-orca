#!/usr/bin/env bash
# recover.sh — switch Orca back to speech-dispatcher factory and restart Orca.
#
# Owner runs this if the stall is unbearable and they need their screen
# reader back NOW. Reverts dconf to the spd factory + restarts Orca.
# voicegod itself is NOT touched — it stays running for the next debug round.
#
# Independent audio channel for confirmation: spd-say (it talks via the
# speechdispatcherfactory that this script restores, so the owner hears it
# the moment recovery completes).

set -u
HARNESS_DIR="$(cd "$(dirname "$0")" && pwd)"
source "$HARNESS_DIR/lib-common.sh"

echo "=== recover.sh @ $(ts) ==="
spd_important "Восстановление. Возвращаю орка на спд."

# 1. Set Orca's speech-server-factory back to speechdispatcherfactory.
#    Use gsettings (MATE/Gnome) — dconf-cli may not be installed.
CURRENT=$(gsettings get org.gnome.desktop.a11y.applications screen-reader-enabled 2>/dev/null || echo "?")
echo "screen-reader-enabled: $CURRENT"

# The speech-server-factory key lives in Orca's own gsettings schema
# (org.gnome.desktop.a11y.screen-reader), not in apps. Some Debian/MATE
# setups expose it; otherwise Orca reads it from ~/.local/share/orca/user-settings.conf.
# Best path: Python Gio (always present where Orca runs).
python3 - <<'PYEOF'
import sys
try:
    from gi.repository import Gio
    schema_id = "org.gnome.desktop.a11y.screen-reader"
    try:
        s = Gio.Settings.new(schema_id)
        before = s.get_string("speech-server-factory")
        if before != "speechdispatcherfactory":
            s.set_string("speech-server-factory", "speechdispatcherfactory")
            print(f"set speech-server-factory: {before} -> speechdispatcherfactory")
        else:
            print(f"speech-server-factory already speechdispatcherfactory")
    except Exception as e:
        print(f"WARN: gsettings schema {schema_id} not found ({e}); editing ~/.local/share/orca/user-settings.conf instead", file=sys.stderr)
        # Fallback: rewrite user-settings.conf if it has a 'speechServerFactory' key.
        import json, pathlib, shutil
        cfg = pathlib.Path.home() / ".local/share/orca/user-settings.conf"
        if cfg.exists():
            shutil.copy(cfg, str(cfg) + f".bak-{__import__('time').strftime('%Y%m%d-%H%M%S')}")
            data = json.loads(cfg.read_text())
            gen = data.get("general", {})
            if gen.get("speechServerFactory") != "speechdispatcherfactory":
                gen["speechServerFactory"] = "speechdispatcherfactory"
                data["general"] = gen
                cfg.write_text(json.dumps(data, indent=2))
                print("user-settings.conf rewritten")
            else:
                print("user-settings.conf already speechdispatcherfactory")
except ImportError:
    print("WARN: PyGObject (gi) not available — manual dconf edit required", file=sys.stderr)
    sys.exit(2)
PYEOF

# 2. Restart Orca: --replace tells Orca to terminate the current instance
#    and start fresh, picking up the dconf change.
echo "--- restarting Orca ---"
# Send orca to background; it daemonizes itself.
nohup orca --replace >/dev/null 2>&1 &
disown 2>/dev/null || true
sleep 2

# 3. Confirm via spd-say (which goes through the restored spd path).
spd_important "Орка перезапущена на спд. Канал восстановлен."

echo
echo "=== recover.sh done ==="
echo "Voicegod is still running (PID $(voicegod_pid)). Use capture-light.sh on the next stall."
