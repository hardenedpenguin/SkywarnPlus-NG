"""Tests for AslTTSEngine subprocess wrapper."""

from pathlib import Path
from unittest.mock import MagicMock, patch

import pytest

from skywarnplus_ng.audio.tts_engine import AslTTSEngine, TTSEngineError
from skywarnplus_ng.core.config import TTSConfig


def _make_config(tmp_path: Path, voice: str = "en_US-kristin-medium.onnx") -> TTSConfig:
    voices_dir = tmp_path / "piper-tts"
    voices_dir.mkdir(exist_ok=True)
    for name in ("en_US-john-medium.onnx", "en_US-kristin-medium.onnx"):
        (voices_dir / name).write_text("fake")
        (voices_dir / f"{name}.json").write_text("{}")
    return TTSConfig(
        engine="asl-tts",
        voice=voice,
        voices_dir=str(voices_dir),
        asl_tts_binary=str(tmp_path / "asl-tts"),
        node_number=546050,
        output_format="ulaw",
    )


def test_asl_tts_synthesize_ulaw(tmp_path: Path) -> None:
    binary = tmp_path / "asl-tts"
    binary.write_text("#!/bin/sh\nexit 0\n")
    binary.chmod(0o755)
    config = _make_config(tmp_path)
    config.asl_tts_binary = str(binary)
    engine = AslTTSEngine(config)

    output = tmp_path / "alert.ulaw"

    def fake_run(cmd, **kwargs):
        base = Path(cmd[cmd.index("-f") + 1])
        ul = base.with_suffix(".ul")
        ul.write_bytes(b"\x00" * 8000)
        return MagicMock(returncode=0, stdout="", stderr="")

    with patch("skywarnplus_ng.audio.tts_engine.subprocess.run", side_effect=fake_run):
        result = engine.synthesize("Test alert", output)

    assert result == output
    assert output.is_file()
    assert output.stat().st_size == 8000


def test_asl_tts_male_preset_resolves(tmp_path: Path) -> None:
    binary = tmp_path / "asl-tts"
    binary.write_text("#!/bin/sh\nexit 0\n")
    binary.chmod(0o755)
    config = _make_config(tmp_path, voice="male")
    config.asl_tts_binary = str(binary)
    synth_cmds: list[list[str]] = []

    def fake_run(cmd, **kwargs):
        if "-h" in cmd:
            # Pre-3.0 style help: no -l support
            return MagicMock(returncode=0, stdout="usage: asl-tts [-n NODE] [-t TEXT]\n", stderr="")
        synth_cmds.append(list(cmd))
        base = Path(cmd[cmd.index("-f") + 1])
        base.with_suffix(".ul").write_bytes(b"\x00" * 100)
        return MagicMock(returncode=0, stdout="", stderr="")

    with patch("skywarnplus_ng.audio.tts_engine.subprocess.run", side_effect=fake_run):
        engine = AslTTSEngine(config)
        # Expand preset to .onnx so pre-3.0 CLIs never see -v male
        assert engine.voice == "en_US-john-medium.onnx"
        assert engine.is_available() is True
        assert engine._supports_length_scale is False
        engine.synthesize("Male preset", tmp_path / "out.ulaw")

    assert synth_cmds
    assert synth_cmds[0][synth_cmds[0].index("-v") + 1] == "en_US-john-medium.onnx"


def test_asl_tts_falls_back_to_amy_when_norman_missing(tmp_path: Path) -> None:
    voices_dir = tmp_path / "piper-tts"
    voices_dir.mkdir()
    (voices_dir / "en_US-amy-low.onnx").write_text("fake")
    (voices_dir / "en_US-amy-low.onnx.json").write_text("{}")
    binary = tmp_path / "asl-tts"
    binary.write_text("#!/bin/sh\nexit 0\n")
    binary.chmod(0o755)
    config = TTSConfig(
        engine="asl-tts",
        voice="en_US-norman-medium.onnx",
        voices_dir=str(voices_dir),
        asl_tts_binary=str(binary),
        node_number=546050,
    )
    engine = AslTTSEngine(config)
    assert engine.voice == "en_US-amy-low.onnx"


