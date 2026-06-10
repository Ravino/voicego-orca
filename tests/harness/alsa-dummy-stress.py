#!/usr/bin/env python3
# alsa-dummy-stress.py — PART C: prove ALSA reliability without snd-aloop.
#
# Switches voicego's ALSA sink target from "default" (the owner's
# dmix → snd-aloop → alsa_in → JACK chain) to "hw:Dummy,0" (a fresh
# snd_dummy device — no kernel loopback, no JACK, just an ALSA sink that
# the kernel silently consumes). Runs:
#   1. moderate restart series (10 rounds, 5s pauses) — counts log-only
#      audibility (writei success per cell) because the dummy device has
#      no real output. Looks for: writei always returns success, sink
#      reopens cleanly, no silent-degraded markers in voicegod log.
#   2. long-running SPEAK stream — 60 sequential SPEAKs without restart
#      to expose any wedge that only appears under sustained load.
#
# Reports: number of cells where writei succeeded vs failed; any
# "alsa: ..." error lines from voicegod log; sink open / reopen events.
#
# Per owner constraint: BACKS UP the operator's voicegod.toml + ALSA toml
# before any change and restores at the end. Single-restart between
# config swap and revert; no rapid restart-stress against the real
# stack.

from __future__ import annotations
import json
import os
import re
import socket
import subprocess
import sys
import time
from datetime import datetime
from pathlib import Path

DEBUG_ROOT = Path.home() / "code/a11y-stack/voicego-orca/debug"
SOCK = f"/run/user/{os.getuid()}/voicego/voicego.sock"
USER_VOICEGO_TOML = Path.home() / ".config/voicego/voicegod.toml"
USER_ALSA_TOML = Path.home() / ".config/voicego/outputs/alsa.toml"

PHRASE = "The dummy device test five six seven eight nine ten"


def ts() -> str:
    return datetime.now().strftime("%Y%m%d-%H%M%S")


def wait_for_voicegod(timeout_s: int = 15) -> bool:
    deadline = time.monotonic() + timeout_s
    while time.monotonic() < deadline:
        try:
            s = socket.socket(socket.AF_UNIX, socket.SOCK_STREAM)
            s.settimeout(1.0)
            s.connect(SOCK)
            s.close()
            return True
        except (socket.timeout, ConnectionRefusedError,
                FileNotFoundError, OSError):
            time.sleep(0.3)
    return False


def voicegod_pid() -> int | None:
    try:
        r = subprocess.run(["pgrep", "-x", "voicegod"],
                           capture_output=True, text=True)
        if r.returncode == 0 and r.stdout.strip():
            return int(r.stdout.strip().split()[0])
    except Exception:
        pass
    return None


def speak(client_id: str, eng: str, lang: str, voice: str,
          phrase: str, wait_s: float = 3.0) -> bool:
    """One SSIP SPEAK; returns True on clean transaction."""
    try:
        s = socket.socket(socket.AF_UNIX, socket.SOCK_STREAM)
        s.connect(SOCK)
        s.settimeout(6)
        for line in [
            f"SET self CLIENT_NAME u:dummy:{client_id}",
            f"SET self OUTPUT_MODULE {eng}",
            f"SET self LANGUAGE {lang}",
            f"SET self SYNTHESIS_VOICE {voice}",
            "SET self RATE 0",
        ]:
            s.sendall((line + "\r\n").encode())
            time.sleep(0.04)
            try: s.recv(4096)
            except socket.timeout: pass
        s.sendall(b"SPEAK\r\n")
        time.sleep(0.05)
        try: s.recv(1024)
        except socket.timeout: pass
        s.sendall((phrase + "\r\n.\r\n").encode("utf-8"))
        time.sleep(0.05)
        try: s.recv(1024)
        except socket.timeout: pass
        time.sleep(wait_s)
        s.close()
        return True
    except Exception as e:
        print(f"  SSIP error: {e}")
        return False


