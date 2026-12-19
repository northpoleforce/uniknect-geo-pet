"""MicroPython Raw REPL self-test. No MIC1, network client, BLE or game state."""

import gc
import struct
import time
import ubinascii

import gp_audio
import gp_mqtt_audio
import gp_storage

SIZE = 48044
HEADER = struct.pack(
    "<4sI4s4sIHHIIHH4sI", b"RIFF", SIZE - 8, b"WAVE", b"fmt ", 16,
    1, 1, 8000, 16000, 2, 16, b"data", SIZE - 44,
)


def require(condition, message):
    if not condition:
        raise RuntimeError(message)


def silence(offset):
    n = min(SIZE - offset, 2048)
    return bytes(n) if offset else HEADER + bytes(n - len(HEADER))


class LocalLoop:
    """Replace the network boundary and compare every byte read back from storage."""

    def __init__(self):
        self.received = self.sent = self.down = self.up = 0

    def request_audio(self, req):
        action = req["action"]
        if action == "download":
            pos = self.received
            require(req["offset"] == pos, "wrong download offset")
            data = silence(pos)
            self.received += len(data)
            self.down += 1
            return {"ok": True, "offset": pos, "size": SIZE, "data": ubinascii.b2a_base64(data).strip().decode()}
        if action == "upload_begin":
            require(req["size"] == SIZE, "wrong WAV size")
            return {"ok": True, "upload_id": "loop"}
        require(req["upload_id"] == "loop", "wrong upload")
        if action == "upload_chunk":
            require(req["offset"] == self.sent, "wrong upload offset")
            raw = ubinascii.a2b_base64(req["data"])
            require(raw == silence(self.sent), "WAV differs from silence")
            self.sent += len(raw)
            self.up += 1
            return {"ok": True, "offset": self.sent}
        require(action == "upload_finish" and self.sent == SIZE, "incomplete upload")
        return {"ok": True, "visit_id": "silent"}


def silent_check(st, audio):
    path = st.prefix + "gp_zero_%d.wav" % time.ticks_ms()
    require(st.wav_size(path) < 0 and st.media_free_bytes() >= SIZE + 8192, "no scratch space")
    require(audio.available and not audio.recording and not audio.playing_wav and not audio.playing_tts, "audio busy")
    hw = audio._audio
    require(hw.record_state() == hw.RECORD_IDLE, "MIC1 busy")
    loop = LocalLoop()
    client = gp_mqtt_audio.GeoPetMqttAudioClient(loop)
    try:
        gc.collect()
        start = time.ticks_ms()
        ok, info = client.download_visit_wav(st, "silent", path)
        require(ok and loop.received == SIZE and loop.down == 24, "download did not complete")
        ok, info = client.upload_voice_postcard(st, {}, path)
        require(ok and loop.sent == SIZE and loop.up == 24, "readback did not match zero PCM")
        print("SILENT_BYTES", SIZE, "DOWN", loop.down, "UP", loop.up, "MS", time.ticks_diff(time.ticks_ms(), start))
        gc.collect()
        start = time.ticks_ms()
        ok, info = audio.start_play_wav(path, est_duration_s=3)
        require(ok, "cannot play silent WAV")
        while not audio.poll_playback_finished():
            time.sleep_ms(40)
        require(audio.play_completed, "no PLAY_END callback")
        print("PLAY_END_MS", time.ticks_diff(time.ticks_ms(), start))
    finally:
        if audio.playing_wav:
            audio.stop_all_playback()
        st.remove_media(path)
        require(st.wav_size(path) < 0, "scratch file remains")
        require(hw.record_state() == hw.RECORD_IDLE, "MIC1 not idle")
        print("SCRATCH_REMOVED MIC_IDLE")


if __name__ == "__main__":
    silent_check(gp_storage.GeoPetStorage(), gp_audio.GeoPetAudio())
