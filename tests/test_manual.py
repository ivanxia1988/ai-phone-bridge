import asyncio
import http.client
import json
import sys
import threading
import wave
from unittest.mock import Mock

import pytest

from phone_bridge.service import PhoneService
from phone_bridge.ui import ConsoleController, make_server


def start_request(**options):
    return {"op": "manual-start", "number": "5550100", **options}


def hangup_request(phone):
    return {"op": "manual-hangup", "session_id": phone.manual.status()["session_id"]}


class FakeHeadset:
    def __init__(self, loop, on_mic, on_error):
        self.input = on_mic
        self.error = on_error
        self.output = []
        self.closed = False
        self.closed_event = asyncio.Event()
        self.rate = 0

    async def open(self):
        return {"input": "测试麦克风", "output": "测试耳机"}

    def play(self, pcm):
        assert self.rate
        self.output.append(pcm)

    def activate(self, rate):
        self.rate = rate

    def deactivate(self):
        self.rate = 0

    async def close(self):
        self.closed = True
        self.closed_event.set()


class Transport:
    def __init__(self, phone):
        self.phone = phone
        self.local = []
        self.commands = []
        self.auto_ack = True

    def send(self, direction, payload):
        assert direction == 1
        self.local.append(payload)

    def control(self, command):
        assert command in ("dial:5550100", "hangup")
        self.commands.append(command)
        if command.startswith("dial:") and self.auto_ack:
            self.phone.event("resp:dial queued")


@pytest.fixture
def phone(tmp_path, monkeypatch):
    monkeypatch.setattr("phone_bridge.service.ROOT", tmp_path)
    monkeypatch.setattr("phone_bridge.manual.Headset", FakeHeadset)
    monkeypatch.setattr("requests.post", lambda *args, **kwargs: pytest.fail("unexpected HTTP request"))
    monkeypatch.delenv("OPENAI_API_KEY", raising=False)
    service = PhoneService("fake", realtime_factory=lambda *_: pytest.fail("unexpected AI session"))
    service.transport = Transport(service)

    async def refresh():
        pass

    service.refresh = refresh
    service.event = lambda text: service._receive(2, text.encode())
    service.event("state:conn=3 audio=0 call=0 setup=0 held=0 rate=8000 firmware=1")
    return service


@pytest.mark.parametrize("request_data", [
    {"op": "manual-start"}, start_request(number=""), start_request(number="5550100\nhangup"),
    start_request(number="１２３４５"),
])
def test_invalid_number_never_dials(phone, request_data):
    with pytest.raises(ValueError):
        asyncio.run(phone.command(request_data))
    assert not phone.transport.commands and not phone.manual_busy


def test_busy_during_headset_open_never_dials_or_takes_over(phone, tmp_path, monkeypatch):
    async def interrupted_open(self):
        phone.event("evt:setup=1")
        phone.event("evt:call_active")
        return {}

    monkeypatch.setattr(FakeHeadset, "open", interrupted_open)

    async def scenario():
        with pytest.raises(RuntimeError):
            await phone.command(start_request())
        phone.event("evt:audio_connected rate=8000")
        phone._receive(0, b"external")
        assert phone.manual.headset.closed and not phone.manual_busy
        assert not phone.transport.commands and not (tmp_path / "calls").exists()

    asyncio.run(scenario())


@pytest.mark.parametrize("rejection", ["resp:dial busy", "evt:at code=3"])
def test_rejected_dial_cannot_record_or_hang_up_other_calls(phone, tmp_path, rejection):
    async def scenario():
        phone.transport.auto_ack = False
        await phone.command(start_request())
        if rejection.startswith("evt:"):
            phone.event("resp:dial queued")
            phone.event("evt:setup=2")
        phone.event(rejection)
        phone.event("evt:call_active")
        phone.event("evt:audio_connected rate=8000")
        phone._receive(0, b"external")
        await phone.manual.finalizer
        assert not phone.manual_busy and not phone.manual.can_hangup
        with pytest.raises(RuntimeError):
            await phone.command(hangup_request(phone))
        assert not (tmp_path / "calls").exists()
        assert phone.transport.commands == ["dial:5550100"]

    asyncio.run(scenario())


