#!/usr/bin/env python3
# isolate-callbacks.py — 2×2 isolation of voicego→speechd→client callback
# delivery: data-mode (TEXT vs SSML) × transport (raw speechd-lib vs
# voicego_orca._SharedConnection). Plus an explicit INDEX_MARK test that
# lets the utterance COMPLETE so 700 (IndexMark) and 702 (END) can fire.
#
# CRITICAL DISCIPLINE: every SPEAK is allowed to COMPLETE without cancel.
# A CANCEL legitimately suppresses END (702 is overwritten by 703), so the
# previous harness's "END missing" reading was confounded by an implicit
# cancel on shutdown. Here we wait 10 s per cell and ONLY then close the
# client.
#
# SAFETY: voicego_orca.factory.fallback_to_speech_dispatcher is monkey-
# patched to a no-op so any silent-return path inside the factory cannot
# rewrite the operator's live ~/.local/share/orca/user-settings.conf.

from __future__ import annotations
import json
import os
import sys
import time
from datetime import datetime
from pathlib import Path
from typing import Any

PROJECT_ROOT = Path(__file__).resolve().parents[2]
sys.path.insert(0, str(PROJECT_ROOT))

import voicego_orca.factory as vof  # noqa: E402
vof.fallback_to_speech_dispatcher = lambda *a, **kw: True  # safety patch

from voicego_orca.factory import _SharedConnection, _voicego_address  # noqa: E402
import speechd  # noqa: E402
from orca.ssml import SSML, SSMLCapabilities  # noqa: E402

DEBUG_ROOT = Path.home() / "code/a11y-stack/voicego-orca/debug"

TEXT = "Один два три четыре пять"


def ts() -> str:
    return datetime.now().strftime("%Y%m%d-%H%M%S")


def make_recorder():
    """Returns (record_list, callback) pair. callback signature matches
    speechd's: (callback_type, index_mark=None)."""
    events: list[tuple[float, str, str | None]] = []
    t0 = time.monotonic()

    def cb(cbtype: Any, index_mark: str | None = None) -> None:
        events.append((time.monotonic() - t0, str(cbtype), index_mark))

    return events, cb


def run_cell(label: str, *,
             client: speechd.SSIPClient,
             data_mode: str,
             body: str) -> dict:
    """Issue one SPEAK on `client`, wait 10 s, return event timeline."""
    client.set_priority(speechd.Priority.TEXT)
    client.set_data_mode(
        speechd.DataMode.SSML if data_mode == "SSML"
        else speechd.DataMode.TEXT
    )
    client.set_output_module("espeak-ng")
    client.set_language("ru")
    client.set_rate(0)
    client.set_pitch(0)
    client.set_volume(0)

    events, cb = make_recorder()
    types = [
        speechd.CallbackType.BEGIN,
        speechd.CallbackType.END,
        speechd.CallbackType.INDEX_MARK,
        speechd.CallbackType.CANCEL,
    ]
    t_send = time.monotonic()
    try:
        client.speak(body, callback=cb, event_types=types)
    except Exception as e:
        return {"cell": label, "data_mode": data_mode,
                "speak_exception": str(e),
                "events": events, "verdict": "FAIL"}

    # WAIT FOR COMPLETION — 10s is plenty for "Один два три четыре пять"
    # (~1.5s synth + a few RT periods of drain).
    time.sleep(10.0)

    has_begin = any("BEGIN" in e[1].upper() for e in events)
    has_end = any("END" in e[1].upper() for e in events)
    has_cancel = any("CANCEL" in e[1].upper() for e in events)
    marks = [e for e in events if "INDEX_MARK" in e[1].upper()]

    verdict = (
        "OK" if has_begin and has_end and not has_cancel
        else "NO_END" if has_begin and not has_end and not has_cancel
        else "CANCELLED" if has_cancel
        else "NO_EVENTS"
    )
    return {
        "cell": label, "data_mode": data_mode, "body": body[:80],
        "events": events,
        "has_BEGIN": has_begin, "has_END": has_end, "has_CANCEL": has_cancel,
        "n_index_marks": len(marks),
        "elapsed_total_s": time.monotonic() - t_send,
        "verdict": verdict,
    }


def _safe_name(label: str) -> str:
    """speechd SET CLIENT_NAME rejects spaces/punctuation (voicego 311);
    keep only [a-zA-Z0-9_]."""
    return "".join(c if c.isalnum() or c == "_" else "_" for c in label)


def cell_raw(label: str, data_mode: str, body: str) -> dict:
    """Raw speechd.SSIPClient — independent of voicego_orca."""
    client = speechd.SSIPClient(f"raw_{_safe_name(label)}",
                                component="probe")
    try:
        return run_cell(label, client=client, data_mode=data_mode, body=body)
    finally:
        try: client.close()
        except Exception: pass


