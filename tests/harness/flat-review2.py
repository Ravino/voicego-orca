#!/usr/bin/env python3
# flat-review2.py — owner-realistic SPEAK+CANCEL on a PERSISTENT
# client (like Orca's _SharedConnection). Null sink, test voicegod.
#
# Each cycle:
#   - large block (~1k chars)
#   - SPEAK on the persistent client
#   - sleep cancel_delay (small — null sink synthesises fast)
#   - CANCEL (drops the in-flight synth)
#   - next block
#
# All over the SAME socket / client_id / triple worker. This mirrors
# what voicego_orca._SharedConnection does (and what Orca does on top
# of it). The previous flat-review.py created a new socket per cycle
# which spawned a fresh triple every time and never exercised the
# reuse-with-cancel pattern.

from __future__ import annotations
import argparse
import json
import os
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

PARAGRAPHS = [
    "В начале было слово и слово было у Бога и слово было Бог. Оно было в начале у Бога. "
    "Все чрез Него начало быть и без Него ничто не начало быть что начало быть. "
    "В нём была жизнь и жизнь была свет человеков. И свет во тьме светит и тьма не объяла его.",

    "Орка читает текст в режиме плоского просмотра последовательно строка за строкой. "
    "Каждая строка может содержать несколько предложений или быть очень длинной например "
    "абзацем технической документации с терминами и цифрами. Скринридер должен начать "
    "говорить мгновенно а пользователь может прервать чтение клавишей перейти к следующей "
    "строке или назад к предыдущей сколько угодно раз подряд.",

    "Документация по архитектуре системы описывает компоненты и их взаимодействие. "
    "Каждый модуль имеет интерфейс и реализацию. Интерфейс определяет контракт а реализация "
    "выполняет операции согласно контракту. Тестовое покрытие должно быть выше восьмидесяти "
    "процентов для всех критических путей. Долгие операции должны принимать контекст для "
    "поддержки отмены и таймаутов.",

    "Технические термины часто встречаются в текстах информатики. Например конкурентность "
    "это способность системы обрабатывать несколько задач за один промежуток времени. "
    "Параллельность это одновременное выполнение этих задач. Атомарная операция это "
    "операция которая либо полностью выполнена либо не выполнена вовсе без промежуточных "
    "видимых состояний. Барьер памяти упорядочивает обращения к памяти разными процессорами.",
]


def wedge_counters() -> dict:
    try:
        body = urllib.request.urlopen(f"{PPROF}/debug/wedge", timeout=1).read().decode()
        return {l.split('=')[0]: int(l.split('=')[1]) for l in body.splitlines() if '=' in l}
    except Exception:
        return {}


