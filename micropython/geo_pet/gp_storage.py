# gp_storage.py - 电子宠物养成 JSON 持久化 (/flash/gp_state.json) + 自适应 SD:/UFS: 语音明信片存储

import json
import os
import struct


class _LocalMediaBackend:
    def __init__(self, base_dir):
        self.base_dir = base_dir.rstrip("/")
        self.media_name = "LOCAL"
        self.prefix = ""
        try:
            os.makedirs(self.base_dir, exist_ok=True)
        except Exception:
            pass

    def _p(self, path):
        clean = str(path).replace("SD:", "").replace("UFS:", "").replace("/", "_")
        return "%s/%s" % (self.base_dir, clean) if self.base_dir else clean

    def free_bytes(self):
        return 8 * 1024 * 1024

    def file_size(self, path):
        try:
            return int(os.stat(self._p(path))[6])
        except Exception:
            return -1

    def open_read(self, path):
        return open(self._p(path), "rb")

    def open_write(self, path):
        return open(self._p(path), "wb")

    def open_append(self, path):
        return open(self._p(path), "ab")

    def read_bytes(self, path, max_bytes=None):
        try:
            with open(self._p(path), "rb") as f:
                return f.read() if max_bytes is None else f.read(max_bytes)
        except Exception:
            return None

    def write_bytes(self, path, data):
        raw = data.encode("utf-8") if isinstance(data, str) else data
        with open(self._p(path), "wb") as f:
            f.write(raw)
        if hasattr(os, "sync"):
            try:
                os.sync()
            except Exception:
                pass

    def remove(self, path):
        try:
            os.remove(self._p(path))
        except Exception:
            pass


class _QuectelMediaBackend:
    """EC200U 模组侧 quectel.File 封装：优先 SD:，自动回退 UFS:；追加写显式 seek(0, SEEK_END)。"""

    def __init__(self, file_cls):
        self._File = file_cls
        self.media_name = "UFS"
        self.prefix = "UFS:"
        try:
            st = self._File.statvfs("SD")
            if isinstance(st, (tuple, list)) and len(st) >= 2 and int(st[0]) > 0:
                self.media_name = "SD"
                self.prefix = "SD:"
        except Exception:
            pass

    def free_bytes(self):
        try:
            drv = "SD" if self.media_name == "SD" else "UFS"
            st = self._File.statvfs(drv)
            if isinstance(st, (tuple, list)) and len(st) >= 2:
                return int(st[1])
        except Exception:
            pass
        return -1

    def file_size(self, path):
        f = None
        try:
            f = self._File.open(path, "r")
            f.seek(0, self._File.SEEK_END)
            return int(f.tell())
        except Exception:
            return -1
        finally:
            if f is not None:
                try:
                    f.close()
                except Exception:
                    pass

    def open_read(self, path):
        return self._File.open(path, "r")

    def open_write(self, path):
        self.remove(path)
        return self._File.open(path, "w")

    def open_append(self, path):
        f = self._File.open(path, "a")
        f.seek(0, self._File.SEEK_END)
        return f

    def read_bytes(self, path, max_bytes=None):
        f = None
        try:
            f = self._File.open(path, "r")
            f.seek(0, self._File.SEEK_END)
            sz = int(f.tell())
            if sz <= 0:
                return b""
            if max_bytes is not None and sz > max_bytes:
                sz = int(max_bytes)
            f.seek(0, self._File.SEEK_SET)
            buf = bytearray()
            rem = sz
            while rem > 0:
                c = f.read(min(1024, rem))
                if not c:
                    break
                buf.extend(c)
                rem -= len(c)
            return bytes(buf)
        except Exception:
            return None
        finally:
            if f is not None:
                try:
                    f.close()
                except Exception:
                    pass

    def write_bytes(self, path, data):
        raw = data.encode("utf-8") if isinstance(data, str) else data
        self.remove(path)
        f = self._File.open(path, "w")
        try:
            off = 0
            n = len(raw)
            while off < n:
                f.write(raw[off : off + 2048])
                off += 2048
        finally:
            f.close()

    def remove(self, path):
        try:
            self._File.remove(path)
        except Exception:
            pass