def cell_shared(label: str, data_mode: str, body: str) -> dict:
    """Same speechd lib, but via voicego_orca._SharedConnection's client.

    _SharedConnection's __init__ sets data_mode=SSML; we override here in
    run_cell to expose this axis explicitly.
    """
    _SharedConnection.shutdown()
    conn = _SharedConnection.get()
    if conn._client is None:
        return {"cell": label, "verdict": "PRECONDITION_FAIL"}
    try:
        return run_cell(label,
                        client=conn._client,
                        data_mode=data_mode, body=body)
    finally:
        _SharedConnection.shutdown()


def main_partA() -> list[dict]:
    print(f"=== PART A: 2×2 isolation matrix @ {ts()} ===\n")

    text_body = TEXT
    ssml_body_for_speak = '<speak version="1.0" xml:lang="ru">' + TEXT + '</speak>'
    # For the INDEX_MARK probe, use SSML.markup_text exactly as the factory
    # would; its output is `<speak><mark name="0:N"/>Body</speak>` (one
    # leading mark + text).
    mark_body = SSML.markup_text(TEXT, SSMLCapabilities.MARK)

    cells = [
        ("(1) raw + TEXT  + complete",  "TEXT", text_body, cell_raw),
        ("(2) raw + SSML  + complete",  "SSML", ssml_body_for_speak, cell_raw),
        ("(3) shared + TEXT + complete", "TEXT", text_body, cell_shared),
        ("(4) shared + SSML + complete", "SSML", ssml_body_for_speak, cell_shared),
    ]
    rows: list[dict] = []
    for label, mode, body, fn in cells:
        print(f"--- {label} ---", flush=True)
        r = fn(label, mode, body)
        rows.append(r)
        print(f"  BEGIN={r.get('has_BEGIN')} END={r.get('has_END')} "
              f"CANCEL={r.get('has_CANCEL')} marks={r.get('n_index_marks')} "
              f"verdict={r.get('verdict')}")
        if r.get("events"):
            for t, k, m in r["events"][:6]:
                print(f"    t+{t:.3f}s  {k}  mark={m}")
        print()
        time.sleep(0.5)

    # Index-mark cell — let it complete and verify 700 fires.
    print("--- (5) raw + SSML + marks + complete ---", flush=True)
    r5 = cell_raw("(5) raw + SSML + marks + complete", "SSML", mark_body)
    rows.append(r5)
    print(f"  BEGIN={r5.get('has_BEGIN')} END={r5.get('has_END')} "
          f"CANCEL={r5.get('has_CANCEL')} marks={r5.get('n_index_marks')} "
          f"verdict={r5.get('verdict')}")
    if r5.get("events"):
        for t, k, m in r5["events"][:10]:
            print(f"    t+{t:.3f}s  {k}  mark={m}")
    print()
    return rows


def main_partB() -> dict:
    """Kill voicegod, call _SharedConnection.speak — fallback must fire
    automatically. All targets injected/patched to sandbox."""
    print(f"=== PART B: kill-voicego → automatic fallback @ {ts()} ===\n")

    # Sandbox the fallback target.
    sandbox = DEBUG_ROOT / f"fallback-kill-{ts()}"
    sandbox.mkdir(parents=True, exist_ok=True)
    fake_settings = sandbox / "user-settings.conf"
    fake_settings.write_text(json.dumps({
        "general": {},
        "profiles": {
            "default": {
                "speechServerFactory": "voicego_orca",
                "speechServerInfo": ["voicego-default", "voicego-default"],
            }
        }
    }, indent=2))

    fallback_log: list[tuple[float, str]] = []
    import voicego_orca.fallback as fb

    _orig_fb = vof.fallback_to_speech_dispatcher

    def recording_fallback(reason: str, *args, **kwargs) -> bool:
        # Redirect to the sandboxed real implementation so we exercise the
        # actual rewrite logic — but never against the operator's live file.
        fallback_log.append((time.monotonic(), reason))
        return fb.fallback_to_speech_dispatcher(
            reason=reason,
            settings_path=str(fake_settings),
            reload_speech=lambda: None,
            dconf_writer=lambda: True,
        )

    vof.fallback_to_speech_dispatcher = recording_fallback

    live = Path.home() / ".local/share/orca/user-settings.conf"
    import hashlib
    def md5(p: Path) -> str | None:
        if not p.exists():
            return None
        return hashlib.md5(p.read_bytes()).hexdigest()
    live_md5_before = md5(live)

    import subprocess
    # 1) Connect to live voicego (it is up).
    _SharedConnection.shutdown()
    conn = _SharedConnection.get()
    print(f"  pre-kill: client={'OK' if conn._client else 'NIL'}, "
          f"engines={conn.available_modules()}")

    # 2) Kill voicegod.
    print("  killing voicegod...")
    subprocess.run(["systemctl", "--user", "stop", "voicegod.service"],
                   capture_output=True)
    time.sleep(1.0)

    # 3) SPEAK — this MUST trigger the silent-fallback path internally
    #    because the underlying SSIPClient.speak will fail.
    t_speak = time.monotonic()
    try:
        # _SharedConnection.speak wraps text via SSML.markup_text and calls
        # self._send(self._client.speak, ssml, ...).
        conn.speak("Привет после смерти voicego")
        speak_exc = None
    except Exception as e:
        speak_exc = str(e)
    t_post = time.monotonic()

    # 4) Look at fallback_log for the auto-trigger.
    auto_triggered = bool(fallback_log)
    auto_latency_s = (
        fallback_log[0][0] - t_speak if auto_triggered else None
    )
    print(f"  auto-fallback fired={auto_triggered} "
          f"latency≈{auto_latency_s:.4f}s" if auto_latency_s is not None
          else f"  auto-fallback fired={auto_triggered}")

    # 5) Check sandbox file rewritten + backup exists.
    sandbox_post = json.loads(fake_settings.read_text())
    backups = list(sandbox.glob("user-settings.conf.bak*"))
    sandbox_factory = sandbox_post["profiles"]["default"]["speechServerFactory"]
    print(f"  sandbox file factory: {sandbox_factory}")
    print(f"  sandbox backups: {len(backups)}")

    # 6) Restore voicegod.
    print("  restoring voicegod...")
    subprocess.run(["systemctl", "--user", "start", "voicegod.service"],
                   capture_output=True)
    time.sleep(5.0)

    # 7) Live config md5 — must be unchanged.
    live_md5_after = md5(live)
    live_untouched = live_md5_before == live_md5_after

    # Restore original fallback.
    vof.fallback_to_speech_dispatcher = _orig_fb
    _SharedConnection.shutdown()

    verdict = (
        "OK" if auto_triggered and sandbox_factory == "speechdispatcherfactory"
        and live_untouched and backups
        else "INVESTIGATE"
    )
    return {
        "part": "B kill-voicego → automatic fallback",
        "auto_fallback_triggered": auto_triggered,
        "auto_fallback_latency_s": auto_latency_s,
        "speak_exception": speak_exc,
        "fallback_log_reasons": [r for _, r in fallback_log],
        "sandbox_post_factory": sandbox_factory,
        "n_sandbox_backups": len(backups),
        "live_settings_md5_before": live_md5_before,
        "live_settings_md5_after": live_md5_after,
        "live_settings_untouched": live_untouched,
        "verdict": verdict,
    }


