# geo_pet_server.py - 现世拓麻歌子云端 HTTPS 语音明信片服务、双 Broker MQTT 桥接与 6 场景物理演练导演台

import argparse
import base64
import json
import mimetypes
import os
import sys
import threading
import time
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from urllib.parse import parse_qs, urlparse

SERVER_DIR = os.path.dirname(os.path.abspath(__file__))
ROOT_DIR = os.path.abspath(os.path.join(SERVER_DIR, ".."))
MP_GP_DIR = os.path.join(ROOT_DIR, "micropython", "geo_pet")
for _p in (SERVER_DIR, MP_GP_DIR):
    if _p not in sys.path:
        sys.path.insert(0, _p)

import gp_ble_pass
import gp_config
import gp_geo
from geo_pet_engine import FRIEND_BY_ID, FRIEND_DIRECTORY, GeoPetStore, sanitize_filename_token
from mqtt_lite import MQTTLiteClient
from mqtt_audio import MqttAudioTransfer

WEB_HTML_PATH = os.path.abspath(os.path.join(ROOT_DIR, "web", "geo_pet.html"))
VENDOR_DIR = os.path.abspath(os.path.join(ROOT_DIR, "web", "vendor"))


def _atlas_for_map():
    rows = []
    for city in gp_geo.CITY_ATLAS:
        lat, lon = gp_geo.wgs84_to_gcj02(city["lat"], city["lon"])
        rows.append(dict(city, gcj_lat=lat, gcj_lon=lon))
    return rows


MAP_ATLAS = _atlas_for_map()


def _normalise_travel(cmd):
    """Convert taps on the GCJ-02 basemap before they reach either pet."""
    system = cmd.pop("coord_system", "wgs84")
    if system not in ("wgs84", "gcj02"):
        raise ValueError("unknown coordinate system")
    if "lat" not in cmd and "lon" not in cmd and gp_geo.get_city_by_code(cmd.get("city_code")):
        return
    lat, lon = float(cmd["lat"]), float(cmd["lon"])
    if not (-90 <= lat <= 90 and -180 <= lon <= 180) or (abs(lat) < 0.001 and abs(lon) < 0.001):
        raise ValueError("invalid coordinates")
    wlat, wlon = lat, lon
    if system == "gcj02":
        for _ in range(5):
            glat, glon = gp_geo.wgs84_to_gcj02(wlat, wlon)
            wlat += lat - glat
            wlon += lon - glon
            if abs(lat - glat) + abs(lon - glon) < 0.000002:
                break
    cmd["lat"], cmd["lon"] = round(wlat, 6), round(wlon, 6)


class PayloadTooLargeError(Exception):
    pass


class GeoPetMQTTBridge:
    """将 4G 拓麻歌子掌机 MQTT 主题与云端数据库双向绑定，支持本地 Mosquitto + 备用公网 Broker 双通道。"""

    def __init__(
        self,
        store,
        broker="127.0.0.1",
        port=1883,
        topic_prefix="uniknect/geo_pet",
        enable_mqtt=True,
        extra_brokers=None,
        audio_devices=None,
    ):
        self.store = store
        self.broker = broker
        self.port = int(port)
        self.topic_prefix = topic_prefix.rstrip("/")
        self._clients = []
        self._broker_states = {}
        if audio_devices is None:
            audio_devices = os.environ.get("GEO_PET_MQTT_AUDIO_DEVICES", "").split(",")
        self.audio = MqttAudioTransfer(store, (d.strip() for d in audio_devices), self._notify_recipient)
        self._audio_client = None
        self.mqtt_status = {"connected": False, "detail": "disabled" if not enable_mqtt else "initializing", "brokers": {}}

        if enable_mqtt:
            endpoints = [(self.broker, self.port)]
            for spec in (extra_brokers or []):
                spec = str(spec).strip()
                if not spec or spec == "none":
                    continue
                if ":" in spec:
                    h, p = spec.rsplit(":", 1)
                    ep = (h.strip(), int(p))
                else:
                    ep = (spec, 1883)
                if ep not in endpoints:
                    endpoints.append(ep)

            base_cid = f"geo_pet_srv_{int(time.time()) % 100000}"
            for idx, (h, p) in enumerate(endpoints):
                label = f"{h}:{p}"
                self._broker_states[label] = {"connected": False, "detail": "initializing"}
                cli = MQTTLiteClient(
                    client_id=base_cid if idx == 0 else f"{base_cid}_{idx}",
                    host=h,
                    port=p,
                    keepalive=45,
                )
                # Only the trusted primary broker may source audio. An optional
                # demo broker must never receive audio replies or open transfers.
                if idx == 0 and self.audio.devices:
                    self._audio_client = cli
                    cli.on_message = self._on_primary_message
                else:
                    cli.on_message = self._on_mqtt_message
                cli.on_status = self._make_status_cb(label)
                self._clients.append((label, cli))

    def _make_status_cb(self, label):
        def _cb(ok, detail):
            self._broker_states[label] = {"connected": bool(ok), "detail": str(detail)}
            any_ok = any(st["connected"] for st in self._broker_states.values())
            connected_labels = [k for k, v in self._broker_states.items() if v["connected"]]
            self.mqtt_status = {
                "connected": any_ok,
                "detail": ", ".join(connected_labels) if connected_labels else str(detail),
                "brokers": dict(self._broker_states),
            }
            print(f"[GP-MQTT][{label}] connected={ok} ({detail})")

        return _cb

    def start(self):
        if not self._clients:
            return
        topics = [
            f"{self.topic_prefix}/+/state",
            f"{self.topic_prefix}/+/event",
            f"{self.topic_prefix}/+/heartbeat",
        ]
        for _, cli in self._clients:
            audio_topics = []
            if cli is self._audio_client:
                audio_topics = [f"{self.topic_prefix}/{d}/audio" for d in sorted(self.audio.devices)]
            cli.start_background(topics + audio_topics)

    def stop(self):
        for _, cli in self._clients:
            cli.stop()

    def _notify_recipient(self, visit):
        target = visit["to_pet_id"]
        pet = self.store.get_pet(target)
        if not pet or pet["is_demo"] or not pet["online"] or not pet["mqtt_online"]:
            return False
        if not self._audio_client or not self._audio_client.connected:
            return False
        command = {
            "action": "play_visit_voice",
            "visit_id": visit["visit_id"],
            "from_pet_name": visit["from_pet_name"],
            "from_city_name": visit["from_city_name"],
            "gift_snack": visit["gift_snack"],
        }
        return bool(self.publish_command(target, command))

    def _on_primary_message(self, topic, payload):
        if not topic.endswith("/audio"):
            return self._on_mqtt_message(topic, payload)
        device = topic.split("/")[-2]
        if topic != f"{self.topic_prefix}/{device}/audio":
            return
        reply = self.audio.handle(device, payload)
        if reply is not None:
            self._audio_client.publish(
                f"{self.topic_prefix}/{device}/audio_reply",
                json.dumps(reply, separators=(",", ":")).encode("utf-8"),
            )

    def _on_mqtt_message(self, topic, payload):
        parts = topic.split("/")
        if len(parts) < 3:
            return
        kind = parts[-1]
        device_id = parts[-2]
        try:
            data = json.loads(payload.decode("utf-8", errors="replace"))
            if not isinstance(data, dict):
                return
        except Exception:
            return

        if kind == "heartbeat":
            self.store.touch_pet(device_id)
        elif kind == "state":
            self.store.upsert_pet_state(device_id, data, is_demo=False, record_history=True)
        elif kind == "event":
            ev_type = str(data.get("type") or "event")
            detail = data.get("detail") or {}
            if not isinstance(detail, dict):
                return
            summary = f"[{device_id}] {ev_type}"
            if ev_type == "city_unlocked" and detail.get("city_code"):
                self.store.record_city_unlock(
                    device_id,
                    detail["city_code"],
                    lat=detail.get("lat"),
                    lon=detail.get("lon"),
                    loc_source=detail.get("loc_source", "gnss_live"),
                )
                summary = f"[{device_id}] 解锁城市图鉴：{detail.get('city_name', detail['city_code'])} · {detail.get('dex_pet', '')}"
            elif ev_type == "ble_streetpass":
                self.store.record_streetpass(device_id, detail)
                summary = f"[{device_id}] BLE 街头擦肩遇见 {detail.get('peer_name', '萌宠')}（{detail.get('rssi', -58)} dBm）"
            elif ev_type == "visit_play_done":
                visit = self.store.get_visit(detail.get("visit_id"))
                completed = detail.get("completed") is True
                if completed and visit and device_id in (visit["to_pet_id"], visit["from_pet_id"]):
                    self.store.increment_visit_play(visit["visit_id"])
                summary = f"[{device_id}] " + ("已收到播放完成回调" if completed else "播放停止或超时")
            elif ev_type == "env_hot_sweat":
                summary = f"[{device_id}] AHT20 高温 {detail.get('temp_c')}°C，出汗并 TTS 吐槽"
            elif ev_type == "pet_sleep":
                summary = f"[{device_id}] GL5528 检测到关灯（{detail.get('light_v')}V），盖被睡觉"
            elif ev_type == "visit_dispatch_req" and detail.get("to_pet_id"):
                to_id = detail["to_pet_id"]
                fr = FRIEND_BY_ID.get(to_id)
                if fr:
                    v = self.store.create_visit(
                        {
                            "from_pet_id": to_id,
                            "to_pet_id": device_id,
                            "from_city": fr["city_code"],
                            "message_text": fr["greeting"],
                            "gift_snack": fr["snack"],
                            "motif": fr["motif"],
                        },
                        wav_bytes=None,
                        is_demo=False,
                    )
                    self.publish_command(
                        device_id,
                        {
                            "action": "play_visit_voice",
                            "visit_id": v["visit_id"],
                            "from_pet_name": v["from_pet_name"],
                            "from_city_name": v["from_city_name"],
                            "gift_snack": v["gift_snack"],
                        },
                    )
                    summary = f"[{device_id}] 跨城串门回信已由 4G 下发：{fr['pet_name']}（{fr['city_name']}）"
            self.store.record_event(device_id, ev_type, summary, data)

    def publish_command(self, device_id, cmd_dict):
        topic = f"{self.topic_prefix}/{device_id}/cmd"
        body = json.dumps(cmd_dict, ensure_ascii=False).encode("utf-8")
        delivered = []
        for label, cli in self._clients:
            if device_id in self.audio.devices and cli is not self._audio_client:
                continue
            if cli.connected:
                try:
                    cli.publish(topic, body)
                    delivered.append(label)
                except Exception as e:
                    print(f"[GP-MQTT][{label}] publish_command error: {e}")
        self.store.record_command(device_id, str(cmd_dict.get("action", "cmd")), cmd_dict, ",".join(delivered))
        return delivered


