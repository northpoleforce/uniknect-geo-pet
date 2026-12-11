# 快速上手指南

## 1. 环境准备

宿主机需要 Python 3.8+（建议 3.10/3.11），若需刷写实机固件请安装串口库：

```bash
pip install -r requirements.txt
```

## 2. 本地体验（无需硬件）

1. 启动后端与看板：
   ```bash
   ./scripts/geo_pet.sh start --no-mqtt
   ```
2. 浏览器访问 `http://127.0.0.1:8096/`。
3. 可直接体验：
   - 顶部「物理世界联动场景演练」一键触发 32.4°C 出汗吐槽、关灯睡觉、遛弯游成都、跨城语音串门与 BLE 擦肩；
   - 点击城市图鉴地图或右侧卡片解锁 10 座城市限定精灵与零食；
   - 在「4G 跨城串门与语音」中用浏览器麦克风录制 8kHz WAV 明信片并试听波形；
   - 在「BLE 街头擦肩广场」中查看 31B 广播帧或用 Chrome Web Bluetooth 直连已烧录的开发板。

## 3. 真机烧录与实测

连接 UniKnect Gen1 Pro USB 串口（通常为 `/dev/ttyACM0`），确认已插好 4G SIM 卡、天线与 1.8" TFT Shield：

```bash
python3 tools/deploy_geo_pet.py \
  --port /dev/ttyACM0 \
  --cloud-host 203-0-113-10.sslip.io \
  --mqtt-broker 203.0.113.10 \
  --clean-old --self-test --reboot
```

烧录脚本会自动通过标准库 AST 压缩 12 个固件模块、写入 `/flash` 并逐一做 SHA-256 校验，随后自动进入真机自检并软重启运行 `main.py`。

## 4. 掌机实体交互说明

- **五向摇杆左/右**：在 `PET`（舞台）、`CARE`（照料）、`VISIT`（4G 串门）、`DEX`（城市图鉴）、`PASS`（BLE 擦肩）五个页面之间切换。
- **五向摇杆上/下 + 中键按下**：移动光标并执行当前菜单项。
- **蓝色用户键 `SW`**：短按抚摸/确认；长按超过 0.6 秒开始 `MIC1` 录音，松手后自动通过 4G HTTPS 寄出语音明信片。
- **安全模式**：上电瞬间按住蓝键 `SW` 超过 0.6 秒可跳过 `main.py` 进入 REPL 调试。
