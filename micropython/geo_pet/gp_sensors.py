# gp_sensors.py - AHT20 温湿度 + GL5528 光敏睡眠 + LIS2DH12 遛弯计步/晃动/摔晕 + 五向摇杆/蓝键

import math
import gp_clock
import gp_config

_AHT20_ADDR = 0x38
_LIS2DH12_ADDR = 0x19


def classify_light(voltage_v):
    """
    GL5528 上拉分压：越亮电压越低，越暗/关灯/装进口袋电压越高。
    实测：桌面开灯 ~1.0-1.2V，关灯/遮挡 ~2.4-3.2V。
    """
    if voltage_v is None:
        return ("自然微光", 220, "DAY", False)
    v = float(voltage_v)
    if v <= 0.6:
        return ("晴朗日光", 860, "SUNNY", False)
    if v <= 1.25:
        return ("明亮室内", 420, "BRIGHT", False)
    if v <= 1.85:
        return ("柔和台灯", 160, "SOFT", False)
    if v <= 2.34:
        return ("黄昏微暗", 38, "DUSK", False)
    return ("关灯夜眠", 6, "NIGHT", True)


def decode_joystick_u16(raw_u16):
    """1.8 寸 TFT Shield 五向模拟摇杆 (A3 / PC1) 电阻分压解码。"""
    v = int(raw_u16)
    if v > 56000:
        return "NONE"
    if v < 4500:
        return "LEFT"
    if v < 14500:
        return "UP"
    if v < 26000:
        return "CENTER"
    if v < 39000:
        return "DOWN"
    return "RIGHT"


class PedometerTracker:
    """
    面向 LIS2DH12 三轴加速度的轻量级遛弯计步、温柔晃动陪玩与剧烈摔落头晕识别器：
    - 动态过滤重力基线（1.0g 一阶高通平滑），峰值超过 step_delta_g 且满足 320ms 步频窗计 1 步；
    - 检测到步峰后保持 3.5 秒遛弯状态；
    - 瞬间冲击 > dizzy_delta_g 判定跌落头晕；中等晃动 > shake_delta_g 判定陪玩摇一摇。
    """

    def __init__(self, step_delta_g=0.22, shake_delta_g=0.72, dizzy_delta_g=1.85):
        self.step_delta_g = float(step_delta_g)
        self.shake_delta_g = float(shake_delta_g)
        self.dizzy_delta_g = float(dizzy_delta_g)
        self._g_ema = 1.0
        self._above = False
        self._last_step_ms = None
        self._last_shake_ms = None
        self._last_dizzy_ms = None
        self.recent_steps = 0
        self.last_motion_ms = 0

    def update_thresholds(self, step_delta_g=None, shake_delta_g=None, dizzy_delta_g=None):
        if step_delta_g is not None:
            self.step_delta_g = float(step_delta_g)
        if shake_delta_g is not None:
            self.shake_delta_g = float(shake_delta_g)
        if dizzy_delta_g is not None:
            self.dizzy_delta_g = float(dizzy_delta_g)

    def feed(self, ax, ay, az, now_ms=None):
        if now_ms is None:
            now_ms = gp_clock.ticks_ms()
        mag = math.sqrt(ax * ax + ay * ay + az * az)
        self._g_ema = self._g_ema * 0.82 + mag * 0.18
        dyn = abs(mag - self._g_ema)
        peak_dev = abs(mag - 1.0)

        ev = {"steps_added": 0, "shake": False, "dizzy": False, "walking": False, "mag_g": round(mag, 3)}

        # A shock and its rebound must not earn a step or a second reward.
        if peak_dev >= self.shake_delta_g or peak_dev >= self.dizzy_delta_g:
            self._above = True
            if peak_dev >= self.dizzy_delta_g:
                if self._last_dizzy_ms is None or not 0 <= gp_clock.ticks_diff(now_ms, self._last_dizzy_ms) <= 2500:
                    self._last_dizzy_ms = now_ms
                    ev["dizzy"] = True
            elif self._last_shake_ms is None or not 0 <= gp_clock.ticks_diff(now_ms, self._last_shake_ms) <= 1600:
                self._last_shake_ms = now_ms
                ev["shake"] = True
            return ev

        # 步行节拍峰谷判定（防桌面抖动误计）
        if dyn >= self.step_delta_g and (not self._above):
            self._above = True
            if self._last_step_ms is None or not 0 <= gp_clock.ticks_diff(now_ms, self._last_step_ms) < 320:
                self._last_step_ms = now_ms
                self.last_motion_ms = now_ms
                self.recent_steps += 1
                ev["steps_added"] = 1
        elif dyn < (self.step_delta_g * 0.55):
            self._above = False

        if 0 <= gp_clock.ticks_diff(now_ms, self.last_motion_ms) <= 3500 and self.recent_steps >= 1:
            ev["walking"] = True
        elif gp_clock.ticks_diff(now_ms, self.last_motion_ms) > 5000:
            self.recent_steps = 0

        return ev


