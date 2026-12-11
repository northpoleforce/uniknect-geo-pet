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
    - 4G 跨城串门与语音明信片：录制 8kHz MIC1 语音经 4G HTTPS 捎给好友，收到串门自动拉取并原声回放；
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
        merged = dict(gp_config.DEFAULT_CONFIG)
        merged.update(saved_cfg)
        if isinstance(cfg_override, dict):
            merged.update(cfg_override)
        self.cfg = gp_config.sanitize_config(merged)

        self.pet = self.storage.load_pet_state()
        self._sync_level_fields()

        self.sensors = gp_sensors.GeoPetSensors(self.cfg, mock_mode=mock_hw)
        self.audio = gp_audio.GeoPetAudio(
            audio_cls=audio_cls,
            speaker_volume=self.cfg["speaker_volume"],
            tts_speed=self.cfg["tts_speed"],
            tts_volume=self.cfg["tts_volume"],
        )
        self.lcd = gp_lcd.GeoPetLCD(enabled=self.cfg["enable_lcd"], lcd_obj=lcd_obj)
        self.loc = gp_comms.LocationEngine(self.storage, self.cfg, gnss_cls=gnss_cls, lbs_cls=lbs_cls)
        self.http = gp_comms.GeoPetHttpClient(self.cfg, socket_factory=socket_factory)
        self.net = gp_comms.GeoPetNetworkLink(
            self.cfg, on_cmd_cb=self._queue_cmd, net_cls=net_cls, mqtt_factory=mqtt_factory
        )
        self.ble = gp_ble_pass.StreetPassBLE(
            self.cfg, on_encounter_cb=self._handle_streetpass_peer, ble_cls=ble_cls, blec_cls=blec_cls
        )

        self.state = gp_config.STATE_AWAKE
        self.ui_tab = gp_config.TAB_PET
        self.ui_sel = 0
        self.status_ascii = "READY"
        self.last_note = "现世拓麻歌子已唤醒"
        self.last_voice_visit_id = None
        self.inbox_visits = []
        self._cmd_queue = []

        self._last_tts_ts = 0
        self._last_tts_kind = ""
        self._last_env_ms = 0
        self._last_tele_ms = 0
        self._last_gnss_ms = 0
        self._last_save_ms = 0
        self._last_ble_scan_ms = 0
        self._last_decay_ms = 0
        self._dizzy_until_ms = 0
        self._banner_until_ms = 0
        self._step_milestone = (int(self.pet.get("total_steps", 0)) // 20) * 20
        self._rec_target_pet = "friend_pet_bj"
        self._rec_meta_override = None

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
        if isinstance(cmd, dict):
            self._cmd_queue.append(cmd)

    def _say(self, text, kind="general", force=False, speak_hw=True):
        self.pet["last_speech"] = str(text)[:96]
        self.last_note = str(text)[:110]
        now = gp_clock.unix_now()
        cd = int(self.cfg.get("tts_cooldown_s", 35))
        if (not force) and kind == self._last_tts_kind and (now - self._last_tts_ts) < cd:
            return False
        self._last_tts_ts = now
        self._last_tts_kind = kind
        if speak_hw and self.audio.available and (not self.audio.recording):
            return self.audio.speak_tts_blocking(text)
        return False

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
        self.net.query_cellular()
        if self.net.net_online and (not gp_clock.is_clock_valid()):
            gp_clock.sync_rtc_via_http()
        self.loc.start_gnss()
        self.loc.poll_gnss_once()
        self._check_city_unlock(speak_hw=False)
        self.net.connect(force=True)
        self.ble.start(self.pet, mood_state=self.state, level=self.pet["level"], stage_idx=self._stage_idx())
        self._evaluate_physical_state(speak_hw=False)
        self._update_leds()
        self.render_lcd(force=True)
        self.publish_state()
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
        self.pet["current_city"] = code
        unlocked = self.pet.get("unlocked_cities", [])
        if code not in unlocked:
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

        # 1. LIS2DH12 跌落头晕 / 晃动陪玩 / 走路遛弯
        if motion_ev:
            if motion_ev.get("dizzy"):
                self._dizzy_until_ms = now_ms + 7000
                self.state = gp_config.STATE_DIZZY
                self.pet["mood"] = _clamp100(self.pet["mood"] - 6)
                self.status_ascii = "DIZZY * @ *"
                self._say("哎呀摔晕啦，眼前全是小星星，轻点拿我嘛！", kind="dizzy", force=True, speak_hw=speak_hw)
                self._emit_event("pet_dizzy", {"mag_g": motion_ev.get("mag_g", 2.0)})
                self._update_leds()
                return self.state

            added = int(motion_ev.get("steps_added", 0))
            if added > 0:
                self.pet["total_steps"] = int(self.pet.get("total_steps", 0)) + added
                self.pet["daily_steps"] = int(self.pet.get("daily_steps", 0)) + added
                self.pet["xp"] = int(self.pet.get("xp", 0)) + added
                self.pet["mood"] = _clamp100(self.pet.get("mood", 80) + 1)
                self._sync_level_fields()
                if self.pet["total_steps"] >= self._step_milestone + 20:
                    self._step_milestone = (self.pet["total_steps"] // 20) * 20
                    self._say(
                        "太棒啦，已经遛弯%d步啦，探险心情满分！" % self.pet["daily_steps"],
                        kind="walk",
                        force=False,
                        speak_hw=speak_hw,
                    )
                    self._emit_event("walk_milestone", {"daily_steps": self.pet["daily_steps"], "total_steps": self.pet["total_steps"]})

            if motion_ev.get("shake") and (not self.sensors.is_dark):
                self.pet["mood"] = _clamp100(self.pet.get("mood", 80) + 5)
                self.pet["intimacy"] = _clamp100(self.pet.get("intimacy", 30) + 2)
                self.pet["xp"] = int(self.pet.get("xp", 0)) + 4
                self._sync_level_fields()
                self.status_ascii = "SHAKE PLAY!"
                self._say("哈哈好痒呀，再陪我摇一摇玩一会儿！", kind="shake", force=False, speak_hw=speak_hw)
                self._emit_event("pet_play_shake", {"mood": self.pet["mood"]})

        if gp_clock.ticks_diff(self._dizzy_until_ms, now_ms) > 0:
            self.state = gp_config.STATE_DIZZY
            self._update_leds()
            return self.state

        if gp_clock.ticks_diff(self._banner_until_ms, now_ms) > 0 and self.state in (
            gp_config.STATE_STREETPASS,
            gp_config.STATE_VISITING,
        ):
            self._update_leds()
            return self.state

        # 2. GL5528 关灯/装进口袋自动睡觉，见光唤醒并恢复精力
        if self.sensors.is_dark:
            self.state = gp_config.STATE_SLEEPING
            self.pet["energy"] = _clamp100(self.pet.get("energy", 80) + 2)
            self.status_ascii = "Zzz SLEEP"
            if prev != gp_config.STATE_SLEEPING:
                self._say("灯关啦，盖好被子晚安主人，呼呼大睡去咯。", kind="sleep", force=True, speak_hw=speak_hw)
                self._emit_event("pet_sleep", {"light_v": self.sensors.light_v, "light_label": self.sensors.light_label})
        else:
            if prev == gp_config.STATE_SLEEPING:
                self.pet["energy"] = _clamp100(self.pet.get("energy", 80) + 8)
                self._say("天亮啦，晒到光线精力满满，快带我出去玩！", kind="wake", force=True, speak_hw=speak_hw)
                self._emit_event("pet_wake", {"light_v": self.sensors.light_v, "light_label": self.sensors.light_label})

            # 3. AHT20 温湿度反向驱动：热出汗 / 冷发抖 / 潮湿撑伞
            t_c = float(self.sensors.temp_c)
            h_pct = float(self.sensors.humi_pct)
            if t_c >= float(self.cfg["hot_temp_c"]):
                self.state = gp_config.STATE_HOT_SWEAT
                self.pet["mood"] = _clamp100(self.pet.get("mood", 80) - 2)
                self.status_ascii = "HOT %.1fC!" % t_c
                if prev != gp_config.STATE_HOT_SWEAT:
                    self._say(
                        "主人屋里%.1f度啦，热得直出汗，快给我吹吹风！" % t_c,
                        kind="hot",
                        force=True,
                        speak_hw=speak_hw,
                    )
                    self._emit_event("env_hot_sweat", {"temp_c": t_c, "humi_pct": h_pct})
            elif t_c <= float(self.cfg["cold_temp_c"]):
                self.state = gp_config.STATE_COLD_SHIVER
                self.status_ascii = "COLD %.1fC" % t_c
                if prev != gp_config.STATE_COLD_SHIVER:
                    self._say(
                        "好冷呀才%.1f度，我已经把小红围巾裹紧啦！" % t_c,
                        kind="cold",
                        force=True,
                        speak_hw=speak_hw,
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
        self.state = gp_config.STATE_STREETPASS
        self._banner_until_ms = gp_clock.ticks_ms() + 6500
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

    def begin_voice_postcard(self, target_pet_id="friend_pet_bj", meta_override=None):
        self._rec_target_pet = str(target_pet_id or "friend_pet_bj")
        self._rec_meta_override = dict(meta_override) if isinstance(meta_override, dict) else None
        self.storage.remove_media(self.storage.rec_wav_path)
        ok, msg = self.audio.start_record(self.storage.rec_wav_path)
        if not ok:
            return False, msg
        self.state = gp_config.STATE_RECORDING_VOICE
        self.status_ascii = "REC POSTCARD"
        self._update_leds()
        self.render_lcd(force=True)
        self.publish_state()
        return True, "recording"

    def finish_voice_postcard_and_send(self, speak_hw=True):
        dur_s = self.audio.stop_record()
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

        ok, res = self.http.upload_voice_postcard(self.storage, meta, self.storage.rec_wav_path)
        self.state = gp_config.STATE_VISITING if ok else gp_config.STATE_AWAKE
        if ok:
            self._banner_until_ms = gp_clock.ticks_ms() + 5000
            self.pet["visits_sent"] = int(self.pet.get("visits_sent", 0)) + 1
            self.pet["xp"] = int(self.pet.get("xp", 0)) + 20
            self._sync_level_fields()
            self.storage.save_pet_state(self.pet)
            self.status_ascii = "SENT 4G VOICE"
            self._say("跨城语音明信片已经坐着4G特快寄出啦！", kind="visit_sent", force=True, speak_hw=speak_hw)
            self._emit_event("visit_sent", {"visit_id": res.get("visit_id"), "to_pet_id": meta["to_pet_id"], "uploaded_bytes": res.get("uploaded_bytes", 0)})
        else:
            self.status_ascii = "SEND FAIL"
        self._update_leds()
        self.render_lcd(force=True)
        self.publish_state()
        return ok, res

    def receive_visit_and_play(self, visit_id, from_name="远方好友", from_city_name="北京", gift_snack=None, speak_hw=True):
        """收到 4G 跨城好友串门：先 TTS 念出来信信息，再 8KB Range 流式拉取 WAV 并原声回放。"""
        self.state = gp_config.STATE_PLAYING_VOICE
        self.status_ascii = "4G VOICE IN"
        self._update_leds()
        self.render_lcd(force=True)

        dst = self.storage.next_play_wav_path()
        ok_dl, dl_info = self.http.download_visit_wav(self.storage, visit_id, dst)
        self.pet["visits_received"] = int(self.pet.get("visits_received", 0)) + 1
        self.pet["mood"] = _clamp100(self.pet.get("mood", 80) + 12)
        if gift_snack:
            snacks = self.pet.get("snacks", {})
            snacks[gift_snack] = int(snacks.get(gift_snack, 0)) + 1
            self.pet["snacks"] = snacks
        self.last_voice_visit_id = str(visit_id)
        self.storage.save_pet_state(self.pet)

        intro = "收到来自%s的%s跨城串门，还捎来一段原声语音！" % (from_city_name, from_name)
        self._say(intro, kind="visit_in", force=True, speak_hw=speak_hw)

        play_ok = False
        if ok_dl:
            play_ok, _ = self.audio.start_play_wav(dst, est_duration_s=dl_info.get("duration_s", 5.0))
        else:
            self.state = gp_config.STATE_AWAKE
        self._emit_event(
            "visit_received",
            {
                "visit_id": visit_id,
                "from_name": from_name,
                "from_city_name": from_city_name,
                "audio_bytes": dl_info.get("bytes", 0) if ok_dl else 0,
                "play_ok": play_ok,
            },
        )
        self.publish_state()
        return {"ok": ok_dl, "play_ok": play_ok, "download": dl_info}

    def handle_joystick_or_sw(self, action):
        if not action:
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
            else:
                self.publish_state()
        elif self.ui_tab == gp_config.TAB_VISIT:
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
            return self.feed_pet(cmd.get("snack"))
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
            return {"ok": True, "spoken": ok, "text": txt}
        if act == "simulate_env":
            self.sensors.set_env_override(
                temp_c=cmd.get("temp_c"),
                humi_pct=cmd.get("humi_pct"),
                light_v=cmd.get("light_v"),
                duration_s=cmd.get("duration_s", 35),
            )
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
                    lat, lon = c["lat"], c["lon"]
            if lat is not None and lon is not None:
                self.loc.set_virtual_position(float(lat), float(lon), cmd.get("label", "跨城旅行"))
                unlocked = self._check_city_unlock(speak_hw=True)
                self.render_lcd(force=True)
                self.publish_state()
                return {"ok": True, "current_city": self.pet["current_city"], "newly_unlocked": unlocked}
            return {"ok": False, "error": "missing_coords"}
        if act == "clear_travel":
            self.loc.clear_virtual_position()
            self.publish_state()
            return {"ok": True}
        if act == "streetpass_hit":
            adv_hex = cmd.get("adv_hex")
            if adv_hex:
                peer = self.ble.inject_adv_frame(
                    adv_hex,
                    name=cmd.get("peer_name", ""),
                    addr=cmd.get("peer_ble_addr", ""),
                    rssi=cmd.get("rssi", -54),
                    cooldown_s=0,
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
            rec = self._handle_streetpass_peer(peer, speak_hw=True)
            return {"ok": True, "peer": rec}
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
            dur = max(2.0, min(8.0, float(cmd.get("duration_s", 2.8))))
            ok_r, msg_r = self.begin_voice_postcard(target_pet_id=target)
            if not ok_r:
                return {"ok": False, "error": msg_r}
            gp_clock.sleep_ms(int(dur * 1000))
            ok_s, res_s = self.finish_voice_postcard_and_send(speak_hw=True)
            return {"ok": ok_s, "result": res_s}
        if act == "update_config" and isinstance(cmd.get("config"), dict):
            merged = dict(self.cfg)
            merged.update(cmd["config"])
            self.cfg = gp_config.sanitize_config(merged)
            self.storage.save_config(self.cfg)
            self.audio.apply_volume(self.cfg["speaker_volume"], self.cfg["tts_speed"], self.cfg["tts_volume"])
            self.sensors.pedometer.update_thresholds(
                self.cfg["step_delta_g"], self.cfg["shake_delta_g"], self.cfg["dizzy_delta_g"]
            )
            self.publish_state()
            return {"ok": True, "config": self.cfg}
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
                "speaker_volume": self.cfg["speaker_volume"],
            },
            "ts": gp_clock.unix_now(),
        }

    def publish_state(self):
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
                "rec_s": self.audio.record_elapsed_s(),
                "ble_addr": self.ble.ble_addr,
            },
            net_ok=self.net.net_online,
            ble_ok=self.ble.server_ready,
            force=force,
        )

    def step_once(self):
        now_ms = gp_clock.ticks_ms()

        # 1. 轮询 MQTT 下行指令与 BLE 擦肩收件箱
        self.net.poll()
        while self._cmd_queue:
            self.handle_command(self._cmd_queue.pop(0))
        self.ble.drain_encounters()

        # 2. 轮询录音时长上限与原声播放结束
        if self.audio.recording and self.audio.record_elapsed_s() >= float(self.cfg["record_max_s"]):
            self.finish_voice_postcard_and_send()
        if self.state == gp_config.STATE_PLAYING_VOICE and self.audio.poll_playback_finished():
            self.state = gp_config.STATE_AWAKE
            self._evaluate_physical_state(speak_hw=False)
            self.publish_state()

        # 3. 实体五向摇杆与蓝键 SW 交互
        act = self.sensors.poll_controls()
        if act:
            self.handle_joystick_or_sw(act)

        # 4. 高频三轴计步/晃动/跌落检测
        motion_ev = self.sensors.sample_motion()
        if motion_ev["steps_added"] or motion_ev["shake"] or motion_ev["dizzy"]:
            self._evaluate_physical_state(motion_ev=motion_ev, speak_hw=True)

        # 5. 周期温湿度与光敏采样 (1.5s)
        if gp_clock.ticks_diff(now_ms, self._last_env_ms) >= 1500:
            self._last_env_ms = now_ms
            self.sensors.sample_environment()
            self._evaluate_physical_state(motion_ev=motion_ev, speak_hw=True)

        # 6. 周期养成自然消耗 (60s)
        if gp_clock.ticks_diff(now_ms, self._last_decay_ms) >= 60000:
            self._last_decay_ms = now_ms
            if self.state != gp_config.STATE_SLEEPING:
                self.pet["hunger"] = _clamp100(self.pet["hunger"] - 1)
                self.pet["energy"] = _clamp100(self.pet["energy"] - 1)

        # 7. GNSS/LBS 周期定位与城市图鉴解锁 (12s)
        if gp_clock.ticks_diff(now_ms, self._last_gnss_ms) >= 12000:
            self._last_gnss_ms = now_ms
            got = self.loc.poll_gnss_once()
            if got is None and self.loc.has_lbs:
                self.loc.poll_lbs_once()
            self._check_city_unlock(speak_hw=True)

        # 8. BLEClient 兼容周期扫描 (仅在固件提供 BLEClient 时执行)
        ble_iv = int(self.cfg.get("ble_scan_interval_s", 14)) * 1000
        if self.ble.scanner_available and gp_clock.ticks_diff(now_ms, self._last_ble_scan_ms) >= ble_iv:
            self._last_ble_scan_ms = now_ms
            if not self.audio.recording:
                self.ble.scan_once_if_supported(1500)
                self.ble.drain_encounters()

        # 9. 4G MQTT 心跳与遥测上报
        tele_iv = int(self.cfg.get("telemetry_interval_s", 8)) * 1000
        if gp_clock.ticks_diff(now_ms, self._last_tele_ms) >= tele_iv:
            self._last_tele_ms = now_ms
            self.net.query_cellular()
            if not self.net.mqtt_online:
                self.net.connect(force=False)
            self.publish_state()
            gc.collect()

        # 10. 定期写盘防断电丢养成进度
        save_iv = int(self.cfg.get("save_interval_s", 30)) * 1000
        if gp_clock.ticks_diff(now_ms, self._last_save_ms) >= save_iv:
            self._last_save_ms = now_ms
            self.storage.save_pet_state(self.pet)

        self.render_lcd(force=False)

    def run_forever(self):
        self.boot()
        try:
            while True:
                self.step_once()
                gp_clock.sleep_ms(120)
        finally:
            self.storage.save_pet_state(self.pet)
            self.audio.stop_all_playback()
            self.ble.stop()
            self.sensors.set_leds(0, 0, 0)
