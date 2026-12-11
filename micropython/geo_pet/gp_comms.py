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

    def __init__(self, cfg, socket_factory=None):
        self.cfg = cfg
        self._socket_factory = socket_factory
        self._ssl_ctx = None

    def _base_path(self):
        return str(self.cfg.get("cloud_base_path", "/pet") or "").rstrip("/")

    def _open_conn(self, timeout=18):
        host = str(self.cfg.get("cloud_host", "203-0-113-10.sslip.io"))
        port = int(self.cfg.get("cloud_port", 443))
        use_tls = bool(self.cfg.get("cloud_tls", True))

        if self._socket_factory is not None:
            return self._socket_factory(host, port, use_tls, timeout), host

        is_cpython = getattr(sys.implementation, "name", "") == "cpython"
        if is_cpython and (not use_tls) and host != "127.0.0.1":
            raise RuntimeError("plaintext HTTP is restricted to loopback")

        gc.collect()
        addr = socket.getaddrinfo(host, port)[0][-1]
        s = socket.socket(socket.AF_INET, socket.SOCK_STREAM)
        try:
            if hasattr(s, "settimeout"):
                s.settimeout(timeout)
            s.connect(addr)
            if not use_tls:
                return s, host
            if ssl is None:
                raise RuntimeError("ssl unavailable")
            if self._ssl_ctx is None:
                if is_cpython and hasattr(ssl, "create_default_context"):
                    ctx = ssl.create_default_context()
                    self._ssl_ctx = ctx
                elif hasattr(ssl, "SSLContext"):
                    ctx = ssl.SSLContext(ssl.PROTOCOL_TLS_CLIENT)
                    ca_path = str(self.cfg.get("ca_cert_path", "") or "")
                    ca_loaded = False
                    if ca_path:
                        try:
                            with open(ca_path, "rb") as cf:
                                ca_bytes = cf.read()
                            if ca_bytes:
                                ctx.verify_mode = ssl.CERT_REQUIRED
                                ctx.load_verify_locations(cadata=ca_bytes)
                                ca_loaded = True
                        except Exception:
                            ca_loaded = False
                    if not ca_loaded:
                        ctx.verify_mode = ssl.CERT_NONE
                    self._ssl_ctx = ctx
            if self._ssl_ctx is not None:
                return self._ssl_ctx.wrap_socket(s, server_hostname=host), host
            return ssl.wrap_socket(s, server_hostname=host), host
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
            return False, {"error": "empty_wav", "size": sz}

        sock = None
        f = None
        try:
            sock, host = self._open_conn(timeout=25)
            path = "%s/api/visits/voice" % self._base_path()
            meta_b64 = _b64_utf8_json(meta)
            hdr = (
                "POST %s HTTP/1.1\r\n"
                "Host: %s\r\n"
                "Content-Type: audio/wav\r\n"
                "Content-Length: %d\r\n"
                "X-Visit-Meta: %s\r\n"
                "Connection: close\r\n\r\n" % (path, host, sz, meta_b64)
            ).encode("ascii")
            _write_all(sock, hdr)

            f = storage.open_media_read(wav_path)
            rem = sz
            sent = 0
            while rem > 0:
                chunk = f.read(min(2048, rem))
                if not chunk:
                    break
                _write_all(sock, chunk)
                rem -= len(chunk)
                sent += len(chunk)
            f.close()
            f = None

            status, hdrs, leftover = _read_http_headers(sock)
            body = _read_body_bytes(sock, hdrs, leftover, max_bytes=8192)
            try:
                parsed = json.loads(body.decode("utf-8"))
            except Exception:
                parsed = {"raw": body[:160].decode("utf-8", "ignore")}
            if status in (200, 201):
                parsed["uploaded_bytes"] = sent
                return True, parsed
            parsed["http_status"] = status
            return False, parsed
        except Exception as e:
            return False, {"error": str(e)}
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
        chunk_cap = int(range_chunk_bytes)
        offset = 0
        total_bytes = None
        written = 0
        first_chunk = True
        sock = None
        host = ""

        try:
            for _ in range(40):
                if sock is None:
                    gc.collect()
                    sock, host = self._open_conn(timeout=20)

                end = offset + chunk_cap - 1
                req = (
                    "GET %s HTTP/1.1\r\n"
                    "Host: %s\r\n"
                    "Range: bytes=%d-%d\r\n"
                    "Connection: keep-alive\r\n\r\n" % (path, host, offset, end)
                ).encode("ascii")
                try:
                    _write_all(sock, req)
                    status, hdrs, leftover = _read_http_headers(sock)
                except Exception:
                    try:
                        sock.close()
                    except Exception:
                        pass
                    sock = None
                    gc.collect()
                    sock, host = self._open_conn(timeout=20)
                    _write_all(sock, req)
                    status, hdrs, leftover = _read_http_headers(sock)

                if status not in (200, 206):
                    return False, {"error": "http_%d" % status}

                cl_hdr = hdrs.get("content-length")
                want = int(cl_hdr) if cl_hdr is not None else chunk_cap
                pieces = []
                got = 0
                if leftover:
                    part = leftover[:want]
                    pieces.append(part)
                    got += len(part)
                while got < want:
                    c = _recv_some(sock, min(2048, want - got))
                    if not c:
                        break
                    pieces.append(c)
                    got += len(c)

                cr = hdrs.get("content-range", "")
                if "/" in cr:
                    try:
                        total_bytes = int(cr.rsplit("/", 1)[1].strip())
                    except Exception:
                        pass
                if total_bytes is None and hdrs.get("x-total-bytes"):
                    try:
                        total_bytes = int(hdrs["x-total-bytes"])
                    except Exception:
                        pass
                if status == 200:
                    total_bytes = got

                if hdrs.get("connection", "").lower() == "close" or got < want:
                    try:
                        sock.close()
                    except Exception:
                        pass
                    sock = None

                if got <= 0:
                    break

                f = storage._media.open_append(dst_path) if (not first_chunk) else storage._media.open_write(dst_path)
                try:
                    for p in pieces:
                        f.write(p)
                finally:
                    f.close()

                pieces = None
                written += got
                offset += got
                first_chunk = False
                gc.collect()

                if status == 200 or (total_bytes is not None and offset >= total_bytes):
                    break

            info = storage.inspect_wav(dst_path)
            if not info.get("valid") or written <= 44:
                return False, {"error": "invalid_wav", "bytes": written, "size": info.get("size", 0)}
            return True, {"bytes": written, "duration_s": info.get("duration_s", 0.0)}
        except Exception as e:
            return False, {"error": str(e)}
        finally:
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
        self.cached = storage.load_last_location() or None

        if self._lbs_cls is not None:
            self.has_lbs = True
        else:
            try:
                from quectel import LBS
                self._lbs_cls = LBS
                self.has_lbs = True
            except Exception:
                self.has_lbs = False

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
        glat, glon = gp_geo.wgs84_to_gcj02(lat, lon)
        self.virtual_pos = {
            "lat": round(float(lat), 6),
            "lon": round(float(lon), 6),
            "gcj_lat": glat,
            "gcj_lon": glon,
            "loc_source": "virtual_travel",
            "satellites": 11,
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
        except Exception:
            return None
        if not loc or loc.get("latitude") is None or loc.get("longitude") is None:
            return None
        lat = float(loc["latitude"])
        lon = float(loc["longitude"])
        if abs(lat) < 0.001 and abs(lon) < 0.001:
            return None
        dt = gp_geo.parse_gnss_datetime(loc.get("date", ""), loc.get("utc_time", ""))
        if dt is not None and not gp_clock.is_clock_valid():
            gp_clock.set_rtc_tuple(dt)
        glat, glon = gp_geo.wgs84_to_gcj02(lat, lon)
        rec = {
            "lat": round(lat, 6),
            "lon": round(lon, 6),
            "gcj_lat": glat,
            "gcj_lon": glon,
            "loc_source": "gnss_live",
            "satellites": int(loc.get("satellites", 0) or 0),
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
                lat = float(loc["latitude"])
                lon = float(loc["longitude"])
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
            age = max(0, gp_clock.unix_now() - int(rec.get("ts", gp_clock.unix_now())))
            if rec.get("loc_source") == "gnss_live" and age > 60:
                rec["loc_source"] = "gnss_cached"
            rec["location_age_s"] = age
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

    def __init__(self, cfg, on_cmd_cb=None, net_cls=None, mqtt_factory=None):
        self.cfg = cfg
        self.on_cmd_cb = on_cmd_cb
        self._net_cls = net_cls
        self._mqtt_factory = mqtt_factory
        self._net = None
        self._mqtt = None
        self.net_online = False
        self.mqtt_online = False
        self.active_broker = ""
        self.ip_addr = ""
        self.rsrp = None
        self.sinr = None
        self.csq = None
        self._last_ping_ms = 0
        self._last_reconnect_ms = 0
        self._broker_idx = 0

    def query_cellular(self):
        if self._net_cls is None:
            try:
                from quectel import Network
                self._net_cls = Network
            except Exception:
                self.net_online = True
                self.ip_addr = "127.0.0.1"
                return True
        try:
            if self._net is None:
                self._net = self._net_cls()
                if hasattr(self._net, "init"):
                    try:
                        self._net.init()
                    except Exception:
                        pass
            conn = False
            if hasattr(self._net, "is_connected"):
                conn = bool(self._net.is_connected())
                if not conn and hasattr(self._net, "query_usim") and self._net.query_usim():
                    if hasattr(self._net, "attach"):
                        self._net.attach()
                        conn = bool(self._net.is_connected())
            if hasattr(self._net, "get_ip"):
                ip = str(self._net.get_ip() or "")
                if ip and ip not in ("0.0.0.0", "127.0.0.1"):
                    self.ip_addr = ip
                elif not self.ip_addr:
                    self.ip_addr = ip
            self.net_online = bool(conn or self.mqtt_online or (self.ip_addr and self.ip_addr not in ("0.0.0.0", "127.0.0.1")))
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
            return self.net_online
        except Exception:
            return self.net_online

    def _brokers(self):
        out = []
        p_host = str(self.cfg.get("mqtt_broker", "203.0.113.10")).strip()
        p_port = int(self.cfg.get("mqtt_port", 1883))
        if p_host:
            out.append((p_host, p_port))
        b_host = str(self.cfg.get("mqtt_backup_broker", "broker.emqx.io")).strip()
        b_port = int(self.cfg.get("mqtt_backup_port", 1883))
        if b_host and (b_host, b_port) not in out:
            out.append((b_host, b_port))
        return out

    def _topic(self, suffix):
        pref = str(self.cfg.get("mqtt_topic_prefix", "uniknect/geo_pet")).rstrip("/")
        did = str(self.cfg.get("device_id", "geo_pet_01"))
        return "%s/%s/%s" % (pref, did, suffix)

    def _on_msg(self, topic, msg):
        if self.on_cmd_cb is None:
            return
        try:
            raw = msg.decode("utf-8") if isinstance(msg, (bytes, bytearray)) else str(msg)
            data = json.loads(raw)
            if isinstance(data, dict):
                self.on_cmd_cb(data)
        except Exception as e:
            print("[MQTT] bad cmd:", e)

    def connect(self, force=False):
        now_ms = gp_clock.ticks_ms()
        if (not force) and self.mqtt_online:
            return True
        if (not force) and gp_clock.ticks_diff(now_ms, self._last_reconnect_ms) < 5000:
            return False
        self._last_reconnect_ms = now_ms
        brokers = self._brokers()
        if not brokers:
            return False
        did = str(self.cfg.get("device_id", "geo_pet_01"))
        cid = "gp_%s_%d" % (did[-8:], gp_clock.unix_now() % 10000)

        for i in range(len(brokers)):
            idx = (self._broker_idx + i) % len(brokers)
            host, port = brokers[idx]
            try:
                if self._mqtt is not None:
                    try:
                        self._mqtt.disconnect()
                    except Exception:
                        pass
                if self._mqtt_factory is not None:
                    cli = self._mqtt_factory(cid, host, port)
                else:
                    from umqtt.simple import MQTTClient
                    cli = MQTTClient(cid, host, port=port, keepalive=45)
                cli.set_callback(self._on_msg)
                cli.connect()
                cli.subscribe(self._topic("cmd").encode("utf-8"))
                self._mqtt = cli
                self.mqtt_online = True
                self.active_broker = "%s:%d" % (host, port)
                self._broker_idx = idx
                self._last_ping_ms = gp_clock.ticks_ms()
                return True
            except Exception as e:
                print("[MQTT] Connect fail %s:%d -> %s" % (host, port, e))
                self.mqtt_online = False
                self._mqtt = None
        self._broker_idx = (self._broker_idx + 1) % len(brokers)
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
            self.mqtt_online = False
            self._mqtt = None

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
            self.mqtt_online = False
            self._mqtt = None
            return False
