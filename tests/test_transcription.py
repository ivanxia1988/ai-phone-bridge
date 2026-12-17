import json
import wave
from unittest.mock import Mock

import pytest
import requests

from phone_bridge.transcription import transcribe_manual


def record(path, *levels, rate=8000):
    """One second per audio level."""
    with wave.open(str(path), "wb") as audio:
        audio.setparams((1, 2, rate, 0, "NONE", ""))
        for level in levels:
            audio.writeframesraw(level.to_bytes(2, "little") * rate)


@pytest.fixture
def post(monkeypatch):
    monkeypatch.delenv("OPENAI_MANUAL_TRANSCRIBE_MODEL", raising=False)
    fake = Mock()
    monkeypatch.setattr(requests, "post", fake)
    return fake


def reply(text):
    return Mock(json=lambda: {"text": text})


def transcript(path):
    rows = [json.loads(line) for line in (path / "transcripts.jsonl").read_text().splitlines()]
    assert json.loads((path / "recording-transcripts.json").read_text())["segments"] == rows
    return rows


def test_interleave_speakers_and_skip_quiet_background(tmp_path, post):
    record(tmp_path / "remote.wav", 5, 500, 5, 5, 200, rate=16000)
    record(tmp_path / "local.wav", 500, 0, 0, 200, 0)
    post.side_effect = [reply("你好"), reply("好的"), reply("您好"), reply("方便通话吗")]
    result = transcribe_manual(tmp_path, "test")
    assert result == {"transcription_state": "completed", "transcription_error": ""}
    assert transcript(tmp_path) == [
        {"role": "local", "seconds": 0, "text": "您好"},
        {"role": "remote", "seconds": 0.8, "text": "你好"},
        {"role": "local", "seconds": 2.8, "text": "方便通话吗"},
        {"role": "remote", "seconds": 3.8, "text": "好的"},
    ]
    for call in post.call_args_list:
        assert call.args == ("https://api.openai.com/v1/audio/transcriptions",)
        assert call.kwargs["data"] == {"model": "gpt-transcribe", "response_format": "json"}
    assert not (tmp_path / "summary.md").exists()


def test_long_recording_chunks_are_valid_wavs_and_original_unchanged(tmp_path, post):
    original = tmp_path / "local.wav"
    record(original, *([10] * 302), rate=16000)
    before = original.read_bytes()
    post.return_value = reply("测试")
    assert transcribe_manual(tmp_path, "test")["transcription_state"] == "partial"
    samples = 0
    for call, row in zip(post.call_args_list, transcript(tmp_path), strict=True):
        _, audio, content_type = call.kwargs["files"]["file"]
        assert content_type == "audio/wav" and len(audio.getvalue()) < 25_000_000
        with wave.open(audio, "rb") as source:
            assert row["seconds"] == samples / 16000
            assert source.getframerate() == 16000
            samples += source.getnframes()
    assert samples == 16000 * 302
    assert original.read_bytes() == before


def test_network_failure_keeps_successful_chunk_and_retry_only_sends_rest(tmp_path, post):
    record(tmp_path / "remote.wav", 50, 0, 0, 80)
    record(tmp_path / "local.wav", 0, 60, 0, 0)
    post.side_effect = [reply("第一句"), requests.Timeout("sensitive"), reply("末句"), reply("中间一句")]
    result = transcribe_manual(tmp_path, "test")
    assert result["transcription_state"] == "partial"
    assert "对方" in result["transcription_error"] and "sensitive" not in str(result)
    assert len(transcript(tmp_path)) == 1
    assert transcribe_manual(tmp_path, "test")["transcription_state"] == "completed"
    assert [row["text"] for row in transcript(tmp_path)] == ["第一句", "中间一句", "末句"]
    assert post.call_count == 4


def test_missing_credentials_silence_and_symlinks_never_upload(tmp_path, post):
    record(tmp_path / "local.wav", 100)
    assert transcribe_manual(tmp_path, "")["transcription_state"] == "missing_key"
    record(tmp_path / "other.wav", 100)
    (tmp_path / "remote.wav").symlink_to(tmp_path / "other.wav")
    record(tmp_path / "local.wav", 0)
    result = transcribe_manual(tmp_path, "test")
    assert result["transcription_state"] == "failed" and "静音" in result["transcription_error"]
    post.assert_not_called()


def test_invalid_credentials_stop_requests_and_hide_error_body(tmp_path, post):
    record(tmp_path / "remote.wav", 5, 0, 0, 5)
    record(tmp_path / "local.wav", 10)
    post.return_value.raise_for_status.side_effect = requests.HTTPError("sensitive", response=Mock(status_code=401))
    result = transcribe_manual(tmp_path, "test")
    assert result["transcription_state"] == "failed"
    assert "401" in result["transcription_error"] and "sensitive" not in str(result)
    post.assert_called_once()


def test_optional_timestamp_model_applies_chunk_offset(tmp_path, post, monkeypatch):
    monkeypatch.setenv("OPENAI_MANUAL_TRANSCRIBE_MODEL", "whisper-1")
    record(tmp_path / "remote.wav", 0, 200)
    post.return_value.json.return_value = {"segments": [{"start": 0.2, "text": " 测试 "}]}
    transcribe_manual(tmp_path, "test")
    assert post.call_args.kwargs["data"]["response_format"] == "verbose_json"
    assert transcript(tmp_path) == [{"role": "remote", "seconds": 1, "text": "测试"}]
