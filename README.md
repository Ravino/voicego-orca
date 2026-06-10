# voicego-orca

An [Orca](https://orca.gnome.org/) speech-server plugin that routes the
screen reader's speech to [voicego](https://github.com/Ravino/voicego) — a subprocess-per-engine,
SSIP-compatible TTS server — while **falling back to speech-dispatcher
automatically** whenever voicego is unreachable.

## What it is

voicego-orca is a standalone Python package that registers a `voicego`
speech-server factory with Orca. When selected in Orca's preferences, the
plugin speaks through voicego over SSIP (via the `speechd` Python library);
when not selected — or when voicego is down — Orca keeps using
speech-dispatcher exactly as before.

This is **not** a speech-dispatcher replacement. voicego runs alongside
speech-dispatcher on its own socket; the plugin only changes where Orca's
speech goes, and never leaves the user in silence:

- **Catalog from voicego's X-verbs.** The Synthesizer dropdown is built
  from `X-ENGINES`; the Person dropdown is the (engine, language, voice)
  hierarchy from `X-LANGUAGES` + `X-VOICES`. A `default` entry leaves
  voicego on its own configured default engine.
- **Single shared connection.** One SSIP client is shared by every
  per-engine server; switching engines in Orca sends `SET OUTPUT_MODULE`
  rather than opening a second connection.
- **Safety fallback.** If voicego is unreachable at Orca startup, or its
  connection drops mid-session, the plugin rewrites Orca's settings to the
  speech-dispatcher factory and reloads speech, so Orca never goes silent.
  A transient Python error degrades the session in-memory only (no disk
  write); only a confirmed-unreachable probe rewrites settings.

## Requirements

- **Orca** ≥ 50 (the speech-server factory API this plugin implements)
- **python3-speechd** — the `speechd` SSIP client library
- **python3-gi** (PyGObject / GLib) — already a hard dependency of Orca
- **voicego ≥ v2.0.1** — the plugin relies on `HISTORY GET CLIENT_ID`
  (added in voicego v2.0.1) during the `speechd` `SSIPClient` handshake.
  Earlier v2 builds raise `IndexError` at connect time.

## Install

```sh
pip install --user -e .      # editable; or `pip install --user .`
voicego-orca enable          # register the plugin with Orca
orca --replace               # restart Orca to load it
```

`voicego-orca enable` edits `~/.local/share/orca/orca-customizations.py`
(Orca's startup hook) to append `voicego_orca` to Orca's
`SPEECH_FACTORY_MODULES`. It is idempotent, preserves any existing
content in that file, and writes a timestamped backup before any change.

Other subcommands:

```sh
voicego-orca status          # show whether the plugin is registered
voicego-orca disable         # unregister + flip Orca back to speech-dispatcher
voicego-orca enable --debug  # dry run: print the planned change, touch nothing
```

`voicego-orca disable` is a one-command, headless-safe escape hatch: it
removes the registration block **and** flips Orca's runtime dconf key
`speech-server-factory` to `speechdispatcherfactory`, so the running
session switches back to speech-dispatcher without a restart.

See [`docs/INSTALL.md`](docs/INSTALL.md) for the full flow, including the
voicego daemon and systemd unit.

## Configuration

By default the plugin connects to voicego at
`unix_socket:$XDG_RUNTIME_DIR/voicego/voicego.sock`
(i.e. `/run/user/<uid>/voicego/voicego.sock`), matching the
`voicegod.service` unit shipped with voicego.

Override the address with the **`VOICEGO_SOCKET`** environment variable
(a full speechd-style address, e.g. `unix_socket:/tmp/voicego.sock`). The
plugin sets `SPEECHD_ADDRESS` internally for the duration of the connect,
so it never disturbs a speech-dispatcher client's own address.

## Usage

After `voicego-orca enable` and `orca --replace`:

1. Open **Orca Preferences → Voice**.
2. In **Speech system**, pick `voicego` (it appears alongside
   `speechdispatcher`).
3. In **Synthesizer**, choose a voicego engine (espeak-ng, rhvoice, piper,
   classic espeak) or `default`.
4. In **Person**, pick a voice for the selected language.

Rate / pitch / volume hotkeys behave as they do with speech-dispatcher
(piper ignores pitch and volume by design — VITS bakes those into the
model). See [`docs/USAGE.md`](docs/USAGE.md).

## Safety / fallback behaviour

The plugin is built so a blind user is never stranded in silence:

- voicego unreachable at factory init → Orca falls back to
  speech-dispatcher before any server is offered.
- mid-session connection loss → bounded reconnect probe; if voicego stays
  down, settings are rewritten to speech-dispatcher and speech reloads
  live.
- a transient exception in an Orca-facing path → in-memory session degrade
  only, logged loudly to
  `~/.local/state/voicego-orca/diagnostic.log`; **no** disk rewrite. A
  fresh `orca` start is a clean slate.

If Orca is ever silent and the fallback did not fire, see
[`docs/TROUBLESHOOTING.md`](docs/TROUBLESHOOTING.md) for manual recovery.

## Docs

- [`docs/INSTALL.md`](docs/INSTALL.md) — voicego daemon + plugin install + Orca registration
- [`docs/USAGE.md`](docs/USAGE.md) — selecting voicego and a voice in Orca preferences
- [`docs/TROUBLESHOOTING.md`](docs/TROUBLESHOOTING.md) — fallback behaviour, recovery, known engine quirks

## License

AGPL-3.0-or-later. See [`LICENSE`](LICENSE).