def test_asl_tts_falls_back_to_kristin_when_norman_purged(tmp_path: Path) -> None:
    """asl3-tts 3.0-5 + apt autoremove purges Norman; Kristin is always installed."""
    voices_dir = tmp_path / "piper-tts"
    voices_dir.mkdir()
    (voices_dir / "en_US-kristin-medium.onnx").write_text("fake")
    (voices_dir / "en_US-kristin-medium.onnx.json").write_text("{}")
    binary = tmp_path / "asl-tts"
    binary.write_text("#!/bin/sh\nexit 0\n")
    binary.chmod(0o755)
    config = TTSConfig(
        engine="asl-tts",
        voice="en_US-norman-medium.onnx",
        voices_dir=str(voices_dir),
        asl_tts_binary=str(binary),
        node_number=546050,
    )
    engine = AslTTSEngine(config)
    assert engine.voice == "en_US-kristin-medium.onnx"


def test_asl_tts_cli_arg_uses_onnx_filename(tmp_path: Path) -> None:
    binary = tmp_path / "asl-tts"
    binary.write_text("#!/bin/sh\nexit 0\n")
    binary.chmod(0o755)
    config = _make_config(tmp_path, voice="en_US-john-medium")
    config.asl_tts_binary = str(binary)
    engine = AslTTSEngine(config)

    captured: list[list[str]] = []

    def fake_run(cmd, **kwargs):
        captured.append(list(cmd))
        base = Path(cmd[cmd.index("-f") + 1])
        base.with_suffix(".ul").write_bytes(b"\x00" * 100)
        return MagicMock(returncode=0, stdout="", stderr="")

    with patch("skywarnplus_ng.audio.tts_engine.subprocess.run", side_effect=fake_run):
        engine.synthesize("John test", tmp_path / "out.ulaw")

    assert captured[0][captured[0].index("-v") + 1] == "en_US-john-medium.onnx"


def test_asl_tts_rejects_voice_without_json_sidecar(tmp_path: Path) -> None:
    voices_dir = tmp_path / "piper-tts"
    voices_dir.mkdir()
    (voices_dir / "en_US-kristin-medium.onnx").write_text("fake")
    # Intentionally no .onnx.json sidecar
    binary = tmp_path / "asl-tts"
    binary.write_text("#!/bin/sh\nexit 0\n")
    binary.chmod(0o755)
    config = TTSConfig(
        engine="asl-tts",
        voice="female",
        voices_dir=str(voices_dir),
        asl_tts_binary=str(binary),
        node_number=546050,
    )
    with pytest.raises(TTSEngineError, match=r"Piper voice config missing:.*\.onnx\.json"):
        AslTTSEngine(config)


def test_asl_tts_female_preset_requires_kristin(tmp_path: Path) -> None:
    voices_dir = tmp_path / "piper-tts"
    voices_dir.mkdir()
    (voices_dir / "en_US-norman-medium.onnx").write_text("fake")
    (voices_dir / "en_US-norman-medium.onnx.json").write_text("{}")
    binary = tmp_path / "asl-tts"
    binary.write_text("#!/bin/sh\nexit 0\n")
    binary.chmod(0o755)
    config = TTSConfig(
        engine="asl-tts",
        voice="female",
        voices_dir=str(voices_dir),
        asl_tts_binary=str(binary),
        node_number=546050,
    )
    with pytest.raises(TTSEngineError, match="asl3-tts-voice-kristin"):
        AslTTSEngine(config)


def test_asl_tts_custom_preset_skips_file_check(tmp_path: Path) -> None:
    voices_dir = tmp_path / "piper-tts"
    voices_dir.mkdir()
    binary = tmp_path / "asl-tts"
    binary.write_text("#!/bin/sh\nexit 0\n")
    binary.chmod(0o755)
    config = TTSConfig(
        engine="asl-tts",
        voice="custom",
        voices_dir=str(voices_dir),
        asl_tts_binary=str(binary),
        node_number=546050,
    )
    engine = AslTTSEngine(config)
    assert engine.voice == "custom"
    assert engine.is_available() is True


