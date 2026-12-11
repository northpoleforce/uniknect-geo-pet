# verify_geo_pet.py - 现世拓麻歌子全栈静态校验、MicroPython AST 检查、安全扫描、单元测试与公网 HTTPS 验活

import argparse
import ast
import glob
import json
import os
import py_compile
import re
import subprocess
import sys
import urllib.request

ROOT_DIR = os.path.abspath(os.path.join(os.path.dirname(__file__), ".."))
MP_DIR = os.path.join(ROOT_DIR, "micropython", "geo_pet")
SERVER_FILES = [
    os.path.join(ROOT_DIR, "server", "mqtt_lite.py"),
    os.path.join(ROOT_DIR, "server", "geo_pet_engine.py"),
    os.path.join(ROOT_DIR, "server", "geo_pet_server.py"),
    os.path.join(ROOT_DIR, "server", "simulate_geo_pet.py"),
]
TOOL_FILES = [
    os.path.join(ROOT_DIR, "tools", "deploy_geo_pet.py"),
    os.path.join(ROOT_DIR, "tools", "verify_geo_pet.py"),
]
SCRIPT_FILES = [
    os.path.join(ROOT_DIR, "scripts", "geo_pet.sh"),
    os.path.join(ROOT_DIR, "scripts", "deploy_geo_pet_cloud.sh"),
]
WEB_HTML = os.path.join(ROOT_DIR, "web", "geo_pet.html")


def check_micropython_ast():
    files = sorted(glob.glob(os.path.join(MP_DIR, "*.py")))
    assert len(files) >= 12, f"Expected >=12 firmware files, got {len(files)}"
    for fp in files:
        py_compile.compile(fp, doraise=True)
        src = open(fp, encoding="utf-8").read()
        tree = ast.parse(src, filename=fp)
        for node in ast.walk(tree):
            if isinstance(node, ast.JoinedStr):
                raise AssertionError(f"MicroPython f-string forbidden in {fp}:{node.lineno}")
        if re.search(r'Pin\(\s*[\'"]D8[\'"]', src):
            raise AssertionError(f"Pin('D8') is reserved for REPL UART in {fp}")
    print(f"[OK] MicroPython AST + py_compile passed ({len(files)} firmware modules, 0 f-strings)")


def check_python_and_shell():
    for fp in SERVER_FILES + TOOL_FILES:
        if os.path.isfile(fp):
            py_compile.compile(fp, doraise=True)
    for sp in SCRIPT_FILES:
        if os.path.isfile(sp):
            subprocess.run(["bash", "-n", sp], check=True)
    print("[OK] Python server/tools + Bash scripts syntax passed")


def check_frontend_js_and_xss():
    html = open(WEB_HTML, encoding="utf-8").read()
    # 禁止动态内联 onclick 拼接以防 XSS
    if re.search(r'\bonclick\s*=', html, flags=re.I):
        raise AssertionError("Inline onclick attribute detected in geo_pet.html")
    scripts = re.findall(r"<script(?![^>]*\bsrc=)[^>]*>(.*?)</script>", html, flags=re.S | re.I)
    js = "\n".join(s for s in scripts if s.strip())
    if subprocess.run(["which", "node"], capture_output=True).returncode == 0:
        p = subprocess.run(["node", "--check"], input=js, text=True, capture_output=True)
        if p.returncode != 0:
            raise AssertionError(f"Frontend JS syntax error:\n{p.stderr}")
    print("[OK] Frontend HTML/JS syntax & zero-inline-onclick XSS audit passed")


def run_pytest():
    test_files = [
        p
        for p in (
            os.path.join(ROOT_DIR, "tests", "test_geo_pet.py"),
            os.path.join(ROOT_DIR, "tests", "test_http_security.py"),
            os.path.join(ROOT_DIR, "tests", "test_cloud_deploy_safety.py"),
        )
        if os.path.isfile(p)
    ]
    subprocess.run([sys.executable, "-m", "pytest", "-q", *test_files], check=True)
    print("[OK] Pytest suite passed")


def _urlopen_retry(url, timeout=18, retries=3):
    last_err = None
    for _ in range(retries):
        try:
            with urllib.request.urlopen(url, timeout=timeout) as resp:
                return resp.status, resp.read()
        except Exception as e:
            last_err = e
    raise last_err


def check_live_https(base_url):
    base = base_url.rstrip("/") + "/"
    status, body = _urlopen_retry(base + "api/health")
    assert status == 200
    health = json.loads(body.decode("utf-8"))
    assert health.get("status") == "ok"
    status2, body2 = _urlopen_retry(base + "api/state")
    assert status2 == 200
    st = json.loads(body2.decode("utf-8"))
    assert len(st.get("city_atlas", [])) == 10
    assert len(st.get("pets", [])) >= 1
    print(f"[OK] Live HTTPS smoke test passed -> {base} (pets={len(st['pets'])}, visits={len(st.get('visits', []))})")


def main():
    parser = argparse.ArgumentParser(description="现世拓麻歌子全栈自动化验证器")
    parser.add_argument("--https-url", default="", help="可选：校验已部署公网 HTTPS 看板地址")
    args = parser.parse_args()

    check_micropython_ast()
    check_python_and_shell()
    check_frontend_js_and_xss()
    run_pytest()
    if args.https_url:
        check_live_https(args.https_url)


if __name__ == "__main__":
    main()
