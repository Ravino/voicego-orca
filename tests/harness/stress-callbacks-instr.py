#!/usr/bin/env python3
# stress-callbacks-instr.py — same 60-cycle stress (seed=42) as
# stress-callbacks.py, with the speechd RECEIVE path instrumented:
#
#   - _SSIP_Connection._recv_message wrapped: every 7xx frame is captured
#     with timestamp + code + data (msg_id, client_id continuations).
#   - _callback_handler.__call__ wrapped: every dispatch is captured with
#     timestamp + msg_id + client_id_in_frame + expected self._client_id
#     + whether the lookup found a registered callback.
#
# After the stress, for each NO_BEGIN cycle we cross-reference:
#   (a) Was a 701 frame received during the cycle window?
#   (b) What client_id did that frame carry vs the client's self._client_id?
#   (c) Did the dispatcher fire __call__ for that 701? Did it find a
#       registered callback for that msg_id?
#
# This tells us WHERE the 701 dies: on the wire, in parse, in the
# client_id mismatch check, in the callback lookup, or in the user
# callback itself.
#
# NO system speechd library edit: we monkey-patch on the LIVE instance
# (or on the class via type()) so /usr/lib/python3/dist-packages is
# untouched. Reverted to original at teardown.

from __future__ import annotations
import array
import json
import os
import random
import sys
import threading
import time
import wave
from datetime import datetime
from pathlib import Path

PROJECT_ROOT = Path(__file__).resolve().parents[2]
sys.path.insert(0, str(PROJECT_ROOT))

import voicego_orca.factory as vof  # noqa: E402
vof.fallback_to_speech_dispatcher = lambda *a, **kw: True

from voicego_orca.factory import _SharedConnection  # noqa: E402
import speechd  # noqa: E402

import numpy as np  # noqa: E402
import jack  # noqa: E402

DEBUG_ROOT = Path.home() / "code/a11y-stack/voicego-orca/debug"

PHRASES = [
    "Раз два три четыре пять шесть семь восемь девять десять",
    "Окно браузера открыто",
    "Сообщение электронной почты от Иван Иванов",
    "Список из десяти элементов один два три четыре пять",
    "Текстовое поле редактирования ввод текста",
    "Кнопка применить активна",
]

CALLBACK_TYPES = [
    speechd.CallbackType.BEGIN,
    speechd.CallbackType.END,
    speechd.CallbackType.CANCEL,
    speechd.CallbackType.INDEX_MARK,
]

# ── instrumentation shared state ────────────────────────────────────────
recv_log: list[dict] = []
dispatch_log: list[dict] = []
_log_lock = threading.Lock()


def install_instrumentation(client: speechd.SSIPClient) -> dict:
    """Install wrappers on the live client. Returns the original objects
    so the harness can restore them at teardown."""
    saved = {}

    # ── 1) wrap _SSIP_Connection._recv_message on this instance ────────
    conn = client._conn
    orig_recv = conn._recv_message

    def wrapped_recv():
        try:
            code, msg, data = orig_recv()
        except Exception as e:
            with _log_lock:
                recv_log.append({"t": time.monotonic(),
                                 "error": f"recv_exc:{e}"})
            raise
        if code is not None and 700 <= code < 800:
            with _log_lock:
                recv_log.append({
                    "t": time.monotonic(),
                    "code": code, "msg": msg,
                    "data": list(data) if data else [],
                })
        return code, msg, data

    conn._recv_message = wrapped_recv
    saved["recv"] = (conn, orig_recv)

    # ── 2) wrap callback handler with logging __call__ + add_callback ──
    orig_handler = client._callback_handler

    class LoggingHandler:
        def __init__(self, wrapped):
            self._wrapped = wrapped
            # Mirror the upstream attributes so anything that introspects
            # the handler still sees them.
            self._client_id = wrapped._client_id

        def __call__(self, msg_id, client_id, type, **kwargs):
            with _log_lock:
                dispatch_log.append({
                    "t": time.monotonic(),
                    "msg_id": msg_id,
                    "client_id_in_frame": client_id,
                    "type": str(type),
                    "kwargs": dict(kwargs),
                    "self_client_id": self._wrapped._client_id,
                    "client_id_matches":
                        client_id == self._wrapped._client_id,
                    "msg_id_registered":
                        msg_id in self._wrapped._callbacks,
                })
            return self._wrapped(msg_id, client_id, type, **kwargs)

        def add_callback(self, msg_id, callback, event_types):
            with _log_lock:
                dispatch_log.append({
                    "t": time.monotonic(),
                    "op": "add_callback",
                    "msg_id": msg_id,
                })
            return self._wrapped.add_callback(msg_id, callback, event_types)

    new_handler = LoggingHandler(orig_handler)
    client._callback_handler = new_handler
    conn.set_callback(new_handler)
    saved["handler"] = (client, conn, orig_handler)
    return saved


