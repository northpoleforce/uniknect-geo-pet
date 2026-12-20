# gp_app.py - 现世拓麻歌子（4G 物理世界联动电子宠物掌机）核心养成与多外设联动主控引擎

import gc
import gp_comms
gc.collect()
import gp_ble_pass
gc.collect()
import gp_sensors
gc.collect()
import gp_storage
gc.collect()
import gp_lcd
gc.collect()
import gp_audio
gc.collect()
import gp_geo
gc.collect()
import gp_config
import gp_clock
gc.collect()


def _clamp100(v):
    return max(0, min(100, int(round(float(v)))))


class GeoPetApp:
    """
    现世拓麻歌子主控状态机：
    - AHT20 温湿度反向驱动：>29.5℃ 出汗并用中文 TTS 吐槽，<15℃ 裹围巾，>78%RH 撑小伞；
    - GL5528 光敏反向驱动：关灯/遮光自动钻被窝睡觉恢复精力，晒光自动醒来；
    - LIS2DH12 三轴反向驱动：走路计步遛弯加经验与心情，轻晃陪玩，剧烈摔落头晕冒星星；
    - GNSS/LBS 城市图鉴：到达不同城市自动解锁限定地标、特产零食与稀有精灵图鉴；
    - 4G 跨城串门与语音明信片：录制 8kHz MIC1 语音，经 MQTTS 或 HTTPS 捎给好友，收到串门自动拉取并原声回放；
    - BLE 街头擦肩交友：31B 自定义广播 + 0xFFF0 GATT 名片交换 + BLEClient 兼容被动扫描。
    """

    def __init__(
        self,
        cfg_override=None,
        mock_hw=False,
        flash_dir="/flash",
        media_dir=None,
        file_cls=None,
        audio_cls=None,
        gnss_cls=None,
        lbs_cls=None,
        net_cls=None,
        mqtt_factory=None,
        socket_factory=None,
        lcd_obj=None,
        ble_cls=None,
        blec_cls=None,
    ):
        self.storage = gp_storage.GeoPetStorage(file_cls=file_cls, flash_dir=flash_dir, media_dir=media_dir)
        saved_cfg = self.storage.load_config()
        saved_th = self.storage.load_thresholds()
        merged = dict(saved_cfg)
        for k in gp_config.REMOTE_UPDATABLE_KEYS:
            if k in saved_th:
                merged[k] = saved_th[k]
        if isinstance(cfg_override, dict):
            merged.update(cfg_override)
        # Never turn another unprovisioned board into a clone of geo_pet_01.
        self.local_only = not mock_hw and gp_comms._on_device() and not str(merged.get("device_id") or "").strip()
        if self.local_only:
            merged.update(gp_config.local_identity())
            print("[MAIN] Local mode. Set device ID and cloud credentials to enable mail.")
        self.cfg = gp_config.sanitize_config(merged)
        credentials = self.storage.load_credentials() if not mock_hw and not self.local_only else {}
        self.pet = self.storage.load_pet_state()
        self._sync_level_fields()
        # Load the last optional save before registering callbacks. A modem
        # I/O failure can restart construction from main.py.
        self.loc = gp_comms.LocationEngine(self.storage, self.cfg, gnss_cls=gnss_cls, lbs_cls=lbs_cls)
        self.sensors = gp_sensors.GeoPetSensors(self.cfg, mock_mode=mock_hw)
        self.audio = gp_audio.GeoPetAudio(
            audio_cls=audio_cls,
            speaker_volume=self.cfg["speaker_volume"],
            tts_speed=self.cfg["tts_speed"],
            tts_volume=self.cfg["tts_volume"],
        )
        # A write-only SPI device cannot acknowledge its presence. In auto
        # mode use the shared TFT shield's joystick pull-up as the probe.
        lcd_enabled = self.cfg["enable_lcd"]
        if self.cfg["enable_joystick"] == "auto" and "enable_lcd" not in saved_cfg and "enable_lcd" not in (cfg_override or {}):
            lcd_enabled = self.sensors.has_joystick
        self.lcd = gp_lcd.GeoPetLCD(enabled=lcd_enabled, lcd_obj=lcd_obj)
        self.net = gp_comms.GeoPetNetworkLink(
            self.cfg, on_cmd_cb=self._queue_cmd, net_cls=net_cls, mqtt_factory=mqtt_factory, credentials=credentials
        )
        if self.cfg.get("mqtt_audio") and socket_factory is None:
            import gp_mqtt_audio

            self.http = gp_mqtt_audio.GeoPetMqttAudioClient(self.net)
        else:
            self.http = gp_comms.GeoPetHttpClient(self.cfg, socket_factory=socket_factory, credentials=credentials)
        self.ble = gp_ble_pass.StreetPassBLE(
            self.cfg, on_encounter_cb=self._handle_streetpass_peer, ble_cls=ble_cls, blec_cls=blec_cls
        )
        self.state = gp_config.STATE_AWAKE
        self.ui_tab = gp_config.TAB_PET
        self.ui_sel = 0
        self.status_ascii = "READY"
        self.last_note = "现世拓麻歌子已唤醒"
        self.inbox_visits = self.pet.get("recent_visits", [])
        self.last_voice_visit_id = self.inbox_visits[0] if self.inbox_visits else None
        self._cmd_queue = []
        self._spoken_ms = {}
        self._reset_intervals()
        self._needs_clock_sync = gp_comms._on_device()
        self._last_clock_attempt = None
        self._dizzy_until_ms = None
        self._banner_until_ms = None
        self._step_milestone = int(self.pet.get("total_steps", 0)) // 20 * 20
        self._rec_target_pet = "friend_pet_bj"
        self._rec_meta_override = None

    def _reset_intervals(self):
        now = gp_clock.ticks_ms()
        self._last_env_ms = self._last_tele_ms = self._last_gnss_ms = now
        self._last_save_ms = self._last_ble_scan_ms = self._last_decay_ms = now

    def _sync_clock(self):
        if self.loc._rtc_synced_from_gnss and gp_clock.is_clock_valid():
            self._needs_clock_sync = False
        valid = gp_clock.is_clock_valid()
        now = gp_clock.ticks_ms()
        if self.net.net_online and (self._needs_clock_sync or not valid):
            # A plausible RTC year is insufficient after a reset. If it is
            # usable, back off one minute between unsuccessful corrections.
            if not valid or self._last_clock_attempt is None or gp_clock.ticks_diff(now, self._last_clock_attempt) >= 60000:
                self._last_clock_attempt = now
                result = gp_clock.sync_rtc_via_http()
                self._needs_clock_sync = not (result and result[0])
        gp_clock.correct_rtc_drift()
        self._check_step_day()

    def _check_step_day(self):
        # Migrate old saves without discarding their counter. Only a forward
        # date transition after synchronisation may start a new local day.
        if not self._needs_clock_sync and gp_clock.is_clock_valid():
            day = (gp_clock.unix_now() + 28800) // 86400
            previous = self.pet.get("step_day", 0)
            if previous and day > previous:
                self.pet["daily_steps"] = 0
            self.pet["step_day"] = max(day, previous)

    def _sync_level_fields(self):
        lv, stage_code, stage_cn = gp_config.evolution_for_xp(self.pet.get("xp", 0))
        self.pet["level"] = lv
        self.pet["stage_code"] = stage_code
        self.pet["stage_cn"] = stage_cn

    def _stage_idx(self):
        code = self.pet.get("stage_code", "KITTEN")
        for idx, item in enumerate(gp_config.EVO_STAGES):
            if item[1] == code:
                return idx
        return 1

    def _queue_cmd(self, cmd):
        if isinstance(cmd, dict) and len(self._cmd_queue) < 8:
            self._cmd_queue.append(cmd)

    def _say(self, text, kind="general", force=False, speak_hw=True):
        self.pet["last_speech"] = str(text)[:96]
        self.last_note = str(text)[:110]
        if not speak_hw or not self.audio.available or self.audio.recording or self.audio.playing_wav:
            return False
        now = gp_clock.ticks_ms()
        cd = int(self.cfg.get("tts_cooldown_s", 35))
        if not force or kind in ("hot", "cold", "humid", "sleep", "wake", "dizzy"):
            last = self._spoken_ms.get(kind)
            if last is not None and 0 <= gp_clock.ticks_diff(now, last) < cd * 1000:
                return False
            self._spoken_ms[kind] = now
        return self.audio.speak_tts_blocking(text)

    def _emit_event(self, ev_type, detail=None):
        payload = {
            "device_id": self.cfg["device_id"],
            "type": ev_type,
            "state": self.state,
            "ts": gp_clock.unix_now(),
            "detail": detail or {},
        }
        self.net.publish_json("event", payload)

    def _update_leds(self):
        if self.state in (gp_config.STATE_HOT_SWEAT, gp_config.STATE_RECORDING_VOICE, gp_config.STATE_DIZZY):
            self.sensors.set_leds(green=0, blue=0, red=1)
        elif self.state in (gp_config.STATE_STREETPASS, gp_config.STATE_VISITING, gp_config.STATE_PLAYING_VOICE):
            self.sensors.set_leds(green=0, blue=1, red=0)
        elif self.state == gp_config.STATE_SLEEPING:
            self.sensors.set_leds(green=0, blue=0, red=0)
        else:
            self.sensors.set_leds(green=1, blue=0, red=0)

    def boot(self):
        gc.collect()
        self.sensors.sample_environment()
        self.sensors.sample_motion()
        self.net.query_cellular()
        if not self.net.net_online:
            for _ in range(4):
                gp_clock.sleep_ms(2000)
                if self.net.query_cellular():
                    break
        self.loc.start_gnss()
        self.loc.poll_gnss_once()
        self._sync_clock()
        self._check_city_unlock(speak_hw=False)
        self._evaluate_physical_state(speak_hw=False)
        if self.net.net_online and gp_clock.is_clock_valid():
            self.net.connect(force=True)
        self.ble.start(self.pet, mood_state=self.state, level=self.pet["level"], stage_idx=self._stage_idx())
        gp_clock.correct_rtc_drift()
        self._update_leds()
        self.render_lcd(force=True)
        self.publish_state()
        self._reset_intervals()
        gc.collect()
        return {
            "device_id": self.cfg["device_id"],
            "fw_version": gp_config.FW_VERSION,
            "pet_name": self.cfg["pet_name"],
            "state": self.state,
            "env": self.sensors.get_env_snapshot(),
            "pos": self.loc.get_position(),
            "ble": self.ble.get_status(),
            "net_online": self.net.net_online,
            "mqtt_online": self.net.mqtt_online,
            "active_broker": self.net.active_broker,
            "rsrp": self.net.rsrp,
            "csq": self.net.csq,
            "sinr": self.net.sinr,
            "audio_available": self.audio.available,
            "lcd_available": self.lcd.available,
            "media": self.storage.media_name,
            "media_free_bytes": self.storage.media_free_bytes(),
            "mem_free_bytes": gc.mem_free() if hasattr(gc, "mem_free") else 0,
        }

    def _check_city_unlock(self, speak_hw=True):
        pos = self.loc.get_position()
        city, dist_km = gp_geo.match_city(pos["lat"], pos["lon"])
        if city is None:
            return None
        code = city["code"]
        changed = self.pet.get("current_city") != code
        self.pet["current_city"] = code
        if changed and code in self.pet["unlocked_cities"]:
            self.ble.refresh_advertisement(self.pet, self.state, self.pet["level"], self._stage_idx())
        unlocked = self.pet.get("unlocked_cities", [])
        if code not in unlocked and pos.get("loc_source") in ("virtual_travel", "gnss_live", "lbs_cell"):
            unlocked.append(code)
            self.pet["unlocked_cities"] = unlocked
            snacks = self.pet.get("snacks", {})
            snacks[city["snack"]] = int(snacks.get(city["snack"], 0)) + 2
            self.pet["snacks"] = snacks
            self.pet["xp"] = int(self.pet.get("xp", 0)) + 35
            self.pet["mood"] = _clamp100(self.pet.get("mood", 80) + 12)
            self._sync_level_fields()
            self.storage.save_pet_state(self.pet)
            self.status_ascii = "NEW CITY " + code
            self._say(
                "哇，抵达%s！解锁限定图鉴%s和%s！" % (city["name"], city["dex_pet"], city["snack"]),
                kind="city_" + code,
                force=True,
                speak_hw=speak_hw,
            )
            self._emit_event(
                "city_unlocked",
                {
                    "city_code": code,
                    "city_name": city["name"],
                    "dex_pet": city["dex_pet"],
                    "snack": city["snack"],
                    "landmark": city["landmark"],
                    "lat": pos["lat"],
                    "lon": pos["lon"],
                    "loc_source": pos.get("loc_source", "gnss_live"),
                    "dist_km": dist_km,
                },
            )
            self.ble.refresh_advertisement(self.pet, self.state, self.pet["level"], self._stage_idx())
            return city
        return None

    def _evaluate_physical_state(self, motion_ev=None, speak_hw=True):
        """核心物理世界反向驱动引擎：传感器读数 -> 宠物状态、属性变化与傲娇 TTS 吐槽。"""
        if self.state in (gp_config.STATE_RECORDING_VOICE, gp_config.STATE_PLAYING_VOICE):
            return self.state
        now_ms = gp_clock.ticks_ms()
        prev = self.state
        if self._dizzy_until_ms is not None and gp_clock.ticks_diff(self._dizzy_until_ms, now_ms) > 0:
            self.state = gp_config.STATE_DIZZY
            self._update_leds()
            return self.state
        self._dizzy_until_ms = None
        if motion_ev:
            if motion_ev.get("dizzy"):
                self._dizzy_until_ms = gp_clock.ticks_add(now_ms, 7000)
                self.state = gp_config.STATE_DIZZY
                self.pet["mood"] = _clamp100(self.pet["mood"] - 6)
                self.status_ascii = "DIZZY * @ *"
                self._update_leds()
                self.render_lcd(force=True)
                self.ble.refresh_advertisement(self.pet, self.state, self.pet["level"], self._stage_idx())
                self._say("哎呀摔晕啦，眼前全是小星星，轻点拿我嘛！", kind="dizzy", force=True, speak_hw=speak_hw)
                self._emit_event("pet_dizzy", {"mag_g": motion_ev.get("mag_g", 2.0)})
                return self.state
            added = int(motion_ev.get("steps_added", 0))
            if added > 0:
                self._check_step_day()
                self.pet["total_steps"] = int(self.pet.get("total_steps", 0)) + added
                self.pet["daily_steps"] = int(self.pet.get("daily_steps", 0)) + added
                self.pet["xp"] = int(self.pet.get("xp", 0)) + added
                self.pet["mood"] = _clamp100(self.pet.get("mood", 80) + 1)
                self._sync_level_fields()
                if self.pet["total_steps"] >= self._step_milestone + 20:
                    self._step_milestone = self.pet["total_steps"] // 20 * 20
                    self._say(
                        "太棒啦，已经遛弯%d步啦，探险心情满分！" % self.pet["daily_steps"],
                        kind="walk",
                        force=False,
                        speak_hw=speak_hw,
                    )
                    self._emit_event(
                        "walk_milestone",
                        {"daily_steps": self.pet["daily_steps"], "total_steps": self.pet["total_steps"]},
                    )
            if motion_ev.get("shake") and (not self.sensors.is_dark):
                self.pet["mood"] = _clamp100(self.pet.get("mood", 80) + 5)
                self.pet["intimacy"] = _clamp100(self.pet.get("intimacy", 30) + 2)
                self.pet["xp"] = int(self.pet.get("xp", 0)) + 4
                self._sync_level_fields()
                self.status_ascii = "SHAKE PLAY!"
                self._say("哈哈好痒呀，再陪我摇一摇玩一会儿！", kind="shake", force=False, speak_hw=speak_hw)
                self._emit_event("pet_play_shake", {"mood": self.pet["mood"]})
        if (
            self._banner_until_ms is not None
            and gp_clock.ticks_diff(self._banner_until_ms, now_ms) > 0
            and self.state in (gp_config.STATE_STREETPASS, gp_config.STATE_VISITING)
        ):
            self._update_leds()
            return self.state
        self._banner_until_ms = None
        if self.sensors.is_dark:
            self.state = gp_config.STATE_SLEEPING
            self.pet["energy"] = _clamp100(self.pet.get("energy", 80) + 2)
            self.status_ascii = "Zzz SLEEP"
            if prev != gp_config.STATE_SLEEPING:
                self._say("灯关啦，盖好被子晚安主人，呼呼大睡去咯。", kind="sleep", force=True, speak_hw=speak_hw)
                self._emit_event(
                    "pet_sleep", {"light_v": self.sensors.light_v, "light_label": self.sensors.light_label}
                )
        else:
            if prev == gp_config.STATE_SLEEPING:
                self.pet["energy"] = _clamp100(self.pet.get("energy", 80) + 8)
                self._say("天亮啦，晒到光线精力满满，快带我出去玩！", kind="wake", force=True, speak_hw=speak_hw)
                self._emit_event("pet_wake", {"light_v": self.sensors.light_v, "light_label": self.sensors.light_label})
            t_c = float(self.sensors.temp_c)
            h_pct = float(self.sensors.humi_pct)
            if t_c >= float(self.cfg["hot_temp_c"]):
                self.state = gp_config.STATE_HOT_SWEAT
                self.pet["mood"] = _clamp100(self.pet.get("mood", 80) - 2)
                self.status_ascii = "HOT %.1fC!" % t_c
                if prev != gp_config.STATE_HOT_SWEAT:
                    self._say(
                        "主人屋里%.1f度啦，热得直出汗，快给我吹吹风！" % t_c, kind="hot", force=True, speak_hw=speak_hw
                    )
                    self._emit_event("env_hot_sweat", {"temp_c": t_c, "humi_pct": h_pct})
            elif t_c <= float(self.cfg["cold_temp_c"]):
                self.state = gp_config.STATE_COLD_SHIVER
                self.status_ascii = "COLD %.1fC" % t_c
                if prev != gp_config.STATE_COLD_SHIVER:
                    self._say(
                        "好冷呀才%.1f度，我已经把小红围巾裹紧啦！" % t_c, kind="cold", force=True, speak_hw=speak_hw
                    )
                    self._emit_event("env_cold_shiver", {"temp_c": t_c, "humi_pct": h_pct})
            elif h_pct >= float(self.cfg["humid_pct_hi"]):
                self.state = gp_config.STATE_HUMID_UMBRELLA
                self.status_ascii = "HUMID %d%%" % int(round(h_pct))
                if prev != gp_config.STATE_HUMID_UMBRELLA:
                    self._say(
                        "空气湿度百分之%d好潮呀，撑起小蓝伞防淋湿！" % int(round(h_pct)),
                        kind="humid",
                        force=True,
                        speak_hw=speak_hw,
                    )
                    self._emit_event("env_humid_umbrella", {"temp_c": t_c, "humi_pct": h_pct})
            elif motion_ev and motion_ev.get("walking"):
                self.state = gp_config.STATE_WALKING
                self.status_ascii = "WALK %d STP" % int(self.pet.get("daily_steps", 0))
            else:
                self.state = gp_config.STATE_AWAKE
                if self.sensors.light_code in ("SUNNY", "BRIGHT"):
                    self.pet["energy"] = _clamp100(self.pet.get("energy", 80) + 1)
                self.status_ascii = "HAPPY %.1fC" % t_c
        if self.state != prev:
            self.ble.refresh_advertisement(self.pet, self.state, self.pet["level"], self._stage_idx())
        self._update_leds()
        return self.state

    def feed_pet(self, snack_name=None, speak_hw=True):
        snacks = self.pet.get("snacks", {})
        chosen = snack_name
        if not chosen:
            for k, v in snacks.items():
                if int(v) > 0:
                    chosen = k
                    break
        if not chosen:
            chosen = "能量小鱼干"
        if chosen in snacks and int(snacks[chosen]) > 0:
            snacks[chosen] = int(snacks[chosen]) - 1
            if snacks[chosen] <= 0:
                del snacks[chosen]
        self.pet["snacks"] = snacks
        self.pet["hunger"] = _clamp100(self.pet.get("hunger", 70) + 22)
        self.pet["mood"] = _clamp100(self.pet.get("mood", 70) + 10)
        self.pet["intimacy"] = _clamp100(self.pet.get("intimacy", 30) + 4)
        self.pet["xp"] = int(self.pet.get("xp", 0)) + 12
        self._sync_level_fields()
        self.storage.save_pet_state(self.pet)
        self.status_ascii = "YUM SNACK!"
        self._say("啊呜一口吃掉%s，太香啦谢谢主人！" % chosen, kind="feed", force=True, speak_hw=speak_hw)
        self._emit_event("pet_fed", {"snack": chosen, "hunger": self.pet["hunger"], "mood": self.pet["mood"]})
        self.publish_state()
        return {"ok": True, "snack": chosen, "hunger": self.pet["hunger"], "mood": self.pet["mood"]}

    def pet_interact(self, speak_hw=True):
        self.pet["mood"] = _clamp100(self.pet.get("mood", 70) + 12)
        self.pet["intimacy"] = _clamp100(self.pet.get("intimacy", 30) + 5)
        self.pet["xp"] = int(self.pet.get("xp", 0)) + 8
        self._sync_level_fields()
        self.storage.save_pet_state(self.pet)
        self.status_ascii = "PURR +MOOD"
        self._say("呼噜呼噜，主人摸摸头最舒服啦！", kind="pet", force=True, speak_hw=speak_hw)
        self._emit_event("pet_petted", {"mood": self.pet["mood"], "intimacy": self.pet["intimacy"]})
        self.publish_state()
        return {"ok": True, "mood": self.pet["mood"], "intimacy": self.pet["intimacy"]}

    def _handle_streetpass_peer(self, peer, speak_hw=True):
        """收到 3DS 式 BLE 街头擦肩好友名片：记录名片、互换城市零食、语音提示并上云。"""
        if self._audio_busy() or self.state == gp_config.STATE_DIZZY:
            return None
        self.state = gp_config.STATE_STREETPASS
        self._banner_until_ms = gp_clock.ticks_add(gp_clock.ticks_ms(), 6500)
        self.pet["streetpass_count"] = int(self.pet.get("streetpass_count", 0)) + 1
        self.pet["mood"] = _clamp100(self.pet.get("mood", 80) + 14)
        self.pet["intimacy"] = _clamp100(self.pet.get("intimacy", 30) + 6)
        self.pet["xp"] = int(self.pet.get("xp", 0)) + 25
        gift = peer.get("exchanged_gift") or "擦肩伴手礼"
        snacks = self.pet.get("snacks", {})
        snacks[gift] = int(snacks.get(gift, 0)) + 1
        self.pet["snacks"] = snacks
        peers = [p for p in self.pet.get("streetpass_peers", []) if p.get("peer_id") != peer.get("peer_id")]
        rec = {
            "peer_id": peer.get("peer_id", "ble_peer"),
            "peer_name": peer.get("peer_name", "路过萌宠"),
            "peer_ble_addr": peer.get("peer_ble_addr", ""),
            "peer_city": peer.get("peer_city", "SH"),
            "peer_city_name": peer.get("peer_city_name", "上海"),
            "peer_level": int(peer.get("peer_level", 1)),
            "rssi": int(peer.get("rssi", -60)),
            "exchanged_gift": gift,
            "via": peer.get("via", "ble_gatt"),
            "adv_hex": peer.get("adv_hex", ""),
            "ts": gp_clock.unix_now(),
        }
        peers.insert(0, rec)
        self.pet["streetpass_peers"] = peers[:12]
        self._sync_level_fields()
        self.storage.save_pet_state(self.pet)
        self.status_ascii = "PASS:" + str(rec["peer_name"])[:10]
        self._update_leds()
        self.render_lcd(force=True)
        self._say(
            "街头擦肩成功！遇见附近的%s，互换了名片和%s！" % (rec["peer_name"], gift),
            kind="streetpass",
            force=True,
            speak_hw=speak_hw,
        )
        self._emit_event("ble_streetpass", rec)
        self.publish_state()
        return rec

    def _audio_busy(self):
        return (
            self.audio.recording
            or self.audio.playing_wav
            or self.audio.playing_tts
            or self.state in (gp_config.STATE_PLAYING_VOICE, gp_config.STATE_RECORDING_VOICE)
        )

    def begin_voice_postcard(self, target_pet_id="friend_pet_bj", meta_override=None):
        if self.local_only:
            self.status_ascii = "SETUP CLOUD"
            self.render_lcd(force=True)
            return False, "device_unconfigured"
        if self._audio_busy():
            return (False, "audio_busy")
        if not self.audio.available:
            return False, "audio_unavailable"
        available = self.storage.media_free_bytes()
        if available < 0:
            return False, "media_unavailable"
        need = int(16000 * self.cfg["record_max_s"]) + 44 + 8192
        if available < need and available + max(0, self.storage.wav_size(self.storage.rec_wav_path)) < need:
            return False, "media_full"
        self._rec_target_pet = str(target_pet_id or "friend_pet_bj")
        self._rec_meta_override = dict(meta_override) if isinstance(meta_override, dict) else None
        self.storage.remove_media(self.storage.rec_wav_path)
        (ok, msg) = self.audio.start_record(self.storage.rec_wav_path)
        if not ok:
            return (False, msg)
        self.state = gp_config.STATE_RECORDING_VOICE
        self.status_ascii = "REC POSTCARD"
        self._update_leds()
        self.render_lcd(force=True)
        self.publish_state()
        return (True, "recording")

    def finish_voice_postcard_and_send(self, speak_hw=True):
        if not self.audio.recording:
            return (False, {"error": "not_recording"})
        dur_s = self.audio.stop_record()
        if dur_s is None:
            self.status_ascii = "REC STOP ERROR"
            if not self.audio.recording:
                self.state = gp_config.STATE_AWAKE
                self._update_leds()
                self.render_lcd(force=True)
                self._emit_event("visit_send_failed", {"error": "record_stop_failed"})
            return False, {"error": "record_stop_failed"}
        pos = self.loc.get_position()
        city = gp_geo.get_city_by_code(self.pet.get("current_city", "SH")) or gp_geo.get_city_by_code("SH")
        meta = {
            "from_pet_id": self.cfg["device_id"],
            "from_pet_name": self.cfg["pet_name"],
            "to_pet_id": self._rec_target_pet,
            "from_city": city["code"],
            "from_city_name": city["name"],
            "message_text": "带着%s的%s来串门啦，给你捎了段现场语音！" % (city["name"], city["snack"]),
            "gift_snack": city["snack"],
            "temp_c": self.sensors.temp_c,
            "humi_pct": self.sensors.humi_pct,
            "lat": pos["lat"],
            "lon": pos["lon"],
            "duration_s": dur_s,
        }
        if self._rec_meta_override:
            meta.update(self._rec_meta_override)
        (ok, res) = self.http.upload_voice_postcard(self.storage, meta, self.storage.rec_wav_path)
        self.state = gp_config.STATE_VISITING if ok else gp_config.STATE_AWAKE
        if ok:
            self._banner_until_ms = gp_clock.ticks_add(gp_clock.ticks_ms(), 5000)
            self.pet["visits_sent"] = int(self.pet.get("visits_sent", 0)) + 1
            self.pet["xp"] = int(self.pet.get("xp", 0)) + 20
            self._sync_level_fields()
            self.storage.save_pet_state(self.pet)
            self.status_ascii = "SENT 4G VOICE"
            self._say("跨城语音明信片已经坐着4G特快寄出啦！", kind="visit_sent", force=True, speak_hw=speak_hw)
            self._emit_event(
                "visit_sent",
                {
                    "visit_id": res.get("visit_id"),
                    "to_pet_id": meta["to_pet_id"],
                    "uploaded_bytes": res.get("uploaded_bytes", 0),
                },
            )
        else:
            self.status_ascii = "SEND FAIL"
            self.last_note = "语音明信片发送失败: %s" % str(res.get("error", res))[:80]
            self._emit_event("visit_send_failed", {"error": str(res.get("error", res))[:80]})
        self._update_leds()
        self.render_lcd(force=True)
        self.publish_state()
        return (ok, res)

    def receive_visit_and_play(
        self, visit_id, from_name="远方好友", from_city_name="北京", gift_snack=None, speak_hw=True
    ):
        """成功下载后才计入收件与赠礼。重播时仍播放原声。"""
        if self.local_only:
            return {"ok": False, "play_ok": False, "error": "device_unconfigured"}
        if self._audio_busy():
            return {"ok": False, "play_ok": False, "error": "audio_busy"}
        visit_id = str(visit_id)
        if (not visit_id.strip("._-") or len(visit_id) > 64
                or any(not ("a" <= c <= "z" or "A" <= c <= "Z" or "0" <= c <= "9" or c in "._-") for c in visit_id)):
            return {"ok": False, "play_ok": False, "error": "invalid_visit_id"}
        if self.storage.media_free_bytes() < 0:
            return {"ok": False, "play_ok": False, "error": "media_unavailable"}
        self.state = gp_config.STATE_PLAYING_VOICE
        self.status_ascii = "4G VOICE IN"
        self._update_leds()
        self.render_lcd(force=True)
        dst = self.storage.next_play_wav_path()
        (ok_dl, dl_info) = self.http.download_visit_wav(self.storage, visit_id, dst)
        play_ok = False
        play_msg = ""
        if ok_dl:
            is_new = visit_id not in self.inbox_visits
            self.inbox_visits = [visit_id] + [v for v in self.inbox_visits if v != visit_id][:15]
            self.pet["recent_visits"] = self.inbox_visits
            self.last_voice_visit_id = visit_id
            if is_new:
                self.pet["visits_received"] += 1
                self.pet["mood"] = _clamp100(self.pet["mood"] + 12)
                if gift_snack:
                    gift = str(gift_snack)[:32]
                    snacks = self.pet["snacks"]
                    snacks[gift] = int(snacks.get(gift, 0)) + 1
                self.storage.save_pet_state(self.pet)
                self._say(
                    "收到来自%s的%s跨城串门，还捎来一段原声语音！" % (from_city_name, from_name),
                    kind="visit_in",
                    force=True,
                    speak_hw=speak_hw,
                )
            else:
                self.storage.save_pet_state(self.pet)
            (play_ok, play_msg) = self.audio.start_play_wav(dst, est_duration_s=dl_info.get("duration_s", 5.0))
        if not play_ok:
            self.state = gp_config.STATE_AWAKE
            self.status_ascii = "PLAY FAIL" if ok_dl else "DOWNLOAD FAIL"
            if not ok_dl:
                self.last_note = "语音下载失败: %s" % str(dl_info.get("error", dl_info))[:80]
            elif play_msg:
                self.last_note = "本地播音失败: %s" % str(play_msg)[:80]
            self._update_leds()
        self._emit_event(
            "visit_received" if ok_dl else "visit_download_failed",
            {
                "visit_id": visit_id,
                "from_name": from_name,
                "from_city_name": from_city_name,
                "audio_bytes": dl_info.get("bytes", 0) if ok_dl else 0,
                "play_ok": play_ok,
                "error": "" if ok_dl and play_ok else str(dl_info.get("error", play_msg))[:60],
            },
        )
        self.publish_state()
        return {"ok": ok_dl, "play_ok": play_ok, "download": dl_info}

    def handle_joystick_or_sw(self, action):
        if not action:
            return
        if self._audio_busy() and action != "SW_LONG_END":
            if (
                action == "JOY_CENTER"
                and self.audio.recording
                and self.ui_tab == gp_config.TAB_VISIT
                and self.ui_sel == 2
            ):
                self.finish_voice_postcard_and_send()
            return
        if action == "SW_LONG_START":
            self.begin_voice_postcard(self._rec_target_pet)
            return
        if action == "SW_LONG_END":
            if self.audio.recording:
                self.finish_voice_postcard_and_send()
            return
        if action == "SW_SHORT":
            if self.ui_tab == gp_config.TAB_PET:
                self.pet_interact()
            else:
                self._confirm_tab_action()
            return
        if action == "JOY_LEFT":
            self.ui_tab = (self.ui_tab - 1) % 5
            self.ui_sel = 0
        elif action == "JOY_RIGHT":
            self.ui_tab = (self.ui_tab + 1) % 5
            self.ui_sel = 0
        elif action == "JOY_UP":
            self.ui_sel = max(0, self.ui_sel - 1)
        elif action == "JOY_DOWN":
            max_i = 6 if self.ui_tab == gp_config.TAB_DEX else 3
            self.ui_sel = min(max_i, self.ui_sel + 1)
        elif action == "JOY_CENTER":
            self._confirm_tab_action()
        self.render_lcd(force=True)

    def _confirm_tab_action(self):
        if self.ui_tab == gp_config.TAB_PET:
            self.pet_interact()
        elif self.ui_tab == gp_config.TAB_CARE:
            idx = self.ui_sel % 4
            if idx == 0:
                self.feed_pet()
            elif idx == 1:
                self.pet_interact()
            elif idx == 2:
                self._say(
                    "现在%.1f度，湿度百分之%d，今天走了%d步！" % (self.sensors.temp_c, int(round(self.sensors.humi_pct)), int(self.pet["daily_steps"])),
                    kind="manual_report",
                    force=True,
                )
            elif self.local_only:
                self.status_ascii = "SETUP CLOUD"
                self.render_lcd(force=True)
            else:
                self.publish_state()
        elif self.ui_tab == gp_config.TAB_VISIT:
            if self.local_only:
                self.status_ascii = "SETUP CLOUD"
                self.render_lcd(force=True)
                return
            idx = self.ui_sel % 4
            if idx == 0:
                self._rec_target_pet = "friend_pet_bj"
                self._emit_event("visit_dispatch_req", {"to_pet_id": "friend_pet_bj", "to_city": "BJ"})
                self._say("小猫坐上4G特快去北京找好友串门啦！", kind="visit_go", force=True)
            elif idx == 1:
                self._rec_target_pet = "friend_pet_cd"
                self._emit_event("visit_dispatch_req", {"to_pet_id": "friend_pet_cd", "to_city": "CD"})
                self._say("小猫出发去成都找滚滚竹林猫串门啦！", kind="visit_go", force=True)
            elif idx == 2:
                if self.audio.recording:
                    self.finish_voice_postcard_and_send()
                else:
                    self.begin_voice_postcard(self._rec_target_pet)
            elif idx == 3 and self.last_voice_visit_id:
                self.receive_visit_and_play(self.last_voice_visit_id)
        elif self.ui_tab == gp_config.TAB_PASS:
            self.ble.scan_once_if_supported(1400)
            self.ble.drain_encounters()

    def handle_command(self, cmd):
        if not isinstance(cmd, dict):
            return {"ok": False, "error": "invalid_cmd"}
        act = str(cmd.get("action", "")).strip().lower()
        if act == "feed":
            return self.feed_pet(str(cmd["snack"])[:32] if cmd.get("snack") else None)
        if act == "pet":
            return self.pet_interact()
        if act == "joystick":
            direction = str(cmd.get("dir", "CENTER")).upper()
            self.handle_joystick_or_sw("JOY_" + direction)
            self.publish_state()
            return {"ok": True, "ui_tab": self.ui_tab, "ui_sel": self.ui_sel}
        if act == "tts":
            txt = str(cmd.get("text") or "主人我在呢！")[:90]
            ok = self._say(txt, kind="remote_tts", force=True)
            self.publish_state()
            return {"ok": bool(ok), "spoken": ok, "text": txt}
        if act == "simulate_env":
            try:
                self.sensors.set_env_override(
                    temp_c=cmd.get("temp_c"),
                    humi_pct=cmd.get("humi_pct"),
                    light_v=cmd.get("light_v"),
                    duration_s=cmd.get("duration_s", 35),
                )
            except (ValueError, TypeError, OverflowError):
                return {"ok": False, "error": "invalid_environment"}
            self.sensors.sample_environment()
            self._evaluate_physical_state(speak_hw=True)
            self.render_lcd(force=True)
            self.publish_state()
            return {"ok": True, "state": self.state, "env": self.sensors.get_env_snapshot()}
        if act == "clear_env_override":
            self.sensors.clear_env_override()
            self.sensors.sample_environment()
            self._evaluate_physical_state(speak_hw=False)
            self.render_lcd(force=True)
            self.publish_state()
            return {"ok": True, "state": self.state}
        if act == "walk_steps":
            steps = max(1, min(500, int(cmd.get("steps", 15))))
            ev = {"steps_added": steps, "walking": True, "shake": False, "dizzy": False}
            self._evaluate_physical_state(motion_ev=ev, speak_hw=True)
            self.render_lcd(force=True)
            self.publish_state()
            return {"ok": True, "daily_steps": self.pet["daily_steps"], "total_steps": self.pet["total_steps"]}
        if act == "travel_to":
            lat = cmd.get("lat")
            lon = cmd.get("lon")
            code = cmd.get("city_code")
            if code and (lat is None or lon is None):
                c = gp_geo.get_city_by_code(code)
                if c:
                    (lat, lon) = (c["lat"], c["lon"])
            if lat is not None and lon is not None:
                try:
                    self.loc.set_virtual_position(lat, lon, cmd.get("label", "跨城旅行"))
                except (TypeError, ValueError, OverflowError):
                    return {"ok": False, "error": "invalid_coords"}
                unlocked = self._check_city_unlock(speak_hw=True)
                self.render_lcd(force=True)
                self.publish_state()
                return {"ok": True, "current_city": self.pet["current_city"], "newly_unlocked": unlocked}
            return {"ok": False, "error": "missing_coords"}
        if act == "clear_travel":
            self.loc.clear_virtual_position()
            self._check_city_unlock(speak_hw=False)
            self.render_lcd(force=True)
            self.publish_state()
            return {"ok": True, "current_city": self.pet.get("current_city", "SH")}
        if act == "streetpass_hit":
            if self._audio_busy() or self.state == gp_config.STATE_DIZZY:
                return {"ok": False, "error": "busy"}
            adv_hex = cmd.get("adv_hex")
            if adv_hex:
                peer = self.ble.inject_adv_frame(
                    adv_hex,
                    name=cmd.get("peer_name", ""),
                    addr=cmd.get("peer_ble_addr", ""),
                    rssi=cmd.get("rssi", -54),
                )
                self.ble.drain_encounters()
                return {"ok": peer is not None, "peer": peer}
            peer = {
                "peer_id": str(cmd.get("peer_id", "ble_friend_01")),
                "peer_name": str(cmd.get("peer_name", "街角柚子猫")),
                "peer_ble_addr": str(cmd.get("peer_ble_addr", "c4:8e:21:9a:05:11")),
                "peer_city": str(cmd.get("peer_city", "HZ")),
                "peer_city_name": (gp_geo.get_city_by_code(cmd.get("peer_city", "HZ")) or {"name": "杭州"})["name"],
                "peer_level": int(cmd.get("peer_level", 4)),
                "rssi": int(cmd.get("rssi", -54)),
                "exchanged_gift": str(cmd.get("exchanged_gift", "龙井茶酥")),
                "via": str(cmd.get("via", "ble_gatt")),
            }
            if not self.ble._enqueue_encounter(peer):
                return {"ok": False, "error": "duplicate_or_busy"}
            self.ble.drain_encounters()
            return {"ok": True, "peer": peer}
        if act == "play_visit_voice" and cmd.get("visit_id"):
            return self.receive_visit_and_play(
                cmd["visit_id"],
                from_name=cmd.get("from_pet_name", "远方好友"),
                from_city_name=cmd.get("from_city_name", "北京"),
                gift_snack=cmd.get("gift_snack"),
                speak_hw=True,
            )
        if act == "record_postcard":
            target = str(cmd.get("to_pet_id", "friend_pet_bj"))
            dur = max(2.0, min(8.0, self.cfg["record_max_s"], float(cmd.get("duration_s", 2.8))))
            (ok_r, msg_r) = self.begin_voice_postcard(target_pet_id=target)
            if not ok_r:
                return {"ok": False, "error": msg_r}
            gp_clock.sleep_ms(max(0, int(dur * 1000) - gp_clock.ticks_diff(gp_clock.ticks_ms(), self.audio.record_start_ms)))
            (ok_s, res_s) = self.finish_voice_postcard_and_send(speak_hw=True)
            return {"ok": ok_s, "result": res_s}
        if act == "update_config" and isinstance(cmd.get("config"), dict):
            patch = {}
            for k in gp_config.REMOTE_UPDATABLE_KEYS:
                if k in cmd["config"]:
                    patch[k] = cmd["config"][k]
            if not patch:
                return {"ok": False, "error": "no_supported_thresholds"}
            merged = dict(self.cfg)
            merged.update(patch)
            sanitized = gp_config.sanitize_config(merged)
            th_save = {}
            for k in gp_config.REMOTE_UPDATABLE_KEYS:
                th_save[k] = sanitized[k]
            if not self.storage.save_thresholds(th_save):
                return {"ok": False, "error": "threshold_save_failed"}
            self.cfg.update(sanitized)
            self.audio.apply_volume(self.cfg["speaker_volume"], self.cfg["tts_speed"], self.cfg["tts_volume"])
            self.sensors.pedometer.update_thresholds(
                self.cfg["step_delta_g"], self.cfg["shake_delta_g"], self.cfg["dizzy_delta_g"]
            )
            self.sensors.sample_environment()
            self._evaluate_physical_state(speak_hw=True)
            self.render_lcd(force=True)
            self.publish_state()
            return {
                "ok": True,
                "thresholds": {
                    "hot_temp_c": self.cfg["hot_temp_c"],
                    "cold_temp_c": self.cfg["cold_temp_c"],
                    "humid_pct_hi": self.cfg["humid_pct_hi"],
                    "dark_sleep_v": self.cfg["dark_sleep_v"],
                    "bright_wake_v": self.cfg["bright_wake_v"],
                    "speaker_volume": self.cfg["speaker_volume"],
                },
            }
        if act == "ping":
            self.publish_state()
            return {"ok": True}
        return {"ok": False, "error": "unknown_action"}

    def build_state_payload(self):
        env = self.sensors.get_env_snapshot()
        pos = self.loc.get_position()
        ble_st = self.ble.get_status()
        cur_city = gp_geo.get_city_by_code(self.pet.get("current_city", "SH")) or gp_geo.get_city_by_code("SH")
        return {
            "device_id": self.cfg["device_id"],
            "pet_name": self.cfg["pet_name"],
            "pet_ascii_name": self.cfg["pet_ascii_name"],
            "owner_name": self.cfg["owner_name"],
            "fw_version": gp_config.FW_VERSION,
            "state": self.state,
            "ui_tab": self.ui_tab,
            "ui_tab_name": gp_config.TAB_NAMES[self.ui_tab % 5],
            "ui_sel": self.ui_sel,
            "status_ascii": self.status_ascii,
            "last_speech": self.pet.get("last_speech", ""),
            "note": self.last_note,
            "hunger": self.pet["hunger"],
            "mood": self.pet["mood"],
            "energy": self.pet["energy"],
            "intimacy": self.pet["intimacy"],
            "xp": self.pet["xp"],
            "level": self.pet["level"],
            "stage_code": self.pet["stage_code"],
            "stage_cn": self.pet["stage_cn"],
            "total_steps": self.pet["total_steps"],
            "daily_steps": self.pet["daily_steps"],
            "current_city": cur_city["code"],
            "current_city_name": cur_city["name"],
            "current_landmark": cur_city["landmark"],
            "unlocked_cities": self.pet["unlocked_cities"],
            "snacks": self.pet["snacks"],
            "streetpass_count": self.pet["streetpass_count"],
            "streetpass_peers": self.pet["streetpass_peers"][:6],
            "visits_sent": self.pet["visits_sent"],
            "visits_received": self.pet["visits_received"],
            "temp_c": env["temp_c"],
            "humi_pct": env["humi_pct"],
            "light_v": env["light_v"],
            "light_lux": env["light_lux"],
            "light_label": env["light_label"],
            "light_code": env["light_code"],
            "is_dark": env["is_dark"],
            "acc_g": env["acc_g"],
            "has_aht20": env["has_aht20"],
            "has_imu": env["has_imu"],
            "has_joystick": env["has_joystick"],
            "ble_scanner_available": self.ble.scanner_available,
            "has_lbs": self.loc.has_lbs,
            "gnss_started": self.loc.gnss_started,
            "env_simulated": self.sensors.env_override is not None,
            "mqtt_tls": self.net.mqtt_online and self.net._mqtt_tls is not None,
            "location_age_s": pos.get("location_age_s", 0),
            "gcj_lat": pos.get("gcj_lat"),
            "gcj_lon": pos.get("gcj_lon"),
            "lat": pos["lat"],
            "lon": pos["lon"],
            "loc_source": pos.get("loc_source", "home_fallback"),
            "satellites": pos.get("satellites", 0),
            "ble_ready": ble_st["ble_ready"],
            "ble_addr": ble_st["ble_addr"],
            "ble_mode": ble_st["ble_mode"],
            "ble_adv_hex": ble_st["adv_hex"],
            "net_online": self.net.net_online,
            "mqtt_online": self.net.mqtt_online,
            "active_broker": self.net.active_broker,
            "ip_addr": self.net.ip_addr,
            "rsrp": self.net.rsrp,
            "csq": self.net.csq,
            "sinr": self.net.sinr,
            "audio_available": self.audio.available,
            "lcd_available": self.lcd.available,
            "media": self.storage.media_name,
            "media_free_bytes": self.storage.media_free_bytes(),
            "mem_free_bytes": gc.mem_free() if hasattr(gc, "mem_free") else 0,
            "thresholds": {
                "hot_temp_c": self.cfg["hot_temp_c"],
                "cold_temp_c": self.cfg["cold_temp_c"],
                "humid_pct_hi": self.cfg["humid_pct_hi"],
                "dark_sleep_v": self.cfg["dark_sleep_v"],
                "bright_wake_v": self.cfg["bright_wake_v"],
                "speaker_volume": self.cfg["speaker_volume"],
            },
            "ts": gp_clock.unix_now(),
        }

    def publish_state(self):
        if self.ble.server_ready:
            self.ble.refresh_advertisement(self.pet, self.state, self.pet["level"], self._stage_idx())
        return self.net.publish_json("state", self.build_state_payload())

    def render_lcd(self, force=False):
        return self.lcd.render(
            self.state,
            self.pet,
            self.sensors.get_env_snapshot(),
            {
                "tab": self.ui_tab,
                "sel": self.ui_sel,
                "status_ascii": self.status_ascii,
                "local_only": self.local_only,
                "rec_s": self.audio.record_elapsed_s(),
                "ble_addr": self.ble.ble_addr,
            },
            net_ok=self.net.net_online,
            ble_ok=self.ble.server_ready,
            force=force,
        )

    def step_once(self):
        now_ms = gp_clock.ticks_ms()
        self.net.poll()
        while self._cmd_queue and not self._audio_busy():
            try:
                self.handle_command(self._cmd_queue.pop(0))
            except (ValueError, TypeError, KeyError, OverflowError, IndexError, OSError) as err:
                print("[CMD] invalid:", type(err).__name__)
        if not self._audio_busy() and self.state != gp_config.STATE_DIZZY:
            self.ble.drain_encounters()
            self.ble.poll_refresh(self.pet, self.state, self.pet["level"], self._stage_idx())
        if self.audio.recording:
            pending = self.audio.stop_pending_ms
            if ((pending is not None and gp_clock.ticks_diff(gp_clock.ticks_ms(), pending) >= 500)
                    or (pending is None and self.audio.record_elapsed_s() >= float(self.cfg["record_max_s"]))):
                self.finish_voice_postcard_and_send()
        if self.state == gp_config.STATE_PLAYING_VOICE and self.audio.poll_playback_finished():
            completed = getattr(self.audio, "play_completed", True)
            self.state = gp_config.STATE_AWAKE
            self.last_note = "好友跨城原声语音播放完毕" if completed else "好友语音播放结束（未收到硬件完成回调）"
            self._evaluate_physical_state(speak_hw=False)
            self._emit_event("visit_play_done", {"visit_id": self.last_voice_visit_id, "completed": bool(completed)})
            self.publish_state()
        act = self.sensors.poll_controls()
        if act:
            self.handle_joystick_or_sw(act)
        motion_ev = self.sensors.sample_motion()
        env_due = gp_clock.ticks_diff(now_ms, self._last_env_ms) >= 1500
        if env_due:
            self._last_env_ms = now_ms
            self.sensors.sample_environment()
        expired = ((self._dizzy_until_ms is not None and gp_clock.ticks_diff(now_ms, self._dizzy_until_ms) >= 0)
                   or (self._banner_until_ms is not None and gp_clock.ticks_diff(now_ms, self._banner_until_ms) >= 0))
        if env_due or expired or motion_ev["steps_added"] or motion_ev["shake"] or motion_ev["dizzy"]:
            self._evaluate_physical_state(motion_ev=motion_ev, speak_hw=True)
        if self.audio.recording:
            self.render_lcd(force=False)
            return
        if gp_clock.ticks_diff(now_ms, self._last_decay_ms) >= 60000:
            self._last_decay_ms = now_ms
            if self.state != gp_config.STATE_SLEEPING:
                self.pet["hunger"] = _clamp100(self.pet["hunger"] - 1)
                self.pet["energy"] = _clamp100(self.pet["energy"] - 1)
        if gp_clock.ticks_diff(now_ms, self._last_gnss_ms) >= 12000:
            self._last_gnss_ms = now_ms
            if not self.loc.gnss_started:
                self.loc.start_gnss()
            got = self.loc.poll_gnss_once()
            if got is None and self.loc.has_lbs:
                self.loc.poll_lbs_once()
            self._check_city_unlock(speak_hw=True)
        ble_iv = int(self.cfg.get("ble_scan_interval_s", 14)) * 1000
        if self.ble.scanner_available and gp_clock.ticks_diff(now_ms, self._last_ble_scan_ms) >= ble_iv:
            self._last_ble_scan_ms = now_ms
            if not self._audio_busy() and self.state != gp_config.STATE_DIZZY:
                self.ble.scan_once_if_supported(1500)
                self.ble.drain_encounters()
        tele_iv = int(self.cfg.get("telemetry_interval_s", 8)) * 1000
        if gp_clock.ticks_diff(now_ms, self._last_tele_ms) >= tele_iv:
            self._last_tele_ms = now_ms
            gc.collect()
            self.net.query_cellular()
            self._sync_clock()
            if self.net.net_online and gp_clock.is_clock_valid() and not self.net.mqtt_online:
                self.net.connect(force=False)
            self.publish_state()
            gc.collect()
        save_iv = int(self.cfg.get("save_interval_s", 30)) * 1000
        if gp_clock.ticks_diff(now_ms, self._last_save_ms) >= save_iv:
            self._last_save_ms = now_ms
            self.storage.save_pet_state(self.pet)
        self.render_lcd(force=False)

    def run_cycle(self):
        start = gp_clock.ticks_ms()
        self.step_once()
        elapsed = gp_clock.ticks_diff(gp_clock.ticks_ms(), start)
        gp_clock.sleep_ms(max(1, 120 - elapsed))

    def run_forever(self):
        self.boot()
        try:
            while True:
                self.run_cycle()
        finally:
            if self.audio.recording:
                self.audio.stop_record()
            self.storage.save_pet_state(self.pet)
            self.audio.stop_all_playback()
            self.ble.stop()
            self.sensors.set_leds(0, 0, 0)
