"""Default Mac input/output for an iPhone call, isolated from AI playback."""
import asyncio
import contextlib
from collections import deque
from collections.abc import Callable

import numpy as np

from .audio import Resampler


class Headset:
    def __init__(self, loop: asyncio.AbstractEventLoop, on_mic: Callable[[bytes], None],
                 on_error: Callable[[str], None]):
        self.loop = loop
        self.on_mic = on_mic
        self.on_error = on_error
        self.streams = []
        self._mic = self._speaker = self._timer = None
        self._ready = False

    async def open(self) -> dict[str, str]:
        opening = asyncio.create_task(asyncio.to_thread(self._open_streams))
        try:
            devices = await asyncio.shield(opening)
        except asyncio.CancelledError:
            # Cancellation cannot stop a PortAudio open already running in a thread.
            with contextlib.suppress(Exception):
                await opening
            await self.close()
            raise
        self._ready = True
        return devices

    def _open_streams(self):
        try:
            import sounddevice as sd
        except (ImportError, OSError):
            raise RuntimeError("无法加载 sounddevice，请先安装 requirements.txt 中的依赖") from None
        try:
            mic = sd.query_devices(kind="input")
            self.input_rate = round(mic["default_samplerate"])
            self._start(sd.RawInputStream, mic, self.input_rate, 1, self._capture)
            # Opening a Bluetooth mic can switch the headset to its call profile.
            speaker = sd.query_devices(kind="output")
            self.output_rate = round(speaker["default_samplerate"])
            self.channels = min(2, speaker["max_output_channels"])
            try:
                self._start(sd.RawOutputStream, speaker, self.output_rate, self.channels, self._render)
            except sd.PortAudioError:
                # Core Audio can still report a stereo music profile during the
                # transition. Retry in mono on the same device, never a speaker fallback.
                if self.channels == 1 and self.output_rate == self.input_rate:
                    raise
                self.channels, self.output_rate = 1, self.input_rate
                self._start(sd.RawOutputStream, speaker, self.output_rate, self.channels, self._render)
            self.out_size = round(self.output_rate / 100) * self.channels * 2
            if not all(stream.active for stream in self.streams):
                raise RuntimeError()
            return {"input": mic["name"], "output": speaker["name"]}
        except Exception:
            self._close_streams()
            raise RuntimeError("无法打开耳麦，请检查 Mac 默认输入、输出和麦克风权限后重试") from None

    def _start(self, factory, device, rate, channels, callback):
        stream = factory(device=device["index"], samplerate=rate, blocksize=round(rate / 100),
                         channels=channels, dtype="int16", latency="low", callback=callback,
                         finished_callback=self._finished)
        try:
            stream.start()
        except Exception:
            stream.close()
            raise
        self.streams.append(stream)

    def _finished(self):
        if self._ready:
            self.loop.call_soon_threadsafe(self._fail, "Mac 耳麦已停止工作，请检查音频设备")

    def _fail(self, message):
        if self._ready:
            self._ready = False
            self.deactivate()
            self.on_error(message)

    # Each activation gets separate queues. Late PortAudio callbacks can only
    # append to their own queue, never to the next call's buffers.
    def _capture(self, data, frames, timing, status):
        mic = self._mic
        if mic is not None:
            mic.append(bytes(data))

    def _render(self, data, frames, timing, status):
        speaker = self._speaker
        data[:] = speaker.popleft() if speaker else bytes(len(data))

    def activate(self, rate: int):
        self.deactivate()
        if not self._ready or rate not in (8000, 16000):
            raise RuntimeError("耳麦未就绪或手机音频采样率不受支持")
        self.mic_converter = Resampler(self.input_rate, rate) if self.input_rate != rate else None
        self.speaker_converter = Resampler(rate, self.output_rate) if self.output_rate != rate else None
        self.mic_size = rate // 100 * 2
        self.mic_pcm = bytearray()
        self.speaker_pcm = bytearray()
        self._mic = deque(maxlen=10)
        self._speaker = deque(maxlen=10)
        self._deadline = self.loop.time() + 0.01
        self._timer = self.loop.call_at(self._deadline, self._send_frame)

    def _send_frame(self):
        # soxr can return several frames at once. Sending bursts overflows the
        # firmware's 1024-byte backlog limit, so pace the uplink at 10 ms/frame.
        try:
            for _ in range(len(self._mic)):
                pcm = self._mic.popleft()
                self.mic_pcm.extend(self.mic_converter.convert(pcm) if self.mic_converter else pcm)
            size = self.mic_size
            if len(self.mic_pcm) >= size:
                del self.mic_pcm[:-10 * size]
                frame = bytes(self.mic_pcm[:size])
                del self.mic_pcm[:size]
                self.on_mic(frame)
        except Exception:
            self._fail("麦克风音频发送失败，请检查耳麦和 USB 连接")
            return
        if self._mic is not None:
            self._deadline += 0.01
            now = self.loop.time()
            if self._deadline <= now:
                self._deadline = now + 0.01
            self._timer = self.loop.call_at(self._deadline, self._send_frame)

    def play(self, pcm: bytes):
        if self._speaker is None:
            return
        if self.speaker_converter:
            pcm = self.speaker_converter.convert(pcm)
        if self.channels == 2:
            pcm = np.frombuffer(pcm, dtype="<i2").repeat(2).tobytes()
        self.speaker_pcm.extend(pcm)
        while len(self.speaker_pcm) >= self.out_size:
            self._speaker.append(bytes(self.speaker_pcm[:self.out_size]))
            del self.speaker_pcm[:self.out_size]

    def deactivate(self):
        if self._timer is not None:
            self._timer.cancel()
        self._timer = self._mic = self._speaker = None
        self.mic_pcm = self.speaker_pcm = self.mic_converter = self.speaker_converter = None

    def _close_streams(self):
        while self.streams:
            stream = self.streams.pop()
            with contextlib.suppress(Exception):
                stream.close()

    async def close(self):
        self._ready = False
        self.deactivate()
        await asyncio.to_thread(self._close_streams)
