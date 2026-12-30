"""Stdlib-only Anycubic Cloud REST API client for Anycubic FDM printers (Kobra 2/3/S1/X)."""

from __future__ import annotations

import http.client
import json
import os
import ssl
import sys
import time
import urllib.error
import urllib.parse
import urllib.request
from dataclasses import dataclass, field
from pathlib import Path
from typing import Any, Callable, Dict, List, Optional

from .auth import (
    PUBLIC_API_ROOT,
    AnycubicAuth,
    AnycubicAuthError,
    AnycubicError,
    AnycubicTokenExpiredError,
    AnycubicUploadError,
)
from .ca_bundle import BUNDLED_ROOT_CAS_PEM

ProgressCallback = Callable[[int, str], None]
CancelCallback = Callable[[], bool]

# Endpoints verified against WaresWichall/hass-anycubic_cloud
EP_USER_INFO = "/user/profile/userInfo"
EP_GET_PRINTERS = "/work/printer/getPrinters"
EP_PRINTER_INFO = "/v2/printer/info"
EP_GET_PROJECTS = "/work/project/getProjects"
EP_USER_STORE = "/work/index/getUserStore"
EP_USER_FILES = "/work/index/files"
EP_DELETE_CLOUD_FILE = "/work/index/delFiles"
EP_GCODE_INFO_FDM = "/work/gcode/infoFdm"
EP_LOCK_STORAGE = "/v2/cloud_storage/lockStorageSpace"
EP_UNLOCK_STORAGE = "/v2/cloud_storage/unlockStorageSpace"
EP_NEW_UPLOAD_FILE = "/v2/profile/newUploadFile"
EP_SEND_ORDER = "/work/operation/sendOrder"

ORDER_ID_START_PRINT = 1
ORDER_ID_PAUSE_PRINT = 2
ORDER_ID_RESUME_PRINT = 3
ORDER_ID_STOP_PRINT = 4
ORDER_ID_PRINT_SETTINGS = 6
ORDER_ID_LIST_UDISK = 101
ORDER_ID_DELETE_UDISK = 102
ORDER_ID_LIST_LOCAL = 103
ORDER_ID_DELETE_LOCAL = 104
ORDER_ID_ACE_GET_INFO = 1206
ORDER_ID_ACE_DRY = 1207
ORDER_ID_ACE_SET_SLOT = 1211
ORDER_ID_SET_TEMPERATURE = 1216
ORDER_ID_SET_FAN_SPEED = 1221
ORDER_ID_LIGHT_QUERY = 1232
ORDER_ID_LIGHT_CONTROL = 1233

# Anycubic Cloud printer type_function_ids capability flags
TYPE_FUNC_AI_DETECTION = 36
TYPE_FUNC_AUTO_LEVELER = 37
TYPE_FUNC_VIBRATION_COMPENSATION = 38
TYPE_FUNC_TIME_LAPSE = 39
TYPE_FUNC_VIDEO_LIGHT = 40
TYPE_FUNC_BOX_LIGHT = 41
TYPE_FUNC_MULTI_COLOR_BOX = 2006

# HTTP / API codes that indicate expired or invalid session token
AUTH_ERROR_CODES = {401, 403, 10001, 10002, 10003, 20001}


@dataclass
class PrinterSummary:
    printer_id: int
    name: str
    model: str
    online: bool
    status: str
    progress: int = 0
    current_file: str = ""
    raw_state: str = ""
    nozzle_temp: Optional[float] = None
    bed_temp: Optional[float] = None
    target_nozzle_temp: Optional[float] = None
    target_bed_temp: Optional[float] = None
    remaining_time_min: int = 0
    current_layer: int = 0
    total_layers: int = 0
    project_id: int = 0
    firmware_version: str = ""
    printer_key: str = ""
    machine_type: str = ""
    total_print_time: str = ""
    material_used: str = ""
    print_count: int = 0
    img_url: str = ""
    type_function_ids: List[int] = field(default_factory=list)
    multi_color_box: List[Dict[str, Any]] = field(default_factory=list)
    chamber_temp: Optional[float] = None
    target_chamber_temp: Optional[float] = None
    light_on: Optional[bool] = None
    light_type: Optional[int] = None
    has_light: bool = False
    aux_fan_pct: Optional[int] = None
    chamber_fan_pct: Optional[int] = None

    def to_dict(self) -> Dict[str, Any]:
        return {
            "printer_id": self.printer_id,
            "name": self.name,
            "model": self.model,
            "online": self.online,
            "status": self.status,
            "progress": self.progress,
            "current_file": self.current_file,
            "raw_state": self.raw_state,
            "nozzle_temp": self.nozzle_temp,
            "bed_temp": self.bed_temp,
            "target_nozzle_temp": self.target_nozzle_temp,
            "target_bed_temp": self.target_bed_temp,
            "remaining_time_min": self.remaining_time_min,
            "current_layer": self.current_layer,
            "total_layers": self.total_layers,
            "project_id": self.project_id,
            "firmware_version": self.firmware_version,
            "printer_key": self.printer_key,
            "machine_type": self.machine_type,
            "total_print_time": self.total_print_time,
            "material_used": self.material_used,
            "print_count": self.print_count,
            "img_url": self.img_url,
            "type_function_ids": list(self.type_function_ids),
            "multi_color_box": list(self.multi_color_box),
            "chamber_temp": self.chamber_temp,
            "target_chamber_temp": self.target_chamber_temp,
            "light_on": self.light_on,
            "light_type": self.light_type,
            "has_light": self.has_light,
            "aux_fan_pct": self.aux_fan_pct,
            "chamber_fan_pct": self.chamber_fan_pct,
        }


@dataclass
class CloudFileSummary:
    file_id: int
    gcode_id: int
    name: str
    size_bytes: int
    created_at: str = ""
    url: str = ""
    thumbnail: str = ""

    def to_dict(self) -> Dict[str, Any]:
        return {
            "file_id": self.file_id,
            "gcode_id": self.gcode_id,
            "name": self.name,
            "size_bytes": self.size_bytes,
            "size_mb": round(self.size_bytes / (1024 * 1024), 2),
            "created_at": self.created_at,
            "url": self.url,
            "thumbnail": self.thumbnail,
        }


def _to_int(val: Any, default: int = 0) -> int:
    if val is None or val == "":
        return default
    try:
        return int(float(val))
    except (ValueError, TypeError):
        return default


def _to_opt_int(val: Any) -> Optional[int]:
    if val is None or val == "" or isinstance(val, bool):
        return None
    try:
        return int(float(val))
    except (ValueError, TypeError):
        return None


def _normalize_rgb(raw: Any) -> List[int]:
    if isinstance(raw, (list, tuple)) and len(raw) >= 3:
        try:
            return [max(0, min(255, int(raw[0]))), max(0, min(255, int(raw[1]))), max(0, min(255, int(raw[2])))]
        except (ValueError, TypeError):
            pass
    return [0, 0, 0]


def _normalize_box_id(val: Any) -> Any:
    try:
        return int(val)
    except (ValueError, TypeError):
        return val


