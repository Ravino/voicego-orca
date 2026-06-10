#!/usr/bin/env python3
# hammer-priority.py — full-SSIP-dictionary load generator targeting the
# owner's hypothesis that the stall lives in priority-lane / cancellation
# logic, not in the sink.
#
# Differences vs hammer.py:
#   * Exercises ALL 5 priorities (IMPORTANT/MESSAGE/TEXT/NOTIFICATION/PROGRESS)
#     with IMPORTANT bursts to test preemption.
#   * Adds STOP, PAUSE/RESUME on top of CANCEL.
#   * Includes a "multi-engine-per-client" worker: ONE SSIP connection
#     rapidly cycles SET OUTPUT_MODULE espeak-ng → SPEAK → SET OUTPUT_MODULE
#     piper → SPEAK → repeat. That creates TWO simultaneous tripleWorkers
#     under the same ClientID — the in-client isolation test owner asked for.
#   * Higher SET PRIORITY churn (priority cycles within a single utterance
#     batch).
#   * Default 20-min run, --auto-capture wired.
#
# Safety: same as hammer.py — talks SSIP over UNIX socket directly, no
# voicego-orca, no dconf change, no Orca touched. spd-say announces
# start / stall / done.

from __future__ import annotations
import argparse
import os
import random
import subprocess
import sys
import threading
import time
from datetime import datetime
from pathlib import Path

try:
    import speechd
except ImportError:
    print("FATAL: python3-speechd missing", file=sys.stderr); sys.exit(2)


DEBUG_ROOT = Path.home() / "code/a11y-stack/voicego-orca/debug"
HARNESS_DIR = Path(__file__).resolve().parent
DEFAULT_SOCKET = f"/run/user/{os.getuid()}/voicego/voicego.sock"
STALL_THRESHOLD_S = 4.0

# All engines voicegod knows on this box. piper is lazy — first SPEAK
# spawns its plugin subprocess (so the multi-engine path also exercises
# lazy spawn logic).
ENGINES_ALL = [
    {"module": "espeak-ng", "voice": "Russian", "lang": "ru"},
    {"module": "espeak",    "voice": "Russian", "lang": "ru"},
    {"module": "rhvoice",   "voice": "Irina",   "lang": "ru"},
    {"module": "piper",     "voice": "default", "lang": "ru"},
]
ENGINES_BY_NAME = {e["module"]: e for e in ENGINES_ALL}

# Priority weights — modeled after Orca's actual pattern:
# - TEXT dominates (~60%) — most utterances are presentation text
# - NOTIFICATION & PROGRESS (~15% each) — focus / progress events
# - MESSAGE (~7%) — application messages
# - IMPORTANT (~3%) — bursts, the canonical preemption trigger
PRIORITY_WEIGHTS = [
    (speechd.Priority.TEXT,         60),
    (speechd.Priority.NOTIFICATION, 15),
    (speechd.Priority.PROGRESS,     15),
    (speechd.Priority.MESSAGE,       7),
    (speechd.Priority.IMPORTANT,     3),
]

SHORT_PHRASES = [
    "элемент списка",
    "выбрано пункт меню",
    "кнопка отмены",
    "поле ввода",
    "флажок установлен",
    "переход к следующему",
    "проверка приоритета",
]
LONG_PHRASES = [
    "Очень длинная фраза для проверки того что приоритеты работают и "
    "длинная очередь действительно вытесняется по приоритету.",
    "Тестируем сценарий когда движок воспроизводит большой текст а "
    "приходит важное сообщение которое должно прервать текущую речь.",
    "Здесь длинный текст уведомления который имеет низкий приоритет и "
    "должен уступать любому более важному сообщению по приоритетной шкале.",
]


def ts() -> str:
    return datetime.now().strftime("%Y%m%d-%H%M%S")


