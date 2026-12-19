"""Exercise the on-device audio codec with a private test bridge and a temporary SQLite store."""

import base64
import io
import json
import sys
import wave
from pathlib import Path
from types import SimpleNamespace

import pytest

ROOT = Path(__file__).resolve().parents[1]
sys.path[:0] = [str(ROOT / "server"), str(ROOT / "micropython/geo_pet")]
import geo_pet_engine
import geo_pet_server
import gp_mqtt_audio
import gp_storage
import mqtt_audio


@pytest.fixture
def store(tmp_path):
    db = geo_pet_engine.GeoPetStore(str(tmp_path / "test.db"))
    try:
        yield db
    finally:
        db.close()


def _silent():
    buf = io.BytesIO()
    with wave.open(buf, "wb") as wav:
        wav.setparams((1, 2, 8000, 0, "NONE", ""))
        wav.writeframes(bytes(48000))
    return buf.getvalue()


def test_audio_client_server_roundtrip_and_duplicates(store, tmp_path):
    bridge = geo_pet_server.GeoPetMQTTBridge(store, enable_mqtt=False, audio_devices=["a", "b"])
    responses = []
    bridge._audio_client = SimpleNamespace(
        publish=lambda topic, data: responses.append((topic, json.loads(data)))
    )
    counts = {}

    class Local:
        def request_audio(self, fields):
            act = fields["action"]
            counts[act] = counts.get(act, 0) + 1
            device = "b" if act == "download" else "a"
            topic = bridge.topic_prefix + "/" + device + "/audio"
            raw = json.dumps(fields).encode()
            bridge._on_primary_message(topic, raw)
            expected = responses.pop()
            # All stages of the protocol may be retried, even upload_finish.
            bridge._on_primary_message(topic, raw)
            assert responses.pop() == expected
            assert expected[0] == topic + "_reply" and expected[1]["id"] == fields["id"]
            return expected[1]

    client = gp_mqtt_audio.GeoPetMqttAudioClient(Local())
    st = gp_storage.GeoPetStorage(flash_dir=str(tmp_path / "f"), media_dir=str(tmp_path / "m"))
    payload = _silent()
    st._media.write_bytes("from.wav", payload)
    ok, resp = client.upload_voice_postcard(st, {"from_pet_id": "a", "to_pet_id": "b"}, "from.wav")
    assert ok and resp["uploaded_bytes"] == 48044
    assert len(store.list_visits()) == 1
    visit = store.get_visit(resp["visit_id"])
    assert (visit["from_pet_id"], visit["to_pet_id"], len(visit["waveform"])) == ("a", "b", 32)
    ok, download = client.download_visit_wav(st, resp["visit_id"], "to.wav")
    assert ok and download["duration_s"] == 3 and st._media.read_bytes("to.wav") == payload
    assert counts == {"upload_begin": 1, "upload_chunk": 24, "upload_finish": 1, "download": 24}


def test_unconfigured_bridge_does_not_subscribe_to_audio(store, monkeypatch):
    monkeypatch.delenv("GEO_PET_MQTT_AUDIO_DEVICES", raising=False)
    for config in (None, "a, b"):
        if config:
            monkeypatch.setenv("GEO_PET_MQTT_AUDIO_DEVICES", config)
        bridge = geo_pet_server.GeoPetMQTTBridge(store, extra_brokers=["127.0.0.1:1884"])
        seen = []
        for _, client in bridge._clients:
            client.start_background = seen.append
        bridge.start()
        audio = [t for t in seen[0] if t.endswith("/audio")]
        assert audio == (["uniknect/geo_pet/a/audio", "uniknect/geo_pet/b/audio"] if config else [])
        assert not any(t.endswith("/audio") for t in seen[1])