def merge_multi_color_box(
    existing: Optional[List[Dict[str, Any]]],
    updates: Optional[List[Dict[str, Any]]],
) -> List[Dict[str, Any]]:
    """Merge multi_color_box lists by box id without dropping secondary ACE units.

    Anycubic Cloud's /v2/printer/info only returns the first ACE unit on dual-ACE
    setups (e.g. Kobra 3 Max V2 / Kobra 4 with 2x ACE 2 Pro), whereas
    /work/printer/getPrinters returns every connected unit. Merging preserves all
    units while applying fresher per-box updates (slots, drying_status, temp).
    """
    merged: List[Dict[str, Any]] = []
    for box in existing or []:
        if isinstance(box, dict):
            copy = dict(box)
            if isinstance(copy.get("drying_status"), dict):
                copy["drying_status"] = dict(copy["drying_status"])
            merged.append(copy)

    for upd in updates or []:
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
                elif k == "slots" and isinstance(v, list) and not v and target.get("slots"):
                    continue
                elif v is not None:
                    target[k] = v

    if len(merged) > 1:
        def _sort_key(item_pair: tuple[int, Dict[str, Any]]) -> tuple[int, int]:
            idx, box = item_pair
            bid = _normalize_box_id(box.get("id", idx))
            if isinstance(bid, int):
                return (0, bid)
            return (1, idx)

        merged = [box for _, box in sorted(enumerate(merged), key=_sort_key)]

    return merged


def _is_slot_loaded(slot: Dict[str, Any]) -> bool:
    """Return True if an ACE / Kobra X rack slot physically holds a spool."""
    mat_raw = str(slot.get("type") or slot.get("material_type") or "").strip()
    if not mat_raw:
        return False
    edit_status = _to_opt_int(slot.get("edit_status"))
    if edit_status == 2:
        return False
    slot_status = _to_opt_int(slot.get("status"))
    if slot_status is not None and slot_status != 5:
        return False
    return True


def build_ams_box_mapping(
    paint_info: List[Dict[str, Any]],
    multi_color_box: List[Dict[str, Any]],
) -> List[Dict[str, Any]]:
    """Auto-match G-code paint_info filament entries to loaded ACE Pro slots."""
    if not paint_info or not multi_color_box:
        return []

    has_external_ace = any(
        _to_int(b.get("id"), i) >= 0
        for i, b in enumerate(multi_color_box)
        if isinstance(b, dict)
    )

    ace_slots: List[Dict[str, Any]] = []
    for box_idx, box in enumerate(multi_color_box):
        if not isinstance(box, dict):
            continue
        box_id = _to_int(box.get("id"), box_idx)
        slots = box.get("slots")
        if not isinstance(slots, list):
            continue
        for s_idx, slot in enumerate(slots):
            if not isinstance(slot, dict):
                continue
            if not _is_slot_loaded(slot):
                continue
            mat_raw = str(slot.get("type") or slot.get("material_type") or "").strip()
            slot_index = _to_int(slot.get("index"), s_idx)
            if box_id < 0 and has_external_ace and slot_index == 3:
                continue
            wire_ams_index = (
                slot_index
                if (box_id < 0 and not has_external_ace)
                else (box_id * 4 + slot_index)
            )
            ace_slots.append(
                {
                    "ams_index": wire_ams_index,
                    "mat": mat_raw.upper(),
                    "color": _normalize_rgb(slot.get("color")),
                }
            )

    if not ace_slots:
        return []

    used_ams_indices: set[int] = set()
    mappings: List[Dict[str, Any]] = []
    for entry in paint_info:
        if not isinstance(entry, dict):
            continue
        paint_index = _to_int(entry.get("paint_index"), 0)
        p_mat = str(entry.get("material_type") or "PLA").strip() or "PLA"
        p_mat_u = p_mat.upper()
        p_color = _normalize_rgb(entry.get("paint_color"))
        filament_used = float(entry.get("filament_used") or 0.0)

        def _score(slot_item: Dict[str, Any]) -> tuple[int, int, int, int]:
            s_mat = slot_item["mat"]
            if s_mat == p_mat_u:
                mat_rank = 0
            elif p_mat_u in s_mat or s_mat in p_mat_u:
                mat_rank = 1
            else:
                mat_rank = 2
            reused_rank = 1 if slot_item["ams_index"] in used_ams_indices else 0
            sc = slot_item["color"]
            dist = (
                (sc[0] - p_color[0]) ** 2
                + (sc[1] - p_color[1]) ** 2
                + (sc[2] - p_color[2]) ** 2
            )
            return (mat_rank, reused_rank, dist, slot_item["ams_index"])

        best = min(ace_slots, key=_score)
        used_ams_indices.add(best["ams_index"])
        mappings.append(
            {
                "paint_index": paint_index,
                "ams_index": best["ams_index"],
                "material_type": p_mat,
                "paint_color": p_color,
                "ams_color": list(best["color"]),
                "filament_used": filament_used,
            }
        )
    return mappings


def _to_float(val: Any) -> Optional[float]:
    if val is None or val == "":
        return None
    try:
        return float(val)
    except (ValueError, TypeError):
        return None


