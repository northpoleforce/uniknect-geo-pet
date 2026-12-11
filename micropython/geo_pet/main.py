# main.py - 现世拓麻歌子（4G 物理世界联动电子宠物掌机）上电自启入口

import gc
import sys
import time

_SAFE = False
try:
    import boot
    _SAFE = bool(getattr(boot, "SAFE_MODE", False))
except Exception:
    _SAFE = False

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
        _app = gp_app.GeoPetApp()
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
