# deploy_geo_pet.py - 基于 MicroPython Raw-Paste 流控协议压缩烧录「现世拓麻歌子」固件并执行真机全链路自检

import argparse
import ast
import base64
import glob
import hashlib
from pathlib import Path
import os
import struct
import subprocess
import time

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
    "gp_mqtt_audio.py",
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
    except Exception as exc:
        raise ValueError(f"{filename}: 无法完成 AST 压缩和语法检查") from exc


def upload_file(ser, remote_path, data_bytes):
    """单次打开暂存文件，每批写 6 块并在关闭刷盘后校验 SHA-256。"""
    digest = hashlib.sha256(data_bytes).hexdigest()
    exec_raw_paste(ser, f"f = open({remote_path!r}, 'wb')\n")
    batch_chunks = 6
    chunk_size = 768
    chunks = [data_bytes[i : i + chunk_size] for i in range(0, len(data_bytes), chunk_size)]
    try:
        for i in range(0, len(chunks), batch_chunks):
            lines = ["import ubinascii"]
            for ch in chunks[i : i + batch_chunks]:
                b64 = base64.b64encode(ch).decode("ascii")
                lines.append(f"if f.write(ubinascii.a2b_base64({b64!r})) != {len(ch)}: raise OSError('short write')")
            exec_raw_paste(ser, "\n".join(lines) + "\n", timeout=35.0)
    finally:
        exec_raw_paste(ser, "f.close()\n")
    out = exec_raw_paste(
        ser,
        "import os, pyb\nos.sync()\npyb.sync()\n"
        f"import uhashlib, ubinascii, gc\nh=uhashlib.sha256()\nf=open({remote_path!r},'rb')\n"
        "while True:\n c=f.read(512)\n if not c: break\n h.update(c)\nf.close()\n"
        "gc.collect()\n"
        "print(ubinascii.hexlify(h.digest()).decode())\n",
    ).strip()
    if out != digest:
        raise RuntimeError(f"SHA256 mismatch on {remote_path}: got {out}, expected {digest}")
    return len(data_bytes)


def build_firmware():
    """Compile every source locally before interrupting a running device."""
    directory = Path(SRC_DIR)
    if {p.name for p in directory.glob("*.py")} != set(FLASH_FILES):
        raise ValueError("固件目录与部署清单不一致")
    return {
        name: strip_python_source((directory / name).read_text(encoding="utf-8"), name)
        for name in FLASH_FILES
    }


# Keep both renames, optional restoration and verification inside a single
# Raw-Paste call. The host can disconnect while the board is still executing.
_DEVICE_FILES = """
import os, pyb, gc, ubinascii, uhashlib
def gp_hash(path):
    h = uhashlib.sha256()
    with open(path, 'rb') as f:
        while True:
            part = f.read(512)
            if not part:
                break
            h.update(part)
    gc.collect()
    return ubinascii.hexlify(h.digest()).decode()
def gp_sync():
    os.sync()
    pyb.sync()
def gp_activate(name, before, after):
    path = '/flash/' + name
    new = path + '.new'
    old = path + '.old'
    files = os.listdir('/flash')
    if name + '.old' in files or gp_hash(new) != after:
        raise ValueError('staged module changed')
    if (gp_hash(path) if name in files else '-') != before:
        raise ValueError('installed module changed')
    if before != '-':
        os.rename(path, old)
    installed = False
    try:
        os.rename(new, path)
        installed = True
        gp_sync()
        if gp_hash(path) != after:
            raise ValueError('installed digest mismatch')
    except Exception:
        if installed:
            os.rename(path, new)
        if before != '-':
            os.rename(old, path)
        gp_sync()
        raise
    if before != '-':
        os.remove(old)
        gp_sync()
"""


def _read_manifest(ser, names):
    out = exec_raw_paste(ser, """
gp_files = os.listdir('/flash')
for gp_name in %r:
    if gp_name + '.new' in gp_files or gp_name + '.old' in gp_files:
        raise ValueError('pending recovery: ' + gp_name)
    print(gp_name, gp_hash('/flash/' + gp_name) if gp_name in gp_files else '-')
""" % list(names))
    hashes = dict(row.split() for row in out.splitlines() if row.strip())
    if set(hashes) != set(names):
        raise RuntimeError("未能完整读取板端模块清单")
    return hashes


