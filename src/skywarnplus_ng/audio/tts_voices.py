"""
Piper voice catalog and install helpers for asl-tts (ASL3 / supermon-ng convention).
"""

from __future__ import annotations

import json
import logging
import re
import subprocess
from importlib import resources
from pathlib import Path
from typing import Any

logger = logging.getLogger(__name__)

DEFAULT_REGIONS = [
    "Americas",
    "Europe",
    "Asia-Pacific",
    "Middle East & Africa",
    "Other",
]

# asl3-tts 3.0-5+: asl3-tts depends on asl3-tts-voice-kristin (preset female, the default);
# preset male is en_US-john-medium (asl3-tts-voice-john). Earlier 3.0 builds shipped
# en_US-norman-medium as male (now a transitional package), and pre-3.0 shipped amy-low.
ASL_TTS_DEFAULT_VOICE = "en_US-kristin-medium.onnx"
ASL_TTS_MALE_VOICE = "en_US-john-medium.onnx"
ASL_TTS_RETIRED_NORMAN_VOICE = "en_US-norman-medium.onnx"
ASL_TTS_LEGACY_DEFAULT_VOICE = "en_US-amy-low.onnx"
ASL_TTS_VOICE_PRESETS: dict[str, str | None] = {
    "male": ASL_TTS_MALE_VOICE,
    "female": ASL_TTS_DEFAULT_VOICE,
    "custom": None,  # resolved by /etc/asl3-tts/asl3-tts.conf
}

# Packaged voice files may be symlinks from voices_dir into the asl3-tts package tree.
TRUSTED_VOICE_TARGET_DIRS: tuple[Path, ...] = (Path("/usr/lib/piper-tts/voices"),)


def _with_bare_names(table: dict[str, tuple[str, ...]]) -> dict[str, tuple[str, ...]]:
    out = dict(table)
    for key, value in table.items():
        if key.endswith(".onnx"):
            out.setdefault(key.removesuffix(".onnx"), value)
    return out


# Soft fallbacks when a packaged default/preset voice is missing, so asl3-tts package
# transitions (amy-low -> norman -> kristin/john) never leave a node unable to speak.
# "female" stays strict: Kristin is a hard dependency of asl3-tts 3.0-5+.
_ASL_TTS_SOFT_FALLBACKS: dict[str, tuple[str, ...]] = _with_bare_names(
    {
        "male": (ASL_TTS_RETIRED_NORMAN_VOICE, ASL_TTS_DEFAULT_VOICE, ASL_TTS_LEGACY_DEFAULT_VOICE),
        ASL_TTS_MALE_VOICE: (
            ASL_TTS_RETIRED_NORMAN_VOICE,
            ASL_TTS_DEFAULT_VOICE,
            ASL_TTS_LEGACY_DEFAULT_VOICE,
        ),
        ASL_TTS_RETIRED_NORMAN_VOICE: (
            ASL_TTS_DEFAULT_VOICE,
            ASL_TTS_MALE_VOICE,
            ASL_TTS_LEGACY_DEFAULT_VOICE,
        ),
        ASL_TTS_LEGACY_DEFAULT_VOICE: (
            ASL_TTS_DEFAULT_VOICE,
            ASL_TTS_MALE_VOICE,
            ASL_TTS_RETIRED_NORMAN_VOICE,
        ),
    }
)

VOICE_ID_RE = re.compile(r"^[a-zA-Z0-9._-]+$")
HF_PATH_RE = re.compile(r"^[a-zA-Z0-9._/-]+$")

DEFAULT_INSTALL_SCRIPT = Path("/var/lib/skywarnplus-ng/scripts/install-tts-voice.sh")


def normalize_asl_tts_voice_name(voice: str | None) -> str:
    """Normalize a configured asl-tts -v value (preset or .onnx filename)."""
    raw = (voice or "").strip()
    if not raw:
        return ASL_TTS_DEFAULT_VOICE
    key = raw.lower()
    if key in ASL_TTS_VOICE_PRESETS:
        return key
    return raw


def resolve_asl_tts_model_filename(voice: str | None) -> str | None:
    """
    Map an asl-tts voice choice to an expected .onnx filename for disk checks.

    Returns None for ``custom`` (resolved by asl3-tts.conf, not a single file).
    """
    name = normalize_asl_tts_voice_name(voice)
    if name in ASL_TTS_VOICE_PRESETS:
        return ASL_TTS_VOICE_PRESETS[name]
    if name.endswith(".onnx"):
        return name
    return f"{name}.onnx"


def asl_tts_voice_model_path(voice: str | None, voices_dir: Path) -> Path | None:
    """Return the expected model path, or None when the choice is config-only (custom)."""
    filename = resolve_asl_tts_model_filename(voice)
    if filename is None:
        return None
    return Path(voices_dir) / filename


