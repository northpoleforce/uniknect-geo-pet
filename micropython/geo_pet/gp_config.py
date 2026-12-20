# gp_config.py - 现世拓麻歌子全局状态常量、硬件引脚映射与参数边界校验

FW_VERSION = "1.1.2"

# 宠物物理联动主状态
STATE_AWAKE = "AWAKE"
STATE_HOT_SWEAT = "HOT_SWEAT"
STATE_COLD_SHIVER = "COLD_SHIVER"
STATE_HUMID_UMBRELLA = "HUMID_UMBRELLA"
STATE_SLEEPING = "SLEEPING"
STATE_WALKING = "WALKING"
STATE_DIZZY = "DIZZY"
STATE_VISITING = "VISITING"
STATE_STREETPASS = "STREETPASS"
STATE_RECORDING_VOICE = "RECORDING_VOICE"
STATE_PLAYING_VOICE = "PLAYING_VOICE"

# 五向摇杆掌机 5 个主界面页签
TAB_PET = 0       # 主舞台：像素宠物与物理环境联动
TAB_CARE = 1      # 照料菜单：投喂特产、抚摸互动、TTS 吐槽
TAB_VISIT = 2     # 4G 跨城串门与语音明信片
TAB_DEX = 3       # 城市限定图鉴与地标邮戳
TAB_PASS = 4      # 3DS 式 BLE 街头擦肩广场
TAB_NAMES = ("PET", "CARE", "VISIT", "DEX", "PASS")

# 宠物成长阶段（按经验值自动进化）
EVO_STAGES = (
    (0, "EGG", "脉冲蛋"),
    (60, "KITTEN", "像素幼猫"),
    (180, "EXPLORER", "环游旅猫"),
    (360, "STAR_CAT", "星际云猫"),
)

# STM32 NUCLEO-F413ZH + QADP-EC200U + 1.8" ST7735S 硬件引脚（严禁复用 D8/PD8 REPL 串口）
PIN_LIGHT_ADC = "C5"      # GL5528 光敏电阻模拟输入 (PC5)
PIN_JOY_ADC = "C1"        # 1.8" TFT Shield 五向模拟摇杆 (A3 / PC1)
PIN_SW = "SW"             # 板载蓝色用户键 (PC13)
PIN_LED_GREEN = "LED_GREEN"  # PB0：健康/清醒/在线
PIN_LED_BLUE = "LED_BLUE"    # PB7：BLE 擦肩 / 4G 串门来信
PIN_LED_RED = "LED_RED"      # PB14：高温出汗 / 语音录音中
PIN_LCD_DC = "F12"        # ST7735S DC (Arduino D8 -> PF12)
PIN_LCD_CS = "D14"        # ST7735S CS (Arduino D10 -> PD14)

DEFAULT_CONFIG = {
    "device_id": "geo_pet_01",
    "pet_name": "糯米团",
    "pet_ascii_name": "Mochi",
    "owner_name": "UniKnect掌机主",
    "home_lat": 31.20462,
    "home_lon": 121.58761,
    "cloud_host": "203-0-113-10.sslip.io",
    "cloud_port": 443,
    "cloud_tls": True,
    "cloud_base_path": "/pet",
    "ca_cert_path": "/flash/gp_ca.pem",
    "mqtt_broker": "203.0.113.10",
    "mqtt_port": 8883,
    "mqtt_tls": True,
    "mqtt_audio": False,
    "mqtt_backup_broker": "",
    "mqtt_backup_port": 8883,
    "mqtt_topic_prefix": "uniknect/geo_pet",
    "hot_temp_c": 29.5,
    "cold_temp_c": 15.0,
    "humid_pct_hi": 78.0,
    "dark_sleep_v": 2.35,
    "bright_wake_v": 1.85,
    "step_delta_g": 0.22,
    "shake_delta_g": 0.72,
    "dizzy_delta_g": 1.85,
    "speaker_volume": 4,
    "tts_speed": 52,
    "tts_volume": 70,
    "tts_cooldown_s": 35,
    "record_max_s": 6.0,
    "enable_lcd": True,
    "enable_joystick": "auto",
    "enable_gnss": True,
    "enable_ble": True,
    "ble_scan_interval_s": 14,
    "telemetry_interval_s": 8,
    "save_interval_s": 30,
}


REMOTE_UPDATABLE_KEYS = (
    "hot_temp_c",
    "cold_temp_c",
    "humid_pct_hi",
    "dark_sleep_v",
    "bright_wake_v",
    "step_delta_g",
    "shake_delta_g",
    "dizzy_delta_g",
    "speaker_volume",
    "tts_speed",
    "tts_volume",
    "tts_cooldown_s",
    "record_max_s",
    "telemetry_interval_s",
)


def _clamp_float(val, lo, hi, default, digits=2):
    try:
        v = float(val)
    except Exception:
        return default
    if v != v:
        return default
    if v < lo:
        v = lo
    if v > hi:
        v = hi
    return round(v, digits)


def _clamp_int(val, lo, hi, default):
    try:
        v = int(val)
    except Exception:
        return default
    if v < lo:
        return lo
    if v > hi:
        return hi
    return v


def local_identity():
    """Stable, board-specific BLE identity while no device ID is provisioned."""
    import machine
    import uhashlib
    import ubinascii

    digest = uhashlib.sha256(b"GeoPet/local/" + machine.unique_id()).digest()
    tag = ubinascii.hexlify(digest[:6]).decode()
    return {"device_id": "local_" + tag, "pet_ascii_name": "P" + tag[:5].upper(),
            "mqtt_broker": "", "mqtt_backup_broker": "", "mqtt_audio": False}


