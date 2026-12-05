"""Pure-stdlib MQTT 3.1.1 over TLS client for Anycubic Cloud live telemetry.

Zero external dependencies (no paho-mqtt, no cryptography):
- Uses stdlib `ssl` + `socket` for `mqtts://mqtt-universe.anycubic.com:8883`.
- Implements RSA PKCS#1 v1.5 encryption via Python's built-in `pow(m, e, n)`.
- Receives real-time nozzle/bed current & target temperatures, print progress,
  layer counts, remaining time, and printer state transitions.
"""

from __future__ import annotations

import base64
import hashlib
import json
import os
import socket
import ssl
import struct
import sys
import threading
import time
from typing import Any, Callable, Dict, List, Optional, Tuple

MQTT_HOST = "mqtt-universe.anycubic.com"
MQTT_PORT = 8883
MQTT_KEEPALIVE = 45
MQTT_SUB_TEMPLATE = "anycubic/anycubicCloud/v1/+/public/{machine_type}/{printer_key}/#"
MQTT_SUB_PRINTER_TEMPLATE = "anycubic/anycubicCloud/v1/printer/app/{machine_type}/{printer_key}/#"

# Public RSA-2048 key of Anycubic Cloud MQTT broker (used to encrypt workbench JWT password).
_BROKER_PUB_B64 = (
    "MIIBIjANBgkqhkiG9w0BAQEFAAOCAQ8AMIIBCgKCAQEAn2Kpx1AzT2Df1kf1MImT"
    "dqCgq5JDGdFTMw/Mx4TN6+oYUQyVUcSs8j+EPFlaCja7t9nXoNLrfS26PwdDzJEt"
    "+wVDCdoWvNxuie+0w2Zk8lpRHn76z+waTONO3OLaneWe0xINNMtAqmuV0w2HSoNm"
    "vrLqJ7iO8moNeUO92fHUAnwkrNCtKeWpB80DLdVJBZRUeiL7KKH+7ud343KcfWLp"
    "C5cj9RyZYVCEShwY9/tPN40Jg+jk43JiFbu5ruAMPuUWn5Iy/6ENnyBKk21uYxED"
    "3y/OKNVJyl8+fZMgZriCzIP2YsU52O7nbr2iWytA1a1ZTIyiUPpGYQSYY8PSV7vw"
    "xwIDAQAB"
)


def _parse_rsa_pub_spki(b64_der: str) -> Tuple[int, int, int]:
    """Extract (n, e, key_bytes) from an RSA SubjectPublicKeyInfo DER blob."""
    der = base64.b64decode(b64_der)
    # Locate BIT STRING (0x03) wrapping RSAPublicKey SEQUENCE (0x30)
    idx = der.index(b"\x03\x82\x01\x0f\x00") + 5
    if der[idx] != 0x30:
        raise ValueError("Invalid RSAPublicKey SEQUENCE")
    idx += 4 if der[idx + 1] == 0x82 else 3
    if der[idx] != 0x02:
        raise ValueError("Invalid RSA modulus tag")
    n_len = int.from_bytes(der[idx + 2 : idx + 4], "big")
    n = int.from_bytes(der[idx + 4 : idx + 4 + n_len], "big")
    idx += 4 + n_len
    if der[idx] != 0x02:
        raise ValueError("Invalid RSA exponent tag")
    e_len = der[idx + 1]
    e = int.from_bytes(der[idx + 2 : idx + 2 + e_len], "big")
    return n, e, (n.bit_length() + 7) // 8


_RSA_N, _RSA_E, _RSA_K = _parse_rsa_pub_spki(_BROKER_PUB_B64)


def rsa_pkcs1_v15_encrypt(message: bytes) -> bytes:
    """Encrypt message with Anycubic MQTT broker public key (RSAES-PKCS1-v1_5)."""
    ps_len = _RSA_K - len(message) - 3
    if ps_len < 8:
        raise ValueError("Message too long for RSA-2048 PKCS#1 v1.5")
    ps = bytearray()
    while len(ps) < ps_len:
        chunk = os.urandom(ps_len - len(ps) + 8)
        for b in chunk:
            if b != 0:
                ps.append(b)
                if len(ps) == ps_len:
                    break
    em = b"\x00\x02" + bytes(ps) + b"\x00" + message
    ct = pow(int.from_bytes(em, "big"), _RSA_E, _RSA_N)
    return ct.to_bytes(_RSA_K, "big")


