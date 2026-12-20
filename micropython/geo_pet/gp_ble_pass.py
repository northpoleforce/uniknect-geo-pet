# gp_ble_pass.py - 3DS 式 BLE 街头擦肩交友引擎（31B 自定义广播帧 + 0xFFF0 GATT 名片交换 + BLEClient 兼容扫描）

import gp_clock
import gp_geo

STREETPASS_SERVICE_UUID = 0xFFF0
STREETPASS_CHAR_CARD_UUID = 0xFFF1     # Read / Notify：本机宠物名片
STREETPASS_CHAR_HANDSHAKE_UUID = 0xFFF2  # Write / Notify：写入对方名片触发擦肩互换
CCCD_UUID = 0x2902

# 厂商自定义广播 Magic：0x55 0x4B ("UK") + 版本 0x01
STREETPASS_MAGIC_HEX = "554B01"
STREETPASS_COOLDOWN_S = 120
CARD_SIZE = 160

MOOD_TO_CODE = {
    "AWAKE": 1,
    "HOT_SWEAT": 2,
    "COLD_SHIVER": 3,
    "HUMID_UMBRELLA": 4,
    "SLEEPING": 5,
    "WALKING": 6,
    "DIZZY": 7,
    "VISITING": 8,
    "STREETPASS": 9,
}
CODE_TO_MOOD = {}
for _k, _v in MOOD_TO_CODE.items():
    CODE_TO_MOOD[_v] = _k


def str_to_hex(s):
    raw = s.encode("utf-8") if isinstance(s, str) else bytes(s)
    return "".join(["%02X" % b for b in raw])


def hex_to_str(hexstr):
    if not hexstr:
        return ""
    s = str(hexstr).strip().replace(" ", "")
    if len(s) % 2 != 0:
        return s
    try:
        out = bytearray()
        for i in range(0, len(s), 2):
            out.append(int(s[i : i + 2], 16))
        return out.decode("utf-8", "ignore")
    except Exception:
        return s


def _card_text_field(value, limit, sep=" "):
    return str(value).replace("|", sep).replace("\x00", "").replace("\r", "").replace("\n", "").strip()[:limit]


def _card_device_id(device_id):
    return _card_text_field(device_id, 18, "_") or "pet"


def _local_name(name):
    clean = "".join(c for c in str(name or "").upper() if "A" <= c <= "Z" or "0" <= c <= "9")
    return "UKPET_" + (clean[:6] or "PET")


def _short_id_u16(device_id):
    h = 0x1357
    # Hash the ID actually transmitted over GATT, including its length limit.
    for ch in _card_device_id(device_id or "pet"):
        h = ((h * 33) ^ ord(ch)) & 0xFFFF
    return h


