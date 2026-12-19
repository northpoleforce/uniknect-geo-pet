#!/usr/bin/env bash
set -euo pipefail

ROOT_DIR="$(cd "$(dirname "${BASH_SOURCE[0]}")/.." && pwd)"
REMOTE_HOST="${1:-}"
SERVER_IP="${2:-}"
HTTPS_DOMAIN="${3:-}"
EXTRA_BROKER="${4:-${GEO_PET_EXTRA_BROKER:-}}"

usage() {
  echo "Usage: $0 <ssh-host> <server-ip> <https-domain> <extra-broker|none>" >&2
  echo "Example: $0 quectel-cloud 203.0.113.10 203-0-113-10.sslip.io none" >&2
}

if [ -z "$REMOTE_HOST" ] || [ -z "$SERVER_IP" ] || [ -z "$HTTPS_DOMAIN" ]; then
  usage
  exit 2
fi

if [ -z "$EXTRA_BROKER" ]; then
  echo "[ERROR] 必须显式传入第 4 个参数 extra-broker（格式 host:port 或 none）" >&2
  usage
  exit 2
fi

if [ "$EXTRA_BROKER" != "none" ]; then
  if ! [[ "$EXTRA_BROKER" =~ ^[A-Za-z0-9.-]+:[0-9]{1,5}$ ]] || (( 10#${EXTRA_BROKER##*:} < 1 || 10#${EXTRA_BROKER##*:} > 65535 )); then
    echo "[ERROR] 无效的 extra-broker 格式: '${EXTRA_BROKER}'（请使用 host:port 或 none）" >&2
    exit 2
  fi
fi

if ! [[ "$HTTPS_DOMAIN" =~ ^[A-Za-z0-9][A-Za-z0-9.-]*$ ]]; then
  echo "[ERROR] HTTPS 域名无效" >&2
  exit 2
fi

REMOTE_DIR="/opt/quectel-geo-pet"
SERVICE_NAME="quectel-geo-pet"
BIND_HOST="127.0.0.1"
BIND_PORT="8096"
PUBLIC_URL="https://${HTTPS_DOMAIN}/pet/"

echo "=== 部署现世拓麻歌子 HTTPS 共存服务 -> ${REMOTE_HOST} (${PUBLIC_URL}) ==="

# 1. 部署前本地静态语法校验
python3 -m py_compile \
  "$ROOT_DIR/micropython/geo_pet/gp_config.py" \
  "$ROOT_DIR/micropython/geo_pet/gp_geo.py" \
  "$ROOT_DIR/micropython/geo_pet/gp_ble_pass.py" \
  "$ROOT_DIR/server/mqtt_lite.py" \
  "$ROOT_DIR/server/mqtt_audio.py" \
  "$ROOT_DIR/server/geo_pet_engine.py" \
  "$ROOT_DIR/server/geo_pet_server.py"

if command -v node >/dev/null 2>&1; then
  python3 - "$ROOT_DIR/web/geo_pet.html" <<'PYEOF'
import re, subprocess, sys
html = open(sys.argv[1], encoding="utf-8").read()
scripts = re.findall(r"<script(?![^>]*\bsrc=)[^>]*>(.*?)</script>", html, flags=re.S | re.I)
js = "\n".join(s for s in scripts if s.strip())
p = subprocess.run(["node", "--check"], input=js, text=True, capture_output=True)
if p.returncode != 0:
    sys.stderr.write(p.stderr)
    sys.exit(p.returncode)
PYEOF
  echo "[OK] 本地 Python + 前端 JS 静态语法校验通过"
fi

CTRL_SOCK="/tmp/ssh-quectel-pet-deploy-$$.sock"
SSH_OPTS="-o BatchMode=yes -o ConnectTimeout=25 -o ServerAliveInterval=10 -o ServerAliveCountMax=3 -o ControlMaster=auto -o ControlPath=${CTRL_SOCK} -o ControlPersist=60"
cleanup_ssh() {
  ssh -o ControlPath="${CTRL_SOCK}" -O exit "$REMOTE_HOST" >/dev/null 2>&1 || true
  rm -f "$CTRL_SOCK"
}
trap cleanup_ssh EXIT

for attempt in 1 2 3; do
  if ssh $SSH_OPTS "$REMOTE_HOST" "mkdir -p ${REMOTE_DIR}/data/geo_pet_audio ${REMOTE_DIR}/server ${REMOTE_DIR}/web/vendor ${REMOTE_DIR}/micropython/geo_pet /etc/nginx/snippets"; then
    break
  fi
  if [ "$attempt" -eq 3 ]; then
    echo "[ERROR] SSH 连接 ${REMOTE_HOST} 连续 3 次失败" >&2
    exit 1
  fi
  sleep 2
done

# 2. 仅同步现世拓麻歌子项目文件至独立目录 /opt/quectel-geo-pet，不触碰已有服务
rsync -az -e "ssh $SSH_OPTS" \
  "$ROOT_DIR/server/geo_pet_server.py" \
  "$ROOT_DIR/server/geo_pet_engine.py" \
  "$ROOT_DIR/server/mqtt_lite.py" \
  "$ROOT_DIR/server/mqtt_audio.py" \
  "${REMOTE_HOST}:${REMOTE_DIR}/server/"

rsync -az -e "ssh $SSH_OPTS" \
  "$ROOT_DIR/web/geo_pet.html" \
  "${REMOTE_HOST}:${REMOTE_DIR}/web/"

rsync -az -e "ssh $SSH_OPTS" \
  "$ROOT_DIR/web/vendor/leaflet.min.css" \
  "$ROOT_DIR/web/vendor/leaflet.min.js" \
  "${REMOTE_HOST}:${REMOTE_DIR}/web/vendor/"

rsync -az -e "ssh $SSH_OPTS" \
  "$ROOT_DIR/micropython/geo_pet/gp_config.py" \
  "$ROOT_DIR/micropython/geo_pet/gp_geo.py" \
  "$ROOT_DIR/micropython/geo_pet/gp_ble_pass.py" \
  "$ROOT_DIR/micropython/geo_pet/gp_clock.py" \
  "${REMOTE_HOST}:${REMOTE_DIR}/micropython/geo_pet/"

# 3. 远端配置 systemd 与独立 Nginx 共存片段（强制 HTTPS + nginx -t 失败自动回滚）
ssh $SSH_OPTS "$REMOTE_HOST" bash -s -- "$REMOTE_DIR" "$SERVICE_NAME" "$BIND_HOST" "$BIND_PORT" "$PUBLIC_URL" "$EXTRA_BROKER" <<'REMOTE_EOF'
set -euo pipefail
REMOTE_DIR="$1"
SERVICE_NAME="$2"
BIND_HOST="$3"
BIND_PORT="$4"
PUBLIC_URL="$5"
EXTRA_BROKER="$6"

SNIPPET_FILE="/etc/nginx/snippets/quectel-coexist-geo-pet.conf"
AUTH_FILE="/etc/nginx/geo-pet.htpasswd"
if [ -f "$SNIPPET_FILE" ]; then
  # Keep custom realms, password-file paths, proxy headers and any extra
  # access controls intact. Existing routes are never rewritten.
  if ! grep -Eq '^[[:space:]]*auth_basic[[:space:]]+[^;]+;' "$SNIPPET_FILE" ||
     grep -Eq '^[[:space:]]*auth_basic[[:space:]]+off[[:space:]]*;' "$SNIPPET_FILE" ||
     ! grep -Eq '^[[:space:]]*auth_basic_user_file[[:space:]]+[^;]+;' "$SNIPPET_FILE"; then
    echo "[ERROR] 现有路由缺少可确认的 Basic Auth 配置，已保留原文件" >&2
    exit 1
  fi
elif [ ! -s "$AUTH_FILE" ]; then
  echo "[ERROR] 新路由需要预先配置 ${AUTH_FILE}" >&2
  exit 1
fi

if ss -tulpn | grep -q ":${BIND_PORT} " && ! systemctl is-active --quiet "${SERVICE_NAME}.service"; then
  echo "[ERROR] 端口 ${BIND_PORT} 已被其他进程占用，中止部署以防冲突" >&2
  ss -tulpn | grep ":${BIND_PORT} " >&2
  exit 1
fi

EXTRA_ARGS=""
if [ -n "$EXTRA_BROKER" ] && [ "$EXTRA_BROKER" != "none" ]; then
  EXTRA_ARGS="--extra-broker ${EXTRA_BROKER}"
fi

cat >/etc/systemd/system/${SERVICE_NAME}.service <<EOF
[Unit]
Description=UniKnect Geo-Tamagotchi (4G Physical-World Linked Electronic Pet) Server
After=network-online.target mosquitto.service
Wants=network-online.target mosquitto.service

[Service]
Type=simple
WorkingDirectory=${REMOTE_DIR}/server
EnvironmentFile=-/etc/default/${SERVICE_NAME}
ExecStart=/usr/bin/python3 -u ${REMOTE_DIR}/server/geo_pet_server.py --host ${BIND_HOST} --port ${BIND_PORT} --broker 127.0.0.1 --mqtt-port 1883 ${EXTRA_ARGS} --db ${REMOTE_DIR}/data/geo_pet.db --public-url ${PUBLIC_URL} --seed-demo
Restart=always
RestartSec=3
StandardOutput=journal
StandardError=journal

[Install]
WantedBy=multi-user.target
EOF

CREATED_SNIPPET=0
if [ ! -f "$SNIPPET_FILE" ]; then
  cat >"$SNIPPET_FILE" <<EOF
# UniKnect 现世拓麻歌子（4G 物理世界联动电子宠物掌机）共存路由（托管于 /pet/，不干扰其他服务）
location = /pet {
    return 301 https://\$host/pet/;
}

location ^~ /pet/ {
    if (\$scheme != https) { return 403; }
    auth_basic "Geo Pet";
    auth_basic_user_file ${AUTH_FILE};
    proxy_pass http://${BIND_HOST}:${BIND_PORT}/;
    proxy_http_version 1.1;
    proxy_set_header Host \$host;
    proxy_set_header X-Real-IP \$remote_addr;
    proxy_set_header X-Forwarded-For \$proxy_add_x_forwarded_for;
    proxy_set_header X-Forwarded-Proto \$scheme;
    client_max_body_size 8m;
    proxy_read_timeout 60s;
}
EOF
  CREATED_SNIPPET=1
fi

if ! nginx -t; then
  echo "[ERROR] nginx -t 校验失败，保留原有配置" >&2
  if [ "$CREATED_SNIPPET" -eq 1 ]; then
    rm -f "$SNIPPET_FILE"
  fi
  exit 1
fi

systemctl daemon-reload
systemctl enable "${SERVICE_NAME}.service" >/dev/null 2>&1 || true
systemctl restart "${SERVICE_NAME}.service"
systemctl reload nginx

sleep 2
systemctl is-active --quiet "${SERVICE_NAME}.service"
systemctl is-active --quiet nginx.service
curl -fsS --max-time 5 "http://${BIND_HOST}:${BIND_PORT}/api/health" |
  python3 -c 'import json,sys; sys.exit(json.load(sys.stdin).get("status") != "ok")'
echo "[OK] 本机后端健康检查通过"
REMOTE_EOF

# 4. Check the anonymous access boundary separately from backend health.
echo "=== 公网 HTTPS 访问控制检查 ==="
CURL_OPTS=(-4 --connect-timeout 12 --max-time 25 --retry 4 --retry-delay 2 --retry-all-errors)
for path in "" "api/health" "api/state"; do
  code="$(curl "${CURL_OPTS[@]}" -sS -o /dev/null -w '%{http_code}' "${PUBLIC_URL}${path}")"
  if [ "$code" != "401" ]; then
    echo "[ERROR] ${PUBLIC_URL}${path} 匿名请求应返回 401，实际 HTTP ${code}" >&2
    exit 1
  fi
done
echo "[OK] 匿名访问已被拒绝。登录后验活可用 tools/verify_geo_pet.py --https-url ${PUBLIC_URL} --basic-auth-file <file>"
