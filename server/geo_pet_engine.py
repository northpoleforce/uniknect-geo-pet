# geo_pet_engine.py - 现世拓麻歌子云端数据引擎（SQLite WAL + 8kHz WAV 规范化/波形提取 + 跨城串门与 BLE 擦肩库）

import csv
import io
import json
import math
import os
import re
import sqlite3
import struct
import sys
import threading
import time
import uuid
import wave

SERVER_DIR = os.path.dirname(os.path.abspath(__file__))
ROOT_DIR = os.path.abspath(os.path.join(SERVER_DIR, ".."))
MP_GP_DIR = os.path.join(ROOT_DIR, "micropython", "geo_pet")
for _p in (SERVER_DIR, MP_GP_DIR):
    if _p not in sys.path:
        sys.path.insert(0, _p)

import gp_ble_pass
import gp_config
import gp_geo

SAFE_ID_RE = re.compile(r"[^A-Za-z0-9._-]")

FRIEND_DIRECTORY = (
    {
        "pet_id": "friend_pet_bj",
        "pet_name": "京城糖球",
        "pet_ascii_name": "Tangqiu",
        "owner_name": "中关村极客",
        "city_code": "BJ",
        "city_name": "北京",
        "landmark": "故宫角楼·中关村",
        "level": 5,
        "stage_cn": "环游旅猫",
        "snack": "冰糖葫芦鱼饼",
        "ble_addr": "a4:3c:18:72:09:b1",
        "motif": "palace",
        "greeting": "北京今天秋高气爽，给你寄来冰糖葫芦鱼饼和角楼的风铃声！",
    },
    {
        "pet_id": "friend_pet_cd",
        "pet_name": "滚滚笋包",
        "pet_ascii_name": "Sunbao",
        "owner_name": "宽窄茶馆主",
        "city_code": "CD",
        "city_name": "成都",
        "landmark": "宽窄巷子·熊猫基地",
        "level": 6,
        "stage_cn": "环游旅猫",
        "snack": "竹笋钵钵鱼",
        "ble_addr": "c8:91:4e:20:3d:5a",
        "motif": "bamboo",
        "greeting": "成都下午茶时间到啦，捎上竹笋钵钵鱼来你掌机串门打个招呼！",
    },
    {
        "pet_id": "friend_pet_hz",
        "pet_name": "龙井茶团",
        "pet_ascii_name": "Longjing",
        "owner_name": "西湖骑行客",
        "city_code": "HZ",
        "city_name": "杭州",
        "landmark": "西湖断桥·钱塘江",
        "level": 4,
        "stage_cn": "像素幼猫",
        "snack": "龙井茶酥",
        "ble_addr": "b2:6f:11:a9:84:22",
        "motif": "lake",
        "greeting": "刚骑完西湖苏堤，捎一盒龙井茶酥和一段湖畔语音明信片！",
    },
    {
        "pet_id": "friend_pet_sz",
        "pet_name": "湾区电波",
        "pet_ascii_name": "Baywave",
        "owner_name": "南山硬件匠",
        "city_code": "SZ",
        "city_name": "深圳",
        "landmark": "深圳湾·南山科技园",
        "level": 5,
        "stage_cn": "环游旅猫",
        "snack": "椰子鸡肉干",
        "ble_addr": "d0:4a:7b:55:19:e4",
        "motif": "bay",
        "greeting": "深圳湾晚风很舒服，给你的拓麻歌子送来椰子鸡肉干！",
    },
)

FRIEND_BY_ID = {f["pet_id"]: f for f in FRIEND_DIRECTORY}


def sanitize_filename_token(token, fallback="postcard"):
    cleaned = SAFE_ID_RE.sub("", str(token or "")).strip("._-")
    return cleaned[:48] or fallback


def _read_pcm(wav_bytes):
    """Read a complete PCM frame sequence, rejecting short or misaligned data."""
    if (not wav_bytes or len(wav_bytes) < 44 or wav_bytes[:4] != b"RIFF" or wav_bytes[8:12] != b"WAVE"
            or struct.unpack_from("<I", wav_bytes, 4)[0] != len(wav_bytes) - 8):
        raise ValueError("invalid_wav_header")
    try:
        with wave.open(io.BytesIO(wav_bytes), "rb") as wf:
            ch, sw, sr, nframes = wf.getparams()[:4]
            if sr <= 0 or ch <= 0 or nframes <= 0:
                raise ValueError("empty_wav_frames")
            # wave rounds nframes down. Ask for an extra frame to detect a dangling byte.
            raw = wf.readframes(nframes + 1)
    except (wave.Error, EOFError, struct.error) as exc:
        raise ValueError("invalid_wav") from exc
    if len(raw) != nframes * ch * sw:
        raise ValueError("truncated_wav")
    return sr, ch, sw, raw


def _pcm_samples_mono(sr, ch, sw, raw):
    if sw == 2:
        total = len(raw) // 2
        ints = struct.unpack("<" + str(total) + "h", raw[: total * 2])
        scale = 32768.0
    elif sw == 1:
        ints = [(b - 128) for b in raw]
        scale = 128.0
    elif sw == 4:
        total = len(raw) // 4
        ints = struct.unpack("<" + str(total) + "i", raw[: total * 4])
        scale = 2147483648.0
    else:
        raise ValueError(f"unsupported_sampwidth_{sw}")

    if ch == 1:
        mono = [x / scale for x in ints]
    else:
        mono = []
        for i in range(0, len(ints) - ch + 1, ch):
            s = 0.0
            for c in range(ch):
                s += ints[i + c]
            mono.append((s / ch) / scale)
    return sr, mono


def _resample_linear(samples, src_sr, dst_sr=8000):
    if src_sr == dst_sr or not samples:
        return samples
    n_src = len(samples)
    n_dst = max(1, int(round(n_src * (float(dst_sr) / float(src_sr)))))
    ratio = float(n_src - 1) / float(max(1, n_dst - 1))
    out = [0.0] * n_dst
    for i in range(n_dst):
        pos = i * ratio
        idx = int(pos)
        frac = pos - idx
        if idx + 1 < n_src:
            out[i] = samples[idx] * (1.0 - frac) + samples[idx + 1] * frac
        else:
            out[i] = samples[-1]
    return out


def _wrap_pcm16(raw, sr=8000):
    buf = io.BytesIO()
    with wave.open(buf, "wb") as wf:
        wf.setparams((1, 2, sr, 0, "NONE", ""))
        wf.writeframes(raw)
    return buf.getvalue()


