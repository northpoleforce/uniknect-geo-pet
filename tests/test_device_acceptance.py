"""Board-specific timing, peripheral, protocol and persistence checks without live accounts."""

import base64
import io
import sys
import wave
from pathlib import Path
from types import SimpleNamespace

import pytest

ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(ROOT / "micropython/geo_pet"))
sys.path.insert(0, str(ROOT / "tools"))
import deploy_geo_pet
import gp_app
import gp_audio
import gp_ble_pass
import gp_clock
import gp_comms
import gp_config
import gp_geo
import gp_lcd
import gp_mqtt_audio
import gp_sensors
import gp_storage


@pytest.fixture
def tick(monkeypatch):
    now = [10000]
    monkeypatch.setattr(gp_clock, "ticks_ms", lambda: now[0])
    monkeypatch.setattr(gp_clock, "sleep_ms", lambda ms: now.__setitem__(0, now[0] + ms))
    return now


@pytest.fixture
def app(tmp_path, tick):
    return gp_app.GeoPetApp(
        {"mqtt_broker": "", "mqtt_backup_broker": "", "enable_lcd": False},
        mock_hw=True,
        flash_dir=str(tmp_path / "flash"),
        media_dir=str(tmp_path / "media"),
    )


def test_firmware_package():
    paths = list((ROOT / "micropython/geo_pet").glob("*.py"))
    assert len(deploy_geo_pet.FLASH_FILES) == 13
    assert {p.name for p in paths} == set(deploy_geo_pet.FLASH_FILES)
    used = 0
    for path in paths:
        compact = deploy_geo_pet.strip_python_source(path.read_text(), path.name)
        compile(compact, path.name, "exec")
        used += (len(compact) + 511) // 512
    assert used + 8 < 445
    with pytest.raises(ValueError):
        deploy_geo_pet.strip_python_source("def broken(", "invalid.py")


def test_paced_cycle(app, tick):
    for duration in (0, 37, 119, 120, 198, 420):
        start = tick[0]
        app.step_once = lambda: gp_clock.sleep_ms(duration)
        app.run_cycle()
        assert tick[0] - start == max(120, duration + 1)


def test_sensor_tick_exactly_once(app, tick):
    tick[0] += 1500
    calls = []
    app.sensors.sample_environment = lambda: calls.append("env")
    app.sensors.sample_motion = lambda: dict(steps_added=1, walking=True, dizzy=False, shake=False)
    app.step_once()
    assert calls == ["env"]
    assert app.pet["total_steps"] == 1 and app.state == "WALKING"


def test_dizzy_has_priority_and_expires_in_main_loop(app, tick):
    app._evaluate_physical_state({"dizzy": True}, speak_hw=False)
    first = dict(app.pet)
    tick[0] += 6900
    app._evaluate_physical_state({"shake": True, "steps_added": 2}, speak_hw=False)
    assert app.pet == first
    app._last_env_ms = tick[0]
    tick[0] += 100
    app.step_once()
    assert app.state == "AWAKE"


def test_joystick_and_button(app, tick):
    s = app.sensors
    s.mock_mode = False
    value = [65535]
    press = [False]
    s._adc_joy = SimpleNamespace(read_u16=lambda: value[0])
    s._sw_pin = SimpleNamespace(value=lambda: press[0])

    def poll(raw, ms=120):
        value[0] = raw
        tick[0] += ms
        return s.poll_controls()

    assert poll(18000) is None and poll(18000) is None
    for direction, raw in [("LEFT", 100), ("UP", 9000), ("CENTER", 19000), ("DOWN", 34000), ("RIGHT", 50000)]:
        assert poll(65535) is None and poll(65535) is None
        assert poll(raw) is None and poll(raw) == "JOY_" + direction
        assert poll(raw, 1000) is None
    press[0] = True
    assert poll(65535) is None
    press[0] = False
    assert poll(65535, 100) == "SW_SHORT"
    press[0] = True
    assert poll(65535) is None and poll(65535, 599) is None
    assert poll(65535, 1) == "SW_LONG_START"
    assert poll(65535, 3000) is None
    press[0] = False
    assert poll(65535) == "SW_LONG_END"


def test_shake_and_impact_are_not_steps():
    p = gp_sensors.PedometerTracker()
    ev = p.feed(0, 0, 1.8, 1800)
    assert ev["shake"] and not ev["steps_added"]
    ev = p.feed(0, 0, 3.1, 4000)
    assert ev["dizzy"] and not ev["shake"] and not ev["steps_added"]
    ev = p.feed(0, 0, 3.1, 4200)
    assert not (ev["shake"] or ev["dizzy"] or ev["steps_added"])


def test_simulation_expires_independently_of_rtc(app, tick, monkeypatch):
    app.sensors.set_env_override(33, 90, 2.8, 2)
    monkeypatch.setattr(gp_clock, "unix_now", lambda: 0)
    assert app.sensors.sample_environment()["is_dark"]
    tick[0] += 2000
    assert app.sensors.sample_environment()["temp_c"] == 24.5
    assert app.sensors.env_override is None and not app.sensors.is_dark


@pytest.mark.parametrize(
    "lat,lon", [(None, 10), (float("nan"), 120), (10, float("inf")), (0, 0), (90.1, 40), (-70, -181)]
)
def test_location_rejects_invalid_fixes(app, lat, lon):
    loc = app.loc
    loc.gnss_started = True
    loc._gnss = SimpleNamespace(get_location=lambda: dict(latitude=lat, longitude=lon))
    assert loc.poll_gnss_once() is None
    assert not app.handle_command({"action": "travel_to", "lat": lat, "lon": lon})["ok"]
    assert loc.get_position()["loc_source"] == "home_fallback"
    assert not app.storage.load_last_location()


def test_cached_position_not_live_and_demo_never_cached(app, monkeypatch):
    fixes = []
    monkeypatch.setattr(gp_clock, "set_rtc_tuple", lambda x: fixes.append(x) or True)
    loc = app.loc
    loc.gnss_started = True
    loc._gnss = SimpleNamespace(
        get_location=lambda: dict(
            latitude=22.54, longitude=114.06, satellites=9, date="191226", utc_time="180701.0"
        )
    )
    assert loc.poll_gnss_once()["satellites"] == 9
    assert loc.get_position()["loc_source"] == "gnss_live"
    assert loc.poll_gnss_once() and fixes == [(2026, 12, 19, 18, 7, 1)]
    assert app._check_city_unlock(speak_hw=False)["code"] == "SZ"
    assert app._check_city_unlock(speak_hw=False) is None
    assert app.pet["snacks"]["椰子鸡肉干"] == 2
    assert app.handle_command({"action": "travel_to", "city_code": "CD"})["ok"]
    assert loc.get_position()["satellites"] == 0 and loc.get_position()["loc_source"] == "virtual_travel"
    cached = gp_comms.LocationEngine(app.storage, app.cfg).get_position()
    assert cached["loc_source"] == "gnss_cached" and cached["satellites"] == 0
    assert cached["lat"] == 22.54