def sanitize_config(raw):
    cfg = dict(DEFAULT_CONFIG)
    if not isinstance(raw, dict):
        return cfg
    for key in (
        "device_id",
        "pet_name",
        "pet_ascii_name",
        "owner_name",
        "cloud_host",
        "ca_cert_path",
        "mqtt_topic_prefix",
    ):
        if key in raw and raw[key] is not None:
            s = str(raw[key]).strip()
            if s:
                cfg[key] = s[:64]
    for key in ("cloud_base_path", "mqtt_broker", "mqtt_backup_broker"):
        if key in raw and raw[key] is not None:
            cfg[key] = str(raw[key]).strip()[:64]
    cfg["home_lat"] = _clamp_float(raw.get("home_lat", cfg["home_lat"]), -90.0, 90.0, cfg["home_lat"], digits=6)
    cfg["home_lon"] = _clamp_float(raw.get("home_lon", cfg["home_lon"]), -180.0, 180.0, cfg["home_lon"], digits=6)
    cfg["cloud_port"] = _clamp_int(raw.get("cloud_port", cfg["cloud_port"]), 1, 65535, cfg["cloud_port"])
    cfg["mqtt_port"] = _clamp_int(raw.get("mqtt_port", cfg["mqtt_port"]), 1, 65535, cfg["mqtt_port"])
    cfg["mqtt_backup_port"] = _clamp_int(
        raw.get("mqtt_backup_port", cfg["mqtt_backup_port"]), 1, 65535, cfg["mqtt_backup_port"]
    )
    cfg["hot_temp_c"] = _clamp_float(raw.get("hot_temp_c", cfg["hot_temp_c"]), 20.0, 45.0, cfg["hot_temp_c"], digits=1)
    cfg["cold_temp_c"] = _clamp_float(
        raw.get("cold_temp_c", cfg["cold_temp_c"]), -5.0, 22.0, cfg["cold_temp_c"], digits=1
    )
    cfg["humid_pct_hi"] = _clamp_float(
        raw.get("humid_pct_hi", cfg["humid_pct_hi"]), 55.0, 98.0, cfg["humid_pct_hi"], digits=1
    )
    cfg["dark_sleep_v"] = _clamp_float(
        raw.get("dark_sleep_v", cfg["dark_sleep_v"]), 1.6, 3.2, cfg["dark_sleep_v"], digits=2
    )
    cfg["bright_wake_v"] = _clamp_float(
        raw.get("bright_wake_v", cfg["bright_wake_v"]), 0.4, 2.6, cfg["bright_wake_v"], digits=2
    )
    if cfg["bright_wake_v"] > cfg["dark_sleep_v"] - 0.15:
        cfg["bright_wake_v"] = round(max(0.4, cfg["dark_sleep_v"] - 0.15), 2)
    cfg["step_delta_g"] = _clamp_float(
        raw.get("step_delta_g", cfg["step_delta_g"]), 0.1, 0.8, cfg["step_delta_g"], digits=2
    )
    cfg["shake_delta_g"] = _clamp_float(
        raw.get("shake_delta_g", cfg["shake_delta_g"]), 0.4, 1.6, cfg["shake_delta_g"], digits=2
    )
    cfg["dizzy_delta_g"] = _clamp_float(
        raw.get("dizzy_delta_g", cfg["dizzy_delta_g"]), 1.2, 3.5, cfg["dizzy_delta_g"], digits=2
    )
    cfg["speaker_volume"] = _clamp_int(raw.get("speaker_volume", cfg["speaker_volume"]), 1, 5, cfg["speaker_volume"])
    cfg["tts_speed"] = _clamp_int(raw.get("tts_speed", cfg["tts_speed"]), 20, 90, cfg["tts_speed"])
    cfg["tts_volume"] = _clamp_int(raw.get("tts_volume", cfg["tts_volume"]), 10, 100, cfg["tts_volume"])
    cfg["tts_cooldown_s"] = _clamp_int(raw.get("tts_cooldown_s", cfg["tts_cooldown_s"]), 5, 300, cfg["tts_cooldown_s"])
    cfg["record_max_s"] = _clamp_float(
        raw.get("record_max_s", cfg["record_max_s"]), 2.0, 12.0, cfg["record_max_s"], digits=1
    )
    cfg["ble_scan_interval_s"] = _clamp_int(
        raw.get("ble_scan_interval_s", cfg["ble_scan_interval_s"]), 5, 120, cfg["ble_scan_interval_s"]
    )
    cfg["telemetry_interval_s"] = _clamp_int(
        raw.get("telemetry_interval_s", cfg["telemetry_interval_s"]), 3, 60, cfg["telemetry_interval_s"]
    )
    cfg["save_interval_s"] = _clamp_int(
        raw.get("save_interval_s", cfg["save_interval_s"]), 10, 300, cfg["save_interval_s"]
    )
    for bkey in ("cloud_tls", "mqtt_tls", "mqtt_audio", "enable_lcd", "enable_gnss", "enable_ble"):
        if bkey in raw:
            cfg[bkey] = bool(raw[bkey])
    if "enable_joystick" in raw:
        jv = raw["enable_joystick"]
        if isinstance(jv, str) and jv.strip().lower() == "auto":
            cfg["enable_joystick"] = "auto"
        else:
            cfg["enable_joystick"] = bool(jv)
    return cfg


def evolution_for_xp(xp):
    val = max(0, int(xp or 0))
    stage_code, stage_cn = EVO_STAGES[0][1], EVO_STAGES[0][2]
    for min_xp, code, label in EVO_STAGES:
        if val >= min_xp:
            stage_code, stage_cn = code, label
    level = 1 + (val // 45)
    return level, stage_code, stage_cn