def _encode_wav_8k_mono(samples, sr=8000):
    clipped = [max(-32768, min(32767, int(round(x * 32768.0)))) for x in samples]
    return _wrap_pcm16(struct.pack("<" + str(len(clipped)) + "h", *clipped), sr)


def extract_waveform_bars(wav_bytes, num_bars=32):
    try:
        _, mono = _pcm_samples_mono(*_read_pcm(wav_bytes))
    except Exception:
        return [18] * num_bars
    if not mono:
        return [12] * num_bars
    step = max(1, len(mono) // num_bars)
    rms_vals = []
    for i in range(num_bars):
        seg = mono[i * step : min(len(mono), (i + 1) * step)]
        if not seg:
            rms_vals.append(0.0)
            continue
        acc = sum(x * x for x in seg) / len(seg)
        rms_vals.append(math.sqrt(acc))
    peak = max(rms_vals) if rms_vals else 0.0
    if peak < 1e-6:
        return [10] * num_bars
    return [max(8, min(100, int(round((v / peak) * 96.0 + 4.0)))) for v in rms_vals]


def normalize_wav_to_8k_mono(wav_bytes, max_duration_s=15.0):
    """规范化任意 PCM WAV 为 EC200U 原生可播的 8kHz / 16-bit / Mono WAV，并提取波形与时长。"""
    sr, ch, sw, pcm = _read_pcm(wav_bytes)
    pcm = pcm[:int(sr * max_duration_s) * ch * sw]
    # Always write a canonical 44-byte header. In particular, long LIST/JUNK
    # chunks would push the data header past the MCU's small read buffer.
    if (sr, ch, sw) == (8000, 1, 2):
        out_bytes = _wrap_pcm16(pcm)
    else:
        _, mono = _pcm_samples_mono(sr, ch, sw, pcm)
        mono_8k = _resample_linear(mono, sr, 8000)[:int(max_duration_s * 8000)]
        out_bytes = _encode_wav_8k_mono(mono_8k)
    frames = (len(out_bytes) - 44) // 2
    if frames < 400:
        raise ValueError("wav_too_short")
    dur_s = round(frames / 8000.0, 2)
    bars = extract_waveform_bars(out_bytes, 32)
    return out_bytes, dur_s, bars


def synthesize_voice_postcard_wav(motif="palace", duration_s=3.6):
    """合成柔和悦耳的 8kHz/16-bit/Mono 跨城语音明信片风铃音频（零外部依赖，真机喇叭直接可播）。"""
    sr = 8000
    n = max(8000, min(15 * sr, int(sr * float(duration_s))))
    scales = {
        "palace": (523.25, 587.33, 659.25, 783.99, 880.0, 659.25),
        "bamboo": (440.0, 493.88, 587.33, 659.25, 783.99, 587.33),
        "lake": (392.0, 440.0, 523.25, 659.25, 587.33, 523.25),
        "bay": (587.33, 659.25, 783.99, 987.77, 880.0, 783.99),
        "streetpass": (659.25, 783.99, 1046.5, 1318.5, 1046.5, 783.99),
    }
    notes = scales.get(str(motif or "palace"), scales["palace"])
    step_s = float(duration_s) / len(notes)
    samples = [0.0] * n
    for i in range(n):
        t = i / float(sr)
        n_idx = min(len(notes) - 1, int(t / step_s))
        local_t = t - (n_idx * step_s)
        freq = notes[n_idx]
        attack = min(1.0, local_t / 0.03)
        decay = math.exp(-local_t * 3.8)
        env = attack * decay
        tone = (
            0.55 * math.sin(2.0 * math.pi * freq * t)
            + 0.22 * math.sin(2.0 * math.pi * (freq * 2.0) * t)
            + 0.08 * math.sin(2.0 * math.pi * (freq * 0.5) * t)
        )
        # 结尾平滑淡出
        fade_out = min(1.0, max(0.0, (float(duration_s) - t) / 0.15))
        samples[i] = tone * env * fade_out * 0.72
    wav_bytes = _encode_wav_8k_mono(samples, sr=sr)
    bars = extract_waveform_bars(wav_bytes, 32)
    return wav_bytes, round(n / float(sr), 2), bars


HARDWARE_FLAGS = (
    "has_joystick", "ble_scanner_available", "has_lbs", "gnss_started",
    "env_simulated", "mqtt_tls",
)


class GeoPetStore:
    """线程安全的 SQLite WAL 现世拓麻歌子云端存储引擎。"""

    def __init__(self, db_path):
        self.db_path = os.path.abspath(db_path)
        self.audio_dir = os.path.join(os.path.dirname(self.db_path), "geo_pet_audio")
        os.makedirs(self.audio_dir, exist_ok=True)
        self._lock = threading.RLock()
        self._conn = sqlite3.connect(self.db_path, check_same_thread=False)
        self._conn.row_factory = sqlite3.Row
        with self._lock:
            self._conn.execute("PRAGMA journal_mode=WAL;")
            self._conn.execute("PRAGMA synchronous=NORMAL;")
            self._init_schema()

    def close(self):
        with self._lock:
            try:
                self._conn.close()
            except Exception:
                pass

    def _init_schema(self):
        self._conn.executescript(
            """
            CREATE TABLE IF NOT EXISTS pets (
                device_id TEXT PRIMARY KEY,
                pet_name TEXT NOT NULL DEFAULT '糯米团',
                pet_ascii_name TEXT NOT NULL DEFAULT 'Mochi',
                owner_name TEXT NOT NULL DEFAULT 'UniKnect掌机主',
                is_demo INTEGER NOT NULL DEFAULT 0,
                state TEXT NOT NULL DEFAULT 'AWAKE',
                ui_tab INTEGER NOT NULL DEFAULT 0,
                ui_sel INTEGER NOT NULL DEFAULT 0,
                status_ascii TEXT NOT NULL DEFAULT 'READY',
                last_speech TEXT NOT NULL DEFAULT '',
                note TEXT NOT NULL DEFAULT '',
                hunger INTEGER NOT NULL DEFAULT 82,
                mood INTEGER NOT NULL DEFAULT 86,
                energy INTEGER NOT NULL DEFAULT 84,
                intimacy INTEGER NOT NULL DEFAULT 36,
                xp INTEGER NOT NULL DEFAULT 68,
                level INTEGER NOT NULL DEFAULT 2,
                stage_code TEXT NOT NULL DEFAULT 'KITTEN',
                stage_cn TEXT NOT NULL DEFAULT '像素幼猫',
                total_steps INTEGER NOT NULL DEFAULT 0,
                daily_steps INTEGER NOT NULL DEFAULT 0,
                current_city TEXT NOT NULL DEFAULT 'SH',
                current_city_name TEXT NOT NULL DEFAULT '上海',
                current_landmark TEXT NOT NULL DEFAULT '陆家嘴·张江科学城',
                unlocked_cities_json TEXT NOT NULL DEFAULT '["SH"]',
                snacks_json TEXT NOT NULL DEFAULT '{}',
                streetpass_count INTEGER NOT NULL DEFAULT 0,
                visits_sent INTEGER NOT NULL DEFAULT 0,
                visits_received INTEGER NOT NULL DEFAULT 0,
                temp_c REAL NOT NULL DEFAULT 24.5,
                humi_pct REAL NOT NULL DEFAULT 52.0,
                light_v REAL NOT NULL DEFAULT 1.05,
                light_lux INTEGER NOT NULL DEFAULT 420,
                light_label TEXT NOT NULL DEFAULT '自然光',
                light_code TEXT NOT NULL DEFAULT 'BRIGHT',
                is_dark INTEGER NOT NULL DEFAULT 0,
                acc_g REAL NOT NULL DEFAULT 1.0,
                has_aht20 INTEGER NOT NULL DEFAULT 1,
                has_imu INTEGER NOT NULL DEFAULT 1,
                lat REAL NOT NULL DEFAULT 31.204620,
                lon REAL NOT NULL DEFAULT 121.587610,
                gcj_lat REAL NOT NULL DEFAULT 31.202700,
                gcj_lon REAL NOT NULL DEFAULT 121.592000,
                loc_source TEXT NOT NULL DEFAULT 'home_fallback',
                satellites INTEGER NOT NULL DEFAULT 0,
                ble_ready INTEGER NOT NULL DEFAULT 0,
                ble_addr TEXT NOT NULL DEFAULT '',
                ble_mode TEXT NOT NULL DEFAULT 'ADV_GATT_SERVER',
                ble_adv_hex TEXT NOT NULL DEFAULT '',
                net_online INTEGER NOT NULL DEFAULT 1,
                mqtt_online INTEGER NOT NULL DEFAULT 1,
                active_broker TEXT NOT NULL DEFAULT '',
                ip_addr TEXT NOT NULL DEFAULT '',
                rsrp INTEGER,
                csq INTEGER,
                sinr REAL,
                audio_available INTEGER NOT NULL DEFAULT 1,
                lcd_available INTEGER NOT NULL DEFAULT 1,
                media TEXT NOT NULL DEFAULT 'UFS',
                media_free_bytes INTEGER NOT NULL DEFAULT 0,
                mem_free_bytes INTEGER NOT NULL DEFAULT 0,
                thresholds_json TEXT NOT NULL DEFAULT '{}',
                fw_version TEXT NOT NULL DEFAULT '1.0.0',
                last_seen_ts INTEGER NOT NULL DEFAULT 0,
                updated_at INTEGER NOT NULL DEFAULT 0
            );

            CREATE TABLE IF NOT EXISTS city_unlocks (
                id INTEGER PRIMARY KEY AUTOINCREMENT,
                device_id TEXT NOT NULL,
                city_code TEXT NOT NULL,
                city_name TEXT NOT NULL,
                dex_pet TEXT NOT NULL,
                snack TEXT NOT NULL,
                landmark TEXT NOT NULL,
                rarity TEXT NOT NULL DEFAULT 'SR',
                lat REAL NOT NULL,
                lon REAL NOT NULL,
                loc_source TEXT NOT NULL DEFAULT 'gnss_live',
                unlocked_ts INTEGER NOT NULL,
                UNIQUE(device_id, city_code)
            );

            CREATE TABLE IF NOT EXISTS visits (
                visit_id TEXT PRIMARY KEY,
                from_pet_id TEXT NOT NULL,
                from_pet_name TEXT NOT NULL,
                to_pet_id TEXT NOT NULL,
                to_pet_name TEXT NOT NULL,
                from_city TEXT NOT NULL,
                from_city_name TEXT NOT NULL,
                to_city TEXT NOT NULL,
                to_city_name TEXT NOT NULL,
                message_text TEXT NOT NULL,
                gift_snack TEXT NOT NULL DEFAULT '',
                temp_c REAL NOT NULL DEFAULT 24.0,
                humi_pct REAL NOT NULL DEFAULT 50.0,
                lat REAL NOT NULL DEFAULT 31.230416,
                lon REAL NOT NULL DEFAULT 121.473701,
                duration_s REAL NOT NULL DEFAULT 3.5,
                audio_bytes INTEGER NOT NULL DEFAULT 0,
                audio_path TEXT NOT NULL DEFAULT '',
                waveform_json TEXT NOT NULL DEFAULT '[]',
                play_count INTEGER NOT NULL DEFAULT 0,
                status TEXT NOT NULL DEFAULT 'DELIVERED',
                is_demo INTEGER NOT NULL DEFAULT 0,
                created_ts INTEGER NOT NULL
            );

            CREATE TABLE IF NOT EXISTS streetpass_logs (
                pass_id TEXT PRIMARY KEY,
                device_id TEXT NOT NULL,
                peer_id TEXT NOT NULL,
                peer_name TEXT NOT NULL,
                peer_ble_addr TEXT NOT NULL DEFAULT '',
                peer_city TEXT NOT NULL DEFAULT 'SH',
                peer_city_name TEXT NOT NULL DEFAULT '上海',
                peer_level INTEGER NOT NULL DEFAULT 1,
                rssi INTEGER NOT NULL DEFAULT -58,
                exchanged_gift TEXT NOT NULL DEFAULT '',
                via TEXT NOT NULL DEFAULT 'ble_gatt',
                adv_hex TEXT NOT NULL DEFAULT '',
                created_ts INTEGER NOT NULL
            );

            CREATE TABLE IF NOT EXISTS telemetry_history (
                id INTEGER PRIMARY KEY AUTOINCREMENT,
                device_id TEXT NOT NULL,
                temp_c REAL NOT NULL,
                humi_pct REAL NOT NULL,
                light_v REAL NOT NULL,
                light_lux INTEGER NOT NULL,
                acc_g REAL NOT NULL,
                daily_steps INTEGER NOT NULL,
                mood INTEGER NOT NULL,
                energy INTEGER NOT NULL,
                state TEXT NOT NULL,
                rsrp INTEGER,
                ts INTEGER NOT NULL
            );

            CREATE TABLE IF NOT EXISTS events (
                id INTEGER PRIMARY KEY AUTOINCREMENT,
                device_id TEXT NOT NULL,
                ev_type TEXT NOT NULL,
                summary TEXT NOT NULL,
                detail_json TEXT NOT NULL DEFAULT '{}',
                created_ts INTEGER NOT NULL
            );

            CREATE TABLE IF NOT EXISTS commands (
                id INTEGER PRIMARY KEY AUTOINCREMENT,
                device_id TEXT NOT NULL,
                action TEXT NOT NULL,
                payload_json TEXT NOT NULL DEFAULT '{}',
                delivered_brokers TEXT NOT NULL DEFAULT '',
                created_ts INTEGER NOT NULL
            );
            """
        )
        columns = {row["name"] for row in self._conn.execute("PRAGMA table_info(pets)")}
        if "hardware_json" not in columns:
            self._conn.execute("ALTER TABLE pets ADD COLUMN hardware_json TEXT NOT NULL DEFAULT '{}'")
        self._conn.commit()

    def touch_pet(self, device_id):
        # Heartbeats are not complete sensor snapshots. Keep the last real
        # measurements and don't add a synthetic history entry.
        with self._lock:
            self._conn.execute(
                "UPDATE pets SET last_seen_ts=? WHERE device_id=? AND is_demo=0",
                (int(time.time()), device_id),
            )
            self._conn.commit()

    def _row_to_pet(self, row):
        if row is None:
            return None
        d = dict(row)
        d["is_demo"] = bool(d.get("is_demo"))
        d["is_dark"] = bool(d.get("is_dark"))
        d["has_aht20"] = bool(d.get("has_aht20"))
        d["has_imu"] = bool(d.get("has_imu"))
        d["ble_ready"] = bool(d.get("ble_ready"))
        d["net_online"] = bool(d.get("net_online"))
        d["mqtt_online"] = bool(d.get("mqtt_online"))
        d["audio_available"] = bool(d.get("audio_available"))
        d["lcd_available"] = bool(d.get("lcd_available"))
        for jk, dk, default in (
            ("unlocked_cities_json", "unlocked_cities", ["SH"]),
            ("snacks_json", "snacks", {}),
            ("thresholds_json", "thresholds", {}),
            ("hardware_json", "hardware", {}),
        ):
            try:
                d[dk] = json.loads(d.pop(jk, "") or json.dumps(default))
            except Exception:
                d[dk] = default
        hardware = d.pop("hardware")
        for key in HARDWARE_FLAGS + ("location_age_s",):
            d[key] = hardware.get(key) if isinstance(hardware, dict) else None
        if d["is_demo"]:
            # Older demo rows advertised a fictitious GNSS fix. Keep travel
            # mode and never expose seeded sensor values as hardware data.
            if d["loc_source"] != "virtual_travel":
                d["loc_source"] = "home_fallback"
            d.update(satellites=0, env_simulated=True, gnss_started=False, mqtt_tls=False)
        d["ui_tab_name"] = gp_config.TAB_NAMES[d["ui_tab"] % len(gp_config.TAB_NAMES)]
        now = int(time.time())
        d["online"] = True if d["is_demo"] else ((now - int(d.get("last_seen_ts") or 0)) <= 90)
        return d

    def upsert_pet_state(self, device_id, payload, is_demo=False, record_history=True):
        did = str(device_id or payload.get("device_id") or "geo_pet_01").strip()[:48]
        now = int(time.time())
        lat = float(payload.get("lat", 31.204620))
        lon = float(payload.get("lon", 121.587610))
        glat, glon = gp_geo.wgs84_to_gcj02(lat, lon)
        cur_code = str(payload.get("current_city") or "SH").upper()
        cur_city = gp_geo.get_city_by_code(cur_code) or gp_geo.get_city_by_code("SH")
        unlocked = payload.get("unlocked_cities")
        if not isinstance(unlocked, list) or not unlocked:
            unlocked = [cur_city["code"]]
        snacks = payload.get("snacks")
        if not isinstance(snacks, dict):
            snacks = {}
        thresholds = payload.get("thresholds")
        if not isinstance(thresholds, dict):
            thresholds = {
                "hot_temp_c": gp_config.DEFAULT_CONFIG["hot_temp_c"],
                "cold_temp_c": gp_config.DEFAULT_CONFIG["cold_temp_c"],
                "humid_pct_hi": gp_config.DEFAULT_CONFIG["humid_pct_hi"],
                "dark_sleep_v": gp_config.DEFAULT_CONFIG["dark_sleep_v"],
                "speaker_volume": gp_config.DEFAULT_CONFIG["speaker_volume"],
            }
        xp = int(payload.get("xp", 68))
        lv, st_code, st_cn = gp_config.evolution_for_xp(xp)
        raw_acc = payload.get("acc_g", 1.0)
        if isinstance(raw_acc, (list, tuple)) and len(raw_acc) >= 3:
            try:
                acc_mag = math.sqrt(float(raw_acc[0]) ** 2 + float(raw_acc[1]) ** 2 + float(raw_acc[2]) ** 2)
            except Exception:
                acc_mag = 1.0
        else:
            try:
                acc_mag = float(raw_acc)
            except Exception:
                acc_mag = 1.0
        hardware = {k: bool(payload[k]) for k in HARDWARE_FLAGS if isinstance(payload.get(k), (bool, int))}
        if isinstance(payload.get("location_age_s"), int):
            hardware["location_age_s"] = max(0, payload["location_age_s"])
        ble_adv = str(payload.get("ble_adv_hex") or "")
        if is_demo:
            payload = dict(payload, level=lv, stage_code=st_code, stage_cn=st_cn)
            stage_index = next(i for i, stage in enumerate(gp_config.EVO_STAGES) if stage[1] == st_code)
            ble_adv = gp_ble_pass.build_streetpass_adv_hex(
                did, payload.get("pet_ascii_name", "Mochi"), lv,
                payload.get("state", "AWAKE"), cur_city["code"], stage_index,
            )

        with self._lock:
            self._conn.execute(
                """
                INSERT INTO pets (
                    device_id, pet_name, pet_ascii_name, owner_name, is_demo,
                    state, ui_tab, ui_sel, status_ascii, last_speech, note,
                    hunger, mood, energy, intimacy, xp, level, stage_code, stage_cn,
                    total_steps, daily_steps, current_city, current_city_name, current_landmark,
                    unlocked_cities_json, snacks_json, streetpass_count, visits_sent, visits_received,
                    temp_c, humi_pct, light_v, light_lux, light_label, light_code, is_dark, acc_g,
                    has_aht20, has_imu, lat, lon, gcj_lat, gcj_lon, loc_source, satellites,
                    ble_ready, ble_addr, ble_mode, ble_adv_hex,
                    net_online, mqtt_online, active_broker, ip_addr, rsrp, csq, sinr,
                    audio_available, lcd_available, media, media_free_bytes, mem_free_bytes,
                    thresholds_json, fw_version, last_seen_ts, updated_at, hardware_json
                ) VALUES (
                    ?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?
                )
                ON CONFLICT(device_id) DO UPDATE SET
                    pet_name=excluded.pet_name,
                    pet_ascii_name=excluded.pet_ascii_name,
                    owner_name=excluded.owner_name,
                    is_demo=excluded.is_demo,
                    state=excluded.state,
                    ui_tab=excluded.ui_tab,
                    ui_sel=excluded.ui_sel,
                    status_ascii=excluded.status_ascii,
                    last_speech=excluded.last_speech,
                    note=excluded.note,
                    hunger=excluded.hunger,
                    mood=excluded.mood,
                    energy=excluded.energy,
                    intimacy=excluded.intimacy,
                    xp=excluded.xp,
                    level=excluded.level,
                    stage_code=excluded.stage_code,
                    stage_cn=excluded.stage_cn,
                    total_steps=excluded.total_steps,
                    daily_steps=excluded.daily_steps,
                    current_city=excluded.current_city,
                    current_city_name=excluded.current_city_name,
                    current_landmark=excluded.current_landmark,
                    unlocked_cities_json=excluded.unlocked_cities_json,
                    snacks_json=excluded.snacks_json,
                    streetpass_count=excluded.streetpass_count,
                    visits_sent=excluded.visits_sent,
                    visits_received=excluded.visits_received,
                    temp_c=excluded.temp_c,
                    humi_pct=excluded.humi_pct,
                    light_v=excluded.light_v,
                    light_lux=excluded.light_lux,
                    light_label=excluded.light_label,
                    light_code=excluded.light_code,
                    is_dark=excluded.is_dark,
                    acc_g=excluded.acc_g,
                    has_aht20=excluded.has_aht20,
                    has_imu=excluded.has_imu,
                    lat=excluded.lat,
                    lon=excluded.lon,
                    gcj_lat=excluded.gcj_lat,
                    gcj_lon=excluded.gcj_lon,
                    loc_source=excluded.loc_source,
                    satellites=excluded.satellites,
                    ble_ready=excluded.ble_ready,
                    ble_addr=excluded.ble_addr,
                    ble_mode=excluded.ble_mode,
                    ble_adv_hex=excluded.ble_adv_hex,
                    net_online=excluded.net_online,
                    mqtt_online=excluded.mqtt_online,
                    active_broker=excluded.active_broker,
                    ip_addr=excluded.ip_addr,
                    rsrp=excluded.rsrp,
                    csq=excluded.csq,
                    sinr=excluded.sinr,
                    audio_available=excluded.audio_available,
                    lcd_available=excluded.lcd_available,
                    media=excluded.media,
                    media_free_bytes=excluded.media_free_bytes,
                    mem_free_bytes=excluded.mem_free_bytes,
                    thresholds_json=excluded.thresholds_json,
                    fw_version=excluded.fw_version,
                    last_seen_ts=excluded.last_seen_ts,
                    updated_at=excluded.updated_at,
                    hardware_json=excluded.hardware_json
                """,
                (
                    did,
                    str(payload.get("pet_name") or "糯米团")[:32],
                    str(payload.get("pet_ascii_name") or "Mochi")[:24],
                    str(payload.get("owner_name") or "UniKnect掌机主")[:32],
                    1 if is_demo else 0,
                    str(payload.get("state") or "AWAKE")[:24],
                    int(payload.get("ui_tab", 0)),
                    int(payload.get("ui_sel", 0)),
                    str(payload.get("status_ascii") or "READY")[:32],
                    str(payload.get("last_speech") or "")[:140],
                    str(payload.get("note") or "")[:140],
                    int(payload.get("hunger", 82)),
                    int(payload.get("mood", 86)),
                    int(payload.get("energy", 84)),
                    int(payload.get("intimacy", 36)),
                    xp,
                    int(payload.get("level", lv)),
                    str(payload.get("stage_code") or st_code),
                    str(payload.get("stage_cn") or st_cn),
                    int(payload.get("total_steps", 0)),
                    int(payload.get("daily_steps", 0)),
                    cur_city["code"],
                    str(payload.get("current_city_name") or cur_city["name"]),
                    str(payload.get("current_landmark") or cur_city["landmark"]),
                    json.dumps(unlocked, ensure_ascii=False),
                    json.dumps(snacks, ensure_ascii=False),
                    int(payload.get("streetpass_count", 0)),
                    int(payload.get("visits_sent", 0)),
                    int(payload.get("visits_received", 0)),
                    round(float(payload.get("temp_c", 24.5)), 2),
                    round(float(payload.get("humi_pct", 52.0)), 2),
                    round(float(payload.get("light_v", 1.05)), 3),
                    int(payload.get("light_lux", 420)),
                    str(payload.get("light_label") or "自然光")[:24],
                    str(payload.get("light_code") or "BRIGHT")[:16],
                    1 if payload.get("is_dark") else 0,
                    round(acc_mag, 3),
                    1 if payload.get("has_aht20", True) else 0,
                    1 if payload.get("has_imu", True) else 0,
                    round(lat, 6),
                    round(lon, 6),
                    glat,
                    glon,
                    str(payload.get("loc_source") or "home_fallback")[:24],
                    int(payload.get("satellites", 0)),
                    1 if payload.get("ble_ready", is_demo) else 0,
                    str(payload.get("ble_addr") or "")[:32],
                    str(payload.get("ble_mode") or "")[:24],
                    ble_adv[:80],
                    1 if payload.get("net_online", is_demo) else 0,
                    1 if payload.get("mqtt_online", is_demo) else 0,
                    str(payload.get("active_broker") or "")[:64],
                    str(payload.get("ip_addr") or "")[:32],
                    payload.get("rsrp"),
                    payload.get("csq"),
                    payload.get("sinr"),
                    1 if payload.get("audio_available", is_demo) else 0,
                    1 if payload.get("lcd_available", is_demo) else 0,
                    str(payload.get("media") or "UFS")[:16],
                    int(payload.get("media_free_bytes", 0)),
                    int(payload.get("mem_free_bytes", 0)),
                    json.dumps(thresholds, ensure_ascii=False),
                    str(payload.get("fw_version") or "")[:16],
                    now,
                    now,
                    json.dumps(hardware),
                ),
            )
            for code in unlocked:
                c = gp_geo.get_city_by_code(code)
                if c:
                    self._conn.execute(
                        """
                        INSERT OR IGNORE INTO city_unlocks
                        (device_id, city_code, city_name, dex_pet, snack, landmark, rarity, lat, lon, loc_source, unlocked_ts)
                        VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?)
                        """,
                        (
                            did,
                            c["code"],
                            c["name"],
                            c["dex_pet"],
                            c["snack"],
                            c["landmark"],
                            c["rarity"],
                            c["lat"],
                            c["lon"],
                            str(payload.get("loc_source") or "unknown"),
                            now,
                        ),
                    )
            if record_history:
                self._conn.execute(
                    """
                    INSERT INTO telemetry_history
                    (device_id, temp_c, humi_pct, light_v, light_lux, acc_g, daily_steps, mood, energy, state, rsrp, ts)
                    VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?)
                    """,
                    (
                        did,
                        round(float(payload.get("temp_c", 24.5)), 2),
                        round(float(payload.get("humi_pct", 52.0)), 2),
                        round(float(payload.get("light_v", 1.05)), 3),
                        int(payload.get("light_lux", 420)),
                        round(acc_mag, 3),
                        int(payload.get("daily_steps", 0)),
                        int(payload.get("mood", 86)),
                        int(payload.get("energy", 84)),
                        str(payload.get("state") or "AWAKE")[:24],
                        payload.get("rsrp"),
                        now,
                    ),
                )
                self._conn.execute(
                    """
                    DELETE FROM telemetry_history
                    WHERE device_id = ? AND id NOT IN (
                        SELECT id FROM telemetry_history WHERE device_id = ? ORDER BY id DESC LIMIT 180
                    )
                    """,
                    (did, did),
                )
            self._conn.commit()
        return self.get_pet(did)

    def get_pet(self, device_id):
        with self._lock:
            row = self._conn.execute("SELECT * FROM pets WHERE device_id = ?", (str(device_id),)).fetchone()
            return self._row_to_pet(row)

    def list_pets(self):
        with self._lock:
            rows = self._conn.execute("SELECT * FROM pets ORDER BY is_demo ASC, last_seen_ts DESC").fetchall()
            return [self._row_to_pet(r) for r in rows]

    def record_city_unlock(self, device_id, city_code, lat=None, lon=None, loc_source="gnss_live"):
        c = gp_geo.get_city_by_code(city_code)
        if not c:
            return None
        now = int(time.time())
        with self._lock:
            self._conn.execute(
                """
                INSERT OR IGNORE INTO city_unlocks
                (device_id, city_code, city_name, dex_pet, snack, landmark, rarity, lat, lon, loc_source, unlocked_ts)
                VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?)
                """,
                (
                    str(device_id),
                    c["code"],
                    c["name"],
                    c["dex_pet"],
                    c["snack"],
                    c["landmark"],
                    c["rarity"],
                    float(lat if lat is not None else c["lat"]),
                    float(lon if lon is not None else c["lon"]),
                    str(loc_source),
                    now,
                ),
            )
            self._conn.commit()
        return c

    def list_city_unlocks(self, device_id=None):
        with self._lock:
            if device_id:
                rows = self._conn.execute(
                    "SELECT * FROM city_unlocks WHERE device_id = ? ORDER BY unlocked_ts DESC", (str(device_id),)
                ).fetchall()
            else:
                rows = self._conn.execute("SELECT * FROM city_unlocks ORDER BY unlocked_ts DESC LIMIT 100").fetchall()
            return [dict(r) for r in rows]

    def create_visit(self, meta, wav_bytes=None, is_demo=False):
        vid = sanitize_filename_token(meta.get("visit_id") or ("vp_" + uuid.uuid4().hex[:10]), fallback="vp_post")
        from_id = str(meta.get("from_pet_id") or "geo_pet_01")[:48]
        to_id = str(meta.get("to_pet_id") or "friend_pet_bj")[:48]

        from_friend = FRIEND_BY_ID.get(from_id)
        to_friend = FRIEND_BY_ID.get(to_id)
        from_pet = self.get_pet(from_id)
        to_pet = self.get_pet(to_id)

        from_name = str(
            meta.get("from_pet_name")
            or (from_friend["pet_name"] if from_friend else (from_pet["pet_name"] if from_pet else "糯米团"))
        )[:32]
        to_name = str(
            meta.get("to_pet_name")
            or (to_friend["pet_name"] if to_friend else (to_pet["pet_name"] if to_pet else "远方好友"))
        )[:32]

        fc = gp_geo.get_city_by_code(
            meta.get("from_city")
            or (from_friend["city_code"] if from_friend else (from_pet["current_city"] if from_pet else "SH"))
        ) or gp_geo.get_city_by_code("SH")
        tc = gp_geo.get_city_by_code(
            meta.get("to_city")
            or (to_friend["city_code"] if to_friend else (to_pet["current_city"] if to_pet else "BJ"))
        ) or gp_geo.get_city_by_code("BJ")

        gift = str(meta.get("gift_snack") or fc["snack"])[:32]
        msg = str(meta.get("message_text") or f"从{fc['name']}带着{gift}来跨城串门啦！")[:180]

        if wav_bytes is not None:
            norm_wav, dur_s, bars = normalize_wav_to_8k_mono(wav_bytes)
        else:
            motif = str(meta.get("motif") or (from_friend["motif"] if from_friend else "palace"))
            norm_wav, dur_s, bars = synthesize_voice_postcard_wav(motif=motif, duration_s=float(meta.get("duration_s") or 3.6))

        audio_path = os.path.join(self.audio_dir, f"{vid}.wav")
        now = int(time.time())
        with self._lock:
            created = False
            try:
                with self._conn:
                    self._conn.execute(
                        """
                        INSERT INTO visits (
                            visit_id, from_pet_id, from_pet_name, to_pet_id, to_pet_name,
                            from_city, from_city_name, to_city, to_city_name,
                            message_text, gift_snack, temp_c, humi_pct, lat, lon,
                            duration_s, audio_bytes, audio_path, waveform_json, play_count,
                            status, is_demo, created_ts
                        ) VALUES (?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?)
                        """,
                        (
                            vid,
                            from_id,
                            from_name,
                            to_id,
                            to_name,
                            fc["code"],
                            str(meta.get("from_city_name") or fc["name"]),
                            tc["code"],
                            str(meta.get("to_city_name") or tc["name"]),
                            msg,
                            gift,
                            round(float(meta.get("temp_c", 24.2)), 1),
                            round(float(meta.get("humi_pct", 52.0)), 1),
                            round(float(meta.get("lat", fc["lat"])), 6),
                            round(float(meta.get("lon", fc["lon"])), 6),
                            dur_s,
                            len(norm_wav),
                            audio_path,
                            json.dumps(bars),
                            0,
                            str(meta.get("status") or "DELIVERED"),
                            1 if is_demo else 0,
                            now,
                        ),
                    )
                    with open(audio_path, "xb") as f:
                        created = True
                        if f.write(norm_wav) != len(norm_wav):
                            raise OSError("short audio write")
            except Exception:
                if created:
                    os.remove(audio_path)
                raise
        return self.get_visit(vid)

    def _row_to_visit(self, row):
        if row is None:
            return None
        d = dict(row)
        d["is_demo"] = bool(d.get("is_demo"))
        try:
            d["waveform"] = json.loads(d.pop("waveform_json", "[]") or "[]")
        except Exception:
            d["waveform"] = []
        d.pop("audio_path", None)
        d["audio_url"] = f"api/visits/{d['visit_id']}/audio.wav"
        return d

    def get_visit(self, visit_id):
        with self._lock:
            row = self._conn.execute("SELECT * FROM visits WHERE visit_id = ?", (str(visit_id),)).fetchone()
            return self._row_to_visit(row)

    def get_visit_audio_path(self, visit_id):
        vid = sanitize_filename_token(visit_id, fallback="")
        if not vid:
            return None
        with self._lock:
            row = self._conn.execute("SELECT audio_path FROM visits WHERE visit_id = ?", (vid,)).fetchone()
            if not row or not row["audio_path"]:
                return None
            p = row["audio_path"]
            return p if os.path.isfile(p) else None

    def increment_visit_play(self, visit_id):
        with self._lock:
            self._conn.execute("UPDATE visits SET play_count = play_count + 1 WHERE visit_id = ?", (str(visit_id),))
            self._conn.commit()
        return self.get_visit(visit_id)

    def list_visits(self, limit=40):
        with self._lock:
            rows = self._conn.execute("SELECT * FROM visits ORDER BY created_ts DESC LIMIT ?", (int(limit),)).fetchall()
            return [self._row_to_visit(r) for r in rows]

    def delete_visit(self, visit_id, allow_demo=False):
        with self._lock:
            row = self._conn.execute("SELECT audio_path, is_demo FROM visits WHERE visit_id = ?", (str(visit_id),)).fetchone()
            if not row:
                return False, "not_found"
            if row["is_demo"] and not allow_demo:
                return False, "demo_protected"
            p = row["audio_path"]
            self._conn.execute("DELETE FROM visits WHERE visit_id = ?", (str(visit_id),))
            self._conn.commit()
            if p and os.path.isfile(p):
                try:
                    os.remove(p)
                except Exception:
                    pass
            return True, "deleted"

    def record_streetpass(self, device_id, peer):
        pid = "sp_" + uuid.uuid4().hex[:10]
        now = int(time.time())
        city_code = str(peer.get("peer_city") or "SH").upper()
        city = gp_geo.get_city_by_code(city_code) or gp_geo.get_city_by_code("SH")
        rec = {
            "pass_id": pid,
            "device_id": str(device_id),
            "peer_id": str(peer.get("peer_id") or "ble_peer")[:48],
            "peer_name": str(peer.get("peer_name") or "路过萌宠")[:32],
            "peer_ble_addr": str(peer.get("peer_ble_addr") or "")[:32],
            "peer_city": city["code"],
            "peer_city_name": str(peer.get("peer_city_name") or city["name"]),
            "peer_level": int(peer.get("peer_level", 1)),
            "rssi": int(peer.get("rssi", -58)),
            "exchanged_gift": str(peer.get("exchanged_gift") or city["snack"])[:32],
            "via": str(peer.get("via") or "ble_gatt")[:24],
            "adv_hex": str(peer.get("adv_hex") or "")[:80],
            "created_ts": now,
        }
        with self._lock:
            self._conn.execute(
                """
                INSERT INTO streetpass_logs
                (pass_id, device_id, peer_id, peer_name, peer_ble_addr, peer_city, peer_city_name,
                 peer_level, rssi, exchanged_gift, via, adv_hex, created_ts)
                VALUES (?,?,?,?,?,?,?,?,?,?,?,?,?)
                """,
                (
                    rec["pass_id"],
                    rec["device_id"],
                    rec["peer_id"],
                    rec["peer_name"],
                    rec["peer_ble_addr"],
                    rec["peer_city"],
                    rec["peer_city_name"],
                    rec["peer_level"],
                    rec["rssi"],
                    rec["exchanged_gift"],
                    rec["via"],
                    rec["adv_hex"],
                    rec["created_ts"],
                ),
            )
            self._conn.commit()
        return rec

    def list_streetpass_logs(self, limit=40, device_id=None):
        with self._lock:
            if device_id:
                rows = self._conn.execute(
                    "SELECT * FROM streetpass_logs WHERE device_id=? ORDER BY created_ts DESC LIMIT ?",
                    (device_id, int(limit)),
                ).fetchall()
            else:
                rows = self._conn.execute(
                    "SELECT * FROM streetpass_logs ORDER BY created_ts DESC LIMIT ?", (int(limit),)
                ).fetchall()
            return [dict(r) for r in rows]

    def list_telemetry(self, device_id, limit=60):
        with self._lock:
            rows = self._conn.execute(
                """
                SELECT * FROM (
                    SELECT * FROM telemetry_history WHERE device_id = ? ORDER BY id DESC LIMIT ?
                ) sub ORDER BY id ASC
                """,
                (str(device_id), int(limit)),
            ).fetchall()
            return [dict(r) for r in rows]

    def record_event(self, device_id, ev_type, summary, detail=None):
        now = int(time.time())
        with self._lock:
            self._conn.execute(
                "INSERT INTO events (device_id, ev_type, summary, detail_json, created_ts) VALUES (?, ?, ?, ?, ?)",
                (str(device_id), str(ev_type)[:40], str(summary)[:220], json.dumps(detail or {}, ensure_ascii=False), now),
            )
            self._conn.commit()

    def list_events(self, limit=50):
        with self._lock:
            rows = self._conn.execute("SELECT * FROM events ORDER BY id DESC LIMIT ?", (int(limit),)).fetchall()
            out = []
            for r in rows:
                d = dict(r)
                try:
                    d["detail"] = json.loads(d.pop("detail_json", "{}") or "{}")
                except Exception:
                    d["detail"] = {}
                out.append(d)
            return out

    def record_command(self, device_id, action, payload, delivered_brokers=""):
        now = int(time.time())
        with self._lock:
            self._conn.execute(
                "INSERT INTO commands (device_id, action, payload_json, delivered_brokers, created_ts) VALUES (?, ?, ?, ?, ?)",
                (str(device_id), str(action)[:32], json.dumps(payload or {}, ensure_ascii=False), str(delivered_brokers), now),
            )
            self._conn.commit()

    def stats_summary(self):
        with self._lock:
            pets_total = self._conn.execute("SELECT COUNT(*) FROM pets").fetchone()[0]
            real_pets = self._conn.execute("SELECT COUNT(*) FROM pets WHERE is_demo = 0").fetchone()[0]
            visits_total = self._conn.execute("SELECT COUNT(*) FROM visits").fetchone()[0]
            sp_total = self._conn.execute("SELECT COUNT(*) FROM streetpass_logs").fetchone()[0]
            unlocks_total = self._conn.execute("SELECT COUNT(*) FROM city_unlocks").fetchone()[0]
        return {
            "pets_total": pets_total,
            "real_pets": real_pets,
            "visits_total": visits_total,
            "streetpass_total": sp_total,
            "city_unlocks_total": unlocks_total,
            "city_atlas_total": len(gp_geo.CITY_ATLAS),
        }

    def export_journal_csv(self):
        buf = io.StringIO()
        w = csv.writer(buf)
        w.writerow(["category", "timestamp", "device_id", "title", "detail"])
        for ev in self.list_events(limit=200):
            w.writerow(["event", ev["created_ts"], ev["device_id"], ev["ev_type"], ev["summary"]])
        for v in self.list_visits(limit=100):
            w.writerow(
                [
                    "visit",
                    v["created_ts"],
                    v["from_pet_id"],
                    f"{v['from_pet_name']}({v['from_city_name']})->{v['to_pet_name']}({v['to_city_name']})",
                    f"{v['message_text']} | gift={v['gift_snack']} | {v['duration_s']}s",
                ]
            )
        for sp in self.list_streetpass_logs(limit=100):
            w.writerow(
                [
                    "streetpass",
                    sp["created_ts"],
                    sp["device_id"],
                    f"{sp['peer_name']}({sp['peer_city_name']})",
                    f"rssi={sp['rssi']}dBm | gift={sp['exchanged_gift']} | via={sp['via']}",
                ]
            )
        return buf.getvalue()

    def seed_initial_data(self):
        """若库为空，注入 3 份跨城语音明信片和 2 条街头擦肩样本，让公网访问即刻可试听与交互。"""
        if self.list_visits(limit=1):
            return
        samples = [
            {
                "visit_id": "vp_demo_bj01",
                "from_pet_id": "friend_pet_bj",
                "from_pet_name": "京城糖球",
                "to_pet_id": "demo_pet_02",
                "to_pet_name": "云朵团子",
                "from_city": "BJ",
                "to_city": "SH",
                "message_text": "北京今天 18℃ 秋高气爽，给你捎来冰糖葫芦鱼饼和故宫角楼的风铃声！",
                "gift_snack": "冰糖葫芦鱼饼",
                "temp_c": 18.2,
                "humi_pct": 41.0,
                "motif": "palace",
            },
            {
                "visit_id": "vp_demo_cd02",
                "from_pet_id": "friend_pet_cd",
                "from_pet_name": "滚滚笋包",
                "to_pet_id": "demo_pet_02",
                "to_pet_name": "云朵团子",
                "from_city": "CD",
                "to_city": "SH",
                "message_text": "刚在宽窄巷子晒太阳遛弯 260 步，带了竹笋钵钵鱼来你掌机串门啦！",
                "gift_snack": "竹笋钵钵鱼",
                "temp_c": 22.8,
                "humi_pct": 64.5,
                "motif": "bamboo",
            },
            {
                "visit_id": "vp_demo_hz03",
                "from_pet_id": "friend_pet_hz",
                "from_pet_name": "龙井茶团",
                "to_pet_id": "geo_pet_01",
                "to_pet_name": "糯米团",
                "from_city": "HZ",
                "to_city": "SH",
                "message_text": "西湖断桥微风 21℃，给你寄来龙井茶酥和一段湖畔语音明信片！",
                "gift_snack": "龙井茶酥",
                "temp_c": 21.4,
                "humi_pct": 58.0,
                "motif": "lake",
            },
        ]
        for s in samples:
            self.create_visit(s, wav_bytes=None, is_demo=True)

        if not self.list_streetpass_logs(limit=1):
            adv1 = gp_ble_pass.build_streetpass_adv_hex("ble_yuzu_01", "YUZU", 4, "WALKING", "HZ", 2)
            self.record_streetpass(
                "demo_pet_02",
                {
                    "peer_id": "ble_yuzu_01",
                    "peer_name": "街角柚子猫",
                    "peer_ble_addr": "c4:8e:21:9a:05:11",
                    "peer_city": "HZ",
                    "peer_city_name": "杭州",
                    "peer_level": 4,
                    "rssi": -54,
                    "exchanged_gift": "龙井茶酥",
                    "via": "ble_adv_31b",
                    "adv_hex": adv1,
                },
            )
            adv2 = gp_ble_pass.build_streetpass_adv_hex("ble_matcha_02", "MATCHA", 5, "AWAKE", "SZ", 2)
            self.record_streetpass(
                "demo_pet_02",
                {
                    "peer_id": "ble_matcha_02",
                    "peer_name": "南山抹茶团",
                    "peer_ble_addr": "e2:17:6c:44:80:3f",
                    "peer_city": "SZ",
                    "peer_city_name": "深圳",
                    "peer_level": 5,
                    "rssi": -61,
                    "exchanged_gift": "椰子鸡肉干",
                    "via": "ble_gatt_fff0",
                    "adv_hex": adv2,
                },
            )
