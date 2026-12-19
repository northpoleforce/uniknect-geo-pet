# 公网部署与验活

## 部署前准备

1. 主机需有 Nginx HTTPS 站点、Python 3、systemd 和仅供本机使用的 Mosquitto 监听器 `127.0.0.1:1883`。预留 `127.0.0.1:8096`。站点需包含 `/etc/nginx/snippets/quectel-coexist-*.conf`。
2. 现有路由会保留原始配置，脚本会检查 Basic Auth 指令。新建路由前先准备仅供 Nginx 读取的 `/etc/nginx/geo-pet.htpasswd`。发布前备份原服务、站点配置和数据库。
3. 设备使用独立的经认证 MQTTS 8883 监听器，服务证书须匹配设备配置的域名。部署脚本不代为签发证书、创建账户或配置 Broker ACL。限制每台设备只能向自己的 state、event、audio 发布，只能订阅自己的 cmd、audio_reply。只为需要音频的设备开放对应主题。
4. 在目标机 `/etc/default/quectel-geo-pet` 设置 `GEO_PET_MQTT_AUDIO_DEVICES=pet_a,pet_b`。未设置时不订阅音频主题。修改后需重启相应服务。设备与后端的音频设置应一致。

## 配置板子

- `/flash/gp_config.json` 配置 device_id、mqtt_broker、mqtt_port、mqtt_tls、mqtt_audio、cloud_host、cloud_base_path。建议将 mqtt_port 设为 8883、mqtt_tls 设为 true，单连接音频配置 mqtt_audio 为 true。仓库默认 mqtt_audio 为 false，沿用 HTTPS 模式。默认地址仅作示例。
- `/flash/gp_secrets.json` 保存设备专用 mqtt_user、mqtt_password，可选 ca_file 和 HTTPS 模式使用的 http_basic。不要将这些值写进代码、命令行或遥测。
- `/flash/gp_ca.pem` 保存受信任的根证书。设备使用 CERT_REQUIRED。连接失败时核对时钟、域名、证书链和账户。不要关闭证书校验。

## 安装与验证

在具备变更权限的维护窗口执行。第 4 个参数显式指定为 none 时仅连接本机 Broker。兼容参数 host:port 使用明文 MQTT，只适合受控内网，音频仅经过主 Broker。

```bash
./scripts/deploy_geo_pet_cloud.sh my-vps 203.0.113.10 pet.example.org none
```

脚本使用 rsync 更新独立目录，写入 systemd 单元，保留已有受保护路由。新建路由在 nginx -t 失败时撤销。该回滚范围不包括应用程序和 systemd 文件。脚本会检查服务运行状态、本机健康接口以及公网页面、health 和 state 的匿名 HTTP 401。匿名 401 只证明入口拒绝请求。

用权限为 0600 的本地文件保存一行 `用户名:密码`，放在 Git 仓库外。需要登录后验证时运行以下命令。

```bash
python3 tools/verify_geo_pet.py --https-url https://pet.example.org/pet/ \
  --basic-auth-file "$HOME/.config/geo-pet/dashboard-auth" --prefer-ipv4
```

校验器保留域名证书验证，不携带凭据跟随重定向。它检查 health、十城与设备记录。判断真机在线还需要核对最近遥测时间、设备连接状态、服务端 MQTT 连接及定位来源。外部 HTTPS 验活无法单独证明 Broker ACL 或语音端到端可用。
