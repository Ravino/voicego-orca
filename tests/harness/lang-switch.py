#!/usr/bin/env python3
# lang-switch.py — owner-realistic Orca "Voice Family language dropdown
# navigation" stress. Daily pain (2026-06-07): rhvoice and espeak-ng go
# silent under fast language switching in Orca; flat-review text storm
# misses it because that pattern doesn't cycle SET LANGUAGE/SYNTHESIS_VOICE.
#
# Each cycle:
#   - pick the next (engine, language, voice) tuple
#   - SET self LANGUAGE / SET self SYNTHESIS_VOICE (the wire commands Orca
#     emits when the user arrows through the Person/language combo)
#   - SPEAK the language NAME ("English", "Russian", "German" …) so the
#     phrase is short and identifies the cycle audibly
#   - CANCEL 50-200 ms in (mid-synthesis, owner-realistic for fast nav)
#
# Persistent client (mirrors voicego_orca._SharedConnection). Background
# reader collects 7xx events to detect wedge / silent-fail. /debug/wedge
# polled for streams_in_flight / active_triples.

from __future__ import annotations
import argparse
import json
import random
import socket
import sys
import threading
import time
import urllib.request
from datetime import datetime
from pathlib import Path

SOCK = "/tmp/user/1000/voicego-test/voicego.sock"
PPROF = "http://127.0.0.1:6061"
DEBUG_ROOT = Path.home() / "code/a11y-stack/voicego-orca/debug"

# Realistic per-engine language sets — drive from owner production catalog
# (matches what voicego_orca exposes through X-LANGUAGES). Voice is left
# empty to use each engine's per-language default — Orca does the same.
ENGINE_LANGS = {
    "rhvoice": [
        ("ru", "Aleksandr"),
        ("en", "Alan"),
        ("ru", "Anna"),
        ("en", "Bdl"),
        ("ru", "Arina"),
        ("en", "Clb"),
        ("ru", "Elena"),
        ("ru", "Aleksandr"),  # repeat to reset
    ],
    "espeak-ng": [
        # espeak-ng's SetVoiceByName accepts short ISO codes and full voice
        # names but rejects BCP-47 dialected codes like "fr-fr" / "en-gb"
        # even though espeak_ng_ListVoices returns them as identifiers
        # (voicegod log: 'espeak_ng_SetVoiceByName(fr-fr): voice not found').
        # Keep only forms confirmed to round-trip cleanly through SetVoiceByName.
        ("ru", ""),
        ("en-us", ""),
        ("de", ""),
        ("fr", ""),
        ("es", ""),
        ("en", ""),
        ("it", ""),
        ("ru", ""),
    ],
    "piper": [
        # piper voices are per-language model bundles
        ("en-US", "amy-low"),
        ("en-US", "amy-low"),
    ],
}

LANG_NAMES = {
    "ru": "Russian",
    "en": "English",
    "en-us": "English American",
    "en-US": "English American",
    "en-gb": "English British",
    "de": "German",
    "fr-fr": "French",
    "es": "Spanish",
    "it": "Italian",
}


def wedge_counters() -> dict:
    try:
        body = urllib.request.urlopen(f"{PPROF}/debug/wedge", timeout=1).read().decode()
        return {l.split('=')[0]: int(l.split('=')[1]) for l in body.splitlines() if '=' in l}
    except Exception:
        return {}


