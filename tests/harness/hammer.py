#!/usr/bin/env python3
# hammer.py — synthetic SSIP load generator that imitates the Orca
# fast-navigation pattern WITHOUT Orca.
#
# Hypothesis under test (from Track B code review):
#   The per-output_module shared writer (cmdCh cap=1) becomes the wedge
#   point under cancel-heavy load that bounces across engines. The Python
#   plugin (voicego_orca) is NOT involved; we hit the SSIP socket
#   directly, so anything we trigger lives entirely inside voicegod's
#   own pipeline.
#
# Behaviour:
#   - N parallel SSIPClient connections, default 3 (one per real engine).
#   - Each connection cycles SET OUTPUT_MODULE → SPEAK → quick CANCEL,
#     50-200 ms between actions, randomised to imitate real navigation.
#   - One of the workers periodically THRASHES the output module
#     (espeak-ng → espeak → rhvoice → ... rapidly), mirroring Orca's
#     _switch_server thrash on arrow keys in the Voice combobox.
#   - A watchdog thread tracks per-client last-ACK time. When any client
#     stalls > STALL_THRESHOLD_S seconds, the hammer flags STALL DETECTED
#     and (optionally) spawns capture-light.sh to grab the live pprof
#     snapshot — exactly the artefact the architect wants.
#
# Safety:
#   - Talks only over the SSIP UNIX socket (no Orca, no dconf).
#   - Does NOT enable/disable voicego-orca. Owner's Orca stays on
#     speechdispatcherfactory throughout.
#   - spd-say announces start / stall-detected / done so the blind owner
#     hears progress on a channel independent of voicego.
#   - All output (events, errors, the capture bundle hint) goes to a
#     log file in ~/code/a11y-stack/voicego-orca/debug/hammer-YYYYMMDD-HHMMSS/.
#
# Usage:
#   hammer.py [--clients N] [--duration S] [--auto-capture] [--socket PATH]
#
#   --auto-capture: when a stall is detected, fork capture-light.sh into
#                   the same DEBUG_DIR. Without this flag we only LOG the
#                   detection; the owner runs capture-light.sh by hand.

from __future__ import annotations
import argparse
import os
import random
import shutil
import signal
import subprocess
import sys
import threading
import time
from datetime import datetime
from pathlib import Path

# speechd is installed at /usr/lib/python3/dist-packages/speechd (verified live).
try:
    import speechd
except ImportError:
    print("FATAL: python3-speechd not installed (apt: python3-speechd).", file=sys.stderr)
    sys.exit(2)


DEBUG_ROOT = Path.home() / "code/a11y-stack/voicego-orca/debug"
HARNESS_DIR = Path(__file__).resolve().parent
DEFAULT_SOCKET = f"/run/user/{os.getuid()}/voicego/voicego.sock"

# How long without a SPEAK reply before we call it a stall.
STALL_THRESHOLD_S = 4.0

# Voicego engines + voices that we KNOW are catalog-valid on this box.
# (espeak-ng and espeak speak Russian via name "Russian"; rhvoice uses
# "Irina" — voicego v2.0.3 catalog fallback handles missing voice names
# but matching catalogue values keeps the pattern realistic.)
ENGINES_ALL = [
    {"module": "espeak-ng", "voice": "Russian",  "lang": "ru"},
    {"module": "espeak",    "voice": "Russian",  "lang": "ru"},
    {"module": "rhvoice",   "voice": "Irina",    "lang": "ru"},
]
# Lookup by module name for --single-engine.
ENGINES_BY_NAME = {e["module"]: e for e in ENGINES_ALL}

# Russian text fragments — short, so SPEAK→CANCEL races mid-utterance.
SAMPLE_TEXTS_SHORT = [
    "тест один",
    "тест два три четыре",
    "проверка очереди и отмен",
    "быстрая навигация по комбобоксу",
    "движок переключается часто",
    "вот тут должна быть тишина если залип",
]

