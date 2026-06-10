#!/usr/bin/env python3
# audio-gate.py — per-engine RELEASE GATE for voicego.
#
# For every TTS engine known to voicegod, this harness:
#
#   1. Opens a raw SSIP connection to the voicegod UNIX socket.
#      (NOT speechd.SSIPClient — that asserts on voice enums, and we want
#      to drive arbitrary SET OUTPUT_MODULE / SET LANGUAGE / SET
#      SYNTHESIS_VOICE / SPEAK lines.)
#   2. Tees the cloop dsnoop SHM (the same buffer alsa_in is reading into
#      JACK) with `arecord -D cloop -f S16_LE -r 48000 -c 2`. This is a
#      parallel-capture probe: it does NOT take cloop away from alsa_in;
#      JACK keeps playing the audio out to the owner's speakers.
#   3. Sends a known-good Russian phrase ("Тест звука <engine>") and waits
#      the capture window out.
#   4. Computes RMS over the captured WAV (Python stdlib: wave + struct +
#      math). Verdict:
#         PASS         RMS > --rms-threshold (default 200)
#         FAIL         RMS < 50               (silent — engine broken)
#         INCONCLUSIVE in between             (re-run with longer window)
#         NEEDS_MODEL  ListSynthesisVoices empty after SET OUTPUT_MODULE
#                      → engine binary present but model files missing
#                      (the piper case on this box).
#
# Methodology baseline (from the cloop diagnostic, 2026-06-02):
#       aplay -D default 1 kHz tone                 RMS  6 532
#       spd-say -l ru -P important "Привет"         RMS  1 490
#       voicego rhvoice (ru, "Привет от RHVoice")   RMS    881   PASS
#       voicego espeak  (ru)                        RMS    827   PASS
#       voicego espeak-ng (en)                      RMS  3 335   PASS
#       voicego espeak-ng (ru)                      RMS      0   FAIL  ← gate target
#
# Exit code:
#       0  — all NON-NEEDS_MODEL engines PASS
#       1  — at least one FAIL
#       2  — harness internal error (bad socket, no arecord, etc.)
#
# spd-say announces every probe so the blind owner hears progress on the
# spd channel (parallel to the cloop capture).
#
# Author: voicego test team. Standalone — no project Python deps.

from __future__ import annotations

import argparse
import json
import math
import os
import shutil
import socket
import struct
import subprocess
import sys
import time
import wave
from dataclasses import dataclass, field, asdict
from datetime import datetime
from pathlib import Path
from typing import Optional


# ---------- defaults ----------

DEFAULT_SOCKET = f"/run/user/{os.getuid()}/voicego/voicego.sock"
DEFAULT_THRESHOLD = 200          # RMS > this  → PASS
SILENT_CEILING    = 50           # RMS < this  → FAIL
DEFAULT_CAPTURE_S = 5.0
DEFAULT_PER_ENGINE_TIMEOUT = 30.0
DEFAULT_REPORT_DIR = Path.home() / "code/a11y-stack/voicego-orca/debug"

# Engines + the known-good voice/language we'll probe each with.
# Voice is the WIRE token sent in `SET self SYNTHESIS_VOICE …` (SSIP
# accepts the engine-internal display name OR a BCP-47 lang code; we use
# the names that were known to work in the cloop diagnostic).
DEFAULT_ENGINES = [
    # name         lang   voice           known-good phrase
    # PURE-RUSSIAN, NO LATIN — mixed-script phrases trigger libespeak's
    # auto-language detection and produce a false PASS on the espeak-ng
    # silent-Russian bug. Verified 2026-06-02: "Тест звука espeak-ng" gave
    # RMS=2415 on unfixed binary; "Привет проверка одного двух трёх четырёх
    # пяти" gave RMS=0 on same binary. The gate MUST use pure-Russian.
    ("espeak-ng",  "ru",  "Russian",      "Привет проверка одного двух трёх четырёх пяти"),
    ("espeak",     "ru",  "Russian",      "Привет проверка одного двух трёх четырёх пяти"),
    ("rhvoice",    "ru",  "Irina",        "Привет проверка одного двух трёх четырёх пяти"),
    ("piper",      "ru",  "default",      "Привет проверка одного двух трёх четырёх пяти"),
]