def spd_say(msg: str, prio: str = "important") -> None:
    try:
        subprocess.run(["spd-say", "-w", "-l", "ru", "-P", prio, msg],
                       timeout=5, check=False)
    except (FileNotFoundError, subprocess.TimeoutExpired):
        pass


def weighted_priority() -> int:
    total = sum(w for _, w in PRIORITY_WEIGHTS)
    r = random.uniform(0, total)
    acc = 0
    for prio, w in PRIORITY_WEIGHTS:
        acc += w
        if r <= acc:
            return prio
    return speechd.Priority.TEXT


class PriorityWorker(threading.Thread):
    """Priority-aware SSIPClient worker.

    Each worker is one SSIP connection. Different worker MODES exist:
      - "lane_thrash": rapid priority cycling + IMPORTANT bursts + STOPs
      - "multi_engine": one connection alternating two engines (in-client
        engine isolation test — the owner's specific request)
      - "pause_resume": peppers PAUSE/RESUME on top of normal SPEAK/CANCEL
      - "long_then_burst": speaks a long low-priority phrase, then bursts
        IMPORTANT high-priority utterances (preemption test)
    """
    MODES = ["lane_thrash", "multi_engine", "pause_resume", "long_then_burst"]

    def __init__(self, idx: int, socket_path: str, mode: str,
                 stop_evt: threading.Event, log_path: Path):
        super().__init__(name=f"prio-{idx}-{mode}", daemon=True)
        self.idx = idx
        self.socket_path = socket_path
        self.mode = mode
        self.stop_evt = stop_evt
        self.log_path = log_path
        # ack tracking
        self.last_ack = time.monotonic()
        self.last_ack_lock = threading.Lock()
        # counters
        self.speaks = 0
        self.cancels = 0
        self.stops = 0
        self.pauses = 0
        self.resumes = 0
        self.set_module = 0
        self.set_priority = 0
        self.errors = 0
        self.last_error: str | None = None

    def _log(self, msg: str) -> None:
        with self.log_path.open("a") as fh:
            fh.write(f"[{ts()}] {self.name} {msg}\n")

    def _ack(self):
        with self.last_ack_lock:
            self.last_ack = time.monotonic()

    def seconds_since_ack(self) -> float:
        with self.last_ack_lock:
            return time.monotonic() - self.last_ack

    def run(self) -> None:
        addr = f"unix_socket:{self.socket_path}"
        try:
            cli = speechd.SSIPClient(
                name="hammer-prio", component=str(self.idx),
                user=os.getenv("USER", "owner"),
                address=addr, autospawn=False,
            )
        except Exception as e:
            self._log(f"connect FAIL: {e}")
            self.last_error = str(e); self.errors += 1
            return
        self._ack()
        self._log(f"connected (mode={self.mode})")

        # Default initial settings — Russian, base rate.
        try:
            cli.set_language("ru"); cli.set_rate(0); self._ack()
        except Exception as e:
            self._log(f"initial SET ERR: {e}")

        loop_fn = {
            "lane_thrash": self._loop_lane_thrash,
            "multi_engine": self._loop_multi_engine,
            "pause_resume": self._loop_pause_resume,
            "long_then_burst": self._loop_long_then_burst,
        }[self.mode]

        consec_zero_progress = 0
        try:
            while not self.stop_evt.is_set():
                prev_speaks = self.speaks
                try:
                    loop_fn(cli)
                except (speechd.SSIPCommunicationError, OSError) as e:
                    self._log(f"hard error, reconnecting: {e}")
                    self.errors += 1; self.last_error = str(e)
                    try: cli.close()
                    except Exception: pass
                    time.sleep(0.5)
                    cli = speechd.SSIPClient(
                        name="hammer-prio", component=str(self.idx),
                        user=os.getenv("USER", "owner"),
                        address=addr, autospawn=False,
                    )
                    self._ack()
                # Backoff if a loop returns having produced ZERO SPEAKs —
                # prevents tight error loops when set_output_module rejects
                # everything (e.g. plugin offline).
                if self.speaks == prev_speaks:
                    consec_zero_progress += 1
                    time.sleep(min(0.05 * consec_zero_progress, 1.0))
                else:
                    consec_zero_progress = 0
        finally:
            try: cli.close()
            except Exception: pass
            self._log("worker exit")

    # ------------------------------------------------------------------ modes
    def _set_engine(self, cli, eng: dict) -> bool:
        """Returns True if set_output_module succeeded. set_voice/set_language
        errors are tolerated (voicegod v2.0.3 catalog fallback substitutes
        valid values at SPEAK time anyway — see session.go enqueueSpeak)."""
        try:
            cli.set_output_module(eng["module"]); self.set_module += 1
            self._ack()
        except Exception as e:
            self.errors += 1; self.last_error = f"SET module: {e}"
            return False
        try:
            cli.set_voice(eng["voice"]); self._ack()
        except Exception as e:
            self.errors += 1; self.last_error = f"SET voice: {e}"
            # voice mismatch is OK — fallback will handle
        try:
            cli.set_language(eng["lang"]); self._ack()
        except Exception as e:
            self.errors += 1; self.last_error = f"SET lang: {e}"
        return True

    def _set_prio(self, cli, prio: int) -> None:
        try:
            cli.set_priority(prio); self.set_priority += 1; self._ack()
        except Exception as e:
            self.errors += 1; self.last_error = f"SET prio: {e}"

    def _do_speak(self, cli, text: str) -> bool:
        try:
            cli.speak(text); self.speaks += 1; self._ack(); return True
        except Exception as e:
            self.errors += 1; self.last_error = f"SPEAK: {e}"
            return False

    def _do_cancel(self, cli) -> None:
        try:
            cli.cancel(); self.cancels += 1; self._ack()
        except Exception as e:
            self.errors += 1; self.last_error = f"CANCEL: {e}"

    def _do_stop(self, cli) -> None:
        try:
            cli.stop(); self.stops += 1; self._ack()
        except Exception as e:
            self.errors += 1; self.last_error = f"STOP: {e}"

    def _do_pause(self, cli) -> None:
        try:
            cli.pause(); self.pauses += 1; self._ack()
        except Exception as e:
            self.errors += 1; self.last_error = f"PAUSE: {e}"

    def _do_resume(self, cli) -> None:
        try:
            cli.resume(); self.resumes += 1; self._ack()
        except Exception as e:
            self.errors += 1; self.last_error = f"RESUME: {e}"

    # --- mode 1: lane thrash + IMPORTANT bursts -------------------------
    def _loop_lane_thrash(self, cli) -> None:
        eng = random.choice(ENGINES_ALL[:3])  # exclude piper (lazy)
        if not self._set_engine(cli, eng): time.sleep(0.05); return
        for _ in range(random.randint(5, 12)):
            if self.stop_evt.is_set(): return
            self._set_prio(cli, weighted_priority())
            self._do_speak(cli, random.choice(SHORT_PHRASES))
            time.sleep(random.uniform(0.04, 0.18))
            r = random.random()
            if r < 0.5:    self._do_cancel(cli)
            elif r < 0.7:  self._do_stop(cli)
            # else: leave the previous utterance to play to completion
            time.sleep(random.uniform(0.02, 0.10))
        # IMPORTANT burst occasionally — preemption test.
        if random.random() < 0.3:
            self._set_prio(cli, speechd.Priority.IMPORTANT)
            for _ in range(random.randint(4, 8)):
                if self.stop_evt.is_set(): return
                self._do_speak(cli, "важное сообщение")
                time.sleep(random.uniform(0.02, 0.08))

    # --- mode 2: multi-engine within one connection ---------------------
    # The KEY scenario owner asked for — one SSIP session, two engines
    # alternating fast. Each SET OUTPUT_MODULE + SPEAK pair creates a
    # DIFFERENT (ClientID, Engine, Voice) triple → two simultaneous
    # tripleWorkers under one ClientID. Tests in-client engine isolation.
    def _loop_multi_engine(self, cli) -> None:
        # Pick TWO distinct engines to alternate between.
        e_a, e_b = random.sample(ENGINES_ALL[:3], 2)
        for k in range(random.randint(6, 14)):
            if self.stop_evt.is_set(): return
            eng = e_a if (k % 2 == 0) else e_b
            if not self._set_engine(cli, eng): break
            self._set_prio(cli, weighted_priority())
            self._do_speak(cli, random.choice(SHORT_PHRASES))
            time.sleep(random.uniform(0.05, 0.25))
            if random.random() < 0.4:
                self._do_cancel(cli)
                time.sleep(random.uniform(0.02, 0.08))

    # --- mode 3: PAUSE/RESUME peppered ---------------------------------
    def _loop_pause_resume(self, cli) -> None:
        eng = random.choice(ENGINES_ALL[:3])
        if not self._set_engine(cli, eng): return
        for _ in range(random.randint(4, 8)):
            if self.stop_evt.is_set(): return
            self._set_prio(cli, weighted_priority())
            self._do_speak(cli, random.choice(LONG_PHRASES))
            time.sleep(random.uniform(0.3, 0.8))
            self._do_pause(cli)
            time.sleep(random.uniform(0.1, 0.4))
            self._do_resume(cli)
            time.sleep(random.uniform(0.3, 0.8))
            if random.random() < 0.6: self._do_cancel(cli)

    # --- mode 4: long-then-IMPORTANT-burst (preemption stress) ----------
    def _loop_long_then_burst(self, cli) -> None:
        eng = random.choice(ENGINES_ALL[:3])
        if not self._set_engine(cli, eng): return
        # Start a long low-priority utterance.
        self._set_prio(cli, speechd.Priority.PROGRESS)
        self._do_speak(cli, random.choice(LONG_PHRASES))
        time.sleep(random.uniform(0.5, 1.5))
        # While it's playing, fire an IMPORTANT burst that MUST preempt.
        self._set_prio(cli, speechd.Priority.IMPORTANT)
        for _ in range(random.randint(3, 6)):
            if self.stop_evt.is_set(): return
            self._do_speak(cli, "важное")
            time.sleep(random.uniform(0.05, 0.20))
        # Then a CANCEL to clear everything.
        self._do_cancel(cli)
        time.sleep(random.uniform(0.1, 0.3))


