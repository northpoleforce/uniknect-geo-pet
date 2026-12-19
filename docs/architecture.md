# 系统架构与协议

## 板端分工

13 个应用模块运行在 STM32 的 MicroPython 上。EC200U 提供蜂窝网络、GNSS、BLE、音频和独立文件系统。

| 责任 | 模块 |
| --- | --- |
| 上电安全模式、调试窗口和自启 | `boot.py`、`main.py` |
| 配置边界、时间校正和调度 | `gp_config.py`、`gp_clock.py`、`gp_app.py` |
| 传感器、显示、音频互斥 | `gp_sensors.py`、`gp_lcd.py`、`gp_audio.py` |
| 位置、4G 和语音分块 | `gp_geo.py`、`gp_comms.py`、`gp_mqtt_audio.py` |
| BLE 擦肩与文件持久化 | `gp_ble_pass.py`、`gp_storage.py` |

## 硬件约束

| 外设 | 接口 | 说明 |
| --- | --- | --- |
| AHT20 / LIS2DH12 | I²C1 0x38 / 0x19 | 温湿度与三轴加速度 |
| GL5528 | PC5 ADC | 电压越高越暗。唤醒阈值至少比入睡阈值低 0.15 V |
| 五向摇杆 | PC1 ADC | 自动模式在启动时下拉 6 ms 检查外部上拉，按键需稳定并归中 |
| 蓝键 | SW / PC13 | 启动时长按进入安全模式，运行时长按录音 |
| ST7735S | SPI1，DC=PF12，CS=PD14 | 160×128 RGB565，保留 D8/PD8 调试串口 |
| 绿、蓝、红 LED | PB0、PB7、PB14 | 睡眠全灭，录音、过热或头晕为红，来信或擦肩为蓝 |

屏幕使用单向 SPI。自动模式在没有显式显示配置时参考摇杆上拉判断扩展板是否在位。显示驱动报告已初始化仅能证明写入路径可用。

## 调度与持久化

- 主循环按 120 ms 目标补足剩余等待时间。同步的温湿度读取、文件写入、网络连接与音频会延长周期。默认每 1.5 秒采环境，每 12 秒查询位置，每 8 秒遥测，每 30 秒比较进度。耗时操作可能延迟采样。
- 录音与回放独占音频。冲击后保持 7 秒头晕，短提示结束后恢复物理状态。睡眠优先于热、冷、湿、步行。自动语音按类别冷却。
- 启动先查询蜂窝状态，未附着会再等最多 4 轮，每轮休眠 2 秒。模组查询、联网和 TLS 握手另计。校时使用有效 GNSS UTC 或 HTTP Date，后者是启动时间参考，未经签名。运行中按单调时钟修正 RTC 漂移。
- 内部 `/flash` 保存代码、基础配置、独立凭据和 CA。运行时优先使用模组 `SD:`，缺卡使用 `UFS:`。插拔卡会切换所见存档，当前不跨介质自动迁移。
- 进度 `gp_state.json`、阈值 `gp_thresholds.json`、定位 `gp_loc.json` 在覆盖前保留经回读验证的上一代 `.bak`。EC200U 的 File 接口缺少原子重命名，首次写入前没有可恢复的上一代。旧版 Flash 存档只用于必要的兼容读取。
- 定位缓存采用 150 m 或 300 s 更新条件。来源依次考虑虚拟旅行、实时 GNSS、可用时的 LBS、历史缓存与默认位置。超过 60 秒或时间异常的实时记录降为缓存。地图在 OSM 使用 WGS-84，在高德使用 GCJ-02，点击回传时先转回 WGS-84。
- 录音槽 `gp_rec.wav` 与播放槽 `gp_p0.wav` 至 `gp_p3.wav` 独立。最近 16 个来信 ID 用于重播去重，重播不重复加礼物。

## 蓝牙

传统广播上限 31 B。Flags 为 `02 01 06`，本地名称以 `UKPET_` 开头，最长 12 个 ASCII 字节。厂商段采用 `0A FF 55 4B 01 <id_hi> <id_lo> <level> <mood> <city> <stage>`。厂商数据本体长 9 B，包含 16 位短 ID、等级、状态、城市索引与进化阶段，阶段 0 有效。

服务为 0xFFF0。0xFFF1 提供 UTF-8 名片，格式为 `PASS|设备ID|昵称|城市|等级|礼物`，尾部可能补零。向 0xFFF2 写握手会触发互动。广播和名片共享去重计时，16 位短 ID 可能碰撞。没有 BLEClient 时仍可被手机或电脑发现和读取。

## 4G 与音频

设备通过 MQTTS 8883 连接主 Broker。后端通过仅在本地开放的 MQTT 1883 桥接，HTTP 服务监听 127.0.0.1:8096，公网入口由 Nginx 处理 HTTPS 和 Basic Auth。

| 设备主题后缀 | 方向 | 数据 |
| --- | --- | --- |
| `state`、`event` | 设备发出 | 状态快照、事件。兼容旧版 heartbeat，不用心跳值覆盖传感器 |
| `cmd` | 设备接收 | 喂食、摇杆、旅行、播放、录音、阈值等 |
| `audio`、`audio_reply` | 设备请求、服务应答 | 仅在启用 MQTT 音频时使用 |

完整主题前缀默认为 `uniknect/geo_pet/<device_id>/`。每次音频请求含 id 和 action。上传顺序为 upload_begin、upload_chunk、upload_finish，下载为 download。每片最多 2,048 B 原始 WAV，Base64 编码，双方核对偏移和总长。设备一次只等一个请求，10 秒超时可用相同 ID 再试一次。服务端每台设备保留一个活跃上传和最近一次应答，空闲 120 秒失效。只有主 Broker 上明确启用的设备才使用音频主题。HTTPS 模式另使用 2 KiB 上传与 8 KiB Range 下载，堆空间受限时宜优先使用 MQTTS。

后端保存 SQLite WAL 和独立 WAV 文件，规范为 8 kHz / 16-bit / Mono、最长 15 秒、44 字节头和 32 柱 RMS 波形。收到播放结束回调后计次。网页动作显示提交状态，实际结果依赖掌机后续的遥测与事件。

- 查询接口包括 `GET /api/health`、`GET /api/state`、`GET /api/export/pet_journal.csv`。
- 音频接口包括 `POST /api/visits/voice`、`GET /api/visits/<visit_id>/audio.wav` 和 `POST /api/visits/<visit_id>/played`。
- 控制接口包括 `POST /api/devices/<device_id>/cmd`、`POST /api/streetpass/report` 和 `POST /api/demo/scenario`。选择真机时，场景按钮也会发送真实控制指令。
