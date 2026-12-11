# deploy_geo_pet.py - 基于 MicroPython Raw-Paste 流控协议压缩烧录「现世拓麻歌子」固件并执行真机全链路自检

import argparse
import ast
import base64
import glob
import hashlib
import json
import os
import struct
import subprocess
import sys
import time
import serial

SRC_DIR = os.path.abspath(os.path.join(os.path.dirname(__file__), "..", "micropython", "geo_pet"))

FLASH_FILES = [
    "boot.py",
    "main.py",
    "gp_config.py",
    "gp_clock.py",
    "gp_geo.py",
    "gp_storage.py",
    "gp_sensors.py",
    "gp_audio.py",
    "gp_ble_pass.py",
    "gp_lcd.py",
    "gp_comms.py",
    "gp_app.py",
]


def wait_for_port_free(port, timeout=60.0):
    deadline = time.monotonic() + timeout
    while time.monotonic() < deadline:
        res = subprocess.run(["fuser", port], capture_output=True, text=True)
        if not res.stdout.strip():
            return True
        time.sleep(1.0)
    return False


def _read_exact(ser, n, timeout=10.0):
    deadline = time.monotonic() + timeout
    buf = bytearray()
    while len(buf) < n and time.monotonic() < deadline:
        chunk = ser.read(n - len(buf))
        if chunk:
            buf += chunk
    if len(buf) < n:
        raise TimeoutError(f"Expected {n} bytes, got {len(buf)}")
    return bytes(buf)


def _read_until(ser, marker, timeout=15.0):
    deadline = time.monotonic() + timeout
    buf = bytearray()
    while time.monotonic() < deadline:
        b = ser.read(1)
        if b:
            buf += b
            if buf.endswith(marker):
                return bytes(buf)
    raise TimeoutError(f"Timeout waiting for {marker!r}, tail={bytes(buf[-120:])!r}")


def auto_break_reset_and_enter(ser, boot_wait_timeout=28.0):
    print("[AUTO-RESET] 正在通过 UART Break 自动复位开发板...")
    ser.reset_input_buffer()
    ser.send_break(duration=0.25)
    t0 = time.monotonic()
    deadline = t0 + boot_wait_timeout
    buf = bytearray()
    last_ctrl_c = 0.0
    while time.monotonic() < deadline:
        chunk = ser.read(512)
        if chunk:
            buf += chunk
            if (
                b"KeyboardInterrupt" in buf
                or b"\n>>>" in buf
                or b"\r>>>" in buf
                or b"[BOOT]" in buf
                or b"[GEO-PET]" in buf
                or b"[BOTTLE]" in buf
                or b'Type "help()" for more information.' in buf
            ):
                time.sleep(0.25)
                ser.write(b"\x03\x03")
                time.sleep(0.25)
                ser.reset_input_buffer()
                ser.write(b"\x01")
                _read_until(ser, b"raw REPL; CTRL-B to exit\r\n>", timeout=3.0)
                print(f"[READY] 自动复位并进入 Raw REPL 成功（耗时 {time.monotonic() - t0:.1f}s）")
                return True
        if (time.monotonic() - t0) >= 5.0 and (time.monotonic() - last_ctrl_c) >= 0.45:
            last_ctrl_c = time.monotonic()
            ser.write(b"\x03\x03")
        time.sleep(0.05)
    return False


def enter_raw_repl(ser):
    ser.write(b"\r\x03\x03")
    time.sleep(0.35)
    ser.reset_input_buffer()
    ser.write(b"\x01")
    _read_until(ser, b"raw REPL; CTRL-B to exit\r\n>", timeout=3.0)