# Long sentences (~6-12 seconds of synth each) — used by --long-phrases.
# These are deliberately verbose so CANCEL fires MID-playout, which is the
# canonical wedge trigger (snd_pcm_drop on a running stream + immediate
# re-write on a still-cancelling backend).
SAMPLE_TEXTS_LONG = [
    "Очень длинная фраза для проверки изоляции под нагрузкой когда один "
    "клиент проигрывает длинный текст а другие должны продолжать работать "
    "без блокировки и без потери произнесения слов.",
    "Это второй пример длинной русской фразы где речь идёт быстро и движок "
    "синтезирует много секунд звука а второй клиент в это время должен "
    "иметь возможность параллельно сказать своё короткое сообщение.",
    "Тестируем сценарий когда экранный читатель проговаривает длинное "
    "описание элемента интерфейса а пользователь успевает нажать стрелку "
    "и хочет услышать следующий элемент без задержки и без потери текущего.",
    "Здесь мы проверяем как себя ведёт общий аудио синк под нагрузкой "
    "когда работает один движок а другой клиент через некоторое время "
    "должен отменить текущее воспроизведение и начать новое сообщение.",
]


def ts() -> str:
    return datetime.now().strftime("%Y%m%d-%H%M%S")


def spd_say(msg: str, prio: str = "important") -> None:
    """Announce on the SPD safety channel (NOT voicego)."""
    try:
        subprocess.run(
            ["spd-say", "-w", "-l", "ru", "-P", prio, msg],
            timeout=5, check=False,
        )
    except (FileNotFoundError, subprocess.TimeoutExpired):
        pass


class HammerWorker(threading.Thread):
    """One SSIPClient connection running the SPEAK/CANCEL/SET cycle."""

    def __init__(self, idx: int, socket_path: str, engines: list[dict],
                 stop_evt: threading.Event, log_path: Path,
                 long_phrases: bool = False,
                 cancel_mid_speak: bool = False,
                 thrash: bool = True):
        super().__init__(name=f"hammer-{idx}", daemon=True)
        self.idx = idx
        self.socket_path = socket_path
        self.engines = engines
        self.stop_evt = stop_evt
        self.log_path = log_path
        # Phrase pool + cancel timing.
        self.phrases = SAMPLE_TEXTS_LONG if long_phrases else SAMPLE_TEXTS_SHORT
        self.cancel_mid_speak = cancel_mid_speak
        # ack-time tracking (read by watchdog).
        self.last_ack = time.monotonic()
        self.last_ack_lock = threading.Lock()
        # counters
        self.speaks = 0
        self.cancels = 0
        self.set_module = 0
        self.errors = 0
        # error sample (last)
        self.last_error: str | None = None
        # Engine-thrash on worker 0 only, AND only when --thrash mode on.
        self.thrash_mode = thrash and (idx == 0)

    def _log(self, msg: str) -> None:
        with self.log_path.open("a") as fh:
            fh.write(f"[{ts()}] {self.name} {msg}\n")

    def _update_ack(self) -> None:
        with self.last_ack_lock:
            self.last_ack = time.monotonic()

    def seconds_since_ack(self) -> float:
        with self.last_ack_lock:
            return time.monotonic() - self.last_ack

    def run(self) -> None:
        # Use the dual address envvar speechd respects, OR explicit address.
        addr = f"unix_socket:{self.socket_path}"
        try:
            cli = speechd.SSIPClient(
                name=f"hammer", component=str(self.idx),
                user=os.getenv("USER", "owner"),
                address=addr, autospawn=False,
            )
        except Exception as e:
            self._log(f"connect FAIL: {e}")
            self.last_error = str(e)
            self.errors += 1
            return

        self._update_ack()
        self._log(f"connected via {addr}")

        try:
            while not self.stop_evt.is_set():
                eng = random.choice(self.engines)
                try:
                    cli.set_output_module(eng["module"])
                    self.set_module += 1
                    self._update_ack()
                except Exception as e:
                    self.errors += 1; self.last_error = f"SET module: {e}"
                    self._log(f"SET module {eng['module']} ERR: {e}")
                    time.sleep(0.1); continue
                try:
                    cli.set_voice(eng["voice"])
                    cli.set_language(eng["lang"])
                    self._update_ack()
                except Exception as e:
                    # voicegod 2.0.3 catalog fallback handles most of these — log + carry on.
                    self.errors += 1; self.last_error = f"SET voice/lang: {e}"
                    self._log(f"SET voice/lang ERR: {e}")

                # speak/cancel cycles, faster than humans navigate.
                # In thrash mode we cycle engines fast too, mimicking arrow-key
                # thrash in the Voice combobox.
                cycles = random.randint(3, 10) if not self.thrash_mode else 20
                for k in range(cycles):
                    if self.stop_evt.is_set(): break
                    text = random.choice(self.phrases)
                    try:
                        cli.speak(text)
                        self.speaks += 1
                        self._update_ack()
                    except Exception as e:
                        self.errors += 1; self.last_error = f"SPEAK: {e}"
                        self._log(f"SPEAK ERR: {e}")
                        # speechd.SSIPClient on hard errors invalidates the
                        # connection; bail to reconnect.
                        break
                    # Pause before CANCEL.
                    # cancel_mid_speak: wait longer so synth is well into
                    # playout when we cancel (canonical wedge trigger:
                    # snd_pcm_drop mid-stream). Short mode: ~50-180 ms.
                    if self.cancel_mid_speak:
                        time.sleep(random.uniform(0.6, 2.0))
                    else:
                        time.sleep(random.uniform(0.04, 0.18))
                    try:
                        cli.cancel()
                        self.cancels += 1
                        self._update_ack()
                    except Exception as e:
                        self.errors += 1; self.last_error = f"CANCEL: {e}"
                        self._log(f"CANCEL ERR: {e}")
                        break
                    time.sleep(random.uniform(0.02, 0.09))

                    if self.thrash_mode and (k % 4 == 0):
                        # mid-cycle module switch — the canonical Orca
                        # _switch_server thrash pattern.
                        eng2 = random.choice(self.engines)
                        try:
                            cli.set_output_module(eng2["module"])
                            self.set_module += 1
                            self._update_ack()
                        except Exception as e:
                            self.errors += 1
                            self.last_error = f"mid-cycle SET: {e}"
                            break

                # If the loop above bailed on a hard error, reconnect.
                if self.errors and time.monotonic() - self.last_ack > 1.0:
                    self._log("reconnecting after hard error")
                    try:
                        cli.close()
                    except Exception:
                        pass
                    time.sleep(0.5)
                    try:
                        cli = speechd.SSIPClient(
                            name="hammer", component=str(self.idx),
                            user=os.getenv("USER", "owner"),
                            address=addr, autospawn=False,
                        )
                        self._update_ack()
                        self._log("reconnected")
                    except Exception as e:
                        self._log(f"reconnect FAIL: {e}")
                        self.last_error = f"reconnect: {e}"
                        return
        finally:
            try:
                cli.close()
            except Exception:
                pass
            self._log("worker exit")