def build_mqtt_credentials(
    token: str, email: str, prefix: str = "web", suffix: str = ""
) -> Tuple[str, str, str]:
    """Return (client_id, username, password) for mqtt-universe.anycubic.com."""
    tok_bytes = token.encode("utf-8")
    m = hashlib.md5(tok_bytes).hexdigest()
    enc = base64.b64encode(rsa_pkcs1_v15_encrypt(tok_bytes)).decode("ascii")
    client_id = f"{prefix}_{m}_{suffix}" if suffix else f"{prefix}_{m}"
    md5b = hashlib.md5(f"{client_id}{enc}{client_id}".encode("utf-8")).hexdigest()
    username = f"user|{prefix}|{email}|{md5b}"
    return client_id, username, enc


def _encode_str(s: str) -> bytes:
    b = s.encode("utf-8")
    return struct.pack("!H", len(b)) + b


def _encode_remaining_length(n: int) -> bytes:
    out = bytearray()
    while True:
        digit = n % 128
        n //= 128
        if n > 0:
            digit |= 0x80
        out.append(digit)
        if n == 0:
            break
    return bytes(out)


def _build_connect_packet(
    client_id: str, username: str, password: str, keepalive: int = MQTT_KEEPALIVE
) -> bytes:
    # Protocol Name "MQTT", Level 4 (3.1.1), Flags 0xC2 (user+pass+clean_session)
    var_hdr = _encode_str("MQTT") + struct.pack("!BBH", 4, 0xC2, keepalive)
    payload = _encode_str(client_id) + _encode_str(username) + _encode_str(password)
    body = var_hdr + payload
    return bytes([0x10]) + _encode_remaining_length(len(body)) + body


def _build_subscribe_packet(packet_id: int, topics: List[str]) -> bytes:
    var_hdr = struct.pack("!H", packet_id & 0xFFFF)
    payload = b"".join(_encode_str(t) + b"\x00" for t in topics)
    body = var_hdr + payload
    return bytes([0x82]) + _encode_remaining_length(len(body)) + body


def _recv_exact(sock: socket.socket, n: int) -> bytes:
    buf = bytearray()
    while len(buf) < n:
        chunk = sock.recv(n - len(buf))
        if not chunk:
            raise ConnectionError("MQTT socket closed")
        buf.extend(chunk)
    return bytes(buf)


def _read_packet(sock: socket.socket) -> Tuple[int, bytes]:
    first = _recv_exact(sock, 1)[0]
    mult = 1
    rem_len = 0
    while True:
        b = _recv_exact(sock, 1)[0]
        rem_len += (b & 0x7F) * mult
        if (b & 0x80) == 0:
            break
        mult *= 128
        if mult > 128 * 128 * 128:
            raise ValueError("Malformed MQTT remaining length")
    payload = _recv_exact(sock, rem_len) if rem_len > 0 else b""
    return first, payload


def _normalize_box_id(val: Any) -> Any:
    try:
        return int(val)
    except (ValueError, TypeError):
        return val


