# Installation

voicego-orca is the Orca side of the setup. It needs the voicego daemon
running and reachable on its socket; it does **not** modify or replace
speech-dispatcher.

## 1. Install and run voicego

Install voicego itself (see `voicego/docs/DEPLOYMENT.md`) and start its
user daemon so it listens on `/run/user/<uid>/voicego/voicego.sock`. The
shipped systemd user unit is a good starting point:

```sh
systemctl --user enable --now voicegod.service
```

(unit: `voicego/contrib/systemd/voicegod.service`). voicego must be
**≥ v2.0.1** — the plugin uses `HISTORY GET CLIENT_ID` during the SSIP
handshake, which earlier v2 builds do not answer.

## 2. Install the plugin

From this repository:

```sh
pip install --user -e .      # editable install; or `pip install --user .`
```

This installs the `voicego_orca` package and the `voicego-orca`
command-line tool. Runtime dependencies: `python3-speechd` and
`python3-gi` (the latter is already required by Orca).

## 3. Register the plugin with Orca

```sh
voicego-orca enable
orca --replace
```

`voicego-orca enable` appends `voicego_orca` to Orca's
`SPEECH_FACTORY_MODULES` by editing
`~/.local/share/orca/orca-customizations.py` (Orca's startup hook). It is
idempotent, preserves existing content in that file, and writes a
timestamped backup before any change. `orca --replace` restarts Orca so
it loads the plugin.

Verify the registration at any time:

```sh
voicego-orca status                 # "enabled" / "disabled"
voicego-orca enable --debug         # dry run — prints the plan, writes nothing
```

After this, Orca Preferences → Voice shows `voicego` in the **Speech
system** dropdown alongside `speechdispatcher`. See `docs/USAGE.md` for
selecting an engine and voice.

## Uninstalling

```sh
voicego-orca disable     # remove the registration block + flip Orca back to spd
```

`disable` removes the `voicego_orca` block from `orca-customizations.py`
**and** sets Orca's runtime dconf `speech-server-factory` to
`speechdispatcherfactory`, so the current session switches back to
speech-dispatcher without a restart — a headless-safe (no-DISPLAY)
escape hatch. Run `pip uninstall voicego-orca` afterwards to remove the
package.

speech-dispatcher is **not** modified at any point. If you never pick
voicego in Orca, the screen reader keeps using speech-dispatcher exactly
as before.
