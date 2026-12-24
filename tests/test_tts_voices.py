"""Tests for Piper voice catalog, listing, and install helpers."""

import json
from pathlib import Path
from unittest.mock import MagicMock, patch

import pytest

from skywarnplus_ng.audio.tts_voices import (
    ASL_TTS_DEFAULT_VOICE,
    ASL_TTS_LEGACY_DEFAULT_VOICE,
    ASL_TTS_MALE_VOICE,
    ASL_TTS_RETIRED_NORMAN_VOICE,
    TTSVoiceError,
    asl_tts_cli_voice_arg,
    asl_tts_voice_is_available,
    build_voices_payload,
    catalog_path,
    expand_asl_tts_voice_for_cli,
    install_voice,
    list_voice_models,
    load_voice_catalog_data,
    normalize_asl_tts_voice_name,
    payload_default_voice,
    pick_asl_tts_voice,
    resolve_asl_tts_model_filename,
)
from skywarnplus_ng.web.handlers.api_config import _list_piper_onnx_models


def test_list_voice_models_requires_json_sidecar(tmp_path: Path) -> None:
    voices_dir = tmp_path / "piper-tts"
    voices_dir.mkdir()
    (voices_dir / "a_voice.onnx").write_text("x")
    (voices_dir / "a_voice.onnx.json").write_text("{}")
    (voices_dir / "b_voice.onnx").write_text("x")
    (voices_dir / "readme.txt").write_text("n")
    sub = voices_dir / "nested"
    sub.mkdir()
    (sub / "ignore.onnx").write_text("x")
    (sub / "ignore.onnx.json").write_text("{}")

    assert list_voice_models(voices_dir) == ["a_voice.onnx"]


def test_list_voice_models_missing_dir(tmp_path: Path) -> None:
    assert list_voice_models(tmp_path / "nope") == []


def test_list_piper_onnx_models_legacy_paths(tmp_path: Path) -> None:
    voices_dir = tmp_path / "piper-tts"
    voices_dir.mkdir()
    (voices_dir / "amy.onnx").write_text("x")
    (voices_dir / "amy.onnx.json").write_text("{}")

    paths = _list_piper_onnx_models(voices_dir)
    assert paths == [str(voices_dir / "amy.onnx")]


def test_load_voice_catalog_data_has_voices() -> None:
    data = load_voice_catalog_data()
    assert isinstance(data["regions"], list)
    assert len(data["regions"]) >= 1
    assert isinstance(data["voices"], dict)
    assert "en_US-kristin-medium" in data["voices"]
    assert data["voices"]["en_US-kristin-medium"]["curated"] is True
    assert data["voices"]["en_US-john-medium"]["curated"] is True
    assert data["voices"]["en_US-amy-low"]["curated"] is False


def test_shipped_catalog_json_asl3_tts_curated_flags() -> None:
    """Pin asl3-tts 3.0-5 curated defaults in the on-disk catalog resource."""
    path = catalog_path()
    raw = json.loads(path.read_text(encoding="utf-8"))
    voices = raw["voices"]
    assert voices["en_US-kristin-medium"]["curated"] is True
    assert voices["en_US-john-medium"]["curated"] is True
    assert voices["en_US-amy-low"]["curated"] is False
    assert "kristin-medium" in str(raw.get("asl3_tts_notes", ""))


def test_asl_tts_preset_helpers() -> None:
    assert normalize_asl_tts_voice_name("Male") == "male"
    assert resolve_asl_tts_model_filename("male") == ASL_TTS_MALE_VOICE
    assert resolve_asl_tts_model_filename("female") == ASL_TTS_DEFAULT_VOICE
    assert resolve_asl_tts_model_filename("custom") is None
    assert resolve_asl_tts_model_filename("en_US-ryan-low") == "en_US-ryan-low.onnx"
    assert payload_default_voice("custom") == "custom"
    assert payload_default_voice("male") == ASL_TTS_MALE_VOICE
    # Preset tokens must never be passed to pre-3.0 -v (literal filename lookup)
    assert expand_asl_tts_voice_for_cli("male") == ASL_TTS_MALE_VOICE
    assert expand_asl_tts_voice_for_cli("FEMALE") == "en_US-kristin-medium.onnx"
    assert expand_asl_tts_voice_for_cli("custom") == "custom"
    assert asl_tts_cli_voice_arg("male", Path("/tmp")) == ASL_TTS_MALE_VOICE
    assert asl_tts_cli_voice_arg("female", Path("/tmp")) == "en_US-kristin-medium.onnx"


