# test_geo_pet.py - 现世拓麻歌子全栈自动化测试（MicroPython AST / 传感器物理驱动 / 10 城图鉴 / BLE 31B 擦肩 / HTTP 206 / 安全基线 / MQTT 回环）

import ast
import glob
import http.client
import inspect
import io
import json
import math
import os
import re
import socket
import struct
import sys
import threading
import time
import wave

import pytest

ROOT_DIR = os.path.abspath(os.path.join(os.path.dirname(__file__), ".."))
MP_DIR = os.path.join(ROOT_DIR, "micropython", "geo_pet")
SERVER_DIR = os.path.join(ROOT_DIR, "server")
for _p in (MP_DIR, SERVER_DIR):
    if _p not in sys.path:
        sys.path.insert(0, _p)

import geo_pet_engine
import geo_pet_server
import gp_app
import gp_ble_pass
import gp_comms
import gp_clock
import gp_mqtt_audio
import gp_config
import gp_geo
import gp_sensors
import gp_storage
import mqtt_lite


def _make_wav_bytes(sr=8000, channels=1, duration_s=1.2):
    n = int(sr * duration_s)
    buf = io.BytesIO()
    with wave.open(buf, "wb") as wf:
        wf.setnchannels(channels)
        wf.setsampwidth(2)
        wf.setframerate(sr)
        frames = []
        for i in range(n):
            v = int(12000 * math.sin(2 * math.pi * 520.0 * i / sr))
            for _ in range(channels):
                frames.append(v)
        wf.writeframes(struct.pack("<" + str(len(frames)) + "h", *frames))
    return buf.getvalue()


def _http_req(port, method, path, body=None, headers=None):
    conn = http.client.HTTPConnection("127.0.0.1", port, timeout=5)
    try:
        conn.request(method, path, body=body, headers=headers or {})
        resp = conn.getresponse()
        data = resp.read()
        return resp.status, {k.lower(): v for k, v in resp.getheaders()}, data
    finally:
        conn.close()


def test_micropython_zero_fstrings_and_no_d8():
    files = sorted(glob.glob(os.path.join(MP_DIR, "*.py")))
    assert len(files) == 13
    for fp in files:
        src = open(fp, encoding="utf-8").read()
        tree = ast.parse(src, filename=fp)
        for node in ast.walk(tree):
            assert not isinstance(node, ast.JoinedStr), f"f-string found in {fp}:{node.lineno}"
        assert not re.search(r'Pin\(\s*[\'"]D8[\'"]', src), f"Pin('D8') forbidden in {fp}"


def test_geo_atlas_and_gcj02():
    assert len(gp_geo.CITY_ATLAS) == 10
    glat, glon = gp_geo.wgs84_to_gcj02(31.230416, 121.473701)
    assert 31.22 < glat < 31.24 and 121.47 < glon < 121.49

    c_sh, d_sh = gp_geo.match_city(31.204620, 121.587610)
    assert c_sh["code"] == "SH" and d_sh < 20.0

    c_cd, d_cd = gp_geo.match_city(30.572816, 104.066801)
    assert c_cd["code"] == "CD" and c_cd["dex_pet"] == "滚滚竹林猫"

    c_none, _ = gp_geo.match_city(0.0, 0.0)
    assert c_none is None


def test_ble_streetpass_31b_adv_and_gatt_roundtrip():
    adv = gp_ble_pass.build_streetpass_adv_hex("geo_pet_01", "MochiCatLongName", 7, "HOT_SWEAT", "CD", 2)
    raw_len = len(adv) // 2
    assert raw_len <= 31, f"BLE adv must be <= 31B, got {raw_len}B"
    assert "FF554B01" in adv

    peer = gp_ble_pass.parse_streetpass_adv_hex(adv, addr="a5:0a:11:37:c8:cc", rssi=-52)
    assert peer is not None
    assert peer["peer_city"] == "CD"
    assert peer["peer_level"] == 7
    assert peer["peer_mood"] == "HOT_SWEAT"
    assert peer["exchanged_gift"] == "竹笋钵钵鱼"
    assert peer["rssi"] == -52

    card = gp_ble_pass.encode_gatt_card("geo_pet_02", "柚子猫", "HZ", 4, "龙井茶酥")
    parsed = gp_ble_pass.parse_gatt_card(gp_ble_pass.str_to_hex(card), addr="c4:8e:21:9a:05:11")
    assert parsed["peer_id"] == "geo_pet_02"
    assert parsed["peer_name"] == "柚子猫"
    assert parsed["peer_city"] == "HZ"
    assert parsed["exchanged_gift"] == "龙井茶酥"