# ---------- result type ----------

@dataclass
class EngineResult:
    engine: str
    language: str
    voice: str
    phrase: str
    rms: float = 0.0
    verdict: str = "INCONCLUSIVE"   # PASS | FAIL | INCONCLUSIVE | NEEDS_MODEL | ERROR
    detail: str = ""
    wav_path: str = ""
    voices_seen: int = 0
    elapsed_s: float = 0.0


# ---------- SSIP wire (raw, byte-level) ----------

class SSIPClient:
    """
    Minimal SSIP client. speech-dispatcher's wire is line-oriented CR-LF,
    multi-line responses end with a `<code>-...` continuation and a
    terminating `<code> ...`. We only need a tiny subset:

        SET self CLIENT_NAME <ident>
        SET self OUTPUT_MODULE <engine>
        SET self LANGUAGE <lang>
        SET self SYNTHESIS_VOICE <voice>
        LIST SYNTHESIS_VOICES
        SPEAK     (then body, then '.\\r\\n')
        QUIT

    Reuse across engines: we open ONE connection, do CLIENT_NAME once,
    then probe each engine with SET OUTPUT_MODULE + SET … + SPEAK.
    """

    def __init__(self, socket_path: str, ident: str = "audio-gate"):
        self.path = socket_path
        self.ident = ident
        self._sock: Optional[socket.socket] = None
        self._buf = b""

    def __enter__(self):
        self.connect()
        return self

    def __exit__(self, *exc):
        try:
            self.quit()
        except Exception:
            pass

    def connect(self):
        s = socket.socket(socket.AF_UNIX, socket.SOCK_STREAM)
        s.settimeout(10.0)
        s.connect(self.path)
        self._sock = s
        # Set a friendly client name so server logs are legible. The shape
        # 'user:app:component' matches what speechd expects.
        self.cmd(f"SET self CLIENT_NAME audio-gate:gate:{self.ident}")

    def _send(self, data: bytes):
        assert self._sock is not None
        self._sock.sendall(data)

    def _readline(self) -> bytes:
        assert self._sock is not None
        while b"\r\n" not in self._buf:
            chunk = self._sock.recv(4096)
            if not chunk:
                raise RuntimeError("ssip: server closed connection")
            self._buf += chunk
        line, _, rest = self._buf.partition(b"\r\n")
        self._buf = rest
        return line

    def _read_reply(self) -> tuple[int, list[str]]:
        """
        SSIP replies: every line starts with a 3-digit code; a trailing
        space → final line, a hyphen → continuation. Returns (code, lines).
        """
        lines: list[str] = []
        while True:
            raw = self._readline().decode("utf-8", errors="replace")
            if len(raw) < 4 or not raw[:3].isdigit():
                raise RuntimeError(f"ssip: malformed reply line {raw!r}")
            code = int(raw[:3])
            sep = raw[3]
            payload = raw[4:]
            lines.append(payload)
            if sep == " ":
                return code, lines
            if sep != "-":
                raise RuntimeError(f"ssip: bad separator in {raw!r}")

    def cmd(self, line: str) -> tuple[int, list[str]]:
        self._send(line.encode("utf-8") + b"\r\n")
        return self._read_reply()

    def speak(self, body: str) -> tuple[int, list[str]]:
        """SPEAK + body + terminator. Returns the SPEAK reply (the queued
        msg id, code 225). We do NOT wait for END/CANCEL — the gate sleeps
        the capture window instead, simpler and robust to engine quirks."""
        self._send(b"SPEAK\r\n")
        code, _lines = self._read_reply()
        if code != 230:
            # 230 = OK, RECEIVING DATA. Anything else means SPEAK refused.
            raise RuntimeError(f"ssip: SPEAK refused, code={code}")
        # Body: escape leading '.' as '..' per SSIP. Multi-line phrases use
        # \r\n; ours are single-line.
        safe = body.replace("\r\n", "\n").replace("\n", "\r\n")
        if safe.startswith("."):
            safe = "." + safe
        self._send(safe.encode("utf-8") + b"\r\n.\r\n")
        return self._read_reply()

    def list_synthesis_voices(self) -> list[str]:
        code, lines = self.cmd("LIST SYNTHESIS_VOICES")
        if code != 249:
            return []
        # Each continuation line is "<name>\t<lang>\t<variant>" (speechd
        # SDX format). Drop the final summary line and return names.
        out: list[str] = []
        for ln in lines[:-1]:  # last line is the summary "OK"
            name = ln.split("\t", 1)[0].strip()
            if name:
                out.append(name)
        return out

    def quit(self):
        if self._sock is None:
            return
        try:
            self._send(b"QUIT\r\n")
            # Don't bother parsing the bye; just close.
        except Exception:
            pass
        try:
            self._sock.close()
        finally:
            self._sock = None


