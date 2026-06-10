# Stall capture harness

Three scripts for the "per-engine stall under fast Orca navigation" bug.
All non-destructive by default; only `capture-quit.sh` is destructive and
clearly labelled.

## Prerequisites (all verified live on this host)

- `voicegod` running, pprof exposed on `127.0.0.1:6060` (already set in
  `~/.config/voicego/voicegod.toml`, line `pprof_addr = "localhost:6060"`)
- `speech-dispatcher` running on the user socket (it is — `spd-say` works)
- 3 engine subprocesses alive (`voicego-engine-espeak`,
  `voicego-engine-espeak-ng`, `voicego-engine-rhvoice` — `piper` is lazy and
  not spawned in this session)
- MATE desktop, X11 — `xdotool` available if you want keybinds, but the
  scripts are designed to be run directly from a terminal too

## Scripts

### `capture-light.sh` — primary, non-destructive

Run this **the moment you notice silence** while Orca is still on voicegod.
Does not kill anything, does not change dconf, does not change voicego.

Captures into `~/code/a11y-stack/voicego-orca/debug/stall-YYYYMMDD-HHMMSS/`:

- `A-goroutine-debug2.txt` + `B-goroutine-debug2.txt` — two pprof goroutine
  dumps ~3 s apart. Any goroutine whose stack didn't change between A and B
  is **stuck**.
- `A-heap.txt`, `A-mutex.txt`, `A-block.txt` — heap, mutex contention, block
  profiles (mutex/block require `runtime.SetMutexProfileFraction` /
  `SetBlockProfileRate` non-zero — may be empty if voicegod doesn't set them).
- `alsa-pcm-status.txt` — every `/proc/asound/.../sub*/status` content.
  The interesting field is `state:` — `XRUN`, `SUSPENDED`, `DISCONNECTED`
  are the bad-state suspects for the shared-sink hypothesis.
- `jack-lsp-*.txt` — JACK port graph (which ports voicegod is connected
  to; useful for the JACK sink path).
- `voicegod-threads.txt`, `voicegod-top-threads.txt`, `voicegod-fds.txt`,
  `voicegod-journal.log` + `voicegod-journal-tail.log`.
- `engine-subprocs.txt`, `engine-cpu.txt` — engine subprocess state and
  CPU. Stall-time CPU should be 0 % on all engines (no synth running).
- `AB-quickdiff.txt`, `A-counts.txt` — pre-computed analysis hints
  (count of triple workers, ALSA writer goroutines, sinkCache.getOrOpen
  callers parked).
- `CAPTURE.log` — what the script did.

Announces via `spd-say` (independent of voicego, so audible even when
voicego is silent): "Снимок один из двух начинаю" → "Снимок собран".

### `recover.sh` — get speech back, keep voicegod for next round

Run when you've had enough and want Orca on `speechdispatcherfactory` again
NOW. Edits `org.gnome.desktop.a11y.screen-reader/speech-server-factory`
(or falls back to `~/.local/share/orca/user-settings.conf`), then runs
`orca --replace`. Voicegod stays running.

Announces "Орка перезапущена на спд. Канал восстановлен" via spd-say.

### `capture-quit.sh` — DESTRUCTIVE last resort

Only if `capture-light.sh` cannot reach the pprof endpoint (i.e. the
HTTP server is wedged too). Sends `SIGQUIT` to voicegod, which dumps full
goroutine stacks to stderr (→ journal) and KILLS the process. systemd will
respawn it ~2 s later via `Restart=on-failure`, but you lose all connected
clients (Orca + spd-say helpers) until they reconnect.

Announces "Внимание. Capture quit убъёт voicegod через пять секунд. Ctrl C
прерывает", sleeps 5 s, then fires. Use Ctrl-C in the script's terminal to
abort.

## How to wire to a hotkey (MATE)

You're not required to — running from a terminal is fine. But if you want
one keypress:

```bash
# Open MATE Keyboard Shortcuts:
#   System → Preferences → Hardware → Keyboard Shortcuts → Custom
# Add three entries:
#   Name: capture stall   Command: bash /home/evgeniynekrasov/code/a11y-stack/voicego-orca/debug/harness/capture-light.sh   Key: F9 (or your choice)
#   Name: recover orca    Command: bash /home/evgeniynekrasov/code/a11y-stack/voicego-orca/debug/harness/recover.sh         Key: F10
#   Name: SIGQUIT dump    Command: bash /home/evgeniynekrasov/code/a11y-stack/voicego-orca/debug/harness/capture-quit.sh    Key: Ctrl+F9
```

Or via gsettings (CLI), if you prefer scripted setup — left to the owner
since key choice depends on what's already bound.

## Verifying the harness before the real run

Quick sanity (works without an actual stall):

```bash
~/code/a11y-stack/voicego-orca/debug/harness/capture-light.sh
```

This will spd-say "Снимок один из двух начинаю", produce a bundle dir with
the standard files (showing the current, healthy voicegod state), and
spd-say "Снимок собран".

Recovery script — only run when you actually need it (it switches Orca).
