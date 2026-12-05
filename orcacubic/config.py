"""Local configuration storage and Anycubic Slicer Next fallback reader."""

from __future__ import annotations

import json
import os
from dataclasses import asdict, dataclass, field
from pathlib import Path
from typing import Any, Dict, Optional, Tuple

def _default_config_path() -> Path:
    override = os.environ.get("ORCACUBIC_CONFIG_PATH", "").strip()
    if override:
        return Path(override)
    pkg_parent = Path(__file__).resolve().parent.parent
    if "orca_plugins" in pkg_parent.parts:
        return pkg_parent / "data" / "config.json"
    return Path.home() / ".config" / "orcacubic" / "config.json"


DEFAULT_CONFIG_PATH = _default_config_path()
DEFAULT_CONFIG_DIR = DEFAULT_CONFIG_PATH.parent
ANYCUBIC_SLICER_NEXT_CONF = (
    Path.home()
    / "Library"
    / "Application Support"
    / "AnycubicSlicerNext"
    / "AnycubicSlicerNext.conf"
)


@dataclass
class OrcaCubicConfig:
    token: str = ""
    user_email: str = ""
    printer_id: Optional[int] = None
    printer_name: str = ""
    default_mode: str = "print"  # "print" | "upload_only"
    print_plate_action: str = "print"  # "print" | "upload_only"
    send_action: str = "upload_only"  # "upload_only" | "print"
    keep_file_on_print: bool = False
    camera_transforms: Dict[str, Dict[str, Any]] = field(default_factory=dict)
    timelapse_dir: str = ""
    timelapse_auto: bool = False
    language: str = "auto"  # "auto" | "en" | "ru"
    task_auto_leveling: bool = False
    task_ai_detect: bool = False
    task_flow_calibration: bool = False
    task_vibration_comp: bool = False
    task_camera_timelapse: bool = False
    ace_auto_map: bool = True
    check_updates: bool = True
    sound_on_finish: bool = True

    def sanitized_dict(self) -> dict:
        """Return config dict safe for UI/logging (never exposes full token)."""
        return {
            "has_token": bool(self.token),
            "token_preview": mask_token(self.token),
            "printer_id": self.printer_id,
            "printer_name": self.printer_name,
            "default_mode": self.default_mode,
            "print_plate_action": self.print_plate_action,
            "send_action": self.send_action,
            "keep_file_on_print": self.keep_file_on_print,
            "camera_transforms": self.camera_transforms,
            "timelapse_dir": self.timelapse_dir,
            "timelapse_auto": self.timelapse_auto,
            "language": self.language,
            "task_auto_leveling": self.task_auto_leveling,
            "task_ai_detect": self.task_ai_detect,
            "task_flow_calibration": self.task_flow_calibration,
            "task_vibration_comp": self.task_vibration_comp,
            "task_camera_timelapse": self.task_camera_timelapse,
            "ace_auto_map": self.ace_auto_map,
            "check_updates": self.check_updates,
            "sound_on_finish": self.sound_on_finish,
        }


def mask_token(token: str) -> str:
    if not token:
        return ""
    if len(token) <= 10:
        return "***"
    return f"{token[:4]}…{token[-4:]}"


def load_config(path: Path = DEFAULT_CONFIG_PATH) -> OrcaCubicConfig:
    """Load saved config; environment variable ANYCUBIC_TOKEN overrides saved token."""
    cfg = OrcaCubicConfig()
    if path.exists():
        try:
            raw = json.loads(path.read_text(encoding="utf-8"))
            cfg.token = str(raw.get("token", "") or "").strip()
            cfg.user_email = str(raw.get("user_email", "") or "").strip()
            pid = raw.get("printer_id")
            cfg.printer_id = int(pid) if pid is not None else None
            cfg.printer_name = str(raw.get("printer_name", "") or "")
            mode = str(raw.get("default_mode", "print") or "print")
            cfg.default_mode = mode if mode in ("print", "upload_only") else "print"
            ppa = str(raw.get("print_plate_action", "print") or "print")
            cfg.print_plate_action = ppa if ppa in ("print", "upload_only") else "print"
            sa = str(raw.get("send_action", "upload_only") or "upload_only")
            cfg.send_action = sa if sa in ("upload_only", "print") else "upload_only"
            cfg.keep_file_on_print = bool(raw.get("keep_file_on_print", False))
            ct = raw.get("camera_transforms")
            if isinstance(ct, dict):
                cfg.camera_transforms = ct
            cfg.timelapse_dir = str(raw.get("timelapse_dir", "") or "").strip()
            cfg.timelapse_auto = bool(raw.get("timelapse_auto", False))
            lang = str(raw.get("language", "auto") or "auto").lower()
            cfg.language = lang if lang in ("auto", "en", "ru") else "auto"
            cfg.task_auto_leveling = bool(raw.get("task_auto_leveling", False))
            cfg.task_ai_detect = bool(raw.get("task_ai_detect", False))
            cfg.task_flow_calibration = bool(raw.get("task_flow_calibration", False))
            cfg.task_vibration_comp = bool(raw.get("task_vibration_comp", False))
            cfg.task_camera_timelapse = bool(raw.get("task_camera_timelapse", False))
            cfg.ace_auto_map = bool(raw.get("ace_auto_map", True))
            cfg.sound_on_finish = bool(raw.get("sound_on_finish", True))
            cfg.check_updates = bool(raw.get("check_updates", True))
        except (OSError, ValueError, TypeError):
            pass

    env_token = os.environ.get("ANYCUBIC_TOKEN", "").strip()
    if env_token:
        cfg.token = env_token

    return cfg


def save_config(cfg: OrcaCubicConfig, path: Path = DEFAULT_CONFIG_PATH) -> None:
    """Persist config with restrictive file permissions (0600)."""
    if not path.parent.exists():
        path.parent.mkdir(parents=True, exist_ok=True)
    payload = json.dumps(asdict(cfg), ensure_ascii=False, indent=2)
    path.write_text(payload, encoding="utf-8")
    try:
        os.chmod(path, 0o600)
    except OSError:
        pass


def try_read_slicer_next_token(
    conf_path: Path = ANYCUBIC_SLICER_NEXT_CONF,
) -> Tuple[Optional[str], str]:
    """Best-effort reader for legacy unencrypted AnycubicSlicerNext.conf.

    Returns (token_or_none, status_message).
    """
    if not conf_path.exists():
        return None, "Anycubic Slicer Next config not found."

    try:
        data = json.loads(conf_path.read_text(encoding="utf-8"))
    except (OSError, ValueError):
        return None, "Failed to read AnycubicSlicerNext.conf."

    cloud = data.get("anycubic_cloud")
    if not isinstance(cloud, dict):
        return None, "Section anycubic_cloud is missing in AnycubicSlicerNext.conf."

    plain_token = cloud.get("access_token") or cloud.get("token")
    if isinstance(plain_token, str) and plain_token.strip():
        return plain_token.strip(), "Token found in AnycubicSlicerNext.conf."

    # Modern Anycubic Slicer Next encrypts keys/values with AES (base64 keys ending in '==')
    if any(isinstance(k, str) and k.endswith("==") for k in cloud.keys()):
        return (
            None,
            "Anycubic Slicer Next encrypts the token in AnycubicSlicerNext.conf. "
            "Use the 'Sign in to Anycubic Cloud' button or paste XX-Token manually.",
        )

    return None, "Token not found in AnycubicSlicerNext.conf."
