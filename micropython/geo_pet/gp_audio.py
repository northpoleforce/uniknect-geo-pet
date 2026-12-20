# gp_audio.py - EC200U 中文傲娇 TTS 吐槽、MIC1 语音明信片录音与 8kHz 原声回放严格互斥引擎

import gp_clock


def split_tts_chunks(text, max_chars=34):
    """按标点切分长文本至 <=34 字短句，单句短于上限则整句一次播报减少 DSP 切换。"""
    s = str(text or "").replace("·", " ").strip()
    if not s:
        return []
    if len(s) <= max_chars:
        return [s]
    seps = ("。", "！", "？", "；", "，", ",", ".", "!", "?", "\n")
    chunks = []
    cur = ""
    for ch in s:
        cur += ch
        if len(cur) >= max_chars or (ch in seps and len(cur) >= 18):
            chunks.append(cur.strip())
            cur = ""
    if cur.strip():
        chunks.append(cur.strip())
    return chunks


class GeoPetAudio:
    """严格互斥管理 quectel.Audio：TTS 吐槽 / MIC1 语音明信片录音 / 好友串门原声回放。"""

    def __init__(self, audio_cls=None, speaker_volume=4, tts_speed=52, tts_volume=70):
        self._audio_cls = audio_cls
        self._audio = None
        self.available = False
        self.recording = False
        self.playing_wav = False
        self.playing_tts = False
        self.record_start_ms = 0
        self.stop_pending_ms = None
        self.play_start_ms = 0
        self.play_est_ms = 0
        self._tts_done = True
        self._play_done = True
        self.play_completed = False
        self.tts_completed = False
        self._speaker_volume = int(speaker_volume)
        self._tts_speed = int(tts_speed)
        self._tts_volume = int(tts_volume)
        self.last_tts_text = ""
        self._init_audio()

    def _on_event(self, evt):
        try:
            a = self._audio_cls
            if evt in (getattr(a, "PLAY_END", 0), getattr(a, "PLAY_STOP", 1)):
                if self.playing_wav:
                    self.play_completed = evt == getattr(a, "PLAY_END", 0)
                self.playing_wav = False
                self._play_done = True
            elif evt in (getattr(a, "TTS_END", 2), getattr(a, "TTS_STOP", 3)):
                if self.playing_tts:
                    self.tts_completed = evt == getattr(a, "TTS_END", 2)
                self.playing_tts = False
                self._tts_done = True
        except Exception:
            self.playing_wav = False
            self.playing_tts = False
            self._play_done = True
            self._tts_done = True

    def _init_audio(self):
        if self._audio_cls is None:
            try:
                from quectel import Audio
                self._audio_cls = Audio
            except Exception:
                self.available = False
                return
        try:
            self._audio = self._audio_cls()
            ok = self._audio.init(self._on_event)
            self.available = bool(ok)
            if self.available:
                self.apply_volume(self._speaker_volume, self._tts_speed, self._tts_volume)
        except Exception as e:
            print("[AUDIO] init skip:", e)
            self.available = False

    def apply_volume(self, speaker_volume=None, tts_speed=None, tts_volume=None):
        if speaker_volume is not None:
            self._speaker_volume = max(1, min(5, int(speaker_volume)))
        if tts_speed is not None:
            self._tts_speed = max(20, min(90, int(tts_speed)))
        if tts_volume is not None:
            self._tts_volume = max(10, min(100, int(tts_volume)))
        if not self.available or self._audio is None:
            return
        try:
            self._audio.set_speaker_volume(self._speaker_volume)
            self._audio.tts_set_speed(self._tts_speed)
            self._audio.tts_set_volume(self._tts_volume)
        except Exception:
            pass

    def stop_all_playback(self):
        if self.available and self._audio is not None:
            try:
                if self.playing_wav:
                    self._audio.play_stop()
            except Exception:
                pass
            try:
                if self.playing_tts:
                    self._audio.tts_stop()
            except Exception:
                pass
        self.playing_wav = False
        self.playing_tts = False
        self._play_done = True
        self._tts_done = True

    def start_record(self, wav_path):
        if self.recording or self.playing_tts or self.playing_wav:
            return False, "audio_busy"
        if not self.available or self._audio is None:
            return False, "audio_unavailable"
        try:
            if self._audio.record_start(wav_path) is False:
                return False, "record_rejected"
            self.stop_pending_ms = None
            self.recording = True
            self.record_start_ms = gp_clock.ticks_ms()
            return True, "recording"
        except Exception as e:
            self.recording = False
            return False, str(e)

    def stop_record(self):
        if not self.recording:
            return None
        elapsed_s = round(max(0.0, gp_clock.ticks_diff(gp_clock.ticks_ms(), self.record_start_ms) / 1000.0), 2)
        # Once a stop is uncertain, all retries are for shutting down MIC1
        # only. Never upload the result, even if a later stop succeeds.
        clean = self.stop_pending_ms is None
        try:
            stopped = self._audio.record_stop() is not False
        except Exception:
            stopped = False
        if stopped:
            gp_clock.sleep_ms(220)
        idle = stopped
        if hasattr(self._audio, "record_state") and hasattr(self._audio, "RECORD_IDLE"):
            try:
                idle = self._audio.record_state() == self._audio.RECORD_IDLE
            except Exception:
                idle = False
        self.recording = not idle
        self.stop_pending_ms = None if idle else gp_clock.ticks_ms()
        return elapsed_s if clean and stopped and idle else None

    def record_elapsed_s(self):
        if not self.recording:
            return 0.0
        return round(max(0.0, gp_clock.ticks_diff(gp_clock.ticks_ms(), self.record_start_ms) / 1000.0), 1)

    def speak_tts_blocking(self, text, per_chunk_timeout_ms=10000):
        """等待硬件 TTS_END 回调并保留 260ms DSP 冷却间隔，避免后续 play_local 报 -3 (BUSY)。"""
        self.last_tts_text = str(text or "")
        if not self.available or self._audio is None or self.recording or self.playing_wav or self.playing_tts:
            return False
        chunks = split_tts_chunks(text, max_chars=34)
        for seg in chunks:
            self.tts_completed = False
            self._tts_done = False
            self.playing_tts = True
            try:
                if self._audio.tts_play(seg) is False:
                    raise OSError("tts_rejected")
            except Exception as e:
                print("[AUDIO] tts_play warn:", e)
                self.playing_tts = False
                self._tts_done = True
                return False
            t0 = gp_clock.ticks_ms()
            est_ms = min(per_chunk_timeout_ms, max(3500, len(seg) * 360 + 1800))
            while not self._tts_done:
                if gp_clock.ticks_diff(gp_clock.ticks_ms(), t0) >= est_ms:
                    try:
                        self._audio.tts_stop()
                    except Exception:
                        pass
                    break
                gp_clock.sleep_ms(60)
            self.playing_tts = False
            self._tts_done = True
            gp_clock.sleep_ms(260)
            if not self.tts_completed:
                return False
        return bool(chunks)

    def start_play_wav(self, wav_path, est_duration_s=6.0):
        if not self.available or self._audio is None or self.recording or self.playing_tts or self.playing_wav:
            return (False, "audio_busy_or_unavailable")
        self.play_completed = False
        last_err = ""
        for _ in range(8):
            try:
                self._play_done = False
                self.playing_wav = True
                self.play_start_ms = gp_clock.ticks_ms()
                self.play_est_ms = int(max(2500, (float(est_duration_s or 5.0) + 2.0) * 1000))
                if self._audio.play_local(wav_path, False) is False:
                    raise OSError("play_rejected")
                return (True, "playing")
            except Exception as e:
                last_err = str(e)
                self.playing_wav = False
                self._play_done = True
                gp_clock.sleep_ms(400)
        return (False, last_err)

    def poll_playback_finished(self):
        if not self.playing_wav:
            return True
        if self._play_done:
            self.playing_wav = False
            return True
        if gp_clock.ticks_diff(gp_clock.ticks_ms(), self.play_start_ms) >= self.play_est_ms:
            self.stop_all_playback()
            return True
        return False