def _normalize_printer(raw: Dict[str, Any]) -> PrinterSummary:
    pid = int(raw.get("id") or raw.get("printer_id") or 0)
    name = str(raw.get("name") or raw.get("printer_name") or f"Printer #{pid}")
    model = str(
        raw.get("model")
        or raw.get("machine_name")
        or raw.get("machine_type_name")
        or ""
    )

    device_status = raw.get("device_status")
    is_printing = raw.get("is_printing")
    online = bool(
        device_status == 1
        or str(device_status).lower() in ("1", "online", "true")
        or raw.get("online") is True
    )

    raw_state = str(raw.get("status") or raw.get("state") or "")
    progress = 0
    current_file = ""
    remaining_time_min = 0
    current_layer = 0
    total_layers = 0
    project_id = 0

    project = raw.get("project")
    proj_settings: Dict[str, Any] = {}
    if isinstance(project, dict):
        raw_settings = project.get("settings")
        if isinstance(raw_settings, dict):
            proj_settings = raw_settings
        elif isinstance(raw_settings, str) and raw_settings.strip().startswith("{"):
            try:
                parsed_s = json.loads(raw_settings)
                if isinstance(parsed_s, dict):
                    proj_settings = parsed_s
            except ValueError:
                pass
        progress = _to_int(project.get("progress"), 0)
        current_file = str(project.get("gcode_name") or project.get("name") or "").strip()
        if current_file and not current_file.lower().endswith(".gcode"):
            current_file = f"{current_file}.gcode"
        remaining_time_min = _to_int(
            project.get("remain_time")
            or project.get("remaining_time")
            or proj_settings.get("remain_time"),
            0,
        )
        current_layer = _to_int(
            project.get("curr_layer")
            or project.get("current_layer")
            or proj_settings.get("curr_layer")
            or proj_settings.get("current_layer"),
            0,
        )
        total_layers = _to_int(
            project.get("total_layer")
            or project.get("total_layers")
            or proj_settings.get("total_layers")
            or proj_settings.get("total_layer"),
            0,
        )
        project_id = _to_int(project.get("id") or project.get("project_id"), 0)
    else:
        progress = _to_int(raw.get("progress"), 0)
        remaining_time_min = _to_int(raw.get("remain_time"), 0)
        project_id = _to_int(raw.get("project_id"), 0)

    raw_reason = str(raw.get("reason") or "").lower()
    raw_state_l = raw_state.lower()

    if not online:
        status = "offline"
    elif (
        (not isinstance(is_printing, bool) and is_printing in (4, "4", "downloading"))
        or raw_state_l in ("downloading", "download", "receiving", "uploading")
        or raw_reason in ("downloading", "download", "receiving")
    ):
        status = "downloading"
    elif (
        is_printing is True
        or (not isinstance(is_printing, bool) and is_printing in (2, "2", "printing"))
        or raw_state_l == "printing"
    ):
        status = "printing"
    elif (
        not isinstance(is_printing, bool) and is_printing in (3, "3", "paused")
    ) or raw_state_l == "paused":
        status = "paused"
    else:
        status = "idle"

    param = raw.get("parameter") if isinstance(raw.get("parameter"), dict) else {}
    nozzle_temp = _to_float(
        raw.get("curr_nozzle_temp")
        or raw.get("nozzle_temp")
        or param.get("curr_nozzle_temp")
        or proj_settings.get("curr_nozzle_temp")
    )
    bed_temp = _to_float(
        raw.get("curr_hotbed_temp")
        or raw.get("hotbed_temp")
        or param.get("curr_hotbed_temp")
        or proj_settings.get("curr_hotbed_temp")
    )
    target_nozzle_temp = _to_float(
        raw.get("target_nozzle_temp")
        or param.get("target_nozzle_temp")
        or proj_settings.get("target_nozzle_temp")
    )
    target_bed_temp = _to_float(
        raw.get("target_hotbed_temp")
        or param.get("target_hotbed_temp")
        or proj_settings.get("target_hotbed_temp")
    )

    has_live_temps = nozzle_temp is not None or bed_temp is not None
    if (
        status == "printing"
        and has_live_temps
        and current_layer == 0
        and total_layers == 0
        and remaining_time_min == 0
        and (target_nozzle_temp or 0.0) <= 0.0
        and (target_bed_temp or 0.0) <= 0.0
    ):
        status = "downloading"

    if status == "printing" and current_layer == 0 and total_layers > 0 and progress > 0:
        current_layer = max(1, min(total_layers, round(total_layers * progress / 100.0)))

    base_info = raw.get("base") if isinstance(raw.get("base"), dict) else {}
    raw_fw = (
        raw.get("firmware_version")
        or base_info.get("firmware_version")
        or raw.get("version")
    )
    if isinstance(raw_fw, dict):
        raw_fw = raw_fw.get("firmware_version") or raw_fw.get("version") or ""
    firmware_version = str(raw_fw or "").strip()

    raw_tfids = raw.get("type_function_ids")
    type_function_ids: List[int] = []
    if isinstance(raw_tfids, list):
        for fid in raw_tfids:
            if isinstance(fid, bool):
                continue
            try:
                type_function_ids.append(int(fid))
            except (ValueError, TypeError):
                continue

    raw_mcb = raw.get("multi_color_box")
    multi_color_box: List[Dict[str, Any]] = []
    if isinstance(raw_mcb, list):
        for box in raw_mcb:
            if isinstance(box, dict):
                multi_color_box.append(box)
    elif isinstance(raw_mcb, dict) and raw_mcb:
        multi_color_box.append(raw_mcb)

    raw_chamber = _to_float(
        raw.get("curr_chamber_temp")
        or raw.get("curr_box_temp")
        or param.get("curr_chamber_temp")
        or param.get("curr_box_temp")
        or proj_settings.get("curr_chamber_temp")
    )
    chamber_temp = raw_chamber if (raw_chamber is not None and raw_chamber > 0.0) else None
    raw_target_chamber = _to_float(
        raw.get("target_chamber_temp")
        or param.get("target_chamber_temp")
        or proj_settings.get("target_chamber_temp")
    )
    target_chamber_temp = (
        raw_target_chamber
        if (raw_target_chamber is not None and raw_target_chamber > 0.0)
        else None
    )

    light_on: Optional[bool] = None
    light_type: Optional[int] = None
    raw_lights = raw.get("lights")
    if isinstance(raw_lights, list) and raw_lights and isinstance(raw_lights[0], dict):
        first_light = raw_lights[0]
        if first_light.get("status") is not None:
            light_on = bool(_to_int(first_light.get("status"), 0))
        light_type = _to_opt_int(first_light.get("type"))
    if light_type is None and TYPE_FUNC_BOX_LIGHT in type_function_ids:
        light_type = 2
    has_light = (
        (TYPE_FUNC_VIDEO_LIGHT in type_function_ids)
        or (TYPE_FUNC_BOX_LIGHT in type_function_ids)
        or (light_on is not None)
    )

    aux_fan_pct = _to_opt_int(
        raw.get("aux_fan_speed_pct")
        if raw.get("aux_fan_speed_pct") is not None
        else param.get("aux_fan_speed_pct")
    )
    chamber_fan_pct = _to_opt_int(
        raw.get("box_fan_level")
        if raw.get("box_fan_level") is not None
        else param.get("box_fan_level")
    )

    return PrinterSummary(
        printer_id=pid,
        name=name,
        model=model,
        online=online,
        status=status,
        progress=max(0, min(100, progress)),
        current_file=current_file,
        raw_state=raw_state,
        nozzle_temp=nozzle_temp,
        bed_temp=bed_temp,
        target_nozzle_temp=target_nozzle_temp,
        target_bed_temp=target_bed_temp,
        remaining_time_min=max(0, remaining_time_min),
        current_layer=max(0, current_layer),
        total_layers=max(0, total_layers),
        project_id=project_id,
        firmware_version=firmware_version,
        printer_key=str(raw.get("key") or raw.get("printer_key") or "").strip(),
        machine_type=str(raw.get("machine_type") or "").strip(),
        total_print_time=str(base_info.get("print_totaltime") or "").strip(),
        material_used=str(base_info.get("material_used") or "").strip(),
        print_count=_to_int(base_info.get("print_count"), 0),
        img_url=str(raw.get("img") or "").strip(),
        type_function_ids=type_function_ids,
        multi_color_box=multi_color_box,
        chamber_temp=chamber_temp,
        target_chamber_temp=target_chamber_temp,
        light_on=light_on,
        light_type=light_type,
        has_light=has_light,
        aux_fan_pct=aux_fan_pct,
        chamber_fan_pct=chamber_fan_pct,
    )


class _ChunkedFileReader:
    """File-like wrapper that streams bytes to urllib PUT and reports progress."""

    def __init__(
        self,
        file_path: Path,
        total_size: int,
        progress_cb: Optional[ProgressCallback] = None,
        cancel_cb: Optional[CancelCallback] = None,
        chunk_size: int = 256 * 1024,
    ) -> None:
        self._fp = file_path.open("rb")
        self._total = max(1, total_size)
        self._sent = 0
        self._progress_cb = progress_cb
        self._cancel_cb = cancel_cb
        self._chunk_size = chunk_size
        self._last_pct = -1

    def __len__(self) -> int:
        return self._total

    def read(self, size: int = -1) -> bytes:
        if self._cancel_cb and self._cancel_cb():
            raise AnycubicUploadError("Upload cancelled by user.")
        to_read = self._chunk_size if size is None or size < 0 else min(size, self._chunk_size)
        chunk = self._fp.read(to_read)
        if chunk:
            self._sent += len(chunk)
            if self._progress_cb:
                # Map upload bytes into 15%..85% of total workflow progress
                pct = 15 + int((self._sent / self._total) * 70)
                if pct != self._last_pct:
                    self._last_pct = pct
                    self._progress_cb(pct, f"Uploading to Anycubic Cloud ({int(self._sent * 100 / self._total)}%)...")
        return chunk

    def close(self) -> None:
        self._fp.close()


_CACHED_SSL_CONTEXT: Optional[ssl.SSLContext] = None