def build_streetpass_adv_hex(device_id, pet_ascii_name, level, mood_state, city_code, stage_idx=1):
    """
    构造严格 <= 31 字节的 BLE StreetPass 广播载荷（HEX 字符串）：
    - AD1 (3B): 02 01 06 (LE General Discoverable + BR/EDR Not Supported)
    - AD2 (<=14B): Complete Local Name "UKPET_<tag>" (最多 12 字节 ASCII)
    - AD3 (11B): 0A FF 55 4B 01 <id_hi> <id_lo> <level> <mood_code> <city_idx> <stage_idx>
    总计 3 + (2 + len(name)) + 11 <= 28 字节，完全满足 BLE 4.2 31 字节上限。
    """
    local_name = _local_name(pet_ascii_name)
    name_hex = str_to_hex(local_name)
    ad1 = "020106"
    ad2 = "%02X09%s" % (1 + len(local_name), name_hex)
    sid = _short_id_u16(device_id)
    lv = max(1, min(99, int(level or 1)))
    mcode = int(MOOD_TO_CODE.get(str(mood_state or "AWAKE"), 1))
    city = gp_geo.get_city_by_code(city_code)
    cidx = int(city["index"]) if city else 1
    sidx = max(0, min(9, int(1 if stage_idx is None else stage_idx)))
    mfg_payload = "%s%04X%02X%02X%02X%02X" % (STREETPASS_MAGIC_HEX, sid, lv, mcode, cidx, sidx)
    ad3 = "%02XFF%s" % (1 + len(mfg_payload) // 2, mfg_payload)
    return ad1 + ad2 + ad3


def parse_streetpass_adv_hex(adv_hex, fallback_name="", addr="", rssi=-65):
    """解析 BLE 原始广播帧（AD 结构），若命中 UKPET 擦肩帧则返回标准化好友名片字典，否则返回 None。"""
    s = str(adv_hex or "").strip().upper().replace(" ", "")
    if len(s) < 6 or len(s) > 62 or len(s) % 2 != 0:
        return None
    try:
        raw = bytearray()
        for i in range(0, len(s), 2):
            raw.append(int(s[i : i + 2], 16))
    except Exception:
        return None
    idx = 0
    n = len(raw)
    found_name = str(fallback_name or "").strip()
    mfg = None
    while idx < n:
        ln = raw[idx]
        if ln == 0:
            if any(raw[idx:]):
                return None
            break
        if idx + 1 + ln > n:
            return None
        ad_type = raw[idx + 1]
        val = raw[idx + 2 : idx + 1 + ln]
        if ad_type in (8, 9):
            try:
                found_name = bytes(val).decode("utf-8", "ignore").replace("\x00", "").strip()
            except Exception:
                pass
        elif ad_type == 255 and len(val) == 9:
            if val[0] == 85 and val[1] == 75 and (val[2] == 1):
                mfg = val
        idx += 1 + ln
    if mfg is None:
        return None
    sid = mfg[3] << 8 | mfg[4]
    level, mood_code, city_idx, stage_idx = mfg[5:9]
    city = gp_geo.get_city_by_index(city_idx)
    if not city or not 1 <= level <= 99 or mood_code not in CODE_TO_MOOD or stage_idx > 9:
        return None
    peer_tag = found_name[6:] if found_name.startswith("UKPET_") else found_name or "PET_%04X" % sid
    return {
        "peer_id": "ble_%04x" % sid,
        "peer_name": peer_tag,
        "peer_ble_addr": str(addr or ""),
        "peer_level": level,
        "peer_mood": CODE_TO_MOOD.get(mood_code, "AWAKE"),
        "peer_city": city["code"],
        "peer_city_name": city["name"],
        "exchanged_gift": city["snack"],
        "peer_stage": stage_idx,
        "rssi": int(rssi),
        "adv_hex": s,
        "via": "ble_scan",
    }


def encode_gatt_card(device_id, pet_name, city_code, level, gift_name):
    pid = _card_device_id(device_id)
    name = _card_text_field(pet_name, 16) or "PET"
    gift = _card_text_field(gift_name, 16) or "Gift"
    city = _card_text_field(city_code, 4)
    lv = min(99, max(1, int(level or 1)))
    # Keep the ID intact for deduplication. Trim whole Unicode characters
    # only on exceptionally long cards, never a partial UTF-8 sequence.
    while True:
        card = "PASS|%s|%s|%s|%d|%s" % (pid, name, city, lv, gift)
        if len(card.encode("utf-8")) <= CARD_SIZE:
            return card
        if len(name) > len(gift):
            name = name[:-1]
        else:
            gift = gift[:-1]


def parse_gatt_card(text, addr="", rssi=-58):
    if isinstance(text, (bytes, bytearray)):
        text = bytes(text).decode("utf-8", "ignore")
    s = str(text or "").strip().rstrip("\x00")
    if s.startswith("504153537C") or s.startswith("504153537c"):
        s = hex_to_str(s).rstrip("\x00")
    if not s.startswith("PASS|") or len(s.encode("utf-8")) > CARD_SIZE or "\r" in s or "\n" in s:
        return None
    parts = s.split("|")
    if len(parts) not in (5, 6) or not parts[1].strip() or not parts[2].strip() or "\x00" in s:
        return None
    city = gp_geo.get_city_by_code(parts[3])
    try:
        lv = int(parts[4])
    except ValueError:
        return None
    if not city or not 1 <= lv <= 99:
        return None
    gift = parts[5][:16] if len(parts) == 6 and parts[5] else city["snack"]
    return {
        "peer_id": parts[1][:24] or "ble_peer",
        "peer_name": parts[2][:20] or "路过萌宠",
        "peer_ble_addr": str(addr or ""),
        "peer_level": max(1, min(99, lv)),
        "peer_mood": "AWAKE",
        "peer_city": city["code"],
        "peer_city_name": city["name"],
        "exchanged_gift": gift,
        "rssi": int(rssi),
        "adv_hex": "",
        "via": "ble_gatt",
    }


class StreetPassBLE:
    """
    双模 3DS 式 BLE 街头擦肩引擎：
    1. 始终在真机启动 quectel.BLE GATT Server (0xFFF0) + 31B StreetPass 自定义广播帧，
       手机 Web Bluetooth 或邻近扫描设备靠近即可发现并写入 0xFFF2 完成双向名片/零食交换；
    2. 若固件包含 quectel.BLEClient (v1.6.0+)，额外支持周期被动扫描邻近 UKPET 广播帧并自动触发擦肩；
    3. 内置按 peer_id 120 秒去重冷却窗，防止两机并排放置时刷屏重复触发。
    """

    def __init__(self, cfg, on_encounter_cb=None, ble_cls=None, blec_cls=None):
        self.cfg = cfg
        self.on_encounter_cb = on_encounter_cb
        self._ble_cls = ble_cls
        self._blec_cls = blec_cls
        self._ble = None
        self._blec = None
        self.server_ready = False
        self.scanner_available = False
        self.ble_addr = ""
        self.adv_hex = ""
        self.connected_peer = False
        self.notify_enabled = False
        self.scan_active = False
        self.mode_label = "OFF"
        self._seen_ts = {}
        self._pending_encounters = []
        self._card_text = ""
        self._refresh_at = None

    def start(self, pet_state, mood_state="AWAKE", level=1, stage_idx=1):
        self._refresh_at = None
        if not self.cfg.get("enable_ble", True):
            self.mode_label = "DISABLED"
            return False

        if self._ble_cls is None:
            try:
                from quectel import BLE
                self._ble_cls = BLE
            except Exception:
                self._ble_cls = None

        if self._blec_cls is None:
            try:
                from quectel import BLEClient
                self._blec_cls = BLEClient
                self.scanner_available = True
            except Exception:
                self.scanner_available = False
        else:
            self.scanner_available = True

        city = gp_geo.get_city_by_code(pet_state.get("current_city", "SH")) or gp_geo.get_city_by_code("SH")
        self.adv_hex = build_streetpass_adv_hex(
            self.cfg.get("device_id", "geo_pet_01"),
            self.cfg.get("pet_ascii_name", "Mochi"),
            level,
            mood_state,
            city["code"],
            stage_idx,
        )
        self._card_text = encode_gatt_card(
            self.cfg.get("device_id", "geo_pet_01"),
            self.cfg.get("pet_name", "糯米团"),
            city["code"],
            level,
            city["snack"],
        )

        if self._ble_cls is None:
            self.mode_label = "SIM"
            self.ble_addr = "sim:uk:01"
            return False

        try:
            ble = self._ble_cls()
            if not ble.init(self._on_server_evt):
                self.mode_label = "INIT_FAIL"
                self._refresh_at = gp_clock.ticks_add(gp_clock.ticks_ms(), 5000)
                return False
            self._ble = ble
            ble.set_dataformat(ble.DATAFMT_STRING)
            dev_name = _local_name(self.cfg.get("pet_ascii_name", "MOCHI"))
            ble.start(dev_name)
            try:
                self.ble_addr = str(ble.get_addr() or "")
            except Exception:
                self.ble_addr = ""

            ble.add_service(0, STREETPASS_SERVICE_UUID, True)
            props = ble.PROP_READ | ble.PROP_WRITE | ble.PROP_NOTIFY
            ble.add_character(0, 0, props, STREETPASS_CHAR_CARD_UUID)
            if ble.set_character_value(
                0, 0, ble.PERM_READ | ble.PERM_WRITE, STREETPASS_CHAR_CARD_UUID, CARD_SIZE, str_to_hex(self._card_text)
            ) is False:
                raise OSError("ble_card_failed")
            ble.add_descriptor(0, 0, ble.PERM_READ | ble.PERM_WRITE, CCCD_UUID, "0000")

            ble.add_character(0, 1, props, STREETPASS_CHAR_HANDSHAKE_UUID)
            if ble.set_character_value(
                0, 1, ble.PERM_READ | ble.PERM_WRITE, STREETPASS_CHAR_HANDSHAKE_UUID, CARD_SIZE, str_to_hex("READY")
            ) is False:
                raise OSError("ble_handshake_failed")
            ble.add_descriptor(0, 1, ble.PERM_READ | ble.PERM_WRITE, CCCD_UUID, "0000")

            if ble.set_adv_data(self.adv_hex) is False or ble.advertise() is False:
                raise OSError("ble_advertise_failed")
            self.server_ready = True
            self.mode_label = "DUAL_ADV_SCAN" if self.scanner_available else "ADV_GATT_SERVER"
            return True
        except Exception as e:
            print("[BLE] server start warn:", e)
            self.stop()
            self.mode_label = "ERR"
            self._refresh_at = gp_clock.ticks_add(gp_clock.ticks_ms(), 5000)
            return False

    def poll_refresh(self, pet_state, mood_state, level, stage_idx):
        # Service registration blocks. Only run from the game loop, after
        # the current peer disconnects and with the latest pet state.
        if self._refresh_at is None or self.connected_peer:
            return
        if gp_clock.ticks_diff(gp_clock.ticks_ms(), self._refresh_at) < 0:
            return
        if not self.server_ready:
            return self.start(pet_state, mood_state, level, stage_idx)
        return self.refresh_advertisement(pet_state, mood_state, level, stage_idx)

    def refresh_advertisement(self, pet_state, mood_state, level, stage_idx):
        if not self.server_ready and self._refresh_at is not None:
            return False
        city = gp_geo.get_city_by_code(pet_state.get("current_city", "SH")) or gp_geo.get_city_by_code("SH")
        new_adv = build_streetpass_adv_hex(
            self.cfg.get("device_id", "geo_pet_01"),
            self.cfg.get("pet_ascii_name", "Mochi"),
            level,
            mood_state,
            city["code"],
            stage_idx,
        )
        new_card = encode_gatt_card(
            self.cfg.get("device_id", "geo_pet_01"),
            self.cfg.get("pet_name", "糯米团"),
            city["code"],
            level,
            city["snack"],
        )
        if new_adv == self.adv_hex and new_card == self._card_text:
            self._refresh_at = None
            return
        if self.server_ready and self._ble is not None:
            # The April EC200U firmware accepts set_character_value on a
            # published service but continues serving its original bytes.
            # Keep the current advertisement paired with the current card.
            if new_card != self._card_text:
                if self.connected_peer:
                    self._refresh_at = gp_clock.ticks_ms()
                    return False
                self.stop()
                return self.start(pet_state, mood_state, level, stage_idx)
            try:
                if self._ble.set_adv_data(new_adv) is False:
                    return False
            except Exception:
                return False
        self._refresh_at = None
        self.adv_hex = new_adv
        self._card_text = new_card
        return True

    def _enqueue_encounter(self, peer, cooldown_s=STREETPASS_COOLDOWN_S):
        if not peer or not peer.get("peer_id"):
            return False
        pid = str(peer["peer_id"])
        own = str(self.cfg.get("device_id", ""))
        # A GATT card names the device, while its advertisement only has
        # the 16-bit tag. Share one cooldown window for those two paths.
        if peer.get("via") != "ble_scan" or not (len(pid) == 8 and pid.startswith("ble_")):
            pid = "ble_%04x" % _short_id_u16(pid)
        if peer["peer_id"] == own or pid == "ble_%04x" % _short_id_u16(own) or len(self._pending_encounters) >= 6:
            return False
        now = gp_clock.ticks_ms()
        last = self._seen_ts.get(pid)
        if last is not None and 0 <= gp_clock.ticks_diff(now, last) < cooldown_s * 1000:
            return False
        if len(self._seen_ts) >= 24 and pid not in self._seen_ts:
            oldest = max(self._seen_ts, key=lambda k: gp_clock.ticks_diff(now, self._seen_ts[k]))
            del self._seen_ts[oldest]
        self._seen_ts[pid] = now
        self._pending_encounters.append(peer)
        return True

    def _on_server_evt(self, evt):
        if not isinstance(evt, dict) or self._ble is None:
            return
        ev = evt.get("event")
        if ev == self._ble.EVT_CONNECTED:
            self.connected_peer = True
        elif ev == self._ble.EVT_DISCONNECTED:
            self.connected_peer = False
            self.notify_enabled = False
            try:
                self._ble.advertise()
            except Exception:
                pass
        elif ev == self._ble.EVT_DESCDATA:
            if evt.get("desc_uuid") == CCCD_UUID:
                self.notify_enabled = str(evt.get("value", "")).upper() in ("0100", "0200")
        elif ev == self._ble.EVT_VAL_DATA:
            uuid = evt.get("uuid")
            val = evt.get("value", "")
            if uuid == STREETPASS_CHAR_HANDSHAKE_UUID:
                peer = parse_gatt_card(val, addr=evt.get("addr", ""), rssi=-56)
                if peer is not None:
                    self._enqueue_encounter(peer)
                    if self.notify_enabled:
                        try:
                            self._ble.notify(STREETPASS_CHAR_CARD_UUID, len(self._card_text.encode("utf-8")), self._card_text)
                        except Exception:
                            pass

    def inject_adv_frame(self, adv_hex, name="", addr="", rssi=-60, cooldown_s=STREETPASS_COOLDOWN_S):
        """解析扫描到的广播包（支持真机 BLEClient 回调或测试/演示注入）。"""
        peer = parse_streetpass_adv_hex(adv_hex, fallback_name=name, addr=addr, rssi=rssi)
        if peer is None:
            return None
        if self._enqueue_encounter(peer, cooldown_s=cooldown_s):
            return peer
        return None

    def scan_once_if_supported(self, duration_ms=1800):
        """若固件内置 BLEClient，则执行一次短窗被动扫描捕捉周边 UKPET 广播帧。"""
        if not self.scanner_available or self._blec_cls is None:
            return 0
        found = [0]

        def _scan_cb(evt):
            if not isinstance(evt, dict):
                return
            if evt.get("event") == getattr(self._blec_cls, "EVT_SCAN_RESULT", 0):
                p = self.inject_adv_frame(
                    evt.get("adv_data", ""),
                    name=evt.get("name", ""),
                    addr=evt.get("addr", ""),
                    rssi=evt.get("rssi", -70),
                )
                if p is not None:
                    found[0] += 1

        cli = None
        try:
            cli = self._blec_cls()
            if not cli.init(_scan_cb):
                return 0
            cli.start()
            cli.set_scan_params(cli.SCAN_PASSIVE, 256, 80, cli.SCAN_FILTER_ALL, cli.ADDR_PUBLIC)
            if hasattr(cli, "set_name_filter"):
                cli.set_name_filter("")
            self.scan_active = True
            cli.scan(True)
            gp_clock.sleep_ms(duration_ms)
            cli.scan(False)
            self.scan_active = False
        except Exception as e:
            print("[BLE] scan warn:", e)
            self.scan_active = False
        finally:
            if cli is not None:
                try:
                    cli.stop()
                except Exception:
                    pass
                try:
                    cli.deinit()
                except Exception:
                    pass
        return found[0]

    def drain_encounters(self):
        if not self._pending_encounters:
            return []
        items = list(self._pending_encounters)
        self._pending_encounters = []
        if self.on_encounter_cb is not None:
            for p in items:
                try:
                    self.on_encounter_cb(p)
                except Exception:
                    pass
        return items

    def stop(self):
        ble = self._ble
        self._ble = None
        self._refresh_at = None
        self.connected_peer = False
        self.notify_enabled = False
        self.server_ready = False
        self.mode_label = "OFF"
        if ble is not None:
            try:
                ble.stop()
            except Exception:
                pass
            try:
                ble.deinit()
            except Exception:
                pass

    def get_status(self):
        return {
            "ble_ready": self.server_ready,
            "scanner_available": self.scanner_available,
            "ble_addr": self.ble_addr,
            "ble_mode": self.mode_label,
            "adv_hex": self.adv_hex,
            "service_uuid": "0xFFF0",
            "connected_peer": self.connected_peer,
        }
