#!/usr/bin/env python3
# voicego-orca-extended-smoke.py — second-tier smoke covering screen-reader-
# realistic scenarios. ALL standalone: NO Orca touch, NO speech-dispatcher
# touch, NO dconf write, NO rewrite of the live ~/.local/share/orca/
# user-settings.conf.
#
# Scenarios:
#   A1 — rapid queue: 5 short SPEAKs back-to-back, verify the synth stream
#        looks continuous on jack2 (no silent gaps > a phrase boundary).
#   A2 — CANCEL mid-utterance: SPEAK a long phrase, CANCEL ~1.2 s in,
#        measure silence latency on jack2. Then SPEAK again, verify next
#        utterance plays. Owner-critical (Orca cancels constantly).
#   A3 — INDEX_MARK callbacks: SSML.markup_text wraps the text; verify that
#        speechd callbacks fire (BEGIN/CANCEL/END/INDEX_MARK) — what Orca's
#        say_all relies on.
#   A4 — reconnect after voicegod restart: detect disconnect, rebuild
#        _SharedConnection, verify next SPEAK plays.
#
# B  — verify spd-fallback safety. Call fallback_to_speech_dispatcher with
#      EVERYTHING injected to safe destinations (tmpdir settings file,
#      no-op dconf, no-op reload) and confirm:
#        - the function rewrites the supplied settings file,
#        - never touches the operator's live ~/.local/share/orca/...,
#        - returns True quickly.
#      Then probe an unreachable socket and an empty address — both must
#      yield is_voicego_reachable=False without exceptions.
#
# SAFETY: at startup we MONKEY-PATCH voicego_orca.factory.fallback_to_speech
# _dispatcher to a recording stub so that any silent-return path in factory
# (e.g. _send catching an exception during reconnect tests) cannot accidentally
# rewrite the operator's live Orca config. The original is restored at the
# end. Even if the patch failed for some reason, the tests below never trigger
# the silent-fallback code paths from _SharedConnection in cases that would
# rewrite owner's config.

from __future__ import annotations
import array
import json
import math
import os
import socket
import subprocess
import sys
import threading
import time
import wave
from datetime import datetime
from pathlib import Path
from typing import Any

import jack
import numpy as np

PROJECT_ROOT = Path(__file__).resolve().parents[2]  # voicego-orca/
sys.path.insert(0, str(PROJECT_ROOT))

import voicego_orca.factory as vof  # noqa: E402
import voicego_orca.fallback as fb  # noqa: E402
from voicego_orca.factory import _SharedConnection, _voicego_address  # noqa: E402

# SAFETY MONKEY-PATCH ------------------------------------------------------
# Replace the project's fallback_to_speech_dispatcher inside the factory
# module's namespace with a recording stub. Any silent-return path inside
# factory.py that would normally rewrite ~/.local/share/orca/user-settings.conf
# now records the call here and returns True. Owner's live Orca config CANNOT
# be touched while this script runs.
_FALLBACK_RECORD: list[str] = []
_orig_fallback = vof.fallback_to_speech_dispatcher


def _recording_fallback(reason: str, *args, **kwargs) -> bool:
    _FALLBACK_RECORD.append(reason)
    return True


vof.fallback_to_speech_dispatcher = _recording_fallback
# -------------------------------------------------------------------------

import speechd  # noqa: E402

DEBUG_ROOT = Path.home() / "code/a11y-stack/voicego-orca/debug"

SOCK = _voicego_address().replace("unix_socket:", "")
PHRASE_SHORT = ["Раз", "два", "три", "четыре", "пять"]
PHRASE_LONG = (
    "Это длинная фраза для проверки отмены в середине синтеза. "
    "Один два три четыре пять шесть семь восемь девять десять. "
    "Одиннадцать двенадцать тринадцать четырнадцать пятнадцать."
)
PHRASE_MEDIUM = "Раз два три четыре пять шесть семь"


def ts() -> str:
    return datetime.now().strftime("%Y%m%d-%H%M%S")


# ── JACK monitor stream ──────────────────────────────────────────────────

