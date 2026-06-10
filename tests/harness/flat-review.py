#!/usr/bin/env python3
# flat-review.py — reproduce owner's REAL symptom: rapid flat review of a
# large text = big blocks + SPEAK+CANCEL storm = worst-case trigger of
# the CGo plugin wedge class.
#
# Owner-critical (2026-06-05): the earlier sayall harness chunked text
# into ~30-char phrases, which is NOT what flat review does. Flat review
# sends LARGE blocks (multi-KB lines / paragraphs) and lets the user
# interrupt them mid-sentence — the engine sees a long Synthesize, gets
# CANCEL'd mid-stream, then immediately gets the NEXT long block. This
# pattern is hypothesised to drive the CGo wedge much harder than
# uniform short utterances.
#
# Sink: NULL (voicego null sink) — owner-instruction: do NOT touch jackd.
# The wedge is sink-independent (proven earlier — engine-internal); null
# sink shows the same wedge / respawn behaviour as JACK, with zero risk
# of hanging jackd.
#
# Talks to a TEST voicegod on /tmp/user/1000/voicego-test/voicego.sock
# (pprof :6061, output_module=null). The OWNER's production voicegod
# (on JACK) is NOT involved.

from __future__ import annotations
import argparse
import json
import os
import random
import socket
import sys
import time
import urllib.request
from datetime import datetime
from pathlib import Path

SOCK = "/tmp/user/1000/voicego-test/voicego.sock"
PPROF = "http://127.0.0.1:6061"

DEBUG_ROOT = Path.home() / "code/a11y-stack/voicego-orca/debug"

