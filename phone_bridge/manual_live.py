"""Local streaming captions. Speech workers never open an audio device or a network socket."""
import asyncio
import contextlib
import json
import math
import os
import subprocess
import sys
import tempfile
from pathlib import Path

from .transcription import TRACKS, _replace


def helper_path(root: Path) -> Path:
    return root / "work" / "phone-speech"


def prepare_speech(root: Path) -> bool:
    """Build outside the call path and only use already installed speech assets."""
    source = Path(__file__).with_name("LocalSpeech.swift")
    binary = helper_path(root)
    if sys.platform != "darwin":
        return False
    try:
        binary.parent.mkdir(parents=True, exist_ok=True)
        if not binary.is_file() or binary.stat().st_mtime_ns < source.stat().st_mtime_ns:
            with tempfile.TemporaryDirectory(dir=binary.parent) as tmp:
                candidate = Path(tmp) / binary.name
                subprocess.run(["/usr/bin/swiftc", "-parse-as-library", source, "-o", candidate],
                               check=True, capture_output=True, timeout=90)
                candidate.replace(binary)
        return subprocess.run([binary, "--check"], capture_output=True, timeout=10).returncode == 0
    except (OSError, subprocess.SubprocessError):
        return False


class SpeechTrack:
    """One bounded, independent pipe per speaker. The audio callback never waits for ASR."""

    def __init__(self, binary: Path, rate: int, role: str):
        self.binary, self.rate, self.role = binary, rate, role
        self.queue = asyncio.Queue()
        self.queued = 0
        self.position = 0
        self.ready = self.failed = self.closing = False
        self.rows = []
        self.task = asyncio.create_task(self._run())

    def feed(self, pcm: bytes, start_sample: int):
        if self.closing or self.failed:
            return
        if self.queued + len(pcm) > 2 * self.rate * 6:
            self.failed = True
            self.task.cancel()
            return
        self.queued += len(pcm)
        self.queue.put_nowait((pcm, start_sample))

    async def _send(self, stdin):
        while True:
            packet = await self.queue.get()
            if packet is None:
                stdin.close()
                return
            pcm, start = packet
            self.queued -= len(pcm)
            # Match silence inserted by CallRecording, including a change of audio route.
            while self.position < start:
                samples = min(self.rate, start - self.position)
                stdin.write(bytes(samples * 2))
                self.position += samples
                await stdin.drain()
            stdin.write(pcm)
            self.position += len(pcm) // 2
            await stdin.drain()
            if not self.queue.empty():
                await asyncio.sleep(0)

    def _update(self, event):
        seconds, text, final = float(event["seconds"]), event["text"].strip(), event["final"]
        if not math.isfinite(seconds) or seconds < 0 or not isinstance(final, bool):
            raise ValueError("Invalid speech result")
        if not text:
            if final and self.rows and not self.rows[-1]["final"]:
                self.rows.pop()
            return
        # Draft ranges may start at the previous pause, many seconds before the
        # speaker begins. Keep a stable arrival time until word timings are final.
        if not self.rows or self.rows[-1]["final"]:
            self.rows.append({"role": self.role, "item_id": str(len(self.rows)),
                              "seconds": round(self.position / self.rate, 2)})
        self.rows[-1].update(text=text, final=final)
        if final:
            self.rows[-1]["seconds"] = round(seconds, 2)

    async def _run(self):
        process = sender = None
        try:
            process = await asyncio.create_subprocess_exec(
                self.binary, str(self.rate), stdin=asyncio.subprocess.PIPE, stdout=asyncio.subprocess.PIPE,
                stderr=asyncio.subprocess.DEVNULL, env={"HOME": str(Path.home()), "PATH": "/usr/bin:/bin"})
            if not json.loads(await asyncio.wait_for(process.stdout.readline(), 10)).get("ready"):
                raise ValueError("Speech worker failed to start")
            self.ready = True
            sender = asyncio.create_task(self._send(process.stdin))
            async for line in process.stdout:
                self._update(json.loads(line))
            if not self.closing or not sender.done() or await process.wait():
                self.failed = True
            else:
                await sender
        except (OSError, RuntimeError, asyncio.TimeoutError, KeyError, AttributeError, TypeError, ValueError):
            self.failed = True
        finally:
            if sender:
                sender.cancel()
                await asyncio.gather(sender, return_exceptions=True)
            if process and process.returncode is None:
                with contextlib.suppress(ProcessLookupError):
                    process.kill()
                await process.wait()

    def finish(self):
        self.closing = True
        self.queue.put_nowait(None)


class ManualLive:
    def __init__(self, root: Path, rate: int):
        binary = helper_path(root)
        self.tracks = {role: SpeechTrack(binary, rate, role) for role in TRACKS} if os.access(binary, os.X_OK) else {}

    def feed(self, role: str, pcm: bytes, end_sample: int):
        if role in self.tracks and pcm:
            self.tracks[role].feed(pcm, end_sample - len(pcm) // 2)

    def _rows(self, limit=None):
        start = -limit if limit else 0
        rows = [r for track in self.tracks.values() for r in track.rows[start:]]
        rows.sort(key=lambda r: r["seconds"])
        return rows[-limit:] if limit else rows

    def snapshot(self):
        failed = [TRACKS[role] for role, track in self.tracks.items() if track.failed]
        state = "listening" if all(t.ready for t in self.tracks.values()) else "starting"
        if not self.tracks or len(failed) == len(TRACKS):
            state = "unavailable"
        elif failed:
            state = "partial"
        return {"live_state": state, "live_error": "、".join(failed) + "识别已停止。" if failed else "",
                "live_transcripts": [dict(r, text=r["text"][-2000:]) for r in self._rows(60)]}

    async def close(self, path: Path, interrupted: bool) -> dict:
        if not self.tracks:
            return {}
        for track in self.tracks.values():
            track.finish()
        tasks = [track.task for track in self.tracks.values()]
        _, pending = await asyncio.wait(tasks, timeout=6)
        for task in pending:
            task.cancel()
        await asyncio.gather(*tasks, return_exceptions=True)
        rows = self._rows()
        if not rows:
            return {}
        partial = interrupted or pending or any(t.failed for t in self.tracks.values()) or any(not r["final"] for r in rows)
        data = "".join(json.dumps(row, ensure_ascii=False) + "\n" for row in rows)
        await asyncio.to_thread(_replace, path / "live-transcripts.jsonl", data)
        return {"transcription_state": "local_partial" if partial else "local",
                "transcription_error": "部分实时文字可能缺失，请核对录音。" if partial else ""}