def asl_tts_voice_is_available(voice: str | None, voices_dir: Path) -> bool:
    """True when the voice can be used (preset custom, or matching .onnx + sidecar)."""
    model_path = asl_tts_voice_model_path(voice, voices_dir)
    if model_path is None:
        return True
    config_path = Path(str(model_path) + ".json")
    return model_path.is_file() and config_path.is_file()


def expand_asl_tts_voice_for_cli(voice: str | None) -> str:
    """
    Expand preset tokens to model filenames for ``asl-tts -v``.

    Pre-3.0 CLIs treat ``-v`` as a literal filename and reject ``male``/``female``.
    ``custom`` is left unchanged (asl3-tts 3.0+ / asl3-tts.conf only).
    """
    name = normalize_asl_tts_voice_name(voice)
    if name == "custom":
        return "custom"
    filename = resolve_asl_tts_model_filename(name)
    return filename or name


def pick_asl_tts_voice(configured: str | None, voices_dir: Path) -> str:
    """
    Choose a usable voice, with soft fallbacks across asl3-tts packaged-voice transitions.

    Available male/female presets are expanded to their ``.onnx`` filenames so
    synthesis always passes a filename-based ``-v`` (works on pre-3.0 and 3.0+).
    Explicit missing voices stay unchanged so validation can fail loudly.
    """
    requested = normalize_asl_tts_voice_name(configured)
    if asl_tts_voice_is_available(requested, voices_dir):
        return expand_asl_tts_voice_for_cli(requested)

    for alt in _ASL_TTS_SOFT_FALLBACKS.get(requested, ()):
        if asl_tts_voice_is_available(alt, voices_dir):
            logger.warning(
                "Configured asl-tts voice %r is unavailable in %s; falling back to %r",
                requested,
                voices_dir,
                alt,
            )
            return expand_asl_tts_voice_for_cli(alt)

    return requested


def asl_tts_cli_voice_arg(voice: str | None, voices_dir: Path) -> str:
    """
    Value to pass to ``asl-tts -v``.

    Always expands male/female to the mapped ``.onnx`` name so pre-3.0 CLIs
    (literal filenames) never receive preset tokens. ``custom`` is passed through.
    ``voices_dir`` is retained for call-site compatibility.
    """
    _ = voices_dir
    return expand_asl_tts_voice_for_cli(voice)


def payload_default_voice(configured: str | None) -> str:
    """UI/API default voice string; preserve ``custom`` and map other presets to .onnx."""
    normalized = normalize_asl_tts_voice_name(configured)
    if normalized == "custom":
        return "custom"
    if normalized in ASL_TTS_VOICE_PRESETS:
        mapped = ASL_TTS_VOICE_PRESETS[normalized]
        return mapped or ASL_TTS_DEFAULT_VOICE
    if normalized.endswith(".onnx"):
        return normalized
    return f"{normalized}.onnx"


class TTSVoiceError(Exception):
    """Voice catalog or install error."""


def catalog_path() -> Path:
    """Shipped Piper voice catalog (from supermon-ng announcement_voices.json)."""
    return Path(str(resources.files("skywarnplus_ng.data") / "tts_voices_catalog.json"))


def load_voice_catalog_data() -> dict[str, Any]:
    """Load regions and voice catalog entries."""
    path = catalog_path()
    try:
        raw = path.read_text(encoding="utf-8")
    except OSError as exc:
        logger.warning("Voice catalog not readable at %s: %s", path, exc)
        return {"regions": DEFAULT_REGIONS, "voices": {}}

    try:
        decoded = json.loads(raw)
    except json.JSONDecodeError as exc:
        logger.warning("Voice catalog JSON invalid: %s", exc)
        return {"regions": DEFAULT_REGIONS, "voices": {}}

    if not isinstance(decoded, dict):
        return {"regions": DEFAULT_REGIONS, "voices": {}}

    regions = decoded.get("regions", DEFAULT_REGIONS)
    if not isinstance(regions, list):
        regions = DEFAULT_REGIONS

    voices_raw = decoded.get("voices", {})
    if not isinstance(voices_raw, dict):
        voices_raw = {}

    voices: dict[str, dict[str, Any]] = {}
    for voice_id, entry in voices_raw.items():
        if not isinstance(voice_id, str) or not VOICE_ID_RE.match(voice_id):
            continue
        if not isinstance(entry, dict):
            continue
        label = str(entry.get("label", voice_id)).strip()
        hf_path = str(entry.get("huggingface_path", "")).strip()
        if not label or not hf_path or not HF_PATH_RE.match(hf_path):
            continue
        voices[voice_id] = {
            "label": label,
            "huggingface_path": hf_path,
            "region": str(entry.get("region", "Other")),
            "language": str(entry.get("language", "")),
            "locale": str(entry.get("locale", "")),
            "quality": str(entry.get("quality", "")),
            "curated": bool(entry.get("curated", False)),
        }

    return {"regions": [str(r) for r in regions], "voices": voices}


