#!/usr/bin/env python3
"""Record a short voice clip from the default microphone and transcribe it
locally with faster-whisper (Chinese). Prints only the recognized text."""
import argparse
import subprocess
import sys
import tempfile
import os

from faster_whisper import WhisperModel


def main():
    ap = argparse.ArgumentParser()
    ap.add_argument("--seconds", type=float, default=5.0)
    ap.add_argument("--model", default="tiny")
    args = ap.parse_args()

    with tempfile.NamedTemporaryFile(suffix=".wav", delete=False) as tmp:
        wav = tmp.name
    try:
        cmd = [
            "arecord", "-q", "-D", "default",
            "-f", "S16_LE", "-r", "16000", "-c", "1",
            "-d", str(max(1, int(round(args.seconds)))), wav,
        ]
        res = subprocess.run(cmd, stdout=subprocess.DEVNULL, stderr=subprocess.PIPE)
        if res.returncode != 0:
            print("录音失败：" + res.stderr.decode(errors="ignore").strip()[:120], file=sys.stderr)
            return 1
        model = WhisperModel(args.model, device="cpu", compute_type="int8")
        segments, _ = model.transcribe(wav, language="zh", vad_filter=True)
        text = "".join(seg.text for seg in segments).strip()
        print(text)
        return 0
    finally:
        try:
            os.unlink(wav)
        except OSError:
            pass


if __name__ == "__main__":
    sys.exit(main())