def test_no_unlock_for_fallback_or_stale(app):
    app.cfg["home_lat"] = 30.572816
    app.cfg["home_lon"] = 104.066801
    assert app._check_city_unlock(False) is None
    app.loc.cached = dict(
        lat=30.572816, lon=104.066801, loc_source="gnss_live", ts=gp_clock.unix_now() - 61, satellites=8
    )
    assert app._check_city_unlock(False) is None
    assert app.pet["unlocked_cities"] == ["SH"]


def test_lbs_fallback_and_cleanup(app):
    deinit = []
    app.loc.has_lbs = True
    app.loc._lbs_cls = lambda: SimpleNamespace(
        get_location=lambda t: dict(latitude=39.9, longitude=116.4), deinit=lambda: deinit.append(True)
    )
    assert app.loc.poll_lbs_once()["loc_source"] == "lbs_cell"
    assert deinit == [True]
    assert app._check_city_unlock(False)["code"] == "BJ"


def test_radio_disabled_when_offline_and_retries_clock(app, monkeypatch, tick):
    events = []

    def query():
        app.net.net_online = False
        return False

    app.net.query_cellular = query
    app.net.connect = lambda force: events.append("connect")
    app.boot()
    assert not events and tick[0] == 18000
    app.net.net_online = True
    app.net.query_cellular = lambda: True
    monkeypatch.setattr(gp_clock, "is_clock_valid", lambda: "sync" in events)
    monkeypatch.setattr(gp_clock, "sync_rtc_via_http", lambda: events.append("sync"))
    tick[0] += 8000
    app.step_once()
    assert events == ["sync", "connect"]


def test_disconnected_network_does_not_keep_stale_ip(app):
    class Network:
        def is_connected(self):
            return False

        def get_ip(self):
            return "192.0.2.8"

    app.net._net_cls = Network
    app.net.mqtt_online = True
    assert not app.net.query_cellular()
    assert not app.net.ip_addr and not app.net.mqtt_online


def test_ble_corrupt_self_and_duplicate_frames(app, tick):
    frame = gp_ble_pass.build_streetpass_adv_hex("other", "MOCHI", 3, "WALKING", "CD", 0)
    own = gp_ble_pass.build_streetpass_adv_hex(app.cfg["device_id"], "MOCHI", 3, "WALKING", "CD", 0)
    for bad in [frame[:-2], frame.replace("554B01", "554B00"), frame + "0100" * 4, frame[:-4] + "FE00", own]:
        assert app.ble.inject_adv_frame(bad) is None
    assert app.ble.inject_adv_frame(frame)
    assert not app.ble.inject_adv_frame(frame)
    assert len(app.ble.drain_encounters()) == 1
    tick[0] += 120000
    assert app.ble.inject_adv_frame(frame)
    assert (
        gp_ble_pass.parse_gatt_card("PASS|p|猫|SH|2|小鱼".encode() + bytes(100))["exchanged_gift"] == "小鱼"
    )


def test_radio_updates_on_revisiting_and_level_up(app):
    app.boot()
    app.handle_command({"action": "travel_to", "city_code": "CD"})
    app.handle_command({"action": "travel_to", "city_code": "SH"})
    assert gp_ble_pass.parse_streetpass_adv_hex(app.ble.adv_hex)["peer_city"] == "SH"
    app.ble.server_ready = True
    app.pet["xp"] = 178
    app.pet_interact(False)
    peer = gp_ble_pass.parse_streetpass_adv_hex(app.ble.adv_hex)
    assert peer["peer_level"] == 5 and peer["peer_stage"] == 2


def test_bad_json_and_semantic_corruption_recover(app):
    st = app.storage
    for steps in [12, 13]:
        app.pet["total_steps"] = steps
        assert st.save_pet_state(app.pet)
    for broken in (b'{"xp":"broken"}', b'{"streetpass_peers":[5]}', b"\xff", b"{}"):
        st._media.write_bytes("gp_state.json", broken)
        restored = st.load_pet_state()
        assert restored["total_steps"] == 12
        assert st.save_pet_state(restored)
        assert b'"total_steps"' in st._media.read_bytes("gp_state.json")
    assert not list(Path(st._flash.base_dir).iterdir())


def test_sd_storage_selection():
    file_cls = SimpleNamespace(statvfs=lambda name: (500000, 120000) if name == "SD" else (0, 0))
    st = gp_storage.GeoPetStorage(file_cls=file_cls)
    assert st.media_name == "SD" and st.media_free_bytes() == 120000
    assert st.rec_wav_path == "SD:gp_rec.wav"
    assert st.save_config({}) is False


def test_replay_across_different_visits_and_restart(app, tmp_path):
    def setup(a):
        a.http.download_visit_wav = lambda *args: (True, dict(bytes=300))
        a.audio.start_play_wav = lambda *args, **kw: (True, "playing")

    setup(app)
    for vid in ("a", "b", "a"):
        app.state = "AWAKE"
        assert app.receive_visit_and_play(vid, gift_snack="snack")["play_ok"]
    app2 = gp_app.GeoPetApp(
        app.cfg, True, flash_dir=str(tmp_path / "flash"), media_dir=str(tmp_path / "media")
    )
    setup(app2)
    assert app2.last_voice_visit_id == "a"
    assert app2.receive_visit_and_play("b", gift_snack="snack")["ok"]
    assert app2.pet["visits_received"] == app2.pet["snacks"]["snack"] == 2


def wav_bytes():
    buf = io.BytesIO()
    with wave.open(buf, "wb") as w:
        w.setparams((1, 2, 8000, 0, "NONE", ""))
        w.writeframes(bytes(4600))
    return buf.getvalue()


@pytest.mark.parametrize("problem", ["short_write", "offset", "size", "truncated", "oversize", "no_space"])
def test_broken_audio_fails_without_partial_file(app, problem):
    st = app.storage
    wav = wav_bytes()
    if problem == "truncated":
        wav = wav[:-100]

    class Link:
        def request_audio(self, req):
            start = req["offset"]
            size = 999999 if problem == "oversize" else len(wav)
            if start and problem == "size":
                size += 1
            data = base64.b64encode(wav[start : start + 2048])
            return dict(ok=True, data=data, size=size, offset=start + int(problem == "offset"))

    if problem == "short_write":
        st._media.open_write = lambda path: SimpleNamespace(
            write=lambda data: len(data) - 1, close=lambda: None
        )
    if problem == "no_space":
        st._media.free_bytes = lambda: 1
    result = gp_mqtt_audio.GeoPetMqttAudioClient(Link()).download_visit_wav(st, "v", "out.wav")
    assert not result[0] and st.wav_size("out.wav") == -1