# Large blocks (~1k chars each) — flat review of a paragraph.
PARAGRAPH_TEMPLATES = [
    "В начале было слово и слово было у Бога и слово было Бог. Оно было в начале у Бога. "
    "Все чрез Него начало быть и без Него ничто не начало быть что начало быть. "
    "В нём была жизнь и жизнь была свет человеков. И свет во тьме светит и тьма не объяла его. "
    "Был человек посланный от Бога имя ему Иоанн. Он пришёл для свидетельства чтобы свидетельствовать о Свете.",

    "Орка читает текст в режиме плоского просмотра последовательно строка за строкой. "
    "Каждая строка может содержать несколько предложений или быть очень длинной например "
    "абзацем технической документации с терминами и цифрами. Скринридер должен начать "
    "говорить мгновенно а пользователь может прервать чтение клавишей перейти к следующей "
    "строке или назад к предыдущей сколько угодно раз подряд. Это создаёт нагрузку на "
    "синтезатор речи и проверяет реакцию на отмены.",

    "Документация по архитектуре системы описывает компоненты и их взаимодействие. "
    "Каждый модуль имеет интерфейс и реализацию. Интерфейс определяет контракт а реализация "
    "выполняет операции согласно контракту. Тестовое покрытие должно быть выше восьмидесяти "
    "процентов для всех критических путей. Долгие операции должны принимать контекст для "
    "поддержки отмены и таймаутов. Параллельные пути доступа к разделяемому ресурсу должны "
    "быть защищены примитивами синхронизации либо избегать общего состояния.",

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


def make_client(name: str) -> socket.socket:
    s = socket.socket(socket.AF_UNIX, socket.SOCK_STREAM)
    s.connect(SOCK)
    s.settimeout(30)
    def send(line: str) -> str:
        s.sendall((line + "\r\n").encode())
        time.sleep(0.04)
        try:
            return s.recv(4096).decode(errors='replace').strip()
        except Exception:
            return ""
    for ln in [f"SET self CLIENT_NAME u:{name}",
              "SET self OUTPUT_MODULE espeak-ng",
              "SET self LANGUAGE ru",
              "SET self RATE 0",
              "SET self NOTIFICATION BEGIN on",
              "SET self NOTIFICATION END on",
              "SET self NOTIFICATION CANCEL on"]:
        send(ln)
    return s


def drain_socket(s: socket.socket, deadline: float) -> dict:
    """Read SSIP frames until deadline or terminal event."""
    s.settimeout(0.2)
    got = {'begin_at': None, 'end_at': None, 'cancel_at': None,
           'queued_at': None, 'err': None}
    buf = ""
    start = time.monotonic()
    while time.monotonic() < deadline:
        try:
            r = s.recv(4096).decode(errors='replace')
            if not r:
                time.sleep(0.05); continue
            buf += r
            while '\r\n' in buf:
                line, buf = buf.split('\r\n', 1)
                t = time.monotonic() - start
                if '225 OK MESSAGE QUEUED' in line and got['queued_at'] is None:
                    got['queued_at'] = t
                elif '701 BEGIN' in line and got['begin_at'] is None:
                    got['begin_at'] = t
                elif '702 END' in line:
                    got['end_at'] = t
                elif '703 CANC' in line:
                    got['cancel_at'] = t
                elif '502 ERR' in line or '503 ERR' in line:
                    got['err'] = (t, line[:80])
            if got['end_at'] or got['err'] or got['cancel_at']:
                break
        except socket.timeout:
            continue
    return got


def main():
    ap = argparse.ArgumentParser()
    ap.add_argument('--duration', type=float, default=120.0,
                    help='Total stress duration in seconds (default 120)')
    ap.add_argument('--cancel-prob', type=float, default=0.7,
                    help='Probability of interrupting each speak (default 0.7)')
    ap.add_argument('--label', default='flat-review')
    args = ap.parse_args()

    bundle = DEBUG_ROOT / f"flat-review-{datetime.now().strftime('%Y%m%d-%H%M%S')}"
    bundle.mkdir(parents=True, exist_ok=True)
    print(f"=== flat-review stress @ {datetime.now().strftime('%H:%M:%S')} ===")
    print(f"  bundle:    {bundle}")
    print(f"  sock:      {SOCK}")
    print(f"  pprof:     {PPROF}")
    print(f"  duration:  {args.duration}s")
    print(f"  cancel_p:  {args.cancel_prob}")

    rng = random.Random(42)

    # Time series
    samples = []
    cycles = []
    wedges = 0
    respawns_observed = 0

    t_start = time.monotonic()
    n_speak = 0; n_cancel = 0; n_complete = 0; n_err = 0
    last_sample = t_start

    while time.monotonic() - t_start < args.duration:
        # Pick a block: 60% large paragraph, 40% multi-paragraph blob
        if rng.random() < 0.6:
            text = rng.choice(PARAGRAPH_TEMPLATES)
        else:
            # join 2-3 paragraphs into a large block
            n = rng.randint(2, 3)
            text = " ".join(rng.sample(PARAGRAPH_TEMPLATES, n))

        s = make_client(f"flat:{n_speak}")
        s.sendall(b"SPEAK\r\n")
        try:
            ok = s.recv(4096).decode(errors='replace').strip()
        except Exception:
            ok = "(no recv)"
        n_speak += 1
        send_t = time.monotonic()
        s.sendall((text + "\r\n.\r\n").encode("utf-8"))

        # Decide cancel timing
        will_cancel = rng.random() < args.cancel_prob
        cancel_delay = 0.5 + rng.random() * 1.5  # 0.5-2s into synth

        # Drain events
        cycle_deadline = time.monotonic() + 8.0  # max 8s per cycle
        events = {'begin_at': None, 'end_at': None, 'cancel_at': None,
                  'queued_at': None, 'err': None}
        buf = ""
        t_cycle_start = time.monotonic()
        cancelled = False
        s.settimeout(0.2)
        while time.monotonic() < cycle_deadline:
            # cancel mid-stream
            if will_cancel and not cancelled and (time.monotonic() - send_t) > cancel_delay:
                try:
                    s.sendall(b"CANCEL\r\n")
                    cancelled = True
                except Exception:
                    pass
            try:
                r = s.recv(4096).decode(errors='replace')
                if not r:
                    time.sleep(0.02); continue
                buf += r
                while '\r\n' in buf:
                    line, buf = buf.split('\r\n', 1)
                    t = time.monotonic() - send_t
                    if '225 OK MESSAGE QUEUED' in line and events['queued_at'] is None:
                        events['queued_at'] = t
                    elif '701 BEGIN' in line and events['begin_at'] is None:
                        events['begin_at'] = t
                    elif '702 END' in line:
                        events['end_at'] = t
                    elif '703 CANC' in line:
                        events['cancel_at'] = t
                    elif '502 ERR' in line or '503 ERR' in line:
                        events['err'] = (t, line[:80])
                if events['end_at'] is not None or events['err'] is not None or events['cancel_at'] is not None:
                    break
            except socket.timeout:
                continue
        try: s.close()
        except Exception: pass

        if events['err']:
            n_err += 1
            if 'engine wedge' in (events['err'][1] or ''):
                wedges += 1
        elif events['cancel_at'] is not None:
            n_cancel += 1
        elif events['end_at'] is not None:
            n_complete += 1

        cycles.append({
            "i": n_speak,
            "text_len": len(text),
            "begin_at": round(events['begin_at'], 3) if events['begin_at'] else None,
            "end_at": round(events['end_at'], 3) if events['end_at'] else None,
            "cancel_at": round(events['cancel_at'], 3) if events['cancel_at'] else None,
            "err": events['err'],
        })

        # Periodic sample
        if time.monotonic() - last_sample > 10:
            wc = wedge_counters()
            t_rel = time.monotonic() - t_start
            samples.append({
                "t_s": round(t_rel, 1),
                "n_speak": n_speak,
                "n_complete": n_complete,
                "n_cancel": n_cancel,
                "n_err": n_err,
                "wedges_total": wedges,
                "streams_in_flight": wc.get("streams_in_flight"),
                "active_triples": wc.get("active_triples"),
            })
            print(f"  t+{t_rel:>3.0f}s  speaks={n_speak} complete={n_complete} "
                  f"cancel={n_cancel} err={n_err} wedges={wedges} "
                  f"sif={wc.get('streams_in_flight')} at={wc.get('active_triples')}",
                  flush=True)
            last_sample = time.monotonic()

        # short gap before next block
        time.sleep(0.05)

    # Final summary
    print(f"\n=== RESULT ===")
    print(f"  total speaks:    {n_speak}")
    print(f"  completed:       {n_complete}")
    print(f"  cancelled:       {n_cancel}")
    print(f"  errors:          {n_err}")
    print(f"  wedge errors:    {wedges}")
    # Hiccup analysis: longest stretch of consecutive errors
    err_runs = []
    cur = 0
    for c in cycles:
        if c['err']:
            cur += 1
        else:
            if cur > 0: err_runs.append(cur); cur = 0
    if cur > 0: err_runs.append(cur)
    print(f"  consecutive err runs: {sorted(err_runs, reverse=True)[:5]}")

    (bundle / "report.json").write_text(json.dumps({
        "args": vars(args),
        "samples": samples,
        "cycles": cycles,
        "totals": {
            "n_speak": n_speak,
            "n_complete": n_complete,
            "n_cancel": n_cancel,
            "n_err": n_err,
            "wedges": wedges,
            "err_runs": err_runs,
        },
    }, indent=2, ensure_ascii=False, default=str))
    print(f"\nreport: {bundle / 'report.json'}")


if __name__ == "__main__":
    main()