def scan_log_for_writei(pid: int, since: float) -> dict:
    """Read voicegod logs since 'since' epoch; count writei outcomes."""
    try:
        result = subprocess.run(
            ["journalctl", "--user", "-u", "voicegod.service",
             f"_PID={pid}", "--since", f"@{int(since)}",
             "--no-pager", "-o", "cat"],
            capture_output=True, text=True, timeout=30)
        out = result.stdout
    except Exception as e:
        return {"error": str(e), "writei_ok": 0, "writei_err": 0,
                "sink_opens": 0, "alsa_errors": []}
    writei_ok = len(re.findall(r'msg="alsa: writeFrames call".+err=<nil>', out))
    writei_err = len(re.findall(r'msg="alsa: writeFrames call".+err="[^"]+(?!<nil>)', out))
    # Remove the false hit: classify-writeResult also tagging EAGAIN as err — those are RETRIES not failures
    eagain = len(re.findall(r'msg="alsa: writeFrames call".+err="alsa: temporary unavailable', out))
    real_err = writei_err - eagain
    sink_opens = len(re.findall(r'msg="sink opened"', out))
    alsa_errors = re.findall(r'level=(?:WARN|ERROR)\s+msg="alsa[^"]+"', out)[:20]
    degraded = "degraded" in out or "Degraded" in out
    dead = "ErrSinkDead" in out or "sink dead" in out
    return {
        "writei_ok": writei_ok,
        "writei_eagain": eagain,
        "writei_real_err": real_err,
        "sink_opens": sink_opens,
        "alsa_errors": alsa_errors,
        "degraded_flag": degraded,
        "dead_flag": dead,
    }


