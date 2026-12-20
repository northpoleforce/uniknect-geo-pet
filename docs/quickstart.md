# 快速上手

## 本地运行

使用 Python 3.9+。完整验证需要 Node.js 18+。后端使用 Python 标准库，串口工具和测试依赖列在 requirements.txt 中。

```bash
python3 -m pip install -r requirements.txt
python3 tools/verify_geo_pet.py
python3 server/simulate_geo_pet.py
./scripts/geo_pet.sh start --no-mqtt
```

模拟器直接调用掌机的状态机，依次检查热、暗、走路与旅行、模拟擦肩。本地看板位于 http://127.0.0.1:8096/ ，启动时会创建独立的演示掌机和样例数据。关闭 MQTT 后，演示接口仍可用。

## 连接与备份

1. 确认板子已装有带 quectel 模块的 MicroPython，USB 调试串口没有被其他程序占用。Linux 常见为 `/dev/ttyACM0`，macOS 查看 `/dev/cu.usbmodem*`。多板时明确传入 `--port`。
2. 先备份原始代码、内部文件系统和模组存档。备份含配置与凭据，应加密保管并验证可回读。安装时保持供电。
3. 检查板上的 `/flash/gp_config.json`、`/flash/gp_secrets.json` 和 `/flash/gp_ca.pem`。公共仓库不含生产凭据。只做本地养成与蓝牙联调时可不配设备 ID。启用云端前，为每块板单独配置唯一 ID、账户、主题权限、匹配证书的域名、端口与根证书。不要把一台的内部镜像或凭据复制给另一台。见[部署指南](cloud-deployment.md)。
4. 用与上次打包一致的 Python 版本比对。下面所有串口命令会中断主程序。成功时 `--reboot` 回到正常产品模式，环境事件可能触发声音。省略该参数会留在 Raw REPL。

```bash
# 仅比对 13 个压缩模块。缺件、摘要不同或有待恢复文件会返回非零
python3 tools/deploy_geo_pet.py --port /dev/ttyACM0 --verify-only --reboot

# 确认备份后，按差异写入代码，执行隔离外设测试并恢复应用
python3 tools/deploy_geo_pet.py --port /dev/ttyACM0 --self-test --reboot

# 跳过刷写，在本地生成 3 秒全零 PCM，检查存储回环和硬件 PLAY_END
python3 tools/deploy_geo_pet.py --port /dev/ttyACM0 --skip-upload --silent-test --reboot
```

部署工具先编译全部源码，确认暂存空间，再按文件写入 `.new`，双刷盘并比对 SHA-256。旧模块暂存为 `.old`，新文件改名后再次核验，成功才删除旧版。未指定的基础配置项会保留。显式传入 `--device-id`、`--cloud-host`、`--mqtt-broker` 才会合并相应配置。

每次替换只保护当前模块。整套更新期间若失电，可能同时存在新旧版本。遇到 `.new`、`.old` 或 `.tmp` 先保存现场，按住蓝键启动进入安全模式，按可信备份核对完整模块清单，恢复一致版本再重启。不要直接删除配置、证书、存档或未识别的文件。

## 两块板同时连接

用 `python3 -m serial.tools.list_ports -v` 对照两个 ST-LINK 串口和各自的序列号。重新插拔后路径可能改变。候选串口为零或多个时，工具会在发送复位信号前退出，需明确传入 `--port`。给每块板分别备份，逐台比对摘要。

未设置设备 ID 的实机在 VISIT 页显示 `LOCAL MODE`，蓝键长按不会启动 MIC1。蓝牙使用由主控 UID 派生的稳定标识，重启后仍可识别。这一标识用于区分设备，不能用于云端认证。若两块板都只支持 BLE 广播和 GATT 服务，需使用支持主动连接的第三端双向转交名片。

如果串口持续提示 `Waiting for SD/UFS`，先检查通信底板供电和模组启动情况，保留现有存档。确认没有写入进行后再复位。可用空间未知时不要开始录音或清理目录。

若串口和 Ctrl+C 同时无响应，底层驱动可能还没有返回。先留足同步 TLS 握手时间，确认没有更新或保存操作后，再单独复位目标板。应用的存储重试只能处理已经返回的错误。首次保存中断并复位时，先备份现有文件，核对主文件与 `.bak` 内容，避免用初始进度覆盖可恢复的存档。

## 自检范围

- `--self-test` 采样环境与运动，尝试显示与 BLE 初始化，在内存中注入模拟名片和旅行。检查外设返回值及模式，广播可达性另需第二端验证。
- `--silent-test` 使用模组临时 WAV，逐片回读校验全零 PCM 后才播放，最后删除临时文件。测试本身不联网、不触发 TTS、不打开麦克风。
- `--live-test` 会真实播音、录音和发送明信片。它与静音、外设自检互斥。
- `--clean-old` 会删除部署清单外的内部 Python 文件。常规升级不使用它。此仓库未实现 `--clean-ufs-old`，请单独确认模组存储占用。

## 掌机操作

- 摇杆左右切换 PET、CARE、VISIT、DEX、PASS，上下选项或滚动图鉴，中键确认。自动探测模式会在开机时检查 PC1 上拉。
- 运行中蓝键短按抚摸或确认，长按约 0.6 秒启动录音，松开会发信。请先确认目标好友。
- 上电时按住蓝键至少 0.6 秒跳过应用。正常启动还提供 1.5 秒 Ctrl+C 调试窗口。
