# /// script
# requires-python = ">=3.9"
# dependencies = []
#
# [tool.orcaslicer.plugin]
# id = "orcacubic"
# name = "OrcaCubic (Anycubic Cloud)"
# description = "Remote printing, live dashboard, WebRTC camera & timelapses for Anycubic Cloud FDM printers"
# author = "cathome1"
# version = "1.4.5"
# ///

"""OrcaSlicer 2.5+ plugin for Anycubic Cloud (all Anycubic Cloud FDM printers)."""

from __future__ import annotations

import base64
import datetime
import http.server
import json
import os
import secrets
import sys
import tempfile
import threading
import time
import webbrowser
import zipfile
from pathlib import Path
from typing import Any, Dict, List, Optional, Tuple

# Ensure sibling `orcacubic` package is importable and freshly reloaded on local plugin toggle
_THIS_FILE = Path(__file__).resolve()
_PLUGIN_DIR = _THIS_FILE.parent


def _resolve_plugin_root(path: Path) -> Path:
    """Return persistent plugin root (outside __whl_extracted__ for cloud .whl installs)."""
    for parent in path.parents:
        if parent.name == "__whl_extracted__":
            return parent.parent
    return path.parent


_PLUGIN_ROOT = _resolve_plugin_root(_THIS_FILE)

if __name__ != "orcacubic.plugin":
    if str(_PLUGIN_DIR) not in sys.path:
        sys.path.insert(0, str(_PLUGIN_DIR))
    if str(_PLUGIN_DIR.parent) not in sys.path:
        sys.path.insert(0, str(_PLUGIN_DIR.parent))

    for _mod_name in list(sys.modules.keys()):
        if _mod_name == "orcacubic" or _mod_name.startswith("orcacubic."):
            sys.modules.pop(_mod_name, None)

import orca  # type: ignore[import-not-found]

from orcacubic import __version__
from orcacubic.auth import AnycubicAuthError, AnycubicError, AnycubicTokenExpiredError
from orcacubic.camera import close_camera_session, open_camera_session
from orcacubic.client import (
    AnycubicCloudClient,
    PrinterSummary,
    build_ams_box_mapping,
    build_ssl_context,
)
from orcacubic.config import (
    OrcaCubicConfig,
    load_config,
    save_config,
    validate_maintenance_items,
    validate_preheat_presets,
)
from orcacubic.gcode_adapter import adapt_gcode_stream
from orcacubic.login_helper import (
    find_chromium_browser,
    find_login_helper,
    get_required_process_grants,
    launch_login_window,
    pick_folder_dialog,
)
from orcacubic.mqtt_client import AnycubicMqttWatcher, merge_multi_color_box
from orcacubic.notifications import (
    dispatch_print_notification,
    format_print_notification,
)
from orcacubic.telegram_bot import OrcaCubicTelegramBot

_DATA_DIR = _PLUGIN_ROOT / "data"
_CONFIG_FILE = _DATA_DIR / "config.json"
_TIMELAPSE_DIR = _DATA_DIR / "timelapses"

AGENT_ID = "anycubic_cloud"
AGENT_NAME = "Anycubic Cloud"

# OrcaSlicer PrinterAgent return codes
ORCA_SUCCESS = 0
ORCA_ERROR_GENERIC = -1
ORCA_ERROR_AUTH = -7001
ORCA_ERROR_NO_PRINTER = -7002
ORCA_ERROR_CANCELLED = -7003


def _resolve_target_printer(
    client: AnycubicCloudClient, cfg: OrcaCubicConfig
) -> PrinterSummary:
    printers = client.get_printers()
    if not printers:
        raise AnycubicError("No printers found in your Anycubic Cloud account.")

    if cfg.printer_id is not None:
        for p in printers:
            if p.printer_id == cfg.printer_id:
                return p

    # Auto-prefer the first online printer if user hasn't picked one yet
    for p in printers:
        if p.online:
            return p

    return printers[0]


# Shared references so the Pages tab and PrinterAgent stay in sync
_ACTIVE_AGENT: Optional["AnycubicPrinterAgent"] = None
_ACTIVE_PAGE: Optional["AnycubicCloudPage"] = None


def _extract_gcode_path(params: Any) -> Tuple[Path, Optional[Path]]:
    """Return (gcode_path, temp_path_to_cleanup). Extracts .gcode from .3mf and adapts metadata."""
    src_path: Optional[Path] = None
    for attr in ("filename", "dst_file", "ftp_file"):
        val = getattr(params, attr, "")
        if isinstance(val, str) and val.strip():
            p = Path(val.strip())
            if p.is_file():
                src_path = p
                break
    if src_path is None:
        raise AnycubicError(
            "OrcaSlicer did not provide a sliced .gcode path (PrintParams.filename)."
        )

    model_name = (
        getattr(params, "task_name", "")
        or getattr(params, "project_name", "")
        or src_path.stem
    )
    _DATA_DIR.mkdir(parents=True, exist_ok=True)
    tmp_path = _DATA_DIR / "_tmp_upload.gcode"
    if src_path.suffix.lower() == ".3mf" and zipfile.is_zipfile(src_path):
        with zipfile.ZipFile(src_path, "r") as zf:
            gcode_entries = [
                n for n in zf.namelist() if n.lower().endswith(".gcode")
            ]
            if not gcode_entries:
                raise AnycubicError(
                    f"Archive {src_path.name} does not contain a .gcode file."
                )
            chosen = next(
                (n for n in gcode_entries if "plate_1" in n.lower()),
                gcode_entries[0],
            )
            with zf.open(chosen, "r") as src_f:
                adapt_gcode_stream(src_f, tmp_path, model_name=str(model_name))
            return tmp_path, tmp_path

    with src_path.open("rb") as src_f:
        adapt_gcode_stream(src_f, tmp_path, model_name=str(model_name))
    return tmp_path, tmp_path


def _extract_remote_name(params: Any, gcode_path: Path) -> str:
    for attr in ("task_name", "project_name", "dst_file"):
        val = getattr(params, attr, "")
        if isinstance(val, str) and val.strip():
            name = Path(val.strip()).name
            if name:
                if name.lower().endswith(".gcode.3mf"):
                    return name[:-4]
                if name.lower().endswith(".3mf"):
                    return f"{name[:-4]}.gcode"
                return name if name.lower().endswith(".gcode") else f"{name}.gcode"
    return gcode_path.name


class AnycubicPrinterAgent(orca.printer_agent.PrinterAgentBase):
    """Native OrcaSlicer PrinterConnection agent backed by Anycubic Cloud."""

    def __init__(self) -> None:
        global _ACTIVE_AGENT
        super().__init__()
        self._selected_dev_id: str = ""
        self._callbacks: Dict[str, Any] = {}
        self._heartbeat_stop = threading.Event()
        self._heartbeat_thread: Optional[threading.Thread] = None
        self._summaries: Dict[int, PrinterSummary] = {}
        _ACTIVE_AGENT = self

    def get_name(self) -> str:
        return AGENT_NAME

    def get_agent_info(self) -> Any:
        return orca.printer_agent.AgentInfo(
            id=AGENT_ID,
            name=AGENT_NAME,
            version=__version__,
            description="Remote printing, live telemetry & camera for Anycubic Cloud FDM printers (Kobra 2 / 3 / S1 / X)",
        )

    def _emit_ssdp_printer(
        self, printer_id: int, name: str, model: str = "", multi: bool = False
    ) -> None:
        ssdp_fn = self._callbacks.get("ssdp")
        if not callable(ssdp_fn):
            return
        display_name = f"ACCloud - {name}" if name else "ACCloud"
        payload = json.dumps(
            {
                "dev_name": display_name,
                "dev_id": str(printer_id),
                "dev_ip": "https://cloud-universe.anycubic.com",
                "dev_type": "",
                "dev_signal": "-50",
                "connect_type": "lan",
                "bind_state": "free",
                "sec_link": "",
                "ssdp_version": "",
                "connection_name": AGENT_NAME,
            }
        )
        try:
            ssdp_fn(payload)
        except Exception:
            pass

    def announce_printers(self, printers: Optional[List[PrinterSummary]] = None) -> None:
        """Push known Anycubic Cloud printers into OrcaSlicer's DeviceManager."""
        if printers:
            is_multi = len(printers) > 1
            for p in printers:
                self._emit_ssdp_printer(p.printer_id, p.name, p.model, multi=is_multi)
            return

        cfg = load_config(path=_CONFIG_FILE)
        if cfg.printer_id is not None:
            self._emit_ssdp_printer(
                cfg.printer_id,
                cfg.printer_name or "Anycubic Printer",
                "Anycubic Printer",
                multi=False,
            )

        if not cfg.token:
            return

        def _fetch_and_announce() -> None:
            try:
                client = AnycubicCloudClient(token=cfg.token)
                found = client.get_printers()
                is_multi = len(found) > 1
                for p in found:
                    self._emit_ssdp_printer(p.printer_id, p.name, p.model, multi=is_multi)
            except Exception:
                pass

        threading.Thread(target=_fetch_and_announce, daemon=True).start()

    def _emit_local_message(self, dev_id: str, payload: Dict[str, Any]) -> None:
        raw = json.dumps(payload)
        for key in ("local_message", "message"):
            fn = self._callbacks.get(key)
            if callable(fn):
                try:
                    fn(str(dev_id), raw)
                    return
                except Exception:
                    pass

    def _poll_live_summary(self, dev_id: str) -> Optional[PrinterSummary]:
        cfg = load_config(path=_CONFIG_FILE)
        pid_str = str(dev_id or self._selected_dev_id or (cfg.printer_id or ""))
        if not pid_str.isdigit():
            return None
        pid = int(pid_str)
        if not cfg.token:
            return self._summaries.get(pid)
        try:
            client = AnycubicCloudClient(token=cfg.token)
            summary = client.get_printer_status(pid)
            self._summaries[pid] = summary
            return summary
        except Exception:
            return self._summaries.get(pid)

    def _emit_push_status(
        self,
        dev_id: str,
        sequence_id: str = "1",
        summary: Optional[PrinterSummary] = None,
    ) -> None:
        did = str(dev_id or self._selected_dev_id or "0")
        cached = self._summaries.get(int(did)) if did.isdigit() else None
        st = summary or cached
        gcode_state = "IDLE"
        nozzle_temp = 25.0
        target_nozzle = 0.0
        bed_temp = 25.0
        target_bed = 0.0
        percent = 0
        remain_min = 0
        layer_num = 0
        total_layers = 0
        subtask_name = ""

        if st is not None:
            if st.status == "downloading":
                gcode_state = "PREPARE"
            elif st.status == "printing":
                gcode_state = "RUNNING"
            elif st.status == "paused":
                gcode_state = "PAUSE"
            else:
                gcode_state = "IDLE"
            if st.nozzle_temp is not None:
                nozzle_temp = st.nozzle_temp
            if st.target_nozzle_temp is not None:
                target_nozzle = st.target_nozzle_temp
            if st.bed_temp is not None:
                bed_temp = st.bed_temp
            if st.target_bed_temp is not None:
                target_bed = st.target_bed_temp
            percent = st.progress
            remain_min = st.remaining_time_min
            layer_num = st.current_layer
            total_layers = st.total_layers
            subtask_name = st.current_file

        self._emit_local_message(
            did,
            {
                "print": {
                    "command": "push_status",
                    "sequence_id": str(sequence_id),
                    "msg": 0,
                    "gcode_state": gcode_state,
                    "sdcard": True,
                    "home_flag": 256,
                    "nozzle_diameter": "0.4",
                    "nozzle_temper": nozzle_temp,
                    "nozzle_target_temper": target_nozzle,
                    "bed_temper": bed_temp,
                    "bed_target_temper": target_bed,
                    "mc_percent": percent,
                    "mc_remaining_time": remain_min,
                    "layer_num": layer_num,
                    "total_layer_num": total_layers,
                    "wifi_signal": "-50dBm",
                    "subtask_name": subtask_name,
                }
            },
        )

    def _start_heartbeat(self, dev_id: str) -> None:
        self._stop_heartbeat()
        self._heartbeat_stop = threading.Event()
        stop_ev = self._heartbeat_stop

        def _loop() -> None:
            seq = 2
            while not stop_ev.wait(10.0):
                summary = self._poll_live_summary(dev_id)
                self._emit_push_status(dev_id, sequence_id=str(seq), summary=summary)
                seq += 1

        self._heartbeat_thread = threading.Thread(target=_loop, daemon=True)
        self._heartbeat_thread.start()

    def _stop_heartbeat(self) -> None:
        self._heartbeat_stop.set()

    def _emit_printer_ready(self, dev_id: str, sequence_id: str = "1") -> None:
        """Send version + full push_status so OrcaSlicer marks the printer connected & ready."""
        did = str(dev_id or self._selected_dev_id or "0")
        cached = self._summaries.get(int(did)) if did.isdigit() else None
        fw_ver = (cached.firmware_version if cached and cached.firmware_version else "01.05.00.00")
        self._emit_local_message(
            did,
            {
                "info": {
                    "command": "get_version",
                    "sequence_id": str(sequence_id),
                    "result": "SUCCESS",
                    "module": [
                        {
                            "name": "ota",
                            "sw_ver": fw_ver,
                            "hw_ver": "1.0",
                            "sn": did,
                        },
                        {
                            "name": "mc",
                            "sw_ver": fw_ver,
                            "hw_ver": "1.0",
                            "sn": did,
                        },
                    ],
                }
            },
        )
        self._emit_local_message(
            did,
            {
                "info": {
                    "command": "get_capabilities",
                    "capabilities": {
                        "flags": {
                            "support_send_to_sd": True,
                            "support_timelapse": False,
                            "support_flow_calibration": False,
                        }
                    },
                }
            },
        )
        self._emit_push_status(did, sequence_id=sequence_id)

    # Required PrinterAgentBase lifecycle & callback hooks (pure virtual in C++)
    def connect_printer(self, params: Any) -> int:
        dev_id = str(getattr(params, "dev_id", "") or self._selected_dev_id or "")
        if dev_id:
            self._selected_dev_id = dev_id

        def _notify_connected() -> None:
            for key in ("local_connect", "connected"):
                fn = self._callbacks.get(key)
                if callable(fn):
                    try:
                        fn(0)
                    except TypeError:
                        try:
                            fn(dev_id, 0)
                        except Exception:
                            pass
                    except Exception:
                        pass
            self._poll_live_summary(dev_id)
            self._emit_printer_ready(dev_id)
            self._start_heartbeat(dev_id)

        threading.Timer(0.05, _notify_connected).start()
        return ORCA_SUCCESS

    def disconnect_printer(self) -> int:
        self._stop_heartbeat()
        return ORCA_SUCCESS

    def start_discovery(self, start: bool, sending: bool) -> bool:
        if start:
            self.announce_printers()
        return True

    def bind_detect(self, dev_ip: str, sec_link: str, detect: Any) -> int:
        return ORCA_ERROR_GENERIC

    def send_message(self, dev_id: str, json_str: str, qos: int, flag: int) -> int:
        self._handle_orca_command(dev_id, json_str)
        return ORCA_SUCCESS

    def send_message_to_printer(self, dev_id: str, json_str: str, qos: int, flag: int) -> int:
        self._handle_orca_command(dev_id, json_str)
        return ORCA_SUCCESS

    def _dispatch_cloud_control(self, dev_id: str, cmd: str, param: Any = None) -> None:
        cfg = load_config(path=_CONFIG_FILE)
        if not cfg.token:
            return
        pid_str = str(dev_id or self._selected_dev_id or (cfg.printer_id or ""))
        if not pid_str.isdigit():
            return
        pid = int(pid_str)
        cached = self._summaries.get(pid)
        project_id = cached.project_id if cached and cached.printer_id == pid else 0
        try:
            client = AnycubicCloudClient(token=cfg.token)
            if cmd == "pause":
                client.pause_print(printer_id=pid, project_id=project_id)
            elif cmd == "resume":
                client.resume_print(printer_id=pid, project_id=project_id)
            elif cmd == "stop":
                client.stop_print(printer_id=pid, project_id=project_id)
            elif cmd == "print_speed":
                # OrcaSlicer speed levels: 1=Silent, 2=Standard, 3=Sport
                speed_val = int(str(param)) if str(param).isdigit() else 2
                speed_mode = max(1, min(3, speed_val))
                client.update_print_settings(
                    printer_id=pid,
                    project_id=project_id,
                    settings={"print_speed_mode": speed_mode},
                )
            summary = self._poll_live_summary(pid_str)
            self._emit_push_status(pid_str, summary=summary)
            print(
                f"[OrcaCubic] Control ok: cmd={cmd} printer={pid} project_id={project_id}",
                file=sys.stderr,
                flush=True,
            )
        except Exception as exc:
            print(
                f"[OrcaCubic] Control failed: cmd={cmd} printer={pid} project_id={project_id} err={exc}",
                file=sys.stderr,
                flush=True,
            )

    def _handle_orca_command(self, dev_id: str, json_str: str) -> None:
        try:
            msg = json.loads(json_str) if json_str else {}
        except ValueError:
            return
        if not isinstance(msg, dict):
            return
        info = msg.get("info")
        pushing = msg.get("pushing")
        print_cmd = msg.get("print")

        if (isinstance(info, dict) and info.get("command") == "get_version") or (
            isinstance(pushing, dict) and pushing.get("command") in ("pushall", "start")
        ):
            seq = (
                (info.get("sequence_id") if isinstance(info, dict) else None)
                or (pushing.get("sequence_id") if isinstance(pushing, dict) else None)
                or "1"
            )
            def _refresh_and_emit() -> None:
                self._poll_live_summary(dev_id)
                self._emit_printer_ready(dev_id, str(seq))

            threading.Thread(target=_refresh_and_emit, daemon=True).start()
            return

        if isinstance(print_cmd, dict):
            cmd = str(print_cmd.get("command") or "")
            if cmd in ("pause", "resume", "stop", "print_speed"):
                param = print_cmd.get("param")
                threading.Thread(
                    target=lambda: self._dispatch_cloud_control(dev_id, cmd, param),
                    daemon=True,
                ).start()

    def get_camera_url(self) -> str:
        return ""

    def fetch_filament_info(self, dev_id: str, sync_mode: Any) -> bool:
        return False

    def check_cert(self) -> int:
        return ORCA_SUCCESS

    def install_device_cert(self, dev_id: str, lan_only: bool) -> None:
        return None

    def ping_bind(self, ping_code: str) -> int:
        return ORCA_ERROR_GENERIC

    def bind(self, *args: Any) -> int:
        return ORCA_ERROR_GENERIC

    def unbind(self, dev_id: str) -> int:
        return ORCA_ERROR_GENERIC

    def get_hms_snapshot(self, dev_id: str, file_name: str, callback: Any) -> int:
        return ORCA_ERROR_GENERIC

    def request_bind_ticket(self) -> tuple:
        return (ORCA_ERROR_GENERIC, "")

    def set_server_callback(self, fn: Any) -> int:
        self._callbacks["server"] = fn
        return ORCA_SUCCESS

    def set_on_ssdp_msg_fn(self, fn: Any) -> int:
        self._callbacks["ssdp"] = fn
        if callable(fn):
            self.announce_printers()
        return ORCA_SUCCESS

    def set_on_printer_connected_fn(self, fn: Any) -> int:
        self._callbacks["connected"] = fn
        return ORCA_SUCCESS

    def set_on_subscribe_failure_fn(self, fn: Any) -> int:
        self._callbacks["subscribe_failure"] = fn
        return ORCA_SUCCESS

    def set_on_message_fn(self, fn: Any) -> int:
        self._callbacks["message"] = fn
        return ORCA_SUCCESS

    def set_on_user_message_fn(self, fn: Any) -> int:
        self._callbacks["user_message"] = fn
        return ORCA_SUCCESS

    def set_on_local_connect_fn(self, fn: Any) -> int:
        self._callbacks["local_connect"] = fn
        return ORCA_SUCCESS

    def set_on_local_message_fn(self, fn: Any) -> int:
        self._callbacks["local_message"] = fn
        return ORCA_SUCCESS

    def set_queue_on_main_fn(self, fn: Any) -> int:
        self._callbacks["queue_on_main"] = fn
        return ORCA_SUCCESS

    def command_ams_refresh_rfid(self, *args: Any) -> int:
        return -7010

    def command_ams_calibrate(self, *args: Any) -> int:
        return -7010

    def command_ams_select_tray(self, *args: Any) -> int:
        return -7010

    def command_start_camera(self, *args: Any) -> int:
        return -7010

    def command_xyz_abs(self, *args: Any) -> int:
        return -7010

    def command_auto_leveling(self, *args: Any) -> int:
        return -7010

    def command_go_home(self, *args: Any) -> int:
        return -7010

    def command_set_bed(self, *args: Any) -> int:
        return -7010

    def command_set_nozzle(self, *args: Any) -> int:
        return -7010

    def command_axis_control(self, *args: Any) -> int:
        return -7010

    def start_local_print_with_record(
        self, params: Any, update_fn: Any, cancel_fn: Any, wait_fn: Any = None
    ) -> int:
        return self.start_print(params, update_fn, cancel_fn, wait_fn)

    def start_sdcard_print(
        self, params: Any, update_fn: Any, cancel_fn: Any
    ) -> int:
        return self.start_print(params, update_fn, cancel_fn)

    def get_user_selected_machine(self) -> str:
        if self._selected_dev_id:
            return self._selected_dev_id
        cfg = load_config(path=_CONFIG_FILE)
        return str(cfg.printer_id) if cfg.printer_id is not None else ""

    def set_user_selected_machine(self, dev_id: str) -> int:
        self._selected_dev_id = str(dev_id or "")
        return ORCA_SUCCESS

    def _run_job(
        self,
        params: Any,
        force_upload_only: bool,
        update_fn: Any = None,
        cancel_fn: Any = None,
    ) -> int:
        def report(pct: int, msg: str) -> None:
            pct_i = max(0, min(100, int(pct)))
            if callable(update_fn):
                # OrcaSlicer PrintJob::update_fn(stage, code, info):
                # stage 0=Create(20%), 1=Upload(30..70% via code 0..100 + info),
                # 4=Sending(97%), 5=Finished(100%).
                if pct_i < 10:
                    stage, code, info = 0, 0, str(msg)
                elif pct_i < 88:
                    upload_pct = max(0, min(100, round((pct_i - 10) * 100 / 78)))
                    stage, code, info = 1, upload_pct, str(msg)
                elif pct_i < 100:
                    stage, code, info = 4, 0, str(msg)
                else:
                    stage, code, info = 5, 0, "1"
                try:
                    update_fn(stage, code, info)
                except TypeError:
                    try:
                        update_fn(pct_i, str(msg))
                    except Exception:
                        pass
            if _ACTIVE_PAGE is not None:
                try:
                    _ACTIVE_PAGE.post_message(
                        {
                            "type": "upload_progress",
                            "active": pct_i < 100,
                            "pct": pct_i,
                            "text": str(msg),
                        }
                    )
                except Exception:
                    pass

        def is_cancelled() -> bool:
            if callable(cancel_fn):
                try:
                    return bool(cancel_fn())
                except Exception:
                    return False
            return False

        cfg = load_config(path=_CONFIG_FILE)
        if not cfg.token:
            report(
                0,
                "Anycubic Cloud sign-in required (open the OrcaCubic tab).",
            )
            return ORCA_ERROR_AUTH

        tmp_to_cleanup: Optional[Path] = None
        try:
            gcode_path, tmp_to_cleanup = _extract_gcode_path(params)
            remote_name = _extract_remote_name(params, gcode_path)
            if remote_name.lower().startswith("verify_job"):
                print(
                    f"[OrcaCubic] Skipping OrcaSlicer probe file: {remote_name}",
                    file=sys.stderr,
                    flush=True,
                )
                return ORCA_SUCCESS
            print(
                f"[OrcaCubic] Starting job: file={remote_name} size={gcode_path.stat().st_size} "
                f"upload_only={force_upload_only} mode={cfg.default_mode}",
                file=sys.stderr,
                flush=True,
            )
            client = AnycubicCloudClient(token=cfg.token)

            report(2, "Finding printer in Anycubic Cloud...")
            param_dev_id = getattr(params, "dev_id", "")
            if isinstance(param_dev_id, str) and param_dev_id.strip().isdigit():
                cfg.printer_id = int(param_dev_id.strip())
            printer = _resolve_target_printer(client, cfg)

            if force_upload_only:
                should_start_print = (cfg.send_action == "print")
            else:
                should_start_print = (cfg.print_plate_action != "upload_only")
            record_timelapse = bool(getattr(params, "task_record_timelapse", False))
            task_settings: Dict[str, Any] = {
                "ai_detect": bool(cfg.task_ai_detect),
                "camera_timelapse": bool(record_timelapse or cfg.task_camera_timelapse),
            }
            if cfg.task_auto_leveling:
                task_settings["auto_leveling"] = True
            if cfg.task_flow_calibration:
                task_settings["flow_calibration"] = True
            if cfg.task_vibration_comp:
                task_settings["vibration_compensation"] = True
            ams_box_mapping: Optional[List[Dict[str, Any]]] = None
            if should_start_print and cfg.ace_auto_map:
                mcb_for_map = list(printer.multi_color_box or [])
                try:
                    live_printer = client.get_printer_status(printer.printer_id)
                    if live_printer.multi_color_box:
                        mcb_for_map = merge_multi_color_box(
                            mcb_for_map, live_printer.multi_color_box
                        )
                except AnycubicError:
                    pass
                if mcb_for_map:
                    try:
                        with gcode_path.open("rb") as gfp:
                            gfp.seek(0, os.SEEK_END)
                            size = gfp.tell()
                            gfp.seek(max(0, size - 8192))
                            tail_txt = gfp.read().decode("utf-8", errors="replace")
                        for line in reversed(tail_txt.splitlines()):
                            if line.startswith("; paint_info ="):
                                raw_pi = line.split("=", 1)[1].strip()
                                pi = json.loads(raw_pi)
                                if isinstance(pi, list):
                                    mapped = build_ams_box_mapping(pi, mcb_for_map)
                                    if mapped:
                                        ams_box_mapping = mapped
                                break
                    except Exception:
                        ams_box_mapping = None
            res = client.upload_and_print(
                printer_id=printer.printer_id,
                file_path=gcode_path,
                remote_name=remote_name,
                start_print=should_start_print,
                camera_timelapse=bool(record_timelapse or cfg.task_camera_timelapse),
                ams_box_mapping=ams_box_mapping,
                progress_cb=report,
                cancel_cb=is_cancelled,
                is_delete_file=not cfg.keep_file_on_print,
                task_settings=task_settings,
            )
            ams_log = (
                f" ams={[m['ams_index'] for m in ams_box_mapping]}"
                if ams_box_mapping
                else ""
            )
            print(
                f"[OrcaCubic] Job finished: printer={printer.printer_id} file_id={res.get('file_id')} "
                f"started={res.get('started')}{ams_log}",
                file=sys.stderr,
                flush=True,
            )
            action_text = (
                f"Print started on {printer.name}"
                if should_start_print
                else f"File uploaded to Anycubic Cloud ({printer.name})"
            )
            report(100, action_text)
            if _ACTIVE_PAGE is not None:
                if should_start_print:
                    _ACTIVE_PAGE.trigger_status_refresh(notice=action_text)
                else:
                    _ACTIVE_PAGE.trigger_files_refresh(notice=action_text)
            return ORCA_SUCCESS
        except AnycubicTokenExpiredError as exc:
            print(f"[OrcaCubic] Token expired: {exc}", file=sys.stderr, flush=True)
            report(0, str(exc))
            return ORCA_ERROR_AUTH
        except AnycubicAuthError as exc:
            print(f"[OrcaCubic] Auth error: {exc}", file=sys.stderr, flush=True)
            report(0, str(exc))
            return ORCA_ERROR_AUTH
        except AnycubicError as exc:
            msg = str(exc)
            print(f"[OrcaCubic] Cloud error: {msg}", file=sys.stderr, flush=True)
            report(0, msg)
            if "cancelled" in msg.lower() or "canceled" in msg.lower() or "отменена" in msg.lower():
                return ORCA_ERROR_CANCELLED
            return ORCA_ERROR_GENERIC
        except Exception as exc:
            print(f"[OrcaCubic] Unexpected error: {exc!r}", file=sys.stderr, flush=True)
            report(0, f"Unexpected OrcaCubic error: {exc}")
            return ORCA_ERROR_GENERIC
        finally:
            if _ACTIVE_PAGE is not None:
                try:
                    _ACTIVE_PAGE.post_message(
                        {"type": "upload_progress", "active": False, "pct": 100, "text": ""}
                    )
                except Exception:
                    pass
            if tmp_to_cleanup is not None:
                try:
                    tmp_to_cleanup.write_bytes(b"")
                except OSError:
                    pass

    def start_print(
        self, params: Any, update_fn: Any, cancel_fn: Any, wait_fn: Any = None
    ) -> int:
        return self._run_job(
            params=params,
            force_upload_only=False,
            update_fn=update_fn,
            cancel_fn=cancel_fn,
        )

    def start_local_print(
        self, params: Any, update_fn: Any, cancel_fn: Any
    ) -> int:
        return self._run_job(
            params=params,
            force_upload_only=False,
            update_fn=update_fn,
            cancel_fn=cancel_fn,
        )

    def start_send_gcode_to_sdcard(
        self, params: Any, update_fn: Any, cancel_fn: Any, wait_fn: Any = None
    ) -> int:
        return self._run_job(
            params=params,
            force_upload_only=True,
            update_fn=update_fn,
            cancel_fn=cancel_fn,
        )


_PAGE_HTML = """<!DOCTYPE html>
<html lang="ru">
<head>
<meta charset="utf-8">
<title>OrcaCubic — Anycubic Cloud</title>
<style>
  :root {
    --bg: #14161a;
    --sidebar: #1a1d22;
    --card: #21252b;
    --surface: #282d35;
    --border: #323741;
    --text: #edf0f5;
    --muted: #8f98a6;
    --accent: #00b894;
    --accent-hover: #00cfa6;
    --danger: #e5534b;
    --warn: #f5b942;
    --info: #58a6ff;
  }
  * { box-sizing: border-box; }
  html, body {
    height: 100%;
    margin: 0;
    overflow: hidden;
    font-family: -apple-system, BlinkMacSystemFont, "SF Pro Text", "Segoe UI", Roboto, sans-serif;
    background: var(--bg);
    color: var(--text);
    font-size: 14px;
    line-height: 1.45;
  }
  .app-shell {
    display: flex;
    height: 100%;
    width: 100%;
    overflow: hidden;
  }
  .sidebar {
    width: 220px;
    flex: 0 0 220px;
    background: var(--sidebar);
    border-right: 1px solid var(--border);
    display: flex;
    flex-direction: column;
    height: 100%;
    padding: 16px 12px 14px;
    gap: 14px;
    user-select: none;
  }
  .brand {
    display: flex;
    align-items: center;
    gap: 10px;
    padding: 2px 6px;
  }
  .brand-logo {
    width: 32px;
    height: 32px;
    border-radius: 9px;
    background: rgba(0, 184, 148, 0.14);
    border: 1px solid rgba(0, 184, 148, 0.35);
    display: flex;
    align-items: center;
    justify-content: center;
    flex-shrink: 0;
  }
  .brand-title { font-size: 15px; font-weight: 700; letter-spacing: -0.01em; line-height: 1.2; }
  .brand-sub { font-size: 11px; color: var(--muted); }
  .side-printer {
    display: flex;
    align-items: center;
    gap: 10px;
    padding: 9px 10px;
    border-radius: 10px;
    background: var(--card);
    border: 1px solid var(--border);
    cursor: pointer;
    transition: border-color 0.15s ease, background 0.15s ease;
  }
  .side-printer:hover { border-color: var(--accent); background: var(--surface); }
  .side-printer-thumb {
    width: 32px;
    height: 32px;
    border-radius: 7px;
    background: var(--surface);
    border: 1px solid var(--border);
    overflow: hidden;
    flex-shrink: 0;
    display: flex;
    align-items: center;
    justify-content: center;
  }
  .side-printer-info { min-width: 0; flex: 1; }
  .side-printer-name {
    font-size: 12px;
    font-weight: 600;
    line-height: 1.25;
    word-break: break-word;
  }
  .side-printer-status {
    display: flex;
    align-items: center;
    gap: 5px;
    font-size: 11px;
    color: var(--muted);
    margin-top: 2px;
  }
  .status-dot {
    width: 7px;
    height: 7px;
    border-radius: 50%;
    background: var(--muted);
    flex-shrink: 0;
  }
  .status-dot.idle { background: var(--accent); }
  .status-dot.printing { background: var(--warn); }
  .status-dot.paused { background: var(--warn); }
  .status-dot.downloading { background: var(--info); }
  .status-dot.offline { background: var(--danger); }
  .nav-list {
    display: flex;
    flex-direction: column;
    gap: 4px;
    flex: 1;
    overflow-y: auto;
  }
  .nav-btn {
    display: flex;
    align-items: center;
    gap: 10px;
    width: 100%;
    padding: 9px 11px;
    border-radius: 9px;
    border: 1px solid transparent;
    background: transparent;
    color: var(--muted);
    font-size: 13px;
    font-weight: 600;
    text-align: left;
    cursor: pointer;
    position: relative;
    transition: background 0.15s ease, color 0.15s ease;
  }
  .nav-btn:hover { background: rgba(255, 255, 255, 0.04); color: var(--text); }
  .nav-btn.active {
    background: rgba(0, 184, 148, 0.12);
    color: var(--text);
    border-color: rgba(0, 184, 148, 0.25);
  }
  .nav-btn.active::before {
    content: "";
    position: absolute;
    left: -1px;
    top: 7px;
    bottom: 7px;
    width: 3px;
    border-radius: 0 3px 3px 0;
    background: var(--accent);
  }
  .nav-btn svg { width: 16px; height: 16px; flex-shrink: 0; opacity: 0.85; }
  .nav-btn.active svg { color: var(--accent); opacity: 1; }
  .nav-label { flex: 1; min-width: 0; white-space: nowrap; overflow: hidden; text-overflow: ellipsis; }
  .nav-badge {
    font-size: 11px;
    font-weight: 700;
    padding: 1px 7px;
    border-radius: 999px;
    background: var(--surface);
    color: var(--muted);
    font-variant-numeric: tabular-nums;
  }
  .nav-btn.active .nav-badge { background: rgba(0, 184, 148, 0.2); color: #7ef5dc; }
  .side-footer {
    border-top: 1px solid var(--border);
    padding-top: 12px;
    display: flex;
    align-items: center;
    justify-content: space-between;
    gap: 8px;
  }
  .side-auth {
    font-size: 12px;
    color: var(--muted);
    white-space: nowrap;
    overflow: hidden;
    text-overflow: ellipsis;
    cursor: pointer;
    flex: 1;
    min-width: 0;
  }
  .side-auth:hover { color: var(--text); }
  .main-col {
    flex: 1;
    min-width: 0;
    display: flex;
    flex-direction: column;
    height: 100%;
    background: var(--bg);
  }
  .topbar {
    height: 52px;
    flex: 0 0 52px;
    border-bottom: 1px solid var(--border);
    background: var(--sidebar);
    padding: 0 24px;
    display: flex;
    align-items: center;
    justify-content: space-between;
    gap: 12px;
  }
  .topbar-left { display: flex; align-items: baseline; gap: 12px; min-width: 0; }
  .topbar-title { font-size: 16px; font-weight: 700; margin: 0; white-space: nowrap; }
  .topbar-right { display: flex; align-items: center; gap: 10px; flex-shrink: 0; }
  .workspace {
    flex: 1;
    overflow-y: auto;
    padding: 20px 24px 28px;
  }
  .tab-panel { display: none; }
  .tab-panel.active { display: block; }
  .card {
    background: var(--card);
    border: 1px solid var(--border);
    border-radius: 12px;
    padding: 18px 20px;
  }
  h1 { margin: 0 0 4px 0; font-size: 20px; }
  h2 { margin: 0 0 12px 0; font-size: 15px; font-weight: 700; color: var(--text); }
  h3 { margin: 0 0 10px 0; font-size: 14px; font-weight: 600; color: var(--text); }
  .sub { color: var(--muted); font-size: 13px; margin: 0; }
  .row { display: flex; gap: 10px; align-items: center; flex-wrap: wrap; }
  .tabular { font-variant-numeric: tabular-nums; }
  button {
    background: var(--accent);
    color: #071411;
    border: none;
    border-radius: 8px;
    padding: 8px 14px;
    font-weight: 600;
    cursor: pointer;
    font-size: 13px;
    transition: background 0.15s ease, opacity 0.15s ease;
  }
  button:hover { background: var(--accent-hover); }
  button.secondary {
    background: var(--surface);
    color: var(--text);
    border: 1px solid var(--border);
  }
  button.secondary:hover { background: #323842; }
  button.danger { background: var(--danger); color: #fff; }
  button.danger:hover { background: #d6453d; }
  button.sm { padding: 5px 10px; font-size: 12px; border-radius: 7px; }
  button:disabled { opacity: 0.45; cursor: not-allowed; }
  input[type="password"], input[type="text"], input[type="number"], select, textarea {
    background: var(--bg);
    color: var(--text);
    border: 1px solid var(--border);
    border-radius: 8px;
    padding: 7px 10px;
    font-size: 13px;
  }
  input[type="password"], input[type="text"] { flex: 1; min-width: 180px; }
  input:focus, select:focus, textarea:focus { outline: none; border-color: var(--accent); }
  .banner {
    padding: 10px 24px;
    font-size: 13px;
    display: none;
    border-bottom: 1px solid transparent;
    flex-shrink: 0;
  }
  .banner.show { display: block; }
  .banner.err { background: rgba(229, 83, 75, 0.15); border-bottom-color: rgba(229, 83, 75, 0.4); color: #ffb4ae; }
  .banner.ok { background: rgba(0, 184, 148, 0.14); border-bottom-color: rgba(0, 184, 148, 0.35); color: #8cf3dc; }
  .banner.info { background: rgba(88, 166, 255, 0.14); border-bottom-color: rgba(88, 166, 255, 0.35); color: #a8d1ff; }
  .badge {
    font-size: 12px;
    padding: 3px 10px;
    border-radius: 999px;
    font-weight: 600;
    white-space: nowrap;
    font-variant-numeric: tabular-nums;
  }
  .badge.idle { background: rgba(0, 184, 148, 0.18); color: #55efc4; }
  .badge.downloading { background: rgba(88, 166, 255, 0.2); color: #79c0ff; }
  .badge.printing { background: rgba(245, 185, 66, 0.2); color: #ffd97d; }
  .badge.paused { background: rgba(245, 185, 66, 0.24); color: #ffd97d; }
  .badge.offline { background: rgba(229, 83, 75, 0.2); color: #ff9c95; }
  .progress-track {
    width: 100%;
    height: 10px;
    background: var(--bg);
    border: 1px solid var(--border);
    border-radius: 999px;
    overflow: hidden;
    margin: 12px 0;
  }
  .progress-fill {
    height: 100%;
    background: var(--accent);
    width: 0%;
    transition: width 0.3s ease;
  }
  .dash-grid {
    display: grid;
    grid-template-columns: minmax(420px, 1.05fr) minmax(420px, 1fr);
    gap: 20px;
    align-items: start;
  }
  .dash-col { display: flex; flex-direction: column; gap: 16px; min-width: 0; }
  .printer-hero {
    display: flex;
    align-items: center;
    gap: 14px;
    margin-bottom: 12px;
  }
  .hero-thumb {
    width: 76px;
    height: 76px;
    border-radius: 12px;
    background: var(--surface);
    border: 1px solid var(--border);
    overflow: hidden;
    flex-shrink: 0;
    display: flex;
    align-items: center;
    justify-content: center;
    padding: 4px;
  }
  .hero-info { flex: 1; min-width: 0; }
  .hero-title-row { display: flex; align-items: flex-start; justify-content: space-between; gap: 10px; }
  .hero-title { margin: 0; font-size: 18px; font-weight: 700; line-height: 1.25; word-break: break-word; }
  .stats-grid {
    display: grid;
    grid-template-columns: repeat(3, minmax(0, 1fr));
    gap: 8px;
    margin-top: 12px;
  }
  .stat-box, .stat {
    background: var(--surface);
    border: 1px solid var(--border);
    border-radius: 9px;
    padding: 9px 11px;
    font-variant-numeric: tabular-nums;
  }
  .stat-label { font-size: 11px; color: var(--muted); white-space: nowrap; overflow: hidden; text-overflow: ellipsis; }
  .stat-val { font-size: 15px; font-weight: 700; margin-top: 3px; white-space: nowrap; font-variant-numeric: tabular-nums; }
  .thermal-rows { display: flex; flex-direction: column; gap: 10px; }
  .thermal-row {
    display: flex;
    align-items: center;
    gap: 8px;
    background: var(--surface);
    border: 1px solid var(--border);
    border-radius: 9px;
    padding: 8px 12px;
  }
  .thermal-label { width: 84px; font-size: 13px; font-weight: 600; color: var(--text); flex-shrink: 0; }
  .thermal-input { width: 76px; text-align: right; font-variant-numeric: tabular-nums; }
  .thermal-unit { font-size: 12px; color: var(--muted); width: 22px; }
  .cam-placeholder {
    aspect-ratio: 16 / 9;
    width: 100%;
    background: var(--bg);
    border: 1px dashed var(--border);
    border-radius: 10px;
    display: flex;
    flex-direction: column;
    align-items: center;
    justify-content: center;
    gap: 10px;
    padding: 20px;
    text-align: center;
    color: var(--muted);
  }
  .cam-viewport {
    width: 100%;
    aspect-ratio: 16 / 9;
    max-height: 540px;
    background: #000;
    border-radius: 10px;
    overflow: hidden;
    position: relative;
  }
  .printers-grid {
    display: grid;
    grid-template-columns: repeat(auto-fill, minmax(310px, 1fr));
    gap: 14px;
    margin-top: 14px;
  }
  .printer-card {
    background: var(--card);
    border: 1px solid var(--border);
    border-radius: 12px;
    padding: 14px 16px;
    display: flex;
    gap: 14px;
    align-items: center;
    cursor: pointer;
    transition: border-color 0.15s ease, background 0.15s ease, transform 0.1s ease;
  }
  .printer-card:hover { border-color: #4a5260; background: var(--surface); }
  .printer-card.selected {
    border-color: var(--accent);
    background: rgba(0, 184, 148, 0.08);
  }
  .printer-card-thumb {
    width: 56px;
    height: 56px;
    border-radius: 10px;
    background: var(--surface);
    border: 1px solid var(--border);
    overflow: hidden;
    flex-shrink: 0;
    display: flex;
    align-items: center;
    justify-content: center;
    padding: 4px;
  }
  .printer-card-body { flex: 1; min-width: 0; }
  .printer-card-head { display: flex; align-items: flex-start; justify-content: space-between; gap: 8px; }
  .printer-card-name { font-size: 14px; font-weight: 700; line-height: 1.25; word-break: break-word; }
  .selected-pill {
    display: inline-block;
    font-size: 10px;
    font-weight: 700;
    text-transform: uppercase;
    letter-spacing: 0.04em;
    padding: 2px 7px;
    border-radius: 999px;
    background: rgba(0, 184, 148, 0.2);
    color: #6ef5d8;
    margin-top: 6px;
  }
  .storage-track {
    width: 100%;
    height: 8px;
    background: var(--bg);
    border: 1px solid var(--border);
    border-radius: 999px;
    overflow: hidden;
    margin-top: 8px;
  }
  .storage-fill {
    height: 100%;
    width: 0%;
    background: var(--accent);
    transition: width 0.3s ease, background 0.3s ease;
  }
  .files-list { display: flex; flex-direction: column; gap: 10px; margin-top: 14px; }
  .file-row {
    background: var(--card);
    border: 1px solid var(--border);
    border-radius: 10px;
    padding: 12px 16px;
    display: flex;
    align-items: center;
    justify-content: space-between;
    gap: 12px;
  }
  .file-row:hover { border-color: #444b57; }
  .file-row.is-dir { cursor: pointer; }
  .file-row.is-dir:hover { border-color: var(--accent); background: #262b33; }
  .seg-tabs {
    display: inline-flex;
    align-items: center;
    gap: 4px;
    padding: 3px;
    border-radius: 10px;
    background: var(--bg);
    border: 1px solid var(--border);
  }
  .seg-tab {
    background: transparent;
    color: var(--muted);
    border: none;
    border-radius: 7px;
    padding: 6px 12px;
    font-size: 12px;
    font-weight: 600;
    cursor: pointer;
  }
  .seg-tab:hover { color: var(--text); background: var(--surface); }
  .seg-tab.active { background: var(--accent); color: #0c120e; }
  .file-path-bar {
    display: flex;
    align-items: center;
    gap: 8px;
    margin-top: 10px;
    padding: 7px 10px;
    border-radius: 8px;
    background: var(--bg);
    border: 1px solid var(--border);
    font-size: 12px;
    font-family: ui-monospace, SFMono-Regular, Menlo, monospace;
    color: var(--muted);
  }
  .mesh-split {
    display: grid;
    grid-template-columns: minmax(480px, 1.45fr) minmax(260px, 1fr);
    gap: 18px;
    align-items: start;
  }
  .account-grid {
    display: flex;
    flex-direction: column;
    align-items: flex-start;
    gap: 16px;
    max-width: 680px;
  }
  .account-grid > .card {
    width: 100%;
    text-align: left;
  }
  .settings-field {
    display: flex;
    flex-wrap: wrap;
    align-items: center;
    gap: 10px 14px;
    margin-bottom: 12px;
  }
  .settings-field-label {
    min-width: 210px;
    font-size: 13px;
    color: var(--muted);
  }
  .settings-checks {
    display: flex;
    flex-direction: column;
    align-items: flex-start;
    gap: 8px;
  }
  .update-banner {
    display: none;
    align-items: center;
    justify-content: space-between;
    gap: 12px;
    padding: 10px 22px;
    background: rgba(0, 184, 148, 0.14);
    border-bottom: 1px solid rgba(0, 184, 148, 0.45);
    color: #b7f7e7;
    font-size: 13px;
    flex-shrink: 0;
  }
  .update-banner.show { display: flex; }
  .empty-state {
    max-width: 480px;
    margin: 48px auto;
    text-align: center;
    padding: 32px 28px;
  }
  details { margin-top: 10px; }
  summary { cursor: pointer; color: var(--muted); font-size: 13px; }
  @media (max-width: 1100px) {
    .sidebar { width: 190px; flex-basis: 190px; }
  }
  @media (max-width: 960px) {
    .dash-grid, .mesh-split { grid-template-columns: 1fr; }
    .stats-grid { grid-template-columns: repeat(3, minmax(0, 1fr)); }
  }
</style>
</head>
<body>
<div class="app-shell">
  <aside class="sidebar">
    <div class="brand">
      <div class="brand-logo" aria-hidden="true">
        <svg viewBox="0 0 24 24" width="18" height="18" fill="none" stroke="#00b894" stroke-width="2" stroke-linecap="round" stroke-linejoin="round">
          <path d="M12 3L4 7.5v9L12 21l8-4.5v-9L12 3z"/><path d="M12 12l8-4.5M12 12v9M12 12L4 7.5"/>
        </svg>
      </div>
      <div>
        <div class="brand-title">OrcaCubic</div>
        <div class="brand-sub">Anycubic Cloud</div>
      </div>
    </div>

    <div class="side-printer" onclick="switchTab('dashboard')" title="Dashboard">
      <div id="sidePrinterThumb" class="side-printer-thumb"></div>
      <div class="side-printer-info">
        <div id="sidePrinterName" class="side-printer-name" data-i18n="no_printer_selected">No printer</div>
        <div class="side-printer-status">
          <span id="sidePrinterDot" class="status-dot"></span>
          <span id="sidePrinterState">—</span>
        </div>
      </div>
    </div>

    <nav class="nav-list">
      <button id="nav-dashboard" class="nav-btn active" onclick="switchTab('dashboard')">
        <svg viewBox="0 0 24 24" fill="none" stroke="currentColor" stroke-width="2"><rect x="3" y="3" width="7" height="9" rx="1.5"/><rect x="14" y="3" width="7" height="5" rx="1.5"/><rect x="14" y="12" width="7" height="9" rx="1.5"/><rect x="3" y="16" width="7" height="5" rx="1.5"/></svg>
        <span class="nav-label" data-i18n="nav_dashboard">Dashboard</span>
      </button>
      <button id="nav-printers" class="nav-btn" onclick="switchTab('printers')">
        <svg viewBox="0 0 24 24" fill="none" stroke="currentColor" stroke-width="2"><rect x="4" y="4" width="16" height="16" rx="2"/><path d="M8 9h8M12 9v4M7 16h10"/></svg>
        <span class="nav-label" data-i18n="nav_printers">Printers</span>
        <span id="navPrintersCount" class="nav-badge">0</span>
      </button>
      <button id="nav-files" class="nav-btn" onclick="switchTab('files')">
        <svg viewBox="0 0 24 24" fill="none" stroke="currentColor" stroke-width="2"><path d="M14 2H6a2 2 0 0 0-2 2v16a2 2 0 0 0 2 2h12a2 2 0 0 0 2-2V8z"/><polyline points="14 2 14 8 20 8"/></svg>
        <span class="nav-label" data-i18n="nav_files">File Manager</span>
        <span id="navFilesCount" class="nav-badge">0</span>
      </button>
      <button id="nav-history" class="nav-btn" onclick="switchTab('history')">
        <svg viewBox="0 0 24 24" fill="none" stroke="currentColor" stroke-width="2"><circle cx="12" cy="12" r="9"/><polyline points="12 7 12 12 15 15"/></svg>
        <span class="nav-label" data-i18n="nav_history">History</span>
      </button>
      <button id="nav-mesh" class="nav-btn" onclick="switchTab('mesh')">
        <svg viewBox="0 0 24 24" fill="none" stroke="currentColor" stroke-width="2"><path d="M3 17l9-5 9 5-9 5-9-5z"/><path d="M3 12l9-5 9 5"/></svg>
        <span class="nav-label" data-i18n="nav_mesh">Bed Mesh</span>
      </button>
      <button id="nav-account" class="nav-btn" onclick="switchTab('account')">
        <svg viewBox="0 0 24 24" fill="none" stroke="currentColor" stroke-width="2"><circle cx="12" cy="8" r="4"/><path d="M5 20a7 7 0 0 1 14 0"/></svg>
        <span class="nav-label" data-i18n="nav_account">Settings</span>
      </button>
    </nav>

    <div class="side-footer">
      <div id="sideAuthText" class="side-auth" onclick="switchTab('account')" data-i18n="checking_status">Checking status...</div>
      <button id="btnLang" class="secondary sm" onclick="toggleLanguage()" title="Switch language / Сменить язык">EN / RU</button>
    </div>
  </aside>

  <div class="main-col">
    <header class="topbar">
      <div class="topbar-left">
        <h1 id="topBarTitle" class="topbar-title" data-i18n="nav_dashboard">Dashboard</h1>
        <span id="lastUpdated" class="sub tabular" style="font-size:12px;"></span>
      </div>
      <div class="topbar-right">
        <select id="topPrinterSelect" style="display:none; min-width:170px;" onchange="selectPrinterFromTop(this.value)"></select>
        <button id="btnRefresh" class="secondary sm" data-i18n="btn_refresh" onclick="refreshPrinters()">Refresh</button>
      </div>
    </header>

    <div id="banner" class="banner"></div>
    <div id="updateBanner" class="update-banner">
      <a id="updateBannerLink" href="https://cloud.orcaslicer.com/app/plugins/plugin-hub/33add895-117e-47ea-a4b1-b0d2650b5e0c" onclick="openUpdatePage(); return false;" style="color:inherit; text-decoration:none; display:flex; align-items:center; gap:10px; flex:1; cursor:pointer;">
        <span id="updateBannerText"></span>
        <span style="padding:2px 8px; border-radius:999px; font-size:11px; font-weight:600; background:rgba(0,184,148,0.22); border:1px solid rgba(0,184,148,0.5); color:#7ef0d6; white-space:nowrap;" data-i18n="update_open_hub">What's new ↗</span>
      </a>
      <button class="secondary sm" style="padding:3px 9px;" onclick="dismissUpdateBanner()" title="Close">✕</button>
    </div>

    <main class="workspace">
      <section id="tab-dashboard" class="tab-panel active">
        <div id="dashEmptyState" class="card empty-state" style="display:none;">
          <h2 id="dashEmptyTitle" data-i18n="dash_empty_title">Connect Anycubic Cloud</h2>
          <p id="dashEmptyDesc" class="sub" style="margin-bottom:16px;" data-i18n="dash_empty_desc">Sign in to monitor your printers, control temperatures, and view live camera streams.</p>
          <div class="row" style="justify-content:center;">
            <button id="btnDashLogin" data-i18n="btn_login" onclick="send({action:'login_window'})">Sign in to Anycubic Cloud</button>
            <button id="btnDashAccount" class="secondary" data-i18n="btn_open_account" onclick="switchTab('account')">Open Account</button>
          </div>
        </div>

        <div id="monitorCard" class="dash-grid" style="display:none;">
          <div class="dash-col">
            <div class="card">
              <div class="printer-hero">
                <div id="monitorPrinterThumb" class="hero-thumb"></div>
                <div class="hero-info">
                  <div class="hero-title-row">
                    <h2 id="monitorTitle" class="hero-title" data-i18n="monitor_title">Print Monitor</h2>
                    <span id="monitorBadge" class="badge idle">Idle</span>
                  </div>
                  <div id="monitorModelMeta" class="sub" style="margin-top:3px;"></div>
                  <div id="monitorLifetime" class="sub tabular" style="margin-top:4px; font-size:12px;"></div>
                </div>
              </div>
              <div id="monitorFile" class="sub" data-i18n="no_active_job">No active print job</div>
              <div class="progress-track"><div id="monitorProgressBar" class="progress-fill"></div></div>
              <div class="stats-grid">
                <div class="stat-box"><div class="stat-label" data-i18n="stat_progress">Progress</div><div class="stat-val" id="statProgress">0%</div></div>
                <div class="stat-box"><div class="stat-label" data-i18n="stat_layers">Layers</div><div class="stat-val" id="statLayers">—</div></div>
                <div class="stat-box"><div class="stat-label" data-i18n="stat_remain">Remaining / ETA</div><div class="stat-val" id="statRemain">—</div></div>
                <div class="stat-box"><div class="stat-label" data-i18n="stat_nozzle">Nozzle</div><div class="stat-val" id="statNozzle">—</div></div>
                <div class="stat-box"><div class="stat-label" data-i18n="stat_bed">Bed</div><div class="stat-val" id="statBed">—</div></div>
                <div class="stat-box" id="statChamberBox" style="display:none;"><div class="stat-label" data-i18n="stat_chamber">Chamber</div><div class="stat-val" id="statChamber">—</div></div>
              </div>
            </div>

            <div class="card">
              <h3 data-i18n="controls_title">Print Controls</h3>
              <div class="row">
                <button id="btnPause" class="secondary" data-i18n="btn_pause" onclick="controlPrinter('pause')">Pause</button>
                <button id="btnResume" data-i18n="btn_resume" onclick="controlPrinter('resume')" style="display:none;">Resume</button>
                <button id="btnStop" class="danger" data-i18n="btn_stop" onclick="controlPrinter('stop')">Stop</button>
                <span style="flex:1;"></span>
                <select id="speedSelect" style="min-width:155px;" onchange="changeSpeed(this.value)">
                  <option value="" data-i18n="speed_placeholder">Print speed...</option>
                  <option value="1" data-i18n="speed_quiet">Quiet</option>
                  <option value="2" data-i18n="speed_std">Standard</option>
                  <option value="3" data-i18n="speed_sport">Sport</option>
                </select>
              </div>
            </div>

            <div class="card" id="thermalControls">
              <div class="row" style="justify-content:space-between; margin-bottom:10px;">
                <h3 style="margin:0;" data-i18n="ctrl_thermal_summary">Temperatures &amp; Fan</h3>
                <div class="row" style="gap:6px;">
                  <div id="preheatPresetsBar" class="row" style="gap:6px;"></div>
                  <button class="secondary sm" onclick="togglePreheatEditor()" title="Edit presets">✏️</button>
                </div>
              </div>
              <div id="kobra2IdleTempHint" class="sub" style="display:none; margin-bottom:10px; color:var(--warn);" data-i18n="kobra2_idle_temp_hint">Temperature &amp; preheat controls on Kobra 2 are only supported during active prints (firmware limitation).</div>
              <div id="preheatEditor" style="display:none; margin-bottom:12px; padding:10px; border-radius:8px; background:var(--surface); border:1px solid var(--border);">
                <div id="preheatEditorList" style="display:flex; flex-direction:column; gap:6px; margin-bottom:8px;"></div>
                <div class="row" style="gap:6px;">
                  <input id="newPresetName" type="text" maxlength="20" data-i18n-placeholder="preset_name_ph" placeholder="Name (e.g. ASA)" style="min-width:100px; flex:1;" />
                  <input id="newPresetNozzle" class="thermal-input" type="number" min="0" max="320" step="5" value="220" style="width:66px;" />
                  <span class="sub">°C /</span>
                  <input id="newPresetBed" class="thermal-input" type="number" min="0" max="120" step="5" value="65" style="width:62px;" />
                  <span class="sub">°C</span>
                  <button class="sm" data-i18n="btn_add" onclick="addPreheatPreset()">Add</button>
                </div>
              </div>
              <div class="thermal-rows">
                <div class="thermal-row">
                  <span class="thermal-label" data-i18n="stat_nozzle">Nozzle</span>
                  <input id="ctrlNozzle" class="thermal-input" type="number" min="0" max="300" step="5" value="210" />
                  <span class="thermal-unit">°C</span>
                  <button id="btnNozzleSet" class="secondary sm" data-i18n="btn_set" onclick="setNozzleTemp()">Set</button>
                  <button id="btnNozzleZero" class="secondary sm" onclick="setNozzleTemp(0)">0°</button>
                </div>
                <div class="thermal-row">
                  <span class="thermal-label" data-i18n="stat_bed">Bed</span>
                  <input id="ctrlBed" class="thermal-input" type="number" min="0" max="120" step="5" value="60" />
                  <span class="thermal-unit">°C</span>
                  <button id="btnBedSet" class="secondary sm" data-i18n="btn_set" onclick="setBedTemp()">Set</button>
                  <button id="btnBedZero" class="secondary sm" onclick="setBedTemp(0)">0°</button>
                </div>
                <div class="thermal-row">
                  <span class="thermal-label" data-i18n="ctrl_fan">Fan %</span>
                  <input id="ctrlFan" class="thermal-input" type="number" min="0" max="100" step="10" value="100" />
                  <span class="thermal-unit">%</span>
                  <button id="btnFanSet" class="secondary sm" data-i18n="btn_set" onclick="setFanSpeed()">Set</button>
                  <button id="btnFanZero" class="secondary sm" onclick="setFanSpeed(0)">0%</button>
                </div>
                <div class="thermal-row" id="rowAuxFan" style="display:none;">
                  <span class="thermal-label" data-i18n="ctrl_aux_fan">Aux Fan %</span>
                  <input id="ctrlAuxFan" class="thermal-input" type="number" min="0" max="100" step="10" value="0" />
                  <span class="thermal-unit">%</span>
                  <button class="secondary sm" data-i18n="btn_set" onclick="setAuxFanSpeed()">Set</button>
                  <button class="secondary sm" onclick="setAuxFanSpeed(0)">0%</button>
                </div>
                <div class="thermal-row" id="rowChamberFan" style="display:none;">
                  <span class="thermal-label" data-i18n="ctrl_chamber_fan">Chamber Fan %</span>
                  <input id="ctrlChamberFan" class="thermal-input" type="number" min="0" max="100" step="10" value="0" />
                  <span class="thermal-unit">%</span>
                  <button class="secondary sm" data-i18n="btn_set" onclick="setChamberFanSpeed()">Set</button>
                  <button class="secondary sm" onclick="setChamberFanSpeed(0)">0%</button>
                </div>
              </div>
            </div>
          </div>

          <div class="dash-col">
            <div class="card">
              <div class="row" style="justify-content:space-between; margin-bottom:12px;">
                <div>
                  <h3 style="margin:0;" data-i18n="cam_title">Live Camera</h3>
                  <div id="camStatus" class="sub" style="font-size:12px; margin-top:2px;"></div>
                </div>
                <div class="row">
                  <button id="btnToggleLight" class="secondary sm" style="display:none;" data-i18n="btn_light_off" onclick="toggleLight()">💡 Light</button>
                  <button id="btnCamSnap" class="secondary sm" style="display:none;" data-i18n="btn_cam_snap" onclick="captureCamSnapshot()">📸</button>
                  <button id="btnCamStart" class="sm" data-i18n="btn_cam_start" onclick="startCamera()">Start camera</button>
                  <button id="btnCamStop" class="secondary sm" data-i18n="btn_cam_stop" onclick="stopCamera()" style="display:none;">Stop camera</button>
                </div>
              </div>
              <div id="camPlaceholder" class="cam-placeholder">
                <svg viewBox="0 0 24 24" width="38" height="38" fill="none" stroke="currentColor" stroke-width="1.6" style="opacity:0.6;">
                  <rect x="2" y="6" width="14" height="12" rx="2"/><polygon points="22 8 16 12 22 16 22 8"/>
                </svg>
                <div class="sub" data-i18n="cam_idle_hint">Camera stream is off. Start to view live video or record a timelapse.</div>
                <button class="secondary sm" data-i18n="btn_cam_start" onclick="startCamera()">Start camera</button>
              </div>
              <div id="cameraBox" style="display:none;">
                <div id="camViewport" class="cam-viewport">
                  <video id="camVideo" autoplay playsinline muted style="width:100%; height:100%; object-fit:cover; display:block; background:#000; transform-origin:center center; transition:transform 0.08s linear;"></video>
                </div>
                <div class="row" style="margin-top:10px; gap:8px;">
                  <span class="sub" data-i18n="cam_horizon">Horizon:</span>
                  <input id="camAngle" type="range" min="-45" max="45" step="0.5" value="0" style="flex:1; min-width:100px;" oninput="updateCamTransform(false)" onchange="updateCamTransform(true)" />
                  <span id="camAngleVal" class="sub tabular" style="min-width:44px; text-align:right;">0°</span>
                  <button class="secondary sm" onclick="rotateCam90()" title="Rotate 90°">+90°</button>
                  <button class="secondary sm" onclick="toggleCamFlip('h')" title="Flip horizontal">⇄</button>
                  <button class="secondary sm" onclick="toggleCamFlip('v')" title="Flip vertical">⇅</button>
                  <button class="secondary sm" onclick="toggleCamFullscreen()" title="Fullscreen">⛶</button>
                  <button id="btnCamPip" class="secondary sm" style="display:none;" onclick="toggleCamPip()" title="Picture-in-Picture">⧉</button>
                  <button class="secondary sm" data-i18n="cam_reset" onclick="resetCamTransform()">Reset</button>
                </div>
                <details style="margin-top:10px;">
                  <summary data-i18n="tl_summary">Timelapse (optional)</summary>
                  <div class="row" style="margin-top:8px; gap:8px;">
                    <button id="btnTlStart" class="secondary sm" data-i18n="btn_tl_start" onclick="startTimelapse()">● Record timelapse</button>
                    <button id="btnTlStop" class="danger sm" style="display:none;" data-i18n="btn_tl_stop" onclick="stopTimelapse(true)">■ Save timelapse</button>
                    <select id="tlInterval" style="min-width:165px;">
                      <option value="2000" data-i18n="tl_2s">Frame every 2s</option>
                      <option value="5000" selected data-i18n="tl_5s">Frame every 5s</option>
                      <option value="10000" data-i18n="tl_10s">Frame every 10s</option>
                      <option value="30000" data-i18n="tl_30s">Frame every 30s</option>
                      <option value="layer" data-i18n="tl_layer">On layer change</option>
                      <option value="park" data-i18n="tl_park">On head park</option>
                    </select>
                    <span id="tlStatus" class="sub"></span>
                  </div>
                  <div class="row" style="margin-top:8px;">
                    <label style="display:flex; align-items:center; gap:6px; font-size:12px; color:var(--muted); cursor:pointer;">
                      <input id="tlAutoCheckbox" type="checkbox" onchange="toggleTimelapseAuto(this.checked)" />
                      <span data-i18n="tl_auto_label">Auto-start &amp; auto-save timelapse on print (when camera is on)</span>
                    </label>
                  </div>
                  <div class="row" style="margin-top:8px; gap:8px;">
                    <input id="tlDirInput" type="text" data-i18n-placeholder="tl_dir_ph" placeholder="Output folder (default: data/timelapses)" />
                    <button class="secondary sm" data-i18n="btn_browse" onclick="send({action:'browse_timelapse_dir'})">Browse...</button>
                    <button class="secondary sm" data-i18n="btn_open_folder" onclick="send({action:'open_timelapse_dir'})">📂 Open</button>
                    <button class="secondary sm" data-i18n="btn_copy_path" onclick="copyTimelapseDir()">📋 Copy path</button>
                    <button class="secondary sm" data-i18n="btn_save" onclick="saveTimelapseDir()">Save</button>
                  </div>
                </details>
              </div>
            </div>

            <div class="card" id="tempChartCard">
              <div class="row" style="justify-content:space-between; margin-bottom:8px;">
                <h3 style="margin:0;" data-i18n="temp_chart_title">Temperature History</h3>
                <div id="tempChartLegend" class="row tabular" style="gap:10px; font-size:11px; color:var(--muted);"></div>
              </div>
              <canvas id="tempChartCanvas" width="440" height="140" style="width:100%; height:140px; display:block; border-radius:8px; background:var(--bg); border:1px solid var(--border);"></canvas>
            </div>

            <div id="aceBoxCard" class="card" style="display:none;">
              <div class="row" style="justify-content:space-between; margin-bottom:10px;">
                <h3 style="margin:0;" data-i18n="ace_title">ACE Pro / Filament</h3>
                <span id="aceDryingBadge" class="sub tabular" style="font-size:12px;"></span>
              </div>
              <div id="aceSlotsGrid" style="display:grid; grid-template-columns:repeat(auto-fit, minmax(110px, 1fr)); gap:8px;"></div>
              <div id="aceSlotEditor" style="display:none; margin-top:10px; padding:10px; border-radius:8px; background:var(--surface); border:1px solid var(--border);">
                <div class="row" style="gap:8px; justify-content:space-between;">
                  <strong id="aceEditSlotLabel" style="font-size:12px;">#1</strong>
                  <select id="aceEditMat" style="min-width:110px; padding:4px 8px; font-size:12px;">
                    <option value="PLA">PLA</option>
                    <option value="PLA+">PLA+</option>
                    <option value="PETG">PETG</option>
                    <option value="ABS">ABS</option>
                    <option value="ASA">ASA</option>
                    <option value="TPU">TPU</option>
                    <option value="PETG-CF">PETG-CF</option>
                  </select>
                  <input id="aceEditColor" type="color" value="#00b894" style="width:36px; height:28px; padding:2px; border-radius:6px; border:1px solid var(--border); background:var(--bg); cursor:pointer;" />
                  <button class="sm" data-i18n="btn_save" onclick="saveAceSlot()">Save</button>
                  <button class="secondary sm" onclick="closeAceSlotEditor()">✕</button>
                </div>
              </div>
              <div id="aceDryControls" style="margin-top:12px; padding-top:12px; border-top:1px solid var(--border);">
                <div class="row" style="justify-content:space-between; margin-bottom:8px;">
                  <span class="sub" style="font-weight:600; color:var(--text);" data-i18n="ace_dry_title">Filament Drying</span>
                  <div class="row" style="gap:6px;">
                    <button class="secondary sm" onclick="setAceDryPreset(45, 240)">PLA 45°C</button>
                    <button class="secondary sm" onclick="setAceDryPreset(55, 240)">PETG 55°C</button>
                    <button class="secondary sm" onclick="setAceDryPreset(55, 360)">ABS 55°C</button>
                  </div>
                </div>
                <div class="row" style="gap:8px; flex-wrap:wrap;">
                  <select id="aceDryBoxSelect" style="display:none; min-width:118px; padding:4px 8px; font-size:12px;" onchange="updateAceDryButtons()"></select>
                  <input id="aceDryTemp" class="thermal-input" type="number" min="35" max="70" step="1" value="45" style="width:68px;" />
                  <span class="sub">°C</span>
                  <input id="aceDryDur" class="thermal-input" type="number" min="30" max="1440" step="30" value="240" style="width:76px;" />
                  <span class="sub" data-i18n="ace_dry_min">min</span>
                  <span style="flex:1;"></span>
                  <button id="btnAceDryStart" class="sm" data-i18n="ace_dry_start" onclick="startAceDry()">Start Dry</button>
                  <button id="btnAceDryStop" class="danger sm" style="display:none;" data-i18n="ace_dry_stop" onclick="stopAceDry()">Stop Dry</button>
                </div>
              </div>
            </div>
          </div>
        </div>
      </section>

      <section id="tab-printers" class="tab-panel">
        <div class="card">
          <div class="row" style="justify-content:space-between; margin-bottom:12px;">
            <h2 style="margin:0;" data-i18n="printers_title">Account Printers</h2>
          </div>
          <div class="row">
            <input id="printerSearch" type="text" data-i18n-placeholder="printer_search_ph" placeholder="Search by name, model, or ID..." oninput="applyPrinterFilter()" />
            <select id="printerStatusFilter" style="min-width:150px;" onchange="applyPrinterFilter()">
              <option value="all" data-i18n="flt_all">All statuses</option>
              <option value="idle" data-i18n="flt_idle">Idle</option>
              <option value="printing" data-i18n="flt_printing">Printing</option>
              <option value="online" data-i18n="flt_online">Online</option>
            </select>
          </div>
          <div id="printersList" class="sub" style="margin-top:14px;" data-i18n="login_to_see_printers">Sign in to view your printers.</div>
        </div>
        <div class="card" id="maintenanceCard" style="margin-top:16px; display:none;">
          <div class="row" style="justify-content:space-between; margin-bottom:10px;">
            <h2 style="margin:0;" data-i18n="maint_title">Maintenance Reminders</h2>
            <span id="maintHoursLabel" class="sub tabular" style="font-size:12px;"></span>
          </div>
          <div id="maintenanceList" style="display:flex; flex-direction:column; gap:10px;"></div>
          <div class="row" style="margin-top:12px; padding-top:10px; border-top:1px solid var(--border); gap:8px;">
            <input id="newMaintName" type="text" maxlength="40" data-i18n-placeholder="maint_name_ph" placeholder="New reminder (e.g. Belt Check)" style="flex:1; min-width:160px;" />
            <input id="newMaintHours" class="thermal-input" type="number" min="1" max="5000" step="10" value="100" style="width:76px;" />
            <span class="sub" data-i18n="maint_hours_short">h</span>
            <button class="secondary sm" data-i18n="btn_add" onclick="addMaintenanceItem()">Add</button>
          </div>
        </div>
      </section>

      <section id="tab-files" class="tab-panel">
        <div class="card" style="margin-bottom:16px;">
          <div class="row" style="justify-content:space-between; gap:12px;">
            <div class="row" style="gap:12px;">
              <h2 style="margin:0;" data-i18n="cloud_files_title">File Manager</h2>
              <div class="seg-tabs" id="fileSourceTabs">
                <button id="btnFileSrcCloud" class="seg-tab active" onclick="switchFileSource('cloud')" data-i18n="files_src_cloud">Cloud</button>
                <button id="btnFileSrcLocal" class="seg-tab" style="display:none;" onclick="switchFileSource('local')" data-i18n="files_src_local">Printer Storage</button>
                <button id="btnFileSrcUdisk" class="seg-tab" style="display:none;" onclick="switchFileSource('udisk')" data-i18n="files_src_udisk">USB Drive</button>
              </div>
            </div>
            <div class="row">
              <input id="fileSearch" type="text" style="width:200px; flex:none;" data-i18n-placeholder="file_search_ph" placeholder="Filter files..." oninput="renderUnifiedFiles(_lastState)" />
              <button id="btnRefreshFiles" class="secondary sm" data-i18n="btn_refresh_files" onclick="refreshFiles()">Refresh files</button>
            </div>
          </div>
          <div id="cloudStorageWrap" style="margin-top:10px;">
            <span id="cloudSpace" class="sub tabular"></span>
            <div class="storage-track"><div id="cloudSpaceBar" class="storage-fill"></div></div>
          </div>
          <div id="printerPathBar" class="file-path-bar" style="display:none;">
            <button id="btnDirUp" class="secondary sm" style="padding:3px 8px;" onclick="goPrinterParentDir()">⬆ ..</button>
            <span id="printerPathText">/</span>
          </div>
        </div>
        <div id="cloudFilesList" class="sub" data-i18n="login_to_see_files">Sign in to view cloud files.</div>
      </section>

      <section id="tab-history" class="tab-panel">
        <div class="card" style="margin-bottom:16px;">
          <div class="row" style="justify-content:space-between; gap:12px; margin-bottom:12px;">
            <h2 style="margin:0;" data-i18n="history_title">Print History</h2>
            <div class="row" style="gap:8px;">
              <input id="historySearch" type="text" style="width:180px; flex:none;" data-i18n-placeholder="hist_search_ph" placeholder="Search filename..." oninput="renderHistory()" />
              <select id="historyPeriodFilter" style="min-width:125px;" onchange="renderHistory()">
                <option value="all" data-i18n="hist_period_all">All Time</option>
                <option value="7" data-i18n="hist_period_7d">7 Days</option>
                <option value="30" data-i18n="hist_period_30d">30 Days</option>
              </select>
              <select id="historyPrinterFilter" style="min-width:155px;" onchange="renderHistory()">
                <option value="all" data-i18n="history_flt_all">All printers</option>
                <option value="selected" data-i18n="history_flt_selected">Selected printer</option>
              </select>
              <button id="btnRefreshHistory" class="secondary sm" data-i18n="btn_refresh" onclick="refreshHistory()">Refresh</button>
            </div>
          </div>
          <div id="historyStats" class="stats-grid" style="grid-template-columns:repeat(4, minmax(0, 1fr)); margin-top:0;">
            <div class="stat-box"><div class="stat-label" data-i18n="hist_stat_total">Total Prints</div><div class="stat-val" id="histStatTotal">0</div></div>
            <div class="stat-box"><div class="stat-label" data-i18n="hist_stat_success">Success Rate</div><div class="stat-val" id="histStatSuccess">—</div></div>
            <div class="stat-box"><div class="stat-label" data-i18n="hist_stat_time">Total Time</div><div class="stat-val" id="histStatTime">0h</div></div>
            <div class="stat-box"><div class="stat-label" data-i18n="hist_stat_filament">Total Filament</div><div class="stat-val" id="histStatFilament">0 m</div></div>
          </div>
        </div>
        <div id="historyList" class="sub"></div>
      </section>

      <section id="tab-mesh" class="tab-panel">
        <div class="card">
          <h2 data-i18n="cfg_title">printer.cfg Analyzer (Bed Mesh &amp; Calibrations)</h2>
          <p class="sub" style="margin:0 0 12px;" data-i18n="cfg_hint">Load your Klipper printer.cfg (e.g. from USB after 1_download_cfg.gcode) — analyzed 100% locally.</p>
          <div class="row" style="margin-bottom:12px;">
            <label style="display:inline-block; padding:8px 14px; border-radius:8px; cursor:pointer; background:var(--surface); border:1px solid var(--border); font-size:13px; font-weight:600; color:var(--text);">
              <span data-i18n="cfg_load_btn">Load printer.cfg</span>
              <input id="cfgFileInput" type="file" multiple accept=".cfg,.txt,.conf,.json,text/plain,application/json" style="display:none;" onchange="handleCfgFile(this, false)" />
            </label>
            <label id="lblCfgMerge" style="display:none; padding:6px 12px; border-radius:8px; cursor:pointer; background:var(--surface); border:1px solid var(--border); font-size:12px; font-weight:600; color:var(--text);">
              <span data-i18n="cfg_merge_btn">+ Merge .cfg</span>
              <input id="cfgMergeInput" type="file" multiple accept=".cfg,.txt,.conf,.json,text/plain,application/json" style="display:none;" onchange="handleCfgFile(this, true)" />
            </label>
            <button class="secondary sm" data-i18n="cfg_paste_toggle" onclick="toggleCfgPaste()">Paste text</button>
            <button id="btnCfgClear" class="secondary sm" style="display:none;" data-i18n="cfg_clear" onclick="clearPrinterCfg()">Clear</button>
            <span id="cfgFileName" class="sub"></span>
          </div>
          <div id="cfgPasteBox" style="display:none; margin-bottom:14px;">
            <textarea id="cfgPasteInput" rows="5" data-i18n-placeholder="cfg_paste_ph" placeholder="Paste printer.cfg contents (or [bed_mesh default] section)..." style="width:100%; font-family:ui-monospace,monospace; font-size:12px; resize:vertical;"></textarea>
            <div class="row" style="margin-top:8px;">
              <button class="sm" data-i18n="cfg_analyze_btn" onclick="analyzePastedCfg()">Analyze</button>
            </div>
          </div>
          <div id="cfgResult" style="display:none;">
            <div id="cfgMeshSection" style="display:none; margin-bottom:16px;">
              <div class="row" style="justify-content:space-between; margin-bottom:10px;">
                <div class="row">
                  <strong style="font-size:14px;" data-i18n="cfg_mesh_title">Bed Mesh</strong>
                  <select id="cfgMeshSelect" onchange="renderCfgMesh()" style="font-size:12px; padding:4px 8px;"></select>
                </div>
                <div class="row">
                  <button id="btnMesh2d" class="secondary sm" onclick="setMeshView('2d')">2D</button>
                  <button id="btnMesh3d" class="secondary sm" onclick="setMeshView('3d')">3D</button>
                  <button id="btnMeshReset" class="secondary sm" style="display:none;" onclick="resetMeshCamera()" title="Reset 3D view">↺</button>
                  <button class="secondary sm" onclick="openMeshModal()" data-i18n="cfg_expand">⛶ Expand</button>
                </div>
              </div>
              <div class="mesh-split">
                <div id="cfgMeshCanvasWrap" style="min-width:0;">
                  <canvas id="cfgMeshCanvas" width="560" height="360" style="width:100%; display:block; border-radius:10px; border:1px solid var(--border); background:#121417; touch-action:none;"></canvas>
                </div>
                <div id="cfgMeshStats" class="tabular" style="font-size:12px;"></div>
              </div>
            </div>
            <div id="cfgCalibGrid" style="display:grid; grid-template-columns:repeat(auto-fit, minmax(240px, 1fr)); gap:10px;"></div>
          </div>
        </div>
      </section>

      <section id="tab-account" class="tab-panel">
        <div class="account-grid">
          <div class="card">
            <h2 data-i18n="account_title">Anycubic Cloud Account</h2>
            <p class="sub" id="authStatus" style="margin-bottom:14px;" data-i18n="checking_status">Checking status...</p>
            <div class="row" style="margin-bottom:10px;">
              <button id="btnLogin" data-i18n="btn_login" onclick="send({action:'login_window'})">Sign in to Anycubic Cloud</button>
              <button id="btnRelogin" class="secondary" data-i18n="btn_relogin" onclick="send({action:'login_window', reset_session:true})">Switch account</button>
              <button id="btnLogout" class="secondary" data-i18n="btn_logout" onclick="send({action:'logout'})">Sign out</button>
            </div>
            <details id="manualTokenBox">
              <summary data-i18n="manual_token_summary">Sign in via browser / paste XX-Token manually (Windows / Linux / macOS)</summary>
              <p class="sub" id="manualTokenSteps" style="margin:10px 0 8px 0;"></p>
              <div class="row">
                <input id="manualToken" type="password" data-i18n-placeholder="manual_token_ph" placeholder="Paste XX-Token" />
                <button class="secondary sm" data-i18n="btn_save_token" onclick="saveManualToken()">Save token</button>
              </div>
            </details>
          </div>

          <div class="card">
            <h2 data-i18n="settings_general_title">General &amp; Updates</h2>
            <div class="settings-field">
              <span class="settings-field-label" data-i18n="settings_lang_label">Interface language</span>
              <select id="selLanguage" style="min-width:160px;" onchange="setLanguage(this.value)">
                <option value="ru">Русский (RU)</option>
                <option value="en">English (EN)</option>
              </select>
            </div>
            <div class="settings-checks" style="margin-bottom:10px;">
              <label class="row" style="gap:8px; cursor:pointer;">
                <input id="chkCheckUpdates" type="checkbox" style="width:auto; flex:none;" onchange="saveCheckUpdates()" />
                <span class="sub" style="color:var(--text);" data-i18n="chk_check_updates">Notify when a new version is available</span>
              </label>
              <div class="row" style="gap:8px;">
                <label class="row" style="gap:8px; cursor:pointer;">
                  <input id="chkSoundOnFinish" type="checkbox" style="width:auto; flex:none;" onchange="saveSoundOnFinish()" />
                  <span class="sub" style="color:var(--text);" data-i18n="chk_sound_on_finish">Play sound when print finishes</span>
                </label>
                <button class="secondary sm" data-i18n="btn_sound_test" onclick="playFinishChime()">🔊 Test</button>
              </div>
            </div>
            <div class="sub tabular" id="pluginVersionLabel" style="font-size:12px;"></div>
          </div>

          <div class="card">
            <h2 data-i18n="settings_buttons_title">OrcaSlicer Print &amp; Send Buttons</h2>
            <div class="settings-field">
              <span class="settings-field-label" data-i18n="btn_action_print_plate">«Print plate» button</span>
              <select id="selPrintPlateAction" style="min-width:230px;" onchange="saveButtonActions()">
                <option value="print" data-i18n="action_opt_print">Upload to cloud &amp; start printing</option>
                <option value="upload_only" data-i18n="action_opt_upload_cloud">Upload to cloud library only</option>
              </select>
            </div>
            <div class="settings-field">
              <span class="settings-field-label" data-i18n="btn_action_send">«Send» button</span>
              <select id="selSendAction" style="min-width:230px;" onchange="saveButtonActions()">
                <option value="upload_only" data-i18n="action_opt_upload_cloud">Upload to cloud library only</option>
                <option value="print" data-i18n="action_opt_print">Upload to cloud &amp; start printing</option>
              </select>
            </div>
            <div class="settings-checks" style="margin-bottom:12px;">
              <label class="row" style="gap:8px; cursor:pointer;">
                <input id="chkKeepFileOnPrint" type="checkbox" style="width:auto; flex:none;" onchange="saveButtonActions()" />
                <span class="sub" style="color:var(--text);" data-i18n="chk_keep_file_on_print">Keep file on printer after printing</span>
              </label>
            </div>
            <p class="sub" id="modeHint" style="line-height:1.6; margin:0;"></p>
          </div>

          <div class="card">
            <h2 data-i18n="task_opts_title">Print Start Options (Kobra 3 / S1 / X)</h2>
            <div class="settings-checks">
              <label class="row" style="gap:8px; cursor:pointer;"><input id="chkTaskAutoLevel" type="checkbox" style="width:auto; flex:none;" onchange="saveTaskSettings()" /><span class="sub" style="color:var(--text);" data-i18n="chk_task_auto_level">Auto bed leveling</span></label>
              <label class="row" style="gap:8px; cursor:pointer;"><input id="chkTaskAiDetect" type="checkbox" style="width:auto; flex:none;" onchange="saveTaskSettings()" /><span class="sub" style="color:var(--text);" data-i18n="chk_task_ai_detect">AI spaghetti detection</span></label>
              <label class="row" style="gap:8px; cursor:pointer;"><input id="chkTaskFlowCalib" type="checkbox" style="width:auto; flex:none;" onchange="saveTaskSettings()" /><span class="sub" style="color:var(--text);" data-i18n="chk_task_flow_calib">Flow calibration</span></label>
              <label class="row" style="gap:8px; cursor:pointer;"><input id="chkTaskVibComp" type="checkbox" style="width:auto; flex:none;" onchange="saveTaskSettings()" /><span class="sub" style="color:var(--text);" data-i18n="chk_task_vib_comp">Vibration compensation</span></label>
              <label class="row" style="gap:8px; cursor:pointer;"><input id="chkTaskTimelapse" type="checkbox" style="width:auto; flex:none;" onchange="saveTaskSettings()" /><span class="sub" style="color:var(--text);" data-i18n="chk_task_timelapse">Printer timelapse</span></label>
              <label class="row" style="gap:8px; cursor:pointer;"><input id="chkAceAutoMap" type="checkbox" style="width:auto; flex:none;" onchange="saveTaskSettings()" /><span class="sub" style="color:var(--text);" data-i18n="chk_ace_auto_map">Auto-map ACE Pro slots</span></label>
            </div>
          </div>

          <div class="card">
            <h2 data-i18n="notify_title">Notifications (Telegram / Discord / Browser)</h2>
            <div class="settings-checks" style="margin-bottom:12px;">
              <label class="row" style="gap:8px; cursor:pointer;">
                <input id="chkNotifyBrowser" type="checkbox" style="width:auto; flex:none;" onchange="toggleBrowserNotify(this.checked)" />
                <span class="sub" style="color:var(--text);" data-i18n="chk_notify_browser">Browser desktop notifications</span>
              </label>
              <div class="row" style="gap:14px;">
                <label class="row" style="gap:6px; cursor:pointer;"><input id="chkNotifyFinish" type="checkbox" style="width:auto; flex:none;" /><span class="sub" style="color:var(--text);" data-i18n="chk_notify_finish">On finish</span></label>
                <label class="row" style="gap:6px; cursor:pointer;"><input id="chkNotifyPause" type="checkbox" style="width:auto; flex:none;" /><span class="sub" style="color:var(--text);" data-i18n="chk_notify_pause">On pause</span></label>
                <label class="row" style="gap:6px; cursor:pointer;"><input id="chkNotifyError" type="checkbox" style="width:auto; flex:none;" /><span class="sub" style="color:var(--text);" data-i18n="chk_notify_error">On error</span></label>
              </div>
            </div>
            <div class="settings-field">
              <span class="settings-field-label" data-i18n="notify_tg_token">Telegram Bot Token</span>
              <input id="inpTelegramToken" type="password" data-i18n-placeholder="notify_tg_token_ph" placeholder="123456:ABC-DEF..." />
              <span id="telegramTokenHint" class="sub" style="font-size:11px;"></span>
            </div>
            <div class="settings-field">
              <span class="settings-field-label" data-i18n="notify_tg_chat">Telegram Chat ID</span>
              <input id="inpTelegramChatId" type="text" data-i18n-placeholder="notify_tg_chat_ph" placeholder="e.g. 123456789" />
            </div>
            <div class="settings-checks" style="margin:10px 0 12px; padding:10px 12px; border-radius:8px; background:var(--surface); border:1px solid var(--border);">
              <div class="row" style="justify-content:space-between;">
                <label class="row" style="gap:8px; cursor:pointer;">
                  <input id="chkTelegramBotEnabled" type="checkbox" style="width:auto; flex:none;" />
                  <span class="sub" style="color:var(--text); font-weight:600;" data-i18n="chk_tg_bot_enabled">Interactive Telegram bot (button control in OrcaSlicer)</span>
                </label>
                <span id="tgBotStatusBadge" class="sub" style="font-size:11px; font-weight:600;"></span>
              </div>
              <label class="row" style="gap:8px; cursor:pointer;">
                <input id="chkTelegramSnapAutoOpen" type="checkbox" style="width:auto; flex:none;" />
                <span class="sub" style="color:var(--text);" data-i18n="chk_tg_snap_auto_open">Auto-open camera briefly for /snap if closed</span>
              </label>
            </div>
            <div class="settings-field">
              <span class="settings-field-label" data-i18n="notify_discord_url">Discord Webhook URL</span>
              <input id="inpDiscordWebhook" type="password" data-i18n-placeholder="notify_discord_url_ph" placeholder="https://discord.com/api/webhooks/..." />
              <span id="discordWebhookHint" class="sub" style="font-size:11px;"></span>
            </div>
            <div class="row" style="gap:8px; margin-top:8px;">
              <button class="sm" data-i18n="btn_save" onclick="saveNotificationSettings()">Save</button>
              <button id="btnTestNotify" class="secondary sm" data-i18n="btn_notify_test" onclick="testNotifications()">🔔 Test</button>
            </div>
          </div>
        </div>
      </section>
    </main>
  </div>
</div>

<div id="cfgMeshModal" style="display:none; position:fixed; inset:0; z-index:9999; background:rgba(10,12,15,0.82); align-items:center; justify-content:center; padding:16px; box-sizing:border-box;">
  <div id="cfgMeshModalWin" style="background:var(--card); border:1px solid var(--border); border-radius:10px; width:92vw; height:86vh; min-width:420px; min-height:340px; max-width:98vw; max-height:96vh; resize:both; overflow:hidden; display:flex; flex-direction:column; box-shadow:0 16px 48px rgba(0,0,0,0.6);">
    <div class="row" style="justify-content:space-between; padding:10px 14px; border-bottom:1px solid var(--border); flex:0 0 auto;">
      <div class="row">
        <strong style="font-size:14px;" data-i18n="cfg_mesh_title">Карта стола (Bed Mesh)</strong>
        <span id="cfgModalSub" class="sub" style="font-size:12px;"></span>
      </div>
      <div class="row">
        <button id="btnModal2d" class="secondary" style="padding:4px 10px; font-size:12px;" onclick="setMeshView('2d')">2D</button>
        <button id="btnModal3d" class="secondary" style="padding:4px 10px; font-size:12px;" onclick="setMeshView('3d')">3D</button>
        <button id="btnModalReset" class="secondary" style="padding:4px 8px; font-size:12px;" onclick="resetMeshCamera()" title="Reset 3D view">↺</button>
        <button class="secondary" style="padding:4px 10px; font-size:12px;" onclick="closeMeshModal()">✕</button>
      </div>
    </div>
    <div id="cfgModalCanvasWrap" style="flex:1 1 auto; position:relative; min-height:0; padding:10px; box-sizing:border-box; background:#121417;">
      <canvas id="cfgMeshModalCanvas" style="width:100%; height:100%; display:block; touch-action:none;"></canvas>
    </div>
    <div id="cfgModalHint" class="sub" style="padding:6px 14px; border-top:1px solid var(--border); font-size:11px; flex:0 0 auto;" data-i18n="cfg_3d_hint">3D: перетащите мышкой для вращения · колёсико — масштаб · двойной клик — сброс · потяните за правый нижний угол для изменения размера окна.</div>
  </div>
</div>

<script>
  const I18N = {
    en: {
      checking_status: 'Checking status...',
      btn_login: 'Sign in to Anycubic Cloud',
      btn_relogin: 'Switch account',
      btn_logout: 'Sign out',
      manual_token_summary: 'Sign in via browser / paste XX-Token manually (Windows / Linux / macOS)',
      manual_token_steps: '1. Open <a href="https://cloud-universe.anycubic.com/" target="_blank" style="color:var(--accent)">cloud-universe.anycubic.com</a> and sign in.<br>2. In DevTools Console (F12 → Console) run: <code>copy(localStorage.getItem("XX-Token"))</code> and paste below:',
      manual_token_ph: 'Paste XX-Token',
      btn_save_token: 'Save token',
      monitor_title: 'Print Monitor',
      no_active_job: 'No active print job',
      stat_progress: 'Progress',
      stat_layers: 'Layers',
      stat_remain: 'Remaining / ETA',
      stat_nozzle: 'Nozzle',
      stat_bed: 'Bed',
      btn_pause: 'Pause',
      btn_resume: 'Resume',
      btn_stop: 'Stop',
      speed_placeholder: 'Print speed...',
      speed_quiet: 'Quiet',
      speed_std: 'Standard',
      speed_sport: 'Sport',
      btn_cam_start: 'Start camera',
      btn_cam_stop: 'Stop camera',
      cam_horizon: 'Horizon:',
      cam_reset: 'Reset',
      tl_summary: 'Timelapse (optional)',
      btn_tl_start: '● Record timelapse',
      btn_tl_stop: '■ Save timelapse',
      tl_2s: 'Frame every 2s',
      tl_5s: 'Frame every 5s',
      tl_10s: 'Frame every 10s',
      tl_30s: 'Frame every 30s',
      tl_layer: 'On layer change',
      tl_park: 'On head park',
      tl_auto_label: 'Auto-start & auto-save timelapse on print (when camera is on)',
      tl_dir_ph: 'Output folder (default: data/timelapses)',
      btn_browse: 'Browse...',
      btn_save: 'Save',
      printers_title: 'Account Printers',
      printer_search_ph: 'Search by name, model, or ID...',
      flt_all: 'All statuses',
      flt_idle: 'Idle',
      flt_printing: 'Printing',
      flt_online: 'Online',
      btn_refresh: 'Refresh',
      btn_refreshing: 'Refreshing...',
      login_to_see_printers: 'Sign in to view your printers.',
      mode_hint: '• <strong>Print plate</strong> — upload and start printing via Anycubic Cloud.<br>• <strong>Send</strong> — upload .gcode to Anycubic Cloud library only.',
      cloud_files_title: 'File Manager',
      files_src_cloud: 'Cloud',
      files_src_local: 'Printer Storage',
      files_src_udisk: 'USB Drive',
      file_search_ph: 'Filter files...',
      printer_files_loading: 'Loading files from printer...',
      printer_files_empty: 'No files found (or USB drive not inserted).',
      printer_files_offline: 'Printer is offline — local/USB files are unavailable.',
      printer_files_timeout: 'Printer did not reply in time — click Refresh to try again.',
      dir_label: 'Folder',
      btn_open_dir: 'Open',
      btn_refresh_files: 'Refresh',
      btn_loading: 'Loading...',
      login_to_see_files: 'Sign in to view cloud files.',
      status_idle: 'Idle',
      status_downloading: 'Downloading file',
      status_printing: 'Printing',
      status_paused: 'Paused',
      status_offline: 'Offline',
      file_prefix: 'File: ',
      fw_prefix: 'Firmware: ',
      updated_prefix: 'Updated: ',
      used_prefix: 'Storage: ',
      signed_in: 'Signed in',
      not_signed_in_helper: 'Not signed in. Click "Sign in to Anycubic Cloud".',
      not_signed_in_manual: 'Not signed in. Paste XX-Token from cloud-universe.anycubic.com below.',
      no_printers: 'No printers found. Click "Refresh".',
      no_printers_filter: 'No printers match the current filter.',
      no_files: 'No cloud files yet. Click "Refresh files".',
      btn_print: 'Print',
      btn_delete: 'Delete',
      nozzle_short: 'Nozzle',
      bed_short: 'Bed',
      min_short: 'min',
      confirm_print: 'Start printing "{name}" on the selected printer?',
      confirm_delete: 'Delete "{name}" from Anycubic Cloud?',
      confirm_stop: 'Stop the current print on the selected printer?',
      confirm_temp_nozzle: 'Printer is currently printing! Change nozzle temperature to {val}°C?',
      confirm_temp_bed: 'Printer is currently printing! Change bed temperature to {val}°C?',
      confirm_temp_preheat: 'Printer is currently printing! Set nozzle to {nozzle}°C and bed to {bed}°C?',
      cam_reconnecting: 'Reconnecting to Anycubic Cloud camera...',
      cam_connecting: 'Connecting to Anycubic Cloud camera...',
      cam_ws_connecting: 'Connecting WebSocket to AWS KVS ({region})...',
      cam_active: 'Camera active ({region})',
      cam_ice_checking: 'Establishing video stream (ICE checking)...',
      cam_dropped_retry: 'Camera connection lost ({st}), reconnecting ({n}/2)...',
      cam_dropped_final: 'Camera connection lost ({st}). Click "Stop camera" and "Start camera".',
      cam_waiting_printer: 'Waiting for printer response (attempt {n}/3)...',
      cam_ws_open: 'WebSocket open, sending SDP_OFFER...',
      cam_sdp_answer: 'Printer answered (SDP_ANSWER), starting video...',
      cam_ws_closed: 'WebSocket closed (code {code}{reason}).',
      cam_ws_error: 'WebSocket error connecting to AWS KVS.',
      cam_webrtc_error: 'WebRTC error: ',
      cam_failed: 'Failed to start camera.',
      tl_recording: 'Recording: {n} frames',
      tl_wait_video: 'Wait for camera video to appear first.',
      tl_no_recorder: 'MediaRecorder is not supported in this WebView.',
      tl_no_frames: 'Failed to capture frames.',
      tl_saving: 'Saving timelapse ({n} frames)...',
      tl_encode_err: 'Failed to encode timelapse.',
      tl_layer_mode: 'Layer-change mode: {n} frames',
      tl_park_wait: 'Waiting for head park...',
      tl_saved_default: 'Timelapse saved.',
      enter_token: 'Enter XX-Token.',
      life_total: 'Total: ',
      life_filament: 'Filament: ',
      life_prints: 'Prints: ',
      cfg_title: 'printer.cfg Analyzer (Bed Mesh & Calibrations)',
      cfg_hint: 'Load printer.cfg and/or printer_mutable.cfg (Klipper / Rinkhals / USB) — select one or both files, analyzed 100% locally.',
      cfg_load_btn: 'Load printer.cfg',
      cfg_merge_btn: '+ Merge .cfg',
      cfg_paste_toggle: 'Paste text',
      cfg_clear: 'Clear',
      cfg_paste_ph: 'Paste printer.cfg contents (or [bed_mesh default] section)...',
      cfg_analyze_btn: 'Analyze',
      cfg_mesh_title: 'Bed Mesh',
      cfg_min: 'Min',
      cfg_max: 'Max',
      cfg_range: 'Range (Variance)',
      cfg_tilt_x: 'X Tilt (L → R)',
      cfg_tilt_y: 'Y Tilt (Front → Back)',
      cfg_corners: 'Corners vs center',
      cfg_quality_great: 'Excellent (< 0.15 mm)',
      cfg_quality_ok: 'Good (0.15–0.35 mm)',
      cfg_quality_warn: 'Consider leveling (> 0.35 mm)',
      cfg_no_data: 'No Klipper sections found in this file.',
      cfg_front: 'Front',
      cfg_back: 'Back',
      cfg_left: 'Left',
      cfg_right: 'Right',
      cfg_sec_probe: 'Probe & Z-Offset',
      cfg_sec_shaper: 'Input Shaper',
      cfg_sec_pid: 'PID Tuning',
      cfg_sec_limits: 'Kinematics & Limits',
      cfg_sec_extruder: 'Extruder & Build Volume',
      cfg_expand: '⛶ Expand',
      cfg_3d_hint: '3D: drag to rotate · scroll to zoom · double-click to reset · drag bottom-right corner to resize window.',
      ctrl_thermal_summary: 'Temperatures & Fan (live / preheat)',
      ctrl_fan: 'Fan %',
      btn_set: 'Set',
      nav_dashboard: 'Dashboard',
      nav_printers: 'Printers',
      nav_files: 'File Manager',
      nav_mesh: 'Bed Mesh',
      nav_account: 'Settings',
      btn_action_print_plate: '«Print plate» button',
      btn_action_send: '«Send» button',
      action_opt_print: 'Upload to cloud & start printing',
      action_opt_upload_cloud: 'Upload to cloud library only',
      chk_keep_file_on_print: 'Keep file on printer after printing',
      ace_title: 'ACE Pro / Filament',
      ace_slot_empty: 'Empty',
      ace_drying: 'Drying',
      no_printer_selected: 'No printer',
      dash_empty_title: 'Connect Anycubic Cloud',
      dash_empty_desc: 'Sign in to monitor your printers, control temperatures, and view live camera streams.',
      dash_loading_title: 'Loading printers...',
      dash_loading_desc: 'Connecting to Anycubic Cloud...',
      btn_open_account: 'Open Account',
      controls_title: 'Print Controls',
      cam_title: 'Live Camera',
      cam_idle_hint: 'Camera stream is off. Start to view live video or record a timelapse.',
      selected_badge: 'Selected',
      account_title: 'Anycubic Cloud Account',
      settings_title: 'Settings & Usage',
      settings_general_title: 'General & Updates',
      settings_buttons_title: 'OrcaSlicer Print & Send Buttons',
      chk_check_updates: 'Notify when a new version is available',
      plugin_version_prefix: 'Installed version: v',
      update_avail_msg: 'New version OrcaCubic v{latest} is available (installed: v{cur}) — update in OrcaSlicer: Plugins → Refresh → ⬆️',
      update_open_hub: "What's new ↗",
      settings_lang_label: 'Interface language',
      not_signed_in_short: 'Not signed in',
      stat_chamber: 'Chamber',
      ctrl_aux_fan: 'Aux Fan %',
      ctrl_chamber_fan: 'Chamber Fan %',
      btn_light_on: '💡 Light: ON',
      btn_light_off: '💡 Light: OFF',
      ace_dry_title: 'Filament Drying',
      ace_dry_start: 'Start Dry',
      ace_dry_stop: 'Stop Dry',
      ace_dry_min: 'min',
      ace_dry_all: 'All ACE Pro',
      task_opts_title: 'Print start options (Kobra 3 / S1 / X)',
      chk_task_auto_level: 'Auto bed leveling',
      chk_task_ai_detect: 'AI spaghetti detection',
      chk_task_flow_calib: 'Flow calibration',
      chk_task_vib_comp: 'Vibration compensation',
      chk_task_timelapse: 'Printer timelapse',
      chk_ace_auto_map: 'Auto-map ACE Pro slots',
      nav_history: 'History',
      btn_cooldown: 'Cooldown',
      kobra2_idle_temp_hint: 'On Kobra 2, idle temperature, preheat & fan controls are not supported by stock firmware (active print only).',
      temp_chart_title: 'Temperature History',
      btn_cam_snap: '📸',
      history_title: 'Print History',
      history_flt_all: 'All printers',
      history_flt_selected: 'Selected printer',
      history_empty: 'No print history yet.',
      history_loading: 'Loading print history...',
      btn_reprint: 'Reprint',
      status_finished: 'Finished',
      status_cancelled: 'Cancelled',
      status_failed: 'Failed',
      chk_sound_on_finish: 'Play sound when print finishes',
      btn_sound_test: '🔊 Test',
      snap_wait_video: 'Wait for camera video to appear first.',
      snap_saved_default: 'Snapshot saved.',
      preset_name_ph: 'Name (e.g. ASA)',
      btn_add: 'Add',
      btn_copy_path: '📋 Copy path',
      btn_open_folder: '📂 Open',
      path_copied: 'Folder path copied to clipboard.',
      maint_title: 'Maintenance Reminders',
      maint_name_ph: 'New reminder (e.g. Belt Check)',
      maint_hours_short: 'h',
      maint_overdue: 'Overdue',
      maint_remaining: 'left',
      btn_reset: 'Reset',
      hist_period_all: 'All Time',
      hist_period_7d: '7 Days',
      hist_period_30d: '30 Days',
      hist_search_ph: 'Search filename...',
      hist_stat_total: 'Total Prints',
      hist_stat_success: 'Success Rate',
      hist_stat_time: 'Total Time',
      hist_stat_filament: 'Total Filament',
      notify_title: 'Notifications (Telegram / Discord / Browser)',
      chk_notify_browser: 'Browser desktop notifications',
      notify_tg_token: 'Telegram Bot Token',
      notify_tg_token_ph: '123456:ABC-DEF...',
      notify_tg_chat: 'Telegram Chat ID',
      notify_tg_chat_ph: 'e.g. 123456789',
      chk_tg_bot_enabled: 'Interactive Telegram bot (button control in OrcaSlicer)',
      chk_tg_snap_auto_open: 'Auto-open camera briefly for /snap if closed',
      tg_bot_active: 'Bot: Active',
      tg_bot_off: 'Bot: Off',
      notify_discord_url: 'Discord Webhook URL',
      notify_discord_url_ph: 'https://discord.com/api/webhooks/...',
      chk_notify_finish: 'On finish',
      chk_notify_pause: 'On pause',
      chk_notify_error: 'On error',
      btn_notify_test: '🔔 Test',
      notify_saved_hint: 'Saved',
      notify_browser_denied: 'Browser notification permission was denied.',
      confirm_preheat_active: 'Printer is currently printing! Change nozzle/bed target temperatures to {n}°C / {b}°C?',
      hour_short: 'h'
    },
    ru: {
      checking_status: 'Проверка состояния...',
      btn_login: 'Войти в Anycubic Cloud',
      btn_relogin: 'Сменить аккаунт',
      btn_logout: 'Выйти',
      manual_token_summary: 'Войти через браузер / вставить XX-Token вручную (Windows / Linux / macOS)',
      manual_token_steps: '1. Откройте <a href="https://cloud-universe.anycubic.com/" target="_blank" style="color:var(--accent)">cloud-universe.anycubic.com</a> и войдите в аккаунт.<br>2. В консоли браузера (F12 → Console) выполните: <code>copy(localStorage.getItem("XX-Token"))</code> и вставьте ниже:',
      manual_token_ph: 'Вставьте XX-Token',
      btn_save_token: 'Сохранить токен',
      monitor_title: 'Мониторинг печати',
      no_active_job: 'Нет активного задания',
      stat_progress: 'Прогресс',
      stat_layers: 'Слои',
      stat_remain: 'Осталось / ETA',
      stat_nozzle: 'Сопло',
      stat_bed: 'Стол',
      btn_pause: 'Пауза',
      btn_resume: 'Продолжить',
      btn_stop: 'Стоп',
      speed_placeholder: 'Скорость печати...',
      speed_quiet: 'Тихий режим',
      speed_std: 'Стандартный',
      speed_sport: 'Спорт',
      btn_cam_start: 'Включить камеру',
      btn_cam_stop: 'Выключить камеру',
      cam_horizon: 'Горизонт:',
      cam_reset: 'Сброс',
      tl_summary: 'Таймлапс (опционально)',
      btn_tl_start: '● Записать таймлапс',
      btn_tl_stop: '■ Сохранить таймлапс',
      tl_2s: 'Кадр раз в 2с',
      tl_5s: 'Кадр раз в 5с',
      tl_10s: 'Кадр раз в 10с',
      tl_30s: 'Кадр раз в 30с',
      tl_layer: 'По смене слоя',
      tl_park: 'При парковке головы',
      tl_auto_label: 'Автозапуск и автосохранение таймлапса при печати (при включённой камере)',
      tl_dir_ph: 'Папка сохранения (по умолчанию data/timelapses)',
      btn_browse: 'Выбрать папку...',
      btn_save: 'Сохранить',
      printers_title: 'Принтеры аккаунта',
      printer_search_ph: 'Поиск по имени, модели или ID...',
      flt_all: 'Все статусы',
      flt_idle: 'Свободен',
      flt_printing: 'Печатает',
      flt_online: 'Онлайн',
      btn_refresh: 'Обновить',
      btn_refreshing: 'Обновление...',
      login_to_see_printers: 'Войдите в аккаунт, чтобы увидеть принтеры.',
      mode_hint: '• <strong>Распечатать стол</strong> — отправить на печать через Anycubic Cloud.<br>• <strong>Отправить</strong> — только загрузить .gcode в облачную библиотеку Anycubic.',
      cloud_files_title: 'Файловый менеджер',
      files_src_cloud: 'Облако',
      files_src_local: 'Память принтера',
      files_src_udisk: 'USB-флешка',
      file_search_ph: 'Поиск по файлам...',
      printer_files_loading: 'Загрузка списка файлов с принтера...',
      printer_files_empty: 'Файлов нет (или флешка не подключена).',
      printer_files_offline: 'Принтер офлайн — локальные и USB-файлы недоступны.',
      printer_files_timeout: 'Принтер не ответил вовремя — нажмите «Обновить».',
      dir_label: 'Папка',
      btn_open_dir: 'Открыть',
      btn_refresh_files: 'Обновить',
      btn_loading: 'Загрузка...',
      login_to_see_files: 'Войдите в аккаунт, чтобы увидеть файлы в облаке.',
      status_idle: 'Свободен',
      status_downloading: 'Загрузка файла',
      status_printing: 'Печатает',
      status_paused: 'Пауза',
      status_offline: 'Офлайн',
      file_prefix: 'Файл: ',
      fw_prefix: 'Прошивка: ',
      updated_prefix: 'Обновлено: ',
      used_prefix: 'Занято: ',
      signed_in: 'Авторизован',
      not_signed_in_helper: 'Не авторизован. Нажмите «Войти в Anycubic Cloud».',
      not_signed_in_manual: 'Не авторизован. Вставьте XX-Token из cloud-universe.anycubic.com ниже.',
      no_printers: 'Принтеры не найдены. Нажмите «Обновить».',
      no_printers_filter: 'По фильтру принтеры не найдены.',
      no_files: 'В облаке пока нет файлов. Нажмите «Обновить файлы».',
      btn_print: 'Печатать',
      btn_delete: 'Удалить',
      nozzle_short: 'Сопло',
      bed_short: 'Стол',
      min_short: 'мин',
      confirm_print: 'Запустить печать «{name}» на выбранном принтере?',
      confirm_delete: 'Удалить «{name}» из Anycubic Cloud?',
      confirm_stop: 'Остановить текущую печать на выбранном принтере?',
      confirm_temp_nozzle: 'Принтер сейчас печатает! Изменить температуру сопла на {val}°C?',
      confirm_temp_bed: 'Принтер сейчас печатает! Изменить температуру стола на {val}°C?',
      confirm_temp_preheat: 'Принтер сейчас печатает! Установить сопло {nozzle}°C и стол {bed}°C?',
      cam_reconnecting: 'Переподключение к камере Anycubic Cloud...',
      cam_connecting: 'Подключение к камере Anycubic Cloud...',
      cam_ws_connecting: 'Подключение WebSocket к AWS KVS ({region})...',
      cam_active: 'Камера активна ({region})',
      cam_ice_checking: 'Установка видеопотока (ICE checking)...',
      cam_dropped_retry: 'Связь с камерой прервалась ({st}), переподключение ({n}/2)...',
      cam_dropped_final: 'Соединение с камерой прервано ({st}). Нажмите «Выключить» и «Включить камеру».',
      cam_waiting_printer: 'Ожидание ответа от принтера (попытка {n}/3)...',
      cam_ws_open: 'WebSocket открыт, отправка SDP_OFFER...',
      cam_sdp_answer: 'Принтер ответил (SDP_ANSWER), запуск видео...',
      cam_ws_closed: 'WebSocket закрыт (код {code}{reason}).',
      cam_ws_error: 'Ошибка WebSocket подключения к AWS KVS.',
      cam_webrtc_error: 'Ошибка WebRTC: ',
      cam_failed: 'Не удалось включить камеру.',
      tl_recording: 'Идёт запись: {n} кадр.',
      tl_wait_video: 'Сначала дождитесь появления видео с камеры.',
      tl_no_recorder: 'MediaRecorder не поддерживается в этом WebView.',
      tl_no_frames: 'Не удалось записать кадры.',
      tl_saving: 'Сохранение таймлапса ({n} кадр.)...',
      tl_encode_err: 'Ошибка кодирования таймлапса.',
      tl_layer_mode: 'Режим «По смене слоя»: {n} кадр.',
      tl_park_wait: 'Ожидание парковки головы...',
      tl_saved_default: 'Таймлапс сохранён.',
      enter_token: 'Введите XX-Token.',
      life_total: 'Наработано: ',
      life_filament: 'Пластик: ',
      life_prints: 'Печатей: ',
      cfg_title: 'Анализатор printer.cfg (карта стола и калибровки)',
      cfg_hint: 'Загрузите printer.cfg и/или printer_mutable.cfg (Klipper / Rinkhals / USB) — можно выбрать один или оба файла, анализ 100% локальный.',
      cfg_load_btn: 'Загрузить printer.cfg',
      cfg_merge_btn: '+ Добавить .cfg',
      cfg_paste_toggle: 'Вставить текст',
      cfg_clear: 'Очистить',
      cfg_paste_ph: 'Вставьте содержимое printer.cfg (или секцию [bed_mesh default])...',
      cfg_analyze_btn: 'Анализировать',
      cfg_mesh_title: 'Карта стола (Bed Mesh)',
      cfg_min: 'Мин',
      cfg_max: 'Макс',
      cfg_range: 'Разброс (перекос)',
      cfg_tilt_x: 'Наклон X (Л → П)',
      cfg_tilt_y: 'Наклон Y (Перед → Зад)',
      cfg_corners: 'Углы отн. центра',
      cfg_quality_great: 'Отлично (< 0.15 мм)',
      cfg_quality_ok: 'Нормально (0.15–0.35 мм)',
      cfg_quality_warn: 'Стоит выровнять (> 0.35 мм)',
      cfg_no_data: 'Секции Klipper в этом файле не найдены.',
      cfg_front: 'Перед',
      cfg_back: 'Зад',
      cfg_left: 'Лево',
      cfg_right: 'Право',
      cfg_sec_probe: 'Датчик и Z-Offset',
      cfg_sec_shaper: 'Input Shaper',
      cfg_sec_pid: 'PID-калибровка',
      cfg_sec_limits: 'Кинематика и лимиты',
      cfg_sec_extruder: 'Экструдер и область печати',
      cfg_expand: '⛶ Развернуть',
      cfg_3d_hint: '3D: перетащите мышкой для вращения · колёсико — масштаб · двойной клик — сброс · потяните за правый нижний угол для изменения размера окна.',
      ctrl_thermal_summary: 'Температуры и обдув (на лету / предпрогрев)',
      ctrl_fan: 'Обдув %',
      btn_set: 'Задать',
      nav_dashboard: 'Панель',
      nav_printers: 'Принтеры',
      nav_files: 'Файловый менеджер',
      nav_mesh: 'Карта стола',
      nav_account: 'Настройки',
      btn_action_print_plate: 'Кнопка «Распечатать стол»',
      btn_action_send: 'Кнопка «Отправить»',
      action_opt_print: 'Загрузить в облако и сразу печатать',
      action_opt_upload_cloud: 'Только загрузить в облако',
      chk_keep_file_on_print: 'Сохранять файл на принтере при печати',
      ace_title: 'ACE Pro / Филамент',
      ace_slot_empty: 'Пусто',
      ace_drying: 'Сушка',
      no_printer_selected: 'Нет принтера',
      dash_empty_title: 'Подключите Anycubic Cloud',
      dash_empty_desc: 'Войдите в аккаунт для мониторинга принтеров, управления температурами и просмотра камеры.',
      dash_loading_title: 'Загрузка принтеров...',
      dash_loading_desc: 'Подключение к Anycubic Cloud...',
      btn_open_account: 'Открыть аккаунт',
      controls_title: 'Управление печатью',
      cam_title: 'Камера',
      cam_idle_hint: 'Камера выключена. Включите для просмотра видео или записи таймлапса.',
      selected_badge: 'Выбран',
      account_title: 'Аккаунт Anycubic Cloud',
      settings_title: 'Настройки и справка',
      settings_general_title: 'Общие настройки и обновления',
      settings_buttons_title: 'Кнопки печати в OrcaSlicer',
      chk_check_updates: 'Уведомлять о выходе новых версий',
      plugin_version_prefix: 'Установлена версия: v',
      update_avail_msg: 'Доступна новая версия OrcaCubic v{latest} (установлена v{cur}) — обновите в OrcaSlicer: Плагины → Обновить → ⬆️',
      update_open_hub: 'Что нового ↗',
      settings_lang_label: 'Язык интерфейса',
      not_signed_in_short: 'Не авторизован',
      stat_chamber: 'Камера',
      ctrl_aux_fan: 'Доп. обдув %',
      ctrl_chamber_fan: 'Вытяжка %',
      btn_light_on: '💡 Свет: ВКЛ',
      btn_light_off: '💡 Свет: ВЫКЛ',
      ace_dry_title: 'Сушка филамента',
      ace_dry_start: 'Запустить сушку',
      ace_dry_stop: 'Остановить сушку',
      ace_dry_min: 'мин',
      ace_dry_all: 'Все ACE Pro',
      task_opts_title: 'Опции старта печати (Kobra 3 / S1 / X)',
      chk_task_auto_level: 'Автокалибровка стола',
      chk_task_ai_detect: 'AI-контроль печати',
      chk_task_flow_calib: 'Калибровка потока',
      chk_task_vib_comp: 'Компенсация вибраций',
      chk_task_timelapse: 'Таймлапс на принтере',
      chk_ace_auto_map: 'Авто-маппинг слотов ACE Pro',
      nav_history: 'История',
      btn_cooldown: 'Охладить',
      kobra2_idle_temp_hint: 'На Kobra 2 управление температурой, предпрогревом и обдувом в простое не поддерживается стоковой прошивкой (только во время печати).',
      temp_chart_title: 'График температур',
      btn_cam_snap: '📸',
      history_title: 'История печатей',
      history_flt_all: 'Все принтеры',
      history_flt_selected: 'Выбранный принтер',
      history_empty: 'История печатей пока пуста.',
      history_loading: 'Загрузка истории печатей...',
      btn_reprint: 'Повторить',
      status_finished: 'Завершено',
      status_cancelled: 'Отменено',
      status_failed: 'Ошибка',
      chk_sound_on_finish: 'Звуковой сигнал по окончании печати',
      btn_sound_test: '🔊 Тест',
      snap_wait_video: 'Сначала дождитесь появления видео с камеры.',
      snap_saved_default: 'Снимок сохранён.',
      preset_name_ph: 'Название (напр. ASA)',
      btn_add: 'Добавить',
      btn_copy_path: '📋 Копировать путь',
      btn_open_folder: '📂 Открыть',
      path_copied: 'Путь к папке скопирован в буфер обмена.',
      maint_title: 'Напоминания о ТО',
      maint_name_ph: 'Новое напоминание (напр. Ремни)',
      maint_hours_short: 'ч',
      maint_overdue: 'Просрочено',
      maint_remaining: 'ост.',
      btn_reset: 'Сброс',
      hist_period_all: 'Всё время',
      hist_period_7d: '7 дней',
      hist_period_30d: '30 дней',
      hist_search_ph: 'Поиск по файлу...',
      hist_stat_total: 'Всего печатей',
      hist_stat_success: 'Успешность',
      hist_stat_time: 'Общее время',
      hist_stat_filament: 'Пластик',
      notify_title: 'Уведомления (Telegram / Discord / Браузер)',
      chk_notify_browser: 'Уведомления браузера',
      notify_tg_token: 'Telegram Bot Token',
      notify_tg_token_ph: '123456:ABC-DEF...',
      notify_tg_chat: 'Telegram Chat ID',
      notify_tg_chat_ph: 'напр. 123456789',
      chk_tg_bot_enabled: 'Интерактивный Telegram-бот (кнопочное управление в OrcaSlicer)',
      chk_tg_snap_auto_open: 'Автозапуск камеры на 1 кадр для /snap (если закрыта)',
      tg_bot_active: 'Бот: Активен',
      tg_bot_off: 'Бот: Выкл',
      notify_discord_url: 'Discord Webhook URL',
      notify_discord_url_ph: 'https://discord.com/api/webhooks/...',
      chk_notify_finish: 'По окончании',
      chk_notify_pause: 'При паузе',
      chk_notify_error: 'При ошибке',
      btn_notify_test: '🔔 Тест',
      notify_saved_hint: 'Сохранено',
      notify_browser_denied: 'Разрешение на уведомления браузера отклонено.',
      confirm_preheat_active: 'Принтер сейчас печатает! Изменить целевые температуры сопла/стола на {n}°C / {b}°C?',
      hour_short: 'ч'
    }
  };
  let _lang = (navigator.language || '').toLowerCase().startsWith('ru') ? 'ru' : 'en';
  function t(key) {
    return (I18N[_lang] && I18N[_lang][key]) || I18N.en[key] || key;
  }
  let _activeTab = 'dashboard';
  const _TAB_TITLE_KEYS = {
    dashboard: 'nav_dashboard',
    printers: 'nav_printers',
    files: 'nav_files',
    history: 'nav_history',
    mesh: 'nav_mesh',
    account: 'nav_account'
  };
  function switchTab(tabId) {
    if (!_TAB_TITLE_KEYS[tabId]) return;
    _activeTab = tabId;
    Object.keys(_TAB_TITLE_KEYS).forEach(function(id) {
      const nav = document.getElementById('nav-' + id);
      const panel = document.getElementById('tab-' + id);
      if (nav) nav.classList.toggle('active', id === tabId);
      if (panel) panel.classList.toggle('active', id === tabId);
    });
    const titleEl = document.getElementById('topBarTitle');
    if (titleEl) {
      titleEl.setAttribute('data-i18n', _TAB_TITLE_KEYS[tabId]);
      titleEl.textContent = t(_TAB_TITLE_KEYS[tabId]);
    }
    if (tabId === 'mesh' && _cfgParsed) {
      renderCfgMesh();
    }
    if (tabId === 'history' && !_historyLoaded && _lastState && _lastState.config && _lastState.config.has_token) {
      refreshHistory();
    }
  }
  function selectPrinterFromTop(val) {
    if (!val || !_lastState || !_lastState.printers) return;
    const pid = parseInt(val, 10);
    const p = _lastState.printers.find(function(x) { return x.printer_id === pid; });
    if (p) send({action: 'select_printer', printer_id: p.printer_id, printer_name: p.name});
  }
  function printerThumbHtml(imgUrl, sizePx) {
    const sz = Math.round((sizePx || 48) * 0.72);
    const svg = '<svg viewBox="0 0 36 36" width="' + sz + '" height="' + sz + '" fill="none" stroke="#8f98a6" stroke-width="1.8" stroke-linecap="round" stroke-linejoin="round">' +
      '<rect x="5" y="4" width="26" height="28" rx="3"/>' +
      '<line x1="8" y1="12" x2="28" y2="12"/>' +
      '<rect x="14" y="10" width="8" height="6" rx="1.2" fill="#282d35"/>' +
      '<circle cx="18" cy="18.5" r="1.7" fill="#00b894" stroke="none"/>' +
      '<line x1="9" y1="26" x2="27" y2="26"/>' +
      '<line x1="12" y1="26" x2="12" y2="30"/><line x1="24" y1="26" x2="24" y2="30"/>' +
      '</svg>';
    const url = typeof imgUrl === 'string' ? imgUrl.trim() : '';
    if (url.startsWith('https://') || url.startsWith('http://')) {
      return '<img src="' + escapeHtml(url) + '" alt="" referrerpolicy="no-referrer" style="width:100%;height:100%;object-fit:contain;" onerror="this.style.display=\\'none\\';this.nextElementSibling.style.display=\\'flex\\';">' +
        '<span style="display:none;width:100%;height:100%;align-items:center;justify-content:center;">' + svg + '</span>';
    }
    return '<span style="display:flex;width:100%;height:100%;align-items:center;justify-content:center;">' + svg + '</span>';
  }
  function applyLanguage(lang) {
    if (lang === 'en' || lang === 'ru') _lang = lang;
    else _lang = (navigator.language || '').toLowerCase().startsWith('ru') ? 'ru' : 'en';
    document.querySelectorAll('[data-i18n]').forEach(function(el) {
      el.textContent = t(el.getAttribute('data-i18n'));
    });
    document.querySelectorAll('[data-i18n-placeholder]').forEach(function(el) {
      el.placeholder = t(el.getAttribute('data-i18n-placeholder'));
    });
    const stepsEl = document.getElementById('manualTokenSteps');
    if (stepsEl) stepsEl.innerHTML = t('manual_token_steps');
    const hintEl = document.getElementById('modeHint');
    if (hintEl) hintEl.innerHTML = t('mode_hint');
    if (_cfgParsed) { renderCfgMesh(); renderCfgCalibrations(); }
    if (typeof _historyLoaded !== 'undefined' && _historyLoaded) { renderHistory(); }
    const btnLang = document.getElementById('btnLang');
    if (btnLang) btnLang.textContent = _lang === 'ru' ? 'RU' : 'EN';
    const selLang = document.getElementById('selLanguage');
    if (selLang) selLang.value = _lang;
  }
  function setLanguage(lang) {
    const next = (lang === 'ru' || lang === 'en') ? lang : 'en';
    applyLanguage(next);
    send({action: 'set_language', language: next});
    if (_lastState) renderState(_lastState);
  }
  function toggleLanguage() {
    setLanguage(_lang === 'ru' ? 'en' : 'ru');
  }
  let _updateBannerDismissed = '';
  function dismissUpdateBanner() {
    _updateBannerDismissed = (_lastState && _lastState.update_available) || '1';
    const el = document.getElementById('updateBanner');
    if (el) el.classList.remove('show');
  }
  function openUpdatePage() {
    send({action: 'open_update_page'});
  }
  function saveCheckUpdates() {
    const chk = document.getElementById('chkCheckUpdates');
    send({action: 'set_check_updates', check_updates: !!(chk && chk.checked)});
  }
  function saveButtonActions() {
    const ppa = (document.getElementById('selPrintPlateAction') || {}).value || 'print';
    const sa = (document.getElementById('selSendAction') || {}).value || 'upload_only';
    const keep = !!(document.getElementById('chkKeepFileOnPrint') && document.getElementById('chkKeepFileOnPrint').checked);
    send({action: 'set_button_actions', print_plate_action: ppa, send_action: sa, keep_file_on_print: keep});
  }
  function send(payload) {
    if (window.orca && typeof window.orca.postMessage === 'function') {
      window.orca.postMessage(payload);
    }
  }
  function showBanner(kind, text) {
    const el = document.getElementById('banner');
    if (!text) { el.className = 'banner'; el.textContent = ''; return; }
    el.className = 'banner show ' + kind;
    el.textContent = text;
  }
  function refreshPrinters() {
    const btn = document.getElementById('btnRefresh');
    if (btn) { btn.disabled = true; btn.textContent = t('btn_refreshing'); }
    send({action: 'refresh_printers'});
  }
  let _fileSource = 'cloud';
  const _printerFilesState = {
    local: { path: '/', records: null, loading: false, error: '' },
    udisk: { path: '/', records: null, loading: false, error: '' }
  };
  function _formatBytes(bytes) {
    const b = Number(bytes || 0);
    if (b >= 1048576) return (b / 1048576).toFixed(2) + ' MB';
    if (b >= 1024) return (b / 1024).toFixed(1) + ' KB';
    return b + ' B';
  }
  function _formatTs(ts) {
    const n = Number(ts || 0);
    if (!n) return '';
    try {
      const d = new Date(n > 1e11 ? n : n * 1000);
      return d.toLocaleDateString() + ' ' + d.toLocaleTimeString([], { hour: '2-digit', minute: '2-digit' });
    } catch (e) { return ''; }
  }
  function switchFileSource(src) {
    if (src !== 'cloud' && src !== 'local' && src !== 'udisk') src = 'cloud';
    _fileSource = src;
    ['cloud', 'local', 'udisk'].forEach(function(k) {
      const btn = document.getElementById('btnFileSrc' + k.charAt(0).toUpperCase() + k.slice(1));
      if (btn) btn.classList.toggle('active', k === _fileSource);
    });
    if (_fileSource !== 'cloud') {
      const ps = _printerFilesState[_fileSource];
      if (ps.records === null && !ps.loading) {
        requestPrinterFiles(_fileSource, ps.path || '/');
      }
    }
    renderUnifiedFiles(_lastState);
  }
  const _printerFilesTimers = {};
  function requestPrinterFiles(src, path) {
    const ps = _printerFilesState[src];
    if (!ps) return;
    ps.path = path || '/';
    ps.loading = true;
    ps.error = '';
    if (_printerFilesTimers[src]) { clearTimeout(_printerFilesTimers[src]); }
    _printerFilesTimers[src] = setTimeout(function() {
      if (ps.loading) {
        ps.loading = false;
        if (ps.records === null) ps.error = t('printer_files_timeout');
        const btn = document.getElementById('btnRefreshFiles');
        if (btn) { btn.disabled = false; btn.textContent = t('btn_refresh_files'); }
        renderUnifiedFiles(_lastState);
      }
    }, 8000);
    const btn = document.getElementById('btnRefreshFiles');
    if (btn) { btn.disabled = true; btn.textContent = t('btn_loading'); }
    renderUnifiedFiles(_lastState);
    send({action: 'list_printer_files', source: src, path: ps.path});
  }
  function openPrinterDir(dirName) {
    if (_fileSource === 'cloud') return;
    const ps = _printerFilesState[_fileSource];
    const base = (ps.path || '/').replace(/\\/+$/, '');
    const nextPath = (base ? base : '') + '/' + dirName;
    requestPrinterFiles(_fileSource, nextPath);
  }
  function goPrinterParentDir() {
    if (_fileSource === 'cloud') return;
    const ps = _printerFilesState[_fileSource];
    const parts = (ps.path || '/').split('/').filter(Boolean);
    parts.pop();
    const nextPath = '/' + parts.join('/');
    requestPrinterFiles(_fileSource, nextPath);
  }
  function printPrinterFile(filename) {
    if (!confirm(t('confirm_print').replace('{name}', filename))) return;
    const ps = _printerFilesState[_fileSource] || { path: '/' };
    send({action: 'print_printer_file', source: _fileSource, path: ps.path || '/', filename: filename});
  }
  function deletePrinterFile(filename) {
    if (!confirm(t('confirm_delete').replace('{name}', filename))) return;
    const ps = _printerFilesState[_fileSource] || { path: '/' };
    send({action: 'delete_printer_file', source: _fileSource, path: ps.path || '/', filename: filename});
  }
  function refreshFiles() {
    if (_fileSource !== 'cloud') {
      const ps = _printerFilesState[_fileSource];
      requestPrinterFiles(_fileSource, ps ? ps.path : '/');
      return;
    }
    const btn = document.getElementById('btnRefreshFiles');
    if (btn) { btn.disabled = true; btn.textContent = t('btn_loading'); }
    send({action: 'refresh_files'});
  }
  function printCloudFile(fileId, gcodeId, name, url) {
    if (!confirm(t('confirm_print').replace('{name}', name))) return;
    send({action: 'print_cloud_file', file_id: fileId, gcode_id: gcodeId, name: name, url: url || ''});
  }
  function deleteCloudFile(fileId, name) {
    if (!confirm(t('confirm_delete').replace('{name}', name))) return;
    send({action: 'delete_cloud_file', file_id: fileId, name: name});
  }
  function controlPrinter(cmd) {
    if (cmd === 'stop' && !confirm(t('confirm_stop'))) return;
    send({action: 'printer_control', cmd: cmd});
  }
  function changeSpeed(val) {
    if (!val) return;
    send({action: 'printer_control', cmd: 'print_speed', param: val});
    document.getElementById('speedSelect').value = '';
  }
  function _isPrinterActiveJob() {
    if (!_lastState || !Array.isArray(_lastState.printers)) return false;
    const selId = _lastState.config ? _lastState.config.printer_id : null;
    const p = _lastState.printers.find(function(x) { return x.printer_id === selId; }) || _lastState.printers[0];
    return !!(p && (p.status === 'printing' || p.status === 'paused'));
  }
  function setNozzleTemp(overrideVal) {
    const raw = overrideVal !== undefined ? overrideVal : parseInt(document.getElementById('ctrlNozzle').value, 10);
    if (isNaN(raw)) return;
    const val = Math.max(0, Math.min(300, raw));
    if (_isPrinterActiveJob() && !confirm(t('confirm_temp_nozzle').replace('{val}', val))) return;
    document.getElementById('ctrlNozzle').value = val;
    send({action: 'printer_control', cmd: 'set_nozzle', param: val});
  }
  function setBedTemp(overrideVal) {
    const raw = overrideVal !== undefined ? overrideVal : parseInt(document.getElementById('ctrlBed').value, 10);
    if (isNaN(raw)) return;
    const val = Math.max(0, Math.min(120, raw));
    if (_isPrinterActiveJob() && !confirm(t('confirm_temp_bed').replace('{val}', val))) return;
    document.getElementById('ctrlBed').value = val;
    send({action: 'printer_control', cmd: 'set_bed', param: val});
  }
  function setFanSpeed(overrideVal) {
    const raw = overrideVal !== undefined ? overrideVal : parseInt(document.getElementById('ctrlFan').value, 10);
    if (isNaN(raw)) return;
    const val = Math.max(0, Math.min(100, raw));
    document.getElementById('ctrlFan').value = val;
    send({action: 'printer_control', cmd: 'set_fan', param: val});
  }
  function setAuxFanSpeed(overrideVal) {
    const el = document.getElementById('ctrlAuxFan');
    const raw = overrideVal !== undefined ? overrideVal : parseInt(el ? el.value : '', 10);
    if (isNaN(raw)) return;
    const val = Math.max(0, Math.min(100, raw));
    if (el) el.value = val;
    send({action: 'printer_control', cmd: 'set_aux_fan', param: val});
  }
  function setChamberFanSpeed(overrideVal) {
    const el = document.getElementById('ctrlChamberFan');
    const raw = overrideVal !== undefined ? overrideVal : parseInt(el ? el.value : '', 10);
    if (isNaN(raw)) return;
    const val = Math.max(0, Math.min(100, raw));
    if (el) el.value = val;
    send({action: 'printer_control', cmd: 'set_chamber_fan', param: val});
  }
  function toggleLight() {
    send({action: 'toggle_light'});
  }
  function setAceDryPreset(temp, dur) {
    const tEl = document.getElementById('aceDryTemp');
    const dEl = document.getElementById('aceDryDur');
    if (tEl) tEl.value = String(temp);
    if (dEl) dEl.value = String(dur);
  }
  let _aceBoxesCache = [];
  function _getDryableAceBoxes() {
    return (_aceBoxesCache || []).filter(function(b, bi) {
      return Number(b && b.id !== undefined ? b.id : bi) >= 0;
    });
  }
  function _selectedAceDryBoxId() {
    const sel = document.getElementById('aceDryBoxSelect');
    if (sel && sel.style.display !== 'none' && sel.value !== '') {
      if (sel.value === 'all') return 'all';
      return parseInt(sel.value, 10);
    }
    const dryable = _getDryableAceBoxes();
    if (dryable.length && dryable[0] && dryable[0].id !== undefined) {
      return Number(dryable[0].id);
    }
    return 0;
  }
  function _maxAceDryTemp() {
    const boxes = _getDryableAceBoxes();
    const targetId = _selectedAceDryBoxId();
    const relevant = (targetId === 'all' && boxes.length > 1)
      ? boxes
      : boxes.filter(function(b, bi) { return Number(b && b.id !== undefined ? b.id : bi) === targetId; });
    const list = relevant.length ? relevant : boxes;
    const hasAce2 = list.some(function(b) {
      return b && b.model_id !== undefined && b.model_id !== null && Number(b.model_id) !== 40001;
    });
    return hasAce2 ? 65 : 55;
  }
  function updateAceDryButtons() {
    const btnDryStart = document.getElementById('btnAceDryStart');
    const btnDryStop = document.getElementById('btnAceDryStop');
    const tEl = document.getElementById('aceDryTemp');
    const maxT = _maxAceDryTemp();
    if (tEl) {
      tEl.max = String(maxT);
      if (parseInt(tEl.value, 10) > maxT) tEl.value = String(maxT);
    }
    if (!btnDryStart || !btnDryStop) return;
    const boxes = _getDryableAceBoxes();
    const targetId = _selectedAceDryBoxId();
    if (targetId === 'all' && boxes.length > 1) {
      const dryCount = boxes.filter(function(b) { return b && b.drying_status && Number(b.drying_status.status || 0) > 0; }).length;
      btnDryStart.style.display = dryCount < boxes.length ? '' : 'none';
      btnDryStop.style.display = dryCount > 0 ? '' : 'none';
      return;
    }
    const match = boxes.find(function(b, bi) { return Number(b && b.id !== undefined ? b.id : bi) === targetId; }) || boxes[0];
    const isDrying = !!(match && match.drying_status && Number(match.drying_status.status || 0) > 0);
    btnDryStart.style.display = isDrying ? 'none' : '';
    btnDryStop.style.display = isDrying ? '' : 'none';
  }
  function startAceDry() {
    const maxT = _maxAceDryTemp();
    const tVal = parseInt((document.getElementById('aceDryTemp') || {}).value, 10) || 45;
    const dVal = parseInt((document.getElementById('aceDryDur') || {}).value, 10) || 240;
    send({action: 'ace_dry_start', temp: Math.max(35, Math.min(maxT, tVal)), duration_min: Math.max(30, Math.min(1440, dVal)), box_id: _selectedAceDryBoxId()});
  }
  function stopAceDry() {
    send({action: 'ace_dry_stop', box_id: _selectedAceDryBoxId()});
  }
  function saveTaskSettings() {
    function chk(id, def) {
      const el = document.getElementById(id);
      return el ? !!el.checked : def;
    }
    send({
      action: 'set_task_settings',
      task_auto_leveling: chk('chkTaskAutoLevel', false),
      task_ai_detect: chk('chkTaskAiDetect', false),
      task_flow_calibration: chk('chkTaskFlowCalib', false),
      task_vibration_comp: chk('chkTaskVibComp', false),
      task_camera_timelapse: chk('chkTaskTimelapse', false),
      ace_auto_map: chk('chkAceAutoMap', true)
    });
  }

  let _camWs = null;
  let _camPc = null;
  let _camRetryTimers = [];
  let _camTransform = { angle: 0, base_rot: 0, flip_h: false, flip_v: false };
  function applyCamTransformCss() {
    const vid = document.getElementById('camVideo');
    const slider = document.getElementById('camAngle');
    const lbl = document.getElementById('camAngleVal');
    if (!vid) return;
    const fine = Number(_camTransform.angle || 0);
    const base = Number(_camTransform.base_rot || 0);
    const totalDeg = base + fine;
    if (slider) slider.value = String(fine);
    if (lbl) lbl.textContent = (fine > 0 ? '+' : '') + fine.toFixed(1).replace(/\\.0$/, '') + '°' + (base ? (' (' + base + '°)') : '');
    // Exact inscribed-rectangle scale so rotated video fills viewport with zero black corners
    const vp = document.getElementById('camViewport');
    const ratio = (vp && vp.clientHeight > 0) ? Math.max(vp.clientWidth / vp.clientHeight, vp.clientHeight / vp.clientWidth) : 1.333;
    const rad = Math.abs(fine) * Math.PI / 180;
    const autoScale = Math.cos(rad) + Math.sin(rad) * ratio + (fine !== 0 ? 0.02 : 0);
    const sx = (_camTransform.flip_h ? -1 : 1) * autoScale;
    const sy = (_camTransform.flip_v ? -1 : 1) * autoScale;
    vid.style.transform = 'rotate(' + totalDeg + 'deg) scale(' + sx.toFixed(3) + ', ' + sy.toFixed(3) + ')';
  }
  function toggleCamFullscreen() {
    const vp = document.getElementById('camViewport');
    if (!vp) return;
    if (document.fullscreenElement) {
      document.exitFullscreen().catch(function(){});
    } else if (vp.requestFullscreen) {
      vp.requestFullscreen().catch(function(){});
    } else if (vp.webkitRequestFullscreen) {
      vp.webkitRequestFullscreen();
    }
  }
  function updateCamTransform(persist) {
    const slider = document.getElementById('camAngle');
    _camTransform.angle = slider ? parseFloat(slider.value) || 0 : 0;
    applyCamTransformCss();
    if (persist) send({action: 'save_camera_transform', transform: _camTransform});
  }
  function rotateCam90() {
    _camTransform.base_rot = ((Number(_camTransform.base_rot || 0) + 90) % 360);
    applyCamTransformCss();
    send({action: 'save_camera_transform', transform: _camTransform});
  }
  function toggleCamFlip(axis) {
    if (axis === 'h') _camTransform.flip_h = !_camTransform.flip_h;
    else _camTransform.flip_v = !_camTransform.flip_v;
    applyCamTransformCss();
    send({action: 'save_camera_transform', transform: _camTransform});
  }
  function resetCamTransform() {
    _camTransform = { angle: 0, base_rot: 0, flip_h: false, flip_v: false };
    applyCamTransformCss();
    send({action: 'save_camera_transform', transform: _camTransform});
  }
  function setCamUi(active, statusText) {
    document.getElementById('btnCamStart').style.display = active ? 'none' : '';
    document.getElementById('btnCamStop').style.display = active ? '' : 'none';
    const snapBtn = document.getElementById('btnCamSnap');
    if (snapBtn) snapBtn.style.display = active ? '' : 'none';
    const pipBtn = document.getElementById('btnCamPip');
    if (pipBtn) pipBtn.style.display = (active && document.pictureInPictureEnabled) ? '' : 'none';
    document.getElementById('cameraBox').style.display = active ? 'block' : 'none';
    const ph = document.getElementById('camPlaceholder');
    if (ph) ph.style.display = active ? 'none' : 'flex';
    document.getElementById('camStatus').textContent = statusText || '';
    if (active) setTimeout(applyCamTransformCss, 50);
  }
  function toggleCamPip() {
    const vid = document.getElementById('camVideo');
    if (!vid || !document.pictureInPictureEnabled) return;
    if (document.pictureInPictureElement) {
      document.exitPictureInPicture().catch(function(){});
    } else if (vid.requestPictureInPicture) {
      vid.requestPictureInPicture().catch(function(){});
    }
  }
  function copyTimelapseDir() {
    const el = document.getElementById('tlDirInput');
    const txt = (el && el.value ? el.value : '').trim();
    if (!txt) return;
    if (navigator.clipboard && navigator.clipboard.writeText) {
      navigator.clipboard.writeText(txt).then(function() { showBanner('ok', t('path_copied')); }).catch(function() {});
    } else {
      const ta = document.createElement('textarea');
      ta.value = txt;
      document.body.appendChild(ta);
      ta.select();
      try { document.execCommand('copy'); showBanner('ok', t('path_copied')); } catch (e) {}
      document.body.removeChild(ta);
    }
  }
  let _tempDisabledIdle = false;
  let _preheatPresets = [
    { name: 'PLA', nozzle: 200, bed: 60 },
    { name: 'PETG', nozzle: 235, bed: 75 },
    { name: 'ABS', nozzle: 250, bed: 100 }
  ];
  function renderPreheatPresets(presets) {
    if (Array.isArray(presets) && presets.length) _preheatPresets = presets;
    const bar = document.getElementById('preheatPresetsBar');
    if (bar) {
      bar.innerHTML = '';
      _preheatPresets.forEach(function(pr) {
        const b = document.createElement('button');
        b.className = 'secondary sm';
        b.textContent = pr.name;
        b.title = pr.name + ' ' + pr.nozzle + '°C / ' + pr.bed + '°C';
        b.disabled = _tempDisabledIdle;
        b.onclick = function() { preheatPrinter(pr.nozzle, pr.bed); };
        bar.appendChild(b);
      });
      const cool = document.createElement('button');
      cool.className = 'secondary sm';
      cool.textContent = t('btn_cooldown');
      cool.disabled = _tempDisabledIdle;
      cool.onclick = function() { preheatPrinter(0, 0); };
      bar.appendChild(cool);
    }
    const edList = document.getElementById('preheatEditorList');
    if (edList) {
      edList.innerHTML = '';
      _preheatPresets.forEach(function(pr, idx) {
        const row = document.createElement('div');
        row.className = 'row';
        row.style.justifyContent = 'space-between';
        row.innerHTML = '<span style="font-size:12px;"><strong>' + escapeHtml(pr.name) + '</strong> · ' + pr.nozzle + '°C / ' + pr.bed + '°C</span>';
        const del = document.createElement('button');
        del.className = 'secondary sm';
        del.textContent = '✕';
        del.onclick = function() { deletePreheatPreset(idx); };
        row.appendChild(del);
        edList.appendChild(row);
      });
    }
  }
  function togglePreheatEditor() {
    const ed = document.getElementById('preheatEditor');
    if (ed) ed.style.display = ed.style.display === 'none' ? 'block' : 'none';
  }
  function addPreheatPreset() {
    const nameEl = document.getElementById('newPresetName');
    const nEl = document.getElementById('newPresetNozzle');
    const bEl = document.getElementById('newPresetBed');
    const name = (nameEl && nameEl.value ? nameEl.value : '').trim().slice(0, 20);
    if (!name) return;
    const nozzle = Math.max(0, Math.min(320, parseInt(nEl ? nEl.value : '200', 10) || 0));
    const bed = Math.max(0, Math.min(120, parseInt(bEl ? bEl.value : '60', 10) || 0));
    const next = _preheatPresets.slice(0, 11);
    next.push({ name: name, nozzle: nozzle, bed: bed });
    if (nameEl) nameEl.value = '';
    renderPreheatPresets(next);
    send({action: 'save_preheat_presets', presets: next});
  }
  function deletePreheatPreset(idx) {
    const next = _preheatPresets.filter(function(_, i) { return i !== idx; });
    if (!next.length) return;
    renderPreheatPresets(next);
    send({action: 'save_preheat_presets', presets: next});
  }
  function preheatPrinter(nozzle, bed) {
    if (_isPrinterActiveJob() && !confirm(t('confirm_temp_preheat').replace('{nozzle}', nozzle).replace('{bed}', bed))) return;
    const nEl = document.getElementById('ctrlNozzle');
    const bEl = document.getElementById('ctrlBed');
    if (nEl) nEl.value = String(nozzle);
    if (bEl) bEl.value = String(bed);
    send({action: 'printer_control', cmd: 'preheat', nozzle: nozzle, bed: bed});
  }
  let _soundOnFinish = true;
  function saveSoundOnFinish() {
    const chk = document.getElementById('chkSoundOnFinish');
    _soundOnFinish = !!(chk && chk.checked);
    send({action: 'set_sound_on_finish', enabled: _soundOnFinish});
  }
  function showBrowserNotification(title, body) {
    try {
      if (typeof Notification !== 'undefined' && Notification.permission === 'granted') {
        new Notification(title || 'OrcaCubic', { body: body || '' });
      }
    } catch (e) {}
  }
  function toggleBrowserNotify(checked) {
    if (checked && typeof Notification !== 'undefined' && Notification.permission === 'default') {
      Notification.requestPermission().then(function(perm) {
        if (perm !== 'granted') {
          const el = document.getElementById('chkNotifyBrowser');
          if (el) el.checked = false;
          showBanner('err', t('notify_browser_denied'));
        }
        saveNotificationSettings();
      }).catch(function() { saveNotificationSettings(); });
      return;
    }
    saveNotificationSettings();
  }
  function saveNotificationSettings() {
    const tgTokEl = document.getElementById('inpTelegramToken');
    const dcUrlEl = document.getElementById('inpDiscordWebhook');
    const payload = {
      action: 'save_notifications',
      notify_browser: !!(document.getElementById('chkNotifyBrowser') && document.getElementById('chkNotifyBrowser').checked),
      notify_on_finish: !!(document.getElementById('chkNotifyFinish') && document.getElementById('chkNotifyFinish').checked),
      notify_on_pause: !!(document.getElementById('chkNotifyPause') && document.getElementById('chkNotifyPause').checked),
      notify_on_error: !!(document.getElementById('chkNotifyError') && document.getElementById('chkNotifyError').checked),
      notify_telegram_chat_id: ((document.getElementById('inpTelegramChatId') || {}).value || '').trim(),
      telegram_bot_enabled: !!(document.getElementById('chkTelegramBotEnabled') && document.getElementById('chkTelegramBotEnabled').checked),
      telegram_snap_auto_open: !!(document.getElementById('chkTelegramSnapAutoOpen') && document.getElementById('chkTelegramSnapAutoOpen').checked)
    };
    const tgVal = (tgTokEl && tgTokEl.value ? tgTokEl.value : '').trim();
    const dcVal = (dcUrlEl && dcUrlEl.value ? dcUrlEl.value : '').trim();
    if (tgVal) { payload.notify_telegram_token = tgVal; tgTokEl.value = ''; }
    if (dcVal) { payload.notify_discord_webhook = dcVal; dcUrlEl.value = ''; }
    send(payload);
  }
  function testNotifications() {
    if (document.getElementById('chkNotifyBrowser') && document.getElementById('chkNotifyBrowser').checked) {
      showBrowserNotification('OrcaCubic', 'Test notification from OrcaCubic');
    }
    send({action: 'test_notifications'});
  }
  function playFinishChime() {
    try {
      const AC = window.AudioContext || window.webkitAudioContext;
      if (!AC) return;
      const ctx = new AC();
      const notes = [523.25, 659.25, 783.99];
      const now = ctx.currentTime;
      notes.forEach(function(freq, idx) {
        const osc = ctx.createOscillator();
        const gain = ctx.createGain();
        osc.type = 'sine';
        osc.frequency.setValueAtTime(freq, now + idx * 0.14);
        gain.gain.setValueAtTime(0.0001, now + idx * 0.14);
        gain.gain.exponentialRampToValueAtTime(0.14, now + idx * 0.14 + 0.03);
        gain.gain.exponentialRampToValueAtTime(0.0001, now + idx * 0.14 + 0.36);
        osc.connect(gain);
        gain.connect(ctx.destination);
        osc.start(now + idx * 0.14);
        osc.stop(now + idx * 0.14 + 0.38);
      });
      setTimeout(function() { try { ctx.close(); } catch (e) {} }, 1200);
    } catch (e) {}
  }
  function captureCamSnapshot() {
    const vid = document.getElementById('camVideo');
    if (!vid || !vid.videoWidth || !vid.videoHeight) {
      showBanner('info', t('snap_wait_video'));
      return;
    }
    const c = document.createElement('canvas');
    c.width = vid.videoWidth;
    c.height = vid.videoHeight;
    const ctx = c.getContext('2d');
    _drawLeveledFrame(ctx, vid, c.width, c.height);
    const dataUrl = c.toDataURL('image/png');
    const comma = dataUrl.indexOf(',');
    const b64 = comma !== -1 ? dataUrl.slice(comma + 1) : '';
    if (b64) send({action: 'save_snapshot', data_b64: b64});
  }
  let _camReconnectCount = 0;
  let _camActiveDesired = false;
  function startCamera(isRetry) {
    if (!isRetry) _camReconnectCount = 0;
    _camActiveDesired = true;
    setCamUi(true, isRetry ? t('cam_reconnecting') : t('cam_connecting'));
    send({action: 'camera_open'});
  }
  let _tlRecorder = null;
  let _tlChunks = [];
  let _tlTimer = null;
  let _tlFrames = 0;
  let _tlCanvas = null;
  let _tlCtx = null;
  let _tlMime = 'video/mp4';
  let _tlMode = '5000';
  let _tlLastLayer = -1;
  let _tlProbeCanvas = null;
  let _tlProbeCtx = null;
  let _tlPrevFrame = null;
  let _tlSawMotion = true;
  let _tlStillTicks = 0;
  let _tlLastCaptureTs = 0;

  function _drawLeveledFrame(ctx, vid, w, h) {
    ctx.save();
    ctx.fillStyle = '#000';
    ctx.fillRect(0, 0, w, h);
    ctx.translate(w / 2, h / 2);
    const fine = Number(_camTransform.angle || 0);
    const base = Number(_camTransform.base_rot || 0);
    const totalRad = (base + fine) * Math.PI / 180;
    const ratio = Math.max(w / h, h / w);
    const fineRad = Math.abs(fine) * Math.PI / 180;
    const autoScale = Math.cos(fineRad) + Math.sin(fineRad) * ratio + (fine !== 0 ? 0.02 : 0);
    const sx = (_camTransform.flip_h ? -1 : 1) * autoScale;
    const sy = (_camTransform.flip_v ? -1 : 1) * autoScale;
    ctx.rotate(totalRad);
    ctx.scale(sx, sy);
    ctx.drawImage(vid, -w / 2, -h / 2, w, h);
    ctx.restore();
  }

  function _captureTimelapseFrame() {
    const vid = document.getElementById('camVideo');
    if (!_tlRecorder || _tlRecorder.state === 'inactive' || !vid || !_tlCtx) return;
    if (_tlRecorder.state === 'paused') {
      try { _tlRecorder.resume(); } catch (e) {}
    }
    _drawLeveledFrame(_tlCtx, vid, _tlCanvas.width, _tlCanvas.height);
    _tlFrames += 1;
    _tlLastCaptureTs = Date.now();
    document.getElementById('tlStatus').textContent = t('tl_recording').replace('{n}', _tlFrames);
    setTimeout(function() {
      if (_tlRecorder && _tlRecorder.state === 'recording') {
        try { _tlRecorder.pause(); } catch (e) {}
      }
    }, 90);
  }

  function _frameMotionScore(vid) {
    if (!_tlProbeCanvas) {
      _tlProbeCanvas = document.createElement('canvas');
      _tlProbeCanvas.width = 64;
      _tlProbeCanvas.height = 48;
      _tlProbeCtx = _tlProbeCanvas.getContext('2d', { willReadFrequently: true });
    }
    _tlProbeCtx.drawImage(vid, 0, 0, 64, 48);
    const cur = _tlProbeCtx.getImageData(0, 0, 64, 48).data;
    if (!_tlPrevFrame) {
      _tlPrevFrame = new Uint8ClampedArray(cur);
      return 999;
    }
    let diff = 0;
    for (let i = 0; i < cur.length; i += 4) {
      diff += Math.abs(cur[i] - _tlPrevFrame[i]) + Math.abs(cur[i + 1] - _tlPrevFrame[i + 1]);
    }
    _tlPrevFrame.set(cur);
    return diff / (64 * 48 * 2);
  }

  function startTimelapse() {
    const vid = document.getElementById('camVideo');
    if (!vid || !vid.videoWidth || !vid.videoHeight) {
      document.getElementById('tlStatus').textContent = t('tl_wait_video');
      return;
    }
    if (typeof MediaRecorder === 'undefined') {
      document.getElementById('tlStatus').textContent = t('tl_no_recorder');
      return;
    }
    const w = vid.videoWidth;
    const h = vid.videoHeight;
    _tlCanvas = document.createElement('canvas');
    _tlCanvas.width = w;
    _tlCanvas.height = h;
    _tlCtx = _tlCanvas.getContext('2d');
    const stream = _tlCanvas.captureStream(15);

    const candidates = ['video/mp4', 'video/webm;codecs=vp9', 'video/webm;codecs=vp8', 'video/webm'];
    _tlMime = candidates.find(function(m) { return MediaRecorder.isTypeSupported(m); }) || '';
    _tlChunks = [];
    _tlFrames = 0;
    _tlLastLayer = -1;
    _tlPrevFrame = null;
    _tlSawMotion = true;
    _tlStillTicks = 0;
    _tlLastCaptureTs = 0;
    _tlMode = document.getElementById('tlInterval').value || '5000';

    _tlRecorder = _tlMime ? new MediaRecorder(stream, { mimeType: _tlMime }) : new MediaRecorder(stream);
    _tlRecorder.ondataavailable = function(e) { if (e.data && e.data.size > 0) _tlChunks.push(e.data); };
    _tlRecorder.onstop = function() {
      if (!_tlChunks.length) {
        document.getElementById('tlStatus').textContent = t('tl_no_frames');
        return;
      }
      const blob = new Blob(_tlChunks, { type: _tlMime || 'video/mp4' });
      const ext = (_tlMime && _tlMime.indexOf('mp4') !== -1) ? 'mp4' : 'webm';
      document.getElementById('tlStatus').textContent = t('tl_saving').replace('{n}', _tlFrames);
      const reader = new FileReader();
      reader.onloadend = function() {
        const res = String(reader.result || '');
        const comma = res.indexOf(',');
        const b64 = comma !== -1 ? res.slice(comma + 1) : '';
        if (!b64) {
          document.getElementById('tlStatus').textContent = t('tl_encode_err');
          return;
        }
        send({ action: 'save_timelapse', ext: ext, frames: _tlFrames, data_b64: b64 });
      };
      reader.readAsDataURL(blob);
    };
    _tlRecorder.start();

    if (_tlMode === 'layer') {
      _captureTimelapseFrame();
      document.getElementById('tlStatus').textContent = t('tl_layer_mode').replace('{n}', _tlFrames);
    } else if (_tlMode === 'park') {
      document.getElementById('tlStatus').textContent = t('tl_park_wait');
      _tlTimer = setInterval(function() {
        if (!_tlRecorder || _tlRecorder.state === 'inactive') return;
        const motion = _frameMotionScore(vid);
        if (motion > 4.5) {
          _tlSawMotion = true;
          _tlStillTicks = 0;
        } else if (motion < 2.2) {
          _tlStillTicks += 1;
          if (_tlSawMotion && _tlStillTicks >= 2 && (Date.now() - _tlLastCaptureTs) > 2500) {
            _tlSawMotion = false;
            _captureTimelapseFrame();
          }
        }
      }, 350);
    } else {
      const intervalMs = parseInt(_tlMode, 10) || 5000;
      _captureTimelapseFrame();
      _tlTimer = setInterval(_captureTimelapseFrame, intervalMs);
    }
    _tlManualStopped = false;
    document.getElementById('btnTlStart').style.display = 'none';
    document.getElementById('btnTlStop').style.display = '';
    document.getElementById('tlInterval').disabled = true;
  }

  function stopTimelapse(byUser) {
    if (byUser) _tlManualStopped = true;
    if (_tlTimer) { clearInterval(_tlTimer); _tlTimer = null; }
    if (_tlRecorder && _tlRecorder.state !== 'inactive') {
      try {
        if (_tlRecorder.state === 'paused') _tlRecorder.resume();
        _tlRecorder.stop();
      } catch (e) {}
    }
    _tlRecorder = null;
    document.getElementById('btnTlStart').style.display = '';
    document.getElementById('btnTlStop').style.display = 'none';
    document.getElementById('tlInterval').disabled = false;
  }

  let _tlAutoEnabled = false;
  let _tlManualStopped = false;
  let _tlPrevPrinterStatus = '';
  function toggleTimelapseAuto(checked) {
    _tlAutoEnabled = !!checked;
    send({action: 'set_timelapse_auto', enabled: _tlAutoEnabled});
  }
  function saveTimelapseDir() {
    const val = (document.getElementById('tlDirInput').value || '').trim();
    send({action: 'set_timelapse_dir', path: val});
  }
  let _agoraClient = null;
  let _agoraSdkPromise = null;
  function loadAgoraSdk() {
    if (window.AgoraRTC) return Promise.resolve(window.AgoraRTC);
    if (_agoraSdkPromise) return _agoraSdkPromise;
    _agoraSdkPromise = new Promise(function(resolve, reject) {
      const s = document.createElement('script');
      s.src = 'https://cdn.jsdelivr.net/npm/agora-rtc-sdk-ng@4.24.10/AgoraRTC_N-production.js';
      s.integrity = 'sha384-Fryxcc/iPzIxW4hBocNoKhgrAirY/sADbjunHrckZ2n33q76zjpXZz6tv0qy9Jsc';
      s.crossOrigin = 'anonymous';
      s.async = true;
      s.onload = function() {
        if (window.AgoraRTC) resolve(window.AgoraRTC);
        else { _agoraSdkPromise = null; reject(new Error('AgoraRTC global missing')); }
      };
      s.onerror = function() {
        _agoraSdkPromise = null;
        reject(new Error('Failed to load Agora Web SDK from cdn.jsdelivr.net'));
      };
      document.head.appendChild(s);
    });
    return _agoraSdkPromise;
  }
  async function connectAgoraCamera(cfg) {
    stopCamera(true);
    setCamUi(true, t('cam_ws_connecting').replace('{region}', 'Agora RTC'));
    try {
      const AgoraRTC = await loadAgoraSdk();
      try { AgoraRTC.setLogLevel(3); } catch (e) {}
      const client = AgoraRTC.createClient({ mode: 'live', codec: 'h264' });
      _agoraClient = client;
      await client.setClientRole('host');
      if (cfg.encryption_mode && cfg.encryption_key) {
        if (!window.crypto || !window.crypto.subtle) {
          throw new Error('Web Crypto (crypto.subtle) is unavailable in this insecure page context');
        }
        if (cfg.encryption_kdf_salt) {
          const bin = atob(cfg.encryption_kdf_salt);
          const saltBytes = new Uint8Array(bin.length);
          for (let i = 0; i < bin.length; i++) saltBytes[i] = bin.charCodeAt(i);
          client.setEncryptionConfig(cfg.encryption_mode, cfg.encryption_key, saltBytes);
        } else {
          client.setEncryptionConfig(cfg.encryption_mode, cfg.encryption_key);
        }
      }
      function attachVideoTrack(track) {
        const vid = document.getElementById('camVideo');
        if (!vid || !track) return;
        const msTrack = typeof track.getMediaStreamTrack === 'function' ? track.getMediaStreamTrack() : null;
        if (msTrack) {
          vid.muted = true;
          vid.playsInline = true;
          vid.srcObject = new MediaStream([msTrack]);
          vid.onloadedmetadata = function() { vid.play().catch(function(){}); };
          vid.play().catch(function(){});
        } else if (typeof track.play === 'function') {
          track.play(vid);
        }
        _camReconnectCount = 0;
        setCamUi(true, t('cam_active').replace('{region}', 'Agora RTC'));
      }
      client.on('user-published', async function(user, mediaType) {
        try {
          await client.subscribe(user, mediaType);
          if (mediaType === 'video' && user.videoTrack) {
            attachVideoTrack(user.videoTrack);
          }
        } catch (e) {
          setCamUi(true, 'Agora subscribe error: ' + (e && e.message ? e.message : e));
        }
      });
      client.on('user-unpublished', function(user, mediaType) {
        if (mediaType === 'video') {
          setCamUi(true, t('cam_waiting_printer').replace('{n}', '1'));
        }
      });
      client.on('crypt-error', function() {
        setCamUi(true, 'Agora encryption error (key/salt mismatch)');
      });
      client.on('connection-state-change', function(curState) {
        if (curState === 'DISCONNECTED' && _agoraClient === client) {
          if (_camReconnectCount < 2) {
            _camReconnectCount += 1;
            setCamUi(true, t('cam_dropped_retry').replace('{st}', curState).replace('{n}', _camReconnectCount));
            _camRetryTimers.push(setTimeout(function() { startCamera(true); }, 2500));
          } else {
            setCamUi(true, t('cam_dropped_final').replace('{st}', curState));
          }
        }
      });
      setCamUi(true, t('cam_waiting_printer').replace('{n}', '1'));
      await client.join(cfg.app_id, cfg.channel, cfg.token || null, cfg.uid || null);
      if (client.remoteUsers && client.remoteUsers.length) {
        for (let i = 0; i < client.remoteUsers.length; i++) {
          const u = client.remoteUsers[i];
          if (u.hasVideo) {
            await client.subscribe(u, 'video');
            if (u.videoTrack) attachVideoTrack(u.videoTrack);
          }
        }
      }
    } catch (e) {
      setCamUi(true, 'Agora camera error: ' + (e && e.message ? e.message : e));
    }
  }
  function stopCamera(silent) {
    if (!silent) _camActiveDesired = false;
    stopTimelapse();
    _camRetryTimers.forEach(function(t) { clearTimeout(t); });
    _camRetryTimers = [];
    if (_agoraClient) {
      try { _agoraClient.removeAllListeners(); _agoraClient.leave().catch(function(){}); } catch (e) {}
      _agoraClient = null;
    }
    if (_camWs) { try { _camWs.close(); } catch (e) {} _camWs = null; }
    if (_camPc) { try { _camPc.close(); } catch (e) {} _camPc = null; }
    const vid = document.getElementById('camVideo');
    if (vid) vid.srcObject = null;
    setCamUi(false, '');
    if (!silent) send({action: 'camera_close'});
  }
  async function connectKvsWebRtc(cfg) {
    stopCamera(true);
    setCamUi(true, t('cam_ws_connecting').replace('{region}', cfg.region || ''));
    let gotAnswer = false;
    try {
      const pc = new RTCPeerConnection({ iceServers: cfg.ice_servers || [] });
      _camPc = pc;
      pc.addTransceiver('video', { direction: 'recvonly' });
      pc.addTransceiver('audio', { direction: 'recvonly' });
      pc.ontrack = function(ev) {
        const vid = document.getElementById('camVideo');
        if (vid && ev.streams && ev.streams[0]) {
          vid.muted = true;
          vid.playsInline = true;
          vid.srcObject = ev.streams[0];
          vid.onloadedmetadata = function() {
            applyCamTransformCss();
            vid.play().catch(function(){});
          };
          vid.play().catch(function(){});
          _camReconnectCount = 0;
          setCamUi(true, t('cam_active').replace('{region}', cfg.region || 'AWS KVS'));
        }
      };
      let _iceDropTimer = null;
      pc.oniceconnectionstatechange = function() {
        if (_camPc !== pc) return;
        const st = pc.iceConnectionState;
        if (st === 'connected' || st === 'completed') {
          if (_iceDropTimer) { clearTimeout(_iceDropTimer); _iceDropTimer = null; }
          _camReconnectCount = 0;
          setCamUi(true, t('cam_active').replace('{region}', cfg.region || 'AWS KVS'));
        } else if (st === 'checking') {
          setCamUi(true, t('cam_ice_checking'));
        } else if (st === 'failed' || st === 'disconnected' || st === 'closed') {
          if (!_camActiveDesired) return;
          if (_iceDropTimer) return;
          const graceMs = st === 'disconnected' ? 4000 : 1200;
          _iceDropTimer = setTimeout(function() {
            _iceDropTimer = null;
            if (_camPc !== pc || !_camActiveDesired) return;
            const cur = pc.iceConnectionState;
            if (cur === 'connected' || cur === 'completed') return;
            _camReconnectCount += 1;
            const delayMs = Math.min(10000, 2000 + _camReconnectCount * 1500);
            setCamUi(true, t('cam_dropped_retry').replace('{st}', cur).replace('{n}', _camReconnectCount));
            _camRetryTimers.push(setTimeout(function() {
              if (_camActiveDesired) startCamera(true);
            }, delayMs));
          }, graceMs);
          _camRetryTimers.push(_iceDropTimer);
        }
      };
      const ws = new WebSocket(cfg.wss_url);
      _camWs = ws;
      pc.onicecandidate = function(ev) {
        if (ev.candidate && ws.readyState === WebSocket.OPEN) {
          ws.send(JSON.stringify({
            action: 'ICE_CANDIDATE',
            messagePayload: btoa(JSON.stringify(ev.candidate))
          }));
        }
      };
      function sendOffer(offerPayload, attempt) {
        if (gotAnswer || ws.readyState !== WebSocket.OPEN) return;
        setCamUi(true, t('cam_waiting_printer').replace('{n}', attempt));
        ws.send(JSON.stringify({
          action: 'SDP_OFFER',
          messagePayload: offerPayload
        }));
      }
      ws.onopen = async function() {
        setCamUi(true, t('cam_ws_open'));
        const offer = await pc.createOffer({ offerToReceiveVideo: true, offerToReceiveAudio: false });
        await pc.setLocalDescription(offer);
        const encoded = btoa(JSON.stringify(pc.localDescription));
        sendOffer(encoded, 1);
        _camRetryTimers.push(setTimeout(function() { sendOffer(encoded, 2); }, 2500));
        _camRetryTimers.push(setTimeout(function() { sendOffer(encoded, 3); }, 6000));
        _camRetryTimers.push(setTimeout(function() {
          if (!gotAnswer && _camActiveDesired && _camPc === pc) {
            _camReconnectCount += 1;
            setCamUi(true, t('cam_reconnecting'));
            startCamera(true);
          }
        }, 11500));
      };
      ws.onmessage = async function(ev) {
        if (!ev.data) return;
        let msg;
        try { msg = JSON.parse(ev.data); } catch (e) { return; }
        if (!msg.messagePayload) return;
        let payload;
        try { payload = JSON.parse(atob(msg.messagePayload)); } catch (e) { return; }
        if (msg.messageType === 'SDP_ANSWER') {
          gotAnswer = true;
          _camRetryTimers.forEach(function(t) { clearTimeout(t); });
          _camRetryTimers = [];
          setCamUi(true, t('cam_sdp_answer'));
          await pc.setRemoteDescription(new RTCSessionDescription(payload));
        } else if (msg.messageType === 'ICE_CANDIDATE') {
          await pc.addIceCandidate(new RTCIceCandidate(payload));
        }
      };
      ws.onclose = function(ev) {
        if (!gotAnswer) {
          setCamUi(true, t('cam_ws_closed').replace('{code}', ev.code).replace('{reason}', ev.reason ? (': ' + ev.reason) : ''));
          if (_camActiveDesired && _camWs === ws) {
            _camRetryTimers.push(setTimeout(function() {
              if (_camActiveDesired) startCamera(true);
            }, 3000));
          }
        }
      };
      ws.onerror = function() {
        if (!gotAnswer) {
          setCamUi(true, t('cam_ws_error'));
        }
      };
    } catch (err) {
      setCamUi(true, t('cam_webrtc_error') + err);
    }
  }
  function formatEta(remainMin) {
    if (!remainMin || remainMin <= 0) return '—';
    const eta = new Date(Date.now() + remainMin * 60000);
    const hh = String(eta.getHours()).padStart(2, '0');
    const mm = String(eta.getMinutes()).padStart(2, '0');
    const h = Math.floor(remainMin / 60);
    const m = Math.round(remainMin % 60);
    const dur = h > 0 ? (h + t('hour_short') + ' ' + m + t('min_short')) : (m + ' ' + t('min_short'));
    return dur + ' (~' + hh + ':' + mm + ')';
  }
  let _uploadState = null;
  function effectivePrinterStatus(p) {
    if (!p || !p.online) return 'offline';
    if (p.status === 'downloading') return 'downloading';
    const hasLiveTemps = (p.nozzle_temp !== null && p.nozzle_temp !== undefined) ||
      (p.bed_temp !== null && p.bed_temp !== undefined);
    if (
      p.status === 'printing' &&
      hasLiveTemps &&
      (p.current_layer || 0) === 0 &&
      (p.total_layers || 0) === 0 &&
      (p.remaining_time_min || 0) === 0 &&
      (p.target_nozzle_temp || 0) <= 0 &&
      (p.target_bed_temp || 0) <= 0
    ) {
      return 'downloading';
    }
    return p.status || 'idle';
  }
  function renderMonitor(printers, selectedId) {
    const card = document.getElementById('monitorCard');
    const p = printers.find(function(x) { return x.printer_id === selectedId; }) || printers[0];
    if (!p) { card.style.display = 'none'; return; }
    card.style.display = 'grid';
    const thumbEl = document.getElementById('monitorPrinterThumb');
    if (thumbEl) thumbEl.innerHTML = printerThumbHtml(p.img_url, 76);
    document.getElementById('monitorTitle').textContent = p.name;
    const metaEl = document.getElementById('monitorModelMeta');
    if (metaEl) {
      const mParts = [p.model, p.firmware_version ? (t('fw_prefix') + p.firmware_version) : ''].filter(Boolean);
      metaEl.textContent = mParts.join(' · ');
    }
    const statusMap = {
      idle: t('status_idle'),
      downloading: t('status_downloading'),
      printing: t('status_printing'),
      paused: t('status_paused'),
      offline: t('status_offline')
    };
    const effStatus = (_uploadState && _uploadState.active) ? 'downloading' : effectivePrinterStatus(p);
    const badge = document.getElementById('monitorBadge');
    badge.className = 'badge ' + effStatus;
    if (_uploadState && _uploadState.active) {
      badge.textContent = t('status_downloading') + ' ' + (_uploadState.pct || 0) + '%';
    } else if (effStatus === 'downloading') {
      badge.textContent = (p.progress || 0) > 0 ? (t('status_downloading') + ' ' + p.progress + '%') : t('status_downloading');
    } else {
      badge.textContent = statusMap[effStatus] || effStatus;
    }
    document.getElementById('monitorFile').textContent = (_uploadState && _uploadState.active && _uploadState.text)
      ? _uploadState.text
      : (p.current_file
          ? (t('file_prefix') + p.current_file)
          : (p.firmware_version ? (t('fw_prefix') + p.firmware_version) : t('no_active_job')));
    const lifeParts = [];
    if (p.total_print_time) {
      const fmtTime = _lang === 'ru'
        ? String(p.total_print_time).replace('hour', 'ч ').replace('min', 'м')
        : String(p.total_print_time).replace('hour', 'h ').replace('min', 'm');
      lifeParts.push(t('life_total') + fmtTime);
    }
    if (p.material_used) lifeParts.push(t('life_filament') + p.material_used);
    if (p.print_count > 0) lifeParts.push(t('life_prints') + p.print_count);
    const lifeEl = document.getElementById('monitorLifetime');
    if (lifeEl) {
      lifeEl.textContent = lifeParts.join(' · ');
      lifeEl.style.display = lifeParts.length ? '' : 'none';
    }
    const pct = (_uploadState && _uploadState.active)
      ? (_uploadState.pct || 0)
      : ((effStatus === 'printing' || effStatus === 'paused' || effStatus === 'downloading') ? (p.progress || 0) : 0);
    document.getElementById('monitorProgressBar').style.width = pct + '%';
    document.getElementById('statProgress').textContent = pct + '%';
    document.getElementById('statLayers').textContent = p.total_layers > 0
      ? (p.current_layer + ' / ' + p.total_layers)
      : '—';
    document.getElementById('statRemain').textContent = (effStatus === 'printing' || effStatus === 'paused')
      ? formatEta(p.remaining_time_min)
      : '—';
    const nt = p.nozzle_temp !== null && p.nozzle_temp !== undefined ? Math.round(p.nozzle_temp) : null;
    const tnt = p.target_nozzle_temp !== null && p.target_nozzle_temp !== undefined ? Math.round(p.target_nozzle_temp) : null;
    document.getElementById('statNozzle').textContent = nt !== null
      ? (tnt !== null ? (nt + ' / ' + tnt + ' °C') : (nt + ' °C'))
      : '—';
    const bt = p.bed_temp !== null && p.bed_temp !== undefined ? Math.round(p.bed_temp) : null;
    const tbt = p.target_bed_temp !== null && p.target_bed_temp !== undefined ? Math.round(p.target_bed_temp) : null;
    document.getElementById('statBed').textContent = bt !== null
      ? (tbt !== null ? (bt + ' / ' + tbt + ' °C') : (bt + ' °C'))
      : '—';
    const chBox = document.getElementById('statChamberBox');
    const chEl = document.getElementById('statChamber');
    const ct = p.chamber_temp !== null && p.chamber_temp !== undefined && Number(p.chamber_temp) > 0 ? Math.round(p.chamber_temp) : null;
    const tct = p.target_chamber_temp !== null && p.target_chamber_temp !== undefined && Number(p.target_chamber_temp) > 0 ? Math.round(p.target_chamber_temp) : null;
    if (chBox && chEl) {
      if (ct !== null) {
        chBox.style.display = '';
        chEl.textContent = tct !== null ? (ct + ' / ' + tct + ' °C') : (ct + ' °C');
      } else {
        chBox.style.display = 'none';
      }
    }
    const rowAux = document.getElementById('rowAuxFan');
    const inpAux = document.getElementById('ctrlAuxFan');
    if (rowAux) {
      const hasAux = p.aux_fan_pct !== null && p.aux_fan_pct !== undefined;
      rowAux.style.display = hasAux ? '' : 'none';
      if (hasAux && inpAux && document.activeElement !== inpAux) inpAux.value = String(Math.round(p.aux_fan_pct));
    }
    const rowChFan = document.getElementById('rowChamberFan');
    const inpChFan = document.getElementById('ctrlChamberFan');
    if (rowChFan) {
      const hasChFan = p.chamber_fan_pct !== null && p.chamber_fan_pct !== undefined;
      rowChFan.style.display = hasChFan ? '' : 'none';
      if (hasChFan && inpChFan && document.activeElement !== inpChFan) inpChFan.value = String(Math.round(p.chamber_fan_pct));
    }
    const isKobra2 = /kobra\\s*2/i.test(String(p.model || '') + ' ' + String(p.name || ''))
      || ['20021', '20022', '20023'].indexOf(String(p.machine_type || '')) !== -1;
    const effStK2 = effectivePrinterStatus(p);
    _tempDisabledIdle = isKobra2 && effStK2 !== 'printing' && effStK2 !== 'paused';
    const k2Hint = document.getElementById('kobra2IdleTempHint');
    if (k2Hint) k2Hint.style.display = _tempDisabledIdle ? 'block' : 'none';
    const preBar = document.getElementById('preheatPresetsBar');
    if (preBar) {
      preBar.querySelectorAll('button').forEach(function(b) { b.disabled = _tempDisabledIdle; });
    }
    ['ctrlNozzle', 'btnNozzleSet', 'btnNozzleZero', 'ctrlBed', 'btnBedSet', 'btnBedZero', 'ctrlFan', 'btnFanSet', 'btnFanZero'].forEach(function(id) {
      const el = document.getElementById(id);
      if (el) el.disabled = _tempDisabledIdle;
    });
    const btnLight = document.getElementById('btnToggleLight');
    if (btnLight) {
      const showLight = !!p.has_light || (p.light_on !== null && p.light_on !== undefined);
      btnLight.style.display = showLight ? '' : 'none';
      if (showLight) {
        const isOn = p.light_on === true;
        btnLight.textContent = t(isOn ? 'btn_light_on' : 'btn_light_off');
        btnLight.style.borderColor = isOn ? 'var(--accent)' : '';
        btnLight.style.color = isOn ? 'var(--accent)' : '';
      }
    }

    const activeJob = p.status === 'printing' || p.status === 'paused';
    document.getElementById('btnPause').style.display = p.status === 'printing' ? '' : 'none';
    document.getElementById('btnResume').style.display = p.status === 'paused' ? '' : 'none';
    document.getElementById('btnStop').disabled = !activeJob;
    document.getElementById('speedSelect').disabled = effStatus !== 'printing';
    const wasActive = (_tlPrevPrinterStatus === 'printing' || _tlPrevPrinterStatus === 'paused');
    _tlPrevPrinterStatus = effStatus;

    if (_tlRecorder && _tlMode === 'layer' && effStatus === 'printing' && p.current_layer > 0) {
      if (_tlLastLayer !== p.current_layer) {
        _tlLastLayer = p.current_layer;
        _captureTimelapseFrame();
      }
    }

    if (effStatus === 'idle') {
      _tlManualStopped = false;
    }

    // Auto-start camera & timelapse when print starts (unless user manually stopped it for this print)
    if (_tlAutoEnabled && !_tlRecorder && !_tlManualStopped && effStatus === 'printing') {
      const vid = document.getElementById('camVideo');
      if (vid && vid.videoWidth > 0 && vid.videoHeight > 0) {
        startTimelapse();
      } else if (!_camActiveDesired) {
        startCamera(false);
      }
    }

    // Auto-save timelapse when print finishes (printing/paused -> idle)
    if (_tlRecorder && wasActive && effStatus === 'idle') {
      stopTimelapse();
    }
    if (wasActive && effStatus === 'idle' && _soundOnFinish) {
      playFinishChime();
    }
    pushTempSample(p);
    renderTempChart(p.printer_id);
    renderAceBox(p);
  }
  const _tempHistory = {};
  function pushTempSample(p) {
    if (!p || p.printer_id === undefined) return;
    const hasN = p.nozzle_temp !== null && p.nozzle_temp !== undefined;
    const hasB = p.bed_temp !== null && p.bed_temp !== undefined;
    if (!hasN && !hasB) return;
    const key = String(p.printer_id);
    if (!_tempHistory[key]) _tempHistory[key] = [];
    const arr = _tempHistory[key];
    arr.push({
      ts: Date.now(),
      nozzle: hasN ? Number(p.nozzle_temp) : null,
      targetNozzle: p.target_nozzle_temp !== null && p.target_nozzle_temp !== undefined ? Number(p.target_nozzle_temp) : null,
      bed: hasB ? Number(p.bed_temp) : null,
      targetBed: p.target_bed_temp !== null && p.target_bed_temp !== undefined ? Number(p.target_bed_temp) : null,
      chamber: (p.chamber_temp !== null && p.chamber_temp !== undefined && Number(p.chamber_temp) > 0) ? Number(p.chamber_temp) : null
    });
    if (arr.length > 240) arr.splice(0, arr.length - 240);
  }
  function renderTempChart(printerId) {
    const canvas = document.getElementById('tempChartCanvas');
    const legendEl = document.getElementById('tempChartLegend');
    if (!canvas) return;
    const samples = _tempHistory[String(printerId)] || [];
    const dpr = Math.min(window.devicePixelRatio || 1, 2);
    const W = Math.max(260, Math.round(canvas.clientWidth || 440));
    const H = 140;
    if (canvas.width !== Math.round(W * dpr) || canvas.height !== Math.round(H * dpr)) {
      canvas.width = Math.round(W * dpr);
      canvas.height = Math.round(H * dpr);
    }
    const ctx = canvas.getContext('2d');
    ctx.setTransform(dpr, 0, 0, dpr, 0, 0);
    ctx.clearRect(0, 0, W, H);
    ctx.fillStyle = '#14161a';
    ctx.fillRect(0, 0, W, H);
    const padL = 36, padR = 10, padT = 12, padB = 18;
    const pw = W - padL - padR, ph = H - padT - padB;
    let maxT = 80;
    let hasChamber = false;
    samples.forEach(function(s) {
      [s.nozzle, s.targetNozzle, s.bed, s.targetBed, s.chamber].forEach(function(v) {
        if (v !== null && v > maxT) maxT = v;
      });
      if (s.chamber !== null) hasChamber = true;
    });
    maxT = Math.ceil((maxT + 15) / 25) * 25;
    ctx.strokeStyle = 'rgba(143,152,166,0.16)';
    ctx.lineWidth = 1;
    ctx.fillStyle = '#8f98a6';
    ctx.font = '10px ui-monospace, monospace';
    ctx.textAlign = 'right';
    ctx.textBaseline = 'middle';
    for (let i = 0; i <= 4; i++) {
      const val = Math.round((maxT / 4) * i);
      const y = padT + ph - (val / maxT) * ph;
      ctx.beginPath(); ctx.moveTo(padL, y); ctx.lineTo(W - padR, y); ctx.stroke();
      ctx.fillText(val + '°', padL - 5, y);
    }
    function drawSeries(getter, color, dashed) {
      ctx.save();
      ctx.strokeStyle = color;
      ctx.lineWidth = dashed ? 1.2 : 2;
      if (dashed) ctx.setLineDash([4, 4]);
      ctx.beginPath();
      let started = false;
      const n = samples.length;
      for (let i = 0; i < n; i++) {
        const v = getter(samples[i]);
        if (v === null || v === undefined) continue;
        const x = n > 1 ? (padL + (i / (n - 1)) * pw) : (padL + pw);
        const y = padT + ph - Math.max(0, Math.min(1, v / maxT)) * ph;
        if (!started) { ctx.moveTo(x, y); started = true; }
        else ctx.lineTo(x, y);
      }
      if (started) ctx.stroke();
      ctx.restore();
    }
    if (samples.length) {
      drawSeries(function(s) { return s.targetNozzle > 0 ? s.targetNozzle : null; }, 'rgba(245,158,11,0.45)', true);
      drawSeries(function(s) { return s.targetBed > 0 ? s.targetBed : null; }, 'rgba(56,189,248,0.45)', true);
      drawSeries(function(s) { return s.nozzle; }, '#f59e0b', false);
      drawSeries(function(s) { return s.bed; }, '#38bdf8', false);
      if (hasChamber) drawSeries(function(s) { return s.chamber; }, '#a78bfa', false);
    }
    if (legendEl) {
      const last = samples.length ? samples[samples.length - 1] : null;
      const parts = [
        '<span style="color:#f59e0b;">● ' + escapeHtml(t('stat_nozzle')) + (last && last.nozzle !== null ? (' ' + Math.round(last.nozzle) + '°') : '') + '</span>',
        '<span style="color:#38bdf8;">● ' + escapeHtml(t('stat_bed')) + (last && last.bed !== null ? (' ' + Math.round(last.bed) + '°') : '') + '</span>'
      ];
      if (hasChamber) {
        parts.push('<span style="color:#a78bfa;">● ' + escapeHtml(t('stat_chamber')) + (last && last.chamber !== null ? (' ' + Math.round(last.chamber) + '°') : '') + '</span>');
      }
      legendEl.innerHTML = parts.join('');
    }
  }
  function renderAceBox(p) {
    const card = document.getElementById('aceBoxCard');
    const grid = document.getElementById('aceSlotsGrid');
    const badge = document.getElementById('aceDryingBadge');
    if (!card || !grid) return;
    const boxes = (p && Array.isArray(p.multi_color_box)) ? p.multi_color_box : [];
    if (!boxes.length) {
      card.style.display = 'none';
      return;
    }
    card.style.display = 'block';
    const dryableBoxes = boxes.filter(function(b, bi) {
      return Number(b && b.id !== undefined ? b.id : bi) >= 0;
    });
    const dryParts = [];
    dryableBoxes.forEach(function(box, bi) {
      const temp = box.temp !== undefined && box.temp !== null ? (Math.round(box.temp) + '°C') : '';
      const hum = (box.humidity !== undefined && box.humidity !== null && Number(box.humidity) > 0)
        ? (Math.round(Number(box.humidity)) + '%')
        : '';
      const envStr = [temp, hum].filter(Boolean).join(' ');
      const ds = box.drying_status || {};
      if (ds && Number(ds.status || 0) > 0) {
        const rem = Number(ds.remain_time || 0);
        const tgt = Number(ds.target_temp || 0);
        const pref = dryableBoxes.length > 1 ? ('ACE #' + (bi + 1) + ': ') : '';
        dryParts.push(pref + t('ace_drying') + (tgt ? (' ' + tgt + '°C') : '') + (rem ? (' · ' + rem + ' ' + t('min_short')) : ''));
      } else if (envStr) {
        dryParts.push((dryableBoxes.length > 1 ? ('ACE #' + (bi + 1) + ' ') : '') + envStr);
      }
    });
    const html = [];
    let aceUnitIdx = 0;
    boxes.forEach(function(box, bi) {
      const boxId = box.id !== undefined ? Number(box.id) : bi;
      if (boxId >= 0) aceUnitIdx += 1;
      const slots = Array.isArray(box.slots) ? box.slots : [];
      slots.forEach(function(sl, si) {
        const idx = sl.index !== undefined ? Number(sl.index) : si;
        const mat = String(sl.type || sl.material_type || '').trim();
        const col = Array.isArray(sl.color) && sl.color.length >= 3
          ? ('rgb(' + sl.color[0] + ',' + sl.color[1] + ',' + sl.color[2] + ')')
          : (typeof sl.color === 'string' && sl.color ? sl.color : '');
        const stVal = sl.status !== undefined && sl.status !== null ? Number(sl.status) : null;
        const editVal = sl.edit_status !== undefined && sl.edit_status !== null ? Number(sl.edit_status) : null;
        const empty = (!mat && !col) || editVal === 2 || (stVal !== null && stVal !== 5);
        const swatch = (!empty && col)
          ? '<span style="display:inline-block;width:12px;height:12px;border-radius:50%;background:' + escapeHtml(col) + ';border:1px solid rgba(255,255,255,0.25);flex:none;"></span>'
          : '<span style="display:inline-block;width:12px;height:12px;border-radius:50%;border:1px dashed var(--muted);flex:none;"></span>';
        const hexCol = Array.isArray(sl.color) && sl.color.length >= 3
          ? ('#' + sl.color.slice(0, 3).map(function(v) { return Math.max(0, Math.min(255, Number(v) || 0)).toString(16).padStart(2, '0'); }).join(''))
          : '#00b894';
        const displayNum = bi * 4 + idx + 1;
        const unitPrefix = (dryableBoxes.length > 1 && boxId >= 0) ? ('ACE ' + aceUnitIdx + ' · ') : '';
        html.push(
          '<div class="stat" style="display:flex;align-items:center;gap:8px;padding:8px 10px;cursor:pointer;" onclick="openAceSlotEditor(' + boxId + ',' + idx + ',\\'' + escapeHtml(mat || 'PLA') + '\\',\\'' + hexCol + '\\',' + displayNum + ')">' +
          swatch +
          '<div style="min-width:0;">' +
          '<div class="stat-label">' + unitPrefix + '#' + displayNum + ' ✎</div>' +
          '<div style="font-size:12px;font-weight:600;white-space:nowrap;overflow:hidden;text-overflow:ellipsis;">' +
          escapeHtml(empty ? t('ace_slot_empty') : (mat || 'Filament')) +
          '</div></div></div>'
        );
      });
    });
    if (badge) badge.textContent = dryParts.join(' · ');
    grid.innerHTML = html.join('');
    _aceBoxesCache = boxes;
    const dryCtrl = document.getElementById('aceDryControls');
    if (dryCtrl) dryCtrl.style.display = dryableBoxes.length > 0 ? '' : 'none';
    const selBox = document.getElementById('aceDryBoxSelect');
    if (selBox) {
      if (dryableBoxes.length > 1) {
        const prevVal = selBox.value;
        const opts = ['<option value="all">' + escapeHtml(t('ace_dry_all')) + ' (' + dryableBoxes.length + ')</option>'];
        dryableBoxes.forEach(function(b, bi) {
          const bid = b && b.id !== undefined ? Number(b.id) : bi;
          opts.push('<option value="' + bid + '">ACE #' + (bi + 1) + '</option>');
        });
        selBox.innerHTML = opts.join('');
        selBox.value = (prevVal && Array.from(selBox.options).some(function(o) { return o.value === prevVal; })) ? prevVal : 'all';
        selBox.style.display = '';
      } else {
        selBox.style.display = 'none';
      }
    }
    updateAceDryButtons();
  }
  let _aceEditTarget = null;
  function openAceSlotEditor(boxId, slotIdx, mat, hexCol, displayNum) {
    _aceEditTarget = { box_id: boxId, slot_id: slotIdx };
    const ed = document.getElementById('aceSlotEditor');
    const lbl = document.getElementById('aceEditSlotLabel');
    const matEl = document.getElementById('aceEditMat');
    const colEl = document.getElementById('aceEditColor');
    if (lbl) lbl.textContent = '#' + (displayNum !== undefined ? displayNum : (boxId < 0 ? (slotIdx + 1) : (boxId * 4 + slotIdx + 1)));
    if (matEl) matEl.value = mat || 'PLA';
    if (colEl) colEl.value = hexCol || '#00b894';
    if (ed) ed.style.display = 'block';
  }
  function closeAceSlotEditor() {
    _aceEditTarget = null;
    const ed = document.getElementById('aceSlotEditor');
    if (ed) ed.style.display = 'none';
  }
  function saveAceSlot() {
    if (!_aceEditTarget) return;
    const mat = (document.getElementById('aceEditMat') || {}).value || 'PLA';
    const hex = String((document.getElementById('aceEditColor') || {}).value || '#00b894').replace('#', '');
    const rgb = [
      parseInt(hex.slice(0, 2), 16) || 0,
      parseInt(hex.slice(2, 4), 16) || 184,
      parseInt(hex.slice(4, 6), 16) || 148
    ];
    send({
      action: 'set_ace_slot',
      box_id: _aceEditTarget.box_id,
      slot_id: _aceEditTarget.slot_id,
      material_type: mat,
      color_rgb: rgb
    });
    closeAceSlotEditor();
  }
  function saveManualToken() {
    const val = document.getElementById('manualToken').value.trim();
    if (!val) { showBanner('err', t('enter_token')); return; }
    document.getElementById('manualToken').value = '';
    send({action: 'set_token', token: val});
  }
  let _lastState = null;
  function applyPrinterFilter() {
    if (!_lastState) return;
    renderPrintersList(_lastState);
  }
  function renderPrintersList(st) {
    const listEl = document.getElementById('printersList');
    const printers = st.printers || [];
    if (!printers.length) {
      listEl.textContent = st.config && st.config.has_token
        ? t('no_printers')
        : t('login_to_see_printers');
      return;
    }
    const q = (document.getElementById('printerSearch').value || '').trim().toLowerCase();
    const flt = document.getElementById('printerStatusFilter').value || 'all';
    const filtered = printers.filter(function(p) {
      if (flt === 'idle' && p.status !== 'idle') return false;
      if (flt === 'printing' && p.status !== 'printing' && p.status !== 'paused') return false;
      if (flt === 'online' && !p.online) return false;
      if (q) {
        const hay = (p.name + ' ' + (p.model || '') + ' ' + p.printer_id).toLowerCase();
        if (hay.indexOf(q) === -1) return false;
      }
      return true;
    });
    if (!filtered.length) {
      listEl.textContent = t('no_printers_filter');
      return;
    }
    listEl.innerHTML = '';
    const grid = document.createElement('div');
    grid.className = 'printers-grid';
    filtered.forEach(function(p) {
      const div = document.createElement('div');
      const selected = st.config && st.config.printer_id === p.printer_id;
      div.className = 'printer-card' + (selected ? ' selected' : '');
      div.onclick = function() {
        send({action: 'select_printer', printer_id: p.printer_id, printer_name: p.name});
      };
      const effStatus = effectivePrinterStatus(p);
      const statusMap = {
        idle: t('status_idle'),
        downloading: (p.progress || 0) > 0 ? (t('status_downloading') + ' ' + p.progress + '%') : t('status_downloading'),
        printing: t('status_printing') + ' ' + p.progress + '%',
        paused: t('status_paused'),
        offline: t('status_offline')
      };
      const tempParts = [];
      if (p.nozzle_temp !== null && p.nozzle_temp !== undefined) tempParts.push(t('nozzle_short') + ' ' + Math.round(p.nozzle_temp) + '°C');
      if (p.bed_temp !== null && p.bed_temp !== undefined) tempParts.push(t('bed_short') + ' ' + Math.round(p.bed_temp) + '°C');
      const meta = [p.model || ('ID ' + p.printer_id), tempParts.join(' · ')].filter(Boolean).join(' · ');
      const lifeParts = [];
      if (p.total_print_time) {
        const fmtTime = _lang === 'ru'
          ? String(p.total_print_time).replace('hour', 'ч ').replace('min', 'м')
          : String(p.total_print_time).replace('hour', 'h ').replace('min', 'm');
        lifeParts.push(t('life_total') + fmtTime);
      }
      if (p.material_used) lifeParts.push(t('life_filament') + p.material_used);
      if (p.print_count > 0) lifeParts.push(t('life_prints') + p.print_count);
      const lifeLine = lifeParts.length
        ? ('<div class="sub tabular" style="margin-top:4px;font-size:12px;">' + escapeHtml(lifeParts.join(' · ')) + '</div>')
        : '';
      const fileLine = p.current_file ? ('<div class="sub" style="margin-top:3px;white-space:nowrap;overflow:hidden;text-overflow:ellipsis;">' + escapeHtml(p.current_file) + '</div>') : '';
      const isBusy = effStatus === 'printing' || effStatus === 'paused' || effStatus === 'downloading';
      const pct = isBusy ? Math.max(0, Math.min(100, Number(p.progress || 0))) : 0;
      const etaTxt = (effStatus === 'printing' || effStatus === 'paused') && p.remaining_time_min > 0 ? (' · ' + formatEta(p.remaining_time_min)) : '';
      const progLine = isBusy
        ? ('<div class="progress-track" style="height:6px;margin:6px 0 2px;"><div class="progress-fill" style="width:' + pct + '%;"></div></div>' +
           '<div class="sub tabular" style="font-size:11px;">' + pct + '%' + escapeHtml(etaTxt) + '</div>')
        : '';
      const selPill = selected ? ('<span class="selected-pill">' + escapeHtml(t('selected_badge')) + '</span>') : '';
      div.innerHTML =
        '<div class="printer-card-thumb">' + printerThumbHtml(p.img_url, 56) + '</div>' +
        '<div class="printer-card-body">' +
          '<div class="printer-card-head"><span class="printer-card-name" style="display:flex;align-items:center;gap:6px;"><span class="status-dot ' + effStatus + '"></span>' + escapeHtml(p.name) + '</span>' +
          '<span class="badge ' + effStatus + '">' + (statusMap[effStatus] || effStatus) + '</span></div>' +
          '<div class="sub tabular" style="margin-top:4px;">' + escapeHtml(meta) + '</div>' +
          progLine + lifeLine + fileLine + selPill +
        '</div>';
      grid.appendChild(div);
    });
    listEl.appendChild(grid);
  }
  let _maintItems = [];
  let _activePrinterHours = 0;
  function parseLifetimeHours(raw) {
    if (!raw) return 0;
    const s = String(raw).toLowerCase();
    const hm = s.match(/(\\d+(?:\\.\\d+)?)\\s*(?:h|hour|ч)/);
    const mm = s.match(/(\\d+(?:\\.\\d+)?)\\s*(?:m|min|м)/);
    return (hm ? parseFloat(hm[1]) : 0) + (mm ? parseFloat(mm[1]) / 60 : 0);
  }
  function renderMaintenance(printers, selId, items) {
    const card = document.getElementById('maintenanceCard');
    const listEl = document.getElementById('maintenanceList');
    const hrsLbl = document.getElementById('maintHoursLabel');
    if (!card || !listEl) return;
    const p = (printers || []).find(function(x) { return x.printer_id === selId; }) || (printers && printers[0]);
    if (!p) { card.style.display = 'none'; return; }
    card.style.display = 'block';
    _activePrinterHours = parseLifetimeHours(p.total_print_time);
    if (Array.isArray(items)) _maintItems = items;
    if (hrsLbl) hrsLbl.textContent = p.name + ' · ' + _activePrinterHours.toFixed(1) + ' ' + t('maint_hours_short');
    listEl.innerHTML = '';
    _maintItems.forEach(function(it) {
      const elapsed = Math.max(0, _activePrinterHours - Number(it.last_reset_h || 0));
      const interval = Math.max(1, Number(it.interval_h || 100));
      const pct = Math.min(100, (elapsed / interval) * 100);
      const overdue = elapsed >= interval;
      const rem = Math.max(0, interval - elapsed);
      const row = document.createElement('div');
      row.className = 'stat';
      row.style.padding = '10px 12px';
      const statusHtml = overdue
        ? '<span class="badge offline">' + escapeHtml(t('maint_overdue')) + '</span>'
        : '<span class="sub tabular" style="font-size:12px;">' + rem.toFixed(0) + ' ' + escapeHtml(t('maint_hours_short')) + ' ' + escapeHtml(t('maint_remaining')) + '</span>';
      row.innerHTML =
        '<div class="row" style="justify-content:space-between; margin-bottom:6px;">' +
          '<div><strong>' + escapeHtml(it.name) + '</strong> <span class="sub tabular">(' + elapsed.toFixed(0) + ' / ' + interval + ' ' + escapeHtml(t('maint_hours_short')) + ')</span></div>' +
          '<div class="row" style="gap:6px;">' + statusHtml + '</div>' +
        '</div>' +
        '<div class="progress-track" style="height:6px;margin:0;"><div class="progress-fill" style="width:' + pct.toFixed(1) + '%;background:' + (overdue ? 'var(--danger)' : (pct > 80 ? 'var(--warn)' : 'var(--accent)')) + ';"></div></div>';
      const rightBox = row.querySelector('.row > .row');
      const btnRst = document.createElement('button');
      btnRst.className = 'secondary sm';
      btnRst.textContent = t('btn_reset');
      btnRst.onclick = function() { resetMaintenanceItem(it.id); };
      const btnDel = document.createElement('button');
      btnDel.className = 'secondary sm';
      btnDel.textContent = '✕';
      btnDel.onclick = function() { deleteMaintenanceItem(it.id); };
      rightBox.appendChild(btnRst);
      rightBox.appendChild(btnDel);
      listEl.appendChild(row);
    });
  }
  function resetMaintenanceItem(id) {
    const next = _maintItems.map(function(it) {
      return it.id === id ? Object.assign({}, it, { last_reset_h: Number(_activePrinterHours.toFixed(1)) }) : it;
    });
    _maintItems = next;
    send({action: 'save_maintenance_items', items: next});
  }
  function deleteMaintenanceItem(id) {
    const next = _maintItems.filter(function(it) { return it.id !== id; });
    _maintItems = next;
    send({action: 'save_maintenance_items', items: next});
  }
  function addMaintenanceItem() {
    const nEl = document.getElementById('newMaintName');
    const hEl = document.getElementById('newMaintHours');
    const name = (nEl && nEl.value ? nEl.value : '').trim().slice(0, 40);
    if (!name) return;
    const hrs = Math.max(1, parseInt(hEl ? hEl.value : '100', 10) || 100);
    const next = _maintItems.slice(0, 9);
    next.push({ id: 'm_' + Date.now(), name: name, interval_h: hrs, last_reset_h: Number(_activePrinterHours.toFixed(1)) });
    if (nEl) nEl.value = '';
    _maintItems = next;
    send({action: 'save_maintenance_items', items: next});
  }
  function renderState(st) {
    _lastState = st;
    if (st.config && st.config.language) {
      applyLanguage(st.config.language);
    }
    const btnRef = document.getElementById('btnRefresh');
    if (btnRef) { btnRef.disabled = false; btnRef.textContent = t('btn_refresh'); }
    const btnFiles = document.getElementById('btnRefreshFiles');
    if (btnFiles) { btnFiles.disabled = false; btnFiles.textContent = t('btn_refresh_files'); }
    const updEl = document.getElementById('lastUpdated');
    if (updEl && st.updated_at) { updEl.textContent = t('updated_prefix') + st.updated_at; }
    const spaceEl = document.getElementById('cloudSpace');
    if (spaceEl) { spaceEl.textContent = (st.cloud_storage && st.cloud_storage.label) ? (t('used_prefix') + st.cloud_storage.label) : ''; }
    const spaceBar = document.getElementById('cloudSpaceBar');
    if (spaceBar) {
      const usedB = st.cloud_storage && Number(st.cloud_storage.used_bytes || 0);
      const totalB = st.cloud_storage && Number(st.cloud_storage.total_bytes || 0);
      const pctUsed = totalB > 0 ? Math.max(0, Math.min(100, (usedB / totalB) * 100)) : 0;
      spaceBar.style.width = pctUsed.toFixed(1) + '%';
      spaceBar.style.background = pctUsed > 95 ? 'var(--danger)' : (pctUsed > 80 ? 'var(--warn)' : 'var(--accent)');
    }
    const tlDirEl = document.getElementById('tlDirInput');
    if (tlDirEl && document.activeElement !== tlDirEl) {
      tlDirEl.value = (st.config && st.config.timelapse_dir) ? st.config.timelapse_dir : (st.default_timelapse_dir || '');
    }
    const tlAutoEl = document.getElementById('tlAutoCheckbox');
    if (tlAutoEl && st.config) {
      _tlAutoEnabled = !!st.config.timelapse_auto;
      tlAutoEl.checked = _tlAutoEnabled;
    }
    if (st.config) {
      const cfgChkMap = {
        chkTaskAutoLevel: !!st.config.task_auto_leveling,
        chkTaskAiDetect: !!st.config.task_ai_detect,
        chkTaskFlowCalib: !!st.config.task_flow_calibration,
        chkTaskVibComp: !!st.config.task_vibration_comp,
        chkTaskTimelapse: !!st.config.task_camera_timelapse,
        chkAceAutoMap: st.config.ace_auto_map !== false
      };
      Object.keys(cfgChkMap).forEach(function(id) {
        const el = document.getElementById(id);
        if (el) el.checked = cfgChkMap[id];
      });
    }
    const authEl = document.getElementById('authStatus');
    const hasHelper = !!st.has_login_helper;
    const hasToken = !!(st.config && st.config.has_token);
    document.getElementById('btnLogin').style.display = (hasHelper && !hasToken) ? '' : 'none';
    document.getElementById('btnRelogin').style.display = (hasHelper && hasToken) ? '' : 'none';
    document.getElementById('btnLogout').style.display = hasToken ? '' : 'none';
    if (!hasHelper && !hasToken) {
      document.getElementById('manualTokenBox').open = true;
    }
    if (hasToken) {
      const userLabel = st.user && st.user.email ? ' (' + st.user.email + ')' : '';
      authEl.textContent = t('signed_in') + userLabel;
    } else {
      authEl.textContent = hasHelper
        ? t('not_signed_in_helper')
        : t('not_signed_in_manual');
    }
    const sideAuth = document.getElementById('sideAuthText');
    if (sideAuth) {
      sideAuth.textContent = hasToken
        ? ((st.user && st.user.email) ? st.user.email : t('signed_in'))
        : t('not_signed_in_short');
    }
    const printers = st.printers || [];
    const files = st.cloud_files || [];
    const selId = st.config ? st.config.printer_id : null;
    const activePrinter = printers.find(function(x) { return x.printer_id === selId; }) || printers[0] || null;
    const cntP = document.getElementById('navPrintersCount');
    if (cntP) cntP.textContent = String(printers.length);
    const cntF = document.getElementById('navFilesCount');
    if (cntF) cntF.textContent = String(files.length);
    const sideThumb = document.getElementById('sidePrinterThumb');
    const sideName = document.getElementById('sidePrinterName');
    const sideDot = document.getElementById('sidePrinterDot');
    const sideState = document.getElementById('sidePrinterState');
    if (activePrinter) {
      const eff = effectivePrinterStatus(activePrinter);
      const stLabels = { idle: t('status_idle'), downloading: t('status_downloading'), printing: t('status_printing'), paused: t('status_paused'), offline: t('status_offline') };
      if (sideThumb) sideThumb.innerHTML = printerThumbHtml(activePrinter.img_url, 32);
      if (sideName) sideName.textContent = activePrinter.name;
      if (sideDot) sideDot.className = 'status-dot ' + eff;
      if (sideState) sideState.textContent = stLabels[eff] || eff;
    } else {
      if (sideThumb) sideThumb.innerHTML = printerThumbHtml('', 32);
      if (sideName) sideName.textContent = t('no_printer_selected');
      if (sideDot) sideDot.className = 'status-dot';
      if (sideState) sideState.textContent = '—';
    }
    const topSel = document.getElementById('topPrinterSelect');
    if (topSel) {
      if (printers.length > 1) {
        topSel.style.display = '';
        topSel.innerHTML = printers.map(function(p) {
          const isSel = activePrinter && p.printer_id === activePrinter.printer_id;
          return '<option value="' + p.printer_id + '"' + (isSel ? ' selected' : '') + '>' + escapeHtml(p.name) + '</option>';
        }).join('');
      } else {
        topSel.style.display = 'none';
      }
    }
    const dashEmpty = document.getElementById('dashEmptyState');
    if (dashEmpty) {
      const showEmpty = !hasToken || !printers.length;
      dashEmpty.style.display = showEmpty ? 'block' : 'none';
      const titleEl = document.getElementById('dashEmptyTitle');
      const descEl = document.getElementById('dashEmptyDesc');
      const btnDL = document.getElementById('btnDashLogin');
      const btnDA = document.getElementById('btnDashAccount');
      const isLoading = hasToken && !printers.length && !st.updated_at;
      if (titleEl) titleEl.textContent = isLoading ? t('dash_loading_title') : (hasToken ? t('no_printers') : t('dash_empty_title'));
      if (descEl) descEl.textContent = isLoading ? t('dash_loading_desc') : (hasToken ? '' : t('dash_empty_desc'));
      if (btnDL) btnDL.style.display = (hasHelper && !hasToken) ? '' : 'none';
      if (btnDA) btnDA.style.display = isLoading ? 'none' : '';
    }
    if (selId && st.config && st.config.camera_transforms && st.config.camera_transforms[String(selId)]) {
      const saved = st.config.camera_transforms[String(selId)];
      _camTransform = {
        angle: Number(saved.angle || 0),
        base_rot: Number(saved.base_rot || 0),
        flip_h: !!saved.flip_h,
        flip_v: !!saved.flip_v
      };
      applyCamTransformCss();
    }
    const selPPA = document.getElementById('selPrintPlateAction');
    if (selPPA && st.config && st.config.print_plate_action) selPPA.value = st.config.print_plate_action;
    const selSA = document.getElementById('selSendAction');
    if (selSA && st.config && st.config.send_action) selSA.value = st.config.send_action;
    const chkKeep = document.getElementById('chkKeepFileOnPrint');
    if (chkKeep && st.config) chkKeep.checked = !!st.config.keep_file_on_print;
    const chkUpd = document.getElementById('chkCheckUpdates');
    if (chkUpd && st.config) chkUpd.checked = st.config.check_updates !== false;
    const chkSound = document.getElementById('chkSoundOnFinish');
    if (chkSound && st.config) {
      _soundOnFinish = st.config.sound_on_finish !== false;
      chkSound.checked = _soundOnFinish;
    }
    if (st.config) {
      if (Array.isArray(st.config.preheat_presets)) renderPreheatPresets(st.config.preheat_presets);
      const nb = document.getElementById('chkNotifyBrowser');
      if (nb) nb.checked = !!st.config.notify_browser;
      const nf = document.getElementById('chkNotifyFinish');
      if (nf) nf.checked = st.config.notify_on_finish !== false;
      const np = document.getElementById('chkNotifyPause');
      if (np) np.checked = st.config.notify_on_pause !== false;
      const ne = document.getElementById('chkNotifyError');
      if (ne) ne.checked = st.config.notify_on_error !== false;
      const chatEl = document.getElementById('inpTelegramChatId');
      if (chatEl && document.activeElement !== chatEl) chatEl.value = st.config.notify_telegram_chat_id || '';
      const tgBotChk = document.getElementById('chkTelegramBotEnabled');
      if (tgBotChk) tgBotChk.checked = !!st.config.telegram_bot_enabled;
      const tgSnapChk = document.getElementById('chkTelegramSnapAutoOpen');
      if (tgSnapChk) tgSnapChk.checked = st.config.telegram_snap_auto_open !== false;
      const tgBadge = document.getElementById('tgBotStatusBadge');
      if (tgBadge) {
        tgBadge.textContent = st.telegram_bot_running ? t('tg_bot_active') : t('tg_bot_off');
        tgBadge.style.color = st.telegram_bot_running ? 'var(--accent)' : 'var(--muted)';
      }
      const tgHint = document.getElementById('telegramTokenHint');
      if (tgHint) tgHint.textContent = st.config.has_telegram_token ? (t('notify_saved_hint') + ': ' + (st.config.telegram_token_preview || '***')) : '';
      const dcHint = document.getElementById('discordWebhookHint');
      if (dcHint) dcHint.textContent = st.config.has_discord_webhook ? (t('notify_saved_hint') + ': ' + (st.config.discord_webhook_preview || '***')) : '';
    }
    const verEl = document.getElementById('pluginVersionLabel');
    if (verEl && st.plugin_version) verEl.textContent = t('plugin_version_prefix') + st.plugin_version;
    const updBannerEl = document.getElementById('updateBanner');
    const updBannerTxt = document.getElementById('updateBannerText');
    if (updBannerEl && updBannerTxt) {
      const latest = st.update_available || '';
      if (latest && st.config && st.config.check_updates !== false && _updateBannerDismissed !== latest) {
        updBannerTxt.textContent = '✨ ' + t('update_avail_msg').replace('{latest}', latest).replace('{cur}', st.plugin_version || '');
        updBannerEl.classList.add('show');
      } else {
        updBannerEl.classList.remove('show');
      }
    }
    renderMonitor(printers, selId);
    renderPrintersList(st);
    renderMaintenance(printers, selId, st.config ? st.config.maintenance_items : null);
    renderUnifiedFiles(st);
    if (st.error) showBanner('err', st.error);
    else if (st.notice) showBanner('ok', st.notice);
    else if (st.info) showBanner('info', st.info);
    else showBanner('', '');
  }
  function renderUnifiedFiles(st) {
    const filesEl = document.getElementById('cloudFilesList');
    if (!filesEl) return;
    const printers = (st && st.printers) || [];
    const selId = st && st.config ? st.config.printer_id : null;
    const activePrinter = printers.find(function(p) { return p.printer_id === selId; }) || printers[0] || null;
    const tfids = activePrinter && Array.isArray(activePrinter.type_function_ids) ? activePrinter.type_function_ids : [];
    const hasFileMgr = tfids.indexOf(2) !== -1;

    const btnLocal = document.getElementById('btnFileSrcLocal');
    const btnUdisk = document.getElementById('btnFileSrcUdisk');
    const btnCloud = document.getElementById('btnFileSrcCloud');
    if (btnLocal) btnLocal.style.display = hasFileMgr ? '' : 'none';
    if (btnUdisk) btnUdisk.style.display = hasFileMgr ? '' : 'none';
    if (!hasFileMgr && _fileSource !== 'cloud') _fileSource = 'cloud';
    if (btnCloud) btnCloud.classList.toggle('active', _fileSource === 'cloud');
    if (btnLocal) btnLocal.classList.toggle('active', _fileSource === 'local');
    if (btnUdisk) btnUdisk.classList.toggle('active', _fileSource === 'udisk');

    const storageWrap = document.getElementById('cloudStorageWrap');
    const pathBar = document.getElementById('printerPathBar');
    const pathText = document.getElementById('printerPathText');
    const btnDirUp = document.getElementById('btnDirUp');
    if (storageWrap) storageWrap.style.display = _fileSource === 'cloud' ? 'block' : 'none';

    const q = ((document.getElementById('fileSearch') && document.getElementById('fileSearch').value) || '').trim().toLowerCase();

    if (_fileSource === 'cloud') {
      if (pathBar) pathBar.style.display = 'none';
      const files = ((st && st.cloud_files) || []).filter(function(f) {
        return !q || String(f.name || '').toLowerCase().indexOf(q) !== -1;
      });
      if (!files.length) {
        filesEl.textContent = (st && st.config && st.config.has_token)
          ? t('no_files')
          : t('login_to_see_files');
        return;
      }
      filesEl.innerHTML = '';
      const wrap = document.createElement('div');
      wrap.className = 'files-list';
      files.forEach(function(f) {
        const div = document.createElement('div');
        div.className = 'file-row';
        const meta = [f.size_mb + ' MB', f.created_at].filter(Boolean).join(' · ');
        const left = document.createElement('div');
        left.style.flex = '1';
        left.style.minWidth = '0';
        left.innerHTML = '<div style="font-weight:600;word-break:break-word;">' + escapeHtml(f.name) + '</div><div class="sub tabular" style="margin-top:2px;">' + escapeHtml(meta) + '</div>';
        const actions = document.createElement('div');
        actions.className = 'row';
        actions.style.flexShrink = '0';
        const btnPrint = document.createElement('button');
        btnPrint.className = 'sm';
        btnPrint.textContent = t('btn_print');
        btnPrint.onclick = function() { printCloudFile(f.file_id, f.gcode_id, f.name, f.url); };
        const btnDel = document.createElement('button');
        btnDel.className = 'secondary sm';
        btnDel.textContent = t('btn_delete');
        btnDel.onclick = function() { deleteCloudFile(f.file_id, f.name); };
        actions.appendChild(btnPrint);
        actions.appendChild(btnDel);
        if (f.thumbnail && f.thumbnail.startsWith('https://') && f.thumbnail.indexOf('X-Amz-Signature=') !== -1) {
          const thumb = document.createElement('img');
          thumb.src = f.thumbnail;
          thumb.alt = '';
          thumb.referrerPolicy = 'no-referrer';
          thumb.style.cssText = 'width:44px;height:44px;border-radius:8px;object-fit:cover;background:var(--bg);border:1px solid var(--border);flex:none;';
          thumb.onerror = function() { this.style.display = 'none'; };
          div.appendChild(thumb);
        }
        div.appendChild(left);
        div.appendChild(actions);
        wrap.appendChild(div);
      });
      filesEl.appendChild(wrap);
      return;
    }

    // Local / USB printer files
    const ps = _printerFilesState[_fileSource];
    if (pathBar) pathBar.style.display = 'flex';
    if (pathText) pathText.textContent = ps.path || '/';
    if (btnDirUp) btnDirUp.disabled = !ps.path || ps.path === '/';

    if (ps.loading && ps.records === null) {
      filesEl.textContent = t('printer_files_loading');
      return;
    }
    if (ps.error) {
      filesEl.textContent = ps.error;
      return;
    }
    if (ps.records === null && activePrinter && !activePrinter.online) {
      filesEl.textContent = t('printer_files_offline');
      return;
    }
    const recs = (ps.records || []).filter(function(r) {
      return !q || String(r.filename || '').toLowerCase().indexOf(q) !== -1;
    });
    if (!recs.length) {
      filesEl.textContent = t('printer_files_empty');
      return;
    }
    filesEl.innerHTML = '';
    const wrap = document.createElement('div');
    wrap.className = 'files-list';
    recs.forEach(function(r) {
      const div = document.createElement('div');
      div.className = 'file-row' + (r.is_dir ? ' is-dir' : '');
      const left = document.createElement('div');
      left.style.flex = '1';
      left.style.minWidth = '0';
      if (r.is_dir) {
        const meta = [t('dir_label'), _formatTs(r.timestamp)].filter(Boolean).join(' · ');
        left.innerHTML = '<div style="font-weight:600;word-break:break-word;">📁 ' + escapeHtml(r.filename) + '</div><div class="sub tabular" style="margin-top:2px;">' + escapeHtml(meta) + '</div>';
        div.onclick = function() { openPrinterDir(r.filename); };
        const actions = document.createElement('div');
        actions.className = 'row';
        actions.style.flexShrink = '0';
        const btnOpen = document.createElement('button');
        btnOpen.className = 'secondary sm';
        btnOpen.textContent = t('btn_open_dir');
        btnOpen.onclick = function(ev) { ev.stopPropagation(); openPrinterDir(r.filename); };
        actions.appendChild(btnOpen);
        div.appendChild(left);
        div.appendChild(actions);
      } else {
        const meta = [_formatBytes(r.size), _formatTs(r.timestamp)].filter(Boolean).join(' · ');
        const isGcode = /\\.gcode$/i.test(r.filename || '');
        left.innerHTML = '<div style="font-weight:600;word-break:break-word;">' + (isGcode ? '📄 ' : '📎 ') + escapeHtml(r.filename) + '</div><div class="sub tabular" style="margin-top:2px;">' + escapeHtml(meta) + '</div>';
        const actions = document.createElement('div');
        actions.className = 'row';
        actions.style.flexShrink = '0';
        if (isGcode) {
          const btnPrint = document.createElement('button');
          btnPrint.className = 'sm';
          btnPrint.textContent = t('btn_print');
          btnPrint.onclick = function() { printPrinterFile(r.filename); };
          actions.appendChild(btnPrint);
        }
        const btnDel = document.createElement('button');
        btnDel.className = 'secondary sm';
        btnDel.textContent = t('btn_delete');
        btnDel.onclick = function() { deletePrinterFile(r.filename); };
        actions.appendChild(btnDel);
        div.appendChild(left);
        div.appendChild(actions);
      }
      wrap.appendChild(div);
    });
    filesEl.appendChild(wrap);
  }
  function escapeHtml(s) {
    return String(s).replace(/[&<>"']/g, function(c) {
      return {'&':'&amp;','<':'&lt;','>':'&gt;','"':'&quot;',"'":'&#39;'}[c];
    });
  }
  let _orcaBridgeBound = false;
  let _stateReceived = false;
  function _bindOrcaBridge() {
    if (_orcaBridgeBound) return true;
    if (window.orca && typeof window.orca.onMessage === 'function') {
      _orcaBridgeBound = true;
      window.orca.onMessage(function(msg) {
        if (msg && msg.type === 'state') { _stateReceived = true; renderState(msg); }
        else if (msg && msg.type === 'camera_session') {
        if (msg.session && msg.session.protocol === 'agora') connectAgoraCamera(msg.session);
        else connectKvsWebRtc(msg.session);
      }
      else if (msg && msg.type === 'camera_error') setCamUi(true, msg.error || t('cam_failed'));
      else if (msg && msg.type === 'upload_progress') {
        _uploadState = msg.active ? { active: true, pct: msg.pct || 0, text: msg.text || '' } : null;
        if (_lastState) renderMonitor(_lastState.printers || [], _lastState.config && _lastState.config.printer_id);
      }
      else if (msg && msg.type === 'timelapse_saved') {
        document.getElementById('tlStatus').textContent = msg.text || t('tl_saved_default');
        showBanner('ok', msg.text || t('tl_saved_default'));
      }
      else if (msg && msg.type === 'snapshot_saved') {
        showBanner('ok', msg.text || t('snap_saved_default'));
      }
      else if (msg && msg.type === 'browser_notify') {
        showBrowserNotification(msg.title || 'OrcaCubic', msg.body || '');
      }
      else if (msg && msg.type === 'tg_request_snapshot') {
        (function(reqId, autoOpen, keepOpen) {
          function grabFrame() {
            const vid = document.getElementById('camVideo');
            if (!vid || vid.readyState < 2 || !vid.videoWidth || !vid.videoHeight) return '';
            const c = document.createElement('canvas');
            c.width = vid.videoWidth;
            c.height = vid.videoHeight;
            const ctx = c.getContext('2d');
            _drawLeveledFrame(ctx, vid, c.width, c.height);
            const dataUrl = c.toDataURL('image/jpeg', 0.85);
            const comma = dataUrl.indexOf(',');
            return comma !== -1 ? dataUrl.slice(comma + 1) : '';
          }
          const immediate = grabFrame();
          if (immediate) {
            send({action: 'tg_snapshot_reply', req_id: reqId, ok: true, data_b64: immediate});
            return;
          }
          if (!autoOpen) {
            send({action: 'tg_snapshot_reply', req_id: reqId, ok: false, reason: 'camera_closed'});
            return;
          }
          window._tgAutoOpenedCam = true;
          stopCamera(true);
          startCamera(false);
          const startedAt = Date.now();
          let settling = false;
          const timer = setInterval(function() {
            if (settling) return;
            const vid = document.getElementById('camVideo');
            if (vid && vid.readyState >= 2 && vid.videoWidth > 0 && vid.videoHeight > 0) {
              settling = true;
              clearInterval(timer);
              setTimeout(function() {
                const b64 = grabFrame();
                if (b64) {
                  send({action: 'tg_snapshot_reply', req_id: reqId, ok: true, data_b64: b64});
                } else {
                  send({action: 'tg_snapshot_reply', req_id: reqId, ok: false, reason: 'timeout'});
                }
                if (!keepOpen) {
                  window._tgAutoOpenedCam = false;
                  setTimeout(function() { try { stopCamera(false); } catch (e) {} }, 250);
                }
              }, 1200);
            } else if (Date.now() - startedAt > 20000) {
              clearInterval(timer);
              window._tgAutoOpenedCam = false;
              send({action: 'tg_snapshot_reply', req_id: reqId, ok: false, reason: 'timeout'});
              try { stopCamera(false); } catch (e) {}
            }
          }, 250);
        })(String(msg.req_id || ''), !!msg.auto_open, !!msg.keep_open);
      }
      else if (msg && msg.type === 'tg_release_camera') {
        if (window._tgAutoOpenedCam) {
          window._tgAutoOpenedCam = false;
          try { stopCamera(false); } catch (e) {}
        }
      }
      else if (msg && msg.type === 'tg_request_clip') {
        (function(reqId, autoOpen, durSec) {
          const secs = Math.max(3, Math.min(15, Number(durSec || 8)));
          function recordFromVideo(vid, shouldCloseAfter) {
            if (typeof MediaRecorder === 'undefined') {
              send({action: 'tg_clip_reply', req_id: reqId, ok: false, reason: 'unsupported'});
              if (shouldCloseAfter) try { stopCamera(false); } catch (e) {}
              return;
            }
            const c = document.createElement('canvas');
            c.width = Math.min(960, vid.videoWidth || 640);
            c.height = Math.round(c.width * ((vid.videoHeight || 480) / (vid.videoWidth || 640)));
            const ctx = c.getContext('2d');
            _drawLeveledFrame(ctx, vid, c.width, c.height);
            const stream = c.captureStream(12);
            const mimeCandidates = ['video/mp4;codecs=avc1', 'video/mp4', 'video/webm;codecs=vp8', 'video/webm'];
            let mime = '';
            for (let i = 0; i < mimeCandidates.length; i++) {
              if (MediaRecorder.isTypeSupported(mimeCandidates[i])) { mime = mimeCandidates[i]; break; }
            }
            const ext = mime.indexOf('mp4') !== -1 ? 'mp4' : 'webm';
            const chunks = [];
            let rec;
            try {
              rec = mime ? new MediaRecorder(stream, { mimeType: mime, videoBitsPerSecond: 1200000 }) : new MediaRecorder(stream);
            } catch (e) {
              send({action: 'tg_clip_reply', req_id: reqId, ok: false, reason: 'recorder_err'});
              if (shouldCloseAfter) try { stopCamera(false); } catch (e2) {}
              return;
            }
            const drawTimer = setInterval(function() {
              if (vid && vid.readyState >= 2 && vid.videoWidth > 0) {
                _drawLeveledFrame(ctx, vid, c.width, c.height);
              }
            }, 83);
            rec.ondataavailable = function(ev) { if (ev.data && ev.data.size > 0) chunks.push(ev.data); };
            rec.onstop = function() {
              clearInterval(drawTimer);
              if (shouldCloseAfter) setTimeout(function() { try { stopCamera(false); } catch (e) {} }, 200);
              const blob = new Blob(chunks, { type: mime || ('video/' + ext) });
              const reader = new FileReader();
              reader.onloadend = function() {
                const res = String(reader.result || '');
                const comma = res.indexOf(',');
                const b64 = comma !== -1 ? res.slice(comma + 1) : '';
                send({action: 'tg_clip_reply', req_id: reqId, ok: !!b64, ext: ext, data_b64: b64});
              };
              reader.readAsDataURL(blob);
            };
            rec.start();
            setTimeout(function() { try { if (rec.state !== 'inactive') rec.stop(); } catch (e) {} }, secs * 1000);
          }
          const vid0 = document.getElementById('camVideo');
          if (vid0 && vid0.readyState >= 2 && vid0.videoWidth > 0 && vid0.videoHeight > 0) {
            recordFromVideo(vid0, false);
            return;
          }
          if (!autoOpen) {
            send({action: 'tg_clip_reply', req_id: reqId, ok: false, reason: 'camera_closed'});
            return;
          }
          stopCamera(true);
          startCamera(false);
          const startedAt = Date.now();
          let startedRec = false;
          const waitT = setInterval(function() {
            if (startedRec) return;
            const v = document.getElementById('camVideo');
            if (v && v.readyState >= 2 && v.videoWidth > 0 && v.videoHeight > 0) {
              startedRec = true;
              clearInterval(waitT);
              setTimeout(function() { recordFromVideo(v, true); }, 1000);
            } else if (Date.now() - startedAt > 20000) {
              clearInterval(waitT);
              send({action: 'tg_clip_reply', req_id: reqId, ok: false, reason: 'timeout'});
              try { stopCamera(false); } catch (e) {}
            }
          }, 250);
        })(String(msg.req_id || ''), !!msg.auto_open, Number(msg.duration_sec || 8));
      }
      else if (msg && msg.type === 'print_history') {
        _historyLoaded = true;
        _historyItems = Array.isArray(msg.items) ? msg.items : [];
        const btnH = document.getElementById('btnRefreshHistory');
        if (btnH) { btnH.disabled = false; btnH.textContent = t('btn_refresh'); }
        renderHistory();
      }
      else if (msg && msg.type === 'printer_files') {
        const src = msg.source === 'udisk' ? 'udisk' : 'local';
        if (_printerFilesTimers[src]) { clearTimeout(_printerFilesTimers[src]); delete _printerFilesTimers[src]; }
        const ps = _printerFilesState[src];
        if (ps) {
          ps.path = msg.path || '/';
          ps.records = Array.isArray(msg.records) ? msg.records : [];
          ps.loading = false;
          ps.error = '';
        }
        const btn = document.getElementById('btnRefreshFiles');
        if (btn) { btn.disabled = false; btn.textContent = t('btn_refresh_files'); }
        renderUnifiedFiles(_lastState);
      }
      else if (msg && msg.type === 'printer_files_error') {
        const src = msg.source === 'udisk' ? 'udisk' : 'local';
        if (_printerFilesTimers[src]) { clearTimeout(_printerFilesTimers[src]); delete _printerFilesTimers[src]; }
        const ps = _printerFilesState[src];
        if (ps) {
          ps.loading = false;
          ps.error = msg.error || 'Error';
        }
        const btn = document.getElementById('btnRefreshFiles');
        if (btn) { btn.disabled = false; btn.textContent = t('btn_refresh_files'); }
        renderUnifiedFiles(_lastState);
      }
      });
      return true;
    }
    return false;
  }
  _bindOrcaBridge();
  let _historyItems = [];
  let _historyLoaded = false;
  function refreshHistory() {
    const btn = document.getElementById('btnRefreshHistory');
    if (btn) { btn.disabled = true; btn.textContent = t('btn_loading'); }
    const listEl = document.getElementById('historyList');
    if (listEl && !_historyItems.length) listEl.textContent = t('history_loading');
    send({action: 'refresh_history'});
  }
  function reprintHistoryItem(idx) {
    const item = _historyItems[idx];
    if (!item) return;
    const name = item.gcode_name || ('#' + item.project_id);
    if (!confirm(t('confirm_print').replace('{name}', name))) return;
    if (Number(item.file_id || 0) > 0) {
      send({action: 'print_cloud_file', file_id: item.file_id, gcode_id: item.gcode_id || 0, name: name, url: ''});
    } else if (item.gcode_name) {
      send({action: 'print_printer_file', source: 'local', path: '/', filename: item.gcode_name});
    }
  }
  function _parseFilamentMeters(raw) {
    if (!raw) return 0;
    const s = String(raw).toLowerCase().trim();
    const m = s.match(/([0-9]+(?:\\.[0-9]+)?)/);
    if (!m) return 0;
    const val = parseFloat(m[1]);
    if (s.indexOf('mm') !== -1) return val / 1000;
    if (s.indexOf('cm') !== -1) return val / 100;
    return val;
  }
  function renderHistory() {
    const listEl = document.getElementById('historyList');
    if (!listEl) return;
    const flt = (document.getElementById('historyPrinterFilter') || {}).value || 'all';
    const period = (document.getElementById('historyPeriodFilter') || {}).value || 'all';
    const q = ((document.getElementById('historySearch') || {}).value || '').trim().toLowerCase();
    const selId = _lastState && _lastState.config ? _lastState.config.printer_id : null;
    const nowMs = Date.now();
    const maxAgeMs = period === '7' ? (7 * 86400000) : (period === '30' ? (30 * 86400000) : 0);
    const rows = _historyItems.map(function(it, idx) { return { item: it, idx: idx }; }).filter(function(entry) {
      const it = entry.item;
      if (flt === 'selected' && selId && it.printer_id !== selId) return false;
      if (q && String(it.gcode_name || '').toLowerCase().indexOf(q) === -1) return false;
      if (maxAgeMs > 0 && it.created_at) {
        const ts = Date.parse(String(it.created_at).replace(' ', 'T'));
        if (!isNaN(ts) && (nowMs - ts) > maxAgeMs) return false;
      }
      return true;
    });
    const elTot = document.getElementById('histStatTotal');
    const elSuc = document.getElementById('histStatSuccess');
    const elTime = document.getElementById('histStatTime');
    const elFil = document.getElementById('histStatFilament');
    let finCount = 0, doneCount = 0, totalMin = 0, totalMeters = 0;
    rows.forEach(function(e) {
      const it = e.item;
      if (it.status === 'finished') { finCount += 1; doneCount += 1; }
      else if (it.status === 'cancelled' || it.status === 'failed') { doneCount += 1; }
      totalMin += Number(it.print_time_min || 0);
      totalMeters += _parseFilamentMeters(it.material_used);
    });
    if (elTot) elTot.textContent = String(rows.length);
    if (elSuc) elSuc.textContent = doneCount > 0 ? (Math.round((finCount / doneCount) * 100) + '%') : '—';
    if (elTime) elTime.textContent = (totalMin / 60).toFixed(1) + t('hour_short');
    if (elFil) elFil.textContent = totalMeters.toFixed(1) + ' m';
    if (!rows.length) {
      listEl.textContent = t('history_empty');
      return;
    }
    const stMap = {
      finished: { cls: 'idle', label: t('status_finished') },
      printing: { cls: 'printing', label: t('status_printing') },
      paused: { cls: 'paused', label: t('status_paused') },
      cancelled: { cls: 'offline', label: t('status_cancelled') },
      failed: { cls: 'offline', label: t('status_failed') }
    };
    const cloudThumbByGid = {};
    ((_lastState && _lastState.cloud_files) || []).forEach(function(cf) {
      if (cf.gcode_id && cf.thumbnail && cf.thumbnail.indexOf('X-Amz-Signature=') !== -1) {
        cloudThumbByGid[String(cf.gcode_id)] = cf.thumbnail;
      }
    });
    listEl.innerHTML = '';
    const wrap = document.createElement('div');
    wrap.className = 'files-list';
    rows.forEach(function(entry) {
      const it = entry.item;
      const signedThumb = (it.img_url && it.img_url.indexOf('X-Amz-Signature=') !== -1)
        ? it.img_url
        : ((it.gcode_id && cloudThumbByGid[String(it.gcode_id)]) || '');
      const stInfo = stMap[it.status] || { cls: 'idle', label: it.status || '—' };
      const div = document.createElement('div');
      div.className = 'file-row';
      let durStr = '';
      if (it.print_time_min > 0) {
        if (it.print_time_min >= 60) {
          const hrs = Math.floor(it.print_time_min / 60);
          const mins = it.print_time_min % 60;
          durStr = _lang === 'ru' ? (hrs + 'ч ' + mins + 'м') : (hrs + 'h ' + mins + 'm');
        } else {
          durStr = it.print_time_min + ' ' + t('min_short');
        }
      }
      const metaParts = [
        it.printer_name,
        it.created_at,
        durStr,
        it.material_used
      ].filter(Boolean);
      const left = document.createElement('div');
      left.style.flex = '1';
      left.style.minWidth = '0';
      left.innerHTML =
        '<div class="row" style="gap:8px; margin-bottom:3px;">' +
          '<span class="badge ' + stInfo.cls + '">' + escapeHtml(stInfo.label) + '</span>' +
          '<strong style="word-break:break-word;">' + escapeHtml(it.gcode_name || ('#' + it.project_id)) + '</strong>' +
        '</div>' +
        '<div class="sub tabular">' + escapeHtml(metaParts.join(' · ')) + '</div>';
      const actions = document.createElement('div');
      actions.className = 'row';
      actions.style.flexShrink = '0';
      if (Number(it.file_id || 0) > 0 || it.gcode_name) {
        const btn = document.createElement('button');
        btn.className = 'secondary sm';
        btn.textContent = t('btn_reprint');
        btn.onclick = function() { reprintHistoryItem(entry.idx); };
        actions.appendChild(btn);
      }
      if (signedThumb) {
        const thumb = document.createElement('img');
        thumb.src = signedThumb;
        thumb.alt = '';
        thumb.referrerPolicy = 'no-referrer';
        thumb.style.cssText = 'width:44px;height:44px;border-radius:8px;object-fit:cover;background:var(--bg);border:1px solid var(--border);flex:none;';
        thumb.onerror = function() { this.style.display = 'none'; };
        div.appendChild(thumb);
      }
      div.appendChild(left);
      div.appendChild(actions);
      wrap.appendChild(div);
    });
    listEl.appendChild(wrap);
  }
  // --- Klipper printer.cfg Analyzer (Bed Mesh 2D/3D + Calibrations) ---
  let _cfgParsed = null;
  let _cfgMeshView = '2d';
  let _meshYaw = -0.68;
  let _meshPitch = 0.52;
  let _meshZoom = 1.0;
  let _meshModalOpen = false;
  let _meshResizeObs = null;
  let _cfgSources = [];
  const _CFG_STORE_KEY = 'orcacubic_printer_cfg_v1';

  function toggleCfgPaste() {
    const box = document.getElementById('cfgPasteBox');
    if (box) box.style.display = box.style.display === 'none' ? 'block' : 'none';
  }
  function resetMeshCamera() {
    _meshYaw = -0.68;
    _meshPitch = 0.52;
    _meshZoom = 1.0;
    renderCfgMesh();
  }
  function setMeshView(mode) {
    _cfgMeshView = mode === '3d' ? '3d' : '2d';
    ['btnMesh2d', 'btnModal2d'].forEach(function(id) {
      const el = document.getElementById(id);
      if (el) el.style.borderColor = _cfgMeshView === '2d' ? 'var(--accent)' : '';
    });
    ['btnMesh3d', 'btnModal3d'].forEach(function(id) {
      const el = document.getElementById(id);
      if (el) el.style.borderColor = _cfgMeshView === '3d' ? 'var(--accent)' : '';
    });
    const rst = document.getElementById('btnMeshReset');
    if (rst) rst.style.display = _cfgMeshView === '3d' ? '' : 'none';
    const mrst = document.getElementById('btnModalReset');
    if (mrst) mrst.style.display = _cfgMeshView === '3d' ? '' : 'none';
    ['cfgMeshCanvas', 'cfgMeshModalCanvas'].forEach(function(id) {
      const c = document.getElementById(id);
      if (c) c.style.cursor = _cfgMeshView === '3d' ? 'grab' : 'default';
    });
    renderCfgMesh();
  }
  function openMeshModal() {
    const m = document.getElementById('cfgMeshModal');
    if (!m || !_cfgParsed || !_cfgParsed.meshes.length) return;
    _meshModalOpen = true;
    m.style.display = 'flex';
    const wrap = document.getElementById('cfgModalCanvasWrap');
    if (wrap && typeof ResizeObserver !== 'undefined' && !_meshResizeObs) {
      _meshResizeObs = new ResizeObserver(function() {
        if (_meshModalOpen) renderCfgMesh();
      });
      _meshResizeObs.observe(wrap);
    }
    setMeshView(_cfgMeshView);
  }
  function closeMeshModal() {
    _meshModalOpen = false;
    const m = document.getElementById('cfgMeshModal');
    if (m) m.style.display = 'none';
  }
  function _bindMeshInteraction(canvas) {
    if (!canvas || canvas._meshBound) return;
    canvas._meshBound = true;
    let dragging = false;
    let lastX = 0, lastY = 0;
    canvas.addEventListener('pointerdown', function(ev) {
      if (_cfgMeshView !== '3d') return;
      dragging = true;
      lastX = ev.clientX;
      lastY = ev.clientY;
      canvas.style.cursor = 'grabbing';
      try { canvas.setPointerCapture(ev.pointerId); } catch (e) {}
    });
    canvas.addEventListener('pointermove', function(ev) {
      if (!dragging || _cfgMeshView !== '3d') return;
      const dx = ev.clientX - lastX;
      const dy = ev.clientY - lastY;
      lastX = ev.clientX;
      lastY = ev.clientY;
      _meshYaw += dx * 0.01;
      _meshPitch = Math.max(-1.35, Math.min(1.45, _meshPitch + dy * 0.01));
      renderCfgMesh();
    });
    function endDrag(ev) {
      if (!dragging) return;
      dragging = false;
      canvas.style.cursor = _cfgMeshView === '3d' ? 'grab' : 'default';
      try { canvas.releasePointerCapture(ev.pointerId); } catch (e) {}
    }
    canvas.addEventListener('pointerup', endDrag);
    canvas.addEventListener('pointercancel', endDrag);
    canvas.addEventListener('wheel', function(ev) {
      if (_cfgMeshView !== '3d') return;
      ev.preventDefault();
      const factor = ev.deltaY < 0 ? 1.1 : 0.91;
      _meshZoom = Math.max(0.5, Math.min(2.8, _meshZoom * factor));
      renderCfgMesh();
    }, { passive: false });
    canvas.addEventListener('dblclick', function() {
      if (_cfgMeshView === '3d') resetMeshCamera();
    });
  }
  function handleCfgFile(input, mergeMode) {
    const fileList = input && input.files ? Array.prototype.slice.call(input.files) : [];
    if (!fileList.length) return;
    if (fileList.length > 1) {
      fileList.sort(function(a, b) {
        const am = /mutable/i.test(String(a.name || '')) ? 1 : 0;
        const bm = /mutable/i.test(String(b.name || '')) ? 1 : 0;
        return am - bm;
      });
    }
    const loaded = new Array(fileList.length);
    let remaining = fileList.length;
    fileList.forEach(function(file, idx) {
      const reader = new FileReader();
      reader.onload = function() {
        loaded[idx] = { name: file.name || 'printer.cfg', text: String(reader.result || '') };
        remaining -= 1;
        if (remaining === 0) {
          const nextSources = mergeMode ? _cfgSources.concat(loaded) : loaded;
          loadPrinterCfgSources(nextSources, false);
        }
      };
      reader.onerror = function() {
        remaining -= 1;
        if (remaining === 0) {
          const ok = loaded.filter(Boolean);
          if (ok.length) {
            loadPrinterCfgSources(mergeMode ? _cfgSources.concat(ok) : ok, false);
          }
        }
      };
      reader.readAsText(file);
    });
    input.value = '';
  }
  function analyzePastedCfg() {
    const ta = document.getElementById('cfgPasteInput');
    const text = ta ? ta.value : '';
    if (!text.trim()) return;
    loadPrinterCfgText(text, 'pasted printer.cfg');
    const box = document.getElementById('cfgPasteBox');
    if (box) box.style.display = 'none';
  }
  function clearPrinterCfg() {
    _cfgParsed = null;
    _cfgSources = [];
    try { localStorage.removeItem(_CFG_STORE_KEY); } catch (e) {}
    const res = document.getElementById('cfgResult');
    if (res) res.style.display = 'none';
    const fn = document.getElementById('cfgFileName');
    if (fn) fn.textContent = '';
    const clr = document.getElementById('btnCfgClear');
    if (clr) clr.style.display = 'none';
    const mrg = document.getElementById('lblCfgMerge');
    if (mrg) mrg.style.display = 'none';
  }
  function _extractMeshRowsFromVal(pointsVal, xCountRaw, yCountRaw) {
    let rows = [];
    if (Array.isArray(pointsVal)) {
      if (pointsVal.length && Array.isArray(pointsVal[0])) {
        pointsVal.forEach(function(r) {
          const vals = r.map(function(v) { return parseFloat(v); }).filter(function(n) { return !isNaN(n); });
          if (vals.length) rows.push(vals);
        });
      } else {
        const flat = pointsVal.map(function(v) { return parseFloat(v); }).filter(function(n) { return !isNaN(n); });
        if (flat.length) rows.push(flat);
      }
    } else if (typeof pointsVal === 'string') {
      pointsVal.replace(/\\r\\n/g, '\\n').split('\\n').forEach(function(line) {
        const vals = line.split(',').map(function(v) { return parseFloat(v.trim()); }).filter(function(n) { return !isNaN(n); });
        if (vals.length) rows.push(vals);
      });
    }
    if (rows.length === 1) {
      const flat = rows[0];
      const xc = parseInt(xCountRaw, 10) || Math.round(Math.sqrt(flat.length));
      const yc = parseInt(yCountRaw, 10) || (xc > 0 ? Math.floor(flat.length / xc) : 0);
      if (xc >= 2 && yc >= 2 && flat.length >= xc * yc) {
        rows = [];
        for (let r = 0; r < yc; r++) {
          rows.push(flat.slice(r * xc, (r + 1) * xc));
        }
      }
    }
    if (rows.length >= 2 && rows[0].length >= 2) return rows;
    return null;
  }
  function _parseJsonKlipperConfig(text) {
    let obj;
    try {
      obj = JSON.parse(text);
    } catch (e) {
      return null;
    }
    if (!obj || typeof obj !== 'object' || Array.isArray(obj)) return null;
    const sections = {};
    const meshes = [];
    function _addMeshObj(mName, mObj) {
      if (!mObj || typeof mObj !== 'object' || Array.isArray(mObj)) return false;
      if (mObj.points === undefined) return false;
      const mp = (mObj.mesh_params && typeof mObj.mesh_params === 'object') ? mObj.mesh_params : mObj;
      const rows = _extractMeshRowsFromVal(mObj.points, mp.x_count, mp.y_count);
      if (!rows) return false;
      meshes.push({
        name: String(mName || 'default').trim() || 'default',
        rows: rows,
        min_x: parseFloat(mp.min_x),
        max_x: parseFloat(mp.max_x),
        min_y: parseFloat(mp.min_y),
        max_y: parseFloat(mp.max_y),
        algo: mp.algo || ''
      });
      return true;
    }
    Object.keys(obj).forEach(function(secName) {
      const val = obj[secName];
      if (!val || typeof val !== 'object' || Array.isArray(val)) return;
      const cleanSec = secName.trim();
      const sl = cleanSec.toLowerCase();
      if (!sections[cleanSec]) sections[cleanSec] = {};
      Object.keys(val).forEach(function(k) {
        const kv = val[k];
        if (kv !== null && kv !== undefined && (typeof kv === 'string' || typeof kv === 'number' || typeof kv === 'boolean')) {
          sections[cleanSec][k.trim().toLowerCase()] = String(kv);
        }
      });
      const isMeshSec = sl === 'bed_mesh' || sl.startsWith('bed_mesh ') || sl.startsWith('bed_mesh_') || sl.startsWith('besh_profile_');
      if (isMeshSec) {
        let baseName = 'default';
        if (sl.startsWith('bed_mesh ')) baseName = cleanSec.slice(9).trim() || 'default';
        else if (sl.startsWith('besh_profile_')) baseName = cleanSec.slice(13).trim() || 'default';
        else if (sl.startsWith('bed_mesh_')) baseName = cleanSec.slice(9).trim() || 'default';
        if (!_addMeshObj(baseName, val)) {
          if (val.profiles && typeof val.profiles === 'object' && !Array.isArray(val.profiles)) {
            Object.keys(val.profiles).forEach(function(pn) {
              _addMeshObj(pn, val.profiles[pn]);
            });
          } else {
            Object.keys(val).forEach(function(pn) {
              _addMeshObj(pn, val[pn]);
            });
          }
        }
      }
    });
    return { sections: sections, meshes: meshes };
  }
  function parseKlipperConfig(text) {
    const trimmedAll = String(text || '').trim();
    if (trimmedAll.startsWith('{')) {
      const jsonParsed = _parseJsonKlipperConfig(trimmedAll);
      if (jsonParsed) return jsonParsed;
    }
    const sections = {};
    let curSec = null;
    let curKey = null;
    const lines = String(text || '').replace(/\\r\\n/g, '\\n').split('\\n');
    for (let i = 0; i < lines.length; i++) {
      let raw = lines[i];
      let isSaved = false;
      if (raw.startsWith('#*#')) {
        isSaved = true;
        raw = raw.slice(3);
        if (raw[0] === ' ') raw = raw.slice(1);
      }
      if (!isSaved) {
        const hashIdx = raw.indexOf('#');
        const semiIdx = raw.indexOf(';');
        let cut = -1;
        if (hashIdx !== -1) cut = hashIdx;
        if (semiIdx !== -1 && (cut === -1 || semiIdx < cut)) cut = semiIdx;
        if (cut !== -1) raw = raw.slice(0, cut);
      }
      if (!raw.trim()) continue;
      const trimmed = raw.trim();
      const secMatch = trimmed.match(/^\\[([^\\]]+)\\]$/);
      if (secMatch) {
        curSec = secMatch[1].trim();
        if (!sections[curSec]) sections[curSec] = {};
        curKey = null;
        continue;
      }
      if (!curSec) continue;
      if ((raw[0] === ' ' || raw[0] === '\\t') && curKey) {
        sections[curSec][curKey] = (sections[curSec][curKey] ? sections[curSec][curKey] + '\\n' : '') + trimmed;
        continue;
      }
      const sepMatch = trimmed.match(/^([A-Za-z0-9_.-]+)\\s*[:=]\\s*(.*)$/);
      if (sepMatch) {
        curKey = sepMatch[1].trim().toLowerCase();
        sections[curSec][curKey] = sepMatch[2].trim();
      }
    }
    const meshes = [];
    Object.keys(sections).forEach(function(secName) {
      const sl = secName.toLowerCase();
      const isMeshSec = sl === 'bed_mesh' || sl.startsWith('bed_mesh ') || sl.startsWith('bed_mesh_') || sl.startsWith('besh_profile_');
      if (isMeshSec) {
        const s = sections[secName];
        if (!s.points) return;
        const rows = _extractMeshRowsFromVal(s.points, s.x_count, s.y_count);
        if (rows) {
          let mName = 'default';
          if (sl.startsWith('bed_mesh ')) mName = secName.slice(9).trim() || 'default';
          else if (sl.startsWith('besh_profile_')) mName = secName.slice(13).trim() || 'default';
          else if (sl.startsWith('bed_mesh_')) mName = secName.slice(9).trim() || 'default';
          meshes.push({
            name: mName,
            rows: rows,
            min_x: parseFloat(s.min_x),
            max_x: parseFloat(s.max_x),
            min_y: parseFloat(s.min_y),
            max_y: parseFloat(s.max_y),
            algo: s.algo || ''
          });
        }
      }
    });
    return { sections: sections, meshes: meshes };
  }
  function mergeParsedConfigs(base, overlay) {
    const sections = {};
    Object.keys(base.sections || {}).forEach(function(k) {
      sections[k] = Object.assign({}, base.sections[k]);
    });
    Object.keys(overlay.sections || {}).forEach(function(k) {
      sections[k] = Object.assign({}, sections[k] || {}, overlay.sections[k]);
    });
    const meshes = (base.meshes || []).slice();
    (overlay.meshes || []).forEach(function(m) {
      const idx = meshes.findIndex(function(x) { return x.name === m.name; });
      if (idx !== -1) meshes[idx] = m;
      else meshes.push(m);
    });
    return { sections: sections, meshes: meshes };
  }
  function _meshColor(norm) {
    // norm in [0..1]: 0=blue (low), 0.5=green (flat), 1=red (high)
    const c = Math.max(0, Math.min(1, norm));
    let r = 0, g = 0, b = 0;
    if (c < 0.25) {
      const k = c / 0.25;
      r = 35; g = Math.round(90 + 135 * k); b = Math.round(235 - 20 * k);
    } else if (c < 0.5) {
      const k = (c - 0.25) / 0.25;
      r = Math.round(35 + 25 * k); g = Math.round(225 - 15 * k); b = Math.round(215 - 135 * k);
    } else if (c < 0.75) {
      const k = (c - 0.5) / 0.25;
      r = Math.round(60 + 185 * k); g = Math.round(210 - 15 * k); b = Math.round(80 - 45 * k);
    } else {
      const k = (c - 0.75) / 0.25;
      r = Math.round(245 - 10 * k); g = Math.round(195 - 135 * k); b = Math.round(35 + 20 * k);
    }
    return 'rgb(' + r + ',' + g + ',' + b + ')';
  }
  function _fmtSigned(v) {
    return (v >= 0 ? '+' : '') + v.toFixed(3);
  }
  function _drawMeshToCanvas(canvas, mesh, minV, maxV, range, cssW, cssH) {
    const dpr = Math.min(window.devicePixelRatio || 1, 2);
    const W = Math.max(240, Math.round(cssW));
    const H = Math.max(200, Math.round(cssH));
    if (canvas.width !== Math.round(W * dpr) || canvas.height !== Math.round(H * dpr)) {
      canvas.width = Math.round(W * dpr);
      canvas.height = Math.round(H * dpr);
    }
    const ctx = canvas.getContext('2d');
    ctx.setTransform(dpr, 0, 0, dpr, 0, 0);
    ctx.clearRect(0, 0, W, H);
    ctx.fillStyle = '#121417';
    ctx.fillRect(0, 0, W, H);

    const rows = mesh.rows;
    const ny = rows.length;
    const nx = rows[0].length;
    const span = range > 1e-6 ? range : 1;

    if (_cfgMeshView === '2d') {
      const padL = 42, padT = 28, padR = 96, padB = 32;
      const availW = Math.max(120, W - padL - padR);
      const availH = Math.max(120, H - padT - padB);
      const sx = (_cfgParsed && _cfgParsed.sections && _cfgParsed.sections.stepper_x) || {};
      const sy = (_cfgParsed && _cfgParsed.sections && _cfgParsed.sections.stepper_y) || {};
      const bedX = parseFloat(sx.position_max);
      const bedY = parseFloat(sy.position_max);
      let bedAspect = (bedX > 0 && bedY > 0) ? (bedX / bedY) : (nx / ny);
      bedAspect = Math.max(0.5, Math.min(2.0, bedAspect));
      let plotW, plotH;
      if (availW / availH > bedAspect) {
        plotH = availH;
        plotW = plotH * bedAspect;
      } else {
        plotW = availW;
        plotH = plotW / bedAspect;
      }
      const originX = Math.round(padL + (availW - plotW) / 2);
      const originY = Math.round(padT + (availH - plotH) / 2);
      const cellW = plotW / nx;
      const cellH = plotH / ny;
      const fontSize = Math.max(10, Math.min(16, Math.round(Math.min(cellW, cellH) * 0.24)));
      for (let y = 0; y < ny; y++) {
        const drawRow = ny - 1 - y; // y=0 is Front (bottom), y=ny-1 is Back (top)
        for (let x = 0; x < nx; x++) {
          const v = rows[y][x];
          const norm = (v - minV) / span;
          const rx = originX + x * cellW;
          const ry = originY + drawRow * cellH;
          ctx.fillStyle = _meshColor(norm);
          ctx.fillRect(rx, ry, cellW - 1, cellH - 1);
          ctx.fillStyle = '#0d0f12';
          ctx.font = 'bold ' + fontSize + 'px ui-monospace, monospace';
          ctx.textAlign = 'center';
          ctx.textBaseline = 'middle';
          ctx.fillText((v >= 0 ? '+' : '') + v.toFixed(3), rx + cellW / 2, ry + cellH / 2);
        }
      }
      ctx.fillStyle = '#9aa1ac';
      ctx.font = '12px -apple-system, sans-serif';
      ctx.textAlign = 'center';
      ctx.fillText(t('cfg_back'), originX + plotW / 2, originY - 12);
      ctx.fillText(t('cfg_front'), originX + plotW / 2, originY + plotH + 18);
      ctx.save();
      ctx.translate(originX - 20, originY + plotH / 2);
      ctx.rotate(-Math.PI / 2);
      ctx.fillText(t('cfg_left'), 0, 0);
      ctx.restore();
      ctx.save();
      ctx.translate(originX + plotW + 18, originY + plotH / 2);
      ctx.rotate(Math.PI / 2);
      ctx.fillText(t('cfg_right'), 0, 0);
      ctx.restore();
      // Colorbar placed neatly next to the proportional bed grid
      const cbX = Math.min(W - 52, Math.round(originX + plotW + 38)), cbW = 14;
      for (let i = 0; i < plotH; i++) {
        ctx.fillStyle = _meshColor(1 - i / plotH);
        ctx.fillRect(cbX, originY + i, cbW, 2);
      }
      ctx.fillStyle = '#d0d5dd';
      ctx.font = '11px ui-monospace, monospace';
      ctx.textAlign = 'left';
      ctx.fillText(_fmtSigned(maxV), cbX - 6, originY - 7);
      ctx.fillText(_fmtSigned(minV), cbX - 6, originY + plotH + 14);
    } else {
      // Interactive rotatable 3D surface with painter's algorithm depth sorting
      const cx = (W - 46) * 0.5;
      const cy = H * 0.54;
      const baseSize = Math.min(W - 110, H - 70) * 0.58 * _meshZoom;
      const cosY = Math.cos(_meshYaw), sinY = Math.sin(_meshYaw);
      const cosP = Math.cos(_meshPitch), sinP = Math.sin(_meshPitch);
      const midZ = (minV + maxV) / 2;
      const zAmp = baseSize * 0.38 / Math.max(0.05, range);

      function proj3d(nxCoord, nyCoord, zVal) {
        // nxCoord, nyCoord in [-0.5 .. +0.5], where ny=-0.5 is Front, ny=+0.5 is Back
        const x0 = nxCoord * baseSize;
        const y0 = nyCoord * baseSize;
        const z0 = (zVal - midZ) * zAmp;
        // Rotate around Z (yaw)
        const xr = x0 * cosY - y0 * sinY;
        const yr = x0 * sinY + y0 * cosY;
        // Rotate around X (pitch)
        const y2 = yr * cosP - z0 * sinP;
        const z2 = yr * sinP + z0 * cosP;
        return { x: cx + xr, y: cy - z2, depth: y2 };
      }

      // Draw reference base plane outline at minV
      const b00 = proj3d(-0.5, -0.5, minV);
      const b10 = proj3d(0.5, -0.5, minV);
      const b11 = proj3d(0.5, 0.5, minV);
      const b01 = proj3d(-0.5, 0.5, minV);
      ctx.beginPath();
      ctx.moveTo(b00.x, b00.y); ctx.lineTo(b10.x, b10.y);
      ctx.lineTo(b11.x, b11.y); ctx.lineTo(b01.x, b01.y);
      ctx.closePath();
      ctx.strokeStyle = 'rgba(154,161,172,0.3)';
      ctx.lineWidth = 1;
      ctx.stroke();

      // Build quads and depth-sort (back-to-front)
      const quads = [];
      for (let y = 0; y < ny - 1; y++) {
        for (let x = 0; x < nx - 1; x++) {
          const u0 = x / (nx - 1) - 0.5, u1 = (x + 1) / (nx - 1) - 0.5;
          const v0 = y / (ny - 1) - 0.5, v1 = (y + 1) / (ny - 1) - 0.5;
          const z00 = rows[y][x], z10 = rows[y][x + 1];
          const z11 = rows[y + 1][x + 1], z01 = rows[y + 1][x];
          const p00 = proj3d(u0, v0, z00);
          const p10 = proj3d(u1, v0, z10);
          const p11 = proj3d(u1, v1, z11);
          const p01 = proj3d(u0, v1, z01);
          quads.push({
            pts: [p00, p10, p11, p01],
            avgZ: (z00 + z10 + z11 + z01) / 4,
            depth: (p00.depth + p10.depth + p11.depth + p01.depth) / 4
          });
        }
      }
      quads.sort(function(a, b) { return b.depth - a.depth; });
      for (let i = 0; i < quads.length; i++) {
        const q = quads[i];
        ctx.beginPath();
        ctx.moveTo(q.pts[0].x, q.pts[0].y);
        ctx.lineTo(q.pts[1].x, q.pts[1].y);
        ctx.lineTo(q.pts[2].x, q.pts[2].y);
        ctx.lineTo(q.pts[3].x, q.pts[3].y);
        ctx.closePath();
        ctx.fillStyle = _meshColor((q.avgZ - minV) / span);
        ctx.globalAlpha = 0.9;
        ctx.fill();
        ctx.globalAlpha = 1.0;
        ctx.strokeStyle = 'rgba(12,14,18,0.75)';
        ctx.lineWidth = 1;
        ctx.stroke();
      }

      // Draw rotated side labels (Front / Back / Left / Right)
      const labels = [
        { txt: t('cfg_front'), p: proj3d(0, -0.62, minV) },
        { txt: t('cfg_back'), p: proj3d(0, 0.62, minV) },
        { txt: t('cfg_left'), p: proj3d(-0.62, 0, minV) },
        { txt: t('cfg_right'), p: proj3d(0.62, 0, minV) }
      ];
      ctx.fillStyle = '#c2c8d2';
      ctx.font = 'bold 11px -apple-system, sans-serif';
      ctx.textAlign = 'center';
      ctx.textBaseline = 'middle';
      labels.forEach(function(lb) { ctx.fillText(lb.txt, lb.p.x, lb.p.y); });

      // Colorbar on right
      const cbX = W - 46, cbT = 26, cbH = H - 56, cbW = 12;
      for (let i = 0; i < cbH; i++) {
        ctx.fillStyle = _meshColor(1 - i / cbH);
        ctx.fillRect(cbX, cbT + i, cbW, 2);
      }
      ctx.fillStyle = '#d0d5dd';
      ctx.font = '10px ui-monospace, monospace';
      ctx.textAlign = 'left';
      ctx.fillText(_fmtSigned(maxV), cbX - 6, cbT - 8);
      ctx.fillText(_fmtSigned(minV), cbX - 6, cbT + cbH + 12);
    }
  }
  function renderCfgMesh() {
    const secEl = document.getElementById('cfgMeshSection');
    if (!_cfgParsed || !_cfgParsed.meshes.length) {
      if (secEl) secEl.style.display = 'none';
      return;
    }
    secEl.style.display = 'block';
    const sel = document.getElementById('cfgMeshSelect');
    const idx = Math.max(0, Math.min(_cfgParsed.meshes.length - 1, parseInt(sel.value || '0', 10) || 0));
    const mesh = _cfgParsed.meshes[idx];
    const rows = mesh.rows;
    const ny = rows.length;
    const nx = rows[0].length;
    let minV = Infinity, maxV = -Infinity;
    for (let y = 0; y < ny; y++) {
      for (let x = 0; x < nx; x++) {
        const v = rows[y][x];
        if (v < minV) minV = v;
        if (v > maxV) maxV = v;
      }
    }
    const range = maxV - minV;

    const inlineCanvas = document.getElementById('cfgMeshCanvas');
    if (inlineCanvas) {
      _bindMeshInteraction(inlineCanvas);
      const wrap = document.getElementById('cfgMeshCanvasWrap');
      const rawW = wrap ? Math.floor(wrap.clientWidth) : 560;
      const cssW = Math.max(320, rawW || 560);
      const cssH = Math.max(380, Math.min(540, Math.round(cssW * 0.72)));
      inlineCanvas.style.height = cssH + 'px';
      _drawMeshToCanvas(inlineCanvas, mesh, minV, maxV, range, cssW, cssH);
    }
    if (_meshModalOpen) {
      const modalCanvas = document.getElementById('cfgMeshModalCanvas');
      const wrap = document.getElementById('cfgModalCanvasWrap');
      const sub = document.getElementById('cfgModalSub');
      if (sub) sub.textContent = mesh.name + ' (' + nx + '×' + ny + ' · ' + range.toFixed(3) + ' mm)';
      if (modalCanvas && wrap) {
        _bindMeshInteraction(modalCanvas);
        const rect = wrap.getBoundingClientRect();
        _drawMeshToCanvas(modalCanvas, mesh, minV, maxV, range, Math.max(300, rect.width - 20), Math.max(240, rect.height - 20));
      }
    }

    // Stats & tilt analysis
    const leftAvg = rows.reduce(function(a, r) { return a + r[0]; }, 0) / ny;
    const rightAvg = rows.reduce(function(a, r) { return a + r[nx - 1]; }, 0) / ny;
    const frontAvg = rows[0].reduce(function(a, v) { return a + v; }, 0) / nx;
    const backAvg = rows[ny - 1].reduce(function(a, v) { return a + v; }, 0) / nx;
    const centerVal = rows[Math.floor(ny / 2)][Math.floor(nx / 2)];
    const fl = rows[0][0] - centerVal;
    const fr = rows[0][nx - 1] - centerVal;
    const bl = rows[ny - 1][0] - centerVal;
    const br = rows[ny - 1][nx - 1] - centerVal;

    let qText = t('cfg_quality_great'), qColor = 'var(--accent)';
    if (range > 0.35) { qText = t('cfg_quality_warn'); qColor = 'var(--danger)'; }
    else if (range > 0.15) { qText = t('cfg_quality_ok'); qColor = 'var(--warn)'; }

    const statsEl = document.getElementById('cfgMeshStats');
    statsEl.innerHTML =
      '<div class="stat" style="margin-bottom:6px;"><div class="stat-label">' + escapeHtml(t('cfg_range')) + '</div>' +
      '<div class="stat-val" style="color:' + qColor + ';">' + range.toFixed(3) + ' mm</div>' +
      '<div class="sub" style="color:' + qColor + ';">' + escapeHtml(qText) + '</div></div>' +
      '<div class="stat" style="margin-bottom:6px;"><div>' + escapeHtml(t('cfg_min')) + ': <strong>' + _fmtSigned(minV) + ' mm</strong> · ' +
      escapeHtml(t('cfg_max')) + ': <strong>' + _fmtSigned(maxV) + ' mm</strong></div>' +
      '<div class="sub" style="margin-top:3px;">' + escapeHtml(t('cfg_tilt_x')) + ': ' + _fmtSigned(rightAvg - leftAvg) + ' mm<br>' +
      escapeHtml(t('cfg_tilt_y')) + ': ' + _fmtSigned(backAvg - frontAvg) + ' mm</div></div>' +
      '<div class="stat"><div class="stat-label">' + escapeHtml(t('cfg_corners')) + ' (' + nx + '×' + ny + ')</div>' +
      '<div style="font-family:ui-monospace,monospace; font-size:11px; margin-top:4px; line-height:1.5;">' +
      'BL ' + _fmtSigned(bl) + ' &nbsp;|&nbsp; BR ' + _fmtSigned(br) + '<br>' +
      'FL ' + _fmtSigned(fl) + ' &nbsp;|&nbsp; FR ' + _fmtSigned(fr) + '</div></div>';
  }
  function _fmtNum(val, maxDec) {
    const n = parseFloat(val);
    if (isNaN(n)) return String(val);
    return Number(n.toFixed(maxDec === undefined ? 3 : maxDec)).toString();
  }
  function renderCfgCalibrations() {
    const grid = document.getElementById('cfgCalibGrid');
    if (!grid || !_cfgParsed) return;
    const s = _cfgParsed.sections;
    const cards = [];
    const probe = s.probe || s.bltouch || s.smart_effector || {};
    const mprobe = s.bed_mesh_probe || {};
    const sz = s.stepper_z || {};
    if (probe.z_offset !== undefined || sz.position_endstop !== undefined || mprobe.x_offset !== undefined) {
      const lines = [];
      if (probe.z_offset !== undefined) lines.push('z_offset: <strong>' + escapeHtml(_fmtNum(probe.z_offset, 3)) + ' mm</strong>');
      const ox = mprobe.x_offset !== undefined ? mprobe.x_offset : probe.x_offset;
      const oy = mprobe.y_offset !== undefined ? mprobe.y_offset : probe.y_offset;
      if (ox !== undefined || oy !== undefined) {
        lines.push('Probe XY: ' + escapeHtml(_fmtNum(ox || '0', 2) + ', ' + _fmtNum(oy || '0', 2)) + ' mm');
      }
      if (sz.position_endstop !== undefined) lines.push('endstop: ' + escapeHtml(_fmtNum(sz.position_endstop, 3)) + ' mm');
      cards.push({ title: t('cfg_sec_probe'), body: lines.join('<br>') });
    }
    const sh = s.input_shaper || {};
    if (sh.shaper_freq_x || sh.shaper_freq_y) {
      const lines = [];
      if (sh.shaper_freq_x) lines.push('X: <strong>' + escapeHtml((sh.shaper_type_x || 'mzv').toUpperCase()) + ' @ ' + escapeHtml(_fmtNum(sh.shaper_freq_x, 1)) + ' Hz</strong>');
      if (sh.shaper_freq_y) lines.push('Y: <strong>' + escapeHtml((sh.shaper_type_y || 'mzv').toUpperCase()) + ' @ ' + escapeHtml(_fmtNum(sh.shaper_freq_y, 1)) + ' Hz</strong>');
      cards.push({ title: t('cfg_sec_shaper'), body: lines.join('<br>') });
    }
    const ext = s.extruder || {};
    const bed = s.heater_bed || {};
    if (ext.pid_kp || bed.pid_kp) {
      const lines = [];
      if (ext.pid_kp) lines.push('Nozzle: Kp ' + escapeHtml(_fmtNum(ext.pid_kp, 2)) + ', Ki ' + escapeHtml(_fmtNum(ext.pid_ki || '-', 2)) + ', Kd ' + escapeHtml(_fmtNum(ext.pid_kd || '-', 2)));
      if (bed.pid_kp) lines.push('Bed: Kp ' + escapeHtml(_fmtNum(bed.pid_kp, 2)) + ', Ki ' + escapeHtml(_fmtNum(bed.pid_ki || '-', 2)) + ', Kd ' + escapeHtml(_fmtNum(bed.pid_kd || '-', 2)));
      cards.push({ title: t('cfg_sec_pid'), body: lines.join('<br>') });
    }
    const pr = s.printer || {};
    if (pr.kinematics || pr.max_velocity || pr.max_accel) {
      const lines = [];
      if (pr.kinematics) lines.push('Kinematics: <strong>' + escapeHtml(pr.kinematics) + '</strong>');
      if (pr.max_velocity) lines.push('Max velocity: ' + escapeHtml(_fmtNum(pr.max_velocity, 0)) + ' mm/s');
      if (pr.max_accel) lines.push('Max accel: ' + escapeHtml(_fmtNum(pr.max_accel, 0)) + ' mm/s²');
      if (pr.square_corner_velocity) lines.push('SCV: ' + escapeHtml(_fmtNum(pr.square_corner_velocity, 1)) + ' mm/s');
      cards.push({ title: t('cfg_sec_limits'), body: lines.join('<br>') });
    }
    const sx = s.stepper_x || {}, sy = s.stepper_y || {};
    if (ext.rotation_distance || ext.pressure_advance || sx.position_max) {
      const lines = [];
      if (sx.position_max && sy.position_max) {
        lines.push('Volume: <strong>' + escapeHtml(_fmtNum(sx.position_max, 0) + '×' + _fmtNum(sy.position_max, 0) + (sz.position_max ? '×' + _fmtNum(sz.position_max, 0) : '')) + ' mm</strong>');
      }
      if (ext.rotation_distance) lines.push('rotation_distance: ' + escapeHtml(_fmtNum(ext.rotation_distance, 3)));
      if (ext.nozzle_diameter) lines.push('Nozzle: ' + escapeHtml(_fmtNum(ext.nozzle_diameter, 2)) + ' mm');
      if (ext.pressure_advance) lines.push('PA: ' + escapeHtml(_fmtNum(ext.pressure_advance, 3)));
      if (ext.max_temp) lines.push('Max temp: ' + escapeHtml(_fmtNum(ext.max_temp, 0)) + ' °C');
      cards.push({ title: t('cfg_sec_extruder'), body: lines.join('<br>') });
    }
    const tmcList = [];
    [['X', 'tmc2209 stepper_x'], ['Y', 'tmc2209 stepper_y'], ['Z', 'tmc2209 stepper_z'], ['E', 'tmc2209 extruder']].forEach(function(pair) {
      const sec = s[pair[1]];
      if (sec && sec.run_current) tmcList.push(pair[0] + ': <strong>' + escapeHtml(_fmtNum(sec.run_current, 2)) + 'A</strong>');
    });
    if (tmcList.length) {
      cards.push({ title: 'TMC2209 Currents', body: tmcList.join(' · ') });
    }
    grid.innerHTML = cards.map(function(c) {
      return '<div class="stat"><div class="stat-label">' + escapeHtml(c.title) + '</div><div style="font-size:12px; margin-top:4px; line-height:1.5;">' + c.body + '</div></div>';
    }).join('');
  }
  function loadPrinterCfgSources(sources, skipSave) {
    const validSources = [];
    let merged = { sections: {}, meshes: [] };
    (sources || []).forEach(function(src) {
      if (!src || !src.text) return;
      const p = parseKlipperConfig(src.text);
      if (Object.keys(p.sections).length || p.meshes.length) {
        validSources.push({ name: src.name || 'printer.cfg', text: src.text });
        merged = mergeParsedConfigs(merged, p);
      }
    });
    if (!Object.keys(merged.sections).length && !merged.meshes.length) {
      showBanner('err', t('cfg_no_data'));
      return;
    }
    _cfgSources = validSources;
    _cfgParsed = merged;
    const displayName = validSources.map(function(s) { return s.name; }).join(' + ') || 'printer.cfg';
    if (!skipSave) {
      try { localStorage.setItem(_CFG_STORE_KEY, JSON.stringify({ name: displayName, sources: validSources })); } catch (e) {}
    }
    const fn = document.getElementById('cfgFileName');
    if (fn) fn.textContent = displayName;
    const clr = document.getElementById('btnCfgClear');
    if (clr) clr.style.display = '';
    const mrg = document.getElementById('lblCfgMerge');
    if (mrg) mrg.style.display = 'inline-block';
    const sel = document.getElementById('cfgMeshSelect');
    if (sel) {
      sel.innerHTML = merged.meshes.map(function(m, i) {
        return '<option value="' + i + '">' + escapeHtml(m.name) + '</option>';
      }).join('');
    }
    const res = document.getElementById('cfgResult');
    if (res) res.style.display = 'block';
    setMeshView(_cfgMeshView);
    renderCfgCalibrations();
  }
  function loadPrinterCfgText(text, fileName, skipSave) {
    loadPrinterCfgSources([{ name: fileName || 'printer.cfg', text: text }], skipSave);
  }

  window.addEventListener('DOMContentLoaded', function() {
    applyLanguage(_lang);
    renderPreheatPresets(_preheatPresets);
    const sideThumb = document.getElementById('sidePrinterThumb');
    if (sideThumb) sideThumb.innerHTML = printerThumbHtml('', 32);
    try {
      const savedCfg = JSON.parse(localStorage.getItem(_CFG_STORE_KEY) || 'null');
      if (savedCfg && Array.isArray(savedCfg.sources) && savedCfg.sources.length) {
        loadPrinterCfgSources(savedCfg.sources, true);
      } else if (savedCfg && savedCfg.text) {
        loadPrinterCfgText(savedCfg.text, savedCfg.name, true);
      }
    } catch (e) {}
    function _bootInit(attempt) {
      if (_stateReceived) return;
      const bound = _bindOrcaBridge();
      if (bound && window.orca && typeof window.orca.postMessage === 'function') {
        send({action: 'init', detected_lang: _lang});
      }
      if (attempt < 10) {
        const delay = attempt < 3 ? 150 : (attempt < 6 ? 400 : 1000);
        setTimeout(function() { _bootInit(attempt + 1); }, delay);
      }
    }
    _bootInit(0);
    setInterval(function() {
      send({action: 'poll_status'});
    }, 10000);
    document.addEventListener('visibilitychange', function() {
      if (document.visibilityState === 'visible') {
        send({action: 'poll_status'});
      }
    });
    window.addEventListener('focus', function() {
      send({action: 'poll_status'});
    });
    window.addEventListener('resize', function() {
      if (_activeTab === 'mesh' && _cfgParsed) renderCfgMesh();
    });
    window.addEventListener('keydown', function(ev) {
      if (ev.key === 'Escape' && _meshModalOpen) closeMeshModal();
    });
  });
</script>
</body>
</html>
"""


_UI_LOOPBACK_LOCK = threading.Lock()
_UI_LOOPBACK_SERVER: Optional[http.server.ThreadingHTTPServer] = None
_UI_LOOPBACK_URL: Optional[str] = None


def _ensure_loopback_ui_url() -> Optional[str]:
    """Serve _PAGE_HTML over 127.0.0.1 at an unpredictable path so WebView gets a Secure Context.

    OrcaSlicer loads plugin pages as ``about:blank``, where ``window.crypto.subtle`` is
    unavailable (required by Agora Web SDK for AES-256-GCM2 encrypted camera streams).
    A strictly locked-down loopback origin (``http://127.0.0.1:<port>/<cap>``) is a
    W3C Secure Context while preserving the ``window.orca`` bridge.
    """
    global _UI_LOOPBACK_SERVER, _UI_LOOPBACK_URL
    with _UI_LOOPBACK_LOCK:
        if _UI_LOOPBACK_URL is not None and _UI_LOOPBACK_SERVER is not None:
            return _UI_LOOPBACK_URL

        cap_path = "/" + secrets.token_urlsafe(24)
        page_bytes = _PAGE_HTML.encode("utf-8")
        expected_host = [""]

        class _LoopbackUIHandler(http.server.BaseHTTPRequestHandler):
            def log_message(self, format: str, *args: Any) -> None:  # noqa: A002
                return

            def do_GET(self) -> None:  # noqa: N802
                req_host = (self.headers.get("Host") or "").strip()
                if req_host != expected_host[0] or self.path != cap_path:
                    self.send_response(404)
                    self.send_header("Content-Type", "text/plain; charset=utf-8")
                    self.send_header("Cache-Control", "no-store")
                    self.send_header("Referrer-Policy", "no-referrer")
                    self.send_header("Content-Length", "9")
                    self.end_headers()
                    self.wfile.write(b"Not Found")
                    return
                self.send_response(200)
                self.send_header("Content-Type", "text/html; charset=utf-8")
                self.send_header("Cache-Control", "no-store, no-cache, must-revalidate")
                self.send_header("Pragma", "no-cache")
                self.send_header("Referrer-Policy", "no-referrer")
                self.send_header("X-Content-Type-Options", "nosniff")
                self.send_header("Content-Length", str(len(page_bytes)))
                self.end_headers()
                self.wfile.write(page_bytes)

        try:
            srv = http.server.ThreadingHTTPServer(("127.0.0.1", 0), _LoopbackUIHandler)
            srv.daemon_threads = True
            port = int(srv.server_address[1])
            expected_host[0] = f"127.0.0.1:{port}"
            t = threading.Thread(target=srv.serve_forever, name="orcacubic-ui-loopback", daemon=True)
            t.start()
            _UI_LOOPBACK_SERVER = srv
            _UI_LOOPBACK_URL = f"http://127.0.0.1:{port}{cap_path}"
            return _UI_LOOPBACK_URL
        except Exception:
            return None


def _decode_validated_video(data_b64: str, ext: str) -> bytes:
    """Decode base64-encoded timelapse video and verify MP4/WebM container magic bytes."""
    raw = base64.b64decode(data_b64, validate=True)
    if len(raw) < 12:
        raise ValueError("Empty or truncated video data.")
    if ext == "mp4" and b"ftyp" not in raw[:16]:
        raise ValueError("Invalid MP4 video header.")
    if ext == "webm" and not raw.startswith(b"\x1a\x45\xdf\xa3"):
        raise ValueError("Invalid WebM video header.")
    return raw


def _decode_validated_png(data_b64: str) -> bytes:
    """Decode base64-encoded camera snapshot and verify PNG magic header."""
    raw = base64.b64decode(data_b64, validate=True)
    if len(raw) < 16 or not raw.startswith(b"\x89PNG\r\n\x1a\n"):
        raise ValueError("Invalid PNG image header.")
    return raw


def _decode_validated_image(data_b64: str) -> bytes:
    """Decode base64-encoded snapshot and verify PNG or JPEG magic header."""
    raw = base64.b64decode(data_b64, validate=True)
    if len(raw) < 16 or not (
        raw.startswith(b"\x89PNG\r\n\x1a\n") or raw.startswith(b"\xff\xd8\xff")
    ):
        raise ValueError("Invalid PNG/JPEG image header.")
    return raw


_UPDATE_CHECK_URL = (
    "https://raw.githubusercontent.com/cathome1/OrcaCubic/main/orcacubic/__init__.py"
)
_ORCACLOUD_PLUGIN_URL = (
    "https://cloud.orcaslicer.com/app/plugins/plugin-hub/33add895-117e-47ea-a4b1-b0d2650b5e0c"
)
_UPDATE_CHECK_INTERVAL_SEC = 6 * 3600


def _parse_version_tuple(ver: str) -> tuple:
    parts = []
    for tok in str(ver or "").strip().lstrip("vV").split("."):
        digits = ""
        for ch in tok:
            if ch.isdigit():
                digits += ch
            else:
                break
        if digits:
            parts.append(int(digits))
    return tuple(parts)


def _fetch_latest_version() -> str:
    """Fetch latest OrcaCubic version string from GitHub main branch (stdlib only)."""
    import re
    import urllib.request

    req = urllib.request.Request(
        _UPDATE_CHECK_URL,
        headers={"User-Agent": f"OrcaCubic/{__version__}"},
        method="GET",
    )
    with urllib.request.urlopen(req, timeout=5, context=build_ssl_context()) as resp:
        text = resp.read(2048).decode("utf-8", errors="ignore")
    m = re.search(r'__version__\s*=\s*["\']([0-9]+\.[0-9]+(?:\.[0-9]+)?)["\']', text)
    return m.group(1) if m else ""


class AnycubicCloudPage(orca.pages.PagesPluginCapabilityBase):
    """In-slicer page for Anycubic Cloud login, printer selection, and status."""

    def __init__(self) -> None:
        global _ACTIVE_PAGE
        super().__init__()
        if _ACTIVE_PAGE is not None and hasattr(_ACTIVE_PAGE, "_mqtt"):
            try:
                _ACTIVE_PAGE._mqtt.stop()
            except Exception:
                pass
        if _ACTIVE_PAGE is not None and hasattr(_ACTIVE_PAGE, "_tg_bot"):
            try:
                _ACTIVE_PAGE._tg_bot.stop()
            except Exception:
                pass
        self._printers: List[Dict[str, Any]] = []
        self._user: Dict[str, Any] = {}
        self._updated_at: str = ""
        self._cloud_files: List[Dict[str, Any]] = []
        self._cloud_storage: Dict[str, Any] = {}
        self._mqtt_live: Dict[int, Dict[str, Any]] = {}
        self._prev_printer_status: Dict[int, str] = {}
        self._printer_files_path: Dict[tuple, str] = {}
        self._ui_lang: str = "en"
        self._update_available: str = ""
        self._update_checked_at: float = 0.0
        self._tg_lock = threading.Lock()
        self._tg_snap_events: Dict[str, threading.Event] = {}
        self._tg_snap_results: Dict[str, Tuple[Optional[bytes], str]] = {}
        self._tg_clip_events: Dict[str, threading.Event] = {}
        self._tg_clip_results: Dict[str, Tuple[Optional[bytes], str, str]] = {}
        self._tg_file_events: Dict[tuple, threading.Event] = {}
        self._tg_file_results: Dict[tuple, List[Dict[str, Any]]] = {}
        self._mqtt = AnycubicMqttWatcher(
            on_telemetry=self._on_mqtt_telemetry,
            on_file_list=self._on_mqtt_file_list,
        )
        self._tg_bot = OrcaCubicTelegramBot(
            load_cfg=lambda: load_config(path=_CONFIG_FILE),
            save_cfg=lambda c: save_config(c, path=_CONFIG_FILE),
            get_printers_snapshot=lambda: [dict(p) for p in self._printers],
            refresh_printers=self._tg_refresh_printers,
            request_snapshot=self._tg_request_snapshot,
            list_printer_files=self._tg_list_printer_files,
            on_config_changed=lambda: self._emit_state(),
            lease_path=_DATA_DIR / "tg_bot_lease.json",
            request_clip=self._tg_request_clip,
            release_camera=self._tg_release_camera,
        )
        _ACTIVE_PAGE = self

    def _tg_refresh_printers(self) -> List[Dict[str, Any]]:
        cfg = load_config(path=_CONFIG_FILE)
        if not cfg.token:
            return []
        try:
            self._refresh_printers_sync(cfg)
        except Exception:
            pass
        return [dict(p) for p in self._printers]

    def _tg_request_snapshot(
        self, auto_open: bool, keep_open: bool = False
    ) -> Tuple[Optional[bytes], str]:
        req_id = f"tg_{int(time.time() * 1000)}_{os.getpid()}"
        ev = threading.Event()
        with self._tg_lock:
            self._tg_snap_events[req_id] = ev
        try:
            self.post_message(
                {
                    "type": "tg_request_snapshot",
                    "req_id": req_id,
                    "auto_open": bool(auto_open),
                    "keep_open": bool(keep_open),
                }
            )
        except Exception:
            with self._tg_lock:
                self._tg_snap_events.pop(req_id, None)
            return None, "timeout"
        waited = ev.wait(timeout=24.0)
        with self._tg_lock:
            self._tg_snap_events.pop(req_id, None)
            res = self._tg_snap_results.pop(req_id, (None, "timeout"))
        return res if waited else (None, "timeout")

    def _tg_release_camera(self) -> None:
        try:
            self.post_message({"type": "tg_release_camera"})
        except Exception:
            pass

    def _tg_request_clip(
        self, auto_open: bool, duration_sec: int = 8
    ) -> Tuple[Optional[bytes], str, str]:
        req_id = f"tgc_{int(time.time() * 1000)}_{os.getpid()}"
        ev = threading.Event()
        with self._tg_lock:
            self._tg_clip_events[req_id] = ev
        try:
            self.post_message(
                {
                    "type": "tg_request_clip",
                    "req_id": req_id,
                    "auto_open": bool(auto_open),
                    "duration_sec": int(duration_sec),
                }
            )
        except Exception:
            with self._tg_lock:
                self._tg_clip_events.pop(req_id, None)
            return None, "mp4", "timeout"
        waited = ev.wait(timeout=38.0)
        with self._tg_lock:
            self._tg_clip_events.pop(req_id, None)
            res = self._tg_clip_results.pop(req_id, (None, "mp4", "timeout"))
        return res if waited else (None, "mp4", "timeout")

    def _tg_list_printer_files(
        self, printer_id: int, source: str, path: str
    ) -> List[Dict[str, Any]]:
        cfg = load_config(path=_CONFIG_FILE)
        if not cfg.token:
            return []
        key = (int(printer_id), source)
        ev = threading.Event()
        with self._tg_lock:
            self._tg_file_events[key] = ev
        self._printer_files_path[key] = path or "/"
        try:
            client = AnycubicCloudClient(token=cfg.token)
            client.request_printer_files(printer_id=int(printer_id), source=source, path=path or "/")
        except Exception:
            with self._tg_lock:
                self._tg_file_events.pop(key, None)
            return []
        ev.wait(timeout=8.0)
        with self._tg_lock:
            self._tg_file_events.pop(key, None)
            return list(self._tg_file_results.pop(key, []))

    def _tr(self, en: str, ru: str, cfg: Optional[OrcaCubicConfig] = None) -> str:
        c = cfg if cfg is not None else load_config(path=_CONFIG_FILE)
        lang = c.language if c.language in ("en", "ru") else self._ui_lang
        return ru if lang == "ru" else en

    def _on_mqtt_file_list(
        self, printer_id: int, source: str, records: List[Dict[str, Any]]
    ) -> None:
        path = self._printer_files_path.get((int(printer_id), source), "/")
        print(
            f"[OrcaCubic] MQTT file list received: printer={printer_id} source={source} path={path} count={len(records)}",
            file=sys.stderr,
            flush=True,
        )
        sorted_recs = sorted(
            records,
            key=lambda r: (
                0 if r.get("is_dir") else 1,
                str(r.get("filename") or "").lower() if r.get("is_dir") else "",
                -(int(r.get("timestamp") or 0)) if not r.get("is_dir") else 0,
            ),
        )
        self.post_message(
            {
                "type": "printer_files",
                "printer_id": int(printer_id),
                "source": source,
                "path": path,
                "records": sorted_recs,
            }
        )
        key = (int(printer_id), source)
        with self._tg_lock:
            ev = self._tg_file_events.get(key)
            if ev is not None:
                self._tg_file_results[key] = sorted_recs
                ev.set()

    def _on_mqtt_telemetry(self, printer_id: int, patch: Dict[str, Any]) -> None:
        patch = dict(patch)
        mcb_full = patch.pop("multi_color_box", None)
        mcb_updates = patch.pop("multi_color_box_updates", None)
        live = self._mqtt_live.setdefault(printer_id, {})
        for k in (
            "target_nozzle_temp",
            "target_bed_temp",
            "chamber_temp",
            "target_chamber_temp",
            "light_on",
            "light_type",
            "has_light",
            "aux_fan_pct",
            "chamber_fan_pct",
        ):
            if k in patch:
                live[k] = patch[k]
        if mcb_full:
            live["multi_color_box"] = merge_multi_color_box(
                live.get("multi_color_box"), mcb_full
            )
        if (patch.get("current_layer") or 0) > 0:
            live["current_layer"] = int(patch["current_layer"])
        if (patch.get("total_layers") or 0) > 0:
            live["total_layers"] = int(patch["total_layers"])
        if patch.get("status") == "idle":
            live.pop("target_nozzle_temp", None)
            live.pop("target_bed_temp", None)
            live.pop("current_layer", None)
            live.pop("total_layers", None)
        updated = False
        for item in self._printers:
            if item.get("printer_id") == printer_id:
                item.update(patch)
                if mcb_full:
                    merged_mcb = merge_multi_color_box(item.get("multi_color_box"), mcb_full)
                    item["multi_color_box"] = merged_mcb
                    live["multi_color_box"] = merged_mcb
                if mcb_updates:
                    merged_mcb = merge_multi_color_box(item.get("multi_color_box"), mcb_updates)
                    item["multi_color_box"] = merged_mcb
                    live["multi_color_box"] = merged_mcb
                item["online"] = True
                if item.get("status") == "offline":
                    item["status"] = "printing" if (item.get("progress") or 0) > 0 else "idle"
                updated = True
                break
        if updated:
            self._check_status_transitions()
            self._updated_at = datetime.datetime.now().strftime("%H:%M:%S")
            self._emit_state()

    def _check_status_transitions(self, cfg: Optional[OrcaCubicConfig] = None) -> None:
        cur_cfg = cfg if cfg is not None else load_config(path=_CONFIG_FILE)
        for item in self._printers:
            pid = item.get("printer_id")
            if pid is None:
                continue
            st = str(item.get("status") or "idle").lower()
            prev = self._prev_printer_status.get(int(pid))
            self._prev_printer_status[int(pid)] = st
            if prev is None or prev == st:
                continue
            event = ""
            if prev in ("printing", "paused") and st in ("idle", "finished"):
                event = "finish"
            elif prev == "printing" and st == "paused":
                event = "pause"
            elif prev in ("printing", "paused") and st in ("error", "failed"):
                event = "error"
            if not event:
                continue
            pname = str(item.get("name") or f"Printer #{pid}")
            fname = str(item.get("current_file") or "")
            if cur_cfg.notify_browser:
                enabled_ev = (
                    (event == "finish" and cur_cfg.notify_on_finish)
                    or (event == "pause" and cur_cfg.notify_on_pause)
                    or (event == "error" and cur_cfg.notify_on_error)
                )
                if enabled_ev:
                    self.post_message(
                        {
                            "type": "browser_notify",
                            "title": f"OrcaCubic — {pname}",
                            "body": format_print_notification(event, pname, filename=fname),
                        }
                    )
            if cur_cfg.notify_telegram_token or cur_cfg.notify_discord_webhook:
                self._run_bg(
                    lambda c=cur_cfg, ev=event, pn=pname, fn=fname: dispatch_print_notification(
                        c, ev, pn, filename=fn
                    )
                )

    def _check_updates_bg(self, cfg: OrcaCubicConfig) -> None:
        if not cfg.check_updates:
            return
        now = time.monotonic()
        if self._update_checked_at and (now - self._update_checked_at) < _UPDATE_CHECK_INTERVAL_SEC:
            return
        self._update_checked_at = now

        def _do_check() -> None:
            try:
                latest = _fetch_latest_version()
                if latest and _parse_version_tuple(latest) > _parse_version_tuple(__version__):
                    self._update_available = latest
                    self._emit_state()
                elif self._update_available:
                    self._update_available = ""
                    self._emit_state()
            except Exception:
                pass

        self._run_bg(_do_check)

    def trigger_status_refresh(self, notice: str = "") -> None:
        cfg = load_config(path=_CONFIG_FILE)
        if not cfg.token:
            return
        self._run_bg(lambda: self._refresh_printers_sync(cfg, notice=notice))

    def trigger_files_refresh(self, notice: str = "") -> None:
        cfg = load_config(path=_CONFIG_FILE)
        if not cfg.token:
            return

        def _do() -> None:
            try:
                client = AnycubicCloudClient(token=cfg.token)
                self._cloud_storage = client.get_cloud_storage()
                self._cloud_files = [f.to_dict() for f in client.get_cloud_files(limit=25)]
                self._emit_state(cfg=cfg, notice=notice)
            except AnycubicError:
                pass

        self._run_bg(_do)

    def get_name(self) -> str:
        return "OrcaCubic"

    def get_ui(self) -> str:
        url = _ensure_loopback_ui_url()
        if url:
            return (
                "<!DOCTYPE html><html><head><meta charset=\"utf-8\">"
                "<title>OrcaCubic</title>"
                "<meta name=\"referrer\" content=\"no-referrer\"></head>"
                "<body style=\"background:#181a1e;color:#9aa1ac;font-family:sans-serif;padding:20px;\">"
                f"<script>window.location.replace({json.dumps(url)});</script>"
                "</body></html>"
            )
        return _PAGE_HTML

    def get_icon(self) -> str:
        return ""

    def _emit_state(
        self,
        cfg: Optional[OrcaCubicConfig] = None,
        notice: str = "",
        error: str = "",
        info: str = "",
    ) -> None:
        current_cfg = cfg if cfg is not None else load_config(path=_CONFIG_FILE)
        self.post_message(
            {
                "type": "state",
                "config": current_cfg.sanitized_dict(),
                "user": self._user,
                "printers": self._printers,
                "updated_at": self._updated_at,
                "cloud_files": self._cloud_files,
                "cloud_storage": self._cloud_storage,
                "default_timelapse_dir": str(_TIMELAPSE_DIR),
                "plugin_version": __version__,
                "update_available": self._update_available if current_cfg.check_updates else "",
                "telegram_bot_running": bool(getattr(self, "_tg_bot", None) and self._tg_bot.is_running),
                "has_login_helper": (
                find_login_helper(extra_search_dirs=[_PLUGIN_DIR]) is not None
                or find_chromium_browser() is not None
            ),
                "notice": notice,
                "error": error,
                "info": info,
            }
        )

    def _refresh_printers_sync(self, cfg: OrcaCubicConfig, notice: str = "") -> None:
        if not cfg.token:
            self._printers = []
            self._user = {}
            self._emit_state(cfg=cfg, notice=notice)
            return
        try:
            client = AnycubicCloudClient(token=cfg.token)
            printers = client.get_printers_with_live_status()
            self._printers = [p.to_dict() for p in printers]
            for item in self._printers:
                pid = item.get("printer_id")
                cached_live = self._mqtt_live.get(pid)
                if not cached_live:
                    continue
                if item.get("status") in ("idle", "offline"):
                    cached_live.pop("target_nozzle_temp", None)
                    cached_live.pop("target_bed_temp", None)
                    cached_live.pop("current_layer", None)
                    cached_live.pop("total_layers", None)
                else:
                    if (item.get("current_layer") or 0) > 0:
                        cached_live["current_layer"] = int(item["current_layer"])
                    if (item.get("total_layers") or 0) > 0:
                        cached_live["total_layers"] = int(item["total_layers"])
                for k, v in cached_live.items():
                    if k == "multi_color_box":
                        if v:
                            item[k] = merge_multi_color_box(v, item.get("multi_color_box"))
                    elif k == "has_light":
                        if v:
                            item[k] = True
                    elif k in ("current_layer", "total_layers"):
                        if not (item.get(k) or 0) and v:
                            item[k] = v
                    elif item.get(k) is None:
                        item[k] = v
            self._updated_at = datetime.datetime.now().strftime("%H:%M:%S")
            if _ACTIVE_AGENT is not None and printers:
                _ACTIVE_AGENT.announce_printers(printers)
            if cfg.printer_id is None and printers:
                chosen = _resolve_target_printer(client, cfg)
                cfg.printer_id = chosen.printer_id
                cfg.printer_name = chosen.name
                save_config(cfg, path=_CONFIG_FILE)
            # Show printers immediately without waiting for user_info or cloud files
            self._check_status_transitions(cfg)
            self._emit_state(cfg=cfg, notice=notice)
            email = str(self._user.get("email") or cfg.user_email or "").strip()
            if not email:
                try:
                    self._user = client.get_user_info()
                    email = str(self._user.get("email") or "").strip()
                    if email:
                        cfg.user_email = email
                        save_config(cfg, path=_CONFIG_FILE)
                except AnycubicError:
                    pass
            elif not self._user.get("email"):
                self._user["email"] = email
            mqtt_targets = [
                (p.printer_id, p.machine_type, p.printer_key)
                for p in printers
                if p.machine_type and p.printer_key
            ]
            self._mqtt.configure(
                token=cfg.token,
                email=email,
                targets=mqtt_targets,
            )
            try:
                self._cloud_storage = client.get_cloud_storage()
                self._cloud_files = [f.to_dict() for f in client.get_cloud_files(limit=25)]
                self._emit_state(cfg=cfg)
            except AnycubicError:
                pass
        except AnycubicTokenExpiredError as exc:
            self._printers = []
            self._user = {}
            self._emit_state(cfg=cfg, error=str(exc))
        except AnycubicError as exc:
            self._emit_state(cfg=cfg, error=str(exc))

    def _run_bg(self, fn: Any) -> None:
        threading.Thread(target=fn, daemon=True).start()

    def on_message(self, message: Any) -> None:
        try:
            data = json.loads(message) if isinstance(message, str) else message
        except ValueError:
            return
        if not isinstance(data, dict):
            return

        action = str(data.get("action") or "")

        if action == "init":
            dl = str(data.get("detected_lang") or "").lower()
            if dl in ("en", "ru"):
                self._ui_lang = dl
            cfg = load_config(path=_CONFIG_FILE)
            try:
                self._tg_bot.start_or_sync(cfg)
            except Exception:
                pass
            self._emit_state(cfg=cfg)
            if cfg.check_updates:
                self._check_updates_bg(cfg)
            if cfg.token:
                self._run_bg(lambda: self._refresh_printers_sync(cfg))
            return

        if action == "login_window":
            # Always reset browser storage on explicit Sign in / Switch account so a stale
            # expired XX-Token in localStorage can never be recaptured immediately.
            reset = True
            self._emit_state(
                info=self._tr(
                    "Anycubic Cloud sign-in window opened...",
                    "Открыто окно входа Anycubic Cloud...",
                )
            )

            def _do_login() -> None:
                try:
                    token = launch_login_window(
                        reset_session=reset,
                        extra_search_dirs=[_PLUGIN_DIR],
                        profile_dir=_DATA_DIR / "browser_login_profile",
                    )
                    cfg = load_config(path=_CONFIG_FILE)
                    cfg.token = token
                    save_config(cfg, path=_CONFIG_FILE)
                    self._refresh_printers_sync(
                        cfg,
                        notice=self._tr(
                            "Signed in to Anycubic Cloud!",
                            "Вход в Anycubic Cloud выполнен успешно!",
                            cfg,
                        ),
                    )
                except AnycubicError as exc:
                    self._emit_state(error=str(exc))

            self._run_bg(_do_login)
            return

        if action == "set_token":
            token = str(data.get("token") or "").strip()
            cfg = load_config(path=_CONFIG_FILE)
            cfg.token = token
            save_config(cfg, path=_CONFIG_FILE)
            self._emit_state(cfg=cfg, info=self._tr("Verifying token...", "Проверка токена...", cfg))
            self._run_bg(
                lambda: self._refresh_printers_sync(
                    cfg, notice=self._tr("Token saved and verified.", "Токен сохранён и проверен.", cfg)
                )
            )
            return

        if action == "logout":
            cfg = load_config(path=_CONFIG_FILE)
            cfg.token = ""
            cfg.user_email = ""
            save_config(cfg, path=_CONFIG_FILE)
            self._mqtt.stop()
            self._mqtt_live.clear()
            self._printers = []
            self._user = {}
            self._cloud_files = []
            self._cloud_storage = {}
            self._emit_state(
                cfg=cfg,
                notice=self._tr(
                    "Signed out of Anycubic Cloud.",
                    "Вы вышли из аккаунта Anycubic Cloud.",
                    cfg,
                ),
            )
            return

        if action == "refresh_files":
            cfg = load_config(path=_CONFIG_FILE)
            if not cfg.token:
                self._emit_state(
                    cfg=cfg,
                    error=self._tr("Please sign in to Anycubic Cloud first.", "Сначала войдите в Anycubic Cloud.", cfg),
                )
                return
            self._emit_state(
                cfg=cfg,
                info=self._tr("Loading cloud files...", "Загрузка списка облачных файлов...", cfg),
            )

            def _do_files() -> None:
                try:
                    client = AnycubicCloudClient(token=cfg.token)
                    self._cloud_storage = client.get_cloud_storage()
                    self._cloud_files = [f.to_dict() for f in client.get_cloud_files(limit=25)]
                    self._emit_state(
                        cfg=cfg,
                        notice=self._tr("Cloud files updated.", "Список облачных файлов обновлён.", cfg),
                    )
                except AnycubicError as exc:
                    self._emit_state(cfg=cfg, error=str(exc))

            self._run_bg(_do_files)
            return

        if action == "print_cloud_file":
            cfg = load_config(path=_CONFIG_FILE)
            fid = int(data.get("file_id") or 0)
            gid = int(data.get("gcode_id") or 0)
            fname = str(data.get("name") or f"#{fid}")
            furl = str(data.get("url") or "")
            if not cfg.token or fid <= 0:
                return
            self._emit_state(
                cfg=cfg,
                info=self._tr(f'Sending "{fname}" to print...', f"Отправка «{fname}» на печать...", cfg),
            )

            def _do_print() -> None:
                try:
                    client = AnycubicCloudClient(token=cfg.token)
                    printer = _resolve_target_printer(client, cfg)
                    client.start_print_cloud_file(
                        printer_id=printer.printer_id,
                        file_id=fid,
                        gcode_id=gid,
                        file_url=furl,
                        file_name=fname,
                    )
                    self._emit_state(
                        cfg=cfg,
                        notice=self._tr(
                            f'Print "{fname}" started on {printer.name}!',
                            f"Печать «{fname}» запущена на {printer.name}!",
                            cfg,
                        ),
                    )
                except Exception as exc:
                    print(f"[OrcaCubic] Cloud print failed: {exc!r}", file=sys.stderr, flush=True)
                    self._emit_state(cfg=cfg, error=str(exc))

            self._run_bg(_do_print)
            return

        if action == "delete_cloud_file":
            cfg = load_config(path=_CONFIG_FILE)
            fid = int(data.get("file_id") or 0)
            fname = str(data.get("name") or f"#{fid}")
            if not cfg.token or fid <= 0:
                return
            self._emit_state(
                cfg=cfg,
                info=self._tr(f'Deleting "{fname}"...', f"Удаление «{fname}»...", cfg),
            )

            def _do_delete() -> None:
                try:
                    client = AnycubicCloudClient(token=cfg.token)
                    client.delete_cloud_file(fid)
                    self._cloud_storage = client.get_cloud_storage()
                    self._cloud_files = [f.to_dict() for f in client.get_cloud_files(limit=25)]
                    self._emit_state(
                        cfg=cfg,
                        notice=self._tr(
                            f'Deleted "{fname}" from cloud.',
                            f"Файл «{fname}» удалён из облака.",
                            cfg,
                        ),
                    )
                except AnycubicError as exc:
                    self._emit_state(cfg=cfg, error=str(exc))

            self._run_bg(_do_delete)
            return

        if action == "list_printer_files":
            cfg = load_config(path=_CONFIG_FILE)
            source = str(data.get("source") or "local").strip().lower()
            if source not in ("local", "udisk"):
                source = "local"
            path = str(data.get("path") or "/").strip() or "/"
            if not path.startswith("/"):
                path = "/" + path
            if not cfg.token:
                return

            def _do_list_printer() -> None:
                try:
                    client = AnycubicCloudClient(token=cfg.token)
                    printer = _resolve_target_printer(client, cfg)
                    if not self._mqtt.is_connected:
                        email = str(self._user.get("email") or "")
                        if not email:
                            self._user = client.get_user_info()
                            email = str(self._user.get("email") or "")
                        if printer.machine_type and printer.printer_key:
                            self._mqtt.configure(
                                token=cfg.token,
                                email=email,
                                targets=[(printer.printer_id, str(printer.machine_type), printer.printer_key)],
                            )
                            self._mqtt.wait_connected(3.5)
                    self._printer_files_path[(int(printer.printer_id), source)] = path
                    client.request_printer_files(printer.printer_id, source=source, path=path)
                except Exception as exc:
                    self.post_message(
                        {
                            "type": "printer_files_error",
                            "source": source,
                            "path": path,
                            "error": str(exc),
                        }
                    )
                    self._emit_state(cfg=cfg, error=str(exc))

            self._run_bg(_do_list_printer)
            return

        if action == "print_printer_file":
            cfg = load_config(path=_CONFIG_FILE)
            source = str(data.get("source") or "local").strip().lower()
            path = str(data.get("path") or "/").strip() or "/"
            fname = str(data.get("filename") or "").strip()
            if not cfg.token or not fname:
                return
            self._emit_state(
                cfg=cfg,
                info=self._tr(f'Sending "{fname}" to print...', f"Отправка «{fname}» на печать...", cfg),
            )

            def _do_print_printer() -> None:
                try:
                    client = AnycubicCloudClient(token=cfg.token)
                    printer = _resolve_target_printer(client, cfg)
                    client.start_print_printer_file(
                        printer.printer_id, filename=fname, source=source, path=path
                    )
                    self._emit_state(
                        cfg=cfg,
                        notice=self._tr(
                            f'Print "{fname}" started on {printer.name}!',
                            f"Печать «{fname}» запущена на {printer.name}!",
                            cfg,
                        ),
                    )
                except Exception as exc:
                    self._emit_state(cfg=cfg, error=str(exc))

            self._run_bg(_do_print_printer)
            return

        if action == "delete_printer_file":
            cfg = load_config(path=_CONFIG_FILE)
            source = str(data.get("source") or "local").strip().lower()
            path = str(data.get("path") or "/").strip() or "/"
            fname = str(data.get("filename") or "").strip()
            if not cfg.token or not fname:
                return
            self._emit_state(
                cfg=cfg,
                info=self._tr(f'Deleting "{fname}"...', f"Удаление «{fname}»...", cfg),
            )

            def _do_delete_printer() -> None:
                try:
                    client = AnycubicCloudClient(token=cfg.token)
                    printer = _resolve_target_printer(client, cfg)
                    client.delete_printer_file(
                        printer.printer_id, filename=fname, source=source, path=path
                    )
                    self._printer_files_path[(int(printer.printer_id), source)] = path
                    client.request_printer_files(printer.printer_id, source=source, path=path)
                    self._emit_state(
                        cfg=cfg,
                        notice=self._tr(
                            f'Deleted "{fname}" from printer.',
                            f"Файл «{fname}» удалён с принтера.",
                            cfg,
                        ),
                    )
                except Exception as exc:
                    self._emit_state(cfg=cfg, error=str(exc))

            self._run_bg(_do_delete_printer)
            return

        if action == "refresh_printers":
            cfg = load_config(path=_CONFIG_FILE)
            self._emit_state(
                cfg=cfg,
                info=self._tr("Refreshing printer status...", "Обновление статуса принтеров...", cfg),
            )
            self._run_bg(
                lambda: self._refresh_printers_sync(
                    cfg, notice=self._tr("Status updated.", "Статус обновлён.", cfg)
                )
            )
            return

        if action == "poll_status":
            cfg = load_config(path=_CONFIG_FILE)
            if not cfg.token:
                return

            def _do_poll() -> None:
                try:
                    client = AnycubicCloudClient(token=cfg.token)
                    printers = client.get_printers_with_live_status()
                    self._printers = [p.to_dict() for p in printers]
                    for item in self._printers:
                        pid = item.get("printer_id")
                        cached_live = self._mqtt_live.get(pid)
                        if not cached_live:
                            continue
                        if item.get("status") in ("idle", "offline"):
                            cached_live.pop("target_nozzle_temp", None)
                            cached_live.pop("target_bed_temp", None)
                            cached_live.pop("current_layer", None)
                            cached_live.pop("total_layers", None)
                        else:
                            if (item.get("current_layer") or 0) > 0:
                                cached_live["current_layer"] = int(item["current_layer"])
                            if (item.get("total_layers") or 0) > 0:
                                cached_live["total_layers"] = int(item["total_layers"])
                        for k, v in cached_live.items():
                            if k == "multi_color_box":
                                if v:
                                    item[k] = merge_multi_color_box(v, item.get("multi_color_box"))
                            elif k == "has_light":
                                if v:
                                    item[k] = True
                            elif k in ("current_layer", "total_layers"):
                                if not (item.get(k) or 0) and v:
                                    item[k] = v
                            elif item.get(k) is None:
                                item[k] = v
                    self._check_status_transitions(cfg)
                    self._updated_at = datetime.datetime.now().strftime("%H:%M:%S")
                    self._emit_state(cfg=cfg)
                except AnycubicError:
                    pass

            self._run_bg(_do_poll)
            return

        if action == "printer_control":
            cfg = load_config(path=_CONFIG_FILE)
            cmd = str(data.get("cmd") or "")
            param = data.get("param")
            if not cfg.token or cmd not in (
                "pause",
                "resume",
                "stop",
                "print_speed",
                "set_nozzle",
                "set_bed",
                "set_fan",
                "set_aux_fan",
                "set_chamber_fan",
                "preheat",
            ):
                return
            self._emit_state(
                cfg=cfg,
                info=self._tr("Sending command to printer...", "Отправка команды принтеру...", cfg),
            )

            def _do_ctrl() -> None:
                try:
                    client = AnycubicCloudClient(token=cfg.token)
                    printer = _resolve_target_printer(client, cfg)
                    pid = printer.printer_id
                    active_proj = 0
                    try:
                        live_pr = client.get_printer_status(pid)
                        if live_pr.status in ("printing", "paused", "downloading"):
                            active_proj = live_pr.project_id or client.get_active_project_id(pid)
                    except AnycubicError:
                        pass
                    is_active_job = active_proj > 0
                    if cmd == "pause":
                        client.pause_print(printer_id=pid, project_id=active_proj)
                        msg = self._tr(f"Pause sent to {printer.name}.", f"Пауза отправлена на {printer.name}.", cfg)
                    elif cmd == "resume":
                        client.resume_print(printer_id=pid, project_id=active_proj)
                        msg = self._tr(f"Print resumed on {printer.name}.", f"Печать продолжена на {printer.name}.", cfg)
                    elif cmd == "stop":
                        client.stop_print(printer_id=pid, project_id=active_proj)
                        msg = self._tr(f"Print stopped on {printer.name}.", f"Печать остановлена на {printer.name}.", cfg)
                    elif cmd == "set_nozzle":
                        temp = max(0, min(300, int(str(param))))
                        if is_active_job:
                            client.update_print_settings(printer_id=pid, project_id=active_proj, settings={"target_nozzle_temp": temp})
                        else:
                            client.set_temperature(printer_id=pid, target_nozzle_temp=temp)
                        msg = self._tr(f"Nozzle target set to {temp} °C on {printer.name}.", f"Целевая температура сопла {temp} °C отправлена на {printer.name}.", cfg)
                    elif cmd == "set_bed":
                        temp = max(0, min(120, int(str(param))))
                        if is_active_job:
                            client.update_print_settings(printer_id=pid, project_id=active_proj, settings={"target_hotbed_temp": temp})
                        else:
                            client.set_temperature(printer_id=pid, target_hotbed_temp=temp)
                        msg = self._tr(f"Bed target set to {temp} °C on {printer.name}.", f"Целевая температура стола {temp} °C отправлена на {printer.name}.", cfg)
                    elif cmd == "set_fan":
                        pct = max(0, min(100, int(str(param))))
                        if is_active_job:
                            client.update_print_settings(printer_id=pid, project_id=active_proj, settings={"fan_speed_pct": pct})
                        else:
                            client.set_fan_speed(printer_id=pid, fan_speed_pct=pct)
                        msg = self._tr(f"Fan speed set to {pct}% on {printer.name}.", f"Обдув {pct}% отправлен на {printer.name}.", cfg)
                    elif cmd == "set_aux_fan":
                        pct = max(0, min(100, int(str(param))))
                        client.set_aux_fan_speed(printer_id=pid, fan_speed_pct=pct)
                        msg = self._tr(f"Aux fan set to {pct}% on {printer.name}.", f"Доп. обдув {pct}% отправлен на {printer.name}.", cfg)
                    elif cmd == "set_chamber_fan":
                        pct = max(0, min(100, int(str(param))))
                        client.set_chamber_fan_speed(printer_id=pid, fan_speed_pct=pct)
                        msg = self._tr(f"Chamber fan set to {pct}% on {printer.name}.", f"Вытяжка {pct}% отправлена на {printer.name}.", cfg)
                    elif cmd == "preheat":
                        n_temp = max(0, min(300, int(data.get("nozzle") or 0)))
                        b_temp = max(0, min(120, int(data.get("bed") or 0)))
                        client.preheat_printer(printer_id=pid, nozzle_temp=n_temp, bed_temp=b_temp, active_project_id=active_proj)
                        if n_temp == 0 and b_temp == 0:
                            msg = self._tr(f"Cooldown sent to {printer.name}.", f"Охлаждение отправлено на {printer.name}.", cfg)
                        else:
                            msg = self._tr(f"Preheat {n_temp}°C / {b_temp}°C sent to {printer.name}.", f"Предпрогрев {n_temp}°C / {b_temp}°C отправлен на {printer.name}.", cfg)
                    else:
                        speed_mode = max(1, min(3, int(str(param))))
                        client.update_print_settings(
                            printer_id=pid, project_id=active_proj, settings={"print_speed_mode": speed_mode}
                        )
                        msg = self._tr(f"Print speed updated on {printer.name}.", f"Скорость печати обновлена на {printer.name}.", cfg)
                    self._refresh_printers_sync(cfg, notice=msg)
                except AnycubicError as exc:
                    self._emit_state(cfg=cfg, error=str(exc))

            self._run_bg(_do_ctrl)
            return

        if action == "camera_open":
            cfg = load_config(path=_CONFIG_FILE)
            if not cfg.token:
                self.post_message(
                    {
                        "type": "camera_error",
                        "error": self._tr("Please sign in to Anycubic Cloud first.", "Сначала войдите в Anycubic Cloud.", cfg),
                    }
                )
                return

            def _do_cam_open() -> None:
                try:
                    client = AnycubicCloudClient(token=cfg.token)
                    printer = _resolve_target_printer(client, cfg)
                    session = open_camera_session(client, printer.printer_id)
                    self.post_message({"type": "camera_session", "session": session})
                except AnycubicError as exc:
                    self.post_message({"type": "camera_error", "error": str(exc)})
                except Exception as exc:
                    self.post_message(
                        {
                            "type": "camera_error",
                            "error": self._tr(f"Camera error: {exc}", f"Ошибка камеры: {exc}", cfg),
                        }
                    )

            self._run_bg(_do_cam_open)
            return

        if action == "camera_close":
            cfg = load_config(path=_CONFIG_FILE)
            if not cfg.token:
                return

            def _do_cam_close() -> None:
                try:
                    client = AnycubicCloudClient(token=cfg.token)
                    printer = _resolve_target_printer(client, cfg)
                    close_camera_session(client, printer.printer_id)
                except Exception:
                    pass

            self._run_bg(_do_cam_close)
            return

        if action == "save_camera_transform":
            cfg = load_config(path=_CONFIG_FILE)
            tf = data.get("transform")
            if cfg.printer_id is not None and isinstance(tf, dict):
                cfg.camera_transforms[str(cfg.printer_id)] = {
                    "angle": float(tf.get("angle") or 0.0),
                    "base_rot": int(tf.get("base_rot") or 0) % 360,
                    "flip_h": bool(tf.get("flip_h", False)),
                    "flip_v": bool(tf.get("flip_v", False)),
                }
                save_config(cfg, path=_CONFIG_FILE)
            return

        if action == "browse_timelapse_dir":
            def _do_pick() -> None:
                try:
                    picked = pick_folder_dialog(extra_search_dirs=[_PLUGIN_DIR])
                    if picked:
                        cfg = load_config(path=_CONFIG_FILE)
                        cfg.timelapse_dir = picked
                        save_config(cfg, path=_CONFIG_FILE)
                        self._emit_state(
                            cfg=cfg,
                            notice=self._tr(f"Timelapse folder: {picked}", f"Папка таймлапсов: {picked}", cfg),
                        )
                except Exception as exc:
                    self._emit_state(
                        error=self._tr(f"Failed to open folder picker: {exc}", f"Не удалось открыть проводник: {exc}")
                    )

            self._run_bg(_do_pick)
            return

        if action == "set_timelapse_auto":
            cfg = load_config(path=_CONFIG_FILE)
            cfg.timelapse_auto = bool(data.get("enabled", False))
            save_config(cfg, path=_CONFIG_FILE)
            self._emit_state(
                cfg=cfg,
                notice=self._tr(
                    "Timelapse auto-start & auto-save enabled.",
                    "Автозапуск и автосохранение таймлапса включены.",
                    cfg,
                )
                if cfg.timelapse_auto
                else self._tr(
                    "Timelapse auto-start disabled.",
                    "Автозапуск таймлапса выключен.",
                    cfg,
                ),
            )
            return

        if action == "set_timelapse_dir":
            cfg = load_config(path=_CONFIG_FILE)
            raw_path = str(data.get("path") or "").strip()
            cfg.timelapse_dir = raw_path
            save_config(cfg, path=_CONFIG_FILE)
            shown = str(Path(raw_path).expanduser()) if raw_path else str(_TIMELAPSE_DIR)
            self._emit_state(
                cfg=cfg,
                notice=self._tr(f"Timelapse folder: {shown}", f"Папка таймлапсов: {shown}", cfg),
            )
            return

        if action == "set_button_actions":
            cfg = load_config(path=_CONFIG_FILE)
            ppa = str(data.get("print_plate_action") or "print").strip()
            sa = str(data.get("send_action") or "upload_only").strip()
            if ppa in ("print", "upload_only"):
                cfg.print_plate_action = ppa
            if sa in ("upload_only", "print"):
                cfg.send_action = sa
            if "keep_file_on_print" in data:
                cfg.keep_file_on_print = bool(data.get("keep_file_on_print"))
            save_config(cfg, path=_CONFIG_FILE)
            self._emit_state(
                cfg=cfg,
                notice=self._tr(
                    "Button actions saved.",
                    "Настройки кнопок сохранены.",
                    cfg,
                ),
            )
            return

        if action == "open_timelapse_dir":
            cfg = load_config(path=_CONFIG_FILE)
            target_dir = (
                Path(cfg.timelapse_dir).expanduser()
                if cfg.timelapse_dir
                else _TIMELAPSE_DIR
            )
            try:
                if not target_dir.exists():
                    target_dir.mkdir(parents=True, exist_ok=True)
                webbrowser.open(target_dir.resolve().as_uri())
            except Exception as exc:
                self._emit_state(
                    cfg=cfg,
                    error=self._tr(
                        f"Failed to open folder: {exc}",
                        f"Не удалось открыть папку: {exc}",
                        cfg,
                    ),
                )
            return

        if action == "open_update_page":
            try:
                webbrowser.open(_ORCACLOUD_PLUGIN_URL)
            except Exception:
                pass
            return

        if action == "set_check_updates":
            cfg = load_config(path=_CONFIG_FILE)
            cfg.check_updates = bool(data.get("check_updates", True))
            save_config(cfg, path=_CONFIG_FILE)
            if not cfg.check_updates:
                self._update_available = ""
                self._emit_state(
                    cfg=cfg,
                    notice=self._tr("Update notifications disabled.", "Уведомления об обновлениях отключены.", cfg),
                )
            else:
                self._update_checked_at = 0.0
                self._emit_state(
                    cfg=cfg,
                    notice=self._tr("Update notifications enabled.", "Уведомления об обновлениях включены.", cfg),
                )
                self._check_updates_bg(cfg)
            return

        if action == "set_language":
            lang = str(data.get("language") or "auto").lower()
            if lang in ("auto", "en", "ru"):
                cfg = load_config(path=_CONFIG_FILE)
                cfg.language = lang
                save_config(cfg, path=_CONFIG_FILE)
                self._emit_state(cfg=cfg)
            return

        if action == "save_timelapse":
            ext = "mp4" if str(data.get("ext") or "mp4").lower() == "mp4" else "webm"
            frames = int(data.get("frames") or 0)
            b64 = str(data.get("data_b64") or "")
            if not b64:
                return
            cfg = load_config(path=_CONFIG_FILE)
            target_dir = (
                Path(cfg.timelapse_dir).expanduser()
                if cfg.timelapse_dir
                else _TIMELAPSE_DIR
            )
            try:
                video_bytes = _decode_validated_video(b64, ext)
                if not target_dir.exists():
                    target_dir.mkdir(parents=True, exist_ok=True)
                ts = datetime.datetime.now().strftime("%Y%m%d_%H%M%S")
                out_name = f"timelapse_{ts}.mp4" if ext == "mp4" else f"timelapse_{ts}.webm"
                out_path = target_dir / out_name
                with open(out_path, "wb") as fp:
                    fp.write(video_bytes)
                self.post_message(
                    {
                        "type": "timelapse_saved",
                        "text": f"Timelapse saved ({frames} frames): {out_path}",
                    }
                )
            except Exception as exc:
                self.post_message(
                    {
                        "type": "timelapse_saved",
                        "text": f"Failed to save timelapse to {target_dir}: {exc}",
                    }
                )
            return

        if action == "select_printer":
            cfg = load_config(path=_CONFIG_FILE)
            pid = data.get("printer_id")
            if pid is not None:
                cfg.printer_id = int(pid)
                cfg.printer_name = str(data.get("printer_name") or "")
                save_config(cfg, path=_CONFIG_FILE)
                pname = cfg.printer_name or cfg.printer_id
                self._emit_state(
                    cfg=cfg,
                    notice=self._tr(f"Selected printer: {pname}", f"Выбран принтер: {pname}", cfg),
                )
            return

        if action == "ace_dry_start":
            cfg = load_config(path=_CONFIG_FILE)
            if not cfg.token:
                return
            temp = max(35, min(70, int(data.get("temp") or 45)))
            dur = max(30, min(1440, int(data.get("duration_min") or 240)))
            raw_box_id = data.get("box_id")
            is_all = raw_box_id in ("all", -1, "-1")
            self._emit_state(cfg=cfg, info=self._tr("Starting ACE Pro drying...", "Запуск сушки ACE Pro...", cfg))

            def _do_dry_start() -> None:
                try:
                    client = AnycubicCloudClient(token=cfg.token)
                    printer = _resolve_target_printer(client, cfg)
                    boxes = list(printer.multi_color_box or [])
                    dryable_boxes = [
                        (bi, b)
                        for bi, b in enumerate(boxes)
                        if int(b.get("id") if b.get("id") is not None else bi) >= 0
                    ]
                    if not dryable_boxes:
                        self._emit_state(
                            cfg=cfg,
                            error=self._tr(
                                "Filament drying requires an ACE Pro unit.",
                                "Сушка филамента доступна только для ACE Pro.",
                                cfg,
                            ),
                        )
                        return
                    if is_all:
                        for bi, b in dryable_boxes:
                            bid = int(b.get("id") if b.get("id") is not None else bi)
                            mid = int(b["model_id"]) if b.get("model_id") is not None else None
                            client.start_ace_drying(printer.printer_id, temp=temp, duration_min=dur, box_id=bid, model_id=mid)
                        n_msg = self._tr(
                            f"ACE Pro drying started on all {len(dryable_boxes)} units ({temp}°C, {dur} min).",
                            f"Сушка запущена на всех {len(dryable_boxes)} ACE Pro ({temp}°C, {dur} мин).",
                            cfg,
                        )
                    else:
                        target_bid = max(0, int(raw_box_id or 0))
                        model_id = None
                        for bi, b in dryable_boxes:
                            bid = int(b.get("id") if b.get("id") is not None else bi)
                            if bid == target_bid and b.get("model_id") is not None:
                                model_id = int(b["model_id"])
                                break
                        client.start_ace_drying(printer.printer_id, temp=temp, duration_min=dur, box_id=target_bid, model_id=model_id)
                        n_msg = self._tr(
                            f"ACE Pro drying started ({temp}°C, {dur} min).",
                            f"Сушка ACE Pro запущена ({temp}°C, {dur} мин).",
                            cfg,
                        )
                    self._refresh_printers_sync(cfg, notice=n_msg)
                except AnycubicError as exc:
                    self._emit_state(cfg=cfg, error=str(exc))

            self._run_bg(_do_dry_start)
            return

        if action == "ace_dry_stop":
            cfg = load_config(path=_CONFIG_FILE)
            if not cfg.token:
                return
            raw_box_id = data.get("box_id")
            is_all = raw_box_id in ("all", -1, "-1")
            self._emit_state(cfg=cfg, info=self._tr("Stopping ACE Pro drying...", "Остановка сушки ACE Pro...", cfg))

            def _do_dry_stop() -> None:
                try:
                    client = AnycubicCloudClient(token=cfg.token)
                    printer = _resolve_target_printer(client, cfg)
                    boxes = list(printer.multi_color_box or [])
                    dryable_boxes = [
                        (bi, b)
                        for bi, b in enumerate(boxes)
                        if int(b.get("id") if b.get("id") is not None else bi) >= 0
                    ]
                    if not dryable_boxes:
                        self._emit_state(
                            cfg=cfg,
                            error=self._tr(
                                "Filament drying requires an ACE Pro unit.",
                                "Сушка филамента доступна только для ACE Pro.",
                                cfg,
                            ),
                        )
                        return
                    if is_all:
                        for bi, b in dryable_boxes:
                            bid = int(b.get("id") if b.get("id") is not None else bi)
                            client.stop_ace_drying(printer.printer_id, box_id=bid)
                        n_msg = self._tr(
                            f"ACE Pro drying stopped on all {len(dryable_boxes)} units.",
                            f"Сушка остановлена на всех {len(dryable_boxes)} ACE Pro.",
                            cfg,
                        )
                    else:
                        client.stop_ace_drying(printer.printer_id, box_id=max(0, int(raw_box_id or 0)))
                        n_msg = self._tr("ACE Pro drying stopped.", "Сушка ACE Pro остановлена.", cfg)
                    self._refresh_printers_sync(cfg, notice=n_msg)
                except AnycubicError as exc:
                    self._emit_state(cfg=cfg, error=str(exc))

            self._run_bg(_do_dry_stop)
            return

        if action == "toggle_light":
            cfg = load_config(path=_CONFIG_FILE)
            if not cfg.token:
                return

            def _do_light() -> None:
                try:
                    client = AnycubicCloudClient(token=cfg.token)
                    printer = _resolve_target_printer(client, cfg)
                    cur_on = False
                    ltype = printer.light_type if printer.light_type is not None else (2 if 41 in (printer.type_function_ids or []) else 1)
                    for item in self._printers:
                        if item.get("printer_id") == printer.printer_id:
                            if item.get("light_on") is not None:
                                cur_on = bool(item["light_on"])
                            if item.get("light_type") is not None:
                                ltype = int(item["light_type"])
                            break
                    new_on = not cur_on
                    client.set_light(printer.printer_id, on=new_on, light_type=ltype)
                    live = self._mqtt_live.setdefault(printer.printer_id, {})
                    live["light_on"] = new_on
                    live["light_type"] = ltype
                    live["has_light"] = True
                    for item in self._printers:
                        if item.get("printer_id") == printer.printer_id:
                            item["light_on"] = new_on
                            item["light_type"] = ltype
                            item["has_light"] = True
                            break
                    self._emit_state(
                        cfg=cfg,
                        notice=self._tr("LED light turned on.", "Подсветка включена.", cfg)
                        if new_on
                        else self._tr("LED light turned off.", "Подсветка выключена.", cfg),
                    )
                except AnycubicError as exc:
                    self._emit_state(cfg=cfg, error=str(exc))

            self._run_bg(_do_light)
            return

        if action == "set_task_settings":
            cfg = load_config(path=_CONFIG_FILE)
            cfg.task_auto_leveling = bool(data.get("task_auto_leveling", False))
            cfg.task_ai_detect = bool(data.get("task_ai_detect", False))
            cfg.task_flow_calibration = bool(data.get("task_flow_calibration", False))
            cfg.task_vibration_comp = bool(data.get("task_vibration_comp", False))
            cfg.task_camera_timelapse = bool(data.get("task_camera_timelapse", False))
            cfg.ace_auto_map = bool(data.get("ace_auto_map", True))
            save_config(cfg, path=_CONFIG_FILE)
            self._emit_state(
                cfg=cfg,
                notice=self._tr("Print start options saved.", "Опции старта печати сохранены.", cfg),
            )
            return

        if action == "refresh_history":
            cfg = load_config(path=_CONFIG_FILE)
            if not cfg.token:
                self.post_message({"type": "print_history", "items": []})
                return

            def _do_history() -> None:
                try:
                    client = AnycubicCloudClient(token=cfg.token)
                    items = client.get_print_history(limit=30)
                    self.post_message({"type": "print_history", "items": items})
                except AnycubicError as exc:
                    self.post_message({"type": "print_history", "items": []})
                    self._emit_state(cfg=cfg, error=str(exc))

            self._run_bg(_do_history)
            return

        if action == "set_sound_on_finish":
            cfg = load_config(path=_CONFIG_FILE)
            cfg.sound_on_finish = bool(data.get("enabled", True))
            save_config(cfg, path=_CONFIG_FILE)
            self._emit_state(cfg=cfg)
            return

        if action == "save_snapshot":
            b64 = str(data.get("data_b64") or "")
            if not b64:
                return
            cfg = load_config(path=_CONFIG_FILE)
            target_dir = (
                Path(cfg.timelapse_dir).expanduser()
                if cfg.timelapse_dir
                else _TIMELAPSE_DIR
            )
            try:
                png_bytes = _decode_validated_png(b64)
                if not target_dir.exists():
                    target_dir.mkdir(parents=True, exist_ok=True)
                ts = datetime.datetime.now().strftime("%Y%m%d_%H%M%S")
                out_path = target_dir / f"snapshot_{ts}.png"
                with open(out_path, "wb") as fp:
                    fp.write(png_bytes)
                self.post_message(
                    {
                        "type": "snapshot_saved",
                        "text": self._tr(
                            f"Snapshot saved: {out_path}",
                            f"Снимок сохранён: {out_path}",
                            cfg,
                        ),
                    }
                )
            except Exception as exc:
                self._emit_state(
                    cfg=cfg,
                    error=self._tr(
                        f"Failed to save snapshot: {exc}",
                        f"Не удалось сохранить снимок: {exc}",
                        cfg,
                    ),
                )
            return

        if action == "save_preheat_presets":
            cfg = load_config(path=_CONFIG_FILE)
            cfg.preheat_presets = validate_preheat_presets(data.get("presets"))
            save_config(cfg, path=_CONFIG_FILE)
            self._emit_state(
                cfg=cfg,
                notice=self._tr("Preheat presets saved.", "Пресеты предпрогрева сохранены.", cfg),
            )
            return

        if action == "save_maintenance_items":
            cfg = load_config(path=_CONFIG_FILE)
            cfg.maintenance_items = validate_maintenance_items(data.get("items"))
            save_config(cfg, path=_CONFIG_FILE)
            self._emit_state(
                cfg=cfg,
                notice=self._tr("Maintenance reminders updated.", "Напоминания о ТО обновлены.", cfg),
            )
            return

        if action == "tg_snapshot_reply":
            req_id = str(data.get("req_id") or "")
            ok = bool(data.get("ok"))
            reason = str(data.get("reason") or "")
            png_bytes: Optional[bytes] = None
            if ok and data.get("data_b64"):
                try:
                    png_bytes = _decode_validated_image(str(data.get("data_b64")))
                except Exception:
                    png_bytes = None
                    reason = "invalid_image"
            with self._tg_lock:
                self._tg_snap_results[req_id] = (png_bytes, reason)
                ev = self._tg_snap_events.get(req_id)
                if ev is not None:
                    ev.set()
            return

        if action == "tg_clip_reply":
            req_id = str(data.get("req_id") or "")
            ok = bool(data.get("ok"))
            ext = "mp4" if str(data.get("ext") or "mp4").lower() == "mp4" else "webm"
            reason = str(data.get("reason") or "")
            vid_bytes: Optional[bytes] = None
            if ok and data.get("data_b64"):
                try:
                    vid_bytes = _decode_validated_video(str(data.get("data_b64")), ext)
                except Exception:
                    vid_bytes = None
                    reason = "invalid_video"
            with self._tg_lock:
                self._tg_clip_results[req_id] = (vid_bytes, ext, reason)
                ev = self._tg_clip_events.get(req_id)
                if ev is not None:
                    ev.set()
            return

        if action == "save_notifications":
            cfg = load_config(path=_CONFIG_FILE)
            cfg.notify_browser = bool(data.get("notify_browser", False))
            cfg.notify_on_finish = bool(data.get("notify_on_finish", True))
            cfg.notify_on_pause = bool(data.get("notify_on_pause", True))
            cfg.notify_on_error = bool(data.get("notify_on_error", True))
            cfg.notify_telegram_chat_id = str(data.get("notify_telegram_chat_id") or "").strip()
            cfg.telegram_bot_enabled = bool(data.get("telegram_bot_enabled", False))
            cfg.telegram_snap_auto_open = bool(data.get("telegram_snap_auto_open", True))
            if "notify_telegram_token" in data:
                cfg.notify_telegram_token = str(data.get("notify_telegram_token") or "").strip()
            if "notify_discord_webhook" in data:
                cfg.notify_discord_webhook = str(data.get("notify_discord_webhook") or "").strip()
            save_config(cfg, path=_CONFIG_FILE)
            try:
                self._tg_bot.start_or_sync(cfg)
            except Exception:
                pass
            self._emit_state(
                cfg=cfg,
                notice=self._tr("Notification settings saved.", "Настройки уведомлений сохранены.", cfg),
            )
            return

        if action == "test_notifications":
            cfg = load_config(path=_CONFIG_FILE)

            def _do_test_notify() -> None:
                results = dispatch_print_notification(cfg, "test", cfg.printer_name or "OrcaCubic")
                if not results:
                    self._emit_state(
                        cfg=cfg,
                        info=self._tr(
                            "No Telegram/Discord channels configured yet.",
                            "Каналы Telegram/Discord ещё не настроены.",
                            cfg,
                        ),
                    )
                    return
                parts = [f"{ch}: {'OK' if ok else msg}" for ch, ok, msg in results]
                all_ok = all(ok for _, ok, _ in results)
                summary = " · ".join(parts)
                if all_ok:
                    self._emit_state(cfg=cfg, notice=summary)
                else:
                    self._emit_state(cfg=cfg, error=summary)

            self._run_bg(_do_test_notify)
            return

        if action == "set_ace_slot":
            cfg = load_config(path=_CONFIG_FILE)
            if not cfg.token:
                return
            box_id = int(data["box_id"]) if data.get("box_id") is not None else 0
            slot_id = int(data["slot_id"]) if data.get("slot_id") is not None else 0
            mat = str(data.get("material_type") or "PLA").strip() or "PLA"
            raw_rgb = data.get("color_rgb")
            rgb = [int(c) for c in raw_rgb[:3]] if isinstance(raw_rgb, list) and len(raw_rgb) >= 3 else [0, 184, 148]
            self._emit_state(cfg=cfg, info=self._tr("Updating ACE Pro slot...", "Обновление слота ACE Pro...", cfg))

            def _do_ace_slot() -> None:
                try:
                    client = AnycubicCloudClient(token=cfg.token)
                    printer = _resolve_target_printer(client, cfg)
                    client.set_ace_slot(
                        printer.printer_id,
                        box_id=box_id,
                        slot_id=slot_id,
                        material_type=mat,
                        color_rgb=rgb,
                    )
                    disp_slot = (slot_id + 1) if box_id < 0 else (box_id * 4 + slot_id + 1)
                    self._refresh_printers_sync(
                        cfg,
                        notice=self._tr(
                            f"ACE Pro slot #{disp_slot} updated ({mat}).",
                            f"Слот ACE Pro #{disp_slot} обновлён ({mat}).",
                            cfg,
                        ),
                    )
                except AnycubicError as exc:
                    self._emit_state(cfg=cfg, error=str(exc))

            self._run_bg(_do_ace_slot)
            return

        if action == "set_mode":
            mode = str(data.get("mode") or "print")
            if mode in ("print", "upload_only"):
                cfg = load_config(path=_CONFIG_FILE)
                cfg.default_mode = mode
                save_config(cfg, path=_CONFIG_FILE)
                label = (
                    self._tr("Upload & print via cloud", "Отправить на печать через облако", cfg)
                    if mode == "print"
                    else self._tr("Upload to cloud only", "Только загрузить в облако", cfg)
                )
                self._emit_state(
                    cfg=cfg,
                    notice=self._tr(f"Mode updated: {label}", f"Режим обновлён: {label}", cfg),
                )
            return


@orca.plugin
class OrcaCubicPlugin(orca.base):
    """Main OrcaSlicer 2.5+ plugin entrypoint."""

    def register_capabilities(self) -> None:
        process_grants = get_required_process_grants(
            extra_search_dirs=[_PLUGIN_ROOT, _PLUGIN_DIR]
        )

        orca_data_dir = _PLUGIN_ROOT.parent.parent
        temp_dir = Path(tempfile.gettempdir())
        temp_dir_resolved = temp_dir.resolve()
        fs_read_grants = [
            str(_PLUGIN_ROOT / "*"),
            str(_PLUGIN_DIR / "*"),
            str(orca_data_dir / "*"),
            str(temp_dir / "*"),
        ]
        if temp_dir_resolved != temp_dir:
            fs_read_grants.append(str(temp_dir_resolved / "*"))
        fs_rw_grants = [str(_DATA_DIR / "*")]

        orca.request_permissions(
            fs_read=fs_read_grants,
            fs_readwrite=fs_rw_grants,
            network_http=[
                "https://cloud-universe.anycubic.com",
                "https://workbentch.s3.us-east-2.amazonaws.com",
                "https://workbentch.s3.eu-central-1.amazonaws.com",
                "https://workbentch.s3.us-west-2.amazonaws.com",
                "https://workbentch.s3.ap-southeast-1.amazonaws.com",
                "https://cdn.anycubic-cloud.anycubic.com",
                "https://kinesisvideo.eu-central-1.amazonaws.com",
                "https://kinesisvideo.us-east-2.amazonaws.com",
                "https://kinesisvideo.us-east-1.amazonaws.com",
                "https://kinesisvideo.us-west-2.amazonaws.com",
                "https://kinesisvideo.ap-southeast-1.amazonaws.com",
                "https://api.telegram.org",
                "https://discord.com",
                "https://discordapp.com",
            ],
            network_socket=[
                "127.0.0.1",
                "mqtt-universe.anycubic.com",
                "172.65.173.145",
            ],
            process=process_grants,
            threading=True,
        )
        orca.register_capability(AnycubicPrinterAgent)
        orca.register_capability(AnycubicCloudPage)