# ---------- capture + RMS ----------

def start_capture(wav_path: Path, duration_s: float) -> subprocess.Popen:
    """Spawn `arecord -D cloop -f S16_LE -r 48000 -c 2 -d <N> <wav>`. The
    process exits on its own after duration_s; we wait() on it."""
    cmd = [
        "arecord", "-D", "cloop",
        "-f", "S16_LE", "-r", "48000", "-c", "2",
        "-d", str(int(math.ceil(duration_s))),
        "-q",
        str(wav_path),
    ]
    return subprocess.Popen(cmd, stdout=subprocess.DEVNULL, stderr=subprocess.PIPE)


def compute_rms(wav_path: Path) -> float:
    """Mean-square RMS over the WAV's PCM. Stdlib only. Returns 0.0 on a
    zero-frame file (the silent-synth case captures nothing audible)."""
    with wave.open(str(wav_path), "rb") as wf:
        n = wf.getnframes()
        if n == 0:
            return 0.0
        sw = wf.getsampwidth()
        nc = wf.getnchannels()
        raw = wf.readframes(n)
    if sw != 2:
        # only S16 supported (matches arecord -f S16_LE)
        return 0.0
    # interleaved int16 little-endian
    nsamples = len(raw) // 2
    if nsamples == 0:
        return 0.0
    # struct.unpack returns a tuple of all samples (across channels). We
    # compute RMS over the whole stream, which matches the diagnostic's
    # convention.
    vals = struct.unpack("<" + "h" * nsamples, raw)
    # Use math.fsum for numerical stability on long captures.
    sq = math.fsum(float(v) * float(v) for v in vals)
    return math.sqrt(sq / nsamples)


# ---------- announcer (spd-say so the owner hears progress) ----------

def announce(msg: str, prio: str = "important") -> None:
    """Fire-and-forget spd-say. Failures are silent; the owner just
    wouldn't hear that particular announce."""
    if shutil.which("spd-say") is None:
        return
    try:
        subprocess.Popen(
            ["spd-say", "-l", "ru", "-P", prio, msg],
            stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL,
        )
    except Exception:
        pass


# ---------- one engine probe ----------