class GeoPetDemoDirector:
    """
    公网访客 6 场景物理世界联动演练台（作用于独立虚拟掌机 demo_pet_02，不干扰在线真机 geo_pet_01）：
    1. heat_wave        : AHT20 升温至 32.4°C -> 宠物满头大汗并 TTS 吐槽求开空调
    2. lights_out       : GL5528 关灯至 2.74V -> 自动盖被子睡觉并持续恢复精力
    3. city_walk        : LIS2DH12 走路遛弯计步 + 漫游至成都解锁滚滚竹林猫与竹笋钵钵鱼
    4. cross_city_visit : 4G 跨城互寄语音明信片（生成可试听 8kHz 音频并入库）
    5. ble_streetpass   : 3DS 式 BLE 街头擦肩广播发现邻近掌机并互换名片与城市零食
    6. feed_care        : 投喂限定特产零食并抚摸互动提升亲密度与经验值
    7. reset            : 重置演练掌机至舒适初始状态
    """

    DEMO_ID = "demo_pet_02"

    def __init__(self, store, bridge=None):
        self.store = store
        self.bridge = bridge
        self._lock = threading.Lock()
        self.active_scenario = "idle"
        self.step_note = "就绪（点击任意物理场景或操作右侧摇杆，实时驱动电子宠物）"
        self._seq = 1

    def _base_demo_state(self, reset=False):
        if not reset:
            existing = self.store.get_pet(self.DEMO_ID)
            if existing:
                return existing
        return {
            "device_id": self.DEMO_ID,
            "pet_name": "云朵团子",
            "pet_ascii_name": "Cloudy",
            "owner_name": "公网体验掌机",
            "state": gp_config.STATE_AWAKE,
            "ui_tab": 0,
            "ui_sel": 0,
            "status_ascii": "HAPPY 24.4C",
            "last_speech": "你好呀，我是物理世界联动电子宠物，试试切换环境或带我逛城市吧。",
            "note": "上海演示位置，传感器与联网数据均为模拟值",
            "hunger": 82,
            "mood": 86,
            "energy": 84,
            "intimacy": 42,
            "xp": 95,
            "total_steps": 148,
            "daily_steps": 148,
            "current_city": "SH",
            "unlocked_cities": ["SH", "HZ"],
            "snacks": {"生煎小鱼干": 2, "龙井茶酥": 1},
            "streetpass_count": 2,
            "visits_sent": 1,
            "visits_received": 2,
            "temp_c": 24.4,
            "humi_pct": 51.8,
            "light_v": 1.06,
            "light_lux": 430,
            "light_label": "室内自然光",
            "light_code": "BRIGHT",
            "is_dark": False,
            "acc_g": 1.002,
            "lat": 31.204620,
            "lon": 121.587610,
            "loc_source": "home_fallback",
            "satellites": 0,
            "env_simulated": True,
            "ble_ready": True,
            "ble_addr": "a5:0a:11:37:c8:02",
            "ble_mode": "ADV_GATT_SERVER",
            "net_online": True,
            "mqtt_online": True,
            "active_broker": "127.0.0.1:1883",
            "ip_addr": "10.194.88.206",
            "rsrp": -85,
            "csq": 14,
            "sinr": 15.8,
            "audio_available": True,
            "lcd_available": True,
            "media": "UFS",
            "media_free_bytes": 538400,
            "mem_free_bytes": 114200,
            "fw_version": gp_config.FW_VERSION,
        }

    def seed_demo_pet(self, force_reset=False):
        if not force_reset and self.store.get_pet(self.DEMO_ID) is not None:
            return
        base = self._base_demo_state(reset=True)
        # 写入 8 个历史平滑遥测点，方便首次打开就能看到物理传感器曲线
        if not self.store.list_telemetry(self.DEMO_ID, limit=2):
            for i in range(7):
                pt = dict(base)
                pt["temp_c"] = round(23.6 + i * 0.14, 1)
                pt["humi_pct"] = round(50.2 + i * 0.3, 1)
                pt["light_v"] = round(1.12 - i * 0.01, 2)
                pt["daily_steps"] = 120 + i * 4
                self.store.upsert_pet_state(self.DEMO_ID, pt, is_demo=True, record_history=True)
        self.store.upsert_pet_state(self.DEMO_ID, base, is_demo=True, record_history=True)

    def handle_demo_cmd(self, cmd):
        st = self._base_demo_state()
        act = str(cmd.get("action") or "").strip().lower()

        if act == "feed":
            snacks = dict(st.get("snacks") or {})
            chosen = cmd.get("snack")
            if not chosen:
                for k, v in snacks.items():
                    if int(v) > 0:
                        chosen = k
                        break
            if not chosen:
                chosen = "生煎小鱼干"
            if chosen in snacks and snacks[chosen] > 0:
                snacks[chosen] -= 1
                if snacks[chosen] <= 0:
                    del snacks[chosen]
            st["snacks"] = snacks
            st["hunger"] = min(100, int(st["hunger"]) + 20)
            st["mood"] = min(100, int(st["mood"]) + 10)
            st["intimacy"] = min(100, int(st["intimacy"]) + 4)
            st["xp"] = int(st["xp"]) + 12
            st["status_ascii"] = "YUM SNACK!"
            st["last_speech"] = f"啊呜一口吃掉{chosen}，太香啦谢谢主人！"
            self.store.upsert_pet_state(self.DEMO_ID, st, is_demo=True)
            self.store.record_event(self.DEMO_ID, "pet_fed", f"投喂特产零食：{chosen}", {"snack": chosen})
            return {"ok": True, "pet": self.store.get_pet(self.DEMO_ID)}

        if act == "pet":
            st["mood"] = min(100, int(st["mood"]) + 12)
            st["intimacy"] = min(100, int(st["intimacy"]) + 5)
            st["xp"] = int(st["xp"]) + 8
            st["status_ascii"] = "PURR +MOOD"
            st["last_speech"] = "呼噜呼噜，主人摸摸头最舒服啦！"
            self.store.upsert_pet_state(self.DEMO_ID, st, is_demo=True)
            self.store.record_event(self.DEMO_ID, "pet_petted", "抚摸互动，心情与亲密度提升")
            return {"ok": True, "pet": self.store.get_pet(self.DEMO_ID)}

        if act == "joystick":
            d = str(cmd.get("dir") or "CENTER").upper()
            tab = int(st.get("ui_tab", 0))
            sel = int(st.get("ui_sel", 0))
            if d == "LEFT":
                tab = (tab - 1) % 5
                sel = 0
            elif d == "RIGHT":
                tab = (tab + 1) % 5
                sel = 0
            elif d == "UP":
                sel = max(0, sel - 1)
            elif d == "DOWN":
                sel = min(6 if tab == 3 else 3, sel + 1)
            elif d == "CENTER":
                if tab == 0:
                    return self.handle_demo_cmd({"action": "pet"})
                if tab == 1 and sel == 0:
                    return self.handle_demo_cmd({"action": "feed"})
                if tab == 4:
                    return self.trigger("ble_streetpass")
            st["ui_tab"] = tab
            st["ui_sel"] = sel
            st["note"] = f"五向摇杆切换至 {gp_config.TAB_NAMES[tab]} 菜单（光标 #{sel + 1}）"
            self.store.upsert_pet_state(self.DEMO_ID, st, is_demo=True, record_history=False)
            return {"ok": True, "pet": self.store.get_pet(self.DEMO_ID)}

        if act == "tts":
            txt = str(cmd.get("text") or "主人我在线呢！")[:90]
            st["last_speech"] = txt
            st["status_ascii"] = "TTS SPEAK"
            self.store.upsert_pet_state(self.DEMO_ID, st, is_demo=True, record_history=False)
            self.store.record_event(self.DEMO_ID, "tts_speak", f"宠物语音吐槽：{txt}")
            return {"ok": True, "pet": self.store.get_pet(self.DEMO_ID)}

        if act == "simulate_env":
            if cmd.get("temp_c") is not None:
                st["temp_c"] = round(float(cmd["temp_c"]), 1)
            if cmd.get("humi_pct") is not None:
                st["humi_pct"] = round(float(cmd["humi_pct"]), 1)
            if cmd.get("light_v") is not None:
                lv = round(float(cmd["light_v"]), 2)
                st["light_v"] = lv
                th = st.get("thresholds", {})
                if lv >= float(th.get("dark_sleep_v", 2.35)):
                    st["is_dark"] = True
                elif lv <= float(th.get("bright_wake_v", 1.85)):
                    st["is_dark"] = False
                if st["is_dark"]:
                    st["light_label"], st["light_code"], st["light_lux"] = "暗黑/关灯", "DARK", 12
                elif lv >= 1.55:
                    st["light_label"], st["light_code"], st["light_lux"] = "微光室内", "DIM", 110
                else:
                    st["light_label"], st["light_code"], st["light_lux"] = "室内自然光", "BRIGHT", 440
            if st["is_dark"]:
                st["state"] = gp_config.STATE_SLEEPING
                st["energy"] = min(100, int(st["energy"]) + 10)
                st["status_ascii"] = "Zzz SLEEP"
                st["last_speech"] = "灯关啦，盖好被子晚安主人，呼呼大睡恢复精力中。"
            elif st["temp_c"] >= float(st.get("thresholds", {}).get("hot_temp_c", 29.5)):
                st["state"] = gp_config.STATE_HOT_SWEAT
                st["mood"] = max(20, int(st["mood"]) - 5)
                st["status_ascii"] = f"HOT {st['temp_c']:.1f}C!"
                st["last_speech"] = f"主人屋里 {st['temp_c']:.1f} 度啦，热得直出汗，快给我吹吹风！"
            elif st["temp_c"] <= float(st.get("thresholds", {}).get("cold_temp_c", 15.0)):
                st["state"] = gp_config.STATE_COLD_SHIVER
                st["status_ascii"] = f"COLD {st['temp_c']:.1f}C"
                st["last_speech"] = f"好冷呀才 {st['temp_c']:.1f} 度，我已经把小红围巾裹紧啦！"
            elif st["humi_pct"] >= float(st.get("thresholds", {}).get("humid_pct_hi", 78.0)):
                st["state"] = gp_config.STATE_HUMID_UMBRELLA
                st["status_ascii"] = f"HUMID {int(round(st['humi_pct']))}%"
                st["last_speech"] = f"空气湿度百分之 {int(round(st['humi_pct']))} 好潮呀，撑起小蓝伞防淋湿！"
            else:
                st["state"] = gp_config.STATE_AWAKE
                st["status_ascii"] = f"HAPPY {st['temp_c']:.1f}C"
                st["last_speech"] = f"现在 {st['temp_c']:.1f} 度刚刚好，精神抖擞！"
            self.store.upsert_pet_state(self.DEMO_ID, st, is_demo=True)
            self.store.record_event(self.DEMO_ID, "env_driven", f"环境驱动 -> {st['state']}（{st['temp_c']}°C / {st['humi_pct']}%RH / {st['light_v']}V）")
            return {"ok": True, "pet": self.store.get_pet(self.DEMO_ID)}

        if act == "walk_steps":
            steps = max(1, min(500, int(cmd.get("steps", 25))))
            st["total_steps"] = int(st["total_steps"]) + steps
            st["daily_steps"] = int(st["daily_steps"]) + steps
            st["xp"] = int(st["xp"]) + steps
            st["mood"] = min(100, int(st["mood"]) + 8)
            st["acc_g"] = 1.34
            st["state"] = gp_config.STATE_WALKING
            st["status_ascii"] = f"WALK {st['daily_steps']} STP"
            st["last_speech"] = f"太棒啦，LIS2DH12 计步 +{steps} 步，今天已遛弯 {st['daily_steps']} 步！"
            self.store.upsert_pet_state(self.DEMO_ID, st, is_demo=True)
            self.store.record_event(self.DEMO_ID, "walk_milestone", f"走路遛弯 +{steps} 步（今日 {st['daily_steps']} 步）")
            return {"ok": True, "pet": self.store.get_pet(self.DEMO_ID)}

        if act == "travel_to":
            code = cmd.get("city_code")
            lat = cmd.get("lat")
            lon = cmd.get("lon")
            city = gp_geo.get_city_by_code(code) if code else None
            if city is None and lat is not None and lon is not None:
                city, _ = gp_geo.match_city(float(lat), float(lon))
            if city is None:
                return {"ok": False, "error": "city_not_matched"}
            st["lat"] = float(lat if lat is not None else city["lat"])
            st["lon"] = float(lon if lon is not None else city["lon"])
            st["loc_source"] = "virtual_travel"
            st["satellites"] = 0
            st["current_city"] = city["code"]
            st["current_city_name"] = city["name"]
            st["current_landmark"] = city["landmark"]
            unlocked = list(st.get("unlocked_cities") or [])
            newly = False
            if city["code"] not in unlocked:
                unlocked.append(city["code"])
                newly = True
                snacks = dict(st.get("snacks") or {})
                snacks[city["snack"]] = int(snacks.get(city["snack"], 0)) + 2
                st["snacks"] = snacks
                st["xp"] = int(st["xp"]) + 35
                st["mood"] = min(100, int(st["mood"]) + 12)
            st["unlocked_cities"] = unlocked
            st["state"] = gp_config.STATE_WALKING
            st["status_ascii"] = f"CITY {city['code']}"
            st["last_speech"] = (
                f"哇，抵达{city['name']}！解锁限定图鉴「{city['dex_pet']}」并获得特产「{city['snack']}」！"
                if newly
                else f"重游{city['name']}（{city['landmark']}），顺路打卡城市地标！"
            )
            self.store.upsert_pet_state(self.DEMO_ID, st, is_demo=True)
            self.store.record_city_unlock(self.DEMO_ID, city["code"], st["lat"], st["lon"], "virtual_travel")
            self.store.record_event(
                self.DEMO_ID,
                "city_unlocked" if newly else "city_visit",
                f"抵达{city['name']}（{city['landmark']}），{'新解锁' if newly else '打卡'}限定精灵「{city['dex_pet']}」",
            )
            return {"ok": True, "newly_unlocked": newly, "city": city, "pet": self.store.get_pet(self.DEMO_ID)}

        if act == "clear_travel":
            st.update(lat=31.204620, lon=121.587610, loc_source="home_fallback", satellites=0, current_city="SH")
            self.store.upsert_pet_state(self.DEMO_ID, st, is_demo=True)
            return {"ok": True, "pet": self.store.get_pet(self.DEMO_ID)}

        if act == "streetpass_hit":
            peer_city_code = str(cmd.get("peer_city") or "XA").upper()
            c = gp_geo.get_city_by_code(peer_city_code) or gp_geo.get_city_by_code("XA")
            peer_name = str(cmd.get("peer_name") or "长安灯笼猫")[:24]
            peer_id = str(cmd.get("peer_id") or f"ble_pass_{self._seq:02d}")
            self._seq += 1
            adv_hex = cmd.get("adv_hex") or gp_ble_pass.build_streetpass_adv_hex(peer_id, "LANTERN", int(cmd.get("peer_level", 5)), "WALKING", c["code"], 2)
            rec = self.store.record_streetpass(
                self.DEMO_ID,
                {
                    "peer_id": peer_id,
                    "peer_name": peer_name,
                    "peer_ble_addr": str(cmd.get("peer_ble_addr") or "f4:29:a1:6d:30:88"),
                    "peer_city": c["code"],
                    "peer_city_name": c["name"],
                    "peer_level": int(cmd.get("peer_level", 5)),
                    "rssi": int(cmd.get("rssi", -52)),
                    "exchanged_gift": str(cmd.get("exchanged_gift") or c["snack"]),
                    "via": str(cmd.get("via") or "ble_gatt_fff0"),
                    "adv_hex": adv_hex,
                },
            )
            snacks = dict(st.get("snacks") or {})
            snacks[rec["exchanged_gift"]] = int(snacks.get(rec["exchanged_gift"], 0)) + 1
            st["snacks"] = snacks
            st["streetpass_count"] = int(st["streetpass_count"]) + 1
            st["mood"] = min(100, int(st["mood"]) + 14)
            st["intimacy"] = min(100, int(st["intimacy"]) + 6)
            st["xp"] = int(st["xp"]) + 25
            st["state"] = gp_config.STATE_STREETPASS
            st["status_ascii"] = f"PASS:{peer_name[:8]}"
            st["last_speech"] = f"街头擦肩成功！BLE 遇见附近的「{peer_name}」（{rec['rssi']} dBm），互换了名片与{rec['exchanged_gift']}！"
            self.store.upsert_pet_state(self.DEMO_ID, st, is_demo=True)
            self.store.record_event(self.DEMO_ID, "ble_streetpass", f"BLE 擦肩遇见 {peer_name}，获赠 {rec['exchanged_gift']}")
            return {"ok": True, "streetpass": rec, "pet": self.store.get_pet(self.DEMO_ID)}

        if act == "update_config" and isinstance(cmd.get("config"), dict):
            th = dict(st.get("thresholds") or {})
            th.update({k: v for k, v in cmd["config"].items() if k in gp_config.REMOTE_UPDATABLE_KEYS})
            cfg = gp_config.sanitize_config(th)
            th = {k: cfg[k] for k in gp_config.REMOTE_UPDATABLE_KEYS}
            st["thresholds"] = th
            self.store.upsert_pet_state(self.DEMO_ID, st, is_demo=True, record_history=False)
            self.store.record_event(self.DEMO_ID, "config_updated", "更新物理联动触发阈值", th)
            return {"ok": True, "pet": self.store.get_pet(self.DEMO_ID)}

        if act == "ping":
            return {"ok": True, "pet": self.store.get_pet(self.DEMO_ID)}

        return {"ok": False, "error": "unsupported_demo_action"}

    def _publish(self, target, cmd):
        if not self.bridge.publish_command(target, cmd):
            raise ConnectionError("MQTT 未连接，指令未发出")

    def trigger(self, scenario, target_device_id=None):
        sc = str(scenario or "reset").strip().lower()
        if sc not in ("heat_wave", "lights_out", "city_walk", "cross_city_visit", "ble_streetpass", "feed_care", "reset"):
            return {"ok": False, "error": "unknown_scenario"}
        target = str(target_device_id or self.DEMO_ID).strip()
        is_real = target != self.DEMO_ID
        if is_real:
            pet = self.store.get_pet(target)
            if not pet or pet["is_demo"]:
                return {"ok": False, "error": "unknown_device"}
            if (not self.bridge or not self.bridge.mqtt_status["connected"] or not pet["online"]
                    or not pet["net_online"] or not pet["mqtt_online"]):
                raise ConnectionError("掌机链路未就绪，场景指令未发出")

        with self._lock:
            self.active_scenario = sc
            if sc == "heat_wave":
                self.step_note = "AHT20 升温至 32.4°C -> 宠物满头大汗并用中文 TTS 傲娇吐槽"
                if is_real:
                    self._publish(target, {"action": "simulate_env", "temp_c": 32.4, "humi_pct": 63.0, "light_v": 0.92, "duration_s": 40})
                    return {"ok": True, "scenario": sc, "target": target, "note": self.step_note}
                return {"scenario": sc, "target": self.DEMO_ID, "note": self.step_note, **self.handle_demo_cmd({"action": "simulate_env", "temp_c": 32.4, "humi_pct": 63.0, "light_v": 0.92})}

            if sc == "lights_out":
                self.step_note = "GL5528 光敏暗度升高至 2.74V -> 自动盖被子睡觉并恢复精力"
                if is_real:
                    self._publish(target, {"action": "simulate_env", "temp_c": 23.2, "humi_pct": 50.0, "light_v": 2.74, "duration_s": 40})
                    return {"ok": True, "scenario": sc, "target": target, "note": self.step_note}
                return {"scenario": sc, "target": self.DEMO_ID, "note": self.step_note, **self.handle_demo_cmd({"action": "simulate_env", "temp_c": 23.2, "humi_pct": 50.0, "light_v": 2.74})}

            if sc == "city_walk":
                self.step_note = "LIS2DH12 走路遛弯 +32 步并漫游抵达成都 -> 解锁限定精灵「滚滚竹林猫」"
                if is_real:
                    self._publish(target, {"action": "walk_steps", "steps": 32})
                    self._publish(target, {"action": "travel_to", "city_code": "CD", "label": "成都·宽窄巷子"})
                    return {"ok": True, "scenario": sc, "target": target, "note": self.step_note}
                self.handle_demo_cmd({"action": "walk_steps", "steps": 32})
                return {"scenario": sc, "target": self.DEMO_ID, "note": self.step_note, **self.handle_demo_cmd({"action": "travel_to", "city_code": "CD"})}

            if sc == "cross_city_visit":
                self.step_note = "4G 跨城语音明信片串门：来自北京的「京城糖球」寄来冰糖葫芦鱼饼与合成风铃示例"
                v = self.store.create_visit(
                    {
                        "from_pet_id": "friend_pet_bj",
                        "to_pet_id": target,
                        "from_city": "BJ",
                        "message_text": "跨城 4G 特快到达！给你带了冰糖葫芦鱼饼和一段合成风铃示例音频。",
                        "gift_snack": "冰糖葫芦鱼饼",
                        "motif": "palace",
                    },
                    wav_bytes=None,
                    is_demo=not is_real,
                )
                if is_real:
                    self._publish(
                        target,
                        {
                            "action": "play_visit_voice",
                            "visit_id": v["visit_id"],
                            "from_pet_name": v["from_pet_name"],
                            "from_city_name": v["from_city_name"],
                            "gift_snack": v["gift_snack"],
                        },
                    )
                else:
                    st = self._base_demo_state()
                    st["visits_received"] = int(st["visits_received"]) + 1
                    st["state"] = gp_config.STATE_VISITING
                    st["mood"] = min(100, int(st["mood"]) + 10)
                    st["last_speech"] = f"收到北京「{v['from_pet_name']}」跨城寄来的 4G 语音明信片和{v['gift_snack']}！"
                    st["status_ascii"] = "4G VOICE IN"
                    self.store.upsert_pet_state(self.DEMO_ID, st, is_demo=True)
                self.store.record_event(target, "visit_received", f"收到跨城 4G 语音明信片：{v['visit_id']}")
                return {"ok": True, "scenario": sc, "target": target, "note": self.step_note, "visit": v}

            if sc == "ble_streetpass":
                self.step_note = "3DS 式 BLE 街头擦肩：模拟接收 UKPET 广播帧，互换名片与肉夹馍脆饼"
                adv = gp_ble_pass.build_streetpass_adv_hex("ble_xian_99", "CHANGAN", 6, "WALKING", "XA", 2)
                if is_real:
                    self._publish(
                        target,
                        {
                            "action": "streetpass_hit",
                            "peer_id": "ble_xian_99",
                            "peer_name": "长安灯笼猫",
                            "peer_ble_addr": "f4:29:a1:6d:30:88",
                            "peer_city": "XA",
                            "peer_level": 6,
                            "rssi": -51,
                            "exchanged_gift": "肉夹馍脆饼",
                            "adv_hex": adv,
                        },
                    )
                    return {"ok": True, "scenario": sc, "target": target, "note": self.step_note, "adv_hex": adv}
                return {
                    "scenario": sc,
                    "target": self.DEMO_ID,
                    "note": self.step_note,
                    **self.handle_demo_cmd(
                        {
                            "action": "streetpass_hit",
                            "peer_id": f"ble_xian_{self._seq}",
                            "peer_name": "长安灯笼猫",
                            "peer_city": "XA",
                            "peer_level": 6,
                            "rssi": -51,
                            "exchanged_gift": "肉夹馍脆饼",
                            "adv_hex": adv,
                        }
                    ),
                }

            if sc == "feed_care":
                self.step_note = "投喂城市限定特产零食并触发宠物开心反馈"
                if is_real:
                    self._publish(target, {"action": "feed"})
                    return {"ok": True, "scenario": sc, "target": target, "note": self.step_note}
                return {"scenario": sc, "target": self.DEMO_ID, "note": self.step_note, **self.handle_demo_cmd({"action": "feed"})}

            # default: reset
            self.active_scenario = "idle"
            self.step_note = "已重置为舒适自然环境（24.4°C / 51.8%RH / 自然光）"
            if is_real:
                self._publish(target, {"action": "clear_env_override"})
                self._publish(target, {"action": "clear_travel"})
                return {"ok": True, "scenario": "reset", "target": target, "note": self.step_note}
            self.seed_demo_pet(force_reset=True)
            return {"ok": True, "scenario": "reset", "target": self.DEMO_ID, "note": self.step_note, "pet": self.store.get_pet(self.DEMO_ID)}