def sync_firmware(ser, firmware, verify_only=False):
    if set(firmware) != set(FLASH_FILES):
        raise ValueError("incomplete firmware manifest")
    exec_raw_paste(ser, _DEVICE_FILES)
    expected = {name: hashlib.sha256(data).hexdigest() for name, data in firmware.items()}
    installed = _read_manifest(ser, firmware)
    # Commit entry points last. A power loss may still leave a mixed release.
    order = sorted(FLASH_FILES, key=lambda name: name in ("main.py", "boot.py"))
    changed = [name for name in order if installed[name] != expected[name]]
    if verify_only and changed:
        raise ValueError("板端缺失或与本地不一致的模块 " + ", ".join(changed))
    if changed:
        sizes = [(name, len(firmware[name])) for name in changed]
        exec_raw_paste(ser, """
def gp_preflight(sizes):
    stat = os.statvfs('/flash')
    unit = stat[1] or stat[0]
    free = stat[3]
    for name, size in sizes:
        free -= (size + unit - 1) // unit
        if free < 1:
            raise OSError('not enough staging space for ' + name)
        if name in gp_files:
            free += (os.stat('/flash/' + name)[6] + unit - 1) // unit
gp_preflight(%r)
""" % sizes)
    for name in changed:
        upload_file(ser, "/flash/" + name + ".new", firmware[name])
        exec_raw_paste(ser, "gp_activate(%r, %r, %r)" % (name, installed[name], expected[name]))
        print(f"  [OK] /flash/{name:<18} {len(firmware[name]):>6} B")
    if changed and _read_manifest(ser, firmware) != expected:
        raise RuntimeError("整套模块回读校验失败")
    total = sum(map(len, firmware.values()))
    print(f"[FLASH] {len(firmware)} 个模块 SHA-256 一致，共 {total} B，本次写入 {len(changed)} 个")
    return changed


def merge_config(ser, override):
    """Merge the requested non-secret fields on the device. Don't print existing values."""
    if not override or not set(override) <= {"device_id", "cloud_host", "mqtt_broker"}:
        raise ValueError("unsupported provisioning keys")
    exec_raw_paste(ser, """
import os, pyb, json
def apply_config(changes):
    name = 'gp_config.json'
    path = '/flash/' + name
    files = os.listdir('/flash')
    if name + '.tmp' in files or name + '.old' in files:
        raise ValueError('config recovery pending')
    cfg = {}
    if name in files:
        with open(path, 'rb') as src:
            cfg = json.loads(src.read().decode('utf-8'))
        if not isinstance(cfg, dict):
            raise ValueError('invalid config')
    if all(cfg.get(k) == changes[k] for k in changes):
        return
    cfg.update(changes)
    raw = json.dumps(cfg).encode('utf-8')
    with open(path + '.tmp', 'wb') as dst:
        if dst.write(raw) != len(raw):
            raise OSError('config short write')
    os.sync()
    pyb.sync()
    with open(path + '.tmp', 'rb') as dst:
        if dst.read() != raw:
            raise OSError('config verification failed')
    if name in files:
        os.rename(path, path + '.old')
    try:
        os.rename(path + '.tmp', path)
    except Exception:
        if name in files:
            os.rename(path + '.old', path)
        raise
    os.sync()
    pyb.sync()
    if name in files:
        os.remove(path + '.old')
        os.sync()
        pyb.sync()
apply_config(%r)
""" % override)


def find_default_port():
    cands = sorted(glob.glob("/dev/ttyACM*") + glob.glob("/dev/ttyUSB*") + glob.glob("/dev/cu.usbmodem*"))
    if len(cands) > 1:
        raise ValueError("检测到多个候选串口，请通过 --port 指定目标掌机")
    if not cands:
        raise ValueError("未检测到掌机串口，请检查连接或通过 --port 指定目标")
    return cands[0]


