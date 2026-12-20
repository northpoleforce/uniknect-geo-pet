# gp_comms.py - 四级定位(GNSS/LBS/缓存/漫游) + 4G HTTPS 语音明信片分块收发 + 双 Broker MQTT

import gc
import json
import sys
import gp_clock
import gp_geo

try:
    import ubinascii as binascii
except ImportError:
    import binascii

try:
    import usocket as socket
except ImportError:
    import socket

try:
    import ssl
except ImportError:
    try:
        import ussl as ssl
    except ImportError:
        ssl = None


def _on_device():
    return getattr(sys.implementation, "name", "") == "micropython"

def _device_tls_context(credentials, fallback_ca_path=""):
    ca_path = str((credentials or {}).get("ca_file") or fallback_ca_path or "").strip()
    if not ca_path:
        raise RuntimeError("device TLS CA is not provisioned")
    try:
        import tls as tls_mod
    except ImportError:
        tls_mod = ssl
    if tls_mod is None or not hasattr(tls_mod, "SSLContext"):
        raise RuntimeError("device TLS unavailable")
    with open(ca_path, "rb") as cf:
        ca_bytes = cf.read()
    if not ca_bytes:
        raise RuntimeError("empty CA cert file")
    ctx = tls_mod.SSLContext(tls_mod.PROTOCOL_TLS_CLIENT)
    ctx.verify_mode = tls_mod.CERT_REQUIRED
    try:
        ctx.load_verify_locations(ca_bytes)
    except TypeError:
        ctx.load_verify_locations(cadata=ca_bytes)
    return ctx

def _b64_utf8_json(obj):
    raw = json.dumps(obj).encode("utf-8")
    enc = binascii.b2a_base64(raw)
    if isinstance(enc, bytes):
        enc = enc.decode("ascii")
    return enc.replace("\r", "").replace("\n", "").strip()


def _write_all(sock, data):
    mv = memoryview(data)
    total = len(mv)
    sent = 0
    while sent < total:
        n = sock.write(mv[sent:]) if hasattr(sock, "write") else sock.send(mv[sent:])
        if n is None or n <= 0:
            raise OSError("socket write interrupted")
        sent += n


def _recv_some(sock, max_len):
    if hasattr(sock, "read"):
        return sock.read(max_len)
    return sock.recv(max_len)


def _read_http_headers(sock):
    buf = bytearray()
    while len(buf) < 8192:
        chunk = _recv_some(sock, 512)
        if not chunk:
            break
        buf.extend(chunk)
        idx = buf.find(b"\r\n\r\n")
        if idx >= 0:
            raw_hdr = bytes(buf[:idx]).decode("latin-1")
            leftover = bytes(buf[idx + 4 :])
            lines = raw_hdr.split("\r\n")
            status = 0
            if lines:
                parts = lines[0].split(" ")
                if len(parts) >= 2:
                    try:
                        status = int(parts[1])
                    except Exception:
                        status = 0
            hdrs = {}
            for ln in lines[1:]:
                if ":" in ln:
                    k, v = ln.split(":", 1)
                    hdrs[k.strip().lower()] = v.strip()
            return status, hdrs, leftover
    return 0, {}, b""


def _read_body_bytes(sock, hdrs, leftover, max_bytes=32768):
    cl = hdrs.get("content-length")
    if cl is not None:
        want = min(max_bytes, max(0, int(cl)))
        buf = bytearray(leftover[:want])
        while len(buf) < want:
            chunk = _recv_some(sock, min(2048, want - len(buf)))
            if not chunk:
                break
            buf.extend(chunk)
        return bytes(buf)
    buf = bytearray(leftover[:max_bytes])
    while len(buf) < max_bytes:
        chunk = _recv_some(sock, min(2048, max_bytes - len(buf)))
        if not chunk:
            break
        buf.extend(chunk)
    return bytes(buf)