def probe_engine(
    socket_path: str,
    engine: str,
    language: str,
    voice: str,
    phrase: str,
    capture_s: float,
    rms_threshold: float,
    report_dir: Path,
    per_engine_timeout: float,
) -> EngineResult:
    ts = datetime.now().strftime("%Y%m%d-%H%M%S")
    wav_path = Path(f"/tmp/audio-gate-{engine}-{ts}.wav")
    res = EngineResult(
        engine=engine,
        language=language,
        voice=voice,
        phrase=phrase,
        wav_path=str(wav_path),
    )
    t0 = time.monotonic()

    announce(f"проверка {engine}")

    try:
        with SSIPClient(socket_path, ident=engine) as cli:
            # 1. Bind to the engine. voicegod codes (matches ssip(5)):
            #       216 OK OUTPUT MODULE SET    — success
            #       4xx                        — engine unknown / not loaded
            code, lines = cli.cmd(f"SET self OUTPUT_MODULE {engine}")
            if code != 216:
                # 4xx is the "module not in catalog / not loaded" family —
                # voicegod returns 422 when the engine is disabled in TOML
                # or its binary is missing. Treat the same as a missing
                # model: present-but-unusable, not a release-gate failure.
                if 400 <= code < 500:
                    res.verdict = "NEEDS_MODEL"
                    res.detail = (
                        f"SET OUTPUT_MODULE refused (code {code}): "
                        + (lines[-1] if lines else "engine disabled or absent")
                    )
                    return res
                res.verdict = "ERROR"
                res.detail = f"SET OUTPUT_MODULE refused: code={code}"
                return res

            # 2. Catalog probe. If LIST returns empty, the engine binary is
            #    present but has no usable voices (the piper-without-ONNX
            #    case). Don't FAIL — report NEEDS_MODEL.
            voices = cli.list_synthesis_voices()
            res.voices_seen = len(voices)
            if not voices:
                res.verdict = "NEEDS_MODEL"
                res.detail = "LIST SYNTHESIS_VOICES returned empty catalog"
                return res

            # 3. Set language + voice. These may legitimately fall back at
            #    the server (catalog-aware fallback as of v2.0.3) — we
            #    accept any non-fatal code.
            cli.cmd(f"SET self LANGUAGE {language}")
            cli.cmd(f"SET self SYNTHESIS_VOICE {voice}")
            cli.cmd("SET self PRIORITY important")

            # 4. Start capture BEFORE SPEAK so we don't miss the first
            #    chunk. arecord opens cloop, then the producer plays out;
            #    cloop is parallel-snoop, so alsa_in keeps feeding JACK.
            cap = start_capture(wav_path, capture_s)

            # 5. SPEAK the phrase. Don't wait for END — sleep the capture
            #    window instead. voicegod replies 225 OK MESSAGE QUEUED on
            #    success; the body-terminator reply may be 225 or 226 (OK
            #    MESSAGE PRINTED for non-queued).
            try:
                code, _ = cli.speak(phrase)
                if code not in (225, 226):
                    res.verdict = "ERROR"
                    res.detail = f"SPEAK reply unexpected code={code}"
                    cap.terminate()
                    return res
            except Exception as e:
                cap.terminate()
                res.verdict = "ERROR"
                res.detail = f"SPEAK raised: {e!r}"
                return res

            # 6. Wait for arecord to exit (it self-terminates after -d N).
            try:
                cap.wait(timeout=per_engine_timeout)
            except subprocess.TimeoutExpired:
                cap.terminate()
                cap.wait(timeout=2.0)
                res.verdict = "ERROR"
                res.detail = "arecord did not exit within per_engine_timeout"
                return res

            if not wav_path.exists() or wav_path.stat().st_size == 0:
                res.verdict = "ERROR"
                res.detail = "capture wav missing/empty"
                return res

            # 7. RMS.
            rms = compute_rms(wav_path)
            res.rms = rms
            if rms > rms_threshold:
                res.verdict = "PASS"
                res.detail = f"RMS {rms:.1f} > {rms_threshold:.0f}"
            elif rms < SILENT_CEILING:
                res.verdict = "FAIL"
                res.detail = f"RMS {rms:.1f} < {SILENT_CEILING} — engine silent"
            else:
                res.verdict = "INCONCLUSIVE"
                res.detail = (
                    f"RMS {rms:.1f} between {SILENT_CEILING} and "
                    f"{rms_threshold:.0f} — rerun with longer capture"
                )

    except Exception as e:
        res.verdict = "ERROR"
        res.detail = f"{type(e).__name__}: {e}"

    finally:
        res.elapsed_s = round(time.monotonic() - t0, 3)
        announce(f"{engine} {res.verdict.lower()}")

    return res


# ---------- summary ----------