def test_pedometer_walk_shake_and_dizzy():
    ped = gp_sensors.PedometerTracker(step_delta_g=0.22, shake_delta_g=0.72, dizzy_delta_g=1.85)
    # 模拟 3 步步行（间隔 > 290ms）
    t = 1000
    steps = 0
    for _ in range(3):
        ped.feed(0.0, 0.0, 1.0, now_ms=t)
        ev = ped.feed(0.15, 0.12, 1.38, now_ms=t + 340)
        steps += ev["steps_added"]
        t += 420
    assert steps >= 2

    # 模拟剧烈跌落头晕
    ev_drop = ped.feed(2.1, 1.8, 1.4, now_ms=t + 500)
    assert ev_drop["dizzy"] is True


def test_geo_pet_app_full_physical_fsm(tmp_path):
    app = gp_app.GeoPetApp(
        cfg_override={"mqtt_broker": "", "mqtt_backup_broker": "", "enable_lcd": False},
        mock_hw=True,
        flash_dir=str(tmp_path),
        media_dir=str(tmp_path),
    )
    boot_info = app.boot()
    assert boot_info["device_id"] == "geo_pet_01"
    assert app.state == gp_config.STATE_AWAKE

    # 1. AHT20 高温出汗 + TTS 吐槽
    app.handle_command({"action": "simulate_env", "temp_c": 32.2, "humi_pct": 60.0, "light_v": 1.0})
    assert app.state == gp_config.STATE_HOT_SWEAT
    assert "32.2" in app.pet["last_speech"]

    # 2. AHT20 低温裹围巾
    app.handle_command({"action": "simulate_env", "temp_c": 12.5, "humi_pct": 45.0, "light_v": 1.0})
    assert app.state == gp_config.STATE_COLD_SHIVER

    # 3. AHT20 潮湿撑小伞
    app.handle_command({"action": "simulate_env", "temp_c": 23.0, "humi_pct": 85.0, "light_v": 1.0})
    assert app.state == gp_config.STATE_HUMID_UMBRELLA

    # 4. GL5528 关灯盖被睡觉 & 开灯唤醒
    app.handle_command({"action": "simulate_env", "temp_c": 23.0, "humi_pct": 50.0, "light_v": 2.75})
    assert app.state == gp_config.STATE_SLEEPING
    app.handle_command({"action": "clear_env_override"})
    assert app.state == gp_config.STATE_AWAKE

    # 5. LIS2DH12 走路遛弯 + GNSS 城市限定图鉴解锁
    app.handle_command({"action": "walk_steps", "steps": 30})
    assert app.pet["daily_steps"] >= 30
    res_city = app.handle_command({"action": "travel_to", "city_code": "CD"})
    assert res_city["ok"] is True
    assert "CD" in app.pet["unlocked_cities"]
    assert app.pet["snacks"].get("竹笋钵钵鱼", 0) >= 2

    # 6. BLE 3DS 街头擦肩广播帧注入与去重
    adv = gp_ble_pass.build_streetpass_adv_hex("ble_friend_xa", "CHANGAN", 5, "WALKING", "XA", 2)
    sp = app.handle_command({"action": "streetpass_hit", "adv_hex": adv, "rssi": -51})
    assert sp["ok"] is True
    assert app.pet["streetpass_count"] == 1
    assert app.pet["snacks"].get("肉夹馍脆饼", 0) >= 1

    # 7. 五向摇杆页签切换与投喂
    app.handle_command({"action": "joystick", "dir": "RIGHT"})
    assert app.ui_tab == gp_config.TAB_CARE
    feed_res = app.handle_command({"action": "feed"})
    assert feed_res["ok"] is True