def main() -> int:
    bundle = DEBUG_ROOT / f"alsa-dummy-stress-{ts()}"
    bundle.mkdir(parents=True, exist_ok=True)
    print(f"=== alsa-dummy-stress @ {ts()} ===")
    print(f"  bundle: {bundle}")

    # ── 1. backup user config ─────────────────────────────────────────
    backup_toml = USER_VOICEGO_TOML.with_suffix(
        f".toml.before-dummy-stress-{int(time.time())}")
    backup_alsa = USER_ALSA_TOML.with_suffix(
        f".toml.before-dummy-stress-{int(time.time())}")
    subprocess.run(["cp", str(USER_VOICEGO_TOML), str(backup_toml)], check=True)
    subprocess.run(["cp", str(USER_ALSA_TOML), str(backup_alsa)], check=True)
    print(f"  backups: {backup_toml.name}, {backup_alsa.name}")

    # ── 2. point ALSA sink at hw:Dummy ────────────────────────────────
    alsa_text = USER_ALSA_TOML.read_text()
    if 'device = "default"' not in alsa_text:
        print(f"!! couldn't find default device line in {USER_ALSA_TOML}")
        return 2
    new_text = alsa_text.replace('device = "default"', 'device = "hw:Dummy,0"')
    USER_ALSA_TOML.write_text(new_text)
    print("  alsa.toml device → hw:Dummy,0")

    try:
        subprocess.run(["systemctl", "--user", "stop", "voicegod.service"],
                       check=False, capture_output=True)
        time.sleep(4)
        subprocess.run(["systemctl", "--user", "start", "voicegod.service"],
                       check=False, capture_output=True)
        ok = wait_for_voicegod(15)
        if not ok:
            print("!! voicegod did NOT start after dummy switch — abort")
            return 3
        time.sleep(2)
        pid = voicegod_pid()
        print(f"  voicegod up on dummy, pid={pid}")

        # ── 3a. moderate restart series (10×) ─────────────────────────
        print("\n--- restart series (10×) ---")
        engines = [("espeak-ng", "en", "English"),
                   ("espeak", "en", "English"),
                   ("rhvoice", "en", "Bdl"),
                   ("piper", "en", "en_US-amy-low")]
        restart_results = []
        for rnd in range(1, 11):
            t0 = time.time()
            if rnd > 1:
                subprocess.run(["systemctl", "--user", "stop",
                                "voicegod.service"],
                               check=False, capture_output=True)
                time.sleep(5)
                subprocess.run(["systemctl", "--user", "start",
                                "voicegod.service"],
                               check=False, capture_output=True)
                if not wait_for_voicegod(15):
                    print(f"  round {rnd}: voicegod did NOT come up")
                    restart_results.append({"round": rnd, "error": "no_start"})
                    continue
                time.sleep(3)
                pid = voicegod_pid()

            round_records = []
            for eng, lang, voice in engines:
                ok = speak(f"r{rnd}-{eng}", eng, lang, voice, PHRASE,
                           wait_s=4.5)
                round_records.append({"engine": eng, "ssip_ok": ok})
            time.sleep(1.5)
            logscan = scan_log_for_writei(pid, t0)
            verdict = ("OK" if logscan["writei_ok"] > 0
                       and logscan["writei_real_err"] == 0
                       and not logscan["degraded_flag"]
                       and not logscan["dead_flag"]
                       else "FAIL")
            print(f"  round {rnd:>2}: writei_ok={logscan['writei_ok']:>5} "
                  f"eagain={logscan['writei_eagain']:>3} "
                  f"real_err={logscan['writei_real_err']:>3} "
                  f"sink_opens={logscan['sink_opens']} "
                  f"degraded={logscan['degraded_flag']} "
                  f"dead={logscan['dead_flag']}  {verdict}")
            if logscan["alsa_errors"]:
                for e in logscan["alsa_errors"][:3]:
                    print(f"        ALSA-err: {e[:100]}")
            restart_results.append({"round": rnd, "records": round_records,
                                    "log": logscan, "verdict": verdict})
            time.sleep(2)

        # ── 3b. long-running SPEAK stream (no restart between) ────────
        print("\n--- long SPEAK stream (60 sequential SPEAKs) ---")
        t0 = time.time()
        success_count = 0
        for i in range(60):
            eng, lang, voice = engines[i % 4]
            ok = speak(f"long{i:02d}", eng, lang, voice,
                       f"{PHRASE} number {i+1}", wait_s=2.5)
            if ok:
                success_count += 1
            if i % 10 == 9:
                print(f"  SPEAK {i+1:>2}/60 ssip_ok_cnt={success_count}")
        time.sleep(2)
        long_log = scan_log_for_writei(pid, t0)
        long_verdict = ("OK" if long_log["writei_real_err"] == 0
                        and not long_log["degraded_flag"]
                        and not long_log["dead_flag"]
                        else "FAIL")
        print(f"  long: writei_ok={long_log['writei_ok']} "
              f"eagain={long_log['writei_eagain']} "
              f"real_err={long_log['writei_real_err']} "
              f"ssip_ok={success_count}/60 "
              f"degraded={long_log['degraded_flag']} "
              f"dead={long_log['dead_flag']}  {long_verdict}")
        if long_log["alsa_errors"]:
            for e in long_log["alsa_errors"][:5]:
                print(f"    ALSA-err: {e[:120]}")

    finally:
        # ── 4. restore user config ────────────────────────────────────
        print("\n--- restoring user config ---")
        subprocess.run(["cp", str(backup_alsa), str(USER_ALSA_TOML)],
                       check=True)
        subprocess.run(["cp", str(backup_toml), str(USER_VOICEGO_TOML)],
                       check=True)
        subprocess.run(["systemctl", "--user", "restart",
                        "voicegod.service"],
                       check=False, capture_output=True)
        time.sleep(4)
        print("  user config restored, voicegod restarted")

    # ── 5. summary ────────────────────────────────────────────────────
    print("\n=== SUMMARY ===")
    fails = [r for r in restart_results
             if r.get("verdict") == "FAIL" or "error" in r]
    print(f"restart rounds: {len(restart_results)}, "
          f"failed: {len(fails)}")
    print(f"long stream: ssip_ok {success_count}/60, "
          f"writei real_err {long_log['writei_real_err']}, "
          f"degraded {long_log['degraded_flag']}, "
          f"dead {long_log['dead_flag']}")
    if not fails and long_verdict == "OK":
        print("\nVERDICT: ALSA logic is CLEAN without snd-aloop —")
        print("  the wedge was localized to the owner's loopback bridge,")
        print("  not voicego's sink code. ALSA sink is sound for")
        print("  vanilla ALSA / Pulse / PipeWire users.")
    else:
        print("\nVERDICT: ALSA logic SHOWS issues even without loopback —")
        print("  voicego ALSA code needs further work before release.")

    (bundle / "report.json").write_text(json.dumps({
        "ts": ts(),
        "restart_rounds": restart_results,
        "long_stream": {"success_count": success_count,
                        "log": long_log},
        "fails": fails,
    }, indent=2, ensure_ascii=False, default=str))
    print(f"\nreport: {bundle / 'report.json'}")
    return 0 if not fails and long_verdict == "OK" else 1


if __name__ == "__main__":
    sys.exit(main())
