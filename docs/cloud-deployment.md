# 公网 HTTPS 共存部署指南

## 1. 部署前提

- 云服务器已配置 Nginx HTTPS 站点，并在 `server` 块中引入 `/etc/nginx/snippets/quectel-coexist-*.conf`。
- 本机 Mosquitto 运行在 `127.0.0.1:1883`（可选额外桥接备用 Broker）。
- `127.0.0.1:8096` 端口未被占用。

## 2. 执行部署

脚本要求显式指定第 4 个参数 `<extra-broker>`（`host:port` 或 `none`），避免意外连接公共 Broker：

```bash
# 仅使用本机 Mosquitto
./scripts/deploy_geo_pet_cloud.sh my-vps 203.0.113.10 203-0-113-10.sslip.io none

# 或同时桥接备用 MQTT Broker
./scripts/deploy_geo_pet_cloud.sh my-vps 203.0.113.10 203-0-113-10.sslip.io mqtt.example.com:1883
```

## 3. 安全机制说明

- **本地回环绑定**：`quectel-geo-pet.service` 仅监听 `127.0.0.1:8096`，所有公网流量经 Nginx HTTPS 反向代理进入。
- **强制 HTTPS 共存片段**：`/etc/nginx/snippets/quectel-coexist-geo-pet.conf` 在 `location ^~ /pet/` 中内置 `if ($scheme != https) { return 403; }`，并在执行 `nginx -t` 失败时自动回滚旧配置。
- **HTTP 接口安全基线**：无通配符 CORS，`OPTIONS` 返回 `405`，强制 `Content-Type` 检查、JSON 对象校验、请求体大小限制（`413`）及标准安全响应头（`nosniff`、`DENY`、`no-referrer`）。

## 4. 部署后验活

```bash
python3 tools/verify_geo_pet.py --https-url https://203-0-113-10.sslip.io/pet/
```