def inspect_wav_header(hdr_bytes, total_size=0):
    if not hdr_bytes or len(hdr_bytes) < 44:
        return {"valid": False, "sample_rate": 8000, "channels": 1, "bits": 16, "duration_s": 0.0}
    if hdr_bytes[:4] != b"RIFF" or hdr_bytes[8:12] != b"WAVE":
        return {"valid": False, "sample_rate": 8000, "channels": 1, "bits": 16, "duration_s": 0.0}
    try:
        audio_fmt, channels, sample_rate, byte_rate, block_align, bits = struct.unpack("<HHIIHH", hdr_bytes[20:36])
        data_bytes = max(0, int(total_size) - 44) if total_size > 44 else 0
        if byte_rate <= 0:
            byte_rate = max(1, sample_rate * channels * (bits // 8))
        dur = round(float(data_bytes) / float(byte_rate), 2) if data_bytes > 0 else 0.0
        return {
            "valid": audio_fmt == 1 and sample_rate > 0,
            "sample_rate": sample_rate,
            "channels": channels,
            "bits": bits,
            "duration_s": dur,
        }
    except Exception:
        return {"valid": False, "sample_rate": 8000, "channels": 1, "bits": 16, "duration_s": 0.0}


def default_pet_save():
    return {
        "hunger": 82,
        "mood": 86,
        "energy": 88,
        "intimacy": 32,
        "xp": 65,
        "total_steps": 0,
        "daily_steps": 0,
        "current_city": "SH",
        "unlocked_cities": ["SH"],
        "snacks": {"生煎小鱼干": 2},
        "streetpass_count": 0,
        "streetpass_peers": [],
        "visits_sent": 0,
        "visits_received": 0,
        "last_speech": "你好主人，今天带我去哪里散步呀？",
    }


class GeoPetStorage:
    def __init__(self, file_cls=None, flash_dir="/flash", media_dir=None):
        self._flash = _LocalMediaBackend(flash_dir)
        if file_cls is not None:
            self._media = _QuectelMediaBackend(file_cls)
        elif media_dir is not None:
            self._media = _LocalMediaBackend(media_dir)
        else:
            try:
                from quectel import File
                self._media = _QuectelMediaBackend(File)
            except Exception:
                self._media = _LocalMediaBackend(flash_dir)

        self.media_name = self._media.media_name
        self.prefix = self._media.prefix
        self.rec_wav_path = self.prefix + "gp_rec.wav"
        self.play_wav_path = self.prefix + "gp_p0.wav"
        self._play_slot = 0

    def next_play_wav_path(self):
        old = self.play_wav_path
        self._play_slot = (self._play_slot + 1) % 4
        self.play_wav_path = self.prefix + ("gp_p%d.wav" % self._play_slot)
        self.remove_media(old)
        return self.play_wav_path

    def media_free_bytes(self):
        return self._media.free_bytes()

    def wav_size(self, path):
        return self._media.file_size(path)

    def open_media_read(self, path):
        return self._media.open_read(path)

    def remove_media(self, path):
        self._media.remove(path)

    def inspect_wav(self, path):
        sz = self._media.file_size(path)
        if sz <= 44:
            return {"valid": False, "size": max(0, sz), "duration_s": 0.0, "sample_rate": 8000}
        hdr = self._media.read_bytes(path, 64)
        info = inspect_wav_header(hdr, sz)
        info["size"] = sz
        return info

    def _read_json(self, name, default=None):
        raw = self._flash.read_bytes(name)
        if not raw:
            return default
        try:
            return json.loads(raw.decode("utf-8"))
        except Exception:
            return default

    def _write_json(self, name, obj):
        try:
            self._flash.write_bytes(name, json.dumps(obj))
            return True
        except Exception:
            return False

    def load_config(self):
        d = self._read_json("gp_config.json", {})
        return d if isinstance(d, dict) else {}

    def save_config(self, cfg):
        return self._write_json("gp_config.json", cfg)

    def load_pet_state(self):
        base = default_pet_save()
        d = self._read_json("gp_state.json", None)
        if isinstance(d, dict):
            base.update(d)
        if not isinstance(base.get("unlocked_cities"), list):
            base["unlocked_cities"] = ["SH"]
        if not isinstance(base.get("snacks"), dict):
            base["snacks"] = {"生煎小鱼干": 2}
        if not isinstance(base.get("streetpass_peers"), list):
            base["streetpass_peers"] = []
        return base

    def save_pet_state(self, state):
        compact = {
            "hunger": int(state.get("hunger", 80)),
            "mood": int(state.get("mood", 80)),
            "energy": int(state.get("energy", 80)),
            "intimacy": int(state.get("intimacy", 20)),
            "xp": int(state.get("xp", 0)),
            "total_steps": int(state.get("total_steps", 0)),
            "daily_steps": int(state.get("daily_steps", 0)),
            "current_city": str(state.get("current_city", "SH")),
            "unlocked_cities": list(state.get("unlocked_cities", ["SH"]))[:12],
            "snacks": dict(state.get("snacks", {})),
            "streetpass_count": int(state.get("streetpass_count", 0)),
            "streetpass_peers": list(state.get("streetpass_peers", []))[:12],
            "visits_sent": int(state.get("visits_sent", 0)),
            "visits_received": int(state.get("visits_received", 0)),
            "last_speech": str(state.get("last_speech", ""))[:96],
        }
        return self._write_json("gp_state.json", compact)

    def load_last_location(self):
        d = self._read_json("gp_loc.json", None)
        return d if isinstance(d, dict) else None

    def save_last_location(self, loc):
        return self._write_json("gp_loc.json", loc)
