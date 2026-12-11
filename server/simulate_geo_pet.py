# simulate_geo_pet.py - 无硬件本地掌机模拟器（直接复用 micropython/geo_pet/gp_app.py 核心引擎）

import argparse
import os
import sys
import tempfile
import time

SERVER_DIR = os.path.dirname(os.path.abspath(__file__))
ROOT_DIR = os.path.abspath(os.path.join(SERVER_DIR, ".."))
MP_GP_DIR = os.path.join(ROOT_DIR, "micropython", "geo_pet")
for _p in (SERVER_DIR, MP_GP_DIR):
    if _p not in sys.path:
        sys.path.insert(0, _p)

import gp_app
import gp_ble_pass


def main():
    parser = argparse.ArgumentParser(description="现世拓麻歌子无硬件全流程模拟器")
    parser.add_argument("--host", default="127.0.0.1")
    parser.add_argument("--port", type=int, default=8096)
    parser.add_argument("--tls", action="store_true")
    parser.add_argument("--base-path", default="")
    parser.add_argument("--device-id", default="sim_pet_01")
    args = parser.parse_args()

    with tempfile.TemporaryDirectory(prefix="gp_sim_") as tmp:
        app = gp_app.GeoPetApp(
            cfg_override={
                "device_id": args.device_id,
                "cloud_host": args.host,
                "cloud_port": args.port,
                "cloud_tls": args.tls,
                "cloud_base_path": args.base_path,
                "mqtt_broker": "",
                "mqtt_backup_broker": "",
                "enable_lcd": False,
            },
            mock_hw=True,
            flash_dir=tmp,
            media_dir=tmp,
        )
        info = app.boot()
        print(f"[SIM] Boot OK: {info['device_id']} state={info['state']} city={app.pet['current_city']}")

        print("[SIM] 1) AHT20 升温 32.5°C -> 热出汗 TTS 吐槽")
        app.handle_command({"action": "simulate_env", "temp_c": 32.5, "humi_pct": 62.0, "light_v": 0.95})
        print(f"      state={app.state} speech={app.pet['last_speech']}")

        print("[SIM] 2) GL5528 关灯 2.75V -> 钻被窝睡觉")
        app.handle_command({"action": "simulate_env", "temp_c": 23.0, "humi_pct": 50.0, "light_v": 2.75})
        print(f"      state={app.state} speech={app.pet['last_speech']}")

        print("[SIM] 3) 恢复亮光 + LIS2DH12 遛弯 +25 步 + 抵达成都解锁限定图鉴")
        app.handle_command({"action": "clear_env_override"})
        app.handle_command({"action": "walk_steps", "steps": 25})
        app.handle_command({"action": "travel_to", "city_code": "CD"})
        print(f"      steps={app.pet['daily_steps']} unlocked={app.pet['unlocked_cities']} snacks={app.pet['snacks']}")

        print("[SIM] 4) 3DS 式 BLE 街头擦肩广播帧解析与名片交换")
        adv = gp_ble_pass.build_streetpass_adv_hex("ble_peer_xa", "CHANGAN", 5, "WALKING", "XA", 2)
        res = app.handle_command({"action": "streetpass_hit", "adv_hex": adv, "rssi": -52})
        print(f"      adv_bytes={len(adv)//2}B peer={res['peer']['peer_name']} gift={res['peer']['exchanged_gift']}")

        time.sleep(0.2)
        print("[SIM] 全部 4 大物理联动环节验证完成！")


if __name__ == "__main__":
    main()