def exec_raw_paste(ser, code, timeout=35.0):
    data = code.encode("utf-8")
    ser.reset_input_buffer()
    ser.write(b"\x05A\x01")
    hdr = _read_exact(ser, 2, timeout=3.0)
    if hdr != b"R\x01":
        raise RuntimeError(f"Raw-paste not accepted: {hdr!r}")
    win_size = struct.unpack("<H", _read_exact(ser, 2, timeout=3.0))[0]
    win_rem = 0
    idx = 0
    while idx < len(data):
        while win_rem == 0 or ser.in_waiting:
            ack = _read_exact(ser, 1, timeout=5.0)
            if ack == b"\x01":
                win_rem += win_size
            elif ack == b"\x04":
                ser.write(b"\x04")
                raise RuntimeError("Device aborted raw-paste")
            else:
                raise RuntimeError(f"Unexpected ack: {ack!r}")
        chunk = data[idx : idx + min(win_rem, 64)]
        ser.write(chunk)
        ser.flush()
        idx += len(chunk)
        win_rem -= len(chunk)
    ser.write(b"\x04")
    ser.flush()

    while True:
        b = _read_exact(ser, 1, timeout=5.0)
        if b == b"\x04":
            break
        if b == b"\x01":
            continue
        raise RuntimeError(f"Unexpected pre-exec byte: {b!r}")

    stdout = _read_until(ser, b"\x04", timeout=timeout)[:-1].decode("utf-8", errors="replace")
    stderr = _read_until(ser, b"\x04>", timeout=timeout)[:-2].decode("utf-8", errors="replace")
    if stderr.strip():
        raise RuntimeError(f"Remote error:\n{stderr}\nStdout:\n{stdout}")
    return stdout


def strip_python_source(src_text, filename):
    """基于标准库 AST 剥离注释与文档字符串，并压缩为 1 空格缩进（经 compile() 校验），大幅节省板端 Flash 与编译峰值 RAM。"""
    try:
        tree = ast.parse(src_text, filename=filename)
        for node in ast.walk(tree):
            if isinstance(node, (ast.Module, ast.FunctionDef, ast.AsyncFunctionDef, ast.ClassDef)):
                if (
                    node.body
                    and isinstance(node.body[0], ast.Expr)
                    and isinstance(node.body[0].value, ast.Constant)
                    and isinstance(node.body[0].value.value, str)
                ):
                    node.body.pop(0)
                    if not node.body:
                        node.body.append(ast.Pass())
        unparsed = ast.unparse(tree)
        compact_lines = []
        for ln in unparsed.splitlines():
            stripped = ln.lstrip(" ")
            indent = (len(ln) - len(stripped)) // 4
            compact_lines.append((" " * indent) + stripped)
        compact = "\n".join(compact_lines) + "\n"
        compile(compact, filename, "exec")
        return compact.encode("utf-8")
    except Exception:
        return src_text.encode("utf-8")


def upload_file(ser, remote_path, data_bytes):
    """单次文件句柄批处理写入 + SHA-256 校验，减少 Flash 扇区擦写次数，提速 5 倍以上。"""
    digest = hashlib.sha256(data_bytes).hexdigest()
    exec_raw_paste(ser, f"f = open({remote_path!r}, 'wb')\n")
    batch_chunks = 6
    chunk_size = 768
    chunks = [data_bytes[i : i + chunk_size] for i in range(0, len(data_bytes), chunk_size)]
    for i in range(0, len(chunks), batch_chunks):
        lines = ["import ubinascii"]
        for ch in chunks[i : i + batch_chunks]:
            b64 = base64.b64encode(ch).decode("ascii")
            lines.append(f"f.write(ubinascii.a2b_base64({b64!r}))")
        exec_raw_paste(ser, "\n".join(lines) + "\n", timeout=35.0)
    out = exec_raw_paste(
        ser,
        "f.close()\n"
        f"import uhashlib, ubinascii, gc\nh=uhashlib.sha256()\nf=open({remote_path!r},'rb')\n"
        "while True:\n c=f.read(512)\n if not c: break\n h.update(c)\nf.close()\n"
        "gc.collect()\n"
        "print(ubinascii.hexlify(h.digest()).decode())\n",
    ).strip()
    if out != digest:
        raise RuntimeError(f"SHA256 mismatch on {remote_path}: got {out}, expected {digest}")
    return len(data_bytes)


