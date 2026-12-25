# Usage

Once the plugin is installed and registered (`voicego-orca enable`, then
`orca --replace` — see `docs/INSTALL.md`), you select voicego from Orca's
own preferences. No extra configuration files are involved.

## Selecting voicego in Orca

1. Open **Orca Preferences → Voice** (Orca menu, or `Orca` + `Space`).
2. **Speech system** — choose `voicego`. It appears alongside
   `speechdispatcher`; picking it routes Orca's speech through voicego.
3. **Synthesizer** — lists voicego's engines (espeak-ng, rhvoice, piper,
   classic espeak), populated live from voicego's `X-ENGINES` SSIP verb.
   A `default` entry leaves voicego on its own configured default engine.
4. **Person** — the (language, voice) choices for the selected engine,
   from `X-LANGUAGES` + `X-VOICES`.

## Speech controls

Rate / pitch / volume — both the Preferences sliders and the live Orca
hotkeys — behave the same as with speech-dispatcher, with one engine
caveat: **piper ignores pitch and volume by design** (its VITS model
bakes timbre into the weights; per-utterance pitch/volume are not part of
its API). voicego logs one warning per knob per process, then stays
silent. Pick a different engine if you need fine-grained pitch/volume
control.

## Pointing at a non-default voicego socket

By default the plugin connects to
`unix_socket:$XDG_RUNTIME_DIR/voicego.sock`. To use a different socket,
set the **`VOICEGO_SOCKET`** environment variable (a raw path or full
speechd-style address) before launching Orca, e.g.:

```sh
VOICEGO_SOCKET=unix_socket:/tmp/voicego.sock orca --replace
```

## Switching back to speech-dispatcher

Either pick `speechdispatcher` again under **Speech system**, or run
`voicego-orca disable` (see `docs/INSTALL.md`) for a headless-safe switch
that takes effect in the running session. If voicego goes down on its
own, the plugin switches you back automatically — see
`docs/TROUBLESHOOTING.md`.