@pytest.mark.parametrize("only_event", ["resp:dial queued", "evt:setup=2"])
def test_incomplete_ownership_times_out_without_redial_or_hangup(phone, tmp_path, only_event, monkeypatch):
    monkeypatch.setattr("phone_bridge.manual.DIAL_ACK_TIMEOUT", 0.01)

    async def scenario():
        phone.transport.auto_ack = False
        await phone.command(start_request())
        phone.event(only_event)
        assert not phone.manual.can_hangup
        with pytest.raises(RuntimeError):
            await phone.command(hangup_request(phone))
        await asyncio.wait_for(phone.manual.headset.closed_event.wait(), 1)
        await phone.manual.finalizer
        assert not phone.manual_busy
        phone.event("resp:dial queued")
        phone.event("evt:setup=2")
        phone.event("state:audio=2 call=1 setup=0")
        assert not (tmp_path / "calls").exists()
        assert phone.transport.commands == ["dial:5550100"]

    asyncio.run(scenario())


def test_active_and_audio_before_dial_ack_do_not_authorize_recording(phone, tmp_path):
    async def scenario():
        phone.transport.auto_ack = False
        await phone.command(start_request())
        phone.event("evt:setup=3")
        phone.event("evt:call_active")
        phone.event("evt:audio_connected rate=8000")
        phone._receive(0, b"remote")
        phone.manual.headset.input(b"mic")
        assert not phone.manual.can_hangup and not phone.transport.local
        assert not (tmp_path / "calls").exists()
        await phone.command({"op": "manual-stop"})
        await phone.manual.finalizer
        assert phone.transport.commands == ["dial:5550100"]

    asyncio.run(scenario())


def test_duplicate_start_stale_hangup_and_explicit_hangup_waits_for_idle(phone):
    async def scenario():
        phone.transport.auto_ack = False
        await phone.command(start_request())
        with pytest.raises(RuntimeError):
            await phone.command(start_request())
        phone.event("resp:dial queued")
        phone.event("evt:setup=3")
        phone.event("state:audio=2 call=1 setup=0")
        phone._receive(0, b"remote")
        assert phone.manual.can_hangup
        with pytest.raises(RuntimeError):
            await phone.command({"op": "manual-hangup", "session_id": "other-session"})
        assert phone.transport.commands == ["dial:5550100"]
        await phone.command(hangup_request(phone))
        assert phone.transport.commands == ["dial:5550100", "hangup"]
        phone.event("resp:hangup queued")
        assert phone.manual_busy and not phone.manual.headset.closed
        assert not phone.manual.result["hangup_confirmed"]
        phone.event("evt:call_idle")
        await phone.manual.finalizer
        assert phone.manual.result["hangup_confirmed"] and not phone.manual_busy
        assert phone.transport.commands == ["dial:5550100", "hangup"]

    asyncio.run(scenario())