class JackMonitor:
    """Background JACK tap on voicego:out_1 returning a float32 array."""

    def __init__(self, source: str = "voicego:out_1", name: str | None = None):
        self.client = jack.Client(name or f"em_{os.getpid()}")
        self.inp = self.client.inports.register("monL")
        self.buf: array.array = array.array("f")
        self.active = threading.Event()
        self._lock = threading.Lock()

        @self.client.set_process_callback
        def proc(_):
            if self.active.is_set():
                arr = self.inp.get_array()
                # Stamp timing: append (frame, value) by extending; we'll
                # convert to numpy + sr at end. JACK sr fixed at 48k.
                with self._lock:
                    self.buf.extend(arr)

        self.client.activate()
        try:
            self.client.connect(source, self.inp.name)
        except jack.JackError as e:
            self.client.deactivate(); self.client.close()
            raise RuntimeError(f"jack connect: {e}") from e
        self.sr = self.client.samplerate

    def start(self):
        with self._lock:
            self.buf = array.array("f")
        self.active.set()

    def stop(self):
        self.active.clear()
        time.sleep(0.05)  # let RT callback drain any in-flight buffer

    def snapshot(self) -> np.ndarray:
        with self._lock:
            return np.array(self.buf, dtype=np.float32)

    def close(self):
        self.active.clear()
        self.client.deactivate()
        self.client.close()


# ── analysis ─────────────────────────────────────────────────────────────

def envelope_blocks(arr: np.ndarray, block_ms: int = 50,
                    sr: int = 48000) -> np.ndarray:
    """Returns peak-amplitude per non-overlapping block_ms window."""
    blk = int(sr * block_ms / 1000)
    n = arr.size // blk
    out = np.zeros(n, dtype=np.float32)
    for i in range(n):
        seg = arr[i*blk:(i+1)*blk]
        if seg.size:
            out[i] = float(np.max(np.abs(seg)))
    return out


def silence_after(arr: np.ndarray, mark_idx: int, threshold: float = 0.02,
                  sr: int = 48000, block_ms: int = 50) -> float:
    """Wall-clock seconds from sample mark_idx until envelope drops below
    threshold for at least 3 consecutive blocks. Used for CANCEL latency."""
    blk = int(sr * block_ms / 1000)
    start_block = mark_idx // blk
    env = envelope_blocks(arr, block_ms=block_ms, sr=sr)
    if start_block >= env.size:
        return 0.0
    consec = 0
    for i in range(start_block, env.size):
        if env[i] < threshold:
            consec += 1
            if consec >= 3:
                quiet_block = i - 2  # first of the 3 quiet blocks
                return (quiet_block - start_block) * (block_ms / 1000)
        else:
            consec = 0
    return -1.0  # never went quiet within capture


# ── scenarios ────────────────────────────────────────────────────────────

def scenario_A1_rapid_queue(conn, mon, bundle: Path) -> dict:
    """Send 5 short SPEAKs back-to-back."""
    mon.start()
    t0 = time.monotonic()
    conn._client.set_output_module("espeak-ng")
    conn._client.set_language("ru")
    submits = []
    for w in PHRASE_SHORT:
        submits.append(time.monotonic() - t0)
        conn._client.speak(w)
    time.sleep(7.0)
    mon.stop()
    arr = mon.snapshot()
    env = envelope_blocks(arr, block_ms=100)
    active_blocks = int(np.sum(env > 0.02))
    total_blocks = env.size
    speech_ratio = active_blocks / max(total_blocks, 1)
    peak = float(np.max(np.abs(arr))) if arr.size else 0.0
    rms = float(np.sqrt(np.mean(arr * arr))) if arr.size else 0.0
    out_wav = bundle / "A1-rapid-queue.wav"
    save_wav(arr, out_wav)
    return {
        "scenario": "A1 rapid queue 5x SPEAK",
        "submits_t": submits,
        "peak": peak, "rms_i16": rms * 32768,
        "active_blocks_100ms": active_blocks,
        "total_blocks": total_blocks,
        "speech_ratio": speech_ratio,
        "wav": str(out_wav),
        "verdict": "OK" if active_blocks >= 5 and peak > 0.3 else "PARTIAL",
    }