def build_ssl_context() -> ssl.SSLContext:
    """Create a cached, verified SSLContext with fallback CA bundles for embedded Python.

    IMPORTANT: Never ``import certifi`` or ``import pip`` here — importing ``pip``
    inside OrcaSlicer's audited Python emits 30+ ``open()`` audit events for
    ``.pyc`` files inside ``site-packages/pip``, triggering permission dialogs.
    Instead we locate ``cacert.pem`` directly via ``sys.path`` and pass it to
    OpenSSL's ``load_verify_locations(cafile=...)``, which emits zero Python
    ``open`` audit events.
    """
    global _CACHED_SSL_CONTEXT
    if _CACHED_SSL_CONTEXT is not None:
        return _CACHED_SSL_CONTEXT

    ctx = ssl.create_default_context()
    # Always load bundled public Mozilla NSS roots (Certum Trusted Network CA for
    # *.anycubic.com, Amazon Root CA 1 for AWS KVS/S3, DigiCert, ISRG) in memory.
    # Fixes Windows 10/11 where Certum isn't in ROOT store yet and embedded Python
    # has no certifi, with zero open() audit events and full TLS verification.
    try:
        ctx.load_verify_locations(cadata=BUNDLED_ROOT_CAS_PEM)
    except Exception:
        pass
    ca_candidates: List[str] = []
    env_ca = os.environ.get("SSL_CERT_FILE")
    if env_ca:
        ca_candidates.append(env_ca)
    for entry in sys.path:
        if not entry:
            continue
        base = Path(entry)
        ca_candidates.append(str(base / "certifi" / "cacert.pem"))
        ca_candidates.append(str(base / "pip" / "_vendor" / "certifi" / "cacert.pem"))
    ca_candidates.extend(
        [
            "/etc/ssl/cert.pem",
            "/etc/ssl/certs/ca-certificates.crt",
            "/etc/pki/tls/certs/ca-bundle.crt",
        ]
    )
    for ca_file in ca_candidates:
        if ca_file and Path(ca_file).is_file():
            try:
                ctx.load_verify_locations(cafile=ca_file)
                break
            except Exception:
                continue
    _CACHED_SSL_CONTEXT = ctx
    return ctx