class _AppContext:
    def __init__(self, store, bridge, director, public_url=""):
        self.store = store
        self.bridge = bridge
        self.director = director
        self.public_url = public_url


def _make_handler(ctx):
    class Handler(BaseHTTPRequestHandler):
        protocol_version = "HTTP/1.1"

        def log_message(self, fmt, *args):
            pass

        def _apply_security_headers(self, extra_headers=None):
            self.send_header("X-Content-Type-Options", "nosniff")
            self.send_header("X-Frame-Options", "DENY")
            self.send_header("Referrer-Policy", "no-referrer")
            hdrs = extra_headers or {}
            if "Cache-Control" not in hdrs:
                self.send_header("Cache-Control", "no-store")
            for k, v in hdrs.items():
                self.send_header(k, v)

        def _send_bytes(self, code, data, content_type, extra_headers=None):
            self.send_response(code)
            self.send_header("Content-Type", content_type)
            self.send_header("Content-Length", str(len(data)))
            self._apply_security_headers(extra_headers)
            self.end_headers()
            if self.command != "HEAD":
                self.wfile.write(data)

        def _send_json(self, code, obj, extra_headers=None):
            raw = json.dumps(obj, ensure_ascii=False).encode("utf-8")
            self._send_bytes(code, raw, "application/json; charset=utf-8", extra_headers)

        def _read_body(self, max_bytes=65536):
            cl_str = self.headers.get("Content-Length")
            if not cl_str:
                return b""
            try:
                cl = int(cl_str)
            except Exception:
                raise ValueError("invalid_content_length")
            if cl < 0:
                raise ValueError("negative_content_length")
            if cl > max_bytes:
                raise PayloadTooLargeError("payload_too_large")
            buf = bytearray()
            while len(buf) < cl:
                chunk = self.rfile.read(min(65536, cl - len(buf)))
                if not chunk:
                    break
                buf.extend(chunk)
            return bytes(buf)

        def _parse_json_dict(self, max_bytes=65536):
            ctype = (self.headers.get("Content-Type") or "").split(";", 1)[0].strip().lower()
            if ctype != "application/json":
                self._send_json(415, {"ok": False, "error": "unsupported_media_type"})
                return None
            try:
                body = self._read_body(max_bytes=max_bytes)
            except PayloadTooLargeError:
                self.close_connection = True
                self._send_json(413, {"ok": False, "error": "payload_too_large"}, {"Connection": "close"})
                return None
            except ValueError as e:
                self._send_json(400, {"ok": False, "error": str(e)})
                return None
            if not body:
                return {}
            try:
                parsed = json.loads(body.decode("utf-8"))
            except Exception:
                self._send_json(400, {"ok": False, "error": "invalid_json"})
                return None
            if not isinstance(parsed, dict):
                self._send_json(400, {"ok": False, "error": "json_object_required"})
                return None
            return parsed

        def do_OPTIONS(self):
            self._send_json(405, {"ok": False, "error": "method_not_allowed"}, {"Allow": "GET, HEAD, POST, DELETE"})

        def do_HEAD(self):
            self.do_GET()

        def do_GET(self):
            parsed = urlparse(self.path)
            path = parsed.path
            qs = parse_qs(parsed.query)

            if path in ("/", "/index.html", "/geo_pet.html"):
                if not os.path.isfile(WEB_HTML_PATH):
                    self._send_json(404, {"error": "dashboard_html_missing"})
                    return
                with open(WEB_HTML_PATH, "rb") as f:
                    data = f.read()
                self._send_bytes(200, data, "text/html; charset=utf-8")
                return

            if path.startswith("/vendor/"):
                rel = os.path.normpath(path[len("/vendor/") :]).lstrip("/\\")
                if ".." in rel or "/" in rel or "\\" in rel:
                    self._send_json(403, {"error": "forbidden"})
                    return
                fp = os.path.join(VENDOR_DIR, rel)
                if not os.path.isfile(fp):
                    self._send_json(404, {"error": "asset_not_found"})
                    return
                ctype = mimetypes.guess_type(fp)[0] or "application/octet-stream"
                with open(fp, "rb") as f:
                    data = f.read()
                self._send_bytes(200, data, ctype, {"Cache-Control": "public, max-age=86400"})
                return

            if path == "/api/health":
                self._send_json(
                    200,
                    {
                        "status": "ok",
                        "service": "quectel-geo-pet",
                        "fw_compat": gp_config.FW_VERSION,
                        "public_url": ctx.public_url,
                        "mqtt": ctx.bridge.mqtt_status,
                        "stats": ctx.store.stats_summary(),
                        "server_ts": int(time.time()),
                    },
                )
                return

            if path == "/api/state":
                pets = ctx.store.list_pets()
                sel_dev = (qs.get("device_id", [""])[0] or "").strip()
                if not sel_dev and pets:
                    sel_dev = pets[0]["device_id"]
                telemetry = ctx.store.list_telemetry(sel_dev, limit=60) if sel_dev else []
                self._send_json(
                    200,
                    {
                        "pets": pets,
                        "city_atlas": MAP_ATLAS,
                        "friends": list(FRIEND_DIRECTORY),
                        "city_unlocks": ctx.store.list_city_unlocks(device_id=sel_dev if sel_dev else None),
                        "visits": ctx.store.list_visits(limit=40),
                        "streetpass_logs": ctx.store.list_streetpass_logs(limit=40, device_id=sel_dev),
                        "telemetry": telemetry,
                        "telemetry_device_id": sel_dev,
                        "events": ctx.store.list_events(limit=50),
                        "stats": ctx.store.stats_summary(),
                        "mqtt": ctx.bridge.mqtt_status,
                        "demo": {
                            "device_id": ctx.director.DEMO_ID,
                            "active_scenario": ctx.director.active_scenario,
                            "step_note": ctx.director.step_note,
                        },
                        "server_ts": int(time.time()),
                    },
                )
                return

            if path.startswith("/api/visits/") and path.endswith("/audio.wav"):
                vid = sanitize_filename_token(path[len("/api/visits/") : -len("/audio.wav")].strip("/"), fallback="")
                fpath = ctx.store.get_visit_audio_path(vid)
                if not fpath:
                    self._send_json(404, {"error": "audio_not_found"})
                    return
                with open(fpath, "rb") as f:
                    data = f.read()
                total_len = len(data)
                safe_disp = f'inline; filename="{vid}.wav"'
                rng_hdr = (self.headers.get("Range") or "").strip()
                if rng_hdr.startswith("bytes="):
                    try:
                        spec = rng_hdr[6:].split(",", 1)[0].strip()
                        s_part, e_part = spec.split("-", 1)
                        start = int(s_part) if s_part else 0
                        end = int(e_part) if e_part else (total_len - 1)
                        start = max(0, min(total_len - 1, start))
                        end = max(start, min(total_len - 1, end))
                        part = data[start : end + 1]
                        self._send_bytes(
                            206,
                            part,
                            "audio/wav",
                            {
                                "Accept-Ranges": "bytes",
                                "Content-Range": f"bytes {start}-{end}/{total_len}",
                                "X-Total-Bytes": str(total_len),
                                "Content-Disposition": safe_disp,
                            },
                        )
                        return
                    except Exception:
                        pass
                self._send_bytes(
                    200,
                    data,
                    "audio/wav",
                    {
                        "Accept-Ranges": "bytes",
                        "X-Total-Bytes": str(total_len),
                        "Content-Disposition": safe_disp,
                    },
                )
                return

            if path == "/api/export/pet_journal.csv":
                csv_bytes = ctx.store.export_journal_csv().encode("utf-8")
                self._send_bytes(
                    200,
                    csv_bytes,
                    "text/csv; charset=utf-8",
                    {"Content-Disposition": 'attachment; filename="geo_pet_journal.csv"'},
                )
                return

            self._send_json(404, {"error": "not_found", "path": path})

        def do_POST(self):
            parsed = urlparse(self.path)
            path = parsed.path

            if path == "/api/visits/voice":
                ctype = (self.headers.get("Content-Type") or "").split(";", 1)[0].strip().lower()
                is_audio = ctype in ("audio/wav", "audio/x-wav", "application/octet-stream")
                is_json = ctype == "application/json"
                if not (is_audio or is_json):
                    self._send_json(415, {"ok": False, "error": "unsupported_media_type"})
                    return
                try:
                    body = self._read_body(max_bytes=4 * 1024 * 1024)
                except PayloadTooLargeError:
                    self._send_json(413, {"ok": False, "error": "payload_too_large"})
                    return
                except ValueError as e:
                    self._send_json(400, {"ok": False, "error": str(e)})
                    return

                try:
                    if is_audio:
                        meta_hdr = (self.headers.get("X-Visit-Meta") or "").strip()
                        meta = json.loads(base64.b64decode(meta_hdr).decode("utf-8")) if meta_hdr else {}
                        if not isinstance(meta, dict):
                            raise ValueError("invalid_visit_meta")
                        wav_bytes = body
                    else:
                        payload = json.loads(body.decode("utf-8"))
                        if not isinstance(payload, dict):
                            raise ValueError("json_object_required")
                        meta = dict(payload)
                        audio_b64 = meta.pop("audio_b64", None)
                        if audio_b64:
                            if "," in audio_b64 and str(audio_b64).startswith("data:"):
                                audio_b64 = str(audio_b64).split(",", 1)[1]
                            wav_bytes = base64.b64decode(audio_b64)
                        else:
                            wav_bytes = None

                    visit = ctx.store.create_visit(meta, wav_bytes=wav_bytes, is_demo=False)
                    ctx.store.record_event(
                        visit["from_pet_id"],
                        "visit_voice_uploaded",
                        f"寄出 4G 语音明信片：{visit['from_pet_name']}({visit['from_city_name']}) -> {visit['to_pet_name']}({visit['to_city_name']})，{visit['duration_s']}s",
                        {"visit_id": visit["visit_id"], "audio_bytes": visit["audio_bytes"]},
                    )
                    # 若目标是已在线真机，且明确要求自动推播，则经 MQTT 下发原声播放指令
                    if meta.get("push_to_device") and visit["to_pet_id"] != ctx.director.DEMO_ID:
                        ctx.bridge.publish_command(
                            visit["to_pet_id"],
                            {
                                "action": "play_visit_voice",
                                "visit_id": visit["visit_id"],
                                "from_pet_name": visit["from_pet_name"],
                                "from_city_name": visit["from_city_name"],
                                "gift_snack": visit["gift_snack"],
                            },
                        )
                    self._send_json(201, {"ok": True, "visit_id": visit["visit_id"], "visit": visit})
                except Exception as e:
                    self._send_json(400, {"ok": False, "error": str(e)})
                return

            if path == "/api/visits/send":
                data = self._parse_json_dict(max_bytes=65536)
                if data is None:
                    return
                try:
                    visit = ctx.store.create_visit(data, wav_bytes=None, is_demo=False)
                    ctx.store.record_event(
                        visit["from_pet_id"],
                        "visit_dispatched",
                        f"跨城串门启程：{visit['from_pet_name']}({visit['from_city_name']}) -> {visit['to_pet_name']}({visit['to_city_name']})",
                        {"visit_id": visit["visit_id"]},
                    )
                    if data.get("push_to_device") and visit["to_pet_id"] != ctx.director.DEMO_ID:
                        ctx.bridge.publish_command(
                            visit["to_pet_id"],
                            {
                                "action": "play_visit_voice",
                                "visit_id": visit["visit_id"],
                                "from_pet_name": visit["from_pet_name"],
                                "from_city_name": visit["from_city_name"],
                                "gift_snack": visit["gift_snack"],
                            },
                        )
                    self._send_json(201, {"ok": True, "visit_id": visit["visit_id"], "visit": visit})
                except Exception as e:
                    self._send_json(400, {"ok": False, "error": str(e)})
                return

            if path.startswith("/api/visits/") and path.endswith("/played"):
                vid = sanitize_filename_token(path[len("/api/visits/") : -len("/played")].strip("/"), fallback="")
                data = self._parse_json_dict(max_bytes=16384)
                if data is None:
                    return
                v = ctx.store.increment_visit_play(vid)
                if not v:
                    self._send_json(404, {"ok": False, "error": "visit_not_found"})
                    return
                self._send_json(200, {"ok": True, "visit": v})
                return

            if path == "/api/streetpass/report":
                data = self._parse_json_dict(max_bytes=65536)
                if data is None:
                    return
                did = str(data.get("device_id") or ctx.director.DEMO_ID)[:48]
                adv_hex = data.get("adv_hex")
                peer = None
                if adv_hex:
                    peer = gp_ble_pass.parse_streetpass_adv_hex(
                        adv_hex,
                        fallback_name=data.get("peer_name", ""),
                        addr=data.get("peer_ble_addr", ""),
                        rssi=data.get("rssi", -56),
                    )
                    if peer is None:
                        self._send_json(400, {"ok": False, "error": "invalid_streetpass_frame"})
                        return
                if peer is None:
                    peer = {
                        "peer_id": str(data.get("peer_id") or "web_ble_peer")[:48],
                        "peer_name": str(data.get("peer_name") or "蓝牙擦肩访客")[:32],
                        "peer_ble_addr": str(data.get("peer_ble_addr") or "")[:32],
                        "peer_city": str(data.get("peer_city") or "SH").upper(),
                        "peer_level": int(data.get("peer_level", 3)),
                        "rssi": int(data.get("rssi", -55)),
                        "exchanged_gift": str(data.get("exchanged_gift") or ""),
                        "via": str(data.get("via") or "web_bluetooth"),
                        "adv_hex": str(adv_hex or ""),
                    }
                # A report is a request. Only the demo engine or a subsequent
                # event from the board can confirm an actual encounter.
                cmd = {"action": "streetpass_hit", **peer}
                if did == ctx.director.DEMO_ID:
                    self._send_json(201, ctx.director.handle_demo_cmd(cmd))
                elif ctx.bridge.publish_command(did, cmd):
                    self._send_json(202, {"ok": True, "pending": True})
                else:
                    self._send_json(503, {"ok": False, "error": "MQTT 未连接，指令未发出"})
                return

            if path.startswith("/api/devices/") and path.endswith("/cmd"):
                did = sanitize_filename_token(path[len("/api/devices/") : -len("/cmd")].strip("/"), fallback="")
                if not did:
                    self._send_json(400, {"ok": False, "error": "invalid_device_id"})
                    return
                cmd = self._parse_json_dict(max_bytes=65536)
                if cmd is None:
                    return
                if cmd.get("action") == "travel_to":
                    try:
                        _normalise_travel(cmd)
                    except (KeyError, ValueError, TypeError, OverflowError):
                        self._send_json(400, {"ok": False, "error": "invalid_coordinates"})
                        return
                if did == ctx.director.DEMO_ID:
                    res = ctx.director.handle_demo_cmd(cmd)
                    self._send_json(200 if res.get("ok") else 400, {"demo": True, **res})
                    return
                delivered = ctx.bridge.publish_command(did, cmd)
                if not delivered:
                    self._send_json(503, {"ok": False, "error": "MQTT 未连接，指令未发出"})
                    return
                self._send_json(
                    200,
                    {
                        "ok": True,
                        "device_id": did,
                        "action": cmd.get("action"),
                        "delivered_brokers": delivered,
                    },
                )
                return

            if path == "/api/demo/scenario":
                data = self._parse_json_dict(max_bytes=65536)
                if data is None:
                    return
                try:
                    res = ctx.director.trigger(data.get("scenario", "reset"), target_device_id=data.get("device_id"))
                except ConnectionError as exc:
                    self._send_json(503, {"ok": False, "error": str(exc)})
                    return
                if res.get("ok"):
                    self._send_json(200, res)
                else:
                    self._send_json(404 if res.get("error") == "unknown_device" else 400, res)
                return

            self._send_json(404, {"error": "not_found"})

        def do_DELETE(self):
            parsed = urlparse(self.path)
            path = parsed.path
            if path.startswith("/api/visits/"):
                vid = sanitize_filename_token(path[len("/api/visits/") :].strip("/"), fallback="")
                ok, reason = ctx.store.delete_visit(vid, allow_demo=False)
                self._send_json(200 if ok else 400, {"ok": ok, "reason": reason, "visit_id": vid})
                return
            self._send_json(404, {"error": "not_found"})

    return Handler