class GeoPetHttpClient:
    """
    面向 STM32 有限内存的 4G HTTPS/HTTP 跨城语音明信片分块客户端：
    - 上传 MIC1 WAV 语音明信片：2KB 流式分块写入 Socket，零整文件 RAM 占用；
    - 下载好友跨城语音明信片：单次 TLS 握手 + HTTP/1.1 Keep-Alive + 8KB Range 半双工分片落盘。
    """

    def __init__(self, cfg, socket_factory=None, credentials=None):
        self.cfg = cfg
        self._socket_factory = socket_factory
        self._credentials = credentials or {}
        self._ssl_ctx = None

    def _base_path(self):
        return str(self.cfg.get("cloud_base_path", "/pet") or "").rstrip("/")

    def _authorization(self):
        auth = str(self._credentials.get("http_basic") or "").strip()
        if not auth:
            return ""
        if ":" in auth:
            enc = binascii.b2a_base64(auth.encode("utf-8"))
            if isinstance(enc, bytes):
                enc = enc.decode("ascii")
            auth = enc.replace("\r", "").replace("\n", "").strip()
        return "Authorization: Basic %s\r\n" % auth

    def _open_conn(self, timeout=18):
        host = str(self.cfg.get("cloud_host", "203-0-113-10.sslip.io"))
        port = int(self.cfg.get("cloud_port", 443))
        use_tls = bool(self.cfg.get("cloud_tls", True))
        if not use_tls and (_on_device() or self._credentials.get("http_basic")):
            raise RuntimeError("HTTPS required")
        if self._socket_factory is not None:
            return (self._socket_factory(host, port, use_tls, timeout), host)
        is_cpython = getattr(sys.implementation, "name", "") == "cpython"
        if is_cpython and (not use_tls) and (host != "127.0.0.1"):
            raise RuntimeError("plaintext HTTP is restricted to loopback")
        gc.collect()
        addr = socket.getaddrinfo(host, port)[0][-1]
        s = socket.socket(socket.AF_INET, socket.SOCK_STREAM)
        try:
            if hasattr(s, "settimeout"):
                s.settimeout(max(timeout, 45) if _on_device() and use_tls else timeout)
            s.connect(addr)
            if not use_tls:
                return (s, host)
            if self._ssl_ctx is None:
                if is_cpython:
                    if ssl is None or not hasattr(ssl, "create_default_context"):
                        raise RuntimeError("ssl unavailable")
                    self._ssl_ctx = ssl.create_default_context()
                else:
                    self._ssl_ctx = _device_tls_context(self._credentials, self.cfg.get("ca_cert_path", ""))
            return (self._ssl_ctx.wrap_socket(s, server_hostname=host), host)
        except Exception:
            try:
                s.close()
            except Exception:
                pass
            raise

    def upload_voice_postcard(self, storage, meta, wav_path):
        """2KB 分块流式上传 8kHz PCM WAV 跨城语音明信片。"""
        gc.collect()
        sz = storage.wav_size(wav_path)
        if sz <= 44:
            return (False, {"error": "empty_wav", "size": sz})
        sock = None
        f = None
        try:
            (sock, host) = self._open_conn(timeout=25)
            path = "%s/api/visits/voice" % self._base_path()
            meta_b64 = _b64_utf8_json(meta)
            hdr = (
                "POST %s HTTP/1.1\r\nHost: %s\r\nUser-Agent: UniKnectGeoPet/1.0\r\nContent-Type: audio/wav\r\nContent-Length: %d\r\nX-Visit-Meta: %s\r\n%sConnection: close\r\n\r\n"
                % (path, host, sz, meta_b64, self._authorization())
            ).encode("ascii")
            _write_all(sock, hdr)
            f = storage.open_media_read(wav_path)
            rem = sz
            sent = 0
            while rem > 0:
                chunk = f.read(min(2048, rem))
                if not chunk:
                    raise OSError("wav_eof_early")
                _write_all(sock, chunk)
                rem -= len(chunk)
                sent += len(chunk)
            f.close()
            f = None
            (status, hdrs, leftover) = _read_http_headers(sock)
            body = _read_body_bytes(sock, hdrs, leftover, max_bytes=8192)
            try:
                parsed = json.loads(body.decode("utf-8"))
            except Exception:
                parsed = {"raw": body[:160].decode("utf-8", "ignore")}
            if status in (200, 201) and isinstance(parsed, dict) and parsed.get("visit_id"):
                parsed["uploaded_bytes"] = sent
                return (True, parsed)
            parsed["http_status"] = status
            return (False, parsed)
        except Exception as e:
            return (False, {"error": str(e)})
        finally:
            if f is not None:
                try:
                    f.close()
                except Exception:
                    pass
            if sock is not None:
                try:
                    sock.close()
                except Exception:
                    pass
            gc.collect()

    def download_visit_wav(self, storage, visit_id, dst_path, range_chunk_bytes=8192):
        """单次 TLS 握手 + HTTP/1.1 Keep-Alive + 8KB Range 半双工分片下载好友语音明信片。"""
        gc.collect()
        path = "%s/api/visits/%s/audio.wav" % (self._base_path(), str(visit_id))
        chunk_cap = min(8192, max(1, int(range_chunk_bytes)))
        offset = 0
        total_bytes = None
        writing = False
        complete = False
        sock = None
        host = ""
        try:
            for _ in range(40):
                if sock is None:
                    gc.collect()
                    (sock, host) = self._open_conn(timeout=20)
                end = offset + chunk_cap - 1
                req = (
                    "GET %s HTTP/1.1\r\nHost: %s\r\nUser-Agent: UniKnectGeoPet/1.0\r\nRange: bytes=%d-%d\r\n%sConnection: keep-alive\r\n\r\n"
                    % (path, host, offset, end, self._authorization())
                ).encode("ascii")
                try:
                    _write_all(sock, req)
                    (status, hdrs, leftover) = _read_http_headers(sock)
                except Exception:
                    try:
                        sock.close()
                    except Exception:
                        pass
                    sock = None
                    gc.collect()
                    (sock, host) = self._open_conn(timeout=20)
                    _write_all(sock, req)
                    (status, hdrs, leftover) = _read_http_headers(sock)
                if status not in (200, 206):
                    return (False, {"error": "http_%d" % status})
                want = int(hdrs.get("content-length", 0))
                if want <= 0 or len(leftover) > want:
                    raise OSError("invalid_content_length")
                if status == 206:
                    units, spec = hdrs["content-range"].split(" ", 1)
                    span, size = spec.split("/")
                    low, high = span.split("-")
                    size = int(size)
                    if (units.lower() != "bytes" or int(low) != offset or int(high) != offset + want - 1
                            or want > chunk_cap or offset + want > size
                            or (total_bytes is not None and total_bytes != size)):
                        raise OSError("invalid_content_range")
                elif offset:
                    raise OSError("range_ignored")
                else:
                    size = want
                if not offset:
                    storage.prepare_download(dst_path, size)
                    total_bytes = size
                    writing = True
                media = storage._media
                f = media.open_append(dst_path) if offset else media.open_write(dst_path)
                try:
                    part = leftover
                    while want:
                        if not part:
                            part = _recv_some(sock, min(2048, want))
                        if not part or len(part) > want:
                            raise OSError("truncated_download")
                        if f.write(part) != len(part):
                            raise OSError("short_media_write")
                        want -= len(part)
                        offset += len(part)
                        part = None
                finally:
                    f.close()
                if hdrs.get("connection", "").lower() == "close":
                    sock.close()
                    sock = None
                gc.collect()
                if offset == total_bytes:
                    break
            info = storage.inspect_wav(dst_path)
            if offset != total_bytes or not info.get("valid") or info.get("size") != total_bytes:
                raise OSError("incomplete_or_invalid_wav")
            complete = True
            return True, {"bytes": offset, "duration_s": info.get("duration_s", 0.0)}
        except Exception as e:
            return (False, {"error": str(e)})
        finally:
            if writing and not complete:
                storage.remove_media(dst_path)
            if sock is not None:
                try:
                    sock.close()
                except Exception:
                    pass
            gc.collect()