def test_asl_tts_voice_is_available_for_presets(tmp_path: Path) -> None:
    voices_dir = tmp_path / "piper-tts"
    voices_dir.mkdir()
    (voices_dir / ASL_TTS_MALE_VOICE).write_text("x")
    (voices_dir / f"{ASL_TTS_MALE_VOICE}.json").write_text("{}")
    assert asl_tts_voice_is_available("male", voices_dir) is True
    assert asl_tts_voice_is_available("custom", voices_dir) is True
    assert asl_tts_voice_is_available("female", voices_dir) is False


def test_pick_asl_tts_voice_falls_back_to_legacy(tmp_path: Path) -> None:
    voices_dir = tmp_path / "piper-tts"
    voices_dir.mkdir()
    (voices_dir / ASL_TTS_LEGACY_DEFAULT_VOICE).write_text("x")
    (voices_dir / f"{ASL_TTS_LEGACY_DEFAULT_VOICE}.json").write_text("{}")
    assert (
        pick_asl_tts_voice(ASL_TTS_RETIRED_NORMAN_VOICE, voices_dir) == ASL_TTS_LEGACY_DEFAULT_VOICE
    )
    picked = pick_asl_tts_voice("male", voices_dir)
    assert picked == ASL_TTS_LEGACY_DEFAULT_VOICE
    assert asl_tts_cli_voice_arg(picked, voices_dir) == ASL_TTS_LEGACY_DEFAULT_VOICE


def test_pick_asl_tts_voice_expands_male_when_john_installed(tmp_path: Path) -> None:
    voices_dir = tmp_path / "piper-tts"
    voices_dir.mkdir()
    (voices_dir / ASL_TTS_MALE_VOICE).write_text("x")
    (voices_dir / f"{ASL_TTS_MALE_VOICE}.json").write_text("{}")
    assert pick_asl_tts_voice("male", voices_dir) == ASL_TTS_MALE_VOICE
    assert asl_tts_cli_voice_arg("male", voices_dir) == ASL_TTS_MALE_VOICE


def test_pick_asl_tts_voice_norman_falls_back_to_kristin(tmp_path: Path) -> None:
    """asl3-tts 3.0-5 + autoremove purges Norman; only Kristin remains."""
    voices_dir = tmp_path / "piper-tts"
    voices_dir.mkdir()
    (voices_dir / ASL_TTS_DEFAULT_VOICE).write_text("x")
    (voices_dir / f"{ASL_TTS_DEFAULT_VOICE}.json").write_text("{}")
    assert pick_asl_tts_voice(ASL_TTS_RETIRED_NORMAN_VOICE, voices_dir) == ASL_TTS_DEFAULT_VOICE
    assert pick_asl_tts_voice("en_US-norman-medium", voices_dir) == ASL_TTS_DEFAULT_VOICE
    assert pick_asl_tts_voice("male", voices_dir) == ASL_TTS_DEFAULT_VOICE


def test_pick_asl_tts_voice_male_prefers_norman_over_kristin_on_older_nodes(
    tmp_path: Path,
) -> None:
    voices_dir = tmp_path / "piper-tts"
    voices_dir.mkdir()
    for name in (ASL_TTS_RETIRED_NORMAN_VOICE, ASL_TTS_DEFAULT_VOICE):
        (voices_dir / name).write_text("x")
        (voices_dir / f"{name}.json").write_text("{}")
    assert pick_asl_tts_voice("male", voices_dir) == ASL_TTS_RETIRED_NORMAN_VOICE