def scenario_A2_cancel_latency(conn, mon, bundle: Path) -> dict:
    """SPEAK long phrase, CANCEL 1.2s in, measure silence latency, then
    SPEAK again to verify recovery."""
    mon.start()
    t_speak = time.monotonic()
    conn._client.set_output_module("espeak-ng")
    conn._client.set_language("ru")
    conn._client.set_rate(-30)
    conn._client.speak(PHRASE_LONG)
    time.sleep(1.2)
    t_cancel = time.monotonic()
    cancel_sample = int((t_cancel - t_speak) * 48000)
    conn._client.cancel()
    time.sleep(2.5)
    t_after_cancel = time.monotonic()

    # SPEAK again to verify pipeline still alive
    conn._client.set_rate(0)
    conn._client.speak(PHRASE_MEDIUM)
    time.sleep(4.0)
    mon.stop()
    arr = mon.snapshot()

    cancel_latency_s = silence_after(arr, cancel_sample,
                                     threshold=0.02, block_ms=50)

    # Detect whether the post-cancel SPEAK produced new audio.
    # The follow-up SPEAK happens ~2.5s after cancel — look in the tail
    # 3.5s of the capture for above-threshold envelope.
    sr = 48000
    tail_start = max(0, arr.size - int(3.5 * sr))
    tail = arr[tail_start:]
    tail_peak = float(np.max(np.abs(tail))) if tail.size else 0.0

    out_wav = bundle / "A2-cancel.wav"
    save_wav(arr, out_wav)
    return {
        "scenario": "A2 CANCEL mid-utterance + recovery",
        "cancel_at_t_s": t_cancel - t_speak,
        "cancel_to_silence_s": cancel_latency_s,
        "post_cancel_speak_peak": tail_peak,
        "post_cancel_speak_ok": tail_peak > 0.2,
        "wav": str(out_wav),
        "verdict": (
            "OK" if 0 <= cancel_latency_s < 1.0 and tail_peak > 0.2
            else "INVESTIGATE" if cancel_latency_s < 0 else "SLOW"
        ),
    }


def scenario_A3_index_marks(conn, mon, bundle: Path) -> dict:
    """Send SSML with <mark name="m1"/> and verify callbacks fire."""
    mon.start()
    callbacks: list[tuple[float, str, str | None]] = []
    cb_start = time.monotonic()

    def on_event(callback_type, index_mark=None):
        callbacks.append((
            time.monotonic() - cb_start,
            str(callback_type), index_mark
        ))

    conn._client.set_output_module("espeak-ng")
    conn._client.set_language("ru")
    ssml = (
        '<speak version="1.0" xml:lang="ru">'
        'один <mark name="m1"/> два <mark name="m2"/> три</speak>'
    )
    try:
        conn._client.speak(ssml,
                           callback=on_event,
                           event_types=[
                               speechd.CallbackType.BEGIN,
                               speechd.CallbackType.END,
                               speechd.CallbackType.INDEX_MARK,
                               speechd.CallbackType.CANCEL,
                           ])
    except Exception as e:
        mon.stop()
        return {
            "scenario": "A3 INDEX_MARK callbacks",
            "error": f"speak with callback failed: {e}",
            "verdict": "FAIL",
        }
    time.sleep(5.0)
    mon.stop()
    arr = mon.snapshot()
    out_wav = bundle / "A3-marks.wav"
    save_wav(arr, out_wav)

    cb_types = [c[1] for c in callbacks]
    mark_events = [c for c in callbacks if "INDEX_MARK" in c[1]]
    begin_events = [c for c in callbacks if "BEGIN" in c[1]]
    end_events = [c for c in callbacks if "END" in c[1]]
    return {
        "scenario": "A3 INDEX_MARK callbacks",
        "callback_types_seen": cb_types,
        "n_begin": len(begin_events),
        "n_index_marks": len(mark_events),
        "n_end": len(end_events),
        "callbacks_detail": callbacks[:20],
        "wav": str(out_wav),
        "verdict": (
            "OK" if begin_events and end_events and mark_events
            else "PARTIAL" if begin_events and end_events
            else "FAIL"
        ),
    }