def test_http_short_body_and_bad_range(app):
    data = wav_bytes()
    for start, payload in [(1, data), (0, data[:-12])]:
        header = (
            "HTTP/1.1 206 Partial Content\r\nContent-Range: bytes %s-%s/%s\r\nContent-Length: %s\r\n\r\n"
            % (start, len(data) - 1, len(data), len(data))
        )
        sock = io.BytesIO(header.encode() + payload)
        sock.write = lambda x: len(x)
        app.http._socket_factory = lambda *args: sock
        assert not app.http.download_visit_wav(app.storage, "abc", "out.wav")[0]
        assert app.storage.wav_size("out.wav") == -1


def test_audio_completion_distinguishes_stop_end_and_timeout(tick):
    class Audio:
        PLAY_END, PLAY_STOP, TTS_END, TTS_STOP = 0, 1, 2, 3

        def init(self, cb):
            self.cb = cb
            return True

        def play_local(self, *args):
            return True

        def play_stop(self):
            self.cb(self.PLAY_STOP)

        def tts_play(self, txt):
            if txt == "ok":
                self.cb(self.TTS_END)

        def tts_stop(self):
            self.cb(self.TTS_STOP)

    audio = gp_audio.GeoPetAudio(Audio)
    assert audio.speak_tts_blocking("ok")
    assert not audio.speak_tts_blocking("timeout", 120)
    for event in [0, 1, None]:
        assert audio.start_play_wav("a.wav")[0]
        if event is not None:
            audio._on_event(event)
        else:
            tick[0] += 9000
        assert audio.poll_playback_finished()
        assert audio.play_completed is (event == 0)