def create_server(
    host="127.0.0.1",
    port=8096,
    db_path=None,
    broker="127.0.0.1",
    mqtt_port=1883,
    extra_brokers=None,
    enable_mqtt=True,
    public_url="",
    seed_demo=True,
):
    db_file = db_path or os.path.join(SERVER_DIR, "geo_pet.db")
    store = GeoPetStore(db_file)
    bridge = GeoPetMQTTBridge(
        store,
        broker=broker,
        port=mqtt_port,
        extra_brokers=extra_brokers,
        enable_mqtt=enable_mqtt,
    )
    director = GeoPetDemoDirector(store, bridge=bridge)
    if seed_demo:
        store.seed_initial_data()
        director.seed_demo_pet(force_reset=False)
    bridge.start()

    ctx = _AppContext(store, bridge, director, public_url=public_url)
    httpd = ThreadingHTTPServer((host, int(port)), _make_handler(ctx))
    httpd.ctx = ctx
    return httpd


def main():
    parser = argparse.ArgumentParser(description="现世拓麻歌子云端 HTTPS/MQTT 服务")
    parser.add_argument("--host", default="127.0.0.1")
    parser.add_argument("--port", type=int, default=8096)
    parser.add_argument("--db", default=os.path.join(SERVER_DIR, "geo_pet.db"))
    parser.add_argument("--broker", default="127.0.0.1")
    parser.add_argument("--mqtt-port", type=int, default=1883)
    parser.add_argument("--extra-broker", action="append", default=[])
    parser.add_argument("--no-mqtt", action="store_true")
    parser.add_argument("--public-url", default="")
    parser.add_argument("--seed-demo", action="store_true")
    args = parser.parse_args()

    httpd = create_server(
        host=args.host,
        port=args.port,
        db_path=args.db,
        broker=args.broker,
        mqtt_port=args.mqtt_port,
        extra_brokers=args.extra_broker,
        enable_mqtt=(not args.no_mqtt),
        public_url=args.public_url,
        seed_demo=args.seed_demo,
    )
    print(f"[GEO-PET] Server listening on http://{args.host}:{args.port} (public={args.public_url or 'local'})")
    try:
        httpd.serve_forever()
    except KeyboardInterrupt:
        pass
    finally:
        httpd.server_close()
        httpd.ctx.bridge.stop()
        httpd.ctx.store.close()


if __name__ == "__main__":
    main()