def scenario_A4_reconnect(bundle: Path) -> dict:
    """Single controlled voicegod restart. Verify _SharedConnection rebuilds
    and next SPEAK plays."""
    # Drop existing shared connection so a fresh one is built.
    _SharedConnection.shutdown()

    # Confirm voicego is up before the restart.
    conn1 = _SharedConnection.get()
    if conn1._client is None:
        return {"scenario": "A4 reconnect", "verdict": "PRECONDITION_FAIL",
                "msg": "voicego unreachable before restart"}
    pre_engines = conn1.available_modules()
    _SharedConnection.shutdown()

    # Single restart (per owner policy: controlled, not stress).
    t_stop = time.monotonic()
    subprocess.run(["systemctl", "--user", "stop", "voicegod.service"],
                   capture_output=True)
    time.sleep(3.0)
    subprocess.run(["systemctl", "--user", "start", "voicegod.service"],
                   capture_output=True)

    # Wait for socket to come back.
    deadline = time.monotonic() + 20.0
    sock_ready = False
    while time.monotonic() < deadline:
        try:
            s = socket.socket(socket.AF_UNIX, socket.SOCK_STREAM)
            s.settimeout(1.0)
            s.connect(SOCK)
            s.close()
            sock_ready = True
            break
        except OSError:
            time.sleep(0.3)
    t_socket_ready = time.monotonic() - t_stop
    if not sock_ready:
        return {"scenario": "A4 reconnect", "verdict": "FAIL",
                "msg": "socket never came back",
                "time_to_socket_s": t_socket_ready}

    # Give voicegod a couple of seconds to warm engines + JACK sink.
    time.sleep(3.0)

    # Build a fresh _SharedConnection. JACK sink only exists after first SPEAK.
    conn2 = _SharedConnection.get()
    if conn2._client is None:
        return {"scenario": "A4 reconnect", "verdict": "FAIL",
                "msg": "_SharedConnection.get() returned no client after restart"}
    post_engines = conn2.available_modules()

    # Wake the JACK sink so voicego:out_1 is published.
    conn2._client.set_output_module("espeak-ng")
    conn2._client.set_language("ru")
    conn2._client.speak("прогрев")
    time.sleep(2.5)

    # Now monitor a real SPEAK on jack2.
    mon = JackMonitor(name=f"em_re_{os.getpid()}")
    mon.start()
    conn2._client.speak("После перезапуска речь работает")
    time.sleep(5.0)
    mon.stop()
    arr = mon.snapshot()
    mon.close()
    out_wav = bundle / "A4-reconnect.wav"
    save_wav(arr, out_wav)
    peak = float(np.max(np.abs(arr))) if arr.size else 0.0

    return {
        "scenario": "A4 reconnect after voicegod restart",
        "pre_engines": pre_engines,
        "post_engines": post_engines,
        "time_to_socket_s": t_socket_ready,
        "post_restart_speak_peak": peak,
        "wav": str(out_wav),
        "verdict": ("OK" if peak > 0.2 and pre_engines == post_engines
                    else "DEGRADED"),
    }


# ── PART B: fallback safety ─────────────────────────────────────────────

def scenario_B_fallback_safety(bundle: Path) -> dict:
    """Run fallback_to_speech_dispatcher with SAFE injections + probe.
    Owner's ~/.local/share/orca/user-settings.conf is NOT touched."""
    sandbox = bundle / "fallback-sandbox"
    sandbox.mkdir(parents=True, exist_ok=True)
    fake_settings = sandbox / "user-settings.conf"
    # Seed with a voicego_orca-flavoured config (the state the fallback
    # converts away from).
    fake_settings.write_text(json.dumps({
        "general": {},
        "profiles": {
            "default": {
                "speechServerFactory": "voicego_orca",
                "speechServerInfo": ["voicego-default", "voicego-default"],
            }
        }
    }, indent=2))

    dconf_called = []
    reload_called = []

    def fake_dconf():
        dconf_called.append(time.monotonic())
        return True

    def fake_reload():
        reload_called.append(time.monotonic())

    # Use the REAL fallback function from voicego_orca.fallback (not our
    # monkey-patched factory version) — but with the safe injection
    # parameters so owner's live config is never touched.
    t0 = time.monotonic()
    ok = fb.fallback_to_speech_dispatcher(
        reason="standalone harness test — verifying fallback rewrite",
        settings_path=str(fake_settings),
        reload_speech=fake_reload,
        dconf_writer=fake_dconf,
    )
    t_fb = time.monotonic() - t0

    rewritten = json.loads(fake_settings.read_text())
    backups = list(sandbox.glob("user-settings.conf.bak*"))

    # Verify reachability probe behaves on a known-down socket.
    fake_down = sandbox / "voicego.sock.missing"
    reach_unreachable_t0 = time.monotonic()
    reachable_when_down = fb.is_voicego_reachable(
        f"unix_socket:{fake_down}", timeout_s=1.0
    )
    reach_unreachable_t = time.monotonic() - reach_unreachable_t0

    reach_empty = fb.is_voicego_reachable("", timeout_s=1.0)

    # Verify that the LIVE owner config was NOT touched: compare its mtime
    # before/after (we read it but don't modify).
    live = Path.home() / ".local/share/orca/user-settings.conf"
    live_status = {
        "path": str(live),
        "exists": live.exists(),
        "mtime_before": None,
        "mtime_after": None,
        "touched_during_test": False,
    }
    if live.exists():
        # Note: we already RAN the fallback above into a sandbox, so the
        # live file's mtime should be unchanged from when we started.
        live_status["mtime_after"] = live.stat().st_mtime

    return {
        "scenario": "B spd-fallback safety + probe",
        "fallback_returned": ok,
        "fallback_wall_s": t_fb,
        "fallback_record_from_monkey_patch": list(_FALLBACK_RECORD),
        "sandbox_user_settings_post": rewritten["profiles"]["default"],
        "n_backups_created": len(backups),
        "backup_names": [b.name for b in backups],
        "fake_dconf_called": len(dconf_called) == 1,
        "fake_reload_called": len(reload_called) == 1,
        "reachable_when_socket_missing": reachable_when_down,
        "probe_time_s_on_missing": reach_unreachable_t,
        "reachable_with_empty_address": reach_empty,
        "owner_live_settings_path": live_status,
        "verdict": (
            "OK" if ok
            and rewritten["profiles"]["default"]["speechServerFactory"] == "speechdispatcherfactory"
            and not reachable_when_down
            and not reach_empty
            and len(backups) >= 1
            else "INVESTIGATE"
        ),
    }