def restore_instrumentation(saved: dict) -> None:
    conn, orig_recv = saved["recv"]
    conn._recv_message = orig_recv
    client, conn, orig_handler = saved["handler"]
    client._callback_handler = orig_handler
    conn.set_callback(orig_handler)


# ── JACK monitor ────────────────────────────────────────────────────────
class Mon:
    def __init__(self, source="voicego:out_1"):
        self.client = jack.Client(f"si_{os.getpid()}")
        self.inp = self.client.inports.register("monL")
        self._buf: array.array = array.array("f")
        self._lock = threading.Lock()
        self._active = threading.Event()

        @self.client.set_process_callback
        def proc(_):
            if self._active.is_set():
                with self._lock:
                    self._buf.extend(self.inp.get_array())

        self.client.activate()
        try:
            self.client.connect(source, self.inp.name)
        except jack.JackError as e:
            self.close()
            raise RuntimeError(f"jack connect {source}: {e}") from e

    def start_window(self):
        with self._lock:
            self._buf = array.array("f")
        self._active.set()

    def stop_window(self):
        self._active.clear()
        time.sleep(0.02)
        with self._lock:
            return np.array(self._buf, dtype=np.float32)

    def close(self):
        self._active.clear()
        try:
            self.client.deactivate()
            self.client.close()
        except Exception:
            pass


def ts() -> str:
    return datetime.now().strftime("%Y%m%d-%H%M%S")