def test_wav_normalize_44k_stereo_to_8k_mono():
    raw_44k = _make_wav_bytes(sr=44100, channels=2, duration_s=0.8)
    norm, dur_s, bars = geo_pet_engine.normalize_wav_to_8k_mono(raw_44k)
    assert len(bars) == 32
    assert 0.65 <= dur_s <= 0.95
    with wave.open(io.BytesIO(norm), "rb") as wf:
        assert wf.getnchannels() == 1
        assert wf.getsampwidth() == 2
        assert wf.getframerate() == 8000


def test_http_server_range_upload_download_and_security_baseline(tmp_path):
    assert inspect.signature(geo_pet_server.create_server).parameters["host"].default == "127.0.0.1"
    httpd = geo_pet_server.create_server(
        host="127.0.0.1",
        port=0,
        db_path=str(tmp_path / "pet.db"),
        enable_mqtt=False,
        seed_demo=True,
    )
    port = httpd.server_address[1]
    t = threading.Thread(target=httpd.serve_forever, daemon=True)
    t.start()
    try:
        # 1. 安全基线校验
        st, hdrs, _ = _http_req(port, "GET", "/api/health")
        assert st == 200
        assert "access-control-allow-origin" not in hdrs
        assert hdrs.get("x-content-type-options") == "nosniff"
        assert hdrs.get("x-frame-options") == "DENY"
        assert hdrs.get("referrer-policy") == "no-referrer"

        st, hdrs, _ = _http_req(port, "OPTIONS", "/api/demo/scenario", headers={"Origin": "https://evil.example"})
        assert st == 405
        assert "access-control-allow-origin" not in hdrs

        st, _, _ = _http_req(port, "POST", "/api/demo/scenario", body=b"{}", headers={"Content-Type": "text/plain"})
        assert st == 415

        st, _, _ = _http_req(port, "POST", "/api/visits/voice", body=b"{}", headers={"Content-Type": "text/plain"})
        assert st == 415

        st, _, _ = _http_req(port, "POST", "/api/demo/scenario", body=b"[]", headers={"Content-Type": "application/json"})
        assert st == 400

        st, _, _ = _http_req(port, "POST", "/api/demo/scenario", body=b"x" * 70000, headers={"Content-Type": "application/json"})
        assert st == 413

        # 2. MicroPython GeoPetHttpClient 2KB 流式上传 + 8KB Keep-Alive Range 下载端到端联调
        storage = gp_storage.GeoPetStorage(flash_dir=str(tmp_path / "f"), media_dir=str(tmp_path / "m"))
        wav_src = _make_wav_bytes(sr=8000, channels=1, duration_s=1.8)  # ~28.8 KB -> 需要多个 8KB Range 分片
        src_path = storage.rec_wav_path
        storage._media.write_bytes(src_path, wav_src)

        client = gp_comms.GeoPetHttpClient(
            {"cloud_host": "127.0.0.1", "cloud_port": port, "cloud_tls": False, "cloud_base_path": ""}
        )
        ok_u, res_u = client.upload_voice_postcard(
            storage,
            {"from_pet_id": "geo_pet_01", "to_pet_id": "friend_pet_bj", "from_city": "SH", "message_text": "端到端语音测试"},
            src_path,
        )
        assert ok_u is True, f"upload failed: {res_u}"
        vid = res_u["visit_id"]

        dst_path = storage.next_play_wav_path()
        ok_d, res_d = client.download_visit_wav(storage, vid, dst_path, range_chunk_bytes=8192)
        assert ok_d is True, f"download failed: {res_d}"
        assert res_d["bytes"] == len(wav_src)
        assert storage._media.read_bytes(dst_path) == wav_src

        # 3. 演练导演台 6 场景校验
        for sc in ("heat_wave", "lights_out", "city_walk", "cross_city_visit", "ble_streetpass", "reset"):
            st, _, raw = _http_req(
                port,
                "POST",
                "/api/demo/scenario",
                body=json.dumps({"scenario": sc}).encode("utf-8"),
                headers={"Content-Type": "application/json"},
            )
            assert st == 200
            assert json.loads(raw.decode("utf-8")).get("ok") is True

        # 4. 仪表盘 HTML 与 CSV 导出
        st, _, html_raw = _http_req(port, "GET", "/")
        assert st == 200
        assert "现世拓麻歌子" in html_raw.decode("utf-8")
        st, _, csv_raw = _http_req(port, "GET", "/api/export/pet_journal.csv")
        assert st == 200
        assert b"category,timestamp,device_id" in csv_raw
    finally:
        httpd.shutdown()
        httpd.server_close()
        httpd.ctx.bridge.stop()
        httpd.ctx.store.close()
        t.join(timeout=3.0)


