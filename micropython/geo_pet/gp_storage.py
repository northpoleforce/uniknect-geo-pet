# gp_storage.py - 只读启动配置，养成、阈值、定位和语音存入 SD:/UFS:。

import json
import os
import struct


class MediaUnavailable(OSError):
    """The modem has not confirmed that we can load this board's save."""


def _partial_digest(data):
    # Keep only a fingerprint of a confirmed first-write fragment in RAM.
    try:
        import uhashlib as h
    except ImportError:
        import hashlib as h
    return h.sha256(data).digest()


def _flush_flash():
    if hasattr(os, "sync"):
        try:
            os.sync()
        except Exception:
            pass
    try:
        import pyb

        if hasattr(pyb, "sync"):
            pyb.sync()
    except Exception:
        pass


class _LocalMediaBackend:
    def __init__(self, base_dir):
        self.base_dir = base_dir.rstrip("/")
        self.media_name = "LOCAL"
        self.prefix = ""
        if self.base_dir == "/flash":
            return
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
        dst = self._p(path)
        tmp = dst + ".tmp"
        with open(tmp, "wb") as f:
            f.write(raw)
            if hasattr(f, "flush"):
                f.flush()
        _flush_flash()
        try:
            os.rename(tmp, dst)
        except OSError:
            try:
                os.remove(dst)
            except Exception:
                pass
            os.rename(tmp, dst)
        _flush_flash()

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
                total, free = int(st[0]), int(st[1])
                if total > 0 and 0 <= free <= total:
                    return free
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
        # The caller cannot close the modem handle until we return it.
        try:
            f.seek(0, self._File.SEEK_END)
        except BaseException:
            try:
                f.close()
            except OSError:
                pass
            raise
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
            if rem:
                raise OSError("short_media_read")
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
                chunk = raw[off : off + 2048]
                if f.write(chunk) != len(chunk):
                    raise OSError("short_media_write")
                off += len(chunk)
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
        riff_size = struct.unpack("<I", hdr_bytes[4:8])[0] + 8
        if hdr_bytes[12:16] != b"fmt " or riff_size < 44 or (total_size and riff_size != total_size):
            return {"valid": False}
        fmt_size = struct.unpack("<I", hdr_bytes[16:20])[0]
        if fmt_size < 16:
            return {"valid": False}
        # Skip padded RIFF metadata (e.g. LIST or JUNK). Never assume that
        # bytes following the fmt chunk are playable PCM.
        pos = 20 + fmt_size + (fmt_size % 2)
        while pos + 8 <= min(riff_size, len(hdr_bytes)):
            chunk_size = struct.unpack("<I", hdr_bytes[pos + 4 : pos + 8])[0]
            if hdr_bytes[pos : pos + 4] == b"data":
                if not chunk_size or chunk_size > riff_size - pos - 8 or chunk_size % 2:
                    return {"valid": False}
                break
            pos += 8 + chunk_size + (chunk_size % 2)
        else:
            return {"valid": False}
        dur = round(float(chunk_size) / float(byte_rate), 2)
        return {
            "valid": (audio_fmt, channels, sample_rate, byte_rate, block_align, bits) == (1, 1, 8000, 16000, 2, 16),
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
            except ImportError:
                if flash_dir == "/flash":
                    raise RuntimeError("no external media backend")
                self._media = _LocalMediaBackend(flash_dir)
        self.media_name = self._media.media_name
        self.prefix = self._media.prefix
        if self.prefix and self.media_free_bytes() < 0:
            raise MediaUnavailable("media not ready")
        self._save_source = {}
        self.rec_wav_path = self.prefix + "gp_rec.wav"
        self.play_wav_path = self.prefix + "gp_p0.wav"
        self._play_slot = 0
        self._media_fallback = False
        self._last_state_json = ""
        self._last_loc_saved = None

    def cleanup_play_slots(self, keep_path=None):
        for idx in range(4):
            p = self.prefix + "gp_p%d.wav" % idx
            if p != keep_path:
                self.remove_media(p)

    def next_play_wav_path(self):
        self._play_slot = (self._play_slot + 1) % 4
        target = self.prefix + "gp_p%d.wav" % self._play_slot
        # open_write replaces the target only after validating the first
        # response. Keep the old slot intact if the request itself fails.
        self.play_wav_path = target
        return self.play_wav_path

    def prepare_download(self, path, size):
        if size <= 44 or size > 256 * 1024:
            raise OSError("audio_size_out_of_range")
        available = self.media_free_bytes()
        if available < 0:
            raise MediaUnavailable("media_unavailable")
        if available < size + 8192:
            if path == self.play_wav_path:
                self.cleanup_play_slots(keep_path=path)
                available = self.media_free_bytes()
            if available < size + 8192:
                raise OSError("media_full")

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
        hdr = self._media.read_bytes(path, 256)
        info = inspect_wav_header(hdr, sz)
        info["size"] = sz
        return info

    def _read_json(self, name, default=None):
        for cand in (name, name + ".tmp"):
            raw = self._flash.read_bytes(cand)
            if not raw:
                continue
            try:
                return json.loads(raw.decode("utf-8"))
            except Exception:
                continue
        return default

    def _write_json(self, name, obj):
        try:
            self._flash.write_bytes(name, json.dumps(obj))
            return True
        except Exception:
            return False

    def _valid_media_json(self, name, value):
        if not isinstance(value, dict):
            return False
        try:
            if name == "gp_state.json":
                for key in ("xp", "mood", "hunger", "energy", "total_steps", "daily_steps",
                            "visits_sent", "visits_received", "intimacy", "streetpass_count", "step_day"):
                    if key in value and (type(value[key]) is not int or value[key] < 0):
                        return False
                if "xp" not in value and "total_steps" not in value:
                    return False
                cities = value.get("unlocked_cities", [])
                if not isinstance(cities, list) or any(not isinstance(c, str) for c in cities):
                    return False
                if not isinstance(value.get("current_city", "SH"), str):
                    return False
                if not isinstance(value.get("snacks", {}), dict):
                    return False
                for count in value.get("snacks", {}).values():
                    int(count)
                if not isinstance(value.get("streetpass_peers", []), list):
                    return False
                for peer in value.get("streetpass_peers", []):
                    if not isinstance(peer, dict):
                        return False
                    int(peer.get("rssi", 0))
                return bool(value)
            if name == "gp_loc.json":
                lat, lon = float(value["lat"]), float(value["lon"])
                int(value.get("ts", 0))
                return -90 <= lat <= 90 and -180 <= lon <= 180 and (abs(lat) >= 0.001 or abs(lon) >= 0.001)
        except (ValueError, TypeError, KeyError, OverflowError):
            return False
        return True

    def _read_media_json(self, name, default=None):
        self._media_fallback = False
        for suffix in ("", ".bak"):
            path = self.prefix + name + suffix
            raw = self._media.read_bytes(path, 12289)
            # File.open reports both a missing file and transient modem I/O
            # as an error. A directory listing may also omit a valid entry.
            if raw is None and self.prefix:
                seen = self._media.file_size(path) >= 0
                raw = self._media.read_bytes(path, 12289)
                if raw is None and seen:
                    raise MediaUnavailable("media read failed")
            if raw:
                try:
                    obj = json.loads(raw.decode("utf-8"))
                    if self._valid_media_json(name, obj):
                        self._save_source[name] = "backup" if suffix else "primary"
                        self._media_fallback = bool(suffix)
                        return obj
                except ValueError:
                    pass
        if self.prefix and self.media_free_bytes() < 0:
            raise MediaUnavailable("media went offline")
        # Do not later replace a save that reappears after an ambiguous open,
        # or destroy the only remaining copy of an unreadable save.
        self._save_source[name] = "missing"
        return default

    def _write_media_json(self, name, obj, encoded=None):
        # EC200U File has no rename. Keep a verified previous generation before
        # replacing the primary, and never rotate a broken primary over the backup.
        path = self.prefix + name
        try:
            data = (encoded if encoded is not None else json.dumps(obj)).encode("utf-8")
            if len(data) > 12288 or not self._valid_media_json(name, obj):
                return False
            if self.prefix and self.media_free_bytes() < 0:
                return False
            old = self._media.read_bytes(path, 12289)
            source = self._save_source.get(name)
            if old is None and source == "primary":
                return False
            if old == data:
                self._save_source[name] = "primary"
                return True
            creating = source == "missing" or isinstance(source, bytes)
            if creating:
                if self._media.file_size(path + ".bak") >= 0:
                    return False
                # An interrupted first save has no previous generation. Only
                # resume over the exact fragment we saw after our own write.
                if old is not None and (source == "missing" or _partial_digest(old) != source):
                    return False
            if old:
                try:
                    valid = self._valid_media_json(name, json.loads(old.decode("utf-8")))
                except ValueError:
                    valid = False
                if valid:
                    # A valid primary reappeared while using a fallback. It
                    # may contain newer progress. Require a fresh load first.
                    if source == "backup":
                        return False
                    self._media.write_bytes(path + ".bak", old)
                    if self._media.read_bytes(path + ".bak") != old:
                        return False
                    # File.write_bytes can remove the old primary and fail
                    # before creating a new one. A verified backup survives.
                    self._save_source[name] = "writing"
            elif old is None and self._media.file_size(path) >= 0:
                return False
            old = None
            finished = False
            try:
                self._media.write_bytes(path, data)
                finished = True
            finally:
                # close() can fail after the complete write. Record the
                # observed state for retry, but still propagate the failure.
                if finished or creating:
                    check = self._media.read_bytes(path, 12289)
                    if check == data or (finished and check is None):
                        self._save_source[name] = "primary"
                    elif creating and check is not None and len(check) < len(data) and data.startswith(check):
                        self._save_source[name] = _partial_digest(check)
            return check == data
        except Exception:
            return False

    def load_config(self):
        d = self._read_json("gp_config.json", {})
        return d if isinstance(d, dict) else {}

    def load_thresholds(self):
        d = self._read_media_json("gp_thresholds.json", None)
        if not isinstance(d, dict):
            d = self._read_json("gp_thresholds.json", {})
        return d if isinstance(d, dict) else {}

    def save_thresholds(self, th):
        return self._write_media_json("gp_thresholds.json", th)

    def load_credentials(self):
        d = self._read_json("gp_secrets.json", {})
        return d if isinstance(d, dict) else {}

    def save_config(self, cfg):
        if self._flash.base_dir == "/flash":
            return False
        return self._write_json("gp_config.json", cfg)

    def load_pet_state(self):
        base = default_pet_save()
        d = self._read_media_json("gp_state.json", None)
        if not isinstance(d, dict):
            d = self._read_json("gp_state.json", None)
        if self._valid_media_json("gp_state.json", d):
            base.update(d)
        visits = base.get("recent_visits")
        base["recent_visits"] = [v for v in visits[:16] if isinstance(v, str) and len(v) <= 64] if isinstance(visits, list) else []
        if not isinstance(base.get("unlocked_cities"), list):
            base["unlocked_cities"] = ["SH"]
        if not isinstance(base.get("snacks"), dict):
            base["snacks"] = {"生煎小鱼干": 2}
        if not isinstance(base.get("streetpass_peers"), list):
            base["streetpass_peers"] = []
        try:
            self._last_state_json = "" if self._media_fallback else json.dumps(base)
        except Exception:
            self._last_state_json = ""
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
            "step_day": int(state.get("step_day", 0)),
            "current_city": str(state.get("current_city", "SH")),
            "unlocked_cities": list(state.get("unlocked_cities", ["SH"]))[:12],
            "snacks": dict(state.get("snacks", {})),
            "streetpass_count": int(state.get("streetpass_count", 0)),
            "streetpass_peers": list(state.get("streetpass_peers", []))[:12],
            "visits_sent": int(state.get("visits_sent", 0)),
            "visits_received": int(state.get("visits_received", 0)),
            "recent_visits": list(state.get("recent_visits", []))[:16],
            "last_speech": str(state.get("last_speech", ""))[:96],
        }
        encoded = json.dumps(compact)
        if encoded == self._last_state_json:
            return True
        if self._write_media_json("gp_state.json", compact, encoded):
            self._last_state_json = encoded
            return True
        # The replacement may already be on disk even when verification
        # failed. A later change back to the old state must not be skipped.
        self._last_state_json = ""
        return False

    def load_last_location(self):
        d = self._read_media_json("gp_loc.json", None)
        if not isinstance(d, dict):
            d = self._read_json("gp_loc.json", None)
        if self._valid_media_json("gp_loc.json", d):
            if not self._media_fallback:
                self._last_loc_saved = (d["lat"], d["lon"], int(d.get("ts", 0) or 0))
            return d
        return None

    def save_last_location(self, loc):
        if not isinstance(loc, dict):
            return False
        lat = loc.get("lat")
        lon = loc.get("lon")
        ts = int(loc.get("ts", 0) or 0)
        if self._last_loc_saved is not None and lat is not None and (lon is not None):
            (old_lat, old_lon, old_ts) = self._last_loc_saved
            if old_lat is not None and old_lon is not None:
                import gp_geo

                if 0 <= ts - old_ts < 300 and gp_geo.haversine_km(lat, lon, old_lat, old_lon) < 0.15:
                    return True
        if self._write_media_json("gp_loc.json", loc):
            self._last_loc_saved = (lat, lon, ts)
            return True
        self._last_loc_saved = None
        return False