def test_offsets_timeout_and_missing_card(store, monkeypatch):
    now = [1]
    monkeypatch.setattr(mqtt_audio.time, "monotonic", lambda: now[0])
    transfer = mqtt_audio.MqttAudioTransfer(store, ["a", "b"])

    def req(tag, act, device="a", **fields):
        return transfer.handle(device, json.dumps(dict(id=tag, action=act, **fields)).encode())

    assert req("none", "download", "unconfigured", visit_id="v", offset=0) is None
    missing = req("missing", "download", visit_id="missing", offset=0)
    assert not missing["ok"] and missing["id"] == "missing" and "data" not in missing
    assert not req("oversize", "upload_begin", size=999999, meta={})["ok"]
    token = req("start", "upload_begin", size=100, meta={"to_pet_id": "b"})["upload_id"]
    encoded = base64.b64encode(bytes(99)).decode()
    assert not req("bad", "upload_chunk", upload_id=token, offset=1, data=encoded)["ok"]
    assert req("piece", "upload_chunk", upload_id=token, offset=0, data=encoded)["offset"] == 99
    assert not req("piece", "upload_chunk", upload_id=token, offset=99, data="AA==")["ok"]
    assert not req("early", "upload_finish", upload_id=token)["ok"]
    now[0] += transfer.TTL + 1
    assert not req("late", "upload_chunk", upload_id=token, offset=99, data="AA==")["ok"]
    assert not transfer._uploads and not store.list_visits()


def test_counts_only_confirmed_hardware_playback(store):
    bridge = geo_pet_server.GeoPetMQTTBridge(store, enable_mqtt=False)
    vid = store.create_visit({"from_pet_id": "a", "to_pet_id": "b"}, _silent())["visit_id"]
    for device, done, expected in [("b", False, 0), ("b", None, 0), ("other", True, 0), ("b", True, 1)]:
        msg = {"type": "visit_play_done", "detail": {"visit_id": vid, "completed": done}}
        bridge._on_mqtt_message("uniknect/geo_pet/" + device + "/event", json.dumps(msg).encode())
        assert store.get_visit(vid)["play_count"] == expected


@pytest.mark.parametrize("damage", ["truncated", "wrong_riff_size", "partial_frame", "invalid_wave"])
def test_corrupt_wav_never_committed(store, damage):
    data = bytearray(_silent())
    if damage == "truncated":
        del data[-20:]
    if damage == "wrong_riff_size":
        data[4:8] = (len(data) + 1024).to_bytes(4, "little")
    if damage == "partial_frame":
        data[40:44] = (len(data) - 45).to_bytes(4, "little")
    if damage == "invalid_wave":
        data[8:12] = b"xxxx"
    with pytest.raises(ValueError):
        store.create_visit({}, bytes(data))
    assert not list(Path(store.audio_dir).iterdir()) and not store.list_visits()


def test_metadata_does_not_make_audio_unplayable_on_board(store):
    source = _silent()
    # A standard LIST chunk can push the PCM data header beyond the MCU's 256-byte read.
    data = source[:36] + b"LIST" + (512).to_bytes(4, "little") + bytes(512) + source[36:]
    data = data[:4] + (len(data) - 8).to_bytes(4, "little") + data[8:]
    output, seconds, bars = geo_pet_engine.normalize_wav_to_8k_mono(data)
    assert output == source and seconds == 3 and len(bars) == 32
    assert gp_storage.inspect_wav_header(output[:256], len(output))["valid"]


def test_incomplete_metadata_does_not_leave_orphaned_audio(store):
    with pytest.raises((ValueError, TypeError)):
        store.create_visit({"temp_c": "invalid"}, _silent())
    assert not list(Path(store.audio_dir).iterdir()) and not store.list_visits()


def test_repeated_message_id_never_replaces_saved_pcm(store):
    import sqlite3
    meta = {"visit_id": "sample"}
    store.create_visit(meta, _silent())
    store.increment_visit_play("sample")
    other = _silent()[:-2] + b"\x01\x00"
    with pytest.raises(sqlite3.IntegrityError):
        store.create_visit(meta, other)
    assert store.get_visit("sample")["play_count"] == 1
    assert Path(store.get_visit_audio_path("sample")).read_bytes() == _silent()