def main() -> int:
    out_dir = DEBUG_ROOT / f"isolate-callbacks-{ts()}"
    out_dir.mkdir(parents=True, exist_ok=True)
    print(f"bundle: {out_dir}\n")

    rows = main_partA()
    bres = main_partB()

    # Summary
    print("\n=== PART A SUMMARY ===")
    for r in rows:
        print(f"  {r['cell']:<46} verdict={r.get('verdict')}")

    print("\n=== PART A DIAGNOSIS ===")
    raw_text = next(r for r in rows if "(1)" in r["cell"])
    raw_ssml = next(r for r in rows if "(2)" in r["cell"])
    sh_text = next(r for r in rows if "(3)" in r["cell"])
    sh_ssml = next(r for r in rows if "(4)" in r["cell"])
    marks_cell = next(r for r in rows if "(5)" in r["cell"])

    def end_(r): return r.get("has_END")

    if end_(raw_text) and end_(raw_ssml) and end_(sh_text) and end_(sh_ssml):
        diag = ("ALL 4 deliver END on completion → previous 'no END' was "
                "the cancel-artefact (cancel suppresses END by spec). "
                "No bug. say_all-style flow viable.")
    elif end_(raw_text) and not end_(raw_ssml):
        diag = ("voicego SSIP emits END for TEXT but NOT for SSML. "
                "BUG in voicego SSML-mode session — Go fix at "
                "internal/server/session.go / internal/ssip.")
    elif end_(raw_text) and end_(raw_ssml) and not end_(sh_ssml):
        diag = ("RAW lib delivers END in both modes; _SharedConnection path "
                "loses END → BUG in voicego_orca Python wrapper.")
    elif not end_(raw_text) and not end_(raw_ssml):
        diag = ("voicego never emits 702 END on a completed utterance → "
                "BUG in voicego Go (OnEnd not called by dispatcher on real "
                "synth completion path).")
    else:
        diag = "Mixed pattern — examine per-row details below."
    print(f"  {diag}")
    print(f"  index marks (cell 5): n_index_marks={marks_cell.get('n_index_marks')}")

    print("\n=== PART B SUMMARY ===")
    print(json.dumps(bres, indent=2, ensure_ascii=False, default=str))

    (out_dir / "report.json").write_text(json.dumps(
        {"partA": rows, "partB": bres, "diagnosis": diag},
        indent=2, ensure_ascii=False, default=str
    ))
    print(f"\nreport: {out_dir / 'report.json'}")

    rows_ok = all(r.get("verdict") == "OK" for r in rows)
    b_ok = bres.get("verdict") == "OK"
    return 0 if rows_ok and b_ok else 1


if __name__ == "__main__":
    sys.exit(main())