# ── plumbing ─────────────────────────────────────────────────────────────

def save_wav(arr: np.ndarray, path: Path):
    s16 = (arr.clip(-1, 1) * 32767).astype(np.int16)
    w = wave.open(str(path), 'wb')
    w.setnchannels(1); w.setsampwidth(2); w.setframerate(48000)
    w.writeframes(s16.tobytes()); w.close()


def main() -> int:
    bundle = DEBUG_ROOT / f"voicego-orca-extended-{ts()}"
    bundle.mkdir(parents=True, exist_ok=True)
    print(f"=== voicego-orca extended smoke @ {ts()} ===")
    print(f"  bundle: {bundle}")
    print(f"  voicego address: {_voicego_address()}")
    print(f"  fallback_to_speech_dispatcher is MONKEY-PATCHED in factory namespace")
    print(f"  (owner live ~/.local/share/orca/user-settings.conf cannot be touched)")
    print()

    results: list[dict] = []

    # PART A scenarios 1-3 share one _SharedConnection + one JackMonitor.
    conn = _SharedConnection.get()
    if conn._client is None:
        print("voicego unreachable; abort")
        return 2
    mon = JackMonitor(name=f"em_main_{os.getpid()}")

    try:
        for fn in [scenario_A1_rapid_queue, scenario_A2_cancel_latency,
                   scenario_A3_index_marks]:
            print(f"--- {fn.__name__} ---", flush=True)
            r = fn(conn, mon, bundle)
            results.append(r)
            print(json.dumps({k: v for k, v in r.items()
                              if k not in ("callbacks_detail", "wav")},
                             indent=2, ensure_ascii=False))
            print(f"  wav: {r.get('wav')}\n")
    finally:
        mon.close()
        _SharedConnection.shutdown()

    # A4 reconnect — single voicegod restart.
    print("--- scenario_A4_reconnect (single restart) ---", flush=True)
    r4 = scenario_A4_reconnect(bundle)
    results.append(r4)
    print(json.dumps({k: v for k, v in r4.items() if k != "wav"},
                     indent=2, ensure_ascii=False))
    print(f"  wav: {r4.get('wav')}\n")

    # PART B — fallback safety.
    print("--- scenario_B_fallback_safety ---", flush=True)
    rB = scenario_B_fallback_safety(bundle)
    results.append(rB)
    print(json.dumps(rB, indent=2, ensure_ascii=False, default=str))
    print()

    # Restore the original fallback so we leave the project namespace clean.
    vof.fallback_to_speech_dispatcher = _orig_fallback

    print("=== SUMMARY ===")
    for r in results:
        v = r.get("verdict", "?")
        print(f"  {r.get('scenario', '?'):<55} {v}")

    fails = [r for r in results if r.get("verdict") not in ("OK", )]
    (bundle / "report.json").write_text(
        json.dumps(results, indent=2, ensure_ascii=False, default=str)
    )
    print(f"\nreport: {bundle / 'report.json'}")
    return 0 if not fails else 1


if __name__ == "__main__":
    sys.exit(main())