def main():
    ap = argparse.ArgumentParser()
    ap.add_argument('--duration', type=float, default=120.0)
    ap.add_argument('--cancel-prob', type=float, default=0.7)
    ap.add_argument('--cancel-delay-min', type=float, default=0.05,
                    help='Min cancel delay after SPEAK (default 50 ms)')
    ap.add_argument('--cancel-delay-max', type=float, default=0.3,
                    help='Max cancel delay (default 300 ms)')
    ap.add_argument('--label', default='flat2')
    args = ap.parse_args()

    bundle = DEBUG_ROOT / f"flat-review2-{datetime.now().strftime('%Y%m%d-%H%M%S')}"
    bundle.mkdir(parents=True, exist_ok=True)
    print(f"=== flat-review2 @ {datetime.now().strftime('%H:%M:%S')} ===")
    print(f"  bundle:    {bundle}")
    print(f"  duration:  {args.duration}s")
    print(f"  cancel_p:  {args.cancel_prob}  delay [{args.cancel_delay_min}-{args.cancel_delay_max}]s")

    rng = random.Random(42)

    # ONE persistent client
    s = socket.socket(socket.AF_UNIX, socket.SOCK_STREAM)
    s.connect(SOCK); s.settimeout(30)
    def send(line: str):
        s.sendall((line + "\r\n").encode()); time.sleep(0.03)
        try: return s.recv(4096).decode(errors='replace').strip()
        except: return ""
    for ln in [f"SET self CLIENT_NAME u:{args.label}",
              "SET self OUTPUT_MODULE espeak-ng",
              "SET self LANGUAGE ru",
              "SET self RATE 0",
              "SET self NOTIFICATION BEGIN on",
              "SET self NOTIFICATION END on",
              "SET self NOTIFICATION CANCEL on"]:
        send(ln)
    print(f"  setup OK on persistent client\n")

    # Background reader — collect ALL frames into a queue
    frames = []
    frames_lock = threading.Lock()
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
                        with frames_lock:
                            frames.append((time.monotonic(), line))
            except socket.timeout:
                continue
            except Exception:
                break
    t = threading.Thread(target=reader, daemon=True); t.start()

    samples = []
    cycles = []
    wedges = 0

    t_start = time.monotonic()
    n_speak = 0
    last_sample = t_start
    counts = {'begin': 0, 'end': 0, 'cancel': 0, 'err': 0, 'queued': 0}

    while time.monotonic() - t_start < args.duration:
        # Block selection
        if rng.random() < 0.7:
            text = rng.choice(PARAGRAPHS)
        else:
            text = " ".join(rng.sample(PARAGRAPHS, 2))
        s.sendall(b"SPEAK\r\n"); time.sleep(0.02)
        s.sendall((text + "\r\n.\r\n").encode("utf-8"))
        n_speak += 1
        send_t = time.monotonic()

        will_cancel = rng.random() < args.cancel_prob
        cancel_delay = args.cancel_delay_min + rng.random() * (args.cancel_delay_max - args.cancel_delay_min)

        if will_cancel:
            time.sleep(cancel_delay)
            try: s.sendall(b"CANCEL\r\n")
            except Exception: pass
            # small tail to let events drain
            time.sleep(0.05)
        else:
            # full read — wait for END (max 8s)
            wait_end = time.monotonic() + 8
            while time.monotonic() < wait_end:
                time.sleep(0.1)
                with frames_lock:
                    if any('702 END' in f[1] for f in frames[-30:]):
                        break

        cycles.append({
            "i": n_speak,
            "text_len": len(text),
            "will_cancel": will_cancel,
            "cancel_delay": round(cancel_delay, 3) if will_cancel else None,
        })

        if time.monotonic() - last_sample > 10:
            # Count frames since last sample
            with frames_lock:
                window = [f for f in frames if f[0] > last_sample - 0.5]
            counts_window = {'begin': 0, 'end': 0, 'cancel': 0, 'err': 0}
            for ft, fl in window:
                if '701 BEGIN' in fl: counts_window['begin'] += 1
                elif '702 END' in fl: counts_window['end'] += 1
                elif '703 CANC' in fl: counts_window['cancel'] += 1
                elif '502 ERR' in fl or '503 ERR' in fl: counts_window['err'] += 1
            wc = wedge_counters()
            t_rel = time.monotonic() - t_start
            samples.append({
                "t_s": round(t_rel, 1),
                "n_speak": n_speak,
                "begin_window": counts_window['begin'],
                "end_window": counts_window['end'],
                "cancel_window": counts_window['cancel'],
                "err_window": counts_window['err'],
                "streams_in_flight": wc.get("streams_in_flight"),
                "active_triples": wc.get("active_triples"),
            })
            print(f"  t+{t_rel:>3.0f}s  speaks={n_speak}  win: B={counts_window['begin']} "
                  f"E={counts_window['end']} C={counts_window['cancel']} ERR={counts_window['err']}  "
                  f"sif={wc.get('streams_in_flight')} at={wc.get('active_triples')}",
                  flush=True)
            last_sample = time.monotonic()

    stop.set(); t.join(timeout=1); s.close()

    # Final analysis
    total = {'begin': 0, 'end': 0, 'cancel': 0, 'err': 0, 'err_lines': []}
    for ft, fl in frames:
        if '701 BEGIN' in fl: total['begin'] += 1
        elif '702 END' in fl: total['end'] += 1
        elif '703 CANC' in fl: total['cancel'] += 1
        elif '502 ERR' in fl or '503 ERR' in fl:
            total['err'] += 1
            total['err_lines'].append(fl[:120])
            if 'engine wedge' in fl: wedges += 1

    print(f"\n=== RESULT ===")
    print(f"  speaks issued:   {n_speak}")
    print(f"  701 BEGIN:       {total['begin']}")
    print(f"  702 END:         {total['end']}")
    print(f"  703 CANCEL:      {total['cancel']}")
    print(f"  5xx ERR:         {total['err']}")
    print(f"  engine wedges:   {wedges}")
    if total['err_lines']:
        print(f"  sample errors:")
        for e in total['err_lines'][:5]:
            print(f"    {e}")

    (bundle / "report.json").write_text(json.dumps({
        "args": vars(args),
        "samples": samples,
        "cycles": cycles,
        "totals": {
            "n_speak": n_speak,
            "begin": total['begin'],
            "end": total['end'],
            "cancel": total['cancel'],
            "err": total['err'],
            "wedges": wedges,
        },
    }, indent=2, ensure_ascii=False, default=str))
    print(f"\nreport: {bundle / 'report.json'}")


if __name__ == "__main__":
    main()
