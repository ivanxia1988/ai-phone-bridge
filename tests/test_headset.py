import asyncio
import sys

import pytest

from phone_bridge.headset import Headset


class FakeStream:
    def __init__(self, **options):
        self.__dict__.update(options)
        self.active = False

    def start(self):
        self.active = True

    def close(self):
        self.active = False
        self.finished_callback()

    def read_output(self):
        data = bytearray(self.channels * self.blocksize * 2)
        self.callback(data, self.blocksize, None, None)
        return bytes(data)


class Devices:
    PortAudioError = RuntimeError
    RawInputStream = RawOutputStream = FakeStream
    input_rate = output_rate = 16000
    channels = 2

    def query_devices(self, kind):
        return {"index": int(kind == "output"), "name": "fake-" + kind,
                "default_samplerate": getattr(self, kind + "_rate"),
                "max_output_channels": self.channels}


def tick(headset):
    headset._timer.cancel()
    headset._send_frame()


def test_earpiece_only_relays_live_call_and_clears_old_buffers(monkeypatch):
    monkeypatch.setitem(sys.modules, "sounddevice", Devices())

    async def scenario():
        frames, errors = [], []
        headset = Headset(asyncio.get_running_loop(), frames.append, errors.append)
        assert await headset.open() == {"input": "fake-input", "output": "fake-output"}
        mic, speaker = headset.streams
        packet = b"\x01\x02\x03\x04" * 80
        mic.callback(packet, 160, None, None)
        headset.play(packet)
        headset.activate(16000)
        tick(headset)
        assert not frames and speaker.read_output() == bytes(640)
        mic.callback(packet * 2, 320, None, None)
        tick(headset)
        assert frames == [packet]  # never burst two frames into the firmware
        headset.play(packet[:120])
        headset.play(packet[120:] + packet)
        assert speaker.read_output() == b"\x01\x02\x01\x02\x03\x04\x03\x04" * 80
        headset.deactivate()
        headset.activate(16000)
        tick(headset)
        assert frames == [packet] and speaker.read_output() == bytes(640)
        await headset.close()
        await headset.close()
        assert not errors and not mic.active and not speaker.active

    asyncio.run(scenario())


@pytest.mark.parametrize("phone_rate", [8000, 16000])
def test_separate_device_rates_and_mono_output(monkeypatch, phone_rate):
    devices = Devices()
    devices.input_rate, devices.output_rate, devices.channels = 48000, 44100, 1
    monkeypatch.setitem(sys.modules, "sounddevice", devices)

    async def scenario():
        frames, errors = [], []
        headset = Headset(asyncio.get_running_loop(), frames.append, errors.append)
        await headset.open()
        mic, speaker = headset.streams
        headset.activate(phone_rate)
        played = 0
        for _ in range(100):
            mic.callback(b"\x00\x10" * 480, 480, None, None)
            tick(headset)
            headset.play(b"\x00\x10" * (phone_rate // 100))
            played += any(speaker.read_output())
        assert 90 <= played <= 100
        assert 90 <= len(frames) <= 100
        assert all(len(p) == phone_rate // 100 * 2 and any(p) for p in frames)
        mic.finished_callback()
        speaker.finished_callback()
        await asyncio.sleep(0)
        assert len(errors) == 1 and headset._timer is None
        await headset.close()

    asyncio.run(scenario())


def test_output_open_failure_releases_mic_and_sanitizes_error(monkeypatch):
    devices = Devices()
    mic = FakeStream(finished_callback=lambda: None)
    devices.RawInputStream = lambda **kwargs: mic

    def fail(**kwargs):
        raise OSError("private device details")

    devices.RawOutputStream = fail
    monkeypatch.setitem(sys.modules, "sounddevice", devices)

    async def scenario():
        headset = Headset(asyncio.get_running_loop(), pytest.fail, pytest.fail)
        with pytest.raises(RuntimeError, match="麦克风权限") as exc:
            await headset.open()
        assert not mic.active and "private" not in str(exc.value)
        await headset.close()

    asyncio.run(scenario())


def test_bluetooth_stereo_to_mono_switch_and_immediate_disconnect(monkeypatch):
    devices = Devices()
    devices.output_rate = 48000
    attempts = []

    def switched(**options):
        attempts.append((options["device"], options["channels"], options["samplerate"]))
        if options["channels"] == 2:
            raise devices.PortAudioError("no stereo profile")
        return FakeStream(**options)

    devices.RawOutputStream = switched
    monkeypatch.setitem(sys.modules, "sounddevice", devices)

    async def scenario():
        headset = Headset(asyncio.get_running_loop(), pytest.fail, pytest.fail)
        await headset.open()
        assert attempts == [(1, 2, 48000), (1, 1, 16000)]
        headset.activate(16000)
        mic, speaker = headset.streams
        mic.callback(bytes(320), 160, None, None)
        headset.play(b"\x01\x02" * 160)
        headset.deactivate()
        assert headset._timer is None and speaker.read_output() == bytes(320)
        await headset.close()

    asyncio.run(scenario())