def list_installed_voice_files(voices_dir: Path) -> dict[str, Path]:
    """Map voice filename (e.g. en_US-kristin-medium.onnx) to resolved path."""
    installed: dict[str, Path] = {}
    if not voices_dir.is_dir():
        return installed
    try:
        root = voices_dir.resolve()
    except OSError:
        return installed
    allowed_roots = [root]
    for trusted in TRUSTED_VOICE_TARGET_DIRS:
        try:
            allowed_roots.append(trusted.resolve())
        except OSError:
            continue
    try:
        candidates = sorted(root.glob("*.onnx"), key=lambda p: p.name.lower())
    except OSError:
        return installed
    for model in candidates:
        try:
            if not model.exists():
                continue
            target = model.resolve()
        except OSError:
            continue
        if not any(target.is_relative_to(allowed) for allowed in allowed_roots):
            continue
        config_path = model.with_suffix(model.suffix + ".json")
        if not config_path.exists():
            continue
        installed[model.name] = model
    return installed


def list_voice_models(voices_dir: Path) -> list[str]:
    """Return sorted installed voice basenames (*.onnx) with a paired *.onnx.json."""
    return sorted(list_installed_voice_files(voices_dir).keys(), key=str.lower)


def build_voices_payload(
    *,
    voices_dir: Path,
    default_voice: str,
) -> dict[str, Any]:
    """
    Build voice list for the configuration UI (supermon-ng compatible shape).
    """
    catalog_data = load_voice_catalog_data()
    catalog = catalog_data["voices"]
    regions = catalog_data["regions"]
    installed = list_installed_voice_files(voices_dir)

    voices: list[dict[str, Any]] = []
    seen: set[str] = set()

    for voice_id, entry in catalog.items():
        filename = f"{voice_id}.onnx"
        voices.append(
            {
                "id": voice_id,
                "file": filename,
                "label": entry["label"],
                "installed": filename in installed,
                "catalog": True,
                "region": entry["region"],
                "language": entry["language"],
                "locale": entry["locale"],
                "quality": entry["quality"],
                "curated": entry["curated"],
            }
        )
        seen.add(filename)

    for filename in installed:
        if filename in seen:
            continue
        voice_id = filename.removesuffix(".onnx")
        voices.append(
            {
                "id": voice_id,
                "file": filename,
                "label": f"{voice_id} (custom)",
                "installed": True,
                "catalog": False,
                "region": "Other",
                "language": "",
                "locale": "",
                "quality": "",
                "curated": False,
            }
        )

    voices.sort(key=lambda item: str(item.get("label", "")).lower())

    default = payload_default_voice(default_voice) or ASL_TTS_DEFAULT_VOICE

    return {
        "default": default,
        "regions": regions,
        "voices_dir": str(voices_dir),
        "voices": voices,
    }


def install_voice(
    voice_id: str,
    voices_dir: Path,
    install_script: Path | None = None,
) -> str:
    """
    Download and install a catalog voice via the privileged install script.

    Returns:
        Installed voice filename (e.g. en_US-kristin-medium.onnx).
    """
    normalized = voice_id.removesuffix(".onnx").strip()
    if not VOICE_ID_RE.match(normalized):
        raise TTSVoiceError("Invalid voice id")

    catalog = load_voice_catalog_data()["voices"]
    entry = catalog.get(normalized)
    if not entry:
        raise TTSVoiceError("Voice is not available in the catalog")

    script = install_script or DEFAULT_INSTALL_SCRIPT
    if not script.is_file():
        raise TTSVoiceError(
            f"Voice install script not found: {script}. Reinstall skywarnplus-ng or install manually."
        )

    cmd = [
        "sudo",
        "-n",
        str(script),
        "--voice-id",
        normalized,
        "--voices-dir",
        str(voices_dir),
        "--huggingface-path",
        str(entry["huggingface_path"]),
    ]
    try:
        result = subprocess.run(
            cmd,
            capture_output=True,
            text=True,
            timeout=300,
            check=False,
        )
    except subprocess.TimeoutExpired as exc:
        raise TTSVoiceError("Voice install timed out") from exc
    except FileNotFoundError as exc:
        raise TTSVoiceError("sudo is not available for voice install") from exc

    if result.returncode != 0:
        detail = (result.stderr or result.stdout or "install failed").strip()
        if "password" in detail.lower() and result.returncode == 1:
            raise TTSVoiceError(
                "Voice install requires sudo permission for the asterisk user. "
                "Reinstall or upgrade skywarnplus-ng to install /etc/sudoers.d/skywarnplus-ng-tts."
            )
        raise TTSVoiceError(detail or "Voice install failed")

    filename = f"{normalized}.onnx"
    if filename not in list_installed_voice_files(voices_dir):
        raise TTSVoiceError(f"Install finished but {filename} was not found in {voices_dir}")

    return filename
