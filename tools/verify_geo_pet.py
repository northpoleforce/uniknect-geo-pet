# verify_geo_pet.py - 现世拓麻歌子全栈静态校验、MicroPython AST 检查、安全扫描、单元测试与公网 HTTPS 验活

import argparse
import ast
import json
import os
import py_compile
import re
import shutil
import subprocess
import sys
import base64
import http.client
from pathlib import Path
import socket
from urllib.parse import urlsplit

ROOT_DIR = os.path.abspath(os.path.join(os.path.dirname(__file__), ".."))
MP_DIR = os.path.join(ROOT_DIR, "micropython", "geo_pet")
SERVER_FILES = [
    os.path.join(ROOT_DIR, "server", "mqtt_lite.py"),
    os.path.join(ROOT_DIR, "server", "mqtt_audio.py"),
    os.path.join(ROOT_DIR, "server", "geo_pet_engine.py"),
    os.path.join(ROOT_DIR, "server", "geo_pet_server.py"),
    os.path.join(ROOT_DIR, "server", "simulate_geo_pet.py"),
]
TOOL_FILES = [
    os.path.join(ROOT_DIR, "tools", "deploy_geo_pet.py"),
    os.path.join(ROOT_DIR, "tools", "silent_wav.py"),
    os.path.join(ROOT_DIR, "tools", "verify_geo_pet.py"),
]
SCRIPT_FILES = [
    os.path.join(ROOT_DIR, "scripts", "geo_pet.sh"),
    os.path.join(ROOT_DIR, "scripts", "deploy_geo_pet_cloud.sh"),
]
WEB_HTML = os.path.join(ROOT_DIR, "web", "geo_pet.html")


def check_micropython_ast():
    from deploy_geo_pet import FLASH_FILES, strip_python_source

    files = sorted(Path(MP_DIR).glob("*.py"))
    if len(FLASH_FILES) != 13 or {fp.name for fp in files} != set(FLASH_FILES):
        raise ValueError("Firmware source files must match the 13-module deployment manifest")
    total = 0
    for fp in files:
        py_compile.compile(str(fp), doraise=True)
        src = fp.read_text(encoding="utf-8")
        total += len(strip_python_source(src, fp.name))
        tree = ast.parse(src, filename=str(fp))
        for node in ast.walk(tree):
            if isinstance(node, ast.JoinedStr):
                raise AssertionError(f"MicroPython f-string forbidden in {fp}:{node.lineno}")
            if isinstance(node, ast.Constant) and node.value in ("D8", "PD8"):
                raise AssertionError(f"D8/PD8 is reserved for REPL UART in {fp}:{node.lineno}")
    print(f"[OK] MicroPython AST + py_compile ({len(files)} modules, {total} B compressed)")


def check_python_and_shell():
    for fp in SERVER_FILES + TOOL_FILES:
        py_compile.compile(fp, doraise=True)
    for sp in SCRIPT_FILES:
        subprocess.run(["bash", "-n", sp], check=True)
    print("[OK] Python server/tools + Bash scripts syntax passed")


def check_frontend_js_and_xss():
    html = Path(WEB_HTML).read_text(encoding="utf-8")
    # 禁止动态内联 onclick 拼接以防 XSS
    if re.search(r'\bonclick\s*=', html, flags=re.I):
        raise AssertionError("Inline onclick attribute detected in geo_pet.html")
    scripts = re.findall(r"<script(?![^>]*\bsrc=)[^>]*>(.*?)</script>", html, flags=re.S | re.I)
    js = "\n".join(s for s in scripts if s.strip())
    if not js.strip():
        raise ValueError("No embedded dashboard script found")
    print("[OK] Dashboard has no inline onclick attributes")
    if not shutil.which("node"):
        print("[SKIP] Node.js unavailable, JS syntax and dashboard logic were not checked")
        return
    p = subprocess.run(["node", "--check"], input=js, text=True, capture_output=True)
    if p.returncode != 0:
        raise AssertionError(f"Frontend JS syntax error:\n{p.stderr}")
    print("[OK] Frontend JS syntax passed")