class LocationEngine:
    """四级定位引擎：1. 室内/云端跨城漫游坐标 -> 2. 实时 GNSS -> 3. LBS 基站定位 -> 4. 上次缓存或默认坐标。"""

    def __init__(self, storage, cfg, gnss_cls=None, lbs_cls=None):
        self.storage = storage
        self.cfg = cfg
        self._gnss_cls = gnss_cls
        self._lbs_cls = lbs_cls
        self._gnss = None
        self.gnss_started = False
        self.has_lbs = False
        self.virtual_pos = None
        self._rtc_synced_from_gnss = False
        self.cached = storage.load_last_location() or None
        if self.cached:
            try:
                self.cached["lat"], self.cached["lon"] = self._coords(self.cached["lat"], self.cached["lon"])
                self.cached["ts"] = int(self.cached.get("ts", 0))
                self.cached["loc_source"] = "lbs_cached" if self.cached.get("loc_source") == "lbs_cell" else "gnss_cached"
                self.cached["satellites"] = 0
            except (KeyError, TypeError, ValueError, OverflowError):
                self.cached = None
        if self._lbs_cls is not None:
            self.has_lbs = True
        else:
            try:
                from quectel import LBS

                self._lbs_cls = LBS
                self.has_lbs = True
            except Exception:
                self.has_lbs = False

    @staticmethod
    def _coords(lat, lon):
        lat, lon = float(lat), float(lon)
        if not (-90 <= lat <= 90 and -180 <= lon <= 180) or (abs(lat) < 0.001 and abs(lon) < 0.001):
            raise ValueError("invalid_coordinates")
        return lat, lon

    def start_gnss(self):
        if not self.cfg.get("enable_gnss", True):
            return False
        if self.gnss_started and self._gnss is not None:
            return True
        try:
            if self._gnss_cls is None:
                from quectel import GNSS
                self._gnss_cls = GNSS
            self._gnss = self._gnss_cls()
            self.gnss_started = bool(self._gnss.start())
            return self.gnss_started
        except Exception as e:
            print("[LOC] GNSS start skip:", e)
            self.gnss_started = False
            return False

    def set_virtual_position(self, lat, lon, label="旅行打卡点"):
        lat, lon = self._coords(lat, lon)
        glat, glon = gp_geo.wgs84_to_gcj02(lat, lon)
        self.virtual_pos = {
            "lat": round(float(lat), 6),
            "lon": round(float(lon), 6),
            "gcj_lat": glat,
            "gcj_lon": glon,
            "loc_source": "virtual_travel",
            "satellites": 0,
            "label": str(label),
            "ts": gp_clock.unix_now(),
        }
        return self.virtual_pos

    def clear_virtual_position(self):
        self.virtual_pos = None

    def poll_gnss_once(self):
        if not self.gnss_started or self._gnss is None:
            return None
        try:
            loc = self._gnss.get_location()
            if not isinstance(loc, dict):
                return None
            lat, lon = self._coords(loc["latitude"], loc["longitude"])
            satellites = int(loc.get("satellites") or 0)
            if ("satellites" in loc and satellites <= 0) or loc.get("fix") in (False, "0", "V"):
                return None
        except Exception:
            return None
        dt = gp_geo.parse_gnss_datetime(loc.get("date", ""), loc.get("utc_time", ""))
        if dt is not None and (not gp_clock.is_clock_valid() or not self._rtc_synced_from_gnss):
            if gp_clock.set_rtc_tuple(dt):
                self._rtc_synced_from_gnss = True
        (glat, glon) = gp_geo.wgs84_to_gcj02(lat, lon)
        rec = {
            "lat": round(lat, 6),
            "lon": round(lon, 6),
            "gcj_lat": glat,
            "gcj_lon": glon,
            "loc_source": "gnss_live",
            "satellites": satellites,
            "ts": gp_clock.unix_now(),
        }
        self.cached = rec
        self.storage.save_last_location(rec)
        return rec

    def poll_lbs_once(self):
        if not self.has_lbs or self._lbs_cls is None:
            return None
        lbs = None
        try:
            lbs = self._lbs_cls()
            loc = lbs.get_location(12000)
            if loc and loc.get("latitude") is not None and loc.get("longitude") is not None:
                lat, lon = self._coords(loc["latitude"], loc["longitude"])
                glat, glon = gp_geo.wgs84_to_gcj02(lat, lon)
                rec = {
                    "lat": round(lat, 6),
                    "lon": round(lon, 6),
                    "gcj_lat": glat,
                    "gcj_lon": glon,
                    "loc_source": "lbs_cell",
                    "satellites": 0,
                    "ts": gp_clock.unix_now(),
                }
                self.cached = rec
                self.storage.save_last_location(rec)
                return rec
        except Exception as e:
            print("[LOC] LBS skip:", e)
        finally:
            if lbs is not None and hasattr(lbs, "deinit"):
                try:
                    lbs.deinit()
                except Exception:
                    pass
        return None

    def get_position(self):
        if self.virtual_pos is not None:
            return dict(self.virtual_pos)
        if self.cached and self.cached.get("lat") is not None:
            rec = dict(self.cached)
            age = gp_clock.unix_now() - int(rec.get("ts", 0))
            if age < 0 or age > 60:
                if rec.get("loc_source") == "gnss_live":
                    rec["loc_source"] = "gnss_cached"
                elif rec.get("loc_source") == "lbs_cell":
                    rec["loc_source"] = "lbs_cached"
                rec["satellites"] = 0
            rec["location_age_s"] = max(0, age)
            return rec
        hlat = float(self.cfg.get("home_lat", 31.204620))
        hlon = float(self.cfg.get("home_lon", 121.587610))
        glat, glon = gp_geo.wgs84_to_gcj02(hlat, hlon)
        return {
            "lat": round(hlat, 6),
            "lon": round(hlon, 6),
            "gcj_lat": glat,
            "gcj_lon": glon,
            "loc_source": "home_fallback",
            "satellites": 0,
            "ts": gp_clock.unix_now(),
        }