def test_asl_tts_passes_length_scale_when_cli_supports_it(tmp_path: Path) -> None:
    binary = tmp_path / "asl-tts"
    binary.write_text("#!/bin/sh\nexit 0\n")
    binary.chmod(0o755)
    config = _make_config(tmp_path)
    config.asl_tts_binary = str(binary)
    config.speed = 0.85
    synth_cmds: list[list[str]] = []

    def fake_run(cmd, **kwargs):
        if "-h" in cmd:
            return MagicMock(
                returncode=0,
                stdout="usage: asl-tts [-l LENGTH_SCALE]\n",
                stderr="",
            )
        synth_cmds.append(list(cmd))
        base = Path(cmd[cmd.index("-f") + 1])
        base.with_suffix(".ul").write_bytes(b"\x00" * 100)
        return MagicMock(returncode=0, stdout="", stderr="")

    with patch("skywarnplus_ng.audio.tts_engine.subprocess.run", side_effect=fake_run):
        engine = AslTTSEngine(config)
        assert engine._supports_length_scale is True
        engine.synthesize("Speed test", tmp_path / "out.ulaw")

    assert "-l" in synth_cmds[0]
    assert synth_cmds[0][synth_cmds[0].index("-l") + 1] == "0.85"


def test_asl_tts_omits_length_scale_on_legacy_cli(tmp_path: Path) -> None:
    binary = tmp_path / "asl-tts"
    binary.write_text("#!/bin/sh\nexit 0\n")
    binary.chmod(0o755)
    config = _make_config(tmp_path)
    config.asl_tts_binary = str(binary)
    config.speed = 0.85
    synth_cmds: list[list[str]] = []

    def fake_run(cmd, **kwargs):
        if "-h" in cmd:
            return MagicMock(returncode=0, stdout="usage: asl-tts [-n NODE] [-t TEXT]\n", stderr="")
        synth_cmds.append(list(cmd))
        base = Path(cmd[cmd.index("-f") + 1])
        base.with_suffix(".ul").write_bytes(b"\x00" * 100)
        return MagicMock(returncode=0, stdout="", stderr="")

    with patch("skywarnplus_ng.audio.tts_engine.subprocess.run", side_effect=fake_run):
        engine = AslTTSEngine(config)
        assert engine._supports_length_scale is False
        engine.synthesize("Legacy speed ignored", tmp_path / "out.ulaw")

    assert synth_cmds
    assert "-l" not in synth_cmds[0]


def test_asl_tts_speed_zero_coerced_for_upgrade_bc() -> None:
    # Older configs could store speed: 0 while asl-tts ignored it; keep loading.
    cfg = TTSConfig(engine="asl-tts", voice="en_US-kristin-medium.onnx", speed=0.0)
    assert cfg.speed == 1.0


def test_asl_tts_missing_binary(tmp_path: Path) -> None:
    config = _make_config(tmp_path)
    config.asl_tts_binary = str(tmp_path / "missing")
    with pytest.raises(TTSEngineError, match="asl-tts binary not found"):
        AslTTSEngine(config)


def test_ulaw_duration_and_validation_without_ffprobe(tmp_path: Path, caplog) -> None:
    binary = tmp_path / "asl-tts"
    binary.write_text("#!/bin/sh\nexit 0\n")
    binary.chmod(0o755)
    config = _make_config(tmp_path)
    config.asl_tts_binary = str(binary)
    engine = AslTTSEngine(config)

    ulaw = tmp_path / "sample.ulaw"
    ulaw.write_bytes(b"\xff" * 16000)  # 2 seconds of 8 kHz mu-law

    with patch("skywarnplus_ng.audio.tts_engine.subprocess.run") as mock_run:
        assert engine.get_audio_duration(ulaw) == pytest.approx(2.0)
        assert engine.validate_audio_file(ulaw) is True
        mock_run.assert_not_called()

    empty = tmp_path / "empty.ulaw"
    empty.write_bytes(b"")
    assert engine.validate_audio_file(empty) is False
    assert "ffprobe" not in caplog.text