class GeoPetSensors:
    """统一封装 AHT20、GL5528、LIS2DH12、五向摇杆、蓝键 SW 与三色指示灯。"""

    def __init__(self, cfg, mock_mode=False):
        self.cfg = cfg
        self.mock_mode = bool(mock_mode)
        self.i2c = None
        self.has_aht20 = False
        self.has_imu = False
        self.has_joystick = False
        self._aht_obj = None
        self._imu_obj = None
        self._adc_light = None
        self._adc_joy = None
        self._sw_pin = None
        self._leds = {}
        self.pedometer = PedometerTracker(
            step_delta_g=cfg.get("step_delta_g", 0.22),
            shake_delta_g=cfg.get("shake_delta_g", 0.72),
            dizzy_delta_g=cfg.get("dizzy_delta_g", 1.85),
        )
        self.temp_c = 24.5
        self.humi_pct = 50.0
        self.light_v = 1.05
        self.light_lux = 420
        self.light_label = "明亮室内"
        self.light_code = "BRIGHT"
        self.is_dark = False
        self.acc_g = (0.0, 0.0, 1.0)
        self.joy_raw_u16 = 65535
        self.env_override = None
        self._sw_down = False
        self._sw_down_ms = 0
        self._sw_long_fired = False
        self._last_joy = "NONE"
        self._last_joy_ms = None
        self._joy_candidate = "NONE"
        self._joy_armed = False
        if not self.mock_mode:
            self._init_hardware()

    def _init_hardware(self):
        try:
            import machine
        except ImportError:
            return
        try:
            self.i2c = machine.I2C(1, freq=400000)
            addrs = self.i2c.scan()
            self.has_aht20 = _AHT20_ADDR in addrs
            self.has_imu = _LIS2DH12_ADDR in addrs
        except Exception as e:
            print("[SENS] I2C1 init skip:", e)
        if self.has_aht20:
            try:
                from ahtx0 import AHT20

                self._aht_obj = AHT20(self.i2c)
            except Exception:
                try:
                    self.i2c.writeto(_AHT20_ADDR, b"\xbe\x08\x00")
                    gp_clock.sleep_ms(20)
                except Exception:
                    pass
        if self.has_imu:
            try:
                from lis2dh12 import LIS2DH12

                self._imu_obj = LIS2DH12(self.i2c)
            except Exception:
                try:
                    self.i2c.writeto_mem(_LIS2DH12_ADDR, 32, b"7")
                    self.i2c.writeto_mem(_LIS2DH12_ADDR, 35, b"\x98")  # ±4 g, 12-bit, 2 mg/LSB
                except Exception:
                    pass
        try:
            self._adc_light = machine.ADC(machine.Pin(gp_config.PIN_LIGHT_ADC))
        except Exception:
            pass
        joy_mode = self.cfg.get("enable_joystick", "auto")
        if joy_mode is not False:
            try:
                use_joy = True
                if joy_mode == "auto":
                    probe = machine.Pin(gp_config.PIN_JOY_ADC, machine.Pin.IN, machine.Pin.PULL_DOWN)
                    gp_clock.sleep_ms(6)
                    use_joy = bool(probe.value())
                if use_joy:
                    self._adc_joy = machine.ADC(machine.Pin(gp_config.PIN_JOY_ADC))
                    self.has_joystick = True
                else:
                    self._adc_joy = None
                    self.has_joystick = False
            except Exception:
                self._adc_joy = None
                self.has_joystick = False
        try:
            self._sw_pin = machine.Pin(gp_config.PIN_SW, machine.Pin.IN)
        except Exception:
            pass
        for name, pin_name in (
            ("green", gp_config.PIN_LED_GREEN),
            ("blue", gp_config.PIN_LED_BLUE),
            ("red", gp_config.PIN_LED_RED),
        ):
            try:
                self._leds[name] = machine.Pin(pin_name, machine.Pin.OUT, value=0)
            except Exception:
                pass

    def set_leds(self, green=0, blue=0, red=0):
        for k, v in (("green", green), ("blue", blue), ("red", red)):
            pin = self._leds.get(k)
            if pin is not None:
                try:
                    pin.value(1 if v else 0)
                except Exception:
                    pass

    def set_env_override(self, temp_c=None, humi_pct=None, light_v=None, duration_s=30):
        exp = gp_clock.ticks_add(gp_clock.ticks_ms(), max(0, min(3600, int(duration_s))) * 1000)
        cur = dict(self.env_override or {})
        for key, n, low, high, places in (("temp_c", temp_c, -50, 150, 1),
                                          ("humi_pct", humi_pct, 0, 100, 1),
                                          ("light_v", light_v, 0, 3.3, 2)):
            if n is not None:
                val = float(n)
                if not low <= val <= high:
                    raise ValueError("invalid_environment")
                cur[key] = round(val, places)
        cur["expires_at"] = exp
        self.env_override = cur

    def clear_env_override(self):
        self.env_override = None
        if self.mock_mode:
            self.temp_c = 24.5
            self.humi_pct = 50.0
            self.light_v = 1.05
            self.is_dark = False

    def _read_aht20_raw(self):
        if self.i2c is None or not self.has_aht20:
            return None, None
        try:
            self.i2c.writeto(_AHT20_ADDR, b"\xAC\x33\x00")
            gp_clock.sleep_ms(80)
            data = self.i2c.readfrom(_AHT20_ADDR, 6)
            if len(data) == 6 and (data[0] & 0x80) == 0:
                raw_h = ((data[1] << 16) | (data[2] << 8) | data[3]) >> 4
                raw_t = ((data[3] & 0x0F) << 16) | (data[4] << 8) | data[5]
                humi = round((raw_h * 100.0) / 1048576.0, 1)
                temp = round((raw_t * 200.0) / 1048576.0 - 50.0, 1)
                return temp, humi
        except Exception:
            pass
        return None, None

    def _read_imu_g(self):
        if self._imu_obj is not None:
            try:
                ax, ay, az = self._imu_obj.acceleration
                return (round(ax / 9.80665, 3), round(ay / 9.80665, 3), round(az / 9.80665, 3))
            except Exception:
                pass
        if self.i2c is not None and self.has_imu:
            try:
                ctrl4 = self.i2c.readfrom_mem(_LIS2DH12_ADDR, 0x23, 1)[0]
                scale = (0.001, 0.002, 0.004, 0.012)[(ctrl4 >> 4) & 3]
                raw = self.i2c.readfrom_mem(_LIS2DH12_ADDR, 0x28 | 0x80, 6)
                vals = []
                for i in (0, 2, 4):
                    v = raw[i] | (raw[i + 1] << 8)
                    if v >= 32768:
                        v -= 65536
                    vals.append(round((v >> 4) * scale, 3))
                return tuple(vals)
            except Exception:
                pass
        return self.acc_g

    def sample_motion(self):
        """高频三轴采样：返回计步/晃动/摔晕识别结果。"""
        if not self.mock_mode:
            self.acc_g = self._read_imu_g()
        return self.pedometer.feed(self.acc_g[0], self.acc_g[1], self.acc_g[2])

    def sample_environment(self):
        """采集 AHT20 温湿度与 GL5528 光照并应用睡眠阈值判定。"""
        if not self.mock_mode:
            (t_val, h_val) = (None, None)
            if self._aht_obj is not None:
                try:
                    t_val = round(float(self._aht_obj.temperature), 1)
                    h_val = round(float(self._aht_obj.relative_humidity), 1)
                except Exception:
                    (t_val, h_val) = self._read_aht20_raw()
            elif self.has_aht20:
                (t_val, h_val) = self._read_aht20_raw()
            if t_val is not None:
                self.temp_c = t_val
            if h_val is not None:
                self.humi_pct = h_val
            if self._adc_light is not None:
                try:
                    val12 = self._adc_light.read_u16() >> 4 & 4095
                    self.light_v = round(val12 * 3.3 / 4095.0, 2)
                except Exception:
                    pass
        if self.env_override is not None:
            if gp_clock.ticks_diff(gp_clock.ticks_ms(), self.env_override["expires_at"]) >= 0:
                self.clear_env_override()
            else:
                if "temp_c" in self.env_override:
                    self.temp_c = self.env_override["temp_c"]
                if "humi_pct" in self.env_override:
                    self.humi_pct = self.env_override["humi_pct"]
                if "light_v" in self.env_override:
                    self.light_v = self.env_override["light_v"]
        (lbl, lux, code, _) = classify_light(self.light_v)
        self.light_label = lbl
        self.light_lux = lux
        self.light_code = code
        dark_th = float(self.cfg.get("dark_sleep_v", 2.35))
        wake_th = min(float(self.cfg.get("bright_wake_v", 1.85)), round(dark_th - 0.15, 2))
        if self.light_v >= dark_th:
            self.is_dark = True
        elif self.light_v <= wake_th:
            self.is_dark = False
        return self.get_env_snapshot()

    def poll_controls(self):
        """
        轮询五向摇杆 (PC1) 与板载蓝键 SW (PC13)：
        - 返回 'JOY_LEFT' / 'JOY_RIGHT' / 'JOY_UP' / 'JOY_DOWN' / 'JOY_CENTER'
        - 或 'SW_SHORT' / 'SW_LONG_START' / 'SW_LONG_END'
        """
        if self.mock_mode:
            return None
        now_ms = gp_clock.ticks_ms()
        if self._sw_pin is not None:
            pressed = bool(self._sw_pin.value())
            if pressed and (not self._sw_down):
                self._sw_down = True
                self._sw_down_ms = now_ms
                self._sw_long_fired = False
            elif pressed and self._sw_down:
                held = gp_clock.ticks_diff(now_ms, self._sw_down_ms)
                if held >= 600 and (not self._sw_long_fired):
                    self._sw_long_fired = True
                    return "SW_LONG_START"
            elif not pressed and self._sw_down:
                held = gp_clock.ticks_diff(now_ms, self._sw_down_ms)
                was_long = self._sw_long_fired
                self._sw_down = False
                self._sw_long_fired = False
                if was_long:
                    return "SW_LONG_END"
                if 50 <= held < 600:
                    return "SW_SHORT"
        if self._adc_joy is not None:
            try:
                raw = self._adc_joy.read_u16()
                self.joy_raw_u16 = raw
                j = decode_joystick_u16(raw)
            except Exception:
                j = "NONE"
            if j != self._joy_candidate:
                self._joy_candidate = j
            elif j == "NONE":
                self._last_joy = "NONE"
                self._joy_armed = True
            elif (
                self._joy_armed and self._last_joy == "NONE"
                and (self._last_joy_ms is None or not 0 <= gp_clock.ticks_diff(now_ms, self._last_joy_ms) <= 260)
            ):
                self._last_joy = j
                self._last_joy_ms = now_ms
                return "JOY_" + j
        return None

    def get_env_snapshot(self):
        return {
            "temp_c": self.temp_c,
            "humi_pct": self.humi_pct,
            "light_v": self.light_v,
            "light_lux": self.light_lux,
            "light_label": self.light_label,
            "light_code": self.light_code,
            "is_dark": self.is_dark,
            "acc_g": list(self.acc_g),
            "joy_raw_u16": self.joy_raw_u16,
            "has_aht20": self.has_aht20,
            "has_imu": self.has_imu,
            "has_joystick": self.has_joystick,
        }