def run_pytest():
    subprocess.run([sys.executable, "-m", "pytest", "-q", os.path.join(ROOT_DIR, "tests")], check=True)
    print("[OK] Pytest suite passed")


def _ipv4_first(address, timeout, source_address=None, **kwargs):
    host, port = address
    resolved = socket.getaddrinfo(host, port, type=socket.SOCK_STREAM)
    resolved.sort(key=lambda item: item[0] != socket.AF_INET)
    error = OSError("DNS returned no addresses")
    for family, typ, proto, _, endpoint in resolved:
        sock = socket.socket(family, typ, proto)
        try:
            sock.settimeout(timeout)
            if source_address:
                sock.bind(source_address)
            sock.connect(endpoint)
            return sock
        except OSError as exc:
            error = exc
            sock.close()
    raise error


def _read_https(url, auth_file=None, prefer_ipv4=False):
    parts = urlsplit(url)
    if (parts.scheme != "https" or not parts.hostname or parts.username is not None
            or parts.password is not None or parts.query or parts.fragment):
        raise ValueError("expected an HTTPS base URL without embedded credentials, query or fragment")
    headers = {}
    if auth_file:
        pair = Path(auth_file).read_bytes().rstrip(b"\r\n")
        user, _, password = pair.partition(b":")
        if not user or not password or b"\n" in pair or b"\r" in pair:
            raise ValueError("expected a single username:password line")
        headers["Authorization"] = "Basic " + base64.b64encode(pair).decode("ascii")
    # Use a verified connection to this host only. Do not follow redirects
    # with an Authorization header or print the returned page or credentials.
    for attempt in range(3):
        conn = http.client.HTTPSConnection(parts.hostname, parts.port or 443, timeout=18)
        if prefer_ipv4:
            conn._create_connection = _ipv4_first
        try:
            conn.request("GET", parts.path or "/", headers=headers)
            resp = conn.getresponse()
            if resp.status == 401:
                raise PermissionError("HTTP 401 — authentication required or rejected")
            if resp.status != 200:
                raise ValueError("HTTPS check failed (HTTP %d)" % resp.status)
            return json.loads(resp.read().decode("utf-8"))
        except PermissionError:
            raise
        except (OSError, http.client.HTTPException):
            if attempt == 2:
                raise
        finally:
            conn.close()


def check_live_https(base_url, auth_file=None, prefer_ipv4=False):
    base = base_url.rstrip("/") + "/"
    health = _read_https(base + "api/health", auth_file, prefer_ipv4)
    if health.get("status") != "ok":
        raise ValueError("unexpected health response")
    state = _read_https(base + "api/state", auth_file, prefer_ipv4)
    if len(state.get("city_atlas", [])) != 10 or not state.get("pets"):
        raise ValueError("incomplete dashboard state")
    print(f"[OK] Live HTTPS: 10 cities, {len(state['pets'])} device records")


def main():
    if not __debug__:
        raise RuntimeError("Run without -O so test assertions cannot be disabled")
    parser = argparse.ArgumentParser(description="现世拓麻歌子全栈自动化验证器")
    parser.add_argument("--https-url", default="", help="可选：校验已部署公网 HTTPS 看板地址")
    parser.add_argument("--basic-auth-file", help="仅用于 HTTPS 验证，文件中放一行 用户名:密码")
    parser.add_argument("--prefer-ipv4", "--ipv4", action="store_true", help="优先使用 IPv4，保留域名证书校验")
    args = parser.parse_args()
    if args.basic_auth_file and not args.https_url:
        parser.error("--basic-auth-file requires --https-url")

    check_micropython_ast()
    check_python_and_shell()
    check_frontend_js_and_xss()
    run_pytest()
    if args.https_url:
        check_live_https(args.https_url, args.basic_auth_file, args.prefer_ipv4)


if __name__ == "__main__":
    main()