def run_engine(engine: str, duration: float, cancel_prob: float,
               cancel_delay_min: float, cancel_delay_max: float,
               seed: int, bundle: Path) -> dict:
    rows = ENGINE_LANGS[engine]
    rng = random.Random(seed)
    print(f"\n=== {engine} @ {datetime.now().strftime('%H:%M:%S')} duration={duration}s cancel_p={cancel_prob} ===")

    s = socket.socket(socket.AF_UNIX, socket.SOCK_STREAM)
    s.connect(SOCK); s.settimeout(30)

    def send(line: str):
        s.sendall((line + "\r\n").encode()); time.sleep(0.02)
        try: return s.recv(4096).decode(errors='replace')
        except: return ""

    for ln in [f"SET self CLIENT_NAME u:lang-{engine}",
              f"SET self OUTPUT_MODULE {engine}",
              "SET self NOTIFICATION BEGIN on",
              "SET self NOTIFICATION END on",
              "SET self NOTIFICATION CANCEL on"]:
        send(ln)

    # Background reader thread
    frames = []
    flock = threading.Lock()
    stop = threading.Event()
    def reader():
        s.settimeout(0.1)
        buf = ""
        while not stop.is_set():
            try:
                r = s.recv(8192).decode(errors='replace')
                if not r:
                    time.sleep(0.02); continue
                buf += r
                while '\r\n' in buf:
                    line, buf = buf.split('\r\n', 1)
                    if line.strip():
                        with flock:
                            frames.append((time.monotonic(), line))
            except socket.timeout:
                continue
            except Exception:
                break
    t = threading.Thread(target=reader, daemon=True); t.start()

    t_start = time.monotonic()
    n_speak = 0; idx = 0
    samples = []
    last_sample = t_start
    counts = {'begin':0,'end':0,'cancel':0,'err':0}

    while time.monotonic() - t_start < duration:
        lang, voice = rows[idx % len(rows)]
        idx += 1
        # Set language + voice (mimic Orca dropdown nav)
        s.sendall(f"SET self LANGUAGE {lang}\r\n".encode()); time.sleep(0.02)
        if voice:
            s.sendall(f"SET self SYNTHESIS_VOICE {voice}\r\n".encode()); time.sleep(0.02)
        # SPEAK the language label
        text = LANG_NAMES.get(lang, lang)
        s.sendall(b"SPEAK\r\n"); time.sleep(0.02)
        s.sendall((text + "\r\n.\r\n").encode("utf-8"))
        n_speak += 1
        send_t = time.monotonic()

        will_cancel = rng.random() < cancel_prob
        cancel_delay = cancel_delay_min + rng.random() * (cancel_delay_max - cancel_delay_min)

        if will_cancel:
            time.sleep(cancel_delay)
            try: s.sendall(b"CANCEL\r\n")
            except Exception: pass
            time.sleep(0.05)
        else:
            # let it finish (max 2s)
            wait_end = time.monotonic() + 2.0
            while time.monotonic() < wait_end:
                time.sleep(0.05)
                with flock:
                    if any('702 END' in f[1] for f in frames[-20:]):
                        break

        if time.monotonic() - last_sample > 10:
            with flock:
                window = [f for f in frames if f[0] > last_sample - 0.5]
            counts_w = {'begin':0,'end':0,'cancel':0,'err':0}
            for ft, fl in window:
                if '701 BEGIN' in fl: counts_w['begin'] += 1
                elif '702 END' in fl: counts_w['end'] += 1
                elif '703 CANC' in fl: counts_w['cancel'] += 1
                elif '502 ERR' in fl or '503 ERR' in fl: counts_w['err'] += 1
            wc = wedge_counters()
            t_rel = time.monotonic() - t_start
            samples.append({
                "t_s": round(t_rel, 1), "n_speak": n_speak,
                "begin_window": counts_w['begin'], "end_window": counts_w['end'],
                "cancel_window": counts_w['cancel'], "err_window": counts_w['err'],
                "sif": wc.get("streams_in_flight"), "at": wc.get("active_triples"),
            })
            print(f"  t+{t_rel:>3.0f}s  speaks={n_speak}  win: B={counts_w['begin']} E={counts_w['end']} "
                  f"C={counts_w['cancel']} ERR={counts_w['err']}  sif={wc.get('streams_in_flight')} at={wc.get('active_triples')}",
                  flush=True)
            last_sample = time.monotonic()

    stop.set(); t.join(timeout=1); s.close()

    # final totals
    total = {'begin':0,'end':0,'cancel':0,'err':0,'err_lines':[]}
    wedges = 0
    for ft, fl in frames:
        if '701 BEGIN' in fl: total['begin'] += 1
        elif '702 END' in fl: total['end'] += 1
        elif '703 CANC' in fl: total['cancel'] += 1
        elif '502 ERR' in fl or '503 ERR' in fl:
            total['err'] += 1
            total['err_lines'].append(fl[:120])
            if 'engine wedge' in fl: wedges += 1

    print(f"  engine {engine}: n_speak={n_speak} BEGIN={total['begin']} END={total['end']} "
          f"CANCEL={total['cancel']} ERR={total['err']} wedges={wedges}")
    return {
        "engine": engine,
        "n_speak": n_speak,
        "begin": total['begin'],
        "end": total['end'],
        "cancel": total['cancel'],
        "err": total['err'],
        "wedges": wedges,
        "samples": samples,
        "err_lines": total['err_lines'][:10],
    }


def main():
    ap = argparse.ArgumentParser()
    ap.add_argument('--duration', type=float, default=180.0)
    ap.add_argument('--cancel-prob', type=float, default=0.7)
    ap.add_argument('--cancel-delay-min', type=float, default=0.05)
    ap.add_argument('--cancel-delay-max', type=float, default=0.2)
    ap.add_argument('--engines', nargs='+', default=['rhvoice','espeak-ng','piper'])
    ap.add_argument('--seed', type=int, default=42)
    args = ap.parse_args()

    bundle = DEBUG_ROOT / f"lang-switch-{datetime.now().strftime('%Y%m%d-%H%M%S')}"
    bundle.mkdir(parents=True, exist_ok=True)
    print(f"=== lang-switch @ {datetime.now().strftime('%H:%M:%S')} ===")
    print(f"  bundle: {bundle}  engines: {args.engines}  duration={args.duration}s × {len(args.engines)} = {args.duration*len(args.engines):.0f}s total")

    results = []
    for engine in args.engines:
        if engine not in ENGINE_LANGS:
            print(f"  skip {engine}: no lang map")
            continue
        r = run_engine(engine, args.duration, args.cancel_prob,
                       args.cancel_delay_min, args.cancel_delay_max,
                       args.seed, bundle)
        results.append(r)

    (bundle / "report.json").write_text(json.dumps({
        "args": vars(args),
        "results": results,
    }, indent=2, ensure_ascii=False, default=str))

    # Summary table
    print(f"\n=== SUMMARY ===")
    print(f"  {'engine':<12} {'speaks':>6} {'BEGIN':>6} {'END':>6} {'CANCEL':>7} {'ERR':>5} {'wedges':>7}")
    for r in results:
        print(f"  {r['engine']:<12} {r['n_speak']:>6} {r['begin']:>6} {r['end']:>6} {r['cancel']:>7} {r['err']:>5} {r['wedges']:>7}")
    print(f"\nreport: {bundle / 'report.json'}")


if __name__ == "__main__":
    main()
