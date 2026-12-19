"""Local dashboard and simulated GATT, without real peripherals or accounts."""
import http.client
import json
from pathlib import Path
import shutil
import sqlite3
import subprocess
import sys
import threading
import pytest

ROOT = Path(__file__).resolve().parents[1]
sys.path[:0] = [str(ROOT / "server"), str(ROOT / "micropython/geo_pet")]
import geo_pet_engine
import geo_pet_server
import gp_geo


@pytest.fixture
def dashboard(tmp_path):
    server = geo_pet_server.create_server(port=0, db_path=str(tmp_path / "local.db"), enable_mqtt=False)
    thread = threading.Thread(target=server.serve_forever, kwargs={"poll_interval": 0.05}, daemon=True)
    thread.start()

    def request(path, data=None):
        conn = http.client.HTTPConnection("127.0.0.1", server.server_port, timeout=4)
        try:
            body = json.dumps(data).encode() if data is not None else None
            conn.request("POST" if data is not None else "GET", path, body, {"Content-Type": "application/json"})
            r = conn.getresponse()
            return r.status, json.loads(r.read())
        finally:
            conn.close()

    try:
        yield server.ctx, request
    finally:
        server.shutdown()
        server.server_close()
        server.ctx.bridge.stop()
        server.ctx.store.close()
        thread.join(2)


def test_schema_upgrade_and_heartbeat(tmp_path):
    path = tmp_path / "db"
    first = geo_pet_engine.GeoPetStore(str(path))
    first.upsert_pet_state("old", {"xp": 889, "total_steps": 45})
    first.close()
    with sqlite3.connect(path) as conn:
        columns = [r[1] for r in conn.execute("PRAGMA table_info(pets)") if r[1] != "hardware_json"]
        conn.execute("CREATE TABLE previous AS SELECT " + ", ".join(columns) + " FROM pets")
        conn.execute("DROP TABLE pets")
        conn.execute("ALTER TABLE previous RENAME TO pets")
        conn.execute("CREATE UNIQUE INDEX pets_id ON pets(device_id)")
    db = geo_pet_engine.GeoPetStore(str(path))
    try:
        old = db.get_pet("old")
        assert old["total_steps"] == 45 and old["has_joystick"] is None
        assert not old["ble_ready"] and not old["ble_adv_hex"] and not old["mqtt_online"]
        flags = dict(has_joystick=True, ble_scanner_available=False, has_lbs=False, gnss_started=True,
                     mqtt_tls=True, env_simulated=False, location_age_s=71)
        state = dict(**flags, temp_c=21.1, total_steps=46, ui_tab=3, loc_source="gnss_cached",
                     net_online=True, mqtt_online=True, acc_g=[0.0, 0.0, -0.98])
        bridge = geo_pet_server.GeoPetMQTTBridge(db, enable_mqtt=False)
        bridge._on_mqtt_message("uniknect/geo_pet/old/state", json.dumps(state).encode())
        bridge._on_mqtt_message("uniknect/geo_pet/old/heartbeat", b'{"ts":1}')
        got = db.get_pet("old")
        assert all(got[k] == v for k, v in flags.items())
        assert got["ui_tab_name"] == "DEX" and got["temp_c"] == 21.1 and got["total_steps"] == 46
        assert got["acc_g"] == 0.98 and len(db.list_telemetry("old")) == 2
    finally:
        db.close()


