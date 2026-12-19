"""No account, hardware or outbound network is used by these tests."""
import base64
import io
import json
import sys
from pathlib import Path
from types import SimpleNamespace
import pytest

ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(ROOT / "tools"))
import verify_geo_pet as verify


def test_authenticated_smoke_checks_status_and_content(tmp_path, monkeypatch, capsys):
    calls = []
    codes = [200, 200, 401, 302]
    cred = tmp_path / "dummy"
    cred.write_bytes(b"test:unused-demo\n")

    class HTTPS:
        def __init__(self, host, port, timeout):
            assert host == "example.test" and port == 443
            self.closed = False

        def request(self, method, path, headers):
            assert method == "GET" and self._create_connection is verify._ipv4_first
            assert headers["Authorization"] == "Basic " + base64.b64encode(cred.read_bytes().strip()).decode()
            calls.append((self, path))

        def getresponse(self):
            sample = {"status": "ok"} if len(calls) == 1 else {"city_atlas": [{}]*10, "pets": [{}]}
            return SimpleNamespace(status=codes.pop(0), read=lambda: json.dumps(sample).encode())

        def close(self):
            self.closed = True

    monkeypatch.setattr(verify.http.client, "HTTPSConnection", HTTPS)
    verify.check_live_https("https://example.test/pet/", cred, True)
    assert [url for _, url in calls] == ["/pet/api/health", "/pet/api/state"]
    assert "unused-demo" not in capsys.readouterr().out
    with pytest.raises(PermissionError):
        verify.check_live_https("https://example.test/pet/", cred, True)
    with pytest.raises(ValueError, match="302"):
        verify.check_live_https("https://example.test/pet/", cred, True)
    with pytest.raises(ValueError):
        verify.check_live_https("http://example.test/pet/", cred, True)
    assert len(calls) == 4 and all(conn.closed for conn, _ in calls)


def test_ipv4_is_preferred_without_changing_the_hostname(monkeypatch):
    s = verify.socket
    endpoints = [(s.AF_INET6, s.SOCK_STREAM, 6, "", ("::1",443)),
                 (s.AF_INET, s.SOCK_STREAM, 6, "", ("127.0.0.1",443))]
    calls = []
    monkeypatch.setattr(s, "getaddrinfo", lambda *args, **kwargs: list(endpoints))
    monkeypatch.setattr(s, "socket", lambda *args: SimpleNamespace(settimeout=lambda n: None, connect=calls.append))
    verify._ipv4_first(("example.test",443), 5)
    assert calls == [("127.0.0.1",443)]


def test_missing_node_never_reports_js_pass(monkeypatch, capsys):
    monkeypatch.setattr(verify.shutil, "which", lambda binary: None)
    verify.check_frontend_js_and_xss()
    log = capsys.readouterr().out
    assert "[SKIP]" in log and "JS syntax passed" not in log


def test_wrong_manifest_and_reserved_pins(tmp_path, monkeypatch):
    import deploy_geo_pet
    monkeypatch.setattr(verify, "MP_DIR", str(tmp_path))
    with pytest.raises(ValueError, match="manifest"):
        verify.check_micropython_ast()
    for name in deploy_geo_pet.FLASH_FILES:
        (tmp_path / name).write_text("pass")
    (tmp_path / "main.py").write_text("from machine import Pin\nname='PD8'\nPin(name)")
    with pytest.raises(AssertionError, match="reserved"):
        verify.check_micropython_ast()
