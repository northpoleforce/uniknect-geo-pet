# Changelog

## [1.1.1] - 2026-12-20

### 掌机
- 对齐 13 个应用模块。语音可复用经证书校验的 MQTTS 连接，每片 2 KiB，保留 HTTPS Range 直连模式。
- 动态进度、阈值和定位缓存使用 SD/UFS，覆盖前验证上一代备份。配置区运行时只读。
- 修复计步与环境采样重叠、冲击后重复奖励、头晕计时、睡醒滞回、自动 TTS 冷却和跨日步数。优化局部重绘及主循环节拍。
- 区分播放结束、停止与超时。录音停止失败时取消上传，下载失败清理残片，重复来信避免重复计奖。
- 保留启动安全模式决定，增加校时重试和漂移校正。拒绝无效定位。修复 BLE 阶段 0 编码、自身过滤及重复擦肩。

### 配套工具和服务
- 新增按设备启用的 MQTT 音频桥接和重复请求处理。修复 WAV 兼容性、播放统计、地图坐标、演示数据标记和在线状态显示。
- 增量烧录加入暂存、逐文件校验和回滚。新增 `--verify-only`、`--silent-test`、`--basic-auth-file` 和 `--prefer-ipv4`。
- 云部署保留已加固路由，区分匿名访问控制和后端健康检查。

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
