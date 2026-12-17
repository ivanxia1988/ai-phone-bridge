"""Post-call transcription of the two closed manual-call WAVs."""
import io
import json
import math
import os
import tempfile
import wave
from bisect import bisect_left
from pathlib import Path

import numpy as np
import requests


TRACKS = {"remote": "对方", "local": "我方"}
WINDOW_SECONDS = 300
FRAMES_PER_SECOND = 50


def _speech_ranges(pcm: bytes, rate: int):
    """Find pauses on one track while keeping short interjections and quiet voices."""
    size = rate // FRAMES_PER_SECOND
    samples = np.frombuffer(pcm, dtype="<i2").astype(np.float32)
    frames = np.pad(samples, (0, -len(samples) % size)).reshape(-1, size)
    levels = np.sqrt(np.mean(frames ** 2, axis=1))
    # Keep the threshold low for noisy or continuously speaking callers.
    floor = np.percentile(levels, 15)
    threshold = min(levels.max() * 0.25, max(8, floor * 1.8), 120)
    active = np.flatnonzero(levels > threshold)
    if not len(active):
        return
    # 1.2 s pauses separate turns. Keep 200 ms of context on both sides.
    for speech in np.split(active, np.flatnonzero(np.diff(active) >= 60) + 1):
        start = max(0, int(speech[0]) - 10)
        end = min(len(levels), int(speech[-1]) + 11)
        while end - start > 31 * FRAMES_PER_SECOND:
            # Split long turns at a low-energy point between 25 and 30 seconds.
            low, high = start + 25 * FRAMES_PER_SECOND, start + 30 * FRAMES_PER_SECOND
            cut = low + int(np.argmin(levels[low:high]))
            yield start * size, cut * size
            start = cut
        yield start * size, min(end * size, len(samples))


def _chunks(path: Path):
    if path.is_symlink() or not path.is_file():
        raise ValueError("missing recording")
    with wave.open(str(path), "rb") as source:
        rate = source.getframerate()
        if rate not in (8000, 16000) or source.getnchannels() != 1 or source.getsampwidth() != 2:
            raise ValueError("unsupported recording")
        frames = source.getnframes()
        for start in range(0, frames, rate * WINDOW_SECONDS):
            count = min(rate * WINDOW_SECONDS, frames - start)
            pcm = source.readframes(count)
            if len(pcm) != count * 2:
                raise ValueError("truncated recording")
            for begin, end in _speech_ranges(pcm, rate):
                yield (start + begin) / rate, (start + end) / rate, rate, pcm[begin * 2:end * 2]


def _transcribe_chunk(role: str, offset: float, rate: int, pcm: bytes, key: str) -> list[dict]:
    audio = io.BytesIO()
    with wave.open(audio, "wb") as target:
        target.setnchannels(1)
        target.setsampwidth(2)
        target.setframerate(rate)
        target.writeframes(pcm)
    audio.seek(0)
    model = os.getenv("OPENAI_MANUAL_TRANSCRIBE_MODEL", "gpt-transcribe")
    data = {"model": model, "response_format": "json"}
    if model == "whisper-1":
        data.update({"response_format": "verbose_json", "timestamp_granularities[]": "segment"})
    response = requests.post("https://api.openai.com/v1/audio/transcriptions",
                             headers={"Authorization": "Bearer " + key}, data=data,
                             files={"file": (role + ".wav", audio, "audio/wav")},
                             timeout=(15, 120), allow_redirects=False)
    response.raise_for_status()
    result = response.json()
    segments = result.get("segments") or [{"start": 0, "text": result["text"]}]
    rows = []
    for segment in segments:
        text = segment["text"].strip()
        if not text:
            continue
        seconds = float(segment["start"])
        if not 0 <= seconds < len(pcm) / (rate * 2):
            raise ValueError("invalid timestamp")
        rows.append({"role": role, "seconds": offset + seconds, "text": text})
    return rows


def _replace(path: Path, text: str):
    with tempfile.NamedTemporaryFile(dir=path.parent, mode="w", encoding="utf-8", delete=False) as f:
        temporary = Path(f.name)
        try:
            f.write(text)
            f.close()
            temporary.replace(path)
        finally:
            temporary.unlink(missing_ok=True)


def transcribe_manual(path: Path, key: str) -> dict:
    if not key or not key.strip():
        return {"transcription_state": "missing_key",
                "transcription_error": "未配置 OpenAI API Key，录音已保留，可配置后重试。"}

    # Each chunk is accepted as a unit. A retry can skip it without paying again.
    output = path / "transcripts.jsonl"
    try:
        if output.is_symlink():
            raise ValueError("unsafe transcript")
        lines = output.read_text(encoding="utf-8").splitlines() if output.exists() else []
        rows = [json.loads(line) for line in lines if line]
        if any(row["role"] not in TRACKS or not math.isfinite(row["seconds"]) or
               row["seconds"] < 0 or not isinstance(row["text"], str) or not row["text"] for row in rows):
            raise ValueError("invalid transcript")
    except (OSError, ValueError, KeyError, TypeError, OverflowError):
        return {"transcription_state": "failed", "transcription_error": "无法读取已有转写，已保留原文件。"}

    errors = []
    blocked = False
    for role, label in TRACKS.items():
        audible = False
        completed = sorted(row["seconds"] for row in rows if row["role"] == role)
        try:
            for offset, end, rate, pcm in _chunks(path / (role + ".wav")):
                audible = True
                index = bisect_left(completed, offset)
                if index < len(completed) and completed[index] < end:
                    continue
                location = f"{label} {offset:.2f} 秒处"
                try:
                    new_rows = _transcribe_chunk(role, offset, rate, pcm, key.strip())
                    if new_rows:
                        rows.extend(new_rows)
                    else:
                        errors.append(location + "未识别出文字")
                except requests.HTTPError as exc:
                    code = exc.response.status_code if exc.response is not None else None
                    errors.append(location + (f"请求失败（HTTP {code}）" if code else "请求失败"))
                    if code in (401, 403, 404, 429):
                        blocked = True
                        break
                except (requests.RequestException, OSError):
                    errors.append(location + "连接失败，请检查网络")
                    blocked = True
                    break
                except (ValueError, TypeError, KeyError, AttributeError, OverflowError):
                    errors.append(location + "转写结果无效")
            if not audible:
                errors.append(label + "录音为空或全程静音")
        except (OSError, ValueError, EOFError, wave.Error):
            errors.append(label + "录音缺失或损坏")
        if blocked:
            errors.append("剩余录音可稍后重试")
            break

    rows.sort(key=lambda row: row["seconds"])
    try:
        _replace(output, "".join(json.dumps(row, ensure_ascii=False) + "\n" for row in rows))
        _replace(path / "recording-transcripts.json",
                 json.dumps({"segments": rows, "errors": errors}, ensure_ascii=False, indent=2))
    except OSError:
        return {"transcription_state": "failed", "transcription_error": "转写保存失败，请检查存储空间和权限。"}
    state = "completed" if not errors else "partial" if rows else "failed"
    return {"transcription_state": state, "transcription_error": "。".join(errors)}
