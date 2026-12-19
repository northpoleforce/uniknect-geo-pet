# 复用设备的 MQTTS 连接，流式收发 2 KiB 语音分片。

import gc
import gp_clock
from gp_comms import binascii

CHUNK_SIZE = 2048


class GeoPetMqttAudioClient:

    def __init__(self, link):
        self.link = link
        self._seq = 0

    def _request(self, action, **fields):
        self._seq += 1
        fields["id"] = "%d-%d" % (gp_clock.unix_now(), self._seq)
        fields["action"] = action
        reply = self.link.request_audio(fields)
        if not reply.get("ok"):
            raise OSError(str(reply.get("error", "audio_request_failed")))
        return reply

    def upload_voice_postcard(self, storage, meta, wav_path):
        gc.collect()
        size = storage.wav_size(wav_path)
        if size <= 44:
            return (False, {"error": "empty_wav", "size": size})
        f = None
        try:
            token = self._request("upload_begin", size=size, meta=meta)["upload_id"]
            sent = 0
            f = storage.open_media_read(wav_path)
            while sent < size:
                data = f.read(min(CHUNK_SIZE, size - sent))
                if not data:
                    raise OSError("wav_eof_early")
                encoded = binascii.b2a_base64(data)
                if isinstance(encoded, bytes):
                    encoded = encoded.decode("ascii")
                encoded = encoded.replace("\r", "").replace("\n", "").strip()
                resp = self._request("upload_chunk", upload_id=token, offset=sent, data=encoded)
                sent += len(data)
                if int(resp.get("offset", -1)) != sent:
                    raise OSError("upload_offset_mismatch")
                data = None
                encoded = None
                gc.collect()
            f.close()
            f = None
            result = self._request("upload_finish", upload_id=token)
            result["uploaded_bytes"] = sent
            return (True, result)
        except Exception as exc:
            return (False, {"error": str(exc)})
        finally:
            if f is not None:
                try:
                    f.close()
                except Exception:
                    pass
            gc.collect()

    def download_visit_wav(self, storage, visit_id, dst_path, range_chunk_bytes=CHUNK_SIZE):
        gc.collect()
        offset = 0
        total = None
        writing = False
        complete = False
        try:
            while total is None or offset < total:
                reply = self._request("download", visit_id=str(visit_id), offset=offset)
                data = binascii.a2b_base64(reply["data"])
                size = int(reply["size"])
                if (
                    int(reply.get("offset", -1)) != offset
                    or not data
                    or len(data) > CHUNK_SIZE
                    or (offset + len(data) > size)
                    or (total is not None and size != total)
                ):
                    raise OSError("invalid_download_chunk")
                if total is None:
                    storage.prepare_download(dst_path, size)
                    writing = True
                total = size
                media = storage._media
                f = media.open_append(dst_path) if offset else media.open_write(dst_path)
                try:
                    if f.write(data) != len(data):
                        raise OSError("short_media_write")
                finally:
                    f.close()
                offset += len(data)
                data = None
                reply = None
                gc.collect()
            info = storage.inspect_wav(dst_path)
            if not info.get("valid") or storage.wav_size(dst_path) != total:
                return (False, {"error": "invalid_wav", "bytes": offset, "size": storage.wav_size(dst_path)})
            complete = True
            return (True, {"bytes": offset, "duration_s": info.get("duration_s", 0.0)})
        except Exception as exc:
            return (False, {"error": str(exc)})
        finally:
            if writing and not complete:
                storage.remove_media(dst_path)
            gc.collect()