class GeoPetNetworkLink:
    """4G 网络查询与双 Broker 非阻塞 MQTT 通道。"""

    def __init__(self, cfg, on_cmd_cb=None, net_cls=None, mqtt_factory=None, credentials=None):
        self.cfg = cfg
        self.on_cmd_cb = on_cmd_cb
        self._net_cls = net_cls
        self._mqtt_factory = mqtt_factory
        self._credentials = credentials or {}
        self._net = None
        self._mqtt = None
        self._mqtt_tls = None
        self.net_online = False
        self.mqtt_online = False
        self.active_broker = ""
        self.ip_addr = ""
        self.rsrp = None
        self.sinr = None
        self.csq = None
        self._last_ping_ms = 0
        self._last_reconnect_ms = None
        self._retry_ms = 0
        self._broker_idx = 0
        self._audio_request_id = None
        self._audio_reply = None

    def query_cellular(self):
        if self._net_cls is None:
            try:
                from quectel import Network

                self._net_cls = Network
            except Exception:
                self.net_online = not _on_device()
                self.ip_addr = "127.0.0.1" if self.net_online else ""
                return self.net_online
        self.ip_addr = ""
        self.rsrp = self.sinr = self.csq = None
        try:
            if self._net is None:
                self._net = self._net_cls()
                if hasattr(self._net, "init") and self._net.init() is False:
                    raise OSError("network_init_failed")
            conn = False
            if hasattr(self._net, "is_connected"):
                conn = bool(self._net.is_connected())
                if not conn and hasattr(self._net, "query_usim") and self._net.query_usim():
                    if hasattr(self._net, "attach"):
                        self._net.attach()
                        conn = bool(self._net.is_connected())
            if hasattr(self._net, "get_ip"):
                try:
                    ip = str(self._net.get_ip() or "")
                    self.ip_addr = ip if ip not in ("0.0.0.0", "127.0.0.1") else ""
                except Exception:
                    # Some EC200U builds report no IP even on working LTE.
                    if not hasattr(self._net, "is_connected"):
                        raise
            self.net_online = bool(conn if hasattr(self._net, "is_connected") else self.ip_addr)
        except Exception:
            # A failed driver must be initialized again on the next poll.
            self._net = None
            self.net_online = False
        if not self.net_online:
            self.ip_addr = ""
            if self._mqtt is not None or self.mqtt_online:
                self._close_mqtt()
            return False
        try:
            if hasattr(self._net, "get_signal"):
                sig = self._net.get_signal()
                if isinstance(sig, (tuple, list)) and len(sig) >= 2:
                    if sig[0] is not None:
                        self.rsrp = int(sig[0])
                        self.csq = gp_geo.rsrp_to_csq(self.rsrp)
                    if sig[1] is not None:
                        self.sinr = gp_geo.sinr_raw_to_db(sig[1])
                elif isinstance(sig, dict):
                    self.rsrp = sig.get("rsrp")
                    self.sinr = gp_geo.sinr_raw_to_db(sig.get("sinr"))
                    self.csq = gp_geo.rsrp_to_csq(self.rsrp)
        except Exception:
            self.rsrp = self.sinr = self.csq = None
        return True

    def _brokers(self):
        out = []
        p_host = str(self.cfg.get("mqtt_broker", "203.0.113.10")).strip()
        p_port = int(self.cfg.get("mqtt_port", 1883))
        if p_host:
            out.append((p_host, p_port))
        b_host = str(self.cfg.get("mqtt_backup_broker", "")).strip()
        b_port = int(self.cfg.get("mqtt_backup_port", 1883))
        if b_host and (b_host, b_port) not in out:
            out.append((b_host, b_port))
        return out

    def _use_mqtt_tls(self, port):
        return bool(self.cfg.get("mqtt_tls", False)) or int(port) == 8883

    def _topic(self, suffix):
        pref = str(self.cfg.get("mqtt_topic_prefix", "uniknect/geo_pet")).rstrip("/")
        did = str(self.cfg.get("device_id", "geo_pet_01"))
        return "%s/%s/%s" % (pref, did, suffix)

    def _on_msg(self, topic, msg):
        try:
            t_str = topic.decode("utf-8") if isinstance(topic, (bytes, bytearray)) else str(topic)
            raw = msg.decode("utf-8") if isinstance(msg, (bytes, bytearray)) else str(msg)
            data = json.loads(raw)
            if not isinstance(data, dict):
                return
            if t_str == self._topic("audio_reply"):
                if self._audio_request_id is not None and data.get("id") == self._audio_request_id:
                    self._audio_reply = data
                return
            if t_str == self._topic("cmd") and self.on_cmd_cb is not None:
                self.on_cmd_cb(data)
        except Exception as e:
            print("[MQTT] bad cmd:", e)

    def _close_mqtt(self):
        cli = self._mqtt
        self._mqtt = None
        self.mqtt_online = False
        self.active_broker = ""
        if cli is not None:
            try:
                cli.disconnect()
            except Exception:
                try:
                    if hasattr(cli, "sock") and cli.sock is not None:
                        cli.sock.close()
                except Exception:
                    pass
        gc.collect()

    def connect(self, force=False):
        now_ms = gp_clock.ticks_ms()
        if not force and self.mqtt_online:
            return True
        if not force and self._last_reconnect_ms is not None and 0 <= gp_clock.ticks_diff(now_ms, self._last_reconnect_ms) < self._retry_ms:
            return False
        brokers = self._brokers()
        if not brokers:
            return False
        did = str(self.cfg.get("device_id", "geo_pet_01"))
        cid = "gp_%s_%d" % (did[-8:], gp_clock.unix_now() % 10000)
        for i in range(len(brokers)):
            idx = (self._broker_idx + i) % len(brokers)
            (host, port) = brokers[idx]
            try:
                self._close_mqtt()
                use_tls = self._use_mqtt_tls(port)
                if not use_tls and (_on_device() or self._credentials.get("mqtt_password")):
                    raise RuntimeError("MQTTS required")
                if self._mqtt_factory is not None:
                    cli = self._mqtt_factory(cid, host, port)
                else:
                    from umqtt.simple import MQTTClient

                    user = self._credentials.get("mqtt_user")
                    password = self._credentials.get("mqtt_password")
                    if use_tls:
                        if self._mqtt_tls is None:
                            if _on_device():
                                self._mqtt_tls = _device_tls_context(
                                    self._credentials, self.cfg.get("ca_cert_path", "")
                                )
                            else:
                                self._mqtt_tls = ssl.create_default_context()
                        cli = MQTTClient(
                            cid, host, port=port, keepalive=180, user=user, password=password, ssl=self._mqtt_tls
                        )
                    else:
                        cli = MQTTClient(cid, host, port=port, keepalive=60, user=user, password=password)
                self._mqtt = cli
                cli.set_callback(self._on_msg)
                if _on_device() and use_tls:
                    try:
                        cli.connect(timeout=70)
                    except TypeError:
                        cli.connect()
                else:
                    cli.connect()
                cli.subscribe(self._topic("cmd").encode("utf-8"))
                if self.cfg.get("mqtt_audio"):
                    cli.subscribe(self._topic("audio_reply").encode("utf-8"))
                self._mqtt = cli
                self.mqtt_online = True
                self.active_broker = "%s:%d" % (host, port)
                self._broker_idx = idx
                self._last_ping_ms = gp_clock.ticks_ms()
                self._last_reconnect_ms = None
                self._retry_ms = 0
                print("[MQTT] Connected:", port)
                return True
            except Exception as e:
                print("[MQTT] Connect fail", port, type(e).__name__)
                self._close_mqtt()
        self._broker_idx = (self._broker_idx + 1) % len(brokers)
        # A single synchronous TLS handshake can outlast a telemetry period.
        # Measure the recovery interval from completion to leave time for input.
        self._last_reconnect_ms = gp_clock.ticks_ms()
        self._retry_ms = min(60000, max(5000, self._retry_ms * 2))
        return False

    def poll(self):
        if not self.mqtt_online or self._mqtt is None:
            return
        try:
            self._mqtt.check_msg()
            now_ms = gp_clock.ticks_ms()
            if gp_clock.ticks_diff(now_ms, self._last_ping_ms) >= 22000:
                self._mqtt.ping()
                self._last_ping_ms = now_ms
        except Exception as e:
            print("[MQTT] poll drop:", e)
            self._close_mqtt()

    def request_audio(self, request, timeout_ms=10000):
        if not self.mqtt_online:
            self.connect(force=True)
        self._audio_request_id = request["id"]
        self._audio_reply = None
        try:
            for _ in range(2):
                if not self.publish_json("audio", request):
                    raise OSError("audio_mqtt_disconnected")
                start = gp_clock.ticks_ms()
                while self.mqtt_online and gp_clock.ticks_diff(gp_clock.ticks_ms(), start) < timeout_ms:
                    self.poll()
                    if self._audio_reply is not None:
                        return self._audio_reply
                    gp_clock.sleep_ms(40)
            raise OSError("audio_mqtt_timeout")
        finally:
            self._audio_request_id = None
            self._audio_reply = None

    def publish_json(self, suffix, payload):
        if not self.mqtt_online or self._mqtt is None:
            return False
        try:
            t = self._topic(suffix).encode("utf-8")
            body = json.dumps(payload).encode("utf-8")
            self._mqtt.publish(t, body)
            return True
        except Exception as e:
            print("[MQTT] publish fail:", e)
            self._close_mqtt()
            return False