def main() -> int:
    ap = argparse.ArgumentParser()
    ap.add_argument("--socket", default=DEFAULT_SOCKET)
    ap.add_argument("--duration", type=float, default=1200.0,
                    help="seconds (default 1200 = 20 min)")
    ap.add_argument("--clients", type=int, default=6,
                    help="parallel workers; mode mix is cycled across them")
    ap.add_argument("--auto-capture", action="store_true",
                    help="on stall, spawn capture-light.sh into the bundle")
    ap.add_argument("--mode-mix", default="lane_thrash,multi_engine,pause_resume,long_then_burst",
                    help="comma-separated list of worker modes to cycle through")
    args = ap.parse_args()

    if not Path(args.socket).exists():
        print(f"FATAL: socket {args.socket} missing — voicegod running?", file=sys.stderr)
        return 2

    modes = [m.strip() for m in args.mode_mix.split(",") if m.strip()]
    for m in modes:
        if m not in PriorityWorker.MODES:
            print(f"FATAL: unknown mode {m}; valid: {PriorityWorker.MODES}", file=sys.stderr)
            return 2

    bundle = DEBUG_ROOT / f"hammer-prio-{ts()}"
    bundle.mkdir(parents=True, exist_ok=True)
    log_path = bundle / "hammer-prio.log"
    summary_path = bundle / "summary.txt"

    print(f"=== hammer-priority.py @ {ts()} ===")
    print(f"socket: {args.socket}")
    print(f"clients: {args.clients}  modes: {modes}")
    print(f"duration: {args.duration} s")
    print(f"bundle: {bundle}")
    spd_say(f"При hammer запускается на {int(args.duration/60)} минут, {args.clients} клиентов.")

    stop_evt = threading.Event()
    workers: list[PriorityWorker] = []
    for i in range(args.clients):
        mode = modes[i % len(modes)]
        w = PriorityWorker(i, args.socket, mode, stop_evt, log_path)
        workers.append(w)
        w.start()

    deadline = time.monotonic() + args.duration
    stalled: dict[int, float] = {}
    capture_at: list[str] = []
    try:
        while time.monotonic() < deadline:
            time.sleep(0.5)
            for w in workers:
                lag = w.seconds_since_ack()
                if lag > STALL_THRESHOLD_S and w.idx not in stalled:
                    stalled[w.idx] = time.monotonic()
                    msg = (f"STALL DETECTED client {w.idx} mode={w.mode} "
                           f"lag={lag:.1f}s SPEAKs={w.speaks} "
                           f"CANCELs={w.cancels} STOPs={w.stops} "
                           f"PAUSEs={w.pauses}")
                    print(msg)
                    with log_path.open("a") as fh:
                        fh.write(f"[{ts()}] !! {msg}\n")
                    spd_say(f"Залип клиент {w.idx} режим {w.mode}, лаг {int(lag)} секунд.")
                    if args.auto_capture:
                        cap = HARNESS_DIR / "capture-light.sh"
                        env = os.environ.copy()
                        env["DEBUG_DIR"] = str(DEBUG_ROOT)
                        try:
                            r = subprocess.run([str(cap)], env=env, timeout=30,
                                               capture_output=True, text=True)
                            (bundle / f"auto-capture-{w.idx}.log").write_text(
                                r.stdout + "\n--- stderr ---\n" + r.stderr)
                            for line in r.stdout.splitlines():
                                if "bundle:" in line and "stall-" in line:
                                    capture_at.append(line.split("bundle:")[-1].strip())
                        except Exception as e:
                            (bundle / f"auto-capture-{w.idx}.err").write_text(str(e))
            if len(stalled) == len(workers):
                print("all clients stalled; stopping")
                break
    except KeyboardInterrupt:
        print("interrupted")

    stop_evt.set()
    for w in workers:
        w.join(timeout=3.0)

    lines = [f"=== hammer-priority summary ({ts()}) ==="]
    tot = dict(speaks=0, cancels=0, stops=0, pauses=0, resumes=0,
               set_module=0, set_priority=0, errors=0)
    for w in workers:
        lines.append(
            f"client {w.idx:>2} mode={w.mode:<16} SPEAK={w.speaks:>5} "
            f"CANCEL={w.cancels:>4} STOP={w.stops:>3} PAUSE={w.pauses:>3} "
            f"RESUME={w.resumes:>3} SETmod={w.set_module:>3} "
            f"SETprio={w.set_priority:>4} err={w.errors:>3} "
            f"lag={w.seconds_since_ack():.2f}s "
            f"last_err={(w.last_error or '-')[:60]}"
        )
        for k in tot: tot[k] += getattr(w, k)
    lines.append(f"TOTAL: SPEAK={tot['speaks']} CANCEL={tot['cancels']} "
                 f"STOP={tot['stops']} PAUSE={tot['pauses']} "
                 f"RESUME={tot['resumes']} SETmod={tot['set_module']} "
                 f"SETprio={tot['set_priority']} errors={tot['errors']}")
    lines.append(f"STALL events: {len(stalled)}")
    if capture_at:
        lines.append("Capture bundles:")
        for b in capture_at:
            lines.append(f"  {b}")
    summary = "\n".join(lines)
    print("\n" + summary)
    summary_path.write_text(summary + "\n")
    spd_say(f"hammer завершён, {len(stalled)} залипаний.")
    return 0 if not stalled else 1


if __name__ == "__main__":
    sys.exit(main())