def merge_multi_color_box(
    existing: List[Dict[str, Any]], updates: List[Dict[str, Any]]
) -> List[Dict[str, Any]]:
    """Merge partial MQTT multiColorBox updates into an existing box list by box id."""
    merged: List[Dict[str, Any]] = []
    for box in existing:
        if isinstance(box, dict):
            copy = dict(box)
            if isinstance(copy.get("drying_status"), dict):
                copy["drying_status"] = dict(copy["drying_status"])
            merged.append(copy)

    for upd in updates:
        if not isinstance(upd, dict):
            continue
        upd_id = _normalize_box_id(upd.get("id", 0))
        target: Optional[Dict[str, Any]] = None
        for box in merged:
            if _normalize_box_id(box.get("id", 0)) == upd_id:
                target = box
                break
        if target is None:
            new_box = dict(upd)
            if isinstance(new_box.get("drying_status"), dict):
                new_box["drying_status"] = dict(new_box["drying_status"])
            merged.append(new_box)
        else:
            for k, v in upd.items():
                if k == "drying_status" and isinstance(v, dict):
                    cur_ds = target.get("drying_status")
                    merged_ds = dict(cur_ds) if isinstance(cur_ds, dict) else {}
                    merged_ds.update(v)
                    target["drying_status"] = merged_ds
                elif v is not None:
                    target[k] = v
    return merged


