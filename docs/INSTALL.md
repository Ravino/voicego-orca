# Installation

voicego-orca is the Orca side of the setup. It needs the voicego daemon
running and reachable on its socket; it does **not** modify or replace
speech-dispatcher.

## Quick install

1. The voicego daemon is running (`/run/user/<uid>/voicego.sock`).
2. Install and register the plugin:
   ```sh
   curl -fsSL https://raw.githubusercontent.com/Ravino/voicego-orca/main/install.sh | sh
   ```
   (From a checkout: `./install.sh`. Options: `--no-enable`,
   `--version TAG/REF`, `--uninstall`, `--help`.)
3. Restart Orca when convenient: `orca --replace`.

The plugin is a small Python package (`voicego_orca/`: factory, catalog,
fallback, diagnostics, settings and the `voicego-orca` CLI) — several modules,
not a single file. Orca is not patched; registration is a single hook file,
`~/.local/share/orca/orca-customizations.py`, edited idempotently with a
timestamped backup by `voicego-orca enable`. `install.sh` downloads the
source tarball for `main` (or `--version REF`) when piped, verifies
`python3-speechd`/`python3-gi`, installs with `pip install --user`, runs
`voicego-orca enable`, and never restarts Orca automatically.

Requirements for `install.sh`: POSIX sh, Python ≥ 3.10 with pip (plus `curl`
and `tar` for the remote path; the local checkout path needs neither).

## 1. Install and run voicego

Install voicego itself (see `voicego/docs/DEPLOYMENT.md`) and start its
user daemon so it listens on `/run/user/<uid>/voicego.sock` (the flat socket;
the nested `voicego/voicego.sock` can be selected with `VOICEGO_SOCKET`). The
shipped systemd user unit is a good starting point:

```sh
systemctl --user enable --now voicegod.service
```

(unit: `voicego/contrib/systemd/voicegod.service`). voicego must be
**≥ v2.0.1** — the plugin uses `HISTORY GET CLIENT_ID` during the SSIP
handshake, which earlier v2 builds do not answer.

## 2. Install the plugin

From this repository (or use `./install.sh`):

```sh
pip install --user .         # add --break-system-packages on PEP 668 distros
```

This installs the `voicego_orca` package and the `voicego-orca`
command-line tool. Runtime dependencies are distro packages:
`python3-speechd` and `python3-gi` (the latter is already required by Orca);
`install.sh` checks both before installing.

## 3. Register the plugin with Orca

```sh
voicego-orca enable
orca --replace
```

`voicego-orca enable` edits `~/.local/share/orca/orca-customizations.py`
(Orca's startup hook) to expose `voicego_orca` as `orca.voicego_orca` and
append it to Orca's factory list (`orca.settings.speechFactoryModules` on
Orca 48.x, `SPEECH_FACTORY_MODULES` on Orca ≥ 50). It selects
`voicego_orca` as the default factory unless `ORCA_VOICEGO_ORCA_DEFAULT=0`,
is idempotent, preserves existing content in that file, and writes a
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
./install.sh --uninstall # voicego-orca disable + pip uninstall voicego-orca
```

Or manually:

```sh
voicego-orca disable     # remove the registration block + flip Orca back to spd
```

`disable` removes the `voicego_orca` block from `orca-customizations.py`
**and** (on Orca ≥ 50 / dconf setups) sets Orca's runtime
`speech-server-factory` to `speechdispatcherfactory`, so the current
session switches back without a restart. On Orca 48.x, which uses the
JSON `user-settings.conf` backend and ships no `org.gnome.Orca.Speech`
schema, removing the block reverts to the factory already stored in
`user-settings.conf`. Run `pip uninstall voicego-orca` afterwards to
remove the package.

speech-dispatcher is **not** modified at any point. If you never pick
voicego in Orca, the screen reader keeps using speech-dispatcher exactly
as before.