def main():
    parser = argparse.ArgumentParser(description="一键压缩烧录「现世拓麻歌子」MicroPython 固件并执行真机验证")
    parser.add_argument("--port", help="目标掌机串口，多设备时必填")
    parser.add_argument("--baud", type=int, default=115200)
    parser.add_argument("--device-id", default="")
    parser.add_argument("--cloud-host", default="")
    parser.add_argument("--mqtt-broker", default="")
    parser.add_argument("--clean-old", action="store_true", help="清理 /flash 下旧项目残留 .py 文件")
    parser.add_argument("--skip-upload", action="store_true", help="跳过固件上传，直接执行自检/联调")
    parser.add_argument("--verify-only", action="store_true", help="只比对全部模块的 SHA-256，不修改文件")
    parser.add_argument("--silent-test", action="store_true", help="仅做本机 3 秒全零 WAV 回环和播放完成回调，不录音、不发信")
    parser.add_argument("--self-test", action="store_true", help="烧录后执行外设与 BLE 广播本地自检")
    parser.add_argument("--live-test", action="store_true", help="会真实录音、寄信、播放 TTS 和明信片")
    parser.add_argument("--reboot", action="store_true", help="完成后软重启自动运行 main.py")
    args = parser.parse_args()
    provisioning = bool(args.cloud_host or args.mqtt_broker or args.device_id)
    if args.verify_only and (args.skip_upload or args.clean_old or provisioning or args.live_test
                             or args.self_test or args.silent_test):
        parser.error("--verify-only 仅可与串口参数和 --reboot 一起使用")
    if args.skip_upload and (args.clean_old or provisioning):
        parser.error("--skip-upload 不允许清理旧文件或修改配置")
    if args.live_test and (args.self_test or args.silent_test):
        parser.error("录音发信联调与静音/外设自检不能并用")
    if not args.port:
        try:
            args.port = find_default_port()
        except ValueError as exc:
            parser.error(str(exc))
    firmware = None if args.skip_upload else build_firmware()

    if not wait_for_port_free(args.port, timeout=30.0):
        raise RuntimeError(f"串口 {args.port} 持续被其他进程占用")

    import serial

    ser = serial.Serial(args.port, args.baud, timeout=0.2, write_timeout=5, exclusive=True)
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

        if firmware is not None:
            sync_firmware(ser, firmware, verify_only=args.verify_only)

            if args.cloud_host or args.mqtt_broker or args.device_id:
                override = {}
                if args.device_id:
                    override["device_id"] = args.device_id
                if args.cloud_host:
                    override["cloud_host"] = args.cloud_host
                if args.mqtt_broker:
                    override["mqtt_broker"] = args.mqtt_broker
                merge_config(ser, override)
                print("  [OK] 已更新指定的配置项，保留其他本机设置")

        def _fresh_raw_heap():
            ser.reset_input_buffer()
            ser.write(b"\x04")
            _read_until(ser, b"raw REPL; CTRL-B to exit\r\n>", timeout=45.0)

        if args.self_test:
            _fresh_raw_heap()
            print("[SELF-TEST] 正在验证传感器、LCD、BLE 初始化和模拟帧...")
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
app.storage.save_pet_state = lambda obj: False
app.storage.save_last_location = lambda obj: False
app.audio.available = False
app.sensors.sample_environment()
app.sensors.sample_motion()
app._evaluate_physical_state(speak_hw=False)
app.render_lcd(force=True)
app.ble.start(app.pet, mood_state=app.state, level=app.pet["level"], stage_idx=app._stage_idx())
print('HW:', app.state, app.storage.media_name, app.lcd.available, app.ble.mode_label, app.sensors.has_joystick)
app.ble.stop()
adv = gp_ble_pass.build_streetpass_adv_hex('ble_peer_hz', 'YUZU', 4, 'WALKING', 'HZ', 2)
sp = app.handle_command({'action': 'streetpass_hit', 'adv_hex': adv, 'rssi': -53})
print('STREETPASS_OK:', sp.get('ok'), 'GIFT:', (sp.get('peer') or {}).get('exchanged_gift'))
city_res = app.handle_command({'action': 'travel_to', 'city_code': 'CD'})
print('CITY_UNLOCK_OK:', city_res.get('ok'), 'CITY:', city_res.get('current_city'))
if not sp.get('ok') or not city_res.get('ok') or app.pet.get('current_city') != 'CD':
    raise RuntimeError('local state check failed')
gc.collect()
print('SELF_TEST_RAM_FREE:', gc.mem_free())
"""
            print(exec_raw_paste(ser, st_code, timeout=45.0).strip())

        if args.silent_test:
            _fresh_raw_heap()
            src = Path(__file__).with_name("silent_wav.py").read_text(encoding="utf-8")
            report = exec_raw_paste(ser, src, timeout=100).strip()
            print(report)
            if "PLAY_END_MS" not in report or "SCRATCH_REMOVED MIC_IDLE" not in report:
                raise RuntimeError("静音自检结果不完整")

        if args.live_test:
            _fresh_raw_heap()
            print("[LIVE-TEST] 正在执行实网录音、语音明信片传输与喇叭播音...")
            lt_code = """
import sys, time, gc
if '/flash' not in sys.path:
    sys.path.insert(0, '/flash')
gc.collect()
import gp_app
gc.collect()
app = gp_app.GeoPetApp()
info = app.boot()
print('LIVE_BOOT:', info['state'], info['mqtt_online'], info['media'])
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
