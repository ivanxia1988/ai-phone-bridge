"""A console-initiated call with the Mac headset in place of the AI voice."""
import asyncio
import contextlib
import fcntl
import json
import os
import tempfile
import time
import uuid
from pathlib import Path

from .audio import Resampler
from .headset import Headset
from .manual_live import ManualLive
from .recording import CallRecording
from .transcription import transcribe_manual

DIAL_ACK_TIMEOUT = 12


def save_result(path: Path, result: dict):
    with tempfile.NamedTemporaryFile(mode="w", encoding="utf-8", dir=path, delete=False) as fp:
        json.dump(result, fp, ensure_ascii=False, indent=2)
    os.replace(fp.name, path / "result.json")


def transcribe_saved(path: Path, key: str):
    """Serialize the service's automatic job and any console retry across processes."""
    lock = os.open(path, os.O_RDONLY)
    try:
        try:
            fcntl.flock(lock, fcntl.LOCK_EX | fcntl.LOCK_NB)
        except BlockingIOError:
            return
        result = json.loads((path / "result.json").read_text(encoding="utf-8"))
        if (result.get("mode") != "manual" or result.get("id") != path.name
                or result["state"] == "talking" or result.get("transcription_state") in ("finalizing", "completed")):
            return
        result.update(state="transcribing", transcription_state="transcribing", transcription_error="")
        save_result(path, result)
        try:
            result.update(transcribe_manual(path, key))
        except Exception:
            result.update(transcription_state="failed", transcription_error="转写中断，录音已保留，请重试。")
        result["state"] = result["call_state"]
        save_result(path, result)
    finally:
        os.close(lock)


