"""Local configuration storage and Anycubic Slicer Next fallback reader."""

from __future__ import annotations

import json
import os
from dataclasses import asdict, dataclass, field
from pathlib import Path
from typing import Any, Dict, List, Optional, Tuple

DEFAULT_PREHEAT_PRESETS: List[Dict[str, Any]] = [
    {"name": "PLA", "nozzle": 200, "bed": 60},
    {"name": "PETG", "nozzle": 235, "bed": 75},
    {"name": "ABS", "nozzle": 250, "bed": 100},
]

DEFAULT_MAINTENANCE_ITEMS: List[Dict[str, Any]] = [
    {"id": "lubricate", "name": "Axis Lubrication", "interval_h": 100, "last_reset_h": 0.0},
    {"id": "nozzle", "name": "Nozzle Check", "interval_h": 250, "last_reset_h": 0.0},
]


def validate_preheat_presets(raw: Any) -> List[Dict[str, Any]]:
    """Validate and clamp custom preheat presets (max 12, nozzle 0..320, bed 0..120)."""
    if not isinstance(raw, list):
        return [dict(p) for p in DEFAULT_PREHEAT_PRESETS]
    cleaned: List[Dict[str, Any]] = []
    for item in raw:
        if len(cleaned) >= 12:
            break
        if not isinstance(item, dict):
            continue
        name = str(item.get("name") or "").strip()[:20]
        if not name:
            continue
        try:
            nozzle = max(0, min(320, int(float(item.get("nozzle", 0)))))
        except (ValueError, TypeError):
            nozzle = 0
        try:
            bed = max(0, min(120, int(float(item.get("bed", 0)))))
        except (ValueError, TypeError):
            bed = 0
        cleaned.append({"name": name, "nozzle": nozzle, "bed": bed})
    return cleaned


def validate_maintenance_items(raw: Any) -> List[Dict[str, Any]]:
    """Validate maintenance reminder items (max 10, interval_h >= 1, last_reset_h >= 0)."""
    if not isinstance(raw, list):
        return [dict(m) for m in DEFAULT_MAINTENANCE_ITEMS]
    cleaned: List[Dict[str, Any]] = []
    seen_ids: set[str] = set()
    for idx, item in enumerate(raw):
        if len(cleaned) >= 10:
            break
        if not isinstance(item, dict):
            continue
        name = str(item.get("name") or "").strip()[:40]
        if not name:
            continue
        raw_id = str(item.get("id") or "").strip()[:32]
        item_id = raw_id if raw_id and raw_id not in seen_ids else f"maint_{idx + 1}"
        while item_id in seen_ids:
            item_id = f"{item_id}_x"
        seen_ids.add(item_id)
        try:
            interval_h = max(1, int(float(item.get("interval_h", 100))))
        except (ValueError, TypeError):
            interval_h = 100
        try:
            last_reset_h = max(0.0, round(float(item.get("last_reset_h", 0.0)), 2))
        except (ValueError, TypeError):
            last_reset_h = 0.0
        cleaned.append(
            {
                "id": item_id,
                "name": name,
                "interval_h": interval_h,
                "last_reset_h": last_reset_h,
            }
        )
    return cleaned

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
    preheat_presets: List[Dict[str, Any]] = field(
        default_factory=lambda: [dict(p) for p in DEFAULT_PREHEAT_PRESETS]
    )
    notify_telegram_token: str = ""
    notify_telegram_chat_id: str = ""
    notify_discord_webhook: str = ""
    notify_browser: bool = False
    notify_on_finish: bool = True
    notify_on_pause: bool = True
    notify_on_error: bool = True
    telegram_bot_enabled: bool = False
    telegram_bot_lang: str = ""  # "" (ask on /start) | "ru" | "en"
    telegram_snap_auto_open: bool = True
    maintenance_items: List[Dict[str, Any]] = field(
        default_factory=lambda: [dict(m) for m in DEFAULT_MAINTENANCE_ITEMS]
    )

    def sanitized_dict(self) -> dict:
        """Return config dict safe for UI/logging (never exposes full token/secrets)."""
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
            "preheat_presets": validate_preheat_presets(self.preheat_presets),
            "has_telegram_token": bool(self.notify_telegram_token),
            "telegram_token_preview": mask_token(self.notify_telegram_token),
            "notify_telegram_chat_id": self.notify_telegram_chat_id,
            "has_discord_webhook": bool(self.notify_discord_webhook),
            "discord_webhook_preview": mask_token(self.notify_discord_webhook),
            "notify_browser": self.notify_browser,
            "notify_on_finish": self.notify_on_finish,
            "notify_on_pause": self.notify_on_pause,
            "notify_on_error": self.notify_on_error,
            "telegram_bot_enabled": self.telegram_bot_enabled,
            "telegram_bot_lang": self.telegram_bot_lang,
            "telegram_snap_auto_open": self.telegram_snap_auto_open,
            "maintenance_items": validate_maintenance_items(self.maintenance_items),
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
            if "preheat_presets" in raw:
                cfg.preheat_presets = validate_preheat_presets(raw.get("preheat_presets"))
            cfg.notify_telegram_token = str(raw.get("notify_telegram_token", "") or "").strip()
            cfg.notify_telegram_chat_id = str(raw.get("notify_telegram_chat_id", "") or "").strip()
            cfg.notify_discord_webhook = str(raw.get("notify_discord_webhook", "") or "").strip()
            cfg.notify_browser = bool(raw.get("notify_browser", False))
            cfg.notify_on_finish = bool(raw.get("notify_on_finish", True))
            cfg.notify_on_pause = bool(raw.get("notify_on_pause", True))
            cfg.notify_on_error = bool(raw.get("notify_on_error", True))
            cfg.telegram_bot_enabled = bool(raw.get("telegram_bot_enabled", False))
            tg_lang = str(raw.get("telegram_bot_lang", "") or "").strip().lower()
            cfg.telegram_bot_lang = tg_lang if tg_lang in ("en", "ru") else ""
            cfg.telegram_snap_auto_open = bool(raw.get("telegram_snap_auto_open", True))
            if "maintenance_items" in raw:
                cfg.maintenance_items = validate_maintenance_items(raw.get("maintenance_items"))
        except (OSError, ValueError, TypeError):
            pass

    env_token = os.environ.get("ANYCUBIC_TOKEN", "").strip()
    if env_token:
        cfg.token = env_token

    return cfg


def save_config(cfg: OrcaCubicConfig, path: Path = DEFAULT_CONFIG_PATH) -> None:
    """Persist config with restrictive file permissions (0600)."""
    cfg.preheat_presets = validate_preheat_presets(cfg.preheat_presets)
    cfg.maintenance_items = validate_maintenance_items(cfg.maintenance_items)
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
