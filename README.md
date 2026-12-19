# UniKnect 现世拓麻歌子（Geo-Tamagotchi）

这是一台由光照、温湿度、运动和位置驱动的电子宠物掌机。硬件为 UniKnect Gen1 Pro、STM32 NUCLEO-F413ZH、QADP-EC200UCNAA-Arduino 与可选的 1.8 英寸 ST7735S 摇杆扩展板。应用版本为 **1.1.1**。

## 可以做什么

- AHT20 和 GL5528 控制作息与天气动作。默认温度达到 29.5°C 出汗，降至 15°C 裹围巾，湿度达到 78%RH 撑伞。光敏电压达到 2.35 V 入睡，降至 1.85 V 唤醒。
- LIS2DH12 区分计步、轻晃和冲击。冲击后保留 7 秒头晕状态。按上海日期统计每日步数。
- 10 座城市的围栏半径为 85 km。实时 GNSS、可选 LBS、缓存、默认位置与手动漫游分别标记。手动漫游可解锁图鉴，默认位置和过期缓存不会触发新奖励。
- 蓝键长按录制 8 kHz、16 位、单声道 WAV。启用 MQTT 音频时，语音和遥测共用经证书校验的 MQTTS 连接，每片原始数据不超过 2,048 B。另有独立的 HTTPS Range 客户端。
- BLE 广播含等级、心情、城市和阶段。0xFFF0 服务提供名片读取与握手。自动扫描和基站定位分别依赖固件提供 BLEClient 与 LBS。
- 本地看板使用设备回传的状态重绘 160×128 舞台，支持五向操作、十城地图、语音明信片、擦肩记录和阈值调节。屏幕画面由浏览器绘制，设备没有传送逐帧截图。

## 快速验证

需要 Python 3.9 或更新版本。安装 Node.js 18+ 可以同时运行看板逻辑测试。

```bash
python3 -m pip install -r requirements.txt
./scripts/geo_pet.sh verify
./scripts/geo_pet.sh sim
./scripts/geo_pet.sh start --no-mqtt
```

最后一条命令启动本地演练看板。打开 [本地页面](http://127.0.0.1:8096/)。模拟器独立运行，不会把虚拟传感器数据注入真实设备。

## 连接掌机

先确认目标串口和独立备份。串口操作会中断应用，成功后可用 `--reboot` 恢复自启。已配置的板子可先做逐模块比对。

```bash
python3 tools/deploy_geo_pet.py --port /dev/ttyACM0 --verify-only --reboot
```

写入时只更新不同的模块，保留配置、凭据和证书。静音自检、首次配置和中断恢复步骤见[快速上手](docs/quickstart.md)。

## 1.1.1 单板验证范围

| 项目 | 实测和边界 |
| --- | --- |
| 13 个压缩模块 | 合计 136,522 B，目标板内部文件系统剩余 82,944 B。压缩结果受 Python 版本影响 |
| 主循环 | 目标间隔 120 ms。20 分钟内共 8,952 轮，93.42% 在 125 ms 内完成，最慢 1,110 ms |
| 外设 | 识别 0x38 与 0x19。PC5 在暗处为 3.00–3.04 V，状态进入睡眠，三色灯输出为低。已完成 LCD 写入，未人工核对像素 |
| BLE | 27 B 广播，另一台终端读到 9 B 厂商字段与 160 B 名片。未实际写握手 |
| 音频 | 48,044 B 全零 WAV 在板内回环，上下行各 24 片，3.379 秒收到 PLAY_END。未实录或向好友发信 |
| 联网与定位 | 4G MQTTS 8883 已连接。室内 GNSS 没有有效定位，当前固件缺少 LBS、BLEClient |

## 目录和文档

- `micropython/geo_pet/` 内含掌机端 13 个运行模块，`tools/` 内含压缩部署、静音自检与回归入口。
- `server/` 提供 Python 标准库后端、SQLite 数据库、音频规范化、MQTT 桥接及模拟器。
- `web/` 提供看板和 Leaflet 静态资源，`scripts/` 提供本机运行与独立部署脚本，`tests/` 是离线回归。
- [系统架构与协议](docs/architecture.md) · [公网部署与验活](docs/cloud-deployment.md) · [变更记录](CHANGELOG.md)

项目采用 [MIT License](LICENSE)。
