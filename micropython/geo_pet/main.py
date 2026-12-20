# main.py - 现世拓麻歌子（4G 物理世界联动电子宠物掌机）上电自启入口

import gc
import sys
import time

# STM32 executes boot.py and main.py in the same globals. Do not re-run the
# button probe (or OTA setup) after a user has released a long press.
_SAFE = bool(globals().get("SAFE_MODE", False))
if "SAFE_MODE" not in globals():
    try:
        import boot
        _SAFE = bool(getattr(boot, "SAFE_MODE", False))
    except ImportError:
        pass

if _SAFE:
    print("[MAIN] SAFE_MODE active, exiting to REPL")
else:
    print("[MAIN] Geo-Tamagotchi starting in 1.5s (Ctrl+C to abort)...")
    try:
        time.sleep_ms(1500)
    except KeyboardInterrupt:
        print("[MAIN] Boot aborted by Ctrl+C")
        raise

    gc.collect()
    try:
        import gp_app
        gc.collect()
        while True:
            try:
                _app = gp_app.GeoPetApp()
                break
            except gp_app.gp_storage.MediaUnavailable:
                print("[MAIN] Waiting for SD/UFS. Save unchanged.")
                gc.collect()
                time.sleep_ms(3000)
        gc.collect()
        _app.run_forever()
    except KeyboardInterrupt:
        print("[MAIN] Stopped by KeyboardInterrupt")
    except Exception as _err:
        print("[MAIN] Fatal error:", _err)
        try:
            sys.print_exception(_err)
        except Exception:
            pass
