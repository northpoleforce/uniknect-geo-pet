# gp_lcd.py - 1.8 寸 ST7735S (160x128 RGB565) 现世拓麻歌子轻量化像素宠物渲染器（五向摇杆 5 屏交互）

import gp_clock
import gp_config
import gp_geo


class GeoPetLCD:
    def __init__(self, enabled=True, lcd_obj=None):
        self.enabled = bool(enabled)
        self.lcd = lcd_obj
        self.available = lcd_obj is not None
        self._last_draw_ms = None
        self._frame = 0
        self._layout = None
        self._direct = False
        if self.enabled and self.lcd is None:
            self._init_lcd()

    def _init_lcd(self):
        try:
            import machine
            from st7735 import LCD
            spi = machine.SPI(1, baudrate=10000000, polarity=0, phase=0)
            self.lcd = LCD(spi, dc_pin=gp_config.PIN_LCD_DC, cs_pin=gp_config.PIN_LCD_CS)
            self.lcd.set_rotation(1)
            # This ST7735 driver normally opens a new window for every row.
            self._direct = (
                self.lcd.WIDTH == 160 and self.lcd.HEIGHT == 128
                and getattr(self.lcd, "RAMWR", None) == 0x2C
                and all(hasattr(self.lcd, k) for k in ("set_address_window", "write_command", "spi", "cs", "dc"))
            )
            self.available = True
            self.draw_boot_banner()
        except Exception as e:
            print("[LCD] skip:", e)
            self.available = False

    def _c(self, r, g, b):
        if self.lcd is not None and hasattr(self.lcd, "COLOR565"):
            return self.lcd.COLOR565(r, g, b)
        return ((r & 0xF8) << 8) | ((g & 0xFC) << 3) | (b >> 3)

    def _fill(self, x, y, w, h, color):
        lcd = self.lcd
        if self._direct:
            try:
                # Inclusive coordinates. The driver handles panel offsets/rotation.
                count = w * h
                block = min(count, 512)
                buf = bytes((color >> 8, color & 255)) * block
                lcd.set_address_window(x, y, x + w - 1, y + h - 1)
                lcd.write_command(lcd.RAMWR)
                lcd.dc.value(1)
                lcd.cs.value(0)
                while count >= block:
                    lcd.spi.write(buf)
                    count -= block
                if count:
                    lcd.spi.write(memoryview(buf)[:count * 2])
                return
            except Exception:
                self._direct = False
            finally:
                lcd.cs.value(1)
        lcd.fill_rectangle(x, y, w, h, color)

    def draw_boot_banner(self):
        if not self.available:
            return
        try:
            bg = self._c(244, 245, 247)
            ink = self._c(23, 26, 32)
            blue = self._c(62, 106, 225)
            muted = self._c(92, 94, 98)
            self._fill(0, 0, 160, 128, bg)
            self._fill(4, 4, 152, 1, blue)
            self._fill(4, 123, 152, 1, blue)
            self._fill(4, 5, 1, 118, blue)
            self._fill(155, 5, 1, 118, blue)
            self.lcd.show_string(14, 22, "GEO-TAMAGOTCHI", ink, bg, 16)
            self.lcd.show_string(14, 48, "4G Real-World Pet", blue, bg, 12)
            self.lcd.show_string(14, 70, "AHT20 + GL55 + IMU", muted, bg, 12)
            self.lcd.show_string(14, 92, "GNSS + BLE StreetPass", muted, bg, 12)
            self.lcd.flush()
        except Exception:
            pass

    def _draw_top(self, tab_idx, net_ok, ble_ok, city_code):
        bar = self._c(23, 26, 32)
        self._fill(0, 0, 160, 16, bar)
        lbl = "%s %s" % (gp_config.TAB_NAMES[tab_idx % 5], str(city_code or "SH"))
        self.lcd.show_string(4, 2, lbl[:11], self.lcd.WHITE, bar, 12)
        rf = "%s%s" % ("4G" if net_ok else "--", " B" if ble_ok else " .")
        self.lcd.show_string(118, 2, rf, self._c(126, 214, 178) if net_ok else self._c(140, 150, 165), bar, 12)

    def _draw_cat(self, cx, cy, state, is_night):
        out = self._c(210, 220, 236) if is_night else self._c(28, 32, 42)
        body = self._c(255, 224, 214) if state == gp_config.STATE_HOT_SWEAT else self._c(255, 255, 255)
        ear = self._c(232, 162, 168)
        f = self._fill
        # 耳朵与头部
        f(cx - 16, cy - 22, 8, 9, out)
        f(cx - 14, cy - 20, 4, 6, ear)
        f(cx + 8, cy - 22, 8, 9, out)
        f(cx + 10, cy - 20, 4, 6, ear)
        f(cx - 18, cy - 14, 36, 24, out)
        f(cx - 16, cy - 12, 32, 20, body)
        # 身体与小爪
        f(cx - 13, cy + 10, 26, 15, out)
        f(cx - 11, cy + 11, 22, 13, body)
        step = (2 if (self._frame % 2 == 0) else -2) if state == gp_config.STATE_WALKING else 0
        f(cx - 10 + step, cy + 24, 6, 4, out)
        f(cx + 4 - step, cy + 24, 6, 4, out)
        # 表情与被窝/特效
        if is_night:
            f(cx - 9, cy - 4, 5, 2, out)
            f(cx + 4, cy - 4, 5, 2, out)
            f(cx - 17, cy + 11, 34, 15, self._c(76, 106, 153))
        else:
            f(cx - 9, cy - 5, 4, 5, out)
            f(cx + 5, cy - 5, 4, 5, out)
            f(cx - 13, cy + 1, 4, 2, ear)
            f(cx + 9, cy + 1, 4, 2, ear)
            f(cx - 2, cy + 1, 4, 2, out)

    def _draw_pet_stage(self, state, pet, env, net_ok, ble_ok, speech_ascii, full):
        is_night = state == gp_config.STATE_SLEEPING
        bg = self._c(28, 34, 48) if is_night else self._c(244, 245, 247)
        fg = self.lcd.WHITE if is_night else self._c(23, 26, 32)
        sub = self._c(165, 175, 195) if is_night else self._c(92, 94, 98)
        flr = self._c(40, 48, 66) if is_night else self._c(228, 232, 238)

        if full:
            self._draw_top(gp_config.TAB_PET, net_ok, ble_ok, pet.get("current_city", "SH"))
            self._fill(0, 16, 160, 72, bg)
            self._fill(0, 88, 160, 1, self._c(195, 202, 212))
            self._fill(0, 89, 160, 39, flr)
        else:
            self._fill(12, 20, 64, 66, bg)

        bob = 0 if is_night else ((self._frame % 2) * 2)
        cx = 42 + ((self._frame % 3) * 2 if state == gp_config.STATE_WALKING else 0)
        cy = 56 - bob
        self._draw_cat(cx, cy, state, is_night)

        if state == gp_config.STATE_HOT_SWEAT:
            self._fill(cx + 20, 34 + (self._frame % 3) * 4, 4, 6, self._c(62, 106, 225))
        elif state == gp_config.STATE_COLD_SHIVER:
            self._fill(cx - 12, cy + 8, 24, 5, self._c(181, 73, 73))
        elif state == gp_config.STATE_HUMID_UMBRELLA:
            self._fill(cx - 20, cy - 30, 40, 5, self._c(76, 117, 154))
        elif is_night:
            self.lcd.show_string(cx + 14, 22, "Zzz" if (self._frame % 2 == 0) else " zZ", self._c(176, 198, 240), bg, 12)
        elif state == gp_config.STATE_DIZZY:
            self.lcd.show_string(cx - 14, cy - 32, "* @ *", self._c(181, 73, 73), bg, 12)
        elif state == gp_config.STATE_STREETPASS:
            self.lcd.draw_circle(cx, cy, 24 + (self._frame % 2) * 3, self._c(62, 106, 225))
        if not full:
            return
        if state == gp_config.STATE_HOT_SWEAT:
            self.lcd.show_string(78, 22, "HOT!", self._c(184, 107, 67), bg, 12)
        elif state == gp_config.STATE_COLD_SHIVER:
            self.lcd.show_string(78, 22, "COLD", self._c(62, 106, 225), bg, 12)
        elif state == gp_config.STATE_HUMID_UMBRELLA:
            self.lcd.show_string(78, 22, "RAIN", self._c(76, 117, 154), bg, 12)
        elif state == gp_config.STATE_STREETPASS:
            self.lcd.show_string(78, 22, "PASS!", self._c(62, 106, 225), bg, 12)
        elif state == gp_config.STATE_WALKING:
            self.lcd.show_string(78, 22, "WALK", self._c(74, 124, 111), bg, 12)

        self.lcd.show_string(82, 38, "%.1fC" % float(env.get("temp_c", 24.5)), fg, bg, 12)
        self.lcd.show_string(82, 52, "%d%%RH" % int(round(float(env.get("humi_pct", 50.0)))), sub, bg, 12)
        self.lcd.show_string(82, 66, ("STP:%d" % int(pet.get("daily_steps", 0)))[:10], fg, bg, 12)
        self.lcd.show_string(126, 22, "LV%d" % int(pet.get("level", 1)), self._c(62, 106, 225), bg, 12)

        bars = (
            ("F", int(pet.get("hunger", 80)), self._c(74, 124, 111)),
            ("M", int(pet.get("mood", 80)), self._c(62, 106, 225)),
            ("E", int(pet.get("energy", 80)), self._c(90, 103, 130)),
        )
        for i, (lbl, val, col) in enumerate(bars):
            bx = 4 + i * 52
            self.lcd.show_string(bx, 92, lbl, fg, flr, 12)
            self._fill(bx + 10, 94, 38, 8, sub)
            self._fill(bx + 11, 95, 36, 6, flr)
            if val > 0:
                self._fill(bx + 11, 95, max(1, min(36, int((val * 36) / 100))), 6, col)
        self.lcd.show_string(4, 111, str(speech_ascii or state)[:24], sub, flr, 12)

    def _draw_menu(self, tab_idx, title, items, sel_idx, net_ok, ble_ok, city_code, footer=""):
        bg = self._c(244, 245, 247)
        ink = self._c(23, 26, 32)
        hi = self._c(62, 106, 225)
        self._fill(0, 16, 160, 112, bg)
        self._draw_top(tab_idx, net_ok, ble_ok, city_code)
        self.lcd.show_string(6, 20, title[:22], ink, bg, 12)
        y = 36
        for idx, line in enumerate(items[:4]):
            if idx == sel_idx:
                self._fill(4, y - 1, 152, 16, hi)
                self.lcd.show_string(8, y + 1, (">" + str(line))[:22], self.lcd.WHITE, hi, 12)
            else:
                self.lcd.show_string(8, y + 1, (" " + str(line))[:22], ink, bg, 12)
            y += 18
        if footer:
            self.lcd.show_string(6, 112, footer[:24], self._c(92, 94, 98), bg, 12)

    def render(self, state, pet, env, ui_ctx, net_ok=False, ble_ok=False, force=False):
        if not self.available:
            return False
        now_ms = gp_clock.ticks_ms()
        if not force and self._last_draw_ms is not None and gp_clock.ticks_diff(now_ms, self._last_draw_ms) < 280:
            return False
        self._last_draw_ms = now_ms
        self._frame += 1
        tab = int(ui_ctx.get("tab", gp_config.TAB_PET))
        sel = int(ui_ctx.get("sel", 0))
        local_only = ui_ctx.get("local_only", False)
        city = pet.get("current_city", "SH")
        layout = (tab, sel, city, net_ok, ble_ok, local_only, state, pet.get("streetpass_count"),
                  pet.get("visits_sent"), pet.get("visits_received"), len(pet.get("unlocked_cities", ())))
        if tab == gp_config.TAB_PET:
            layout += (env.get("temp_c"), env.get("humi_pct"), pet.get("daily_steps"), pet.get("level"),
                       pet.get("hunger"), pet.get("mood"), pet.get("energy"), ui_ctx.get("status_ascii"))
        full = force or layout != self._layout
        try:
            if state == gp_config.STATE_RECORDING_VOICE:
                bg = self._c(248, 236, 236)
                red = self._c(181, 73, 73)
                if full:
                    self._fill(0, 22, 160, 106, bg)
                    self._fill(0, 0, 160, 22, red)
                    self.lcd.show_string(12, 5, "REC 4G POSTCARD", self.lcd.WHITE, red, 12)
                    self.lcd.show_string(12, 82, "Release SW to send", self._c(23, 26, 32), bg, 12)
                self.lcd.show_string(36, 44, "%4.1f s" % float(ui_ctx.get("rec_s", 0.0)), red, bg, 16)
            elif tab == gp_config.TAB_PET:
                self._draw_pet_stage(state, pet, env, net_ok, ble_ok, ui_ctx.get("status_ascii", state), full)
            elif not full:
                return False
            elif tab == gp_config.TAB_CARE:
                action = "Cloud disabled" if local_only else "Sync Cloud"
                self._draw_menu(tab, "CARE MENU", ("Feed Snack", "Pet & Play", "TTS Banter", action), sel % 4, net_ok, ble_ok, city, "L/R Tab | OK")
            elif tab == gp_config.TAB_VISIT and local_only:
                self._draw_menu(tab, "LOCAL MODE", ("Voice mail disabled", "Set device ID and", "cloud account first"), -1, net_ok, ble_ok, city, "L/R Change tab")
            elif tab == gp_config.TAB_VISIT:
                self._draw_menu(tab, "4G VISIT", ("Visit Beijing", "Visit Chengdu", "Rec Voice Card", "Play Inbox"), sel % 4, net_ok, ble_ok, city, "S:%d R:%d" % (int(pet.get("visits_sent", 0)), int(pet.get("visits_received", 0))))
            elif tab == gp_config.TAB_DEX:
                u = set(pet.get("unlocked_cities", ["SH"]))
                lines = [("%s %s %s" % ("[*]" if c["code"] in u else "[ ]", c["code"], c["ascii"][:9])) for c in gp_geo.CITY_ATLAS[sel : sel + 4]]
                self._draw_menu(tab, "CITY DEX %d/10" % len(u), lines, 0, net_ok, ble_ok, city, "GNSS Auto Unlock")
            else:
                peers = pet.get("streetpass_peers", [])
                lines = ["BLE:%s" % str(ui_ctx.get("ble_addr", "READY"))[-8:]]
                for p in peers[:3]:
                    lines.append("%s %s %d" % (str(p.get("peer_name", "PET"))[:8], str(p.get("peer_city", "SH")), int(p.get("rssi", -60))))
                while len(lines) < 4:
                    lines.append("Wait nearby pet...")
                self._draw_menu(tab, "BLE PASS (%d)" % int(pet.get("streetpass_count", 0)), lines, sel % 4, net_ok, ble_ok, city, "0xFFF0 Ready" if ble_ok else "BLE offline")
            self.lcd.flush()
            self._layout = layout
            return True
        except Exception as e:
            self._layout = None
            print("[LCD] warn:", e)
            return False