@pytest.mark.parametrize("rate", [8000, 16000])
def test_console_dial_answer_iphone_hangup_transcribes_closed_tracks_once(phone, rate, tmp_path, monkeypatch):
    jobs = []

    def transcribe(path, key):
        assert key == "test-only"
        assert phone.manual.headset.closed
        for role, byte in (("remote", b"R"), ("local", b"L")):
            with wave.open(str(path / (role + ".wav"))) as wav:
                assert wav.getframerate() == rate
                samples = wav.readframes(wav.getnframes())
                assert samples.strip(b"\0") == byte * (rate // 50)
        jobs.append(path)
        return {"transcription_state": "completed", "transcription_error": ""}

    monkeypatch.setattr("phone_bridge.manual.transcribe_manual", transcribe)

    async def scenario():
        result = await phone.command(start_request(api_key="test-only"))
        assert result["armed"] and result["auto_transcribe"]
        assert phone.transport.commands == ["dial:5550100"]
        with pytest.raises(RuntimeError, match="人工通话"):
            await phone.command({"op": "call"})
        assert (await phone.command({"op": "hangup"}))["state"] == "no_managed_call"
        headset = phone.manual.headset
        phone.event("evt:setup=2")
        phone.event("evt:setup=3")
        phone.event(f"evt:audio_connected rate={rate}")
        phone._receive(0, b"ring")
        headset.input(b"before")
        assert headset.output == [b"ring"] and not phone.transport.local
        assert not (tmp_path / "calls").exists()
        phone.event("evt:setup=0")
        phone.event("evt:call_active")
        local, remote = b"L" * (rate // 50), b"R" * (rate // 50)
        headset.input(local)
        phone._receive(0, remote)
        live = phone.status()
        assert live["current_call"]["audio_bytes"] == {"remote": len(remote), "local": len(local)}
        assert live["manual"]["state"] == "talking"
        assert not jobs
        phone.event("evt:call_idle")
        phone.event("evt:call_idle")
        headset.input(b"after")
        phone._receive(0, b"after")
        assert phone.transport.local == [local] and headset.output == [b"ring", remote]
        await phone.manual.finalizer
        assert phone.status()["current_call"] is None
        assert not phone.manual_busy
        assert len(jobs) == 1
        path = jobs[0]
        raw = (path / "result.json").read_text()
        assert "test-only" not in raw + json.dumps(phone.status())
        result = json.loads(raw)
        assert result["state"] == result["transcription_state"] == "completed"
        assert result["mode"] == "manual" and result["hangup_confirmed"]
        assert result["number"] == "5550100"
        assert not (path / "agent.wav").exists() and not (path / "summary.md").exists()
        phone.event("evt:setup=2")
        phone.event("evt:call_active")
        assert not phone.manual_busy
        assert len(list((tmp_path / "calls").iterdir())) == 1
        assert phone.transport.commands == ["dial:5550100"]

    asyncio.run(scenario())


@pytest.mark.parametrize("events", [
    ["evt:setup=1", "evt:call_active"],
    ["evt:call_active"],
    ["evt:setup=2", "evt:setup=0", "state:call=0 setup=0"],
    ["evt:setup=3", "evt:call_active", "evt:call_idle"],
    ["evt:disconnected"],
])
def test_no_recording_for_incoming_unanswered_or_unrouted_calls(phone, events, tmp_path):
    async def scenario():
        await phone.command(start_request())
        for message in events:
            phone.event(message)
        await phone.manual.finalizer
        assert not phone.manual_busy
        assert not (tmp_path / "calls").exists()
        assert not phone.transport.local
        assert phone.transport.commands == ["dial:5550100"]

    asyncio.run(scenario())


def test_audio_loss_is_not_hangup_and_no_key_preserves_tracks(phone):
    async def scenario():
        await phone.command(start_request())
        phone.event("evt:setup=2")
        phone.event("evt:call_active")
        phone.event("evt:setup=0")
        assert phone.manual.state == "waiting_audio"
        phone.event("evt:audio_connected rate=16000")
        first = phone.manual.path
        phone._receive(0, bytes(320))
        phone.event("evt:audio_disconnected")
        assert phone.manual.state == "disconnected" and not phone.manual.done
        phone.manual.headset.input(b"ignore")
        phone.event("evt:audio_connected rate=8000")
        for _ in range(10):
            phone.manual.headset.input(bytes(160))
        assert phone.manual.path == first and len(phone.transport.local) == 10
        phone.event("state:audio=0 call=0 setup=0")
        await phone.manual.finalizer
        info = json.loads((first / "result.json").read_text())
        assert info["transcription_state"] == "missing_key" and info["audio_interruptions"] == 1
        assert info["audio_bytes"]["local"] > 0
        assert (first / "local.wav").stat().st_size > 44

    asyncio.run(scenario())


@pytest.mark.parametrize("stop", ["stop", "usb", "hold", "mic"])
def test_interrupt_never_hangs_up_or_uploads(phone, stop, monkeypatch):
    monkeypatch.setattr("phone_bridge.manual.transcribe_manual", lambda *_: pytest.fail("unexpected upload"))

    async def scenario():
        await phone.command(start_request(api_key="test-only"))
        phone.event("evt:setup=2")
        phone.event("state:audio=2 call=1 setup=0")
        phone._receive(0, bytes(160))
        if stop == "stop":
            await phone.command({"op": "manual-stop"})
        elif stop == "hold":
            phone.event("state:held=1")
        elif stop == "mic":
            phone.manual.headset.error("测试断开")
        else:
            phone.event("evt:transport_lost")
        await phone.manual.finalizer
        assert phone.manual.headset.closed
        result = json.loads((phone.manual.path / "result.json").read_text())
        assert not result["hangup_confirmed"] and result["state"] == "failed"
        assert phone.transport.commands == ["dial:5550100"]

    asyncio.run(scenario())


def test_preparing_rejects_busy_phone_and_releases_failed_device(phone, monkeypatch):
    async def unavailable(self):
        raise RuntimeError("麦克风未授权")

    monkeypatch.setattr(FakeHeadset, "open", unavailable)

    async def scenario():
        phone.event("evt:call_active")
        with pytest.raises(RuntimeError):
            await phone.command(start_request())
        phone.event("evt:call_idle")
        with pytest.raises(RuntimeError, match="未授权"):
            await phone.command(start_request())
        assert phone.manual.headset.closed and not phone.manual_busy
        assert not phone.transport.commands

    asyncio.run(scenario())


def test_manual_call_has_no_ai_duration_limit_or_false_gap_on_normal_hangup(phone):
    async def scenario():
        await phone.command(start_request())
        phone.event("evt:setup=2")
        phone.event("state:audio=3 rate=16000 call=1 setup=0")
        phone.manual.started -= 601
        phone.event("state:audio=3 rate=16000 call=1 setup=0")
        assert phone.status()["current_call"]["elapsed_seconds"] >= 601
        assert phone.manual.state == "talking"
        phone.manual.started += 601
        phone.event("evt:audio_disconnected")
        phone.event("evt:call_idle")
        await phone.manual.finalizer
        assert phone.manual.result["audio_interruptions"] == 0
        assert phone.manual.result["hangup_confirmed"]

    asyncio.run(scenario())


def test_cancel_while_opening_mic_cannot_leave_the_device_open(phone, monkeypatch):
    async def scenario():
        opening, proceed = asyncio.Event(), asyncio.Event()

        async def delayed_open(self):
            opening.set()
            await proceed.wait()
            self.closed = False
            return {}

        monkeypatch.setattr(FakeHeadset, "open", delayed_open)
        start = asyncio.create_task(phone.command(start_request()))
        await asyncio.wait_for(opening.wait(), 1)
        await phone.command({"op": "manual-stop"})
        await asyncio.sleep(0)
        proceed.set()
        with pytest.raises(RuntimeError, match="取消"):
            await start
        assert phone.manual.headset.closed and not phone.manual_busy
        assert not phone.transport.commands

    asyncio.run(scenario())


def test_console_http_dial_and_hangup_use_the_same_manual_session(phone, tmp_path):
    async def scenario():
        loop = asyncio.get_running_loop()

        def rpc(payload):
            return asyncio.run_coroutine_threadsafe(phone.command(payload), loop).result(3)

        store = Mock()
        store.get.return_value = ''
        store.has.return_value = False
        controller = ConsoleController(tmp_path, lambda: ['fake'], rpc, store)
        server = make_server(controller, port=0)
        worker = threading.Thread(target=server.serve_forever, daemon=True)
        worker.start()
        port = server.server_port
        connection = http.client.HTTPConnection('127.0.0.1', port, timeout=5)
        headers = {'Origin': f'http://127.0.0.1:{port}', 'Content-Type': 'application/json'}

        def request(route, payload=None):
            body = json.dumps(payload) if payload is not None else None
            connection.request('POST' if body else 'GET', route, body, headers)
            response = connection.getresponse()
            raw = response.read()
            if route == '/':
                headers['Cookie'] = response.getheader('Set-Cookie').split(';', 1)[0]
            else:
                assert response.status == 200, raw
                return json.loads(raw)

        try:
            await asyncio.to_thread(request, '/')
            start = await asyncio.to_thread(request, '/api/manual/start', {'number': '5550100'})
            assert phone.transport.commands == ['dial:5550100']
            phone.event('evt:setup=2')
            phone.event('state:audio=2 call=1 setup=0')
            phone._receive(0, bytes(160))
            phone.manual.headset.input(bytes(160))
            status = await asyncio.to_thread(request, '/api/status')
            assert status['manual']['can_hangup'] and status['current_call']['number'] == '5550100'
            stop = await asyncio.to_thread(request, '/api/manual/hangup', {'session_id': start['session_id']})
            assert stop['hangup_pending'] and not stop['can_hangup']
            assert phone.transport.commands == ['dial:5550100', 'hangup']
            phone.event('evt:call_idle')
            await phone.manual.finalizer
            detail = await asyncio.to_thread(request, '/api/calls/' + start['session_id'])
            assert detail['result']['hangup_confirmed']
            assert detail['result']['transcription_state'] == 'missing_key'
            assert {'remote.wav', 'local.wav'} <= set(detail['files'])
        finally:
            connection.close()
            await asyncio.to_thread(server.shutdown)
            server.server_close()
            worker.join(timeout=2)

    asyncio.run(scenario())


def test_hangup_rejection_preserves_audio_and_does_not_repeat_command(phone):
    async def scenario():
        await phone.command(start_request())
        phone.event('evt:setup=2')
        phone.event('state:audio=2 call=1 setup=0')
        await phone.command(hangup_request(phone))
        phone.event('resp:hangup error')
        status = phone.manual.status()
        assert status['can_hangup'] and status['error'] and not status['hangup_pending']
        phone.manual.headset.input(bytes(160))
        assert phone.transport.local == [bytes(160)]
        assert phone.transport.commands == ['dial:5550100', 'hangup']
        phone.event('evt:call_idle')
        await phone.manual.finalizer

    asyncio.run(scenario())


@pytest.mark.parametrize("rate", [8000, 16000])
def test_two_local_caption_pipes_update_before_hangup_and_save_after_eof(phone, tmp_path, monkeypatch, rate):
    from phone_bridge.manual_live import helper_path

    # Real subprocess pipes, synthetic words. No dependency on installed Apple assets.
    binary = helper_path(tmp_path)
    binary.parent.mkdir()
    binary.touch(mode=0o700)
    spawn = asyncio.create_subprocess_exec
    child = """
import json, sys
print(json.dumps({'ready': True}), flush=True)
samples = sys.stdin.buffer.read(2)
speaker = {b'LL': 'local', b'RR': 'remote'}[samples]
print(json.dumps({'seconds': 0, 'text': speaker, 'final': False}), flush=True)
assert sys.stdin.buffer.read() == samples * 79
print(json.dumps({'seconds': 0.25, 'text': speaker + ' done', 'final': True}), flush=True)
"""

    async def launch(executable, arg, **kwargs):
        assert executable == binary and int(arg) == rate
        return await spawn(sys.executable, "-I", "-S", "-c", child, **kwargs)

    monkeypatch.setattr(asyncio, "create_subprocess_exec", launch)

    async def scenario():
        await phone.command(start_request())
        phone.event("evt:setup=2")
        phone.event(f"evt:audio_connected rate={rate}")
        phone._receive(0, b"ring")
        assert phone.status()["current_call"] is None
        phone.event("evt:call_active")
        phone._receive(0, b"R" * 160)
        phone.manual.headset.input(b"L" * 160)
        for _ in range(200):
            current = phone.status()["current_call"]
            if len(current["live_transcripts"]) == 2:
                break
            await asyncio.sleep(0.01)
        assert current["live_state"] == "listening"
        assert {r["role"]: r["text"] for r in current["live_transcripts"]} == {"remote": "remote", "local": "local"}
        assert not any(row["final"] for row in current["live_transcripts"])
        path = phone.manual.path
        phone.event("evt:call_idle")
        await phone.manual.finalizer
        rows = [json.loads(line) for line in (path / "live-transcripts.jsonl").read_text().splitlines()]
        assert len(rows) == 2
        assert all(row["text"] == row["role"] + " done" and row["final"] and row["seconds"] == 0.25 for row in rows)
        assert json.loads((path / "result.json").read_text())["transcription_state"] == "local"
        assert not (path / "transcripts.jsonl").read_text()  # Keep cloud retry independent.
        assert phone.status()["current_call"] is None

    asyncio.run(scenario())


@pytest.mark.parametrize("failure", ["open", "feed", "snapshot", "close"])
def test_caption_failure_never_ends_call_or_skips_post_call_asr(phone, monkeypatch, failure):
    from phone_bridge.manual_live import ManualLive

    def broken(*args):
        raise RuntimeError("worker failed")

    monkeypatch.setattr(ManualLive, "__init__" if failure == "open" else failure, broken)
    transcribe = Mock(return_value={"transcription_state": "completed"})
    monkeypatch.setattr("phone_bridge.manual.transcribe_manual", transcribe)

    async def scenario():
        await phone.command(start_request(api_key="test-only"))
        phone.event("evt:setup=2")
        phone.event("state:audio=2 call=1 setup=0")
        phone._receive(0, b"RR")
        phone.manual.headset.input(b"LL")
        current = phone.status()["current_call"]
        assert current["live_state"] == "unavailable"
        assert current["audio_bytes"] == {"local": 2, "remote": 2}
        assert phone.transport.local == [b"LL"] and phone.manual.headset.output == [b"RR"]
        assert phone.manual_busy and phone.manual.can_hangup
        transcribe.assert_not_called()
        phone.event("evt:call_idle")
        await phone.manual.finalizer
        transcribe.assert_called_once_with(phone.manual.path, "test-only")

    asyncio.run(scenario())
