#!/usr/bin/env python3
# listening-samples.py — play through voicego SSIP for owner to hear.
# 6 samples: espeak-ng (ru, en), espeak-legacy ru, piper (ru denis, en amy),
# rhvoice (ru Irina, en Bdl). Owner judges voice + language correctness.

from __future__ import annotations
import os
import socket
import subprocess
import sys
import time

SOCK = f"/run/user/{os.getuid()}/voicego/voicego.sock"


def spd(msg: str) -> None:
    try:
        subprocess.run(["spd-say", "-w", "-l", "ru", "-P", "important", msg],
                       timeout=5, check=False)
    except Exception:
        pass


def speak(eng: str, lang: str, voice: str, phrase: str,
          wait_s: float = 4.0) -> None:
    print(f"  → {eng:<10} {lang:<3} voice={voice:<22} text=«{phrase}»",
          flush=True)
    s = socket.socket(socket.AF_UNIX, socket.SOCK_STREAM)
    try:
        s.connect(SOCK)
        s.settimeout(5)
        for line in [
            f"SET self CLIENT_NAME u:listen-{eng}-{lang}",
            f"SET self OUTPUT_MODULE {eng}",
            f"SET self LANGUAGE {lang}",
            f"SET self SYNTHESIS_VOICE {voice}",
            "SET self RATE 0",
        ]:
            s.sendall((line + "\r\n").encode())
            time.sleep(0.05)
            try:
                s.recv(4096)
            except socket.timeout:
                pass
        s.sendall(b"SPEAK\r\n")
        time.sleep(0.05)
        try:
            s.recv(1024)
        except socket.timeout:
            pass
        s.sendall((phrase + "\r\n.\r\n").encode())
        time.sleep(0.05)
        try:
            s.recv(1024)
        except socket.timeout:
            pass
        time.sleep(wait_s)
    finally:
        s.close()


SAMPLES = [
    ("espeak-ng", "ru", "Russian",
     "Привет. Это эспик эн джи на русском языке."),
    ("espeak-ng", "en", "English",
     "Hello. This is espeak ng speaking English."),
    ("espeak",    "ru", "Russian",
     "Привет. Это классический эспик на русском."),
    ("piper",     "ru", "ru_RU-denis-medium",
     "Привет. Это пайпер. Голос Денис."),
    ("piper",     "en", "en_US-amy-low",
     "Hello. This is piper with the voice of Amy."),
    ("rhvoice",   "ru", "Irina",
     "Привет. Это эр эйч войс. Голос Ирина."),
    ("rhvoice",   "en", "Bdl",
     "Hello. This is r h voice in English."),
]


def main() -> int:
    print("=== listening-samples ===\n")
    spd("Прослушивание. Семь сэмплов через войс его.")
    time.sleep(1.0)
    for i, (eng, lang, voice, phrase) in enumerate(SAMPLES, 1):
        spd(f"Семпл {i}. {eng}, {lang}.")
        time.sleep(0.4)
        # piper has cold-load — needs longer wait
        wait = 8.0 if eng == "piper" else 5.0
        speak(eng, lang, voice, phrase, wait_s=wait)
        time.sleep(1.5)
    spd("Прослушивание завершено.")
    print("\n=== done — owner judges voice + language correctness ===")
    return 0


if __name__ == "__main__":
    sys.exit(main())
