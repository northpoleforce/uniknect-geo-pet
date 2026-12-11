# 系统架构与协议说明

## 1. 端云协同架构

```text
STM32 NUCLEO-F413ZH + QADP-EC200UCNAA-Arduino + 1.8" ST7735S Shield
├── 感知层: AHT20 (I2C 0x38) | LIS2DH12 (I2C 0x19) | GL5528 (PC5 ADC) | 五向摇杆 (PC1 ADC) | SW (PC13)
├── 表现层: ST7735S 160x128 像素舞台 (SPI1 DC=PF12 CS=PD14) | EC200U 喇叭 TTS/WAV | 三色 LED
├── 通信层: 4G LTE Cat.1 (MQTT 双 Broker + HTTPS 分块语音) | GNSS/LBS 四级定位 | BLE 0xFFF0 擦肩广播
└── 存储层: STM32 /flash (配置与养成存档 JSON) + EC200U UFS:/SD: (4 槽轮换 WAV 音频)
                                │
             ┌──────────────────┴──────────────────┐
             ▼ 4G MQTT (JSON 遥测/事件/指令)       ▼ 4G HTTPS (2KB 上传 / 8KB Range 下载)
     Mosquitto / 备用 Broker               Nginx HTTPS (/pet/) -> 127.0.0.1:8096
             └──────────────────┬──────────────────┘
                                ▼
              geo_pet_server.py + geo_pet_engine.py (SQLite WAL + WAV 8kHz 规范化)
                                │
                                ▼
              web/geo_pet.html (ST7735 镜像 + Leaflet 地图 + Web Audio + Web Bluetooth)
```

## 2. 硬件引脚分配

| 外设 / 功能 | 接口 | 引脚 / 地址 | 说明 |
| --- | --- | --- | --- |
| AHT20 温湿度 | I2C1 | `0x38` | 高温出汗吐槽 / 低温围巾 / 高湿撑伞 |
| LIS2DH12 三轴加速度 | I2C1 | `0x19` | 走路遛弯计步 / 晃动陪玩 / 跌落头晕 |
| GL5528 光敏电阻 | ADC | `PC5` | 上拉分压，越暗电压越高（`>=2.35V` 睡觉） |
| 五向模拟摇杆 | ADC | `PC1` (`A3`) | 左/上/中/下/右 切换 5 屏菜单与确认 |
| 蓝色用户键 | GPIO IN | `SW` (`PC13`) | 短按互动，长按录音寄送 4G 语音明信片 |
| 1.8" ST7735S 彩屏 | SPI1 | `DC=PF12, CS=PD14` | 160×128 RGB565，严禁占用 `D8/PD8` |
| 三色指示灯 | GPIO OUT | `PB0 / PB7 / PB14` | 绿：清醒在线；蓝：擦肩/串门；红：高温/录音 |

## 3. BLE 3DS 式街头擦肩帧格式（<= 31 字节）

- **AD1（3B）**：`02 01 06`（LE General Discoverable）
- **AD2（<=14B）**：`Complete Local Name`（`0x09`），前缀固定 `UKPET_`，总长不超过 12 字节 ASCII
- **AD3（11B）**：`0A FF 55 4B 01 <id_hi> <id_lo> <level> <mood_code> <city_idx> <stage_idx>`
  - `55 4B 01`：厂商自定义 Magic（`"UK"` + 协议版本 `v1`）
  - `<id_hi><id_lo>`：设备短 ID（16 位哈希）
  - `<level>`：宠物等级（1–99）
  - `<mood_code>`：主状态码（`1=AWAKE`, `2=HOT_SWEAT`, `5=SLEEPING`, `6=WALKING` 等）
  - `<city_idx>`：所在城市图鉴索引（1–10）
  - `<stage_idx>`：进化阶段索引（0–3）

## 4. MQTT 主题与 REST 接口

- **MQTT 上行**：`uniknect/geo_pet/<device_id>/state`、`uniknect/geo_pet/<device_id>/event`
- **MQTT 下行**：`uniknect/geo_pet/<device_id>/cmd`（支持 `feed`、`pet`、`joystick`、`tts`、`simulate_env`、`walk_steps`、`travel_to`、`streetpass_hit`、`play_visit_voice`、`record_postcard`、`update_config`）
- **HTTP API**：
  - `GET /api/health`、`GET /api/state`、`GET /api/export/pet_journal.csv`
  - `POST /api/visits/voice`（支持原始 `audio/wav` 流与 JSON+base64）
  - `GET /api/visits/<visit_id>/audio.wav`（支持 RFC 7233 HTTP 206 Range）
  - `POST /api/streetpass/report`、`POST /api/devices/<device_id>/cmd`、`POST /api/demo/scenario`