def test_mqtt_loopback_bridge(tmp_path):
    """本地真实 TCP MQTT 3.1.1 迷你 Broker 联调：验证掌机遥测/事件入库与云端指令回推。"""
    received_cmds = []
    ready = threading.Event()
    stop_broker = threading.Event()

    srv_sock = socket.socket(socket.AF_INET, socket.SOCK_STREAM)
    srv_sock.setsockopt(socket.SOL_SOCKET, socket.SO_REUSEADDR, 1)
    srv_sock.bind(("127.0.0.1", 0))
    srv_sock.listen(4)
    srv_sock.settimeout(0.5)
    bport = srv_sock.getsockname()[1]

    def broker_loop():
        clients = []
        ready.set()
        while not stop_broker.is_set():
            try:
                conn, _ = srv_sock.accept()
                conn.settimeout(2.0)
                clients.append(conn)
                threading.Thread(target=handle_client, args=(conn, clients), daemon=True).start()
            except socket.timeout:
                pass
        for c in clients:
            try:
                c.close()
            except Exception:
                pass
        srv_sock.close()

    def handle_client(conn, clients):
        def read_exact(n):
            buf = bytearray()
            while len(buf) < n:
                ch = conn.recv(n - len(buf))
                if not ch:
                    raise EOFError()
                buf += ch
            return bytes(buf)

        try:
            while not stop_broker.is_set():
                first = read_exact(1)[0]
                rem = mqtt_lite._decode_remaining_length(read_exact)
                body = read_exact(rem) if rem > 0 else b""
                ptype = first >> 4
                if ptype == 1:  # CONNECT
                    conn.sendall(b"\x20\x02\x00\x00")
                elif ptype == 8:  # SUBSCRIBE
                    pid = body[:2]
                    conn.sendall(b"\x90\x03" + pid + b"\x00")
                elif ptype == 12:  # PINGREQ
                    conn.sendall(b"\xd0\x00")
                elif ptype == 3:  # PUBLISH
                    topic, payload, _, _ = mqtt_lite.decode_publish_body(first, body)
                    if topic.endswith("/cmd"):
                        received_cmds.append(json.loads(payload.decode("utf-8")))
                    pkt = mqtt_lite.encode_publish(topic, payload)
                    for peer in list(clients):
                        if peer is not conn:
                            try:
                                peer.sendall(pkt)
                            except Exception:
                                pass
        except Exception:
            pass

    bt = threading.Thread(target=broker_loop, daemon=True)
    bt.start()
    ready.wait(2.0)

    store = geo_pet_engine.GeoPetStore(str(tmp_path / "mq.db"))
    bridge = geo_pet_server.GeoPetMQTTBridge(
        store, broker="127.0.0.1", port=bport, enable_mqtt=True,
        audio_devices=["geo_pet_01", "local_receiver"],
    )
    bridge.start()

    try:
        for _ in range(30):
            if bridge.mqtt_status.get("connected"):
                break
            time.sleep(0.1)
        assert bridge.mqtt_status.get("connected") is True

        dev = mqtt_lite.MQTTLiteClient("dev_gp_01", "127.0.0.1", bport)
        dev.connect(timeout=3.0)
        dev.publish(
            "uniknect/geo_pet/geo_pet_01/state",
            json.dumps({"device_id": "geo_pet_01", "pet_name": "糯米团", "temp_c": 31.5, "acc_g": [0.0, 0.0, 1.02], "state": "HOT_SWEAT", "current_city": "SH"}),
        )
        dev.publish(
            "uniknect/geo_pet/geo_pet_01/event",
            json.dumps({"device_id": "geo_pet_01", "type": "ble_streetpass", "detail": {"peer_id": "ble_99", "peer_name": "测试猫", "peer_city": "HZ", "rssi": -50}}),
        )
        for _ in range(30):
            pet = store.get_pet("geo_pet_01")
            if pet and store.list_streetpass_logs(limit=5):
                break
            time.sleep(0.1)
        pet = store.get_pet("geo_pet_01")
        assert pet is not None and pet["state"] == "HOT_SWEAT"
        assert len(store.list_streetpass_logs(limit=5)) == 1

        delivered = bridge.publish_command("geo_pet_01", {"action": "feed", "snack": "生煎小鱼干"})
        assert len(delivered) == 1
        for _ in range(20):
            if received_cmds:
                break
            time.sleep(0.05)
        assert received_cmds and received_cmds[0]["action"] == "feed"

        # Only the private TCP listener above is involved. Transfer silence
        # using the real board request IDs, topic parser, and client codec.
        store.upsert_pet_state("local_receiver", {"mqtt_online": True, "net_online": True})
        link = gp_comms.GeoPetNetworkLink({"device_id": "geo_pet_01", "mqtt_audio": True})
        received = []
        finish = []
        class DeviceTransport:
            def publish(self, topic, data):
                assert topic.decode() == link._topic("audio")
                if json.loads(data)["action"] == "upload_finish":
                    finish.append((topic, data))
                dev.publish(topic, data)

            def check_msg(self):
                first, body = dev._read_packet(dev._sock)
                if first >> 4 == 3:
                    topic, data, _, _ = mqtt_lite.decode_publish_body(first, body)
                    if topic.endswith("/audio_reply"):
                        received.append(topic)
                    link._on_msg(topic, data)

        link._mqtt = DeviceTransport()
        link.mqtt_online = True
        link._last_ping_ms = gp_clock.ticks_ms()
        dev.subscribe(link._topic("audio_reply"))
        st = gp_storage.GeoPetStorage(flash_dir=str(tmp_path / "f"), media_dir=str(tmp_path / "m"))
        buf = io.BytesIO()
        with wave.open(buf, "wb") as wf:
            wf.setparams((1, 2, 8000, 0, "NONE", ""))
            wf.writeframes(bytes(48000))
        wav = buf.getvalue()
        st._media.write_bytes("silent.wav", wav)
        client = gp_mqtt_audio.GeoPetMqttAudioClient(link)
        ok, receipt = client.upload_voice_postcard(st, {"to_pet_id": "local_receiver"}, "silent.wav")
        assert ok and receipt["notified"] and receipt["uploaded_bytes"] == 48044
        assert len(finish) == 1 and len(received) == 26
        retry = link.request_audio(json.loads(finish[0][1]))
        assert retry["visit_id"] == receipt["visit_id"] and len(store.list_visits()) == 1
        assert [cmd["action"] for cmd in received_cmds] == ["feed", "play_visit_voice"]
        link.cfg["device_id"] = "local_receiver"
        dev.subscribe(link._topic("audio_reply"))
        assert client.download_visit_wav(st, receipt["visit_id"], "download.wav")[0]
        assert st._media.read_bytes("download.wav") == wav
        assert received.count(link._topic("audio_reply")) == 24
        dev.stop()
    finally:
        bridge.stop()
        store.close()
        stop_broker.set()
        bt.join(timeout=2.0)


def test_frontend_html_no_inline_onclick():
    html = open(os.path.join(ROOT_DIR, "web", "geo_pet.html"), encoding="utf-8").read()
    assert not re.search(r"\bonclick\s*=", html, flags=re.I)
    assert "escapeHtml" in html
    assert "safeHttpUrl" in html