def test_list_voice_models_accepts_packaged_symlinks(tmp_path: Path) -> None:
    """asl3-tts voice packages symlink /var/lib/piper-tts into /usr/lib/piper-tts/voices."""
    voices_dir = tmp_path / "piper-tts"
    voices_dir.mkdir()
    package_dir = tmp_path / "usr-lib-piper-voices"
    package_dir.mkdir()
    outside = tmp_path / "elsewhere"
    outside.mkdir()
    for directory, name in ((package_dir, "en_US-kristin-medium"), (outside, "evil")):
        (directory / f"{name}.onnx").write_text("x")
        (directory / f"{name}.onnx.json").write_text("{}")
        (voices_dir / f"{name}.onnx").symlink_to(directory / f"{name}.onnx")
        (voices_dir / f"{name}.onnx.json").symlink_to(directory / f"{name}.onnx.json")

    with patch("skywarnplus_ng.audio.tts_voices.TRUSTED_VOICE_TARGET_DIRS", (package_dir,)):
        assert list_voice_models(voices_dir) == ["en_US-kristin-medium.onnx"]
        payload = build_voices_payload(voices_dir=voices_dir, default_voice="female")
    kristin = next(v for v in payload["voices"] if v["file"] == "en_US-kristin-medium.onnx")
    assert kristin["installed"] is True


def test_build_voices_payload_marks_installed_and_custom(tmp_path: Path) -> None:
    voices_dir = tmp_path / "piper-tts"
    voices_dir.mkdir()
    (voices_dir / "en_US-kristin-medium.onnx").write_text("x")
    (voices_dir / "en_US-kristin-medium.onnx.json").write_text("{}")
    (voices_dir / "custom_voice.onnx").write_text("x")
    (voices_dir / "custom_voice.onnx.json").write_text("{}")

    payload = build_voices_payload(
        voices_dir=voices_dir,
        default_voice="female",
    )

    kristin = next(v for v in payload["voices"] if v["file"] == "en_US-kristin-medium.onnx")
    custom = next(v for v in payload["voices"] if v["file"] == "custom_voice.onnx")
    not_installed = next(v for v in payload["voices"] if v["file"] == "en_US-lessac-high.onnx")

    assert kristin["installed"] is True
    assert kristin["catalog"] is True
    assert kristin["curated"] is True
    assert custom["installed"] is True
    assert custom["catalog"] is False
    assert custom["label"].endswith("(custom)")
    assert not_installed["installed"] is False
    assert payload["default"] == "en_US-kristin-medium.onnx"
    assert payload["voices_dir"] == str(voices_dir)


def test_build_voices_payload_preserves_custom_default(tmp_path: Path) -> None:
    voices_dir = tmp_path / "piper-tts"
    voices_dir.mkdir()
    payload = build_voices_payload(voices_dir=voices_dir, default_voice="custom")
    assert payload["default"] == "custom"


def test_install_voice_rejects_unknown_id(tmp_path: Path) -> None:
    with pytest.raises(TTSVoiceError, match="not available"):
        install_voice("not-a-real-voice-id", tmp_path / "piper-tts")


@patch("skywarnplus_ng.audio.tts_voices.subprocess.run")
def test_install_voice_success(mock_run: MagicMock, tmp_path: Path) -> None:
    voices_dir = tmp_path / "piper-tts"
    voices_dir.mkdir()
    script = tmp_path / "install.sh"
    script.write_text("#!/bin/sh\n")
    script.chmod(0o755)

    def fake_install(*args, **kwargs):
        (voices_dir / "en_US-norman-medium.onnx").write_text("x")
        (voices_dir / "en_US-norman-medium.onnx.json").write_text("{}")
        return MagicMock(returncode=0, stdout="ok", stderr="")

    mock_run.side_effect = fake_install

    filename = install_voice("en_US-norman-medium", voices_dir, install_script=script)
    assert filename == "en_US-norman-medium.onnx"
    mock_run.assert_called_once()
    cmd = mock_run.call_args[0][0]
    assert cmd[0] == "sudo"
    assert str(script) in cmd