def parse_mqtt_telemetry(payload_dict: Dict[str, Any]) -> Dict[str, Any]:
    """Extract normalized telemetry patch fields from an Anycubic Cloud MQTT JSON event."""
    patch: Dict[str, Any] = {}
    if not isinstance(payload_dict, dict):
        return patch

    data = payload_dict.get("data")
    if isinstance(data, str) and data.startswith("{"):
        try:
            data = json.loads(data)
        except ValueError:
            data = {}
    if not isinstance(data, dict):
        data = {}

    temp_obj = data.get("temp") if isinstance(data.get("temp"), dict) else data
    for src, dst in (
        ("curr_nozzle_temp", "nozzle_temp"),
        ("target_nozzle_temp", "target_nozzle_temp"),
        ("curr_hotbed_temp", "bed_temp"),
        ("target_hotbed_temp", "target_bed_temp"),
    ):
        val = temp_obj.get(src)
        if val is not None and val != "":
            try:
                patch[dst] = float(val)
            except (ValueError, TypeError):
                pass

    curr_chamber_raw = temp_obj.get("curr_chamber_temp")
    if curr_chamber_raw is None or curr_chamber_raw == "":
        curr_chamber_raw = temp_obj.get("curr_box_temp")
    if curr_chamber_raw is not None and curr_chamber_raw != "":
        try:
            cv = float(curr_chamber_raw)
            # Unsensored printers (e.g. Kobra S1 non-Max) report 0; treat <= 0 as no sensor.
            if cv > 0:
                patch["chamber_temp"] = cv
        except (ValueError, TypeError):
            pass

    target_chamber_raw = temp_obj.get("target_chamber_temp")
    if target_chamber_raw is None or target_chamber_raw == "":
        target_chamber_raw = temp_obj.get("target_box_temp")
    if target_chamber_raw is not None and target_chamber_raw != "":
        try:
            tv_ch = float(target_chamber_raw)
            if tv_ch > 0 or "chamber_temp" in patch:
                patch["target_chamber_temp"] = tv_ch
        except (ValueError, TypeError):
            pass

    msg_type = str(payload_dict.get("type") or "").lower().strip()
    action_str = str(payload_dict.get("action") or "").lower().strip()
    state_str = str(payload_dict.get("state") or data.get("state") or "").lower().strip()
    if msg_type in ("print", "status", "info", ""):
        if state_str in ("free", "idle", "finished", "stop", "stopped"):
            patch["status"] = "idle"
        elif state_str in ("downloading", "download", "receiving"):
            patch["status"] = "downloading"
        elif state_str in ("printing", "running", "heating", "leveling"):
            patch["status"] = "printing"
        elif state_str in ("pause", "paused"):
            patch["status"] = "paused"

    if data.get("fan_speed_pct") is not None:
        try:
            fv = int(float(data["fan_speed_pct"]))
            if 0 <= fv <= 100:
                patch["fan_speed_pct"] = fv
        except (ValueError, TypeError):
            pass

    if data.get("aux_fan_speed_pct") is not None and data.get("aux_fan_speed_pct") != "":
        try:
            afv = int(float(data["aux_fan_speed_pct"]))
            if 0 <= afv <= 100:
                patch["aux_fan_pct"] = afv
        except (ValueError, TypeError):
            pass

    for box_fan_key in ("box_fan_level", "chamber_fan_speed_pct"):
        bf_raw = data.get(box_fan_key)
        if bf_raw is not None and bf_raw != "":
            try:
                bfv = int(float(bf_raw))
                if 0 <= bfv <= 100:
                    patch["chamber_fan_pct"] = bfv
                    break
            except (ValueError, TypeError):
                pass

    if msg_type == "light" and state_str not in ("fail", "failed", "error"):
        light_entry: Optional[Dict[str, Any]] = None
        lights = data.get("lights")
        if isinstance(lights, list):
            valid_lights = [x for x in lights if isinstance(x, dict) and "status" in x]
            if valid_lights:
                light_entry = next(
                    (x for x in valid_lights if x.get("type") == 2),
                    valid_lights[0],
                )
        elif "status" in data:
            light_entry = data
        if light_entry is not None:
            try:
                patch["light_on"] = bool(int(float(light_entry["status"])))
                patch["has_light"] = True
            except (ValueError, TypeError):
                pass
            if light_entry.get("type") is not None:
                try:
                    patch["light_type"] = int(light_entry["type"])
                except (ValueError, TypeError):
                    pass

    if msg_type == "multicolorbox" and state_str not in ("fail", "failed", "error"):
        raw_mcb = data.get("multi_color_box")
        boxes: List[Dict[str, Any]] = []
        if isinstance(raw_mcb, list):
            boxes = [dict(b) for b in raw_mcb if isinstance(b, dict)]
        elif isinstance(raw_mcb, dict):
            boxes = [dict(raw_mcb)]

        if action_str == "getinfo" and boxes:
            patch["multi_color_box"] = boxes
        elif action_str in ("autoupdatedrystatus", "setdry", "setinfo", "refresh") and boxes:
            patch["multi_color_box_updates"] = boxes
        elif action_str == "autoupdateinfo":
            if boxes:
                patch["multi_color_box_updates"] = boxes
            elif data.get("id") is not None and "loaded_slot" in data:
                patch["multi_color_box_updates"] = [
                    {"id": data["id"], "loaded_slot": data["loaded_slot"]}
                ]

    if data.get("progress") is not None:
        try:
            patch["progress"] = max(0, min(100, int(float(data["progress"]))))
        except (ValueError, TypeError):
            pass
    for layer_key in ("curr_layer", "current_layer"):
        if data.get(layer_key) is not None:
            try:
                lv = int(float(data[layer_key]))
                if lv > 0 or patch.get("status") == "idle":
                    patch["current_layer"] = lv
            except (ValueError, TypeError):
                pass
    for total_key in ("total_layers", "total_layer"):
        if data.get(total_key) is not None:
            try:
                tv = int(float(data[total_key]))
                if tv > 0 or patch.get("status") == "idle":
                    patch["total_layers"] = tv
            except (ValueError, TypeError):
                pass
    if data.get("remain_time") is not None:
        try:
            rv = int(float(data["remain_time"]))
            if rv >= 0:
                patch["remaining_time_min"] = rv
        except (ValueError, TypeError):
            pass
    fname = data.get("filename") or data.get("gcode_name")
    if isinstance(fname, str) and fname.strip():
        fn = fname.strip()
        if not fn.lower().endswith(".gcode"):
            fn = f"{fn}.gcode"
        patch["current_file"] = fn

    if patch:
        patch["online"] = True

    return patch


def parse_mqtt_file_list(payload: Dict[str, Any]) -> Optional[Tuple[str, List[Dict[str, Any]]]]:
    """Extract (source, records) from an Anycubic MQTT file/listLocal or file/listUdisk message."""
    if not isinstance(payload, dict) or payload.get("type") != "file":
        return None
    action = str(payload.get("action") or "")
    if action == "listLocal":
        source = "local"
    elif action == "listUdisk":
        source = "udisk"
    else:
        return None
    data = payload.get("data")
    if not isinstance(data, dict):
        return (source, [])
    raw_records = data.get("records")
    if not isinstance(raw_records, list):
        return (source, [])
    records: List[Dict[str, Any]] = []
    for item in raw_records:
        if not isinstance(item, dict):
            continue
        fname = str(item.get("filename") or "").strip()
        if not fname:
            continue
        try:
            size_val = int(item.get("size") or 0)
        except (ValueError, TypeError):
            size_val = 0
        try:
            ts_val = int(item.get("timestamp") or 0)
        except (ValueError, TypeError):
            ts_val = 0
        records.append(
            {
                "filename": fname,
                "is_dir": bool(item.get("is_dir", False)),
                "size": max(0, size_val),
                "timestamp": max(0, ts_val),
            }
        )
    return (source, records)