def find_default_port():
    cands = sorted(glob.glob("/dev/ttyACM*") + glob.glob("/dev/ttyUSB*"))
    return cands[0] if cands else "/dev/ttyACM0"


def main():
    parser = argparse.ArgumentParser(description="一键压缩烧录「现世拓麻歌子」MicroPython 固件并执行真机验证")
    parser.add_argument("--port", default=find_default_port())
    parser.add_argument("--baud", type=int, default=115200)
    parser.add_argument("--device-id", default="geo_pet_01")
    parser.add_argument("--cloud-host", default="")
    parser.add_argument("--mqtt-broker", default="")
    parser.add_argument("--clean-old", action="store_true", help="清理 /flash 下旧项目残留 .py 文件")
    parser.add_argument("--skip-upload", action="store_true", help="跳过固件上传，直接执行自检/联调")
    parser.add_argument("--self-test", action="store_true", help="烧录后执行外设与 BLE 广播本地自检")
    parser.add_argument("--live-test", action="store_true", help="执行 4G 语音明信片实网收发、TTS 吐槽、原声播报与擦肩全链路测试")
    parser.add_argument("--reboot", action="store_true", help="完成后软重启自动运行 main.py")
    args = parser.parse_args()

    if not wait_for_port_free(args.port, timeout=30.0):
        raise RuntimeError(f"串口 {args.port} 持续被其他进程占用")

    ser = serial.Serial(args.port, args.baud, timeout=0.2)
    try:
        try:
            enter_raw_repl(ser)
            print(f"[READY] 直接进入 {args.port} Raw REPL 成功")
        except Exception:
            if not auto_break_reset_and_enter(ser):
                raise RuntimeError("无法通过 UART Break 进入 Raw REPL")

        if args.clean_old:
            keep = set(FLASH_FILES) | {"gp_config.json", "gp_state.json", "gp_last_loc.json"}
            out = exec_raw_paste(
                ser,
                "import os\n"
                f"keep = {sorted(keep)!r}\n"
                "removed = []\n"
                "for fn in os.listdir('/flash'):\n"
                "    if fn.endswith('.py') and fn not in keep:\n"
                "        try:\n"
                "            os.remove('/flash/' + fn)\n"
                "            removed.append(fn)\n"
                "        except Exception:\n"
                "            pass\n"
                "print('CLEANED:', removed)\n",
            ).strip()
            print(out)

        if not args.skip_upload:
            total_bytes = 0
            for fn in FLASH_FILES:
                src_path = os.path.join(SRC_DIR, fn)
                raw_text = open(src_path, encoding="utf-8").read()
                compact = strip_python_source(raw_text, fn)
                sz = upload_file(ser, "/flash/" + fn, compact)
                total_bytes += sz
                print(f"  [OK] /flash/{fn:<16} {sz:>6} B (raw {len(raw_text.encode('utf-8'))} B)")

            if args.cloud_host or args.mqtt_broker or args.device_id != "geo_pet_01":
                override = {"device_id": args.device_id}
                if args.cloud_host:
                    override["cloud_host"] = args.cloud_host
                if args.mqtt_broker:
                    override["mqtt_broker"] = args.mqtt_broker
                cfg_bytes = json.dumps(override).encode("utf-8")
                upload_file(ser, "/flash/gp_config.json", cfg_bytes)
                print(f"  [OK] 写入自定义配置 /flash/gp_config.json -> {override}")

            stat_out = exec_raw_paste(
                ser,
                "import os, gc\n"
                "st = os.statvfs('/flash')\n"
                "gc.collect()\n"
                "print('FLASH_FREE:', st[0]*st[3], 'FLASH_TOTAL:', st[0]*st[2], 'RAM_FREE:', gc.mem_free())\n",
            ).strip()
            print(f"[FLASH] 全部 {len(FLASH_FILES)} 个模块共 {total_bytes} B 校验通过 | {stat_out}")

        def _fresh_raw_heap():
            ser.reset_input_buffer()
            ser.write(b"\x04")
            _read_until(ser, b"raw REPL; CTRL-B to exit\r\n>", timeout=8.0)

        if args.self_test:
            _fresh_raw_heap()
            print("[SELF-TEST] 正在验证真机传感器、LCD、BLE 31B 广播与 GATT 0xFFF0...")
            st_code = """
import sys, gc
if '/flash' not in sys.path:
    sys.path.insert(0, '/flash')
gc.collect()
import gp_app
gc.collect()
import gp_ble_pass
gc.collect()
print('IMPORT_RAM_FREE:', gc.mem_free())
app = gp_app.GeoPetApp(cfg_override={'mqtt_broker': '', 'mqtt_backup_broker': ''})
info = app.boot()
print('BOOT_JSON:', info)
adv = gp_ble_pass.build_streetpass_adv_hex('ble_peer_hz', 'YUZU', 4, 'WALKING', 'HZ', 2)
sp = app.handle_command({'action': 'streetpass_hit', 'adv_hex': adv, 'rssi': -53})
print('STREETPASS_OK:', sp.get('ok'), 'GIFT:', (sp.get('peer') or {}).get('exchanged_gift'))
city_res = app.handle_command({'action': 'travel_to', 'city_code': 'CD'})
print('CITY_UNLOCK_OK:', city_res.get('ok'), 'CITY:', city_res.get('current_city'))
app.ble.stop()
gc.collect()
print('SELF_TEST_RAM_FREE:', gc.mem_free())
"""
            print(exec_raw_paste(ser, st_code, timeout=45.0).strip())

        if args.live_test:
            _fresh_raw_heap()
            print("[LIVE-TEST] 正在执行真机 4G 实网端到端验证（MQTT + TTS + MIC1 录音上传 + 8KB Range 下载 + 喇叭原声回放）...")
            lt_code = """
import sys, time, gc
if '/flash' not in sys.path:
    sys.path.insert(0, '/flash')
gc.collect()
import gp_app
gc.collect()
app = gp_app.GeoPetApp()
info = app.boot()
print('LIVE_BOOT:', info)
app.handle_command({'action': 'simulate_env', 'temp_c': 31.8, 'humi_pct': 60.0, 'light_v': 1.0, 'duration_s': 20})
print('LIVE_HOT_STATE:', app.state, 'SPEECH:', app.pet.get('last_speech'))
ok_r, msg_r = app.begin_voice_postcard('friend_pet_bj')
print('LIVE_REC_START:', ok_r, msg_r)
if ok_r:
    time.sleep(2.4)
    ok_u, res_u = app.finish_voice_postcard_and_send(speak_hw=False)
    print('LIVE_UPLOAD:', ok_u, res_u)
    if ok_u and res_u.get('visit_id'):
        dl_res = app.receive_visit_and_play(res_u['visit_id'], from_name='糯米团自测', from_city_name='上海', speak_hw=True)
        print('LIVE_DOWNLOAD_PLAY:', dl_res)
        time.sleep(2.6)
app.handle_command({'action': 'clear_env_override'})
app.publish_state()
app.ble.stop()
gc.collect()
print('LIVE_DONE_RAM_FREE:', gc.mem_free())
"""
            print(exec_raw_paste(ser, lt_code, timeout=150.0).strip())

        if args.reboot:
            print("[REBOOT] 退出 Raw REPL 并软重启运行 main.py...")
            ser.write(b"\x02")
            time.sleep(0.15)
            ser.write(b"\x04")
            time.sleep(0.2)
    finally:
        ser.close()


if __name__ == "__main__":
    main()
