"""2 KiB request/reply audio transport for a device-scoped local MQTT bridge."""

import base64
import json
import os
import threading
import time
import uuid

from geo_pet_engine import sanitize_filename_token


class MqttAudioTransfer:
    CHUNK_SIZE = 2048
    MAX_FILE = 256 * 1024
    TTL = 120

    def __init__(self, store, devices, on_upload=None):
        self.store = store
        self.on_upload = on_upload
        self.devices = frozenset(d for d in devices if d and d == sanitize_filename_token(d, fallback=""))
        self._uploads = {}
        self._last = {}
        self._lock = threading.Lock()

    def handle(self, device, payload):
        """One pending upload and one cached response per allowed device.

        The board has at most one outstanding request and retransmits it with
        the same ID on timeout, including upload_finish. Never create a second
        postcard or append bytes twice when a response was lost.
        """
        if device not in self.devices or len(payload) > 8192:
            return None
        try:
            msg = json.loads(payload)
            if not isinstance(msg, dict):
                return None
            rid = msg.get("id")
            if not isinstance(rid, str) or not 1 <= len(rid) <= 64:
                return None
        except (TypeError, ValueError):
            return None
        with self._lock:
            now = time.monotonic()
            for table in (self._uploads, self._last):
                for key in list(table):
                    if table[key]["expires"] <= now:
                        del table[key]
            prev = self._last.get(device)
            if prev and prev["id"] == rid:
                if payload == prev["payload"]:
                    return prev["reply"]
                return {"id": rid, "ok": False, "error": "request_id_conflict"}
            try:
                result = self._dispatch(device, msg, now)
                reply = {"id": rid, "ok": True, **result}
            except (ValueError, TypeError, KeyError, OverflowError):
                reply = {"id": rid, "ok": False, "error": "invalid_audio_request"}
            except Exception:
                reply = {"id": rid, "ok": False, "error": "audio_transfer_failed"}
            self._last[device] = dict(id=rid, payload=payload, reply=reply, expires=now + self.TTL)
            return reply

    def _dispatch(self, device, msg, now):
        action = msg["action"]
        if action == "download":
            vid = str(msg["visit_id"])
            visit = self.store.get_visit(vid)
            if not visit or device not in (visit["from_pet_id"], visit["to_pet_id"]):
                raise ValueError("visit unavailable")
            path = self.store.get_visit_audio_path(vid)
            size = os.path.getsize(path)
            offset = int(msg["offset"])
            if not 0 <= offset < size <= self.MAX_FILE:
                raise ValueError("invalid offset")
            with open(path, "rb") as f:
                f.seek(offset)
                raw = f.read(self.CHUNK_SIZE)
            return dict(offset=offset, size=size, data=base64.b64encode(raw).decode("ascii"))
        if action == "upload_begin":
            size = int(msg["size"])
            if not 44 < size <= self.MAX_FILE or not isinstance(msg["meta"], dict):
                raise ValueError("invalid upload")
            meta = dict(msg["meta"])
            meta["from_pet_id"] = device
            meta.pop("visit_id", None)
            uid = uuid.uuid4().hex
            self._uploads[device] = dict(
                uid=uid,
                meta=meta,
                size=size,
                data=bytearray(),
                expires=now + self.TTL,
            )
            return dict(upload_id=uid)
        current = self._uploads.get(device)
        if not current or current["uid"] != msg["upload_id"]:
            raise ValueError("unknown transfer")
        raw = current["data"]
        if action == "upload_chunk":
            chunk = base64.b64decode(msg["data"], validate=True)
            if (
                int(msg["offset"]) != len(raw)
                or not 0 < len(chunk) <= self.CHUNK_SIZE
                or len(raw) + len(chunk) > current["size"]
            ):
                raise ValueError("bad chunk")
            raw.extend(chunk)
            current["expires"] = now + self.TTL
            return dict(offset=len(raw))
        if action != "upload_finish" or len(raw) != current["size"]:
            raise ValueError("incomplete upload")
        visit = self.store.create_visit(current["meta"], wav_bytes=bytes(raw), is_demo=False)
        del self._uploads[device]
        notified = False
        target = visit["to_pet_id"]
        if (self.on_upload and target in self.devices and target != device
                and current["meta"].get("push_to_device", True)):
            # The committed postcard remains available for manual playback if
            # delivery fails. A retry of upload_finish only returns this reply.
            try:
                notified = bool(self.on_upload(visit))
            except (ConnectionError, OSError):
                notified = False
        return dict(visit_id=visit["visit_id"], uploaded_bytes=len(raw), notified=notified)