def main() -> int:
    ap = argparse.ArgumentParser()
    ap.add_argument("--clients", type=int, default=3,
                    help="parallel SSIPClient connections (default 3, one per engine)")
    ap.add_argument("--duration", type=float, default=60.0,
                    help="seconds to run the hammer (default 60)")
    ap.add_argument("--socket", default=DEFAULT_SOCKET,
                    help=f"SSIP UNIX socket (default {DEFAULT_SOCKET})")
    ap.add_argument("--auto-capture", action="store_true",
                    help="when stall is detected, spawn capture-light.sh into the bundle")
    ap.add_argument("--single-engine", default=None, choices=list(ENGINES_BY_NAME.keys()),
                    help="lock ALL clients to one engine (Run A — single-engine stall test)")
    ap.add_argument("--long-phrases", action="store_true",
                    help="use long Russian sentences (6-12 s synth each) so CANCEL fires mid-playout")
    ap.add_argument("--cancel-mid-speak", action="store_true",
                    help="wait 0.6-2.0 s before CANCEL (mid-playout); default ~0.05-0.18 s")
    ap.add_argument("--no-thrash", action="store_true",
                    help="disable the engine-thrash on worker 0 (use with --single-engine)")
    args = ap.parse_args()

    if not Path(args.socket).exists():
        print(f"FATAL: socket {args.socket} not present — is voicegod running?",
              file=sys.stderr)
        return 2

    bundle = DEBUG_ROOT / f"hammer-{ts()}"
    bundle.mkdir(parents=True, exist_ok=True)
    log_path = bundle / "hammer.log"
    summary_path = bundle / "summary.txt"

    print(f"=== hammer.py @ {ts()} ===")
    print(f"socket: {args.socket}")
    print(f"clients: {args.clients}")
    print(f"duration: {args.duration} s")
    print(f"auto-capture: {args.auto_capture}")
    print(f"bundle: {bundle}")
    print()

    spd_say(f"Hammer запускаю на {int(args.duration)} секунд, {args.clients} клиентов.")

    if args.single_engine:
        engines = [ENGINES_BY_NAME[args.single_engine]]
        # In single-engine mode, thrash is meaningless unless explicitly kept.
        thrash = not args.no_thrash and False
    else:
        engines = ENGINES_ALL
        thrash = not args.no_thrash

    stop_evt = threading.Event()
    workers: list[HammerWorker] = []
    for i in range(args.clients):
        w = HammerWorker(
            i, args.socket, engines, stop_evt, log_path,
            long_phrases=args.long_phrases,
            cancel_mid_speak=args.cancel_mid_speak,
            thrash=thrash,
        )
        workers.append(w)
        w.start()

    # Watchdog loop: poll worker ack-times, look for stalls.
    deadline = time.monotonic() + args.duration
    stall_detected_at: dict[int, float] = {}
    capture_bundle: Path | None = None
    try:
        while time.monotonic() < deadline:
            time.sleep(0.5)
            for w in workers:
                lag = w.seconds_since_ack()
                if lag > STALL_THRESHOLD_S and w.idx not in stall_detected_at:
                    stall_detected_at[w.idx] = time.monotonic()
                    msg = (f"STALL DETECTED on client {w.idx} — "
                           f"no SSIP ack for {lag:.1f}s "
                           f"(SPEAKs={w.speaks} CANCELs={w.cancels})")
                    print(msg)
                    with log_path.open("a") as fh:
                        fh.write(f"[{ts()}] !! {msg}\n")
                    spd_say(f"Залип клиент {w.idx}. Лаг {int(lag)} секунд.")
                    if args.auto_capture and capture_bundle is None:
                        capture_bundle = _spawn_capture(bundle)
            # If ALL clients are stalled, no point continuing.
            if len(stall_detected_at) == len(workers):
                print("all clients stalled; stopping early")
                break
    except KeyboardInterrupt:
        print("interrupted")

    stop_evt.set()
    for w in workers:
        w.join(timeout=3.0)

    # Summary.
    lines = [f"=== hammer summary ({ts()}) ==="]
    total_speaks = total_cancels = total_set = total_errs = 0
    for w in workers:
        lines.append(
            f"client {w.idx}: SPEAKs={w.speaks} CANCELs={w.cancels} "
            f"SET={w.set_module} errors={w.errors} "
            f"last_err={w.last_error or '-'} "
            f"final_lag={w.seconds_since_ack():.2f}s "
            f"thrash={w.thrash_mode}"
        )
        total_speaks += w.speaks; total_cancels += w.cancels
        total_set += w.set_module; total_errs += w.errors
    lines.append(f"TOTAL: SPEAKs={total_speaks} CANCELs={total_cancels} "
                 f"SET={total_set} errors={total_errs}")
    lines.append(f"STALL events: {len(stall_detected_at)}")
    if capture_bundle:
        lines.append(f"capture-light bundle: {capture_bundle}")
    summary = "\n".join(lines)
    print("\n" + summary)
    summary_path.write_text(summary + "\n")

    spd_say(f"Hammer завершён. {len(stall_detected_at)} залипаний.")
    return 0 if not stall_detected_at else 1


def _spawn_capture(bundle: Path) -> Path | None:
    cap = HARNESS_DIR / "capture-light.sh"
    if not cap.exists():
        return None
    # Run synchronously so the snapshot is taken NOW (while the stall is fresh).
    env = os.environ.copy()
    env["DEBUG_DIR"] = str(DEBUG_ROOT)
    try:
        # capture-light.sh creates its own stall-* bundle dir; we just copy
        # a marker into the hammer bundle for cross-reference.
        result = subprocess.run([str(cap)], env=env, capture_output=True,
                                timeout=30, text=True)
        marker = bundle / "auto-capture.log"
        marker.write_text(result.stdout + "\n--- stderr ---\n" + result.stderr)
        # Find the created bundle dir from capture-light's log.
        for line in result.stdout.splitlines():
            if "bundle:" in line and "stall-" in line:
                path = line.split("bundle:")[-1].strip()
                return Path(path)
    except Exception as e:
        (bundle / "auto-capture.error").write_text(str(e))
    return None


if __name__ == "__main__":
    sys.exit(main())