def test_maps_and_demo_roundtrip(dashboard):
    ctx, request = dashboard
    status, page = request("/api/state")
    assert status == 200 and len(page["city_atlas"]) == 10
    endpoint = "/api/devices/demo_pet_02/cmd"
    for c in page["city_atlas"]:
        glat, glon = gp_geo.wgs84_to_gcj02(c["lat"], c["lon"])
        assert [glat, glon] == [c["gcj_lat"], c["gcj_lon"]]
        assert abs(glon - c["lon"]) > 0.0001
        status, resp = request(endpoint, dict(action="travel_to", lat=glat, lon=glon, coord_system="gcj02"))
        p = resp["pet"]
        assert status == 200 and p["current_city"] == c["code"]
        assert abs(p["lat"] - c["lat"]) < 0.000003 and abs(p["lon"] - c["lon"]) < 0.000003
        assert p["loc_source"] == "virtual_travel" and p["satellites"] == 0
    assert len(p["unlocked_cities"]) == 10
    assert request(endpoint, {"action": "clear_travel"})[1]["pet"]["loc_source"] == "home_fallback"
    for args in (dict(lat="nan", lon=100), dict(city_code="??"), dict(lat=1, lon=2, coord_system="bad")):
        assert request(endpoint, dict(action="travel_to", **args))[0] == 400
    assert request(endpoint, dict(action="update_config", config=dict(dark_sleep_v=1.7, bright_wake_v=2)))[0] == 200
    for v, expect in [(1.7, True), (1.6, True), (1.55, False)]:
        p = request(endpoint, dict(action="simulate_env", light_v=v))[1]["pet"]
        assert p["is_dark"] is expect


def test_single_streetpass_per_confirmed_encounter(dashboard):
    ctx, request = dashboard
    count = len(ctx.store.list_streetpass_logs(device_id="demo_pet_02"))
    status, data = request("/api/streetpass/report", dict(device_id="demo_pet_02", peer_id="peer", peer_city="CD"))
    assert status == 201 and data["streetpass"]["peer_city"] == "CD"
    assert len(ctx.store.list_streetpass_logs(device_id="demo_pet_02")) == count + 1
    assert request("/api/devices/board/cmd", {"action": "ping"})[0] == 503
    assert request("/api/streetpass/report", {"device_id": "board"})[0] == 503
    assert not ctx.store.list_streetpass_logs(device_id="board")
    commands = []
    ctx.bridge.publish_command = lambda device, cmd: commands.append((device, cmd)) or ["local"]
    assert request("/api/streetpass/report", dict(device_id="board", peer_id="p1"))[0] == 202
    assert len(commands) == 1 and not ctx.store.list_streetpass_logs(device_id="board")
    event = {"type": "ble_streetpass", "detail": commands[0][1]}
    ctx.bridge._on_mqtt_message("uniknect/geo_pet/board/event", json.dumps(event).encode())
    rows = request("/api/state?device_id=board")[1]["streetpass_logs"]
    assert len(rows) == 1 and rows[0]["peer_id"] == "p1"


@pytest.mark.skipif(not shutil.which("node"), reason="node is needed for isolated dashboard logic")
def test_browser_logic_no_real_peripherals():
    subprocess.run(["node", str(ROOT / "tests/dashboard_logic.cjs")], cwd=ROOT, check=True)


def test_simulation_never_claims_satellite_fix(dashboard):
    ctx, request = dashboard
    def check():
        pet = ctx.store.get_pet("demo_pet_02")
        assert pet["is_demo"] and pet["loc_source"] == "home_fallback"
        assert pet["satellites"] == 0 and pet["env_simulated"]
    check()
    assert request("/api/demo/scenario", {"scenario":"reset"})[0] == 200
    check()
    # Old demonstration rows must be presented as simulated data too.
    with ctx.store._conn:
        ctx.store._conn.execute("UPDATE pets SET loc_source='gnss_live', satellites=11 WHERE is_demo=1")
    check()


def test_no_success_for_offline_scenario_or_wrong_target(dashboard):
    ctx, request = dashboard
    uri = "/api/demo/scenario"
    before = ctx.store.list_visits()
    ctx.store.upsert_pet_state("board", {"net_online": True, "mqtt_online": True})
    for scenario in ("heat_wave", "lights_out", "ble_streetpass", "feed_care", "city_walk", "cross_city_visit", "reset"):
        code, result = request(uri, {"scenario": scenario, "device_id": "board"})
        assert code == 503 and not result["ok"]
    assert request(uri, {"scenario": "city_walk", "device_id": "missing"})[0] == 404
    assert request(uri, {"scenario": "unknown"})[0] == 400
    assert ctx.store.list_visits() == before