# ── main stress (mirrors stress-callbacks.py exactly) ───────────────────
def main() -> int:
    bundle = DEBUG_ROOT / f"stress-instr-{ts()}"
    bundle.mkdir(parents=True, exist_ok=True)
    print(f"=== stress-instr @ {ts()} ===")
    print(f"  bundle: {bundle}")

    rng = random.Random(42)

    _SharedConnection.shutdown()
    conn = _SharedConnection.get()
    if conn._client is None:
        print("voicego unreachable; abort")
        return 2

    print(f"  self._client_id = {conn._client._client_id}")
    saved = install_instrumentation(conn._client)
    print("  instrumentation installed (recv + handler wrapped)")

    # baseline SET commands BEFORE the cycle loop, same as stress-callbacks
    conn._client.set_output_module("espeak-ng")
    conn._client.set_language("ru")
    conn._client.set_rate(0)
    conn._client.set_pitch(0)
    conn._client.set_volume(0)

    mon = Mon()

    rows: list[dict] = []
    n_cycles = 60

    for i in range(n_cycles):
        pattern = rng.choice(["C", "C", "C", "F", "F", "M"])
        phrase = rng.choice(PHRASES)
        events: list[tuple[float, str, str | None]] = []
        t0 = time.monotonic()

        def cb(cbtype, index_mark=None, _evs=events, _t0=t0):
            _evs.append((time.monotonic() - _t0, str(cbtype), index_mark))

        mon.start_window()
        t_cycle_start = time.monotonic()
        try:
            conn.speak(phrase, callback=cb, event_types=CALLBACK_TYPES)
            speak_ok = True
        except Exception as e:
            speak_ok = False
            events.append((time.monotonic() - t0, f"SPEAK_EXC:{e}", None))

        if pattern == "C":
            time.sleep(0.35)
            try: conn._client.cancel()
            except Exception: pass
            time.sleep(0.4)
        elif pattern == "F":
            time.sleep(3.8)
        elif pattern == "M":
            time.sleep(0.4)
            try:
                conn._client.set_output_module(
                    rng.choice(["espeak-ng", "espeak", "rhvoice"])
                )
                conn._client.speak(".", callback=cb,
                                   event_types=CALLBACK_TYPES)
            except Exception as e:
                events.append((time.monotonic() - t0, f"M_EXC:{e}", None))
            time.sleep(0.7)
            try: conn._client.set_output_module("espeak-ng")
            except Exception: pass

        arr = mon.stop_window()
        t_cycle_end = time.monotonic()
        peak = float(np.max(np.abs(arr))) if arr.size else 0.0

        has_begin = any("BEGIN" in e[1].upper() for e in events)
        has_end = any("END" in e[1].upper() and "CANC" not in e[1].upper()
                      for e in events)
        has_cancel = any("CANCEL" in e[1].upper() for e in events)

        rows.append({
            "i": i, "pattern": pattern, "phrase": phrase[:50],
            "t_start_mono": t_cycle_start, "t_end_mono": t_cycle_end,
            "has_BEGIN": has_begin, "has_END": has_end,
            "has_CANCEL": has_cancel, "peak": peak,
            "speak_ok": speak_ok, "n_events": len(events),
        })
        print(f"  cycle {i:>3}  pat={pattern} BEGIN={int(has_begin)} "
              f"END={int(has_end)} CANCEL={int(has_cancel)} peak={peak:.2f}",
              flush=True)

        time.sleep(0.15)

    mon.close()
    restore_instrumentation(saved)
    _SharedConnection.shutdown()

    # ── correlation ────────────────────────────────────────────────────
    print("\n=== CORRELATION (NO_BEGIN cycles) ===")
    no_begin_rows = [r for r in rows if not r["has_BEGIN"]]
    print(f"  NO_BEGIN cycles: {len(no_begin_rows)}/{len(rows)}")

    findings: list[dict] = []
    for r in no_begin_rows:
        t_start = r["t_start_mono"]
        t_end = r["t_end_mono"]
        recvs_in_window = [
            e for e in recv_log
            if "code" in e and t_start <= e["t"] <= t_end
        ]
        dispatches_in_window = [
            e for e in dispatch_log
            if "type" in e and t_start <= e["t"] <= t_end
        ]
        adds_in_window = [
            e for e in dispatch_log
            if e.get("op") == "add_callback"
            and t_start <= e["t"] <= t_end
        ]
        recv_701 = [e for e in recvs_in_window if e.get("code") == 701]
        disp_701 = [e for e in dispatches_in_window
                    if "BEGIN" in e.get("type", "").upper()]

        # Previous cycle pattern (for "module switch precedes drop" check)
        prev_pat = rows[r["i"] - 1]["pattern"] if r["i"] > 0 else None
        finding = {
            "cycle": r["i"], "pattern": r["pattern"],
            "prev_pattern": prev_pat,
            "recv_701_count": len(recv_701),
            "dispatch_BEGIN_count": len(disp_701),
            "add_callback_count": len(adds_in_window),
            "recv_701_frames": [
                {"t_rel": e["t"] - t_start,
                 "data": e["data"],
                 "msg": e["msg"]}
                for e in recv_701
            ],
            "dispatch_BEGIN_details": [
                {"t_rel": e["t"] - t_start,
                 "msg_id": e["msg_id"],
                 "client_id_in_frame": e["client_id_in_frame"],
                 "self_client_id": e["self_client_id"],
                 "client_id_matches": e["client_id_matches"],
                 "msg_id_registered": e["msg_id_registered"]}
                for e in disp_701
            ],
            "add_callback_msg_ids": [e["msg_id"] for e in adds_in_window],
        }
        findings.append(finding)
        print(f"\n  --- cycle {r['i']} pat={r['pattern']} "
              f"(prev={prev_pat}) ---")
        print(f"    recv_701 frames: {len(recv_701)}")
        for e in recv_701:
            print(f"      t+{e['t']-t_start:.3f}s data={e['data']} "
                  f"msg={e['msg']}")
        print(f"    dispatcher BEGIN calls: {len(disp_701)}")
        for e in disp_701:
            print(f"      t+{e['t']-t_start:.3f}s msg_id={e['msg_id']} "
                  f"client_id={e['client_id_in_frame']} "
                  f"self={e['self_client_id']} "
                  f"match={e['client_id_matches']} "
                  f"registered={e['msg_id_registered']}")
        print(f"    add_callback msg_ids: "
              f"{[e['msg_id'] for e in adds_in_window]}")

    print("\n=== AGGREGATE PATTERNS ===")
    n_no_recv = sum(1 for f in findings if f["recv_701_count"] == 0)
    n_recv_no_disp = sum(
        1 for f in findings
        if f["recv_701_count"] > f["dispatch_BEGIN_count"]
    )
    n_disp_mismatch = sum(
        1 for f in findings
        for d in f["dispatch_BEGIN_details"]
        if not d["client_id_matches"]
    )
    n_disp_unregistered = sum(
        1 for f in findings
        for d in f["dispatch_BEGIN_details"]
        if not d["msg_id_registered"]
    )
    n_prev_M = sum(1 for f in findings if f["prev_pattern"] == "M")

    print(f"  NO_BEGIN cycles: {len(findings)}")
    print(f"  ... with prev cycle = M (module switch): {n_prev_M}")
    print(f"  ... where NO 701 was received on wire: {n_no_recv}")
    print(f"  ... where 701 received but dispatch missed: {n_recv_no_disp}")
    print(f"  ... where dispatch called with mismatched client_id: "
          f"{n_disp_mismatch}")
    print(f"  ... where dispatch saw unregistered msg_id: "
          f"{n_disp_unregistered}")

    (bundle / "report.json").write_text(json.dumps({
        "rows": rows,
        "findings": findings,
        "aggregate": {
            "no_begin_count": len(findings),
            "prev_pat_M": n_prev_M,
            "no_recv": n_no_recv,
            "recv_but_no_disp": n_recv_no_disp,
            "disp_client_id_mismatch": n_disp_mismatch,
            "disp_unregistered_msg_id": n_disp_unregistered,
        },
        "recv_log_total": len(recv_log),
        "dispatch_log_total": len(dispatch_log),
    }, indent=2, ensure_ascii=False, default=str))
    print(f"\nreport: {bundle / 'report.json'}")
    return 0


if __name__ == "__main__":
    sys.exit(main())
