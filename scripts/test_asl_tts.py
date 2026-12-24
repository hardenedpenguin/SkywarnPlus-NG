#!/usr/bin/env python3
"""
Diagnostic script for asl-tts (asl3-tts package) used by SkywarnPlus-NG.

Example:
    scripts/test_asl_tts.py
    scripts/test_asl_tts.py --node 546050 --voice en_US-kristin-medium.onnx
    scripts/test_asl_tts.py --voice male
"""

from __future__ import annotations

import argparse
import shutil
import subprocess
import sys
import tempfile
from pathlib import Path

DEFAULT_VOICE = "en_US-kristin-medium.onnx"
MALE_VOICE = "en_US-john-medium.onnx"
NORMAN_VOICE = "en_US-norman-medium.onnx"
LEGACY_DEFAULT_VOICE = "en_US-amy-low.onnx"
PRESETS = {
    "male": MALE_VOICE,
    "female": DEFAULT_VOICE,
}
# Same soft fallbacks as pick_asl_tts_voice (asl3-tts packaged-voice transitions).
SOFT_FALLBACKS = {
    "male": (NORMAN_VOICE, DEFAULT_VOICE, LEGACY_DEFAULT_VOICE),
    MALE_VOICE: (NORMAN_VOICE, DEFAULT_VOICE, LEGACY_DEFAULT_VOICE),
    NORMAN_VOICE: (DEFAULT_VOICE, MALE_VOICE, LEGACY_DEFAULT_VOICE),
    LEGACY_DEFAULT_VOICE: (DEFAULT_VOICE, MALE_VOICE, NORMAN_VOICE),
}


def _voice_ready(voices_dir: Path, model_name: str) -> bool:
    path = voices_dir / model_name
    return path.is_file() and Path(str(path) + ".json").is_file()


def _resolve_model_name(voice_raw: str) -> str:
    key = voice_raw.strip().lower()
    if key in PRESETS:
        return PRESETS[key]
    name = voice_raw.strip()
    return name if name.endswith(".onnx") else f"{name}.onnx"


def main() -> int:
    parser = argparse.ArgumentParser(description="Test asl-tts installation")
    parser.add_argument("--binary", default="asl-tts", help="asl-tts command")
    parser.add_argument(
        "--voice",
        default=DEFAULT_VOICE,
        help="Voice filename or preset (male/female)",
    )
    parser.add_argument("--voices-dir", default="/var/lib/piper-tts", help="Piper voices directory")
    parser.add_argument("--node", type=int, default=1, help="AllStar node number")
    args = parser.parse_args()

    binary = shutil.which(args.binary) or args.binary
    if not Path(binary).is_file() and not shutil.which(args.binary):
        print(f"✗ asl-tts not found: {args.binary}")
        print("  Install the asl3-tts package.")
        return 1
    print(f"✓ asl-tts: {binary}")

    voices_dir = Path(args.voices_dir)
    voice_raw = args.voice.strip()
    voice_key = voice_raw.lower()
    # Prefer .onnx for -v so older asl-tts and 3.0+ both accept the argument.
    if voice_key == "custom":
        voice_arg = "custom"
        print("✓ Voice: custom (resolved by /etc/asl3-tts/asl3-tts.conf)")
    else:
        model_name = _resolve_model_name(voice_raw)
        if not _voice_ready(voices_dir, model_name):
            for alt in SOFT_FALLBACKS.get(voice_key, ()) + SOFT_FALLBACKS.get(model_name, ()):
                if _voice_ready(voices_dir, alt):
                    print(f"! Voice {model_name} missing; falling back to {alt}")
                    model_name = alt
                    break
            else:
                voice_path = voices_dir / model_name
                print(f"✗ Voice missing: {voice_path} (+ .json sidecar)")
                if voice_key == "female" or model_name == DEFAULT_VOICE:
                    print("  Hint: apt install asl3-tts-voice-kristin")
                elif voice_key == "male" or model_name == MALE_VOICE:
                    print("  Hint: apt install asl3-tts-voice-john")
                return 1
        voice_arg = model_name
        print(f"✓ Voice: {voice_raw} -> {voice_arg}")

    with tempfile.TemporaryDirectory(prefix="swp-tts-") as tmp:
        base = Path(tmp) / "test"
        cmd = [
            binary,
            "-n",
            str(args.node),
            "-t",
            "This is a SkywarnPlus test of asl-tts.",
            "-v",
            voice_arg,
            "-f",
            str(base),
        ]
        print("Running:", " ".join(cmd))
        try:
            subprocess.run(cmd, check=True, capture_output=True, text=True, timeout=120)
        except subprocess.CalledProcessError as exc:
            print(f"✗ asl-tts failed: {(exc.stderr or exc.stdout or exc).strip()}")
            return 1
        ul = base.with_suffix(".ul")
        if not ul.is_file() or ul.stat().st_size == 0:
            print("✗ asl-tts did not produce .ul output")
            return 1
        print(f"✓ Generated {ul} ({ul.stat().st_size} bytes)")

    print("✓ asl-tts appears to be working")
    return 0


if __name__ == "__main__":
    sys.exit(main())