class ManualCall:
    def __init__(self, service, root: Path, key: str, number: str):
        self.service, self.root, self.key = service, root, key
        self.number = number
        self.session_id = str(uuid.uuid4())
        self.dial_accepted = False
        self.dial_timer = self.hangup_timer = None
        self.auto_transcribe = bool(key)
        self.headset = Headset(asyncio.get_running_loop(), self.mic, self.fail)
        self.open_finished = asyncio.Event()
        self.state = "preparing"
        self.devices = {}
        self.error = ""
        self.outgoing = self.answered = self.done = False
        self.rate = 0
        self.converters = {}
        self.recording = None
        self.live = None
        self.live_failed = False
        self.result = {}
        self.started = 0.0
        self.finalizer = None

    def status(self):
        return {"state": self.state, "armed": not self.done, "devices": self.devices,
                "number": self.number, "session_id": self.session_id, "can_hangup": self.can_hangup,
                "hangup_pending": self.hangup_timer is not None,
                "error": self.error, "id": self.result.get("id"), "auto_transcribe": self.auto_transcribe}

    @property
    def can_hangup(self):
        phone = self.service.state
        return (not self.done and self.hangup_timer is None and self.dial_accepted and self.outgoing
                and phone.connected and not phone.held and phone.setup != 1
                and (phone.active or phone.setup in (2, 3)))

    def request_hangup(self, session_id):
        if session_id != self.session_id or not self.can_hangup:
            raise RuntimeError("当前没有可挂断的本次人工外呼，请检查 iPhone")
        self.error = ""
        self.hangup_timer = asyncio.get_running_loop().call_later(5, self._hangup_unconfirmed)
        try:
            self.service.transport.control("hangup")
        except (OSError, RuntimeError):
            self._hangup_unconfirmed()
            raise RuntimeError("挂断指令发送失败，请在 iPhone 上确认") from None

    def _hangup_unconfirmed(self):
        if self.hangup_timer:
            self.hangup_timer.cancel()
            self.hangup_timer = None
            self.error = "尚未确认挂断，请检查 iPhone。"

    def current(self):
        if self.recording and not self.done:
            return {**self.result, **self._captions(),
                    "elapsed_seconds": round(time.monotonic() - self.started, 2)}

    def _captions(self):
        if self.live and not self.live_failed:
            try:
                return self.live.snapshot()
            except Exception:
                self.live_failed = True
        return {"live_state": "unavailable", "live_transcripts": []}

    async def dial(self):
        try:
            try:
                self.devices = await self.headset.open()
            finally:
                self.open_finished.set()
            # Permission prompts can take long enough for another call to start.
            if not self.done:
                await self.service.refresh()
            if self.done or self.service.closed.is_set():
                raise RuntimeError(self.error or "已取消呼出")
            phone = self.service.state
            if not phone.connected or phone.firmware != 1 or phone.active or phone.setup or phone.held:
                raise RuntimeError("iPhone 未连接或已有通话，未拨号")
        except Exception as exc:
            message = str(exc) if isinstance(exc, RuntimeError) else "耳麦启动失败，请检查 Mac 声音设置和麦克风权限"
            self.fail(message)
            await self.finalizer
            raise RuntimeError(message) from None
        self.state = "dialing"
        self.dial_timer = asyncio.get_running_loop().call_later(
            DIAL_ACK_TIMEOUT, self.fail, "未确认 iPhone 已发起外呼，请检查手机，避免重复拨号。")
        try:
            self.service.transport.control("dial:" + self.number)
        except (OSError, RuntimeError):
            self.fail("拨号指令发送异常，请在 iPhone 上确认，未自动重拨。")
            raise RuntimeError(self.error) from None

    def on_control(self, message: str):
        if self.done or self.state == "preparing":
            return
        phone = self.service.state
        if not phone.connected:
            self.fail("手机蓝牙或 USB 已断开，请在 iPhone 上确认通话状态。")
            return
        if phone.setup == 1 or phone.held:
            self.finish("cancelled", "检测到来电或通话保持，已退出人工模式，请在 iPhone 上继续。")
            return
        if message.startswith("resp:dial "):
            if message != "resp:dial queued":
                self.fail("设备未接受拨号，请确认 iPhone 已连接且空闲。")
                return
            self.dial_accepted = True
        if self.hangup_timer and message.startswith("resp:hangup ") and message != "resp:hangup queued":
            self._hangup_unconfirmed()
        if message.startswith("evt:at code=") and message != "evt:at code=0":
            if self.hangup_timer:
                self._hangup_unconfirmed()
            elif not self.answered:
                self.fail("iPhone 拒绝拨号或对方未接通，请查看手机。")
            return
        # Both the board's acceptance and an outgoing setup indication are required.
        if phone.setup in (2, 3):
            self.outgoing = True
        if not (self.dial_accepted and self.outgoing):
            if phone.active and not self.outgoing:
                self.finish("cancelled", "无法确认是本次外呼，未接管通话。")
            elif message == "evt:call_idle" or (self.outgoing and not phone.active and not phone.setup):
                self.finish("cancelled", "通话未接通。")
            return
        if self.dial_timer:
            self.dial_timer.cancel()
            self.dial_timer = None
        if not phone.active:
            if self.answered or message == "evt:call_idle" or (message.startswith("state:") and not phone.setup):
                if self.recording:
                    self.finish("ended", confirmed=True)
                else:
                    self.finish("cancelled", "通话结束，未收到已接通的通话音频。")
                return
            self.state = "dialing"
        else:
            self.answered = True
        try:
            if not phone.audio:
                if self.rate:
                    self.headset.deactivate()
                    self.rate = 0
                if self.answered:
                    self.state = "disconnected" if self.recording else "waiting_audio"
                return
            if phone.rate not in (8000, 16000):
                self.fail("无法识别手机通话采样率，请切回 iPhone。")
                return
            # Drop buffered ringback-era microphone samples before starting the uplink.
            if self.rate != phone.rate or (self.answered and not self.recording):
                self.headset.activate(phone.rate)
                self.rate = phone.rate
                self.converters.clear()
            if self.answered and not self.recording:
                self._begin()
            if self.recording:
                # SCO may close immediately before the call-idle notification.
                if self.state == "disconnected":
                    self.result["audio_interruptions"] += 1
                self.state = "talking"
        except Exception:
            self.fail("无法启动录音或耳麦，请检查磁盘空间和音频设备，并切回 iPhone。")

    def _begin(self):
        call_id = self.session_id
        self.path = self.root / "calls" / call_id
        self.started = time.monotonic()
        self.recording = CallRecording(self.path, self.rate, manual=True)
        # Caption errors must not reach the call/recording failure handler.
        try:
            self.live = ManualLive(self.root, self.rate)
        except Exception:
            self.live_failed = True
        self.result = {"id": call_id, "mode": "manual", "state": "talking", "number": self.number,
                       "created_at": time.strftime("%Y-%m-%dT%H:%M:%S%z"), "rate": self.rate,
                       "audio_bytes": {"remote": 0, "local": 0}, "audio_interruptions": 0,
                       "transcription_state": "pending", "hangup_confirmed": False}
        save_result(self.path, self.result)

    def _record(self, track: str, pcm: bytes):
        timestamp = time.monotonic() - self.started - len(pcm) / (2 * self.rate)
        if self.rate != self.recording.rate:
            if track not in self.converters:
                self.converters[track] = Resampler(self.rate, self.recording.rate)
            pcm = self.converters[track].convert(pcm)
        if pcm:
            self._write(track, pcm, max(0, timestamp))

    def _write(self, track: str, pcm: bytes, timestamp: float):
        self.recording.write(track, pcm, timestamp)
        self.result["audio_bytes"][track] += len(pcm)
        if self.live and not self.live_failed:
            try:
                self.live.feed(track, pcm, self.recording.positions[track])
            except Exception:
                self.live_failed = True

    def remote(self, pcm: bytes):
        if not self.rate or self.done:
            return
        try:
            self.headset.play(pcm)  # Ringback is audible, but never recorded.
            if self.state == "talking":
                self._record("remote", pcm)
        except Exception:
            self.fail("播放或保存对方录音失败，请切回 iPhone。")

    def mic(self, pcm: bytes):
        if self.state != "talking" or self.done:
            return
        try:
            self.service.transport.send(1, pcm)
            self._record("local", pcm)
        except Exception:
            self.fail("耳麦声音发送或录音失败，请切回 iPhone。")

    def fail(self, message: str):
        self.finish("failed", message)

    def finish(self, state="cancelled", error="", *, confirmed=False):
        if self.done:
            return
        self.done, self.state, self.error = True, state, error
        for timer in (self.dial_timer, self.hangup_timer):
            if timer:
                timer.cancel()
        self.dial_timer = self.hangup_timer = None
        self.headset.deactivate()
        if self.recording:
            duration = time.monotonic() - self.started
            try:
                for track, converter in self.converters.items():
                    tail = converter.convert(b"", final=True)
                    if tail:
                        self._write(track, tail, 0)
                self.recording.close(duration)
            except Exception:
                self.state, self.error = "failed", "录音写入失败，请检查磁盘空间和录音完整性。"
                confirmed = False
            outcome = "completed" if confirmed else "failed"
            self.result.update(duration_seconds=round(duration, 2), hangup_confirmed=confirmed,
                               call_state=outcome, state="transcribing" if confirmed else outcome,
                               transcription_state="finalizing" if confirmed else "failed")
            if not confirmed:
                self.result["error"] = self.error or "已提前退出人工模式，请在 iPhone 上确认通话状态。"
                self.result["transcription_error"] = "录音提前结束，可手动转写已保存的部分。"
            try:
                save_result(self.path, self.result)
            except OSError:
                confirmed = False
                self.state, self.error = "failed", "无法保存通话记录，请检查磁盘空间。"
        self.finalizer = asyncio.create_task(self._finalize(confirmed))
        self.service.manual_jobs.add(self.finalizer)
        self.finalizer.add_done_callback(self.service.manual_jobs.discard)

    async def _finalize(self, confirmed):
        key, self.key = self.key, ""
        await self.open_finished.wait()
        with contextlib.suppress(Exception):
            await self.headset.close()
        if not self.recording:
            return
        local = {}
        if self.live:
            try:
                interrupted = not confirmed or self.live_failed or bool(self.result["audio_interruptions"])
                local = await self.live.close(self.path, interrupted)
            except Exception:
                self.error = "未能保存本地转写，录音仍可单独查看。"
            finally:
                self.live = None
        try:
            if confirmed and (key or not local):
                self.result.update(state="transcribing", transcription_state="transcribing")
                save_result(self.path, self.result)
                await asyncio.to_thread(transcribe_saved, self.path, key)
            elif local:
                self.result.update(local, state=self.result["call_state"])
                save_result(self.path, self.result)
        except OSError:
            self.error = "无法保存转写结果，请检查本地文件。"