class Canvas:
    """Track the pixels touched by the ST7735 commands, including opaque text cells."""

    WHITE = 0xFFFF

    def __init__(self):
        self.pixels = [-1] * (160 * 128)
        self.writes = 0

    def fill_rectangle(self, x, y, w, h, color):
        assert 0 <= x < x + w <= 160 and 0 <= y < y + h <= 128
        for row in range(y, y + h):
            i = row * 160 + x
            self.pixels[i : i + w] = [color] * w
        self.writes += w * h

    def show_string(self, x, y, text, fg, bg, size):
        for idx, ch in enumerate(text):
            self.fill_rectangle(x + idx * (size // 2), y, size // 2, size, (ch, fg, bg))

    def draw_circle(self, x, y, r, color):
        for a, b in ((0, r), (0, -r), (r, 0), (-r, 0)):
            self.fill_rectangle(x + a, y + b, 1, 1, color)

    def flush(self):
        pass


@pytest.mark.parametrize(
    "state", [value for key, value in vars(gp_config).items() if key.startswith("STATE_")]
)
def test_partial_frame_matches_forced_render(app, tick, state):
    actual, reference = Canvas(), Canvas()
    partial = gp_lcd.GeoPetLCD(lcd_obj=actual)
    full = gp_lcd.GeoPetLCD(lcd_obj=reference)
    for n in range(8):
        tick[0] += 300
        actual.writes = 0
        env = app.sensors.get_env_snapshot()
        env["is_dark"] = state == "SLEEPING"
        env["temp_c"] = 24.0 if n < 5 else 25.0
        ctx = {"tab": 0, "rec_s": n / 2, "status_ascii": state}
        assert partial.render(state, app.pet, env, ctx)
        assert full.render(state, app.pet, env, ctx, force=True)
        assert actual.pixels == reference.pixels
        assert -1 not in actual.pixels
        if n not in (0, 5):
            assert actual.writes < 10000


def test_spi_window_endpoints_and_fallback():
    events = []
    pin = lambda role: SimpleNamespace(value=lambda n: events.append((role, n)))
    lcd = Canvas()
    lcd.RAMWR = 44
    lcd.set_address_window = lambda *p: events.append(("window", p))
    lcd.write_command = lambda cmd: events.append(("command", cmd))
    lcd.cs = pin("cs")
    lcd.dc = pin("dc")
    lcd.spi = SimpleNamespace(write=lambda buf: events.append(("data", bytes(buf))))
    driver = gp_lcd.GeoPetLCD(lcd_obj=lcd)
    driver._direct = True
    driver._fill(3, 4, 51, 21, 0xF800)
    assert events[:4] == [("window", (3, 4, 53, 24)), ("command", 44), ("dc", 1), ("cs", 0)]
    assert events[-1] == ("cs", 1)
    assert b"".join(data for k, data in events if k == "data") == bytes.fromhex("F800") * (51 * 21)

    def fail(data):
        raise OSError()

    lcd.spi.write = fail
    driver._fill(8, 9, 30, 1, 0x1234)
    assert events[-1] == ("cs", 1) and not driver._direct
    assert lcd.pixels[9 * 160 + 8 : 9 * 160 + 38] == [0x1234] * 30


def test_reproducible_screen_navigation(app):
    app.lcd = gp_lcd.GeoPetLCD(lcd_obj=Canvas())
    for tab in (1, 2, 3, 4, 0):
        app.handle_joystick_or_sw("JOY_RIGHT")
        assert app.ui_tab == tab
        for _ in range(7):
            app.handle_joystick_or_sw("JOY_DOWN")
        assert app.ui_sel == (6 if tab == gp_config.TAB_DEX else 3)
        assert app.render_lcd(True)


def test_config_merge_preserves_board_provisioning(tmp_path, monkeypatch):
    import json, os

    target = tmp_path / "gp_config.json"
    target.write_text('{"mqtt_tls":true,"mqtt_port":8883,"mqtt_audio":true,"device_id":"existing"}')
    monkeypatch.setitem(sys.modules, "pyb", SimpleNamespace(sync=lambda: None))
    monkeypatch.setattr(os, "sync", lambda: None, raising=False)

    def execute(ser, src):
        exec(src.replace("/flash", str(tmp_path)), {})

    monkeypatch.setattr(deploy_geo_pet, "exec_raw_paste", execute)
    deploy_geo_pet.merge_config(None, {"cloud_host": "example.org"})
    assert json.loads(target.read_text()) == dict(
        mqtt_tls=True, mqtt_port=8883, mqtt_audio=True, device_id="existing", cloud_host="example.org"
    )
    assert list(tmp_path.iterdir()) == [target]
    with pytest.raises(ValueError):
        deploy_geo_pet.merge_config(None, {"mqtt_password": "invalid"})


def test_retry_network_time_even_with_valid_year(app, monkeypatch, tick):
    attempts = []
    app.net.net_online = True
    app._needs_clock_sync = True

    def sync():
        attempts.append(tick[0])
        return len(attempts) > 1, None

    monkeypatch.setattr(gp_clock, "is_clock_valid", lambda: True)
    monkeypatch.setattr(gp_clock, "sync_rtc_via_http", sync)
    app._sync_clock()
    assert app._needs_clock_sync
    tick[0] += 8000
    app._sync_clock()
    assert len(attempts) == 1
    tick[0] += 60000
    app._sync_clock()
    assert not app._needs_clock_sync and len(attempts) == 2
    tick[0] += 90000
    app._sync_clock()
    assert len(attempts) == 2


@pytest.mark.parametrize("reported", [dict(satellites=0), dict(satellites=-1), dict(satellites=8, fix=0)])
def test_no_satellite_fix_cannot_award_a_city(app, reported):
    loc = app.loc
    loc.gnss_started = True
    loc._gnss = SimpleNamespace(get_location=lambda: dict(latitude=22.54, longitude=114.06, **reported))
    assert loc.poll_gnss_once() is None
    assert app._check_city_unlock(False) is None
    assert loc.get_position()["loc_source"] == "home_fallback" and not app.storage.load_last_location()


def test_no_upload_after_an_uncertain_record_stop(app, tick):
    # A simulated control interface only. Never initiate a real recording.
    stops = []
    status = [1]

    def stop():
        stops.append(1)
        if len(stops) == 1:
            return False
        status[0] = 0
        return True

    app.audio._audio = SimpleNamespace(record_stop=stop, record_state=lambda: status[0], RECORD_IDLE=0)
    app.audio.available = app.audio.recording = True
    app.audio.record_start_ms = tick[0]
    app.state = "RECORDING_VOICE"
    app.http.upload_voice_postcard = lambda *a: pytest.fail("attempted upload after uncertain stop")
    assert not app.finish_voice_postcard_and_send()[0]
    assert app.audio.recording
    tick[0] += 1000
    app.step_once()
    assert len(stops) == 2 and not app.audio.recording and not app._audio_busy()
    assert not app.pet["visits_sent"]
    tick[0] += 9000
    app.step_once()
    assert len(stops) == 2


def test_stop_already_idle_and_low_space(app, tick):
    app.audio._audio = SimpleNamespace(record_stop=lambda: False, record_state=lambda: 0, RECORD_IDLE=0)
    app.audio.available = app.audio.recording = True
    app.state = "RECORDING_VOICE"
    assert not app.finish_voice_postcard_and_send()[0]
    assert not app._audio_busy() and app.state == "AWAKE"
    app.storage.media_free_bytes = lambda: 512
    app.storage.remove_media = lambda p: pytest.fail("removed an existing file with insufficient space")
    app.audio.start_record = lambda p: pytest.fail("record not allowed")
    assert app.begin_voice_postcard() == (False, "media_full")


@pytest.mark.parametrize("mistake", ["fmt_size", "no_data", "partial_riff", "invalid_length", "truncated"])
def test_bad_pcm_header_cannot_reach_playback(mistake):
    import struct
    w = bytearray(wav_bytes())
    if mistake == "fmt_size":
        struct.pack_into("<I", w, 16, 0)
    elif mistake == "no_data":
        w[36:40] = b"JUNK"
    elif mistake == "partial_riff":
        struct.pack_into("<I", w, 4, 36)
        w[36:40] = b"NONE"
    elif mistake == "invalid_length":
        struct.pack_into("<I", w, 40, 1)
    else:
        w = w[:-32]
    assert not gp_storage.inspect_wav_header(bytes(w[:64]), len(w))["valid"]


def test_standard_extended_pcm_header():
    import struct
    orig = wav_bytes()
    extra = b"JUNK" + struct.pack("<I", 3) + b"tag\0"
    wav = orig[:4] + struct.pack("<I", len(orig) + len(extra) - 8) + orig[8:36] + extra + orig[36:]
    info = gp_storage.inspect_wav_header(wav[:64], len(wav))
    assert info["valid"] and info["duration_s"] == round((len(orig) - 44) / 16000, 2)


@pytest.mark.parametrize("broken", [b'{"other":1}', b'{"mood":"75"}', b'{"energy":null}', b'{"unlocked_cities":[{}]}'])
def test_structurally_invalid_state_uses_previous_generation(app, broken):
    st = app.storage
    app.pet["total_steps"] = 123
    assert st.save_pet_state(app.pet)
    app.pet["total_steps"] = 124
    assert st.save_pet_state(app.pet)
    st._media.write_bytes("gp_state.json", broken)
    assert st.load_pet_state()["total_steps"] == 123


def test_ble_card_rejects_incomplete_or_ambiguous_peers():
    for card in ("PASS||cat|SH|3|gift", "PASS|id|cat|X|3|gift", "PASS|id|cat|SH|0|gift",
                 "PASS|id|cat|SH|bad|gift", "PASS|id|cat|SH|3|gift|more", "PASS|id|c\0at|SH|3|gift"):
        assert gp_ble_pass.parse_gatt_card(card) is None


def test_repeated_gatt_and_advertisement_count_once(app):
    peer = gp_ble_pass.parse_gatt_card("PASS|other|TEST|SH|3|snack")
    adv = gp_ble_pass.build_streetpass_adv_hex("other", "TEST", 3, "AWAKE", "SH")
    assert app.ble._enqueue_encounter(peer)
    assert app.ble.inject_adv_frame(adv) is None
    app.ble.drain_encounters()
    assert app.pet["streetpass_count"] == 1


def test_clock_half_wrap_does_not_lock_first_new_step_or_joystick(tick, monkeypatch, app):
    monkeypatch.setattr(gp_clock, "ticks_diff", lambda a, b: (a - b + 16384) % 32768 - 16384)
    p = app.sensors.pedometer
    assert p.feed(0, 0, 1.42, 1000)["steps_added"] == 1
    p.feed(0, 0, 1, 1100)
    assert p.feed(0, 0, 1.42, 21000)["steps_added"] == 1
    s = app.sensors
    s.mock_mode = False
    s._adc_joy = SimpleNamespace(read_u16=lambda: 9000)
    s._last_joy_ms = 1000
    s._joy_armed = True
    tick[0] = 21000
    assert s.poll_controls() is None
    assert s.poll_controls() == "JOY_UP"


def test_daily_steps_follow_synced_local_midnight(app, monkeypatch):
    now = [1797695999]  # 2026-12-19 23:59:59 in Shanghai
    monkeypatch.setattr(gp_clock, "unix_now", lambda: now[0])
    app.pet.update(total_steps=123, daily_steps=32)
    app._check_step_day()
    assert app.pet["daily_steps"] == 32
    now[0] += 1
    app._needs_clock_sync = True
    app._check_step_day()
    assert app.pet["daily_steps"] == 32
    app._needs_clock_sync = False
    app._evaluate_physical_state({"steps_added": 1}, False)
    assert app.pet["total_steps"] == 124 and app.pet["daily_steps"] == 1
    assert app.storage.save_pet_state(app.pet)
    assert app.storage.load_pet_state()["step_day"] == app.pet["step_day"]
    now[0] -= 60
    app._check_step_day()
    assert app.pet["daily_steps"] == 1


@pytest.mark.parametrize("key,v", [("temp_c", "nan"), ("humi_pct", "inf"), ("light_v", -1)])
def test_bad_environment_cannot_poison_later_samples(app, key, v):
    assert not app.handle_command({"action": "simulate_env", key: v})["ok"]
    assert not app.sensors.env_override
    app.step_once()
    assert app.state == "AWAKE"


def test_boot_switch_decision_is_not_resampled(monkeypatch, capsys):
    """Releasing SW between boot.py and main.py must leave safe mode active."""
    import builtins
    saved = builtins.__import__

    def guarded_import(name, *args, **kwargs):
        if name in ("boot", "gp_app"):
            pytest.fail("safe-mode decision was discarded")
        return saved(name, *args, **kwargs)

    main_src = (ROOT / "micropython/geo_pet/main.py").read_text()
    with monkeypatch.context() as ctx:
        ctx.setattr(builtins, "__import__", guarded_import)
        exec(compile(main_src, "main.py", "exec"), {"SAFE_MODE": True})
    assert "SAFE_MODE active" in capsys.readouterr().out


def test_real_gatt_hex_and_other_paths_share_full_two_minutes(app, tick):
    # The April EC200U build reports hexadecimal strings even in DATAFMT_STRING.
    card = gp_ble_pass.encode_gatt_card("test_b", "乙猫", "BJ", 3, "冰糖葫芦鱼饼")
    app.ble._ble = SimpleNamespace(EVT_CONNECTED=0, EVT_DISCONNECTED=1, EVT_DESCDATA=3, EVT_VAL_DATA=4)
    event = {"event": 4, "uuid": 0xFFF2, "value": gp_ble_pass.str_to_hex(card)}
    start = tick[0]
    app.ble._on_server_evt(event)
    app.ble._on_server_evt(event)
    assert len(app.ble.drain_encounters()) == 1
    first_xp = app.pet["xp"]
    adv = gp_ble_pass.build_streetpass_adv_hex("test_b", "T20B", 3, "STREETPASS", "BJ")
    for elapsed in (20000, 76000, 119999):
        tick[0] = start + elapsed
        app.ble._on_server_evt(event)
        assert not app.ble.drain_encounters()
        assert not app.handle_command({"action": "streetpass_hit", "adv_hex": adv})["ok"]
        assert not app.handle_command({"action": "streetpass_hit", "peer_id": "test_b"})["ok"]
    assert app.pet["streetpass_count"] == 1 and app.pet["xp"] == first_xp
    assert app.pet["snacks"]["冰糖葫芦鱼饼"] == 1
    tick[0] = start + 120000
    app.ble._on_server_evt(event)
    assert len(app.ble.drain_encounters()) == 1
    assert app.pet["streetpass_count"] == 2 and app.pet["xp"] == first_xp + 25


def test_board_reports_placeholder_address_even_on_working_lte(app):
    app.net._net_cls = lambda: SimpleNamespace(is_connected=lambda: True, get_ip=lambda: "0.0.0.0")
    assert app.net.query_cellular()
    assert app.net.ip_addr == ""


@pytest.mark.parametrize("device_id", ["ble_12ab", "city_trip_device_number_32", "pet|east"])
def test_adv_tag_uses_the_same_identifier_as_the_serialized_card(app, device_id):
    adv = gp_ble_pass.build_streetpass_adv_hex(device_id, "TEST", 1, "AWAKE", "SH")
    card = gp_ble_pass.encode_gatt_card(device_id, "猫", "SH", 1, "礼物")
    parsed = gp_ble_pass.parse_gatt_card(card)
    assert app.ble.inject_adv_frame(adv)
    assert not app.ble._enqueue_encounter(parsed)
    own = gp_ble_pass.StreetPassBLE({"device_id": device_id})
    assert not own._enqueue_encounter(parsed)
    assert not own.inject_adv_frame(adv)


def test_cold_boot_retries_unavailable_ufs_before_loading_saves(monkeypatch):
    import time
    calls = []
    files = SimpleNamespace(statvfs=lambda name: (_ for _ in ()).throw(OSError(5)))
    with pytest.raises(gp_storage.MediaUnavailable):
        gp_storage.GeoPetStorage(file_cls=files)

    def make():
        calls.append("open")
        if calls.count("open") == 1:
            raise gp_storage.MediaUnavailable("UFS")
        return SimpleNamespace(run_forever=lambda: calls.append("run"))

    monkeypatch.setattr(gp_app, "GeoPetApp", make)
    monkeypatch.setattr(time, "sleep_ms", calls.append, raising=False)
    src = (ROOT / "micropython/geo_pet/main.py").read_text()
    exec(compile(src, "main.py", "exec"), {"SAFE_MODE": False})
    assert calls == [1500, "open", 3000, "open", "run"]


def test_unconfirmed_missing_save_does_not_replace_recovered_progress(app):
    st = app.storage
    old = dict(app.pet, xp=480, total_steps=990)
    # Storage was unreachable on first read, then becomes available before the first save.
    st._media.write_bytes("gp_state.json", b'{"xp":480,"total_steps":990}')
    assert not st.save_pet_state(app.pet)
    restored = st.load_pet_state()
    assert restored["total_steps"] == old["total_steps"] and restored["xp"] == old["xp"]
    assert st.save_pet_state(dict(restored, total_steps=991))
    assert st.load_pet_state()["total_steps"] == 991


def test_known_save_cannot_be_replaced_when_both_read_and_size_fail(app, monkeypatch):
    st = app.storage
    assert st.save_pet_state(dict(app.pet, total_steps=990))
    assert st.load_pet_state()["total_steps"] == 990
    with monkeypatch.context() as m:
        m.setattr(st._media, "read_bytes", lambda *args: None)
        m.setattr(st._media, "file_size", lambda *args: -1)
        m.setattr(st._media, "write_bytes", lambda *args: pytest.fail("overwrite during outage"))
        assert not st.save_pet_state(dict(app.pet, total_steps=1))
    assert st.load_pet_state()["total_steps"] == 990


def test_transient_ufs_read_retry_and_no_silent_fallback(app):
    st = app.storage
    st.prefix = "UFS:"
    raw = b'{"xp":480,"total_steps":990}'
    st._media.file_size = lambda name: len(raw)
    reads = iter([None, raw, None, None])
    st._media.read_bytes = lambda *args: next(reads)
    assert st.load_pet_state()["total_steps"] == 990
    with pytest.raises(gp_storage.MediaUnavailable):
        st.load_pet_state()


def test_fresh_boards_have_distinct_local_only_identities(tmp_path, monkeypatch):
    import binascii
    import hashlib
    monkeypatch.setitem(sys.modules, "uhashlib", hashlib)
    monkeypatch.setitem(sys.modules, "ubinascii", binascii)
    machine = SimpleNamespace()
    monkeypatch.setitem(sys.modules, "machine", machine)
    monkeypatch.setattr(gp_comms, "_on_device", lambda: True)
    monkeypatch.setattr(gp_sensors.GeoPetSensors, "_init_hardware", lambda self: None)
    monkeypatch.setattr(gp_storage.GeoPetStorage, "load_credentials", lambda st: pytest.fail("no identity"))
    ids = []
    for suffix in [b"first", b"second", b"first"]:
        machine.unique_id = lambda: suffix
        a = gp_app.GeoPetApp({"enable_lcd":False}, flash_dir=str(tmp_path/"f"), media_dir=str(tmp_path/"m"))
        assert a.local_only and not a.net._brokers() and not a.net.connect(force=True)
        assert a.begin_voice_postcard() == (False, "device_unconfigured")
        assert a.receive_visit_and_play("id")["error"] == "device_unconfigured"
        assert not a.audio.recording and a.status_ascii == "SETUP CLOUD"
        assert a.cfg["device_id"].startswith("local_") and len(a.cfg["device_id"]) <= 18
        ids.append((a.cfg["device_id"], a.cfg["pet_ascii_name"]))
    assert ids[0] == ids[2] and ids[0][0] != ids[1][0] and ids[0][1] != ids[1][1]
    assert not list((tmp_path/"f").iterdir()) and not list((tmp_path/"m").iterdir())


def test_unavailable_location_media_before_registering_peripherals(tmp_path, monkeypatch):
    # A failed load must not leave an audio callback bound to the abandoned app.
    def failed_load(st):
        raise gp_storage.MediaUnavailable("media lost during startup")

    def side_effect(*args, **kwargs):
        pytest.fail("registered peripherals before all media reads succeeded")

    monkeypatch.setattr(gp_storage.GeoPetStorage, "load_last_location", failed_load)
    monkeypatch.setattr(gp_audio, "GeoPetAudio", side_effect)
    monkeypatch.setattr(gp_lcd, "GeoPetLCD", side_effect)
    with pytest.raises(gp_storage.MediaUnavailable):
        gp_app.GeoPetApp(mock_hw=True, flash_dir=str(tmp_path), media_dir=str(tmp_path))


@pytest.mark.parametrize("stats", [(0, 0), (2048, 4096), (-1, 2000), (0, 500), (2048, -1)])
def test_absent_or_invalid_storage_counters_are_not_a_blank_card(stats):
    fs = SimpleNamespace(statvfs=lambda name: stats)
    with pytest.raises(gp_storage.MediaUnavailable):
        gp_storage.GeoPetStorage(file_cls=fs)


def test_first_save_retries_after_unconfirmed_readback(app, monkeypatch):
    st = app.storage
    original = st._media.read_bytes
    with monkeypatch.context() as m:
        m.setattr(st._media, "read_bytes", lambda *args: None)
        assert not st.save_thresholds({"hot_temp_c": 30})
    assert original("gp_thresholds.json")
    assert st.save_thresholds({"hot_temp_c": 30})
    assert st.save_thresholds({"hot_temp_c": 31})
    assert st.load_thresholds() == {"hot_temp_c": 31}
    assert b"30" in original("gp_thresholds.json.bak")


def test_saved_game_retry_after_failed_write_removed_primary(app, monkeypatch):
    st = app.storage
    assert st.save_pet_state(dict(app.pet, xp=234))
    original = st._media.write_bytes

    def cut_after_delete(path, data):
        if path.endswith(".bak"):
            return original(path, data)
        st._media.remove(path)
        raise OSError("lost write")

    with monkeypatch.context() as m:
        m.setattr(st._media, "write_bytes", cut_after_delete)
        assert not st.save_pet_state(dict(app.pet, xp=235))
    assert st._media.file_size("gp_state.json") < 0
    assert st.save_pet_state(dict(app.pet, xp=236))
    assert st.load_pet_state()["xp"] == 236
    st._media.remove("gp_state.json")
    assert st.load_pet_state()["xp"] == 234


def test_no_audio_or_save_when_media_offline(app, monkeypatch):
    def unexpected(*a, **kw):
        pytest.fail("mutated storage or started audio while offline")

    app.audio.available = True
    st = app.storage
    st.prefix = "UFS:"
    monkeypatch.setattr(st, "media_free_bytes", lambda: -1)
    monkeypatch.setattr(st, "remove_media", unexpected)
    monkeypatch.setattr(st._media, "write_bytes", unexpected)
    monkeypatch.setattr(app.audio, "start_record", unexpected)
    assert app.begin_voice_postcard() == (False, "media_unavailable")
    assert app.receive_visit_and_play("sample")["error"] == "media_unavailable"
    assert not st.save_pet_state(dict(app.pet, xp=181))
    with pytest.raises(gp_storage.MediaUnavailable):
        st.prepare_download("UFS:test.wav", 46080)


@pytest.mark.parametrize("kind", ["playing_wav", "playing_tts", "recording"])
def test_audio_driver_rejects_competing_wav_without_stopping(app, kind):
    def unexpected(*args):
        pytest.fail("other audio operation was interrupted")

    au = app.audio
    au._audio = SimpleNamespace(play_local=unexpected, play_stop=unexpected, tts_stop=unexpected)
    au.available = True
    setattr(au, kind, True)
    assert not au.start_play_wav("next.wav")[0]
    assert getattr(au, kind)


def test_network_reinitializes_failed_driver(app):
    calls = []

    class Network:
        initialized = False

        def init(self):
            calls.append("init")
            if len(calls) == 1:
                raise OSError("not ready")
            self.initialized = True

        def is_connected(self):
            if not self.initialized:
                raise OSError("Network not initialized")
            return True

    app.net._net_cls = Network
    assert not app.net.query_cellular()
    assert app.net.query_cellular()
    assert calls == ["init", "init"]


def test_optional_ip_and_signal_cannot_disconnect_attached_modem(app):
    def unavailable():
        raise OSError("not supported")

    link = app.net
    link._net_cls = lambda: SimpleNamespace(is_connected=lambda: True, get_ip=unavailable, get_signal=unavailable)
    link.mqtt_online = True
    link.rsrp, link.sinr, link.csq = -75, 10, 30
    assert link.query_cellular() and link.mqtt_online
    assert not link.ip_addr and (link.rsrp, link.sinr, link.csq) == (None, None, None)


def test_retry_delay_starts_after_slow_mqtt_failure(app, tick):
    attempts = []

    def slow_failure(*args):
        attempts.append(tick[0])
        tick[0] += 53000
        raise OSError("offline")

    link = app.net
    link.cfg["mqtt_broker"] = "broker.example"
    link._mqtt_factory = slow_failure
    assert not link.connect()
    assert not link.connect()
    assert len(attempts) == 1
    tick[0] += 8000
    assert not link.connect()
    assert len(attempts) == 2
    tick[0] += 8000
    assert not link.connect()
    assert len(attempts) == 2
    tick[0] += 8000
    assert not link.connect()
    assert len(attempts) == 3
    assert not link.connect(force=True)
    assert len(attempts) == 4


def test_reappearing_primary_beats_older_generation(app, monkeypatch):
    st = app.storage
    assert st.save_pet_state(dict(app.pet, total_steps=988))
    assert st.save_pet_state(dict(app.pet, total_steps=990))
    read = st._media.read_bytes
    with monkeypatch.context() as m:
        m.setattr(st._media, "read_bytes", lambda path, *a: None if path.endswith(".json") else read(path, *a))
        older = st.load_pet_state()
        assert older["total_steps"] == 988
    assert not st.save_pet_state(dict(older, total_steps=989))
    assert st.load_pet_state()["total_steps"] == 990


def test_unreadable_first_open_recovers_even_when_size_lookup_also_failed(app):
    st = app.storage
    st.prefix = "UFS:"
    reads = iter([None, b'{"xp":20,"total_steps":987}'])
    st._media.file_size = lambda path: -1
    st._media.read_bytes = lambda *a: next(reads)
    assert st.load_pet_state()["total_steps"] == 987


def test_failed_audio_request_retains_previous_slot(app):
    st = app.storage
    st._media.write_bytes("gp_p1.wav", b"previous")
    app.net.request_audio = lambda r: {"ok": False, "error": "no_visit"}
    app.http = gp_mqtt_audio.GeoPetMqttAudioClient(app.net)
    assert not app.receive_visit_and_play("no_visit")["ok"]
    assert st._media.read_bytes("gp_p1.wav") == b"previous"


def test_local_only_screen_and_controls_match_actual_audio_capabilities(app, monkeypatch):
    app.local_only = True
    canvas = Canvas()
    screen = []
    original = canvas.show_string

    def text(x, y, msg, *args):
        screen.append(msg.strip())
        original(x, y, msg, *args)

    canvas.show_string = text
    app.lcd = gp_lcd.GeoPetLCD(lcd_obj=canvas)
    monkeypatch.setattr(app.audio, "start_record", lambda path: pytest.fail("local-only MIC"))
    app.handle_joystick_or_sw("JOY_RIGHT")
    assert "Cloud disabled" in screen and "Sync Cloud" not in screen
    app.handle_joystick_or_sw("JOY_RIGHT")
    assert "LOCAL MODE" in screen and "Voice mail disabled" in screen and "Rec Voice Card" not in screen
    for command in ("JOY_CENTER", "JOY_DOWN", "JOY_DOWN", "SW_SHORT", "SW_LONG_START", "SW_LONG_END"):
        app.handle_joystick_or_sw(command)
    assert not app.audio.recording and app.status_ascii == "SETUP CLOUD"
    screen.clear()
    app.local_only = False
    assert app.render_lcd(force=True)
    assert ">Rec Voice Card" in screen and "LOCAL MODE" not in screen


@pytest.mark.parametrize("char", ["猫", "🐾", "a"])
def test_card_size_is_in_bytes_and_matches_advertisement(app, char):
    device = char * 24
    name = char * 16
    gift = char * 16
    card = gp_ble_pass.encode_gatt_card(device, name, "BJ", 99, gift)
    raw = card.encode("utf-8")
    assert len(raw) <= 160
    peer = gp_ble_pass.parse_gatt_card(raw + bytes(160 - len(raw)))
    assert peer["peer_id"] == device[:18]
    assert peer["peer_name"] in name and peer["exchanged_gift"] in gift
    assert app.ble._enqueue_encounter(peer)
    adv = gp_ble_pass.build_streetpass_adv_hex(device, "猫*B-!2", 99, "AWAKE", "BJ")
    assert b"UKPET_B2" in bytes.fromhex(adv)
    assert not app.ble.inject_adv_frame(adv)
    assert not gp_ble_pass.parse_gatt_card(card + "x" * 160)


def test_gatt_keeps_fields_readable_by_the_web_client():
    raw = gp_ble_pass.encode_gatt_card("a|b", " |\r\x00", "SH", 2, "a\nb")
    assert raw == "PASS|a_b|PET|SH|2|ab"
    assert not gp_ble_pass.parse_gatt_card("PASS|other|a\nb|SH|3|gift")


@pytest.mark.parametrize("cut", [0, 7, None])
def test_first_incomplete_save_can_retry_in_the_same_session(app, monkeypatch, cut):
    st = app.storage
    write = st._media.write_bytes

    def incomplete(name, data):
        write(name, data[:cut])
        raise OSError("close_error" if cut is None else "short_media_write")

    with monkeypatch.context() as m:
        m.setattr(st._media, "write_bytes", incomplete)
        assert not st.save_pet_state(dict(app.pet, xp=67))
    assert st.save_pet_state(dict(app.pet, xp=68))
    assert st.load_pet_state()["xp"] == 68


def test_first_incomplete_save_does_not_replace_an_unexpected_file(app, monkeypatch):
    st = app.storage
    write = st._media.write_bytes

    def incomplete(name, data):
        write(name, data[:7])
        raise OSError("short_media_write")

    with monkeypatch.context() as m:
        m.setattr(st._media, "write_bytes", incomplete)
        assert not st.save_pet_state(dict(app.pet, xp=67))
    for other in (b'{"xp":777}', b'{"old":', b"unrecognized"):
        write("gp_state.json", other)
        assert not st.save_pet_state(dict(app.pet, xp=68))
        assert st._media.read_bytes("gp_state.json") == other


@pytest.mark.parametrize("name", ["state", "loc"])
def test_failed_readback_invalidates_dirty_check_even_on_revert(app, monkeypatch, name):
    st = app.storage
    if name == "state":
        save = st.save_pet_state
        old = dict(app.pet, xp=287)
        new = dict(app.pet, xp=288)
    else:
        save = st.save_last_location
        old = {"lat": 30, "lon": 120, "ts": 100}
        new = {"lat": 31, "lon": 121, "ts": 140}
    path = "gp_" + name + ".json"
    read = st._media.read_bytes
    assert save(old)
    prior = read(path)
    with monkeypatch.context() as m:
        # The old primary and .bak can both be read. Only the new primary
        # fails verification, although the data did reach the medium.
        def miss_new_file(p, *args):
            result = read(p, *args)
            return None if p == path and result != prior else result

        m.setattr(st._media, "read_bytes", miss_new_file)
        assert not save(new)
    assert read(path) != prior
    assert save(old)
    assert read(path) == prior


@pytest.mark.parametrize("failure", [OSError, KeyboardInterrupt])
@pytest.mark.parametrize("close_error", [False, True])
def test_modem_append_closes_handle_if_seek_fails(failure, close_error):
    events = []

    def seek(offset, origin):
        events.append((offset, origin))
        raise failure("seek failed")

    def close():
        events.append("closed")
        if close_error:
            raise OSError("close failed")

    def opened(path, mode):
        events.append((path, mode))
        return SimpleNamespace(seek=seek, close=close)

    modem = SimpleNamespace(statvfs=lambda name: (0, 0), open=opened, SEEK_END=2)
    backend = gp_storage._QuectelMediaBackend(modem)
    with pytest.raises(failure, match="seek failed"):
        backend.open_append("UFS:test.wav")
    assert events == [("UFS:test.wav", "a"), (0, modem.SEEK_END), "closed"]


class SnapshotRadio:
    """Like the April BLE service, publish character values only at registration."""

    DATAFMT_STRING, PROP_READ, PROP_WRITE, PROP_NOTIFY = 0, 1, 2, 4
    PERM_READ, PERM_WRITE = 1, 2
    EVT_CONNECTED, EVT_DISCONNECTED, EVT_DESCDATA, EVT_VAL_DATA = 0, 1, 3, 4

    def __init__(self):
        self.starts = 0
        self.stops = 0
        self.fail_init = self.fail_adv = self.fail_card = False
        self.live = self.staged = self.adv = None

    def init(self, cb):
        self.starts += 1
        self.callback = cb
        return not self.fail_init

    def deinit(self):
        self.live = None

    def stop(self):
        self.stops += 1

    def start(self, name):
        self.staged = None

    def set_character_value(self, service, index, perm, uuid, length, hex_value):
        if uuid == 0xFFF1:
            if self.fail_card:
                return False
            self.staged = bytes.fromhex(hex_value).ljust(length, b"\x00")

    def set_adv_data(self, value):
        if self.fail_adv:
            return False
        self.adv = gp_ble_pass.parse_streetpass_adv_hex(value)

    def advertise(self):
        if self.live is None:
            self.live = self.staged

    def get_addr(self):
        return ""

    def add_service(self, *args):
        pass

    add_character = add_descriptor = set_dataformat = add_service


@pytest.fixture
def radio(app):
    board = SnapshotRadio()
    app.ble._ble_cls = lambda: board
    app.pet["xp"] = 0
    app._sync_level_fields()
    assert app.ble.start(app.pet, app.state, app.pet["level"], app._stage_idx())
    return board


def test_frozen_gatt_restarts_only_when_card_changes(app, radio):
    peer = gp_ble_pass.parse_gatt_card("PASS|test|猫|SH|1|零食")
    assert app.ble._enqueue_encounter(peer)
    assert app.ble.refresh_advertisement(app.pet, "SLEEPING", 1, 0)
    assert radio.adv["peer_mood"] == "SLEEPING" and radio.starts == 1
    for city, level in [("HZ", 1), ("HZ", 2), ("SH", 2)]:
        app.pet["current_city"] = city
        assert app.ble.refresh_advertisement(app.pet, "AWAKE", level, 1)
        card = gp_ble_pass.parse_gatt_card(radio.live)
        assert card["peer_city"] == radio.adv["peer_city"] == city
        assert card["peer_level"] == radio.adv["peer_level"] == level
        assert card["exchanged_gift"] == gp_geo.get_city_by_code(city)["snack"]
        assert not app.ble._enqueue_encounter(peer)
    assert len(app.ble._pending_encounters) == 1
    assert radio.starts == 4 and radio.stops == 3


def test_card_refresh_waits_for_disconnect_and_publishes_latest_state(app, radio):
    first = radio.live
    radio.callback({"event": radio.EVT_CONNECTED})
    for city in ("HZ", "CD"):
        app.pet["current_city"] = city
        app.publish_state()
    assert radio.live == first and radio.adv["peer_city"] == "SH"
    app.step_once()
    assert not radio.stops
    radio.callback({"event": radio.EVT_DISCONNECTED})
    assert not radio.stops  # No stop/start from the BLE event callback.
    app.step_once()
    assert radio.stops == 1 and radio.starts == 2
    assert gp_ble_pass.parse_gatt_card(radio.live)["peer_city"] == radio.adv["peer_city"] == "CD"


@pytest.mark.parametrize("failure", ["fail_init", "fail_adv", "fail_card"])
def test_restart_failure_waits_then_retries_without_losing_current_city(app, radio, tick, failure):
    setattr(radio, failure, True)
    app.pet["current_city"] = "HZ"
    app.publish_state()
    assert not app.ble.server_ready
    setattr(radio, failure, False)
    app.pet["current_city"] = "SZ"
    tick[0] += 4999
    app.step_once()
    assert radio.starts == 2 and not app.ble.server_ready
    tick[0] += 1
    app.step_once()
    assert radio.starts == 3 and app.ble.server_ready
    assert gp_ble_pass.parse_gatt_card(radio.live)["peer_city"] == radio.adv["peer_city"] == "SZ"
    app.ble.stop()
    tick[0] += 6000
    app.step_once()
    assert not app.ble.server_ready and radio.starts == 3


def test_pending_card_cancelled_if_city_reverts_during_connection(app, radio):
    radio.callback({"event": radio.EVT_CONNECTED})
    for city in ("HZ", "SH"):
        app.pet["current_city"] = city
        app.publish_state()
    radio.callback({"event": radio.EVT_DISCONNECTED})
    app.step_once()
    assert not radio.stops and radio.starts == 1