class AnycubicMqttWatcher:
    """Background daemon that streams live Anycubic Cloud MQTT telemetry for printers."""

    def __init__(
        self,
        on_telemetry: Callable[[int, Dict[str, Any]], None],
        on_file_list: Optional[Callable[[int, str, List[Dict[str, Any]]], None]] = None,
    ) -> None:
        self._on_telemetry = on_telemetry
        self._on_file_list = on_file_list
        self._stop = threading.Event()
        self._thread: Optional[threading.Thread] = None
        self._lock = threading.Lock()
        self._token = ""
        self._email = ""
        # List of (printer_id, machine_type, printer_key)
        self._targets: List[Tuple[int, str, str]] = []
        self._sock: Optional[socket.socket] = None
        self._connected = threading.Event()
        self._session_suffix = os.urandom(3).hex()

    @property
    def is_connected(self) -> bool:
        return self._connected.is_set()

    @property
    def subscribed_printer_ids(self) -> List[int]:
        with self._lock:
            return [pid for pid, _mt, _key in self._targets]

    def wait_connected(self, timeout: float = 3.0) -> bool:
        return self._connected.wait(timeout=timeout)

    def set_printers(self, targets: List[Tuple[int, str, str]]) -> None:
        """Update subscribed printer targets over the existing single MQTT connection."""
        with self._lock:
            token = self._token
            email = self._email
        self.configure(token=token, email=email, targets=targets)

    def configure(
        self,
        token: str,
        email: str,
        targets: List[Tuple[int, str, str]],
    ) -> None:
        deduped: List[Tuple[int, str, str]] = []
        seen_keys: set[Tuple[int, str, str]] = set()
        for item in targets:
            t = (int(item[0]), str(item[1] or "").strip(), str(item[2] or "").strip())
            if t[1] and t[2] and t not in seen_keys:
                seen_keys.add(t)
                deduped.append(t)
        with self._lock:
            changed = (
                token != self._token
                or email != self._email
                or sorted(deduped) != sorted(self._targets)
            )
            self._token = token
            self._email = email
            self._targets = deduped
            sock = self._sock if changed else None
        if sock is not None:
            try:
                sock.close()
            except OSError:
                pass
        if token and deduped and (self._thread is None or not self._thread.is_alive()):
            self._stop.clear()
            self._thread = threading.Thread(target=self._run, daemon=True)
            self._thread.start()

    def stop(self) -> None:
        self._stop.set()
        with self._lock:
            sock = self._sock
        if sock is not None:
            try:
                sock.close()
            except OSError:
                pass

    def _run(self) -> None:
        backoff = 2.0
        pkt_id = 1
        last_err_text = ""
        last_err_time = 0.0
        while not self._stop.is_set():
            with self._lock:
                token = self._token
                email = self._email
                targets = list(self._targets)
            if not token or not targets:
                self._stop.wait(2.0)
                continue

            key_to_pid = {key: pid for pid, _mt, key in targets if key}
            topics: List[str] = []
            for _pid, mt, key in targets:
                if mt and key:
                    topics.append(MQTT_SUB_TEMPLATE.format(machine_type=mt, printer_key=key))
                    topics.append(MQTT_SUB_PRINTER_TEMPLATE.format(machine_type=mt, printer_key=key))
            if not topics:
                self._stop.wait(5.0)
                continue

            sock: Optional[socket.socket] = None
            connected_at = 0.0
            try:
                cid, uname, pwd = build_mqtt_credentials(
                    token, email, prefix="slicer", suffix=self._session_suffix
                )
                # Use bare SSLContext (NOT create_default_context) so OrcaSlicer's
                # audit sandbox never blocks on reading OS CA files via open().
                # Also allow @SECLEVEL=0 for OpenSSL 3.x (embedded in OrcaSlicer),
                # because mqtt-universe.anycubic.com uses a legacy cert/sig that
                # OpenSSL 3 rejects with SSLV3_ALERT_HANDSHAKE_FAILURE at default SECLEVEL.
                ctx = ssl.SSLContext(ssl.PROTOCOL_TLS_CLIENT)
                try:
                    ctx.set_ciphers("ALL:@SECLEVEL=0")
                except ssl.SSLError:
                    pass
                ctx.check_hostname = False
                ctx.verify_mode = ssl.CERT_NONE
                raw = socket.create_connection((MQTT_HOST, MQTT_PORT), timeout=10.0)
                sock = ctx.wrap_socket(raw, server_hostname=MQTT_HOST)
                sock.settimeout(10.0)
                with self._lock:
                    self._sock = sock

                sock.sendall(_build_connect_packet(cid, uname, pwd, MQTT_KEEPALIVE))
                hdr, body = _read_packet(sock)
                if (hdr >> 4) != 2 or len(body) < 2 or body[1] != 0:
                    raise ConnectionError(f"MQTT CONNACK rejected: rc={body[1] if len(body)>=2 else '?'}")

                pkt_id = (pkt_id % 65000) + 1
                sock.sendall(_build_subscribe_packet(pkt_id, topics))
                self._connected.set()
                connected_at = time.monotonic()
                last_ping = connected_at
                sock.settimeout(5.0)

                while not self._stop.is_set():
                    now_m = time.monotonic()
                    if connected_at and (now_m - connected_at) >= 15.0:
                        backoff = 2.0
                    if now_m - last_ping >= MQTT_KEEPALIVE - 5:
                        sock.sendall(b"\xC0\x00")  # PINGREQ
                        last_ping = now_m
                    try:
                        hdr, body = _read_packet(sock)
                    except socket.timeout:
                        continue

                    ptype = hdr >> 4
                    if ptype == 3:  # PUBLISH
                        if len(body) < 2:
                            continue
                        tlen = struct.unpack("!H", body[:2])[0]
                        topic = body[2 : 2 + tlen].decode("utf-8", errors="ignore")
                        qos = (hdr >> 1) & 0x03
                        pos = 2 + tlen + (2 if qos > 0 else 0)
                        msg_bytes = body[pos:]
                        matched_pid = None
                        for pkey, pid in key_to_pid.items():
                            if f"/{pkey}/" in topic:
                                matched_pid = pid
                                break
                        if matched_pid is not None and msg_bytes:
                            try:
                                parsed = json.loads(msg_bytes.decode("utf-8", errors="ignore"))
                                file_res = parse_mqtt_file_list(parsed)
                                if file_res is not None and self._on_file_list is not None:
                                    self._on_file_list(matched_pid, file_res[0], file_res[1])
                                patch = parse_mqtt_telemetry(parsed)
                                if patch:
                                    self._on_telemetry(matched_pid, patch)
                            except Exception:
                                pass
            except Exception as exc:
                if not self._stop.is_set():
                    err_text = repr(exc)
                    now_e = time.monotonic()
                    if err_text != last_err_text or (now_e - last_err_time) >= 60.0:
                        print(f"[OrcaCubic] MQTT loop error: {err_text}", file=sys.stderr, flush=True)
                        last_err_text = err_text
                        last_err_time = now_e
            finally:
                self._connected.clear()
                with self._lock:
                    if self._sock is sock:
                        self._sock = None
                if sock is not None:
                    try:
                        sock.close()
                    except OSError:
                        pass

            if not self._stop.is_set():
                self._stop.wait(backoff)
                backoff = min(60.0, backoff * 2.0)


AnycubicMqttClient = AnycubicMqttWatcher