def print_table(results: list[EngineResult]) -> None:
    print()
    print(f"{'engine':<12} {'lang':<5} {'voice':<14} {'RMS':>8}  verdict")
    print(f"{'-'*12} {'-'*5} {'-'*14} {'-'*8}  {'-'*14}")
    for r in results:
        print(f"{r.engine:<12} {r.language:<5} {r.voice:<14} "
              f"{r.rms:>8.1f}  {r.verdict}    {r.detail}")
    print()


def overall_exit_code(results: list[EngineResult]) -> int:
    # Gate: every non-NEEDS_MODEL engine must PASS. ERROR + FAIL +
    # INCONCLUSIVE all fail the gate.
    for r in results:
        if r.verdict == "NEEDS_MODEL":
            continue
        if r.verdict != "PASS":
            return 1
    return 0


# ---------- main ----------

def main() -> int:
    ap = argparse.ArgumentParser(description=__doc__,
                                 formatter_class=argparse.RawDescriptionHelpFormatter)
    ap.add_argument("--socket", default=DEFAULT_SOCKET,
                    help="voicego UNIX socket path")
    ap.add_argument("--rms-threshold", type=float, default=DEFAULT_THRESHOLD,
                    help="RMS strictly above this = PASS (default 200)")
    ap.add_argument("--capture-duration", type=float, default=DEFAULT_CAPTURE_S,
                    help="seconds of cloop capture per engine (default 5.0)")
    ap.add_argument("--engines", default="",
                    help="comma-separated engine names (default: all known)")
    ap.add_argument("--per-engine-timeout", type=float,
                    default=DEFAULT_PER_ENGINE_TIMEOUT,
                    help="hard timeout per engine in seconds (default 30)")
    ap.add_argument("--report-dir", default=str(DEFAULT_REPORT_DIR),
                    help="root for the audio-gate-<ts>/report.json output")
    args = ap.parse_args()

    if shutil.which("arecord") is None:
        print("FATAL: arecord not in $PATH; alsa-utils required", file=sys.stderr)
        return 2

    if not Path(args.socket).exists():
        print(f"FATAL: voicegod socket not found: {args.socket}", file=sys.stderr)
        return 2

    # Resolve engine list.
    if args.engines.strip():
        wanted = {e.strip() for e in args.engines.split(",") if e.strip()}
        selected = [e for e in DEFAULT_ENGINES if e[0] in wanted]
        unknown = wanted - {e[0] for e in DEFAULT_ENGINES}
        if unknown:
            print(f"FATAL: unknown engines: {sorted(unknown)}", file=sys.stderr)
            return 2
    else:
        selected = list(DEFAULT_ENGINES)

    announce("аудио-проверка запущена")

    ts_root = datetime.now().strftime("%Y%m%d-%H%M%S")
    out_dir = Path(args.report_dir) / f"audio-gate-{ts_root}"
    out_dir.mkdir(parents=True, exist_ok=True)

    results: list[EngineResult] = []
    for (engine, lang, voice, phrase) in selected:
        print(f"[probe] {engine} (lang={lang} voice={voice}) … ",
              end="", flush=True)
        r = probe_engine(
            socket_path=args.socket,
            engine=engine,
            language=lang,
            voice=voice,
            phrase=phrase,
            capture_s=args.capture_duration,
            rms_threshold=args.rms_threshold,
            report_dir=out_dir,
            per_engine_timeout=args.per_engine_timeout,
        )
        results.append(r)
        print(f"{r.verdict} (RMS={r.rms:.1f}, {r.elapsed_s:.2f}s)")

    print_table(results)

    # Write JSON report.
    report = {
        "ts": ts_root,
        "socket": args.socket,
        "rms_threshold": args.rms_threshold,
        "silent_ceiling": SILENT_CEILING,
        "capture_duration_s": args.capture_duration,
        "engines": [asdict(r) for r in results],
    }
    report_path = out_dir / "report.json"
    with report_path.open("w", encoding="utf-8") as f:
        json.dump(report, f, ensure_ascii=False, indent=2)
    print(f"[report] {report_path}")

    rc = overall_exit_code(results)
    if rc == 0:
        announce("гейт пройден")
    else:
        announce("гейт провален")
    return rc


if __name__ == "__main__":
    sys.exit(main())
