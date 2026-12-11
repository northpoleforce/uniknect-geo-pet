# boot.py - 现世拓麻歌子（4G 物理世界联动电子宠物掌机）安全引导
# 上电按住板载蓝色按键 SW (PC13) 超过 0.6 秒可跳过 main.py 进入 REPL 调试。

import time

try:
    from quectel import Log
    Log().set_level(Log.NONE)
except Exception:
    pass

try:
    import Qth
    if hasattr(Qth, "apply_pending_update") and Qth.apply_pending_update():
        print("[BOOT] OTA update applied")
except Exception:
    pass

SAFE_MODE = False
try:
    import machine
    sw = machine.Pin("SW", machine.Pin.IN)
    if sw.value():
        t0 = time.ticks_ms()
        while sw.value() and time.ticks_diff(time.ticks_ms(), t0) < 700:
            time.sleep_ms(30)
        if time.ticks_diff(time.ticks_ms(), t0) >= 600:
            SAFE_MODE = True
            print("[BOOT] SW held on boot -> SAFE MODE (skip main.py)")
except Exception:
    pass