class AnycubicCloudClient:
    """Synchronous Anycubic Cloud REST client (stdlib only, zero dependencies)."""

    def __init__(
        self,
        token: str,
        api_root: str = PUBLIC_API_ROOT,
        timeout: int = 30,
        ssl_context: Optional[ssl.SSLContext] = None,
    ) -> None:
        self._auth = AnycubicAuth(token=token)
        self._api_root = api_root.rstrip("/")
        self._timeout = timeout
        self._ssl_context = ssl_context or build_ssl_context()

    def _request_json(
        self,
        method: str,
        endpoint: str,
        query: Optional[Dict[str, Any]] = None,
        body: Optional[Dict[str, Any]] = None,
        with_token: bool = True,
    ) -> Dict[str, Any]:
        url = f"{self._api_root}{endpoint}"
        if query:
            url = f"{url}?{urllib.parse.urlencode(query)}"

        headers = self._auth.build_headers(with_token=with_token)
        data_bytes: Optional[bytes] = None
        if method.upper() == "POST":
            data_bytes = json.dumps(body if body is not None else {}).encode("utf-8")

        req = urllib.request.Request(
            url=url,
            data=data_bytes,
            headers=headers,
            method=method.upper(),
        )

        try:
            with urllib.request.urlopen(
                req, timeout=self._timeout, context=self._ssl_context
            ) as resp:
                raw_text = resp.read().decode("utf-8", errors="replace")
        except urllib.error.HTTPError as exc:
            if exc.code in (401, 403):
                raise AnycubicTokenExpiredError(
                    f"Anycubic Cloud token expired (HTTP {exc.code}). Please sign in again."
                ) from exc
            raise AnycubicError(
                f"HTTP {exc.code} error calling Anycubic Cloud ({endpoint})."
            ) from exc
        except urllib.error.URLError as exc:
            raise AnycubicError(
                f"Connection to Anycubic Cloud failed: {exc.reason}"
            ) from exc
        except (http.client.HTTPException, TimeoutError, OSError) as exc:
            raise AnycubicError(
                f"Connection to Anycubic Cloud interrupted: {exc}"
            ) from exc

        try:
            parsed = json.loads(raw_text)
        except ValueError as exc:
            raise AnycubicError(
                f"Invalid JSON response from Anycubic Cloud ({endpoint})."
            ) from exc

        if not isinstance(parsed, dict):
            raise AnycubicError("Unexpected response format from Anycubic Cloud.")

        code = parsed.get("code")
        msg = str(parsed.get("msg") or parsed.get("message") or "")
        msg_lower = msg.lower()

        if code in AUTH_ERROR_CODES or any(
            kw in msg_lower for kw in ("token", "unauthorized", "login", "expired", "auth")
        ) and code not in (1, 0, None):
            raise AnycubicTokenExpiredError(
                f"Anycubic Cloud token is invalid or expired (code={code}, msg={msg!r}). Please sign in again."
            )

        if code is not None and code != 1:
            raise AnycubicError(
                f"Anycubic Cloud returned an error (code={code}): {msg or 'no description'}"
            )

        return parsed

    def get_user_info(self) -> Dict[str, Any]:
        """Validate token and fetch basic user profile."""
        resp = self._request_json("GET", EP_USER_INFO)
        data = resp.get("data")
        if not isinstance(data, dict):
            raise AnycubicTokenExpiredError(
                "Anycubic Cloud token expired or rejected by server. Please sign in again."
            )
        return {
            "id": data.get("id"),
            "email": data.get("user_email") or data.get("email") or "",
            "nickname": data.get("user_nickname") or data.get("nickname") or "",
        }

    def get_printers(self) -> List[PrinterSummary]:
        """Return list of printers bound to the Anycubic Cloud account."""
        resp = self._request_json("GET", EP_GET_PRINTERS)
        data = resp.get("data")
        if not isinstance(data, list):
            return []
        return [_normalize_printer(item) for item in data if isinstance(item, dict)]

    def get_printer_status(self, printer_id: int) -> PrinterSummary:
        """Fetch live status for a specific printer."""
        resp = self._request_json("GET", EP_PRINTER_INFO, query={"id": str(printer_id)})
        data = resp.get("data")
        if not isinstance(data, dict):
            raise AnycubicError(f"Printer #{printer_id} not found in Anycubic Cloud.")
        return _normalize_printer(data)

    def get_printers_with_live_status(self) -> List[PrinterSummary]:
        """Fetch printers list and enrich each with live /v2/printer/info status."""
        printers = self.get_printers()
        enriched: List[PrinterSummary] = []
        for p in printers:
            try:
                live = self.get_printer_status(p.printer_id)
                if not live.model and p.model:
                    live.model = p.model
                if not live.name and p.name:
                    live.name = p.name
                if not live.img_url and p.img_url:
                    live.img_url = p.img_url
                if not live.type_function_ids and p.type_function_ids:
                    live.type_function_ids = list(p.type_function_ids)
                if p.multi_color_box or live.multi_color_box:
                    live.multi_color_box = merge_multi_color_box(
                        p.multi_color_box, live.multi_color_box
                    )
                if live.chamber_temp is None and p.chamber_temp is not None:
                    live.chamber_temp = p.chamber_temp
                if live.target_chamber_temp is None and p.target_chamber_temp is not None:
                    live.target_chamber_temp = p.target_chamber_temp
                if live.light_on is None and p.light_on is not None:
                    live.light_on = p.light_on
                if live.light_type is None and p.light_type is not None:
                    live.light_type = p.light_type
                if live.light_type is None and TYPE_FUNC_BOX_LIGHT in live.type_function_ids:
                    live.light_type = 2
                live.has_light = (
                    live.has_light
                    or p.has_light
                    or (TYPE_FUNC_VIDEO_LIGHT in live.type_function_ids)
                    or (TYPE_FUNC_BOX_LIGHT in live.type_function_ids)
                    or (live.light_on is not None)
                )
                if live.aux_fan_pct is None and p.aux_fan_pct is not None:
                    live.aux_fan_pct = p.aux_fan_pct
                if live.chamber_fan_pct is None and p.chamber_fan_pct is not None:
                    live.chamber_fan_pct = p.chamber_fan_pct
                enriched.append(live)
            except AnycubicError:
                enriched.append(p)
        return enriched

    def _unlock_storage_space(self, lock_id: int, delete_cos: bool = True) -> None:
        try:
            self._request_json(
                "POST",
                EP_UNLOCK_STORAGE,
                body={"id": int(lock_id), "is_delete_cos": int(bool(delete_cos))},
            )
        except AnycubicError:
            pass

    def _put_presigned(
        self,
        presigned_url: str,
        file_path: Path,
        file_size: int,
        progress_cb: Optional[ProgressCallback] = None,
        cancel_cb: Optional[CancelCallback] = None,
    ) -> None:
        reader = _ChunkedFileReader(
            file_path=file_path,
            total_size=file_size,
            progress_cb=progress_cb,
            cancel_cb=cancel_cb,
        )
        req = urllib.request.Request(
            url=presigned_url,
            data=reader,  # type: ignore[arg-type]
            headers={"Content-Length": str(file_size)},
            method="PUT",
        )
        try:
            with urllib.request.urlopen(
                req, timeout=max(120, self._timeout), context=self._ssl_context
            ) as resp:
                if resp.status not in (200, 201, 204):
                    raise AnycubicUploadError(
                        f"Anycubic storage returned HTTP {resp.status} during file upload."
                    )
        except urllib.error.HTTPError as exc:
            raise AnycubicUploadError(
                f"Cloud storage upload error (HTTP {exc.code})."
            ) from exc
        except urllib.error.URLError as exc:
            raise AnycubicUploadError(
                f"Network error during cloud storage upload: {exc.reason}"
            ) from exc
        except (http.client.HTTPException, TimeoutError, OSError) as exc:
            raise AnycubicUploadError(
                f"Connection interrupted during cloud storage upload: {exc}"
            ) from exc
        finally:
            reader.close()

    def upload_gcode(
        self,
        file_path: str | Path,
        remote_name: Optional[str] = None,
        is_temp_file: bool = False,
        progress_cb: Optional[ProgressCallback] = None,
        cancel_cb: Optional[CancelCallback] = None,
    ) -> int:
        """Upload a .gcode file to Anycubic Cloud and return its cloud file_id."""
        path = Path(file_path)
        if not path.is_file():
            raise AnycubicUploadError(f"File not found: {path}")

        file_size = path.stat().st_size
        if file_size <= 0:
            raise AnycubicUploadError("Cannot upload an empty G-code file.")

        name = (remote_name or path.name).strip()
        if not name.lower().endswith(".gcode"):
            name = f"{name}.gcode"

        if progress_cb:
            progress_cb(5, "Reserving space in Anycubic Cloud...")

        lock_resp = self._request_json(
            "POST",
            EP_LOCK_STORAGE,
            body={"size": file_size, "name": name, "is_temp_file": int(bool(is_temp_file))},
        )
        lock_data = lock_resp.get("data") or {}
        lock_id = lock_data.get("id")
        presigned_url = lock_data.get("preSignUrl")
        if not lock_id or not presigned_url:
            raise AnycubicUploadError(
                "Anycubic Cloud did not return an upload URL (lockStorageSpace)."
            )

        try:
            if progress_cb:
                progress_cb(15, "Uploading G-code to Anycubic Cloud...")
            self._put_presigned(
                presigned_url=str(presigned_url),
                file_path=path,
                file_size=file_size,
                progress_cb=progress_cb,
                cancel_cb=cancel_cb,
            )

            if progress_cb:
                progress_cb(90, "Registering file in cloud library...")

            claim_resp = self._request_json(
                "POST",
                EP_NEW_UPLOAD_FILE,
                body={"user_lock_space_id": int(lock_id)},
            )
            claim_data = claim_resp.get("data") or {}
            file_id = claim_data.get("id")
            if not file_id:
                raise AnycubicUploadError(
                    "Failed to confirm file upload (newUploadFile)."
                )
            return int(file_id)
        except Exception:
            self._unlock_storage_space(int(lock_id), delete_cos=True)
            raise

    def start_print(
        self,
        printer_id: int,
        file_id: int,
        is_delete_file: bool = False,
        camera_timelapse: bool = False,
        ams_box_mapping: Optional[List[Dict[str, Any]]] = None,
        task_settings: Optional[Dict[str, Any]] = None,
    ) -> Dict[str, Any]:
        """Start printing an already-uploaded cloud file on any Anycubic Cloud FDM printer."""
        ts: Dict[str, int] = {
            "ai_detect": 0,
            "camera_timelapse": int(bool(camera_timelapse)),
        }
        if isinstance(task_settings, dict):
            if "ai_detect" in task_settings and task_settings["ai_detect"] is not None:
                ts["ai_detect"] = int(bool(task_settings["ai_detect"]))
            if "camera_timelapse" in task_settings and task_settings["camera_timelapse"] is not None:
                ts["camera_timelapse"] = int(bool(task_settings["camera_timelapse"]))
            for opt_key in ("auto_leveling", "vibration_compensation", "flow_calibration"):
                if opt_key in task_settings and task_settings[opt_key] is not None:
                    ts[opt_key] = int(bool(task_settings[opt_key]))

        order_data: Dict[str, Any] = {
            "filetype": 0,
            "file_key": "",
            "file_name": "",
            "file_id": int(file_id),
            "hollow_param": None,
            "is_delete_file": int(bool(is_delete_file)),
            "matrix": "",
            "project_type": 1,
            "punching_param": None,
            "slice_param": None,
            "slice_size": None,
            "template_id": 0,
            "task_settings": ts,
        }
        ams_info: Optional[Dict[str, Any]] = None
        if ams_box_mapping:
            ams_info = {
                "use_ams": True,
                "ams_box_mapping": list(ams_box_mapping),
            }
        payload = {
            "order_id": ORDER_ID_START_PRINT,
            "printer_id": int(printer_id),
            "project_id": 0,
            "data": order_data,
            "ams_info": ams_info,
            "settings": None,
        }
        return self._request_json("POST", EP_SEND_ORDER, body=payload)

    def get_cloud_storage(self) -> Dict[str, Any]:
        """Return cloud storage usage info (used_bytes, total_bytes, label)."""
        resp = self._request_json("POST", EP_USER_STORE, body={})
        data = resp.get("data")
        if not isinstance(data, dict):
            return {"used_mb": 0.0, "total_mb": 0.0, "label": ""}
        used = _to_int(data.get("used"), 0)
        total = _to_int(data.get("total"), 0)
        used_str = str(data.get("used_str") or "")
        total_str = str(data.get("total_str") or "")
        if used_str and total_str:
            label = f"{used_str} / {total_str}"
        elif total > 0:
            label = f"{used / (1024 * 1024):.1f} MB / {total / (1024 * 1024 * 1024):.2f} GB"
        else:
            label = ""
        return {
            "used_bytes": used,
            "total_bytes": total,
            "label": label,
        }

    def get_cloud_files(self, page: int = 1, limit: int = 20) -> List[CloudFileSummary]:
        """Return list of printable files stored in Anycubic Cloud."""
        resp = self._request_json(
            "POST",
            EP_USER_FILES,
            body={"page": int(page), "limit": int(limit), "printable": 1, "machine_type": 0},
        )
        data = resp.get("data")
        if not isinstance(data, list):
            return []
        files: List[CloudFileSummary] = []
        for item in data:
            if not isinstance(item, dict):
                continue
            fid = _to_int(item.get("id"), 0)
            if fid <= 0:
                continue
            gid = _to_int(item.get("gcode_id"), 0)
            name = str(item.get("old_filename") or item.get("filename") or f"file_{fid}.gcode")
            size_bytes = _to_int(item.get("size"), 0)
            created_at = str(item.get("time") or item.get("create_time") or "")
            url = str(item.get("url") or "")
            thumb = str(item.get("thumbnail") or "").strip()
            files.append(
                CloudFileSummary(
                    file_id=fid,
                    gcode_id=gid,
                    name=name,
                    size_bytes=size_bytes,
                    created_at=created_at,
                    url=url,
                    thumbnail=thumb,
                )
            )
        return files

    def delete_cloud_file(self, file_id: int) -> bool:
        """Delete a file from Anycubic Cloud storage."""
        self._request_json("POST", EP_DELETE_CLOUD_FILE, body={"idArr": [int(file_id)]})
        return True

    def _upload_bytes_temp(self, data: bytes, remote_name: str) -> int:
        """Upload raw .gcode bytes as a temporary print job (is_temp_file=1)."""
        if not data:
            raise AnycubicUploadError("Empty G-code file.")
        name = remote_name.strip() or "print.gcode"
        if not name.lower().endswith(".gcode"):
            name = f"{name}.gcode"

        lock_resp = self._request_json(
            "POST",
            EP_LOCK_STORAGE,
            body={"size": len(data), "name": name, "is_temp_file": 1},
        )
        lock_data = lock_resp.get("data") or {}
        lock_id = lock_data.get("id")
        presigned_url = lock_data.get("preSignUrl")
        if not lock_id or not presigned_url:
            raise AnycubicUploadError("Anycubic Cloud did not return an upload URL.")

        try:
            req = urllib.request.Request(
                url=str(presigned_url),
                data=data,
                headers={"Content-Length": str(len(data))},
                method="PUT",
            )
            with urllib.request.urlopen(
                req, timeout=max(120, self._timeout), context=self._ssl_context
            ) as resp:
                if resp.status not in (200, 201, 204):
                    raise AnycubicUploadError(f"Cloud storage upload error (HTTP {resp.status}).")
            claim_resp = self._request_json(
                "POST",
                EP_NEW_UPLOAD_FILE,
                body={"user_lock_space_id": int(lock_id)},
            )
            claim_data = claim_resp.get("data") or {}
            fid = claim_data.get("id")
            if not fid:
                raise AnycubicUploadError("Failed to confirm file upload (newUploadFile).")
            return int(fid)
        except Exception:
            self._unlock_storage_space(int(lock_id), delete_cos=True)
            raise

    def start_print_cloud_file(
        self,
        printer_id: int,
        file_id: int,
        gcode_id: int = 0,
        file_url: str = "",
        file_name: str = "print.gcode",
    ) -> Dict[str, Any]:
        """Start printing a saved cloud file (tries direct cloud print, falls back to temp print job)."""
        if gcode_id > 0:
            try:
                return self.start_print(
                    printer_id=int(printer_id),
                    file_id=int(file_id),
                    is_delete_file=False,
                )
            except AnycubicError as exc:
                err_l = str(exc).lower()
                if "no slicer found" not in err_l and "no file found" not in err_l:
                    raise

        if not file_url:
            for f in self.get_cloud_files(limit=50):
                if f.file_id == int(file_id) and f.url:
                    file_url = f.url
                    file_name = f.name or file_name
                    break
        if not file_url:
            raise AnycubicError(
                "Failed to get cloud file download URL to start printing."
            )

        try:
            req = urllib.request.Request(url=file_url, method="GET")
            with urllib.request.urlopen(
                req, timeout=max(120, self._timeout), context=self._ssl_context
            ) as resp:
                raw_bytes = resp.read()
        except Exception as exc:
            raise AnycubicError(
                f"Failed to download cloud file for printing: {exc}"
            ) from exc

        temp_fid = self._upload_bytes_temp(raw_bytes, remote_name=file_name)
        last_err: Optional[Exception] = None
        for attempt in range(3):
            try:
                return self.start_print(
                    printer_id=int(printer_id),
                    file_id=temp_fid,
                    is_delete_file=True,
                )
            except AnycubicError as exc:
                last_err = exc
                err_l = str(exc).lower()
                if (
                    "no file found" in err_l or "no slicer found" in err_l
                ) and attempt < 2:
                    time.sleep(2.5)
                    continue
                raise
        assert last_err is not None
        raise last_err

    def get_active_project_id(self, printer_id: int) -> int:
        """Resolve the active Anycubic Cloud project_id for pause/resume/stop orders."""
        try:
            st = self.get_printer_status(printer_id)
            if st.project_id > 0:
                return st.project_id
        except AnycubicError:
            pass

        try:
            resp = self._request_json(
                "GET",
                EP_GET_PROJECTS,
                query={"printer_id": str(printer_id), "print_status": "1", "limit": "1"},
            )
            data = resp.get("data")
            if isinstance(data, list):
                for item in data:
                    if not isinstance(item, dict):
                        continue
                    item_printer_id = _to_int(item.get("printer_id"), 0)
                    if item_printer_id and item_printer_id != int(printer_id):
                        continue
                    pid = _to_int(item.get("id") or item.get("project_id"), 0)
                    if pid > 0:
                        return pid
        except AnycubicError:
            pass

        return 0

    def get_print_history(
        self,
        limit: int = 30,
        printer_id: Optional[int] = None,
    ) -> List[Dict[str, Any]]:
        """Return normalized recent print jobs from Anycubic Cloud project history."""
        query: Dict[str, Any] = {"limit": str(max(1, min(100, int(limit))))}
        if printer_id is not None and int(printer_id) > 0:
            query["printer_id"] = str(int(printer_id))
        resp = self._request_json("GET", EP_GET_PROJECTS, query=query)
        data = resp.get("data")
        if not isinstance(data, list):
            return []

        status_map = {
            "1": "printing",
            "printing": "printing",
            "running": "printing",
            "2": "finished",
            "finished": "finished",
            "done": "finished",
            "completed": "finished",
            "3": "cancelled",
            "cancelled": "cancelled",
            "canceled": "cancelled",
            "stopped": "cancelled",
            "stop": "cancelled",
            "4": "failed",
            "failed": "failed",
            "error": "failed",
            "5": "paused",
            "paused": "paused",
            "pause": "paused",
        }

        def _fmt_ts(raw_val: Any) -> str:
            if raw_val is None or raw_val == "":
                return ""
            if isinstance(raw_val, (int, float)):
                ts = float(raw_val)
                if ts > 1e12:
                    ts /= 1000.0
                if ts > 0:
                    return time.strftime("%Y-%m-%d %H:%M", time.localtime(ts))
                return ""
            s = str(raw_val).strip()
            if s.isdigit():
                ts = float(int(s))
                if ts > 1e12:
                    ts /= 1000.0
                if ts > 0:
                    return time.strftime("%Y-%m-%d %H:%M", time.localtime(ts))
            return s

        items: List[Dict[str, Any]] = []
        for item in data:
            if not isinstance(item, dict):
                continue
            raw_status = item.get("print_status")
            if raw_status is None or raw_status == "":
                raw_status = item.get("status") or item.get("state") or ""
            status_key = str(raw_status).strip().lower()
            status = status_map.get(status_key, status_key or "finished")

            gcode_name = str(
                item.get("gcode_name")
                or item.get("name")
                or item.get("filename")
                or ""
            ).strip()
            if gcode_name and not gcode_name.lower().endswith(".gcode"):
                gcode_name = f"{gcode_name}.gcode"

            print_time_min = _to_int(
                item.get("print_time")
                or item.get("total_time")
                or item.get("duration"),
                0,
            )
            if print_time_min <= 0:
                st_ts = _to_int(item.get("start_time"), 0)
                en_ts = _to_int(item.get("end_time"), 0)
                if st_ts > 10**12:
                    st_ts //= 1000
                if en_ts > 10**12:
                    en_ts //= 1000
                if en_ts > st_ts > 0:
                    print_time_min = max(1, (en_ts - st_ts) // 60)

            created_raw = (
                item.get("create_time")
                or item.get("start_time")
                or item.get("created_at")
            )
            raw_mat = (
                item.get("material")
                or item.get("material_used")
                or item.get("filament_used")
                or ""
            )
            mat_str = str(raw_mat).strip()
            if mat_str:
                try:
                    mv = float(mat_str)
                    if mv <= 0:
                        mat_str = ""
                    else:
                        mat_str = f"{mv / 1000.0:.2f} m"
                except ValueError:
                    pass

            items.append(
                {
                    "project_id": _to_int(item.get("id") or item.get("project_id"), 0),
                    "printer_id": _to_int(item.get("printer_id"), 0),
                    "printer_name": str(
                        item.get("printer_name") or item.get("machine_name") or ""
                    ).strip(),
                    "gcode_name": gcode_name,
                    "status": status,
                    "progress": max(0, min(100, _to_int(item.get("progress"), 0))),
                    "print_time_min": max(0, print_time_min),
                    "material_used": mat_str,
                    "created_at": _fmt_ts(created_raw),
                    "file_id": _to_int(
                        item.get("file_id") or item.get("cloud_file_id"), 0
                    ),
                    "gcode_id": _to_int(item.get("gcode_id"), 0),
                    "img_url": str(
                        item.get("image_id")
                        or item.get("img")
                        or item.get("img_url")
                        or item.get("thumbnail")
                        or ""
                    ).strip(),
                }
            )
        return items

    def preheat_printer(
        self,
        printer_id: int,
        nozzle_temp: int,
        bed_temp: int,
        active_project_id: int = 0,
    ) -> Dict[str, Any]:
        """Set both nozzle and bed targets in one request (supports idle and active print)."""
        n = max(0, min(300, int(nozzle_temp)))
        b = max(0, min(120, int(bed_temp)))
        if int(active_project_id) > 0:
            return self.update_print_settings(
                int(printer_id),
                int(active_project_id),
                {"target_nozzle_temp": n, "target_hotbed_temp": b},
            )
        return self.set_temperature(
            int(printer_id),
            target_nozzle_temp=n,
            target_hotbed_temp=b,
        )

    def pause_print(self, printer_id: int, project_id: int = 0) -> Dict[str, Any]:
        """Pause the active print job on the printer."""
        pid = int(project_id) or self.get_active_project_id(printer_id)
        return self._request_json(
            "POST",
            EP_SEND_ORDER,
            body={
                "order_id": ORDER_ID_PAUSE_PRINT,
                "printer_id": int(printer_id),
                "project_id": pid,
                "data": None,
                "ams_info": None,
                "settings": None,
            },
        )

    def resume_print(self, printer_id: int, project_id: int = 0) -> Dict[str, Any]:
        """Resume a paused print job on the printer."""
        pid = int(project_id) or self.get_active_project_id(printer_id)
        return self._request_json(
            "POST",
            EP_SEND_ORDER,
            body={
                "order_id": ORDER_ID_RESUME_PRINT,
                "printer_id": int(printer_id),
                "project_id": pid,
                "data": None,
                "ams_info": None,
                "settings": None,
            },
        )

    def stop_print(self, printer_id: int, project_id: int = 0) -> Dict[str, Any]:
        """Cancel/stop the active print job on the printer."""
        pid = int(project_id) or self.get_active_project_id(printer_id)
        return self._request_json(
            "POST",
            EP_SEND_ORDER,
            body={
                "order_id": ORDER_ID_STOP_PRINT,
                "printer_id": int(printer_id),
                "project_id": pid,
                "data": None,
                "ams_info": None,
                "settings": None,
            },
        )

    def update_print_settings(
        self,
        printer_id: int,
        project_id: int = 0,
        settings: Optional[Dict[str, Any]] = None,
    ) -> Dict[str, Any]:
        """Update live print settings (speed mode, temps, fan) during printing."""
        pid = int(project_id) or self.get_active_project_id(printer_id)
        return self._request_json(
            "POST",
            EP_SEND_ORDER,
            body={
                "order_id": ORDER_ID_PRINT_SETTINGS,
                "printer_id": int(printer_id),
                "project_id": pid,
                "data": {"settings": settings or {}},
            },
        )

    def set_temperature(
        self,
        printer_id: int,
        target_nozzle_temp: Optional[int] = None,
        target_hotbed_temp: Optional[int] = None,
    ) -> Dict[str, Any]:
        """Set nozzle and/or bed temperature directly (works in idle without a print job).

        Anycubic requires printer-level orders to pass ``order_id`` as a string and
        omit ``project_id`` completely (otherwise the server returns OK and the printer ignores it).
        """
        if target_nozzle_temp is None and target_hotbed_temp is None:
            raise AnycubicError("Specify target_nozzle_temp and/or target_hotbed_temp.")
        if target_nozzle_temp is not None and target_hotbed_temp is not None:
            temp_type = 2
        elif target_nozzle_temp is not None:
            temp_type = 0
        else:
            temp_type = 1
        return self._request_json(
            "POST",
            EP_SEND_ORDER,
            body={
                "order_id": str(ORDER_ID_SET_TEMPERATURE),
                "printer_id": int(printer_id),
                "data": {
                    "type": temp_type,
                    "target_nozzle_temp": int(target_nozzle_temp or 0),
                    "target_hotbed_temp": int(target_hotbed_temp or 0),
                },
            },
        )

    def set_fan_speed(
        self,
        printer_id: int,
        fan_speed_pct: int,
    ) -> Dict[str, Any]:
        """Set part cooling fan speed directly (0..100%, works in idle without a print job)."""
        pct = max(0, min(100, int(fan_speed_pct)))
        return self._request_json(
            "POST",
            EP_SEND_ORDER,
            body={
                "order_id": str(ORDER_ID_SET_FAN_SPEED),
                "printer_id": int(printer_id),
                "data": {"fan_speed_pct": pct},
            },
        )

    def set_aux_fan_speed(
        self,
        printer_id: int,
        fan_speed_pct: int,
    ) -> Dict[str, Any]:
        """Set auxiliary cooling fan speed directly (0..100%, Kobra S1 / S1 Max)."""
        pct = max(0, min(100, int(fan_speed_pct)))
        return self._request_json(
            "POST",
            EP_SEND_ORDER,
            body={
                "order_id": str(ORDER_ID_SET_FAN_SPEED),
                "printer_id": int(printer_id),
                "data": {"aux_fan_speed_pct": pct},
            },
        )

    def set_chamber_fan_speed(
        self,
        printer_id: int,
        fan_speed_pct: int,
    ) -> Dict[str, Any]:
        """Set chamber/box exhaust fan speed directly (0..100%, Kobra S1 / S1 Max)."""
        pct = max(0, min(100, int(fan_speed_pct)))
        return self._request_json(
            "POST",
            EP_SEND_ORDER,
            body={
                "order_id": str(ORDER_ID_SET_FAN_SPEED),
                "printer_id": int(printer_id),
                "data": {"box_fan_level": pct},
            },
        )

    def start_ace_drying(
        self,
        printer_id: int,
        temp: int,
        duration_min: int,
        box_id: int = 0,
        model_id: Optional[int] = None,
    ) -> Dict[str, Any]:
        """Start filament drying on an ACE Pro / ACE 2 Pro unit (order_id=1207)."""
        max_temp = 55 if model_id == 40001 else 70
        target_temp = max(25, min(max_temp, int(temp)))
        duration = max(1, int(duration_min))
        return self._request_json(
            "POST",
            EP_SEND_ORDER,
            body={
                "order_id": ORDER_ID_ACE_DRY,
                "printer_id": int(printer_id),
                "project_id": 0,
                "data": {
                    "multi_color_box": [
                        {
                            "id": int(box_id),
                            "drying_status": {
                                "status": 1,
                                "target_temp": target_temp,
                                "duration": duration,
                                "remain_time": None,
                            },
                        }
                    ]
                },
            },
        )

    def stop_ace_drying(
        self,
        printer_id: int,
        box_id: int = 0,
    ) -> Dict[str, Any]:
        """Stop filament drying on an ACE Pro / ACE 2 Pro unit (order_id=1207)."""
        return self._request_json(
            "POST",
            EP_SEND_ORDER,
            body={
                "order_id": ORDER_ID_ACE_DRY,
                "printer_id": int(printer_id),
                "project_id": 0,
                "data": {
                    "multi_color_box": [
                        {
                            "id": int(box_id),
                            "drying_status": {
                                "status": 0,
                                "target_temp": 40,
                                "duration": 0,
                                "remain_time": None,
                            },
                        }
                    ]
                },
            },
        )

    def set_ace_slot(
        self,
        printer_id: int,
        box_id: int,
        slot_id: int,
        material_type: str,
        color_rgb: List[int],
    ) -> Dict[str, Any]:
        """Update material type and RGB color for an ACE Pro slot (order_id=1211)."""
        mat = str(material_type or "PLA").strip() or "PLA"
        rgb = _normalize_rgb(color_rgb)
        bid = int(box_id)
        payload_box_id = bid if bid >= -1 else 0
        return self._request_json(
            "POST",
            EP_SEND_ORDER,
            body={
                "order_id": ORDER_ID_ACE_SET_SLOT,
                "printer_id": int(printer_id),
                "project_id": 0,
                "data": {
                    "multi_color_box": [
                        {
                            "id": payload_box_id,
                            "slots": [
                                {
                                    "color": rgb,
                                    "index": max(0, min(3, int(slot_id))),
                                    "type": mat,
                                }
                            ],
                        }
                    ]
                },
            },
        )

    def query_light(self, printer_id: int) -> Dict[str, Any]:
        """Query printer LED light state (reply arrives over MQTT type='light')."""
        return self._request_json(
            "POST",
            EP_SEND_ORDER,
            body={
                "order_id": str(ORDER_ID_LIGHT_QUERY),
                "printer_id": int(printer_id),
            },
        )

    def set_light(
        self,
        printer_id: int,
        on: bool,
        light_type: int = 2,
    ) -> Dict[str, Any]:
        """Toggle printer/chamber LED light (string order_id='1233', omits project_id)."""
        is_on = bool(on)
        return self._request_json(
            "POST",
            EP_SEND_ORDER,
            body={
                "order_id": str(ORDER_ID_LIGHT_CONTROL),
                "printer_id": int(printer_id),
                "data": {
                    "type": int(light_type),
                    "status": 1 if is_on else 0,
                    "brightness": 100 if is_on else 0,
                },
            },
        )

    def request_printer_files(
        self,
        printer_id: int,
        source: str = "local",
        path: str = "/",
    ) -> Dict[str, Any]:
        """Request file list from printer internal storage ('local') or USB drive ('udisk').

        Results arrive asynchronously over MQTT as type='file', action='listLocal'|'listUdisk'.
        """
        src = (source or "local").strip().lower()
        order_id = ORDER_ID_LIST_UDISK if src == "udisk" else ORDER_ID_LIST_LOCAL
        clean_path = (path or "/").strip() or "/"
        if not clean_path.startswith("/"):
            clean_path = "/" + clean_path
        return self._request_json(
            "POST",
            EP_SEND_ORDER,
            body={
                "order_id": order_id,
                "printer_id": int(printer_id),
                "data": {"path": clean_path},
            },
        )

    def delete_printer_file(
        self,
        printer_id: int,
        filename: str,
        source: str = "local",
        path: str = "/",
    ) -> Dict[str, Any]:
        """Delete a file from printer internal storage ('local') or USB drive ('udisk')."""
        fname = (filename or "").strip()
        if not fname:
            raise AnycubicError("Filename is required to delete a printer file.")
        src = (source or "local").strip().lower()
        order_id = ORDER_ID_DELETE_UDISK if src == "udisk" else ORDER_ID_DELETE_LOCAL
        clean_path = (path or "/").strip() or "/"
        if not clean_path.startswith("/"):
            clean_path = "/" + clean_path
        return self._request_json(
            "POST",
            EP_SEND_ORDER,
            body={
                "order_id": order_id,
                "printer_id": int(printer_id),
                "data": {"filename": fname, "path": clean_path},
            },
        )

    def start_print_printer_file(
        self,
        printer_id: int,
        filename: str,
        source: str = "local",
        path: str = "/",
    ) -> Dict[str, Any]:
        """Start printing a file stored on printer internal storage ('local') or USB ('udisk')."""
        fname = (filename or "").strip()
        if not fname:
            raise AnycubicError("Filename is required to start printing a printer file.")
        src = (source or "local").strip().lower()
        filetype = 2 if src == "udisk" else 1
        clean_path = (path or "/").strip() or "/"
        if not clean_path.startswith("/"):
            clean_path = "/" + clean_path
        return self._request_json(
            "POST",
            EP_SEND_ORDER,
            body={
                "order_id": ORDER_ID_START_PRINT,
                "printer_id": int(printer_id),
                "project_id": 0,
                "data": {
                    "filetype": filetype,
                    "filename": fname,
                    "filepath": clean_path,
                    "file_id": 0,
                    "is_delete_file": 0,
                    "project_type": 1,
                },
                "ams_info": None,
                "settings": None,
            },
        )

    def upload_and_print(
        self,
        printer_id: int,
        file_path: str | Path,
        remote_name: Optional[str] = None,
        start_print: bool = True,
        camera_timelapse: bool = False,
        ams_box_mapping: Optional[List[Dict[str, Any]]] = None,
        progress_cb: Optional[ProgressCallback] = None,
        cancel_cb: Optional[CancelCallback] = None,
        is_delete_file: Optional[bool] = None,
        task_settings: Optional[Dict[str, Any]] = None,
    ) -> Dict[str, Any]:
        """Upload G-code and optionally start printing immediately."""
        delete_after = True if is_delete_file is None else bool(is_delete_file)
        file_id = self.upload_gcode(
            file_path=file_path,
            remote_name=remote_name,
            is_temp_file=start_print,
            progress_cb=progress_cb,
            cancel_cb=cancel_cb,
        )
        result: Dict[str, Any] = {
            "file_id": file_id,
            "printer_id": int(printer_id),
            "started": False,
        }
        if start_print:
            if progress_cb:
                progress_cb(95, "Starting print on printer...")
            last_err: Optional[Exception] = None
            for attempt in range(3):
                try:
                    self.start_print(
                        printer_id=printer_id,
                        file_id=file_id,
                        is_delete_file=delete_after,
                        camera_timelapse=camera_timelapse,
                        ams_box_mapping=ams_box_mapping,
                        task_settings=task_settings,
                    )
                    result["started"] = True
                    last_err = None
                    break
                except AnycubicError as exc:
                    last_err = exc
                    err_lower = str(exc).lower()
                    if (
                        "no file found" in err_lower or "no slicer found" in err_lower
                    ) and attempt < 2:
                        time.sleep(2.5)
                        continue
                    raise
            if last_err is not None:
                raise last_err
        if progress_cb:
            progress_cb(100, "Done!")
        return result
