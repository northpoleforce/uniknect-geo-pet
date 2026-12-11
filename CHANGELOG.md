# Changelog

## [1.0.0] - 2026-12-11

### Added
- 完成 STM32 NUCLEO-F413ZH + QADP-EC200UCNAA 12 模块 MicroPython 固件（`micropython/geo_pet/`）：
  - `AHT20` 高温出汗 TTS 吐槽、低温围巾、高湿撑伞状态驱动；
  - `GL5528` 光敏关灯盖被睡觉与亮光唤醒状态机；
  - `LIS2DH12` 一阶高通重力滤波遛弯计步、晃动陪玩与跌落头晕检测；
  - `GNSS/LBS` 四级定位引擎与 10 座中国城市限定图鉴及特产背包；
  - `MIC1` 8kHz WAV 录音 2KB 流式上传与单 TLS Keep-Alive 8KB Range 下载原声回放；
  - `quectel.BLE` `0xFFF0` GATT Server 与 `<=31B` 自定义街头擦肩广播帧（兼容 `BLEClient` 扫描与 Web Bluetooth）。
- 完成零第三方依赖 Python 标准库后端（`server/geo_pet_engine.py`、`server/geo_pet_server.py`、`server/mqtt_lite.py`），内置 SQLite WAL、任意 PCM WAV 转 8kHz 单声道规范化、32 柱波形提取、双 Broker MQTT 桥接与 HTTP 安全基线防护。
- 完成明亮浅色低饱和度 Web 看板（`web/geo_pet.html`），支持 160×128 ST7735S 像素镜像、五向摇杆远控、十城地图、网页 8kHz 录音与 Web Bluetooth 擦肩。
- 完成 Raw-Paste AST 压缩烧录脚本（`tools/deploy_geo_pet.py`）、Nginx HTTPS 共存部署脚本（`scripts/deploy_geo_pet_cloud.sh`）与全量自动化测试套件（`tests/`）。
