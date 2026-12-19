"""Board regressions use mock hardware, temporary media and synthetic audio."""

import ast
import base64
import io
import json
import wave
from pathlib import Path

import pytest
import sys

sys.path.insert(0, str(Path(__file__).resolve().parents[1] / "micropython" / "geo_pet"))
import gp_app, gp_ble_pass, gp_clock, gp_geo, gp_mqtt_audio, gp_storage


@pytest.fixture
def app(tmp_path, monkeypatch):
    monkeypatch.setattr(gp_clock, "ticks_ms", lambda: 2000)
    return gp_app.GeoPetApp(
        {"mqtt_broker": "", "mqtt_backup_broker": "", "enable_lcd": False},
        mock_hw=True,
        flash_dir=str(tmp_path / "flash"),
        media_dir=str(tmp_path / "media"),
    )


def test_modules():
    files = list(Path(gp_app.__file__).parent.glob("*.py"))
    assert len(files) == 13
    for f in files:
        for node in ast.walk(ast.parse(f.read_text())):
            assert not isinstance(node, ast.JoinedStr)
            if isinstance(node, ast.Constant):
                assert node.value not in ("D8", "PD8")


def test_coincident_step(app):
    app.sensors.sample_motion = lambda: dict(steps_added=1, shake=False, dizzy=False, walking=True)
    app.step_once()
    assert app.pet["total_steps"] == app.pet["daily_steps"] == 1
    assert app.pet["xp"] == 66 and app.state == "WALKING"


def test_sensors(app):
    for t, h, v, state in [
        (32, 90, 1, "HOT_SWEAT"),
        (10, 90, 1, "COLD_SHIVER"),
        (22, 90, 1, "HUMID_UMBRELLA"),
        (32, 45, 2.35, "SLEEPING"),
        (22, 45, 2, "SLEEPING"),
        (22, 45, 1.85, "AWAKE"),
    ]:
        app.sensors.set_env_override(t, h, v)
        app.sensors.sample_environment()
        assert app._evaluate_physical_state() == state


def test_joystick_reporting(app):
    for b in (True, False):
        app.sensors.has_joystick = b
        assert app.build_state_payload()["has_joystick"] is b


def test_repeat_hot_cooldown(app):
    spoken = []
    app.audio.available = True
    app.audio.speak_tts_blocking = spoken.append
    for t in [31, 25, 31]:
        app.sensors.temp_c = t
        app._evaluate_physical_state()
    assert len(spoken) == 1


def test_threshold_write_failed(app):
    cfg = dict(app.cfg)
    app.storage.save_thresholds = lambda obj: False
    assert not app.handle_command({"action": "update_config", "config": {"hot_temp_c": 25}})["ok"]
    assert app.cfg == cfg == app.sensors.cfg


def test_threshold_roundtrip(app):
    cfg = app.cfg
    result = app.handle_command(
        {"action": "update_config", "config": {"dark_sleep_v": 1.7, "bright_wake_v": 2.2, "mqtt_port": 9000}}
    )
    assert result["ok"] and app.cfg is cfg and cfg["bright_wake_v"] == 1.55
    assert cfg["mqtt_port"] != 9000 and "mqtt_port" not in app.storage.load_thresholds()


def test_audio_busy(app):
    app.audio.recording = True
    app.state = "RECORDING_VOICE"
    app.storage.remove_media = lambda path: pytest.fail("deleted active recording")
    assert not app.begin_voice_postcard()[0]
    assert not app.receive_visit_and_play("test")["ok"]
    app._handle_streetpass_peer({"peer_id": "a"})
    assert app.state == "RECORDING_VOICE"


def test_playback_busy(app):
    app.audio.available = app.audio.playing_wav = True
    app.state = "PLAYING_VOICE"
    app.audio.speak_tts_blocking = lambda t: pytest.fail("interrupted playback")
    app._say("test", force=True)
    app._handle_streetpass_peer({"peer_id": "a"})
    assert app.state == "PLAYING_VOICE"


def test_failed_visit(app):
    app.http.download_visit_wav = lambda *args: (False, {"error": "offline"})
    before = json.dumps(app.pet)
    assert not app.receive_visit_and_play("offline", gift_snack="gift")["ok"]
    assert before == json.dumps(app.pet) and app.last_voice_visit_id is None


def test_replay(app):
    app.http.download_visit_wav = lambda *args: (True, {"bytes": 500})
    app.audio.start_play_wav = lambda *args, **kw: (True, "playing")
    for i in range(2):
        assert app.receive_visit_and_play("v1", gift_snack="gift")["play_ok"]
        app.state = "AWAKE"
    assert app.pet["visits_received"] == app.pet["snacks"]["gift"] == 1


def test_bad_input_not_fatal(app):
    app._queue_cmd({"action": "walk_steps", "steps": "?"})
    app._queue_cmd({"action": "walk_steps", "steps": 3})
    app.step_once()
    assert app.pet["total_steps"] == 3


def test_ten_cities():
    assert len(gp_geo.CITY_ATLAS) == 10
    for city in gp_geo.CITY_ATLAS:
        assert gp_geo.match_city(city["lat"], city["lon"])[0]["code"] == city["code"]
    assert gp_geo.match_city(0, 0)[0] is None


