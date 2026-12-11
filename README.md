# UniKnect 现世拓麻歌子（Geo-Tamagotchi）

基于移远 **UniKnect Gen1 Pro（STM32 NUCLEO-F413ZH + QADP-EC200UCNAA-Arduino + 1.8" ST7735S 彩屏与五向摇杆）** 的 4G 物理世界联动电子宠物掌机。电子宠物不再只按时间掉数值，而是直接由真实世界的温湿度、光照、三轴运动、地理坐标、4G 语音链路与近距蓝牙共同驱动。

## 核心功能

- **AHT20 环境温湿度反向驱动（I2C `0x38`）**：室温超过阈值（默认 `29.5°C`）时彩屏切换出汗动画并通过 EC200U 中文 TTS 播报吐槽；低温（`<15.0°C`）自动裹围巾；高湿（`>78%RH`）撑起小伞。
- **GL5528 光敏作息联动（ADC `PC5`）**：关灯或遮光使光敏电压升至 `>=2.35V` 时自动盖被子睡觉并恢复精力，环境重新变亮后自动唤醒。
- **LIS2DH12 三轴遛弯计步（I2C `0x19`）**：内置一阶重力基线滤波与步频窗口识别，携带走路自动计步增加经验与心情，轻晃触发陪玩，剧烈跌落触发头晕状态。
- **GNSS / LBS 跨城限定图鉴**：内置 10 座代表性中国城市地理围栏与 WGS-84/GCJ-02 坐标纠偏，抵达城市 85 km 圈内自动解锁限定像素精灵、地标邮戳与城市特产零食。
- **4G 跨城串门与语音明信片**：长按蓝键 `SW` 或在摇杆菜单通过 `MIC1` 录制 8kHz/16-bit/Mono PCM WAV，经 4G HTTPS 2KB 流式分块上传至云端；收到好友跨城串门时，先用 TTS 播报来信信息，再以单次 TLS + HTTP/1.1 Keep-Alive + 8KB Range 分片下载并调用 `Audio.play_local()` 原声播放。
- **3DS 式 BLE 街头擦肩交友**：启动 `quectel.BLE` GATT Server（服务 `0xFFF0`，名片读取 `0xFFF1`，握手写入 `0xFFF2`）并广播严格 `<=31B` 的 `UKPET_*` 厂商自定义帧（Magic `55 4B 01` + 短 ID + 等级 + 状态 + 城市索引 + 阶段），支持浏览器 Web Bluetooth 直连握手，并在搭载 `quectel.BLEClient` 的固件上自动开启周期被动扫描。
- **明亮浅色低饱和度 Web 看板**：单文件零构建依赖，采用克制的浅色仪器仪表布局，包含 3 倍像素级 ST7735S 实时镜像、五向摇杆远控、十城地图与限定图鉴、网页 8kHz 录音与 32 柱波形播放器、BLE 擦肩雷达与 31B 帧解析器、以及多传感遥测曲线与阈值下发面板。

## 真机实测指标（STM32 NUCLEO-F413ZH + QADP-EC200UCNAA）

| 指标项 | 实测结果 |
| --- | --- |
| 固件体量（12 个模块 AST 压缩后） | `108,025 B`，板载 `/flash` 剩余 `115,200 / 227,840 B` |
| 启动后剩余堆内存（全外设就绪） | `94,272 B`（持续运行 MQTT + BLE + LCD 稳态约 `65,040 B`） |
| 物理传感器实测 | `AHT20` `24.7°C / 58.4%RH`，`GL5528` `3.08 V`（自动入睡），`LIS2DH12` `0.975 g` |
| 4G Cat.1 信号与语音明信片实测 | `RSRP -87 dBm`，`MIC1` 录音 `2.72 s`（`43,520 B`）HTTPS 分块上传并 8KB Range 回放 `play_ok: True` |
| BLE 街头擦肩广播 | `quectel.BLE` `0xFFF0` 启动就绪，广播帧 `26 B`（`<= 31 B` 上限） |

## 快速开始

### 1. 运行自动化校验与测试

```bash
pip install -r requirements.txt
./scripts/geo_pet.sh verify
```

### 2. 无硬件运行本地看板与掌机模拟器

```bash
# 启动本地云端服务与浅色看板（默认仅监听 127.0.0.1:8096）
./scripts/geo_pet.sh start --no-mqtt

# 另一终端运行无硬件全流程掌机模拟器
./scripts/geo_pet.sh sim
```

浏览器打开 `http://127.0.0.1:8096/` 即可体验 6 组物理联动场景、十城图鉴、8kHz 录音串门与 BLE 擦肩雷达。

### 3. 一键烧录到 UniKnect Gen1 Pro 开发板

```bash
python3 tools/deploy_geo_pet.py \
  --port /dev/ttyACM0 \
  --cloud-host your-domain.example \
  --mqtt-broker your-broker.example \
  --clean-old --self-test --reboot
```

### 4. 部署到公网 HTTPS 服务器（与现有 Nginx 共存）

```bash
./scripts/deploy_geo_pet_cloud.sh <ssh-host> <server-ip> <https-domain> <extra-broker|none>
```

详细文档见：
- [快速上手指南](docs/quickstart.md)
- [系统架构与协议说明](docs/architecture.md)
- [公网 HTTPS 部署指南](docs/cloud-deployment.md)

## 仓库目录结构

```text
.
├── micropython/geo_pet/   # STM32 + EC200U MicroPython 12 模块固件
├── server/                # 零第三方依赖 Python 标准库后端（SQLite WAL + WAV 规范化 + MQTT 桥接）
├── web/                   # 浅色低饱和度 Web 看板与本地 Leaflet 静态资源
├── tools/                 # Raw-Paste AST 压缩烧录工具与全栈静态/动态验证器
├── scripts/               # 本地快捷入口与 Nginx HTTPS 共存部署脚本
├── tests/                 # 单元测试、HTTP 安全基线测试与云部署参数安全测试
└── docs/                  # 架构、快速上手与云端部署文档
```

## 开源协议

本项目基于 [MIT License](LICENSE) 开源。