def test_real_distance(app):
    storage = app.storage
    for lat, lon, ts, want in [
        (31, 121, 1000, 1000),
        (31.0001, 121, 1299, 1000),
        (31.0001, 121, 1300, 1300),
        (31.0015, 121.0014, 1301, 1301),
    ]:
        assert storage.save_last_location(dict(lat=lat, lon=lon, ts=ts))
        assert storage.load_last_location()["ts"] == want


def test_ble():
    enc = gp_ble_pass.build_streetpass_adv_hex
    assert (
        enc("geo_pet_01", "MOCHI", 2, "AWAKE", "SH", 1)
        == "0201060C09554B5045545F4D4F4348490AFF554B013B9A02010101"
    )
    for stage in range(4):
        frame = enc("foo", "VeryLongName", 2, "WALKING", "CD", stage)
        assert len(frame) <= 62
        assert gp_ble_pass.parse_streetpass_adv_hex(frame)["peer_stage"] == stage


def test_stale_cellular(app):
    class Network:
        def is_connected(self):
            return False

        def get_ip(self):
            return "0.0.0.0"

    app.net._net_cls = Network
    app.net.ip_addr = "192.0.2.1"
    app.net.net_online = True
    assert not app.net.query_cellular()


def test_ufs_interrupted(app):
    storage = app.storage
    media = storage._media
    assert storage.save_thresholds({"hot_temp_c": 30})
    original = media.write_bytes

    def interrupted(path, data):
        if path == "gp_thresholds.json":
            original(path, b"{")
            raise OSError("power loss")
        original(path, data)

    media.write_bytes = interrupted
    assert not storage.save_thresholds({"hot_temp_c": 25})
    assert storage.load_thresholds() == {"hot_temp_c": 30}
    media.write_bytes = original
    assert storage.save_thresholds({"hot_temp_c": 26})
    assert storage.load_thresholds() == {"hot_temp_c": 26}


def test_short_write():
    class FakeFile:
        @staticmethod
        def open(*args):
            return FakeFile()

        def write(self, chunk):
            return 0

        def close(self):
            pass

    with pytest.raises(OSError):
        gp_storage._QuectelMediaBackend(FakeFile).write_bytes("UFS:test", b"xyz")


def test_mqtt_audio(app):
    buf = io.BytesIO()
    with wave.open(buf, "wb") as w:
        w.setparams((1, 2, 8000, 0, "NONE", ""))
        w.writeframes(b"\x00\x01" * 24000)
    wav = buf.getvalue()
    chunks = []

    class Link:
        def request_audio(self, fields):
            action = fields["action"]
            pos = fields.get("offset", 0)
            if action == "upload_chunk":
                assert pos == sum(map(len, chunks))
                data = base64.b64decode(fields["data"])
                assert 0 < len(data) <= 2048
                chunks.append(data)
                return dict(ok=True, offset=pos + len(data))
            if action == "download":
                return dict(ok=True, offset=pos, size=len(wav), data=base64.b64encode(wav[pos : pos + 2048]))
            return dict(ok=True, upload_id="test")

    c = gp_mqtt_audio.GeoPetMqttAudioClient(Link())
    app.storage._media.write_bytes("in.wav", wav)
    assert c.upload_voice_postcard(app.storage, {}, "in.wav")[0]
    assert b"".join(chunks) == wav and len(chunks) == 24
    assert c.download_visit_wav(app.storage, "test", "out.wav")[0]
    assert app.storage._media.read_bytes("out.wav") == wav


def test_clock_correction(monkeypatch):
    import calendar, time
    from types import SimpleNamespace

    rtc = []
    tick = [0]
    monkeypatch.setattr(gp_clock, "_anchor", None)
    monkeypatch.setattr(gp_clock, "ticks_ms", lambda: tick[0])
    monkeypatch.setattr(
        gp_clock, "machine", SimpleNamespace(RTC=lambda: SimpleNamespace(datetime=rtc.append))
    )
    start = (2026, 12, 19, 17, 11, 20)
    stamp = calendar.timegm(start)
    monkeypatch.setattr(
        gp_clock,
        "time",
        SimpleNamespace(
            gmtime=time.gmtime, time=lambda: stamp + 56, mktime=lambda dt: calendar.timegm(dt[:6])
        ),
    )
    assert gp_clock.set_rtc_tuple(start) and rtc[-1][3] == 6
    assert not gp_clock.set_rtc_tuple((2026, 2, 31, 0, 0, 0))
    tick[0] = 60500
    gp_clock.correct_rtc_drift()
    assert rtc[-1] == (2026, 12, 19, 6, 17, 12, 20, 0)


def test_wrap_deadline(app, monkeypatch):
    tick = [31000]
    monkeypatch.setattr(gp_clock, "ticks_ms", lambda: tick[0])
    monkeypatch.setattr(gp_clock, "ticks_add", lambda a, b: (a + b) % 32768)
    monkeypatch.setattr(gp_clock, "ticks_diff", lambda a, b: (a - b + 16384) % 32768 - 16384)
    assert app._evaluate_physical_state() == "AWAKE"
    app._evaluate_physical_state({"dizzy": True})
    tick[0] = 5231
    assert app._evaluate_physical_state() == "DIZZY"
    tick[0] = 5232
    assert app._evaluate_physical_state() == "AWAKE"
