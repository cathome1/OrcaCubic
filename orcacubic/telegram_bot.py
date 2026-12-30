"""Interactive button-driven Telegram bot for OrcaCubic (pure Python stdlib).

Runs inside OrcaSlicer as a lightweight background daemon thread using Telegram
long-polling (`getUpdates`) over verified `build_ssl_context()` HTTPS.
Zero external dependencies, zero subprocesses, strict `chat_id` whitelist.
"""

from __future__ import annotations

import base64
import datetime
import html
import json
import logging
import os
import re
import threading
import time
import uuid
from pathlib import Path
from typing import Any, Callable, Dict, List, Optional, Tuple

from . import __version__
from .camera import open_camera_session
from .client import AnycubicCloudClient, AnycubicError
from .config import OrcaCubicConfig
from .notifications import (
    answer_telegram_callback,
    edit_telegram_message,
    get_telegram_updates,
    send_telegram_message,
    send_telegram_photo,
    send_telegram_video,
    set_telegram_commands,
)

logger = logging.getLogger("orcacubic.telegram_bot")

_LIVE_WEBAPP_URL = "https://cathome1.github.io/OrcaCubic/live.html"

_DEDUP_LOCK = threading.Lock()
_SEEN_UPDATE_IDS: Dict[int, float] = {}

_ACE_MATERIALS = ["PLA", "PLA+", "PETG", "ABS", "ASA", "TPU"]
_ACE_COLORS: List[Tuple[str, str, List[int]]] = [
    ("⚪", "White", [255, 255, 255]),
    ("⚫", "Black", [28, 28, 30]),
    ("🔴", "Red", [220, 38, 38]),
    ("🟠", "Orange", [249, 115, 22]),
    ("🟡", "Yellow", [234, 179, 8]),
    ("🟢", "Green", [34, 197, 94]),
    ("🔵", "Blue", [37, 99, 235]),
    ("🟣", "Purple", [147, 51, 234]),
]

TG_I18N: Dict[str, Dict[str, str]] = {
    "ru": {
        "choose_lang": (
            "👋 <b>Добро пожаловать в OrcaCubic!</b>\n\n"
            "Выберите язык интерфейса бота.\n"
            "<i>Поменять язык можно в любой момент в Настройках.</i>"
        ),
        "lang_saved": "✅ Язык установлен: Русский",
        "kb_status": "📊 Статус",
        "kb_snap": "📸 Снимок",
        "kb_ctrl": "🎮 Управление",
        "kb_files": "📁 Файлы",
        "kb_printers": "🖨 Принтеры",
        "kb_settings": "⚙️ Настройки",
        "btn_back": "◀️ Назад",
        "btn_home": "🏠 Меню",
        "btn_refresh": "🔄 Обновить",
        "btn_confirm": "✅ Подтвердить",
        "btn_cancel": "❌ Отмена",
        "btn_ctrl": "🎮 Управление",
        "btn_cam": "📷 Камера",
        "btn_snap": "📸 Снимок",
        "btn_live": "🔴 Live (30 FPS)",
        "btn_live_open": "🔴 Открыть Live (30 FPS)",
        "btn_live_ref": "🔄 Обновить Live",
        "btn_clip": "🎬 Клип 8с",
        "cam_title": "📷 <b>Камера — {name}</b>\nВыберите режим просмотра:",
        "live_starting": "🔴 Подготавливаю 30 FPS Live-поток...",
        "live_ready": "🔴 <b>Live-камера готова — {name}</b>\nНажмите кнопку ниже, чтобы открыть плавный 30 FPS поток прямо в Telegram.\n<i>Сессия временная — если поток закроется, просто запросите новую ссылку.</i>",
        "clip_wait": "🎬 Записываю видеоклип 8 сек...",
        "clip_caption": "🎬 <b>{name}</b> · {status}\n🌡 <code>{nt}°/{tnt}°C</code> · 🛏 <code>{bt}°/{tbt}°C</code>{prog}",
        "clip_failed": "⚠️ Не удалось записать видеоклип (камера не подключилась или WebView не поддерживает MediaRecorder).",
        "btn_files": "📁 Файлы",
        "btn_history": "📜 История",
        "btn_printers": "🖨 Принтеры и ТО",
        "btn_ace": "🎨 ACE Pro",
        "btn_settings": "⚙️ Настройки",
        "btn_pause": "⏸ Пауза",
        "btn_resume": "▶️ Продолжить",
        "btn_stop": "⏹ Стоп",
        "btn_temps": "🌡 Температуры",
        "btn_speed": "⚡ Скорость",
        "btn_fan": "💨 Обдув",
        "btn_led_on": "💡 LED: Вкл",
        "btn_led_off": "💡 LED: Выкл",
        "btn_cooldown": "❄️ Охладить (0/0)",
        "btn_print": "🖨 Печать",
        "btn_reprint": "🔁 Повторить печать",
        "btn_delete": "🗑 Удалить",
        "btn_reset": "🔄 Сбросить",
        "btn_src_cloud": "☁️ Облако",
        "btn_src_local": "💾 Память",
        "btn_src_udisk": "🔌 USB",
        "btn_dir_up": "⬆️ Вверх",
        "btn_p_7d": "7 дней",
        "btn_p_30d": "30 дней",
        "btn_p_all": "Всё время",
        "btn_drying": "🔥 Сушка ACE",
        "btn_dry_start": "🔥 Запустить сушку",
        "btn_dry_stop": "⏹ Остановить сушку",
        "speed_1": "🐢 Тихий",
        "speed_2": "⚖️ Стандарт",
        "speed_3": "🚀 Спорт",
        "st_idle": "🟢 Готов",
        "st_printing": "🟠 Печать",
        "st_paused": "🟡 Пауза",
        "st_downloading": "🔵 Загрузка",
        "st_offline": "🔴 Офлайн",
        "no_token": "⚠️ Сначала войдите в аккаунт Anycubic Cloud в плагине OrcaCubic.",
        "no_printers": "⚠️ Принтеры в аккаунте Anycubic Cloud не найдены.",
        "dash_title": "🖨 <b>{name}</b>",
        "dash_model": "Модель: <code>{model}</code>",
        "dash_status": "Статус: {status}",
        "dash_file": "Файл: <code>{file}</code>",
        "dash_layer": "Слой: <code>{cur}/{tot}</code>",
        "dash_eta": "Осталось: <code>{rem}</code> (до <code>~{eta}</code>)",
        "dash_nozzle": "Сопло: <code>{cur}° / {tgt}°C</code>",
        "dash_bed": "Стол: <code>{cur}° / {tgt}°C</code>",
        "dash_chamber": "Камера: <code>{cur}°C</code>",
        "dash_fan": "Обдув: <code>{fan}%</code>",
        "ctrl_title": "🎮 <b>Управление — {name}</b>",
        "ctrl_k2_hint": "⚠️ <i>На Kobra 2 температура и обдув в простое не поддерживаются стоковой прошивкой (только во время печати).</i>",
        "temp_title": "🌡 <b>Температуры — {name}</b>",
        "temp_nozzle_row": "Сопло: <code>{cur}° / {tgt}°C</code>",
        "temp_bed_row": "Стол: <code>{cur}° / {tgt}°C</code>",
        "temp_hint": "Выберите пресет или настройте кнопками +/- (также работает <code>/temp 210 60</code>).",
        "speed_title": "⚡ <b>Скорость печати — {name}</b>",
        "speed_need_print": "ℹ️ Изменение скорости доступно только во время активной печати.",
        "fan_title": "💨 <b>Обдув — {name}</b>",
        "fan_part": "Основной обдув: <code>{val}%</code>",
        "fan_aux": "Доп. обдув (Aux): <code>{val}%</code>",
        "fan_chamber": "Вытяжка камеры: <code>{val}%</code>",
        "confirm_stop": "⚠️ <b>Остановить печать на {name}?</b>\nТекущая деталь будет прервана без возможности продолжить.",
        "confirm_temp": "⚠️ <b>Идёт активная печать на {name}!</b>\nУстановить температуру <code>{n}°C / {b}°C</code>?",
        "confirm_print": "🖨 <b>Запустить печать на {name}?</b>\nФайл: <code>{file}</code>\nИсточник: {src}",
        "confirm_delete": "🗑 <b>Удалить файл?</b>\n<code>{file}</code>\nДействие необратимо.",
        "confirm_maint": "🔄 <b>Сбросить счётчик ТО?</b>\nПункт: <b>{item}</b>\nТекущая наработка: <code>{hrs} ч</code>",
        "printers_title": "🖨 <b>Принтеры (ферма) и ТО</b>",
        "printers_active": "✅ Активный",
        "maint_header": "🔧 <b>Обслуживание ({name}, {hrs} ч):</b>",
        "maint_overdue": "⚠️ ПРОСРОЧЕНО",
        "files_title": "📁 <b>Файлы — {src}</b>",
        "files_empty": "Файлов не найдено.",
        "files_path": "Папка: <code>{path}</code>",
        "file_detail": "📄 <b>{name}</b>\nРазмер: <code>{size}</code>\nДата: <code>{date}</code>",
        "hist_title": "📜 <b>История печати ({period})</b>",
        "hist_stats": "Всего: <code>{total}</code> · Успешно: <code>{rate}%</code>\nВремя: <code>{time}</code> · Филамент: <code>{mat} м</code>",
        "hist_empty": "Записей за выбранный период нет.",
        "ace_title": "🎨 <b>ACE Pro — {name}</b>",
        "ace_none": "ℹ️ У активного принтера не обнаружен модуль ACE Pro.",
        "ace_dry_status": "Сушка: <code>{status}</code>",
        "ace_slot_pick": "Нажмите на слот для смены материала/цвета:",
        "ace_mat_pick": "🎨 <b>Слот {slot}</b> — выберите материал:",
        "ace_col_pick": "🎨 <b>Слот {slot} ({mat})</b> — выберите цвет:",
        "ace_dry_title": "🔥 <b>Сушка ACE Pro — {name}</b>\nТемпература: <code>{temp}°C</code> · Время: <code>{dur} мин</code>",
        "cfg_title": "⚙️ <b>Настройки OrcaCubic</b>\nВерсия: <code>v{ver}</code>",
        "cfg_lang": "🌐 Язык: Русский",
        "cfg_snap_auto": "Автокамера /snap",
        "cfg_n_fin": "Увед.: Завершение",
        "cfg_n_pause": "Увед.: Пауза",
        "cfg_n_err": "Увед.: Ошибки",
        "cfg_printer_opts": "🛠 Опции печати ({name})",
        "cfg_ptask_title": "🛠 <b>Опции старта печати — {name}</b>",
        "cfg_task_lvl": "Автоуровень",
        "cfg_task_ai": "ИИ-детекция",
        "cfg_task_flow": "Калибровка потока",
        "cfg_task_vib": "Компенс. вибраций",
        "cfg_task_tl": "Облачный таймлапс",
        "cfg_task_tl_auto": "Авто-таймлапс камеры",
        "cfg_task_ace": "Авто-маппинг ACE",
        "snap_wait": "📸 Запрашиваю снимок с камеры...",
        "snap_caption": "📸 <b>{name}</b> · {status}\n🌡 <code>{nt}°/{tnt}°C</code> · 🛏 <code>{bt}°/{tbt}°C</code>{prog}",
        "snap_closed": "📷 Камера сейчас закрыта в OrcaCubic, а автозапуск камеры выключен.\nОткройте камеру во вкладке OrcaCubic или включите «Автокамера /snap» в ⚙️ Настройках.",
        "snap_timeout": "⚠️ Не удалось получить снимок с камеры (вкладка OrcaCubic не открыта или поток не успел подключиться).",
        "done_sent": "✅ Команда отправлена",
        "err_prefix": "❌ Ошибка: {err}",
    },
    "en": {
        "choose_lang": (
            "👋 <b>Welcome to OrcaCubic!</b>\n\n"
            "Choose your bot language.\n"
            "<i>You can change it anytime in Settings.</i>"
        ),
        "lang_saved": "✅ Language set to English",
        "kb_status": "📊 Status",
        "kb_snap": "📸 Snapshot",
        "kb_ctrl": "🎮 Controls",
        "kb_files": "📁 Files",
        "kb_printers": "🖨 Printers",
        "kb_settings": "⚙️ Settings",
        "btn_back": "◀️ Back",
        "btn_home": "🏠 Menu",
        "btn_refresh": "🔄 Refresh",
        "btn_confirm": "✅ Confirm",
        "btn_cancel": "❌ Cancel",
        "btn_ctrl": "🎮 Controls",
        "btn_cam": "📷 Camera",
        "btn_snap": "📸 Snapshot",
        "btn_live": "🔴 Live (30 FPS)",
        "btn_live_open": "🔴 Open Live (30 FPS)",
        "btn_live_ref": "🔄 Refresh Live",
        "btn_clip": "🎬 8s Clip",
        "cam_title": "📷 <b>Camera — {name}</b>\nChoose viewing mode:",
        "live_starting": "🔴 Preparing 30 FPS Live stream...",
        "live_ready": "🔴 <b>Live camera ready — {name}</b>\nTap below to open the smooth 30 FPS WebRTC stream directly inside Telegram.\n<i>Session is temporary — tap Live again anytime for a fresh link.</i>",
        "clip_wait": "🎬 Recording 8s video clip...",
        "clip_caption": "🎬 <b>{name}</b> · {status}\n🌡 <code>{nt}°/{tnt}°C</code> · 🛏 <code>{bt}°/{tbt}°C</code>{prog}",
        "clip_failed": "⚠️ Could not record video clip (camera timed out or MediaRecorder unsupported).",
        "btn_files": "📁 Files",
        "btn_history": "📜 History",
        "btn_printers": "🖨 Printers & Maint",
        "btn_ace": "🎨 ACE Pro",
        "btn_settings": "⚙️ Settings",
        "btn_pause": "⏸ Pause",
        "btn_resume": "▶️ Resume",
        "btn_stop": "⏹ Stop",
        "btn_temps": "🌡 Temperatures",
        "btn_speed": "⚡ Speed",
        "btn_fan": "💨 Fans",
        "btn_led_on": "💡 LED: On",
        "btn_led_off": "💡 LED: Off",
        "btn_cooldown": "❄️ Cooldown (0/0)",
        "btn_print": "🖨 Print",
        "btn_reprint": "🔁 Reprint",
        "btn_delete": "🗑 Delete",
        "btn_reset": "🔄 Reset",
        "btn_src_cloud": "☁️ Cloud",
        "btn_src_local": "💾 Local",
        "btn_src_udisk": "🔌 USB",
        "btn_dir_up": "⬆️ Up",
        "btn_p_7d": "7 Days",
        "btn_p_30d": "30 Days",
        "btn_p_all": "All Time",
        "btn_drying": "🔥 ACE Drying",
        "btn_dry_start": "🔥 Start Drying",
        "btn_dry_stop": "⏹ Stop Drying",
        "speed_1": "🐢 Quiet",
        "speed_2": "⚖️ Standard",
        "speed_3": "🚀 Sport",
        "st_idle": "🟢 Idle",
        "st_printing": "🟠 Printing",
        "st_paused": "🟡 Paused",
        "st_downloading": "🔵 Downloading",
        "st_offline": "🔴 Offline",
        "no_token": "⚠️ Please sign in to Anycubic Cloud in the OrcaCubic plugin first.",
        "no_printers": "⚠️ No printers found on your Anycubic Cloud account.",
        "dash_title": "🖨 <b>{name}</b>",
        "dash_model": "Model: <code>{model}</code>",
        "dash_status": "Status: {status}",
        "dash_file": "File: <code>{file}</code>",
        "dash_layer": "Layer: <code>{cur}/{tot}</code>",
        "dash_eta": "Remaining: <code>{rem}</code> (ETA <code>~{eta}</code>)",
        "dash_nozzle": "Nozzle: <code>{cur}° / {tgt}°C</code>",
        "dash_bed": "Bed: <code>{cur}° / {tgt}°C</code>",
        "dash_chamber": "Chamber: <code>{cur}°C</code>",
        "dash_fan": "Fan: <code>{fan}%</code>",
        "ctrl_title": "🎮 <b>Controls — {name}</b>",
        "ctrl_k2_hint": "⚠️ <i>On Kobra 2, idle temperature &amp; fan controls are not supported by stock firmware (active print only).</i>",
        "temp_title": "🌡 <b>Temperatures — {name}</b>",
        "temp_nozzle_row": "Nozzle: <code>{cur}° / {tgt}°C</code>",
        "temp_bed_row": "Bed: <code>{cur}° / {tgt}°C</code>",
        "temp_hint": "Pick a preset or adjust with +/- buttons (<code>/temp 210 60</code> also works).",
        "speed_title": "⚡ <b>Print Speed — {name}</b>",
        "speed_need_print": "ℹ️ Speed control is only available during an active print.",
        "fan_title": "💨 <b>Fans — {name}</b>",
        "fan_part": "Part Cooling: <code>{val}%</code>",
        "fan_aux": "Aux Fan: <code>{val}%</code>",
        "fan_chamber": "Chamber Fan: <code>{val}%</code>",
        "confirm_stop": "⚠️ <b>Stop print on {name}?</b>\nThe current job will be aborted and cannot be resumed.",
        "confirm_temp": "⚠️ <b>Active print on {name}!</b>\nChange temperature to <code>{n}°C / {b}°C</code>?",
        "confirm_print": "🖨 <b>Start printing on {name}?</b>\nFile: <code>{file}</code>\nSource: {src}",
        "confirm_delete": "🗑 <b>Delete file?</b>\n<code>{file}</code>\nThis action cannot be undone.",
        "confirm_maint": "🔄 <b>Reset maintenance counter?</b>\nItem: <b>{item}</b>\nCurrent hours: <code>{hrs} h</code>",
        "printers_title": "🖨 <b>Printers (Farm) &amp; Maintenance</b>",
        "printers_active": "✅ Active",
        "maint_header": "🔧 <b>Maintenance ({name}, {hrs} h):</b>",
        "maint_overdue": "⚠️ OVERDUE",
        "files_title": "📁 <b>Files — {src}</b>",
        "files_empty": "No files found.",
        "files_path": "Path: <code>{path}</code>",
        "file_detail": "📄 <b>{name}</b>\nSize: <code>{size}</code>\nDate: <code>{date}</code>",
        "hist_title": "📜 <b>Print History ({period})</b>",
        "hist_stats": "Total: <code>{total}</code> · Success: <code>{rate}%</code>\nTime: <code>{time}</code> · Filament: <code>{mat} m</code>",
        "hist_empty": "No history entries for this period.",
        "ace_title": "🎨 <b>ACE Pro — {name}</b>",
        "ace_none": "ℹ️ No ACE Pro unit detected on the active printer.",
        "ace_dry_status": "Drying: <code>{status}</code>",
        "ace_slot_pick": "Tap a slot to edit material &amp; color:",
        "ace_mat_pick": "🎨 <b>Slot {slot}</b> — pick material:",
        "ace_col_pick": "🎨 <b>Slot {slot} ({mat})</b> — pick color:",
        "ace_dry_title": "🔥 <b>ACE Pro Drying — {name}</b>\nTemp: <code>{temp}°C</code> · Duration: <code>{dur} min</code>",
        "cfg_title": "⚙️ <b>OrcaCubic Settings</b>\nVersion: <code>v{ver}</code>",
        "cfg_lang": "🌐 Language: English",
        "cfg_snap_auto": "Auto-camera /snap",
        "cfg_n_fin": "Notify: Finish",
        "cfg_n_pause": "Notify: Pause",
        "cfg_n_err": "Notify: Errors",
        "cfg_printer_opts": "🛠 Print Options ({name})",
        "cfg_ptask_title": "🛠 <b>Print Start Options — {name}</b>",
        "cfg_task_lvl": "Auto Leveling",
        "cfg_task_ai": "AI Detection",
        "cfg_task_flow": "Flow Calibration",
        "cfg_task_vib": "Vibration Comp",
        "cfg_task_tl": "Cloud Timelapse",
        "cfg_task_tl_auto": "Auto Camera Timelapse",
        "cfg_task_ace": "ACE Auto-Map",
        "snap_wait": "📸 Requesting camera snapshot...",
        "snap_caption": "📸 <b>{name}</b> · {status}\n🌡 <code>{nt}°/{tnt}°C</code> · 🛏 <code>{bt}°/{tbt}°C</code>{prog}",
        "snap_closed": "📷 Camera is currently closed in OrcaCubic and auto-open is disabled.\nOpen the camera in the OrcaCubic tab or enable «Auto-camera /snap» in ⚙️ Settings.",
        "snap_timeout": "⚠️ Could not capture snapshot (OrcaCubic tab not open or camera stream timed out).",
        "done_sent": "✅ Command sent",
        "err_prefix": "❌ Error: {err}",
    },
}


def _esc(val: Any) -> str:
    return html.escape(str(val if val is not None else ""))


def _progress_bar(pct: int, width: int = 10) -> str:
    p = max(0, min(100, int(pct or 0)))
    filled = int(round((p / 100.0) * width))
    return "█" * filled + "░" * (width - filled) + f" {p}%"


def _is_kobra2_printer(p: Dict[str, Any]) -> bool:
    mtype = str(p.get("machine_type") or "").strip()
    if mtype in ("20021", "20022", "20023"):
        return True
    label = f"{p.get('model') or ''} {p.get('name') or ''}"
    return bool(re.search(r"kobra\s*2", label, re.I))


def _effective_status(p: Dict[str, Any]) -> str:
    if not p.get("online", True):
        return "offline"
    st = str(p.get("status") or "idle").lower()
    if st in ("printing", "paused", "downloading", "idle", "offline"):
        return st
    return "idle"


def _fmt_duration(minutes: int, lang: str) -> str:
    m = max(0, int(minutes or 0))
    h, rem = divmod(m, 60)
    if lang == "ru":
        return f"{h}ч {rem}м" if h else f"{rem}м"
    return f"{h}h {rem}m" if h else f"{rem}m"


def _fmt_eta(minutes: int) -> str:
    m = max(0, int(minutes or 0))
    if m <= 0:
        return ""
    eta_dt = datetime.datetime.now() + datetime.timedelta(minutes=m)
    return eta_dt.strftime("%H:%M")


def _parse_lifetime_hours(val: Any) -> float:
    if isinstance(val, (int, float)):
        return max(0.0, float(val))
    s = str(val or "").strip()
    if not s:
        return 0.0
    m = re.search(r"(\d+(?:\.\d+)?)\s*h", s, re.I)
    if m:
        hrs = float(m.group(1))
        m2 = re.search(r"(\d+)\s*m", s, re.I)
        if m2:
            hrs += float(m2.group(1)) / 60.0
        return hrs
    try:
        return max(0.0, float(s))
    except ValueError:
        return 0.0


def _parse_material_m(val: Any) -> float:
    s = str(val or "").strip()
    m = re.search(r"(\d+(?:\.\d+)?)", s)
    return float(m.group(1)) if m else 0.0


def _parse_created_ts(val: Any) -> float:
    s = str(val or "").strip()
    if not s:
        return 0.0
    for fmt in ("%Y-%m-%d %H:%M", "%Y-%m-%d %H:%M:%S", "%Y-%m-%d"):
        try:
            return datetime.datetime.strptime(s[:19], fmt).timestamp()
        except ValueError:
            continue
    return 0.0


class OrcaCubicTelegramBot:
    """Button-driven interactive Telegram bot running inside OrcaSlicer."""

    def __init__(
        self,
        load_cfg: Callable[[], OrcaCubicConfig],
        save_cfg: Callable[[OrcaCubicConfig], None],
        get_printers_snapshot: Callable[[], List[Dict[str, Any]]],
        refresh_printers: Callable[[], List[Dict[str, Any]]],
        request_snapshot: Callable[..., Tuple[Optional[bytes], str]],
        list_printer_files: Optional[Callable[[int, str, str], List[Dict[str, Any]]]] = None,
        on_config_changed: Optional[Callable[[], None]] = None,
        lease_path: Optional[Path] = None,
        request_clip: Optional[Callable[[bool, int], Tuple[Optional[bytes], str, str]]] = None,
        release_camera: Optional[Callable[[], None]] = None,
    ) -> None:
        self._load_cfg = load_cfg
        self._save_cfg = save_cfg
        self._get_printers = get_printers_snapshot
        self._refresh_printers = refresh_printers
        self._request_snapshot = request_snapshot
        self._list_printer_files = list_printer_files
        self._on_config_changed = on_config_changed
        self._lease_path = lease_path
        self._request_clip = request_clip
        self._release_camera = release_camera
        self._instance_id = f"{os.getpid()}_{uuid.uuid4().hex[:12]}"
        self._live_stop_ev = threading.Event()
        self._live_thread: Optional[threading.Thread] = None

        self._stop_ev = threading.Event()
        self._thread: Optional[threading.Thread] = None
        self._lock = threading.Lock()
        self._offset: int = 0
        self._running_token: str = ""
        self._running_chat_id: str = ""

        # Lightweight per-session caches for compact callback_data (<=64 bytes)
        self._file_cache: List[Dict[str, Any]] = []
        self._file_src: str = "cloud"
        self._file_path: str = "/"
        self._file_page: int = 0
        self._hist_cache: List[Dict[str, Any]] = []
        self._hist_period: str = "all"
        self._hist_page: int = 0
        self._ace_dry_temp: int = 45
        self._ace_dry_dur: int = 240
        self._ace_edit_slot: Tuple[int, int] = (0, 0)
        self._ace_edit_mat: str = "PLA"

    @property
    def is_running(self) -> bool:
        return bool(self._thread and self._thread.is_alive() and not self._stop_ev.is_set())

    def _claim_lease(self) -> None:
        if not self._lease_path:
            return
        try:
            self._lease_path.parent.mkdir(parents=True, exist_ok=True)
            self._lease_path.write_text(
                json.dumps({"owner": self._instance_id, "ts": time.time()}),
                encoding="utf-8",
            )
        except OSError:
            pass

    def _owns_lease(self) -> bool:
        if not self._lease_path:
            return True
        try:
            raw = json.loads(self._lease_path.read_text(encoding="utf-8"))
            return str(raw.get("owner") or "") == self._instance_id
        except (OSError, ValueError, TypeError):
            return True

    def start_or_sync(self, cfg: Optional[OrcaCubicConfig] = None) -> None:
        """Start, restart, or stop the bot thread to match current config."""
        c = cfg or self._load_cfg()
        tok = str(c.notify_telegram_token or "").strip()
        cid = str(c.notify_telegram_chat_id or "").strip()
        want = bool(c.telegram_bot_enabled and tok and cid)
        with self._lock:
            if not want:
                self._stop_locked()
                return
            self._claim_lease()
            if (
                self._thread
                and self._thread.is_alive()
                and not self._stop_ev.is_set()
                and self._running_token == tok
                and self._running_chat_id == cid
            ):
                return
            self._stop_locked()
            self._stop_ev.clear()
            self._running_token = tok
            self._running_chat_id = cid
            self._thread = threading.Thread(
                target=self._poll_loop,
                args=(tok, cid),
                name="orcacubic-telegram-bot",
                daemon=True,
            )
            self._thread.start()

    def stop(self) -> None:
        with self._lock:
            self._stop_locked()

    def _stop_locked(self) -> None:
        self._stop_ev.set()
        self._live_stop_ev.set()
        self._running_token = ""
        self._running_chat_id = ""

    def _lang(self, cfg: Optional[OrcaCubicConfig] = None) -> str:
        c = cfg or self._load_cfg()
        if c.telegram_bot_lang in ("ru", "en"):
            return c.telegram_bot_lang
        if c.language == "ru":
            return "ru"
        return "en"

    def _t(self, key: str, lang: Optional[str] = None, **kwargs: Any) -> str:
        lg = lang if lang in ("ru", "en") else self._lang()
        tmpl = TG_I18N.get(lg, TG_I18N["en"]).get(key, TG_I18N["en"].get(key, key))
        if kwargs:
            try:
                return tmpl.format(**kwargs)
            except Exception:
                return tmpl
        return tmpl

    def _reply_keyboard(self, lang: str) -> Dict[str, Any]:
        return {
            "keyboard": [
                [
                    {"text": self._t("kb_status", lang)},
                    {"text": self._t("kb_snap", lang)},
                ],
                [
                    {"text": self._t("kb_ctrl", lang)},
                    {"text": self._t("kb_files", lang)},
                ],
                [
                    {"text": self._t("kb_printers", lang)},
                    {"text": self._t("kb_settings", lang)},
                ],
            ],
            "resize_keyboard": True,
            "is_persistent": True,
        }

    def _register_commands(self, token: str, lang: str) -> None:
        cmds = [
            {"command": "menu", "description": "Main menu" if lang == "en" else "Главное меню"},
            {"command": "status", "description": "Printer status" if lang == "en" else "Статус принтера"},
            {"command": "snap", "description": "Camera snapshot" if lang == "en" else "Снимок с камеры"},
            {"command": "files", "description": "File manager" if lang == "en" else "Файлы"},
            {"command": "history", "description": "Print history" if lang == "en" else "История печати"},
            {"command": "printers", "description": "Printers & maintenance" if lang == "en" else "Принтеры и ТО"},
            {"command": "settings", "description": "Bot & print settings" if lang == "en" else "Настройки"},
            {"command": "lang", "description": "Switch language" if lang == "en" else "Сменить язык"},
        ]
        try:
            set_telegram_commands(token, cmds)
        except Exception:
            pass

    def _poll_loop(self, token: str, allowed_chat_id: str) -> None:
        backoff = 2.0
        self._register_commands(token, self._lang())
        # Skip any stale unconfirmed updates from previous sessions before polling
        if self._offset == 0:
            ok_init, res_init, _ = get_telegram_updates(token, offset=-1, timeout=0)
            if ok_init and isinstance(res_init, list) and res_init:
                last_id = max(int(u.get("update_id") or 0) for u in res_init if isinstance(u, dict))
                if last_id > 0:
                    self._offset = last_id + 1
        while not self._stop_ev.is_set():
            if not self._owns_lease():
                self._stop_ev.set()
                break
            ok, result, err = get_telegram_updates(token, offset=self._offset, timeout=20)
            if self._stop_ev.is_set() or not self._owns_lease():
                self._stop_ev.set()
                break
            if not ok:
                # 409 Conflict happens if another instance is polling the same bot token
                sleep_s = 15.0 if result == 409 else min(30.0, backoff)
                backoff = min(30.0, backoff * 1.6)
                logger.debug("Telegram poll error: %s (retry in %.1fs)", err, sleep_s)
                self._stop_ev.wait(sleep_s)
                continue
            backoff = 2.0
            if not isinstance(result, list):
                continue
            for upd in result:
                if self._stop_ev.is_set():
                    break
                if not isinstance(upd, dict):
                    continue
                uid = int(upd.get("update_id") or 0)
                if uid >= self._offset:
                    self._offset = uid + 1
                with _DEDUP_LOCK:
                    if uid and uid in _SEEN_UPDATE_IDS:
                        continue
                    if uid:
                        _SEEN_UPDATE_IDS[uid] = time.time()
                        if len(_SEEN_UPDATE_IDS) > 500:
                            cutoff = time.time() - 300.0
                            for k in [k for k, ts in _SEEN_UPDATE_IDS.items() if ts < cutoff]:
                                _SEEN_UPDATE_IDS.pop(k, None)
                # Run update handler in a worker thread so _poll_loop immediately
                # commits the new offset to Telegram even during slow /snap calls.
                def _run_upd(u: Dict[str, Any] = upd) -> None:
                    try:
                        self.handle_update(u, token=token, allowed_chat_id=allowed_chat_id)
                    except Exception as exc:
                        logger.warning("Telegram update handler error: %s", exc)

                threading.Thread(target=_run_upd, name="orcacubic-tg-worker", daemon=True).start()

    def handle_update(
        self,
        upd: Dict[str, Any],
        token: Optional[str] = None,
        allowed_chat_id: Optional[str] = None,
    ) -> bool:
        """Process a single Telegram update; returns False if rejected by chat_id whitelist."""
        cfg = self._load_cfg()
        tok = str(token or cfg.notify_telegram_token or "").strip()
        allowed = str(allowed_chat_id or cfg.notify_telegram_chat_id or "").strip()
        if not tok or not allowed:
            return False

        if "callback_query" in upd and isinstance(upd["callback_query"], dict):
            cb = upd["callback_query"]
            msg = cb.get("message") or {}
            chat_id = str((msg.get("chat") or {}).get("id") or "").strip()
            if chat_id != allowed:
                return False
            cb_id = str(cb.get("id") or "")
            data = str(cb.get("data") or "").strip()
            msg_id = int(msg.get("message_id") or 0)
            self._handle_callback(tok, chat_id, msg_id, cb_id, data, cfg)
            return True

        if "message" in upd and isinstance(upd["message"], dict):
            msg = upd["message"]
            chat_id = str((msg.get("chat") or {}).get("id") or "").strip()
            if chat_id != allowed:
                return False
            text = str(msg.get("text") or "").strip()
            if not text:
                return True
            self._handle_message(tok, chat_id, text, cfg)
            return True

        return False

    # ── Printer helpers ──────────────────────────────────────────────────

    def _active_printer(
        self, cfg: OrcaCubicConfig, force_refresh: bool = False
    ) -> Tuple[Optional[Dict[str, Any]], List[Dict[str, Any]]]:
        printers = self._refresh_printers() if force_refresh else self._get_printers()
        if not printers and not force_refresh:
            printers = self._refresh_printers()
        if not printers:
            return None, []
        if cfg.printer_id is not None:
            for p in printers:
                if int(p.get("printer_id") or 0) == int(cfg.printer_id):
                    return p, printers
        return printers[0], printers

    def _client(self, cfg: OrcaCubicConfig) -> Optional[AnycubicCloudClient]:
        if not cfg.token:
            return None
        return AnycubicCloudClient(token=cfg.token)

    def _active_project_id(self, client: AnycubicCloudClient, p: Dict[str, Any]) -> int:
        eff = _effective_status(p)
        if eff not in ("printing", "paused", "downloading"):
            return 0
        pid = int(p.get("printer_id") or 0)
        proj = int(p.get("project_id") or 0)
        if proj > 0:
            return proj
        try:
            return int(client.get_active_project_id(pid) or 0)
        except Exception:
            return 0

    def _status_badge(self, p: Dict[str, Any], lang: str) -> str:
        eff = _effective_status(p)
        return self._t(f"st_{eff}", lang)

    # ── Screen builders (HTML text + InlineKeyboardMarkup) ───────────────

    def _screen_lang_picker(self) -> Tuple[str, Dict[str, Any]]:
        txt = (
            "👋 <b>Welcome to OrcaCubic!</b>\n"
            "👋 <b>Добро пожаловать в OrcaCubic!</b>\n\n"
            "Choose your language / Выберите язык:"
        )
        kb = {
            "inline_keyboard": [
                [
                    {"text": "🇷🇺 Русский", "callback_data": "lang:ru"},
                    {"text": "🇬🇧 English", "callback_data": "lang:en"},
                ]
            ]
        }
        return txt, kb

    def _screen_home(
        self, cfg: OrcaCubicConfig, force_refresh: bool = False
    ) -> Tuple[str, Dict[str, Any]]:
        lang = self._lang(cfg)
        if not cfg.token:
            return self._t("no_token", lang), {"inline_keyboard": []}
        p, _ = self._active_printer(cfg, force_refresh=force_refresh)
        if not p:
            return self._t("no_printers", lang), {
                "inline_keyboard": [[{"text": self._t("btn_refresh", lang), "callback_data": "nav:home_ref"}]]
            }

        lines = [
            self._t("dash_title", lang, name=_esc(p.get("name") or "Printer")),
            self._t("dash_model", lang, model=_esc(p.get("model") or "Anycubic")),
            self._t("dash_status", lang, status=self._status_badge(p, lang)),
        ]
        eff = _effective_status(p)
        if eff in ("printing", "paused", "downloading"):
            if p.get("filename"):
                lines.append(self._t("dash_file", lang, file=_esc(p.get("filename"))))
            lines.append(f"<code>{_progress_bar(int(p.get('progress') or 0))}</code>")
            cur_l = int(p.get("current_layer") or 0)
            tot_l = int(p.get("total_layers") or 0)
            if tot_l > 0:
                lines.append(self._t("dash_layer", lang, cur=cur_l, tot=tot_l))
            rem = int(p.get("remain_time_min") or 0)
            if rem > 0:
                lines.append(
                    self._t(
                        "dash_eta",
                        lang,
                        rem=_fmt_duration(rem, lang),
                        eta=_fmt_eta(rem),
                    )
                )

        lines.append("")
        nt = int(round(float(p.get("nozzle_temp") or 0)))
        tnt = int(round(float(p.get("target_nozzle_temp") or 0)))
        bt = int(round(float(p.get("bed_temp") or 0)))
        tbt = int(round(float(p.get("target_bed_temp") or 0)))
        lines.append(self._t("dash_nozzle", lang, cur=nt, tgt=tnt))
        lines.append(self._t("dash_bed", lang, cur=bt, tgt=tbt))
        ct = p.get("chamber_temp")
        if ct is not None and float(ct) > 0:
            lines.append(self._t("dash_chamber", lang, cur=int(round(float(ct)))))
        fan = p.get("fan_speed_pct")
        if fan is not None:
            lines.append(self._t("dash_fan", lang, fan=int(round(float(fan)))))

        has_ace = bool(p.get("multi_color_box"))
        rows: List[List[Dict[str, str]]] = [
            [
                {"text": self._t("btn_ctrl", lang), "callback_data": "nav:ctrl"},
                {"text": self._t("btn_cam", lang), "callback_data": "nav:cam"},
            ],
            [
                {"text": self._t("btn_files", lang), "callback_data": "nav:files"},
                {"text": self._t("btn_history", lang), "callback_data": "nav:hist"},
            ],
        ]
        row3: List[Dict[str, str]] = [
            {"text": self._t("btn_printers", lang), "callback_data": "nav:printers"}
        ]
        if has_ace:
            row3.append({"text": self._t("btn_ace", lang), "callback_data": "nav:ace"})
        rows.append(row3)
        rows.append(
            [
                {"text": self._t("btn_refresh", lang), "callback_data": "nav:home_ref"},
                {"text": self._t("btn_settings", lang), "callback_data": "nav:cfg"},
            ]
        )
        return "\n".join(lines), {"inline_keyboard": rows}

    def _screen_camera(self, cfg: OrcaCubicConfig) -> Tuple[str, Dict[str, Any]]:
        lang = self._lang(cfg)
        p, _ = self._active_printer(cfg)
        name = _esc(p.get("name")) if p else "Printer"
        txt = self._t("cam_title", lang, name=name)
        kb = {
            "inline_keyboard": [
                [
                    {"text": self._t("btn_snap", lang), "callback_data": "act:snap"},
                    {"text": self._t("btn_live", lang), "callback_data": "act:live"},
                ],
                [
                    {"text": self._t("btn_clip", lang), "callback_data": "act:clip"},
                ],
                [
                    {"text": self._t("btn_home", lang), "callback_data": "nav:home"},
                ],
            ]
        }
        return txt, kb

    def _screen_controls(self, cfg: OrcaCubicConfig) -> Tuple[str, Dict[str, Any]]:
        lang = self._lang(cfg)
        p, _ = self._active_printer(cfg)
        if not p:
            return self._t("no_printers", lang), {"inline_keyboard": []}
        eff = _effective_status(p)
        is_k2 = _is_kobra2_printer(p)
        idle_k2 = is_k2 and eff not in ("printing", "paused")

        lines = [
            self._t("ctrl_title", lang, name=_esc(p.get("name"))),
            self._t("dash_status", lang, status=self._status_badge(p, lang)),
        ]
        if idle_k2:
            lines.append(self._t("ctrl_k2_hint", lang))

        rows: List[List[Dict[str, str]]] = []
        if eff == "printing":
            rows.append(
                [
                    {"text": self._t("btn_pause", lang), "callback_data": "act:pause"},
                    {"text": self._t("btn_stop", lang), "callback_data": "ask:stop"},
                ]
            )
        elif eff == "paused":
            rows.append(
                [
                    {"text": self._t("btn_resume", lang), "callback_data": "act:resume"},
                    {"text": self._t("btn_stop", lang), "callback_data": "ask:stop"},
                ]
            )

        row_tf: List[Dict[str, str]] = [
            {"text": self._t("btn_temps", lang), "callback_data": "nav:temps"},
            {"text": self._t("btn_fan", lang), "callback_data": "nav:fan"},
        ]
        rows.append(row_tf)

        row_sl: List[Dict[str, str]] = [
            {"text": self._t("btn_speed", lang), "callback_data": "nav:speed"}
        ]
        if p.get("light_on") is not None:
            led_lbl = self._t("btn_led_off", lang) if p.get("light_on") else self._t("btn_led_on", lang)
            row_sl.append({"text": led_lbl, "callback_data": "act:led"})
        rows.append(row_sl)

        rows.append(
            [
                {"text": self._t("btn_back", lang), "callback_data": "nav:home"},
                {"text": self._t("btn_refresh", lang), "callback_data": "nav:ctrl"},
                {"text": self._t("btn_home", lang), "callback_data": "nav:home"},
            ]
        )
        return "\n".join(lines), {"inline_keyboard": rows}

    def _screen_temps(self, cfg: OrcaCubicConfig) -> Tuple[str, Dict[str, Any]]:
        lang = self._lang(cfg)
        p, _ = self._active_printer(cfg)
        if not p:
            return self._t("no_printers", lang), {"inline_keyboard": []}
        eff = _effective_status(p)
        idle_k2 = _is_kobra2_printer(p) and eff not in ("printing", "paused")
        nt = int(round(float(p.get("nozzle_temp") or 0)))
        tnt = int(round(float(p.get("target_nozzle_temp") or 0)))
        bt = int(round(float(p.get("bed_temp") or 0)))
        tbt = int(round(float(p.get("target_bed_temp") or 0)))

        lines = [
            self._t("temp_title", lang, name=_esc(p.get("name"))),
            self._t("temp_nozzle_row", lang, cur=nt, tgt=tnt),
            self._t("temp_bed_row", lang, cur=bt, tgt=tbt),
        ]
        rows: List[List[Dict[str, str]]] = []
        if idle_k2:
            lines.append(self._t("ctrl_k2_hint", lang))
        else:
            lines.append(self._t("temp_hint", lang))
            # Custom presets (2 per row)
            presets = list(cfg.preheat_presets or [])
            prow: List[Dict[str, str]] = []
            for pr in presets[:8]:
                n_v = int(pr.get("nozzle") or 0)
                b_v = int(pr.get("bed") or 0)
                prow.append(
                    {
                        "text": f"🔥 {pr.get('name')} ({n_v}/{b_v})",
                        "callback_data": f"temp:pre:{n_v}:{b_v}",
                    }
                )
                if len(prow) == 2:
                    rows.append(prow)
                    prow = []
            if prow:
                rows.append(prow)
            rows.append([{"text": self._t("btn_cooldown", lang), "callback_data": "temp:pre:0:0"}])
            # Stepper buttons for Nozzle and Bed
            base_n = tnt if tnt > 0 else 200
            base_b = tbt if tbt > 0 else 60
            rows.append(
                [
                    {"text": "🌡 -10°", "callback_data": f"temp:n:{max(0, base_n - 10)}"},
                    {"text": "-5°", "callback_data": f"temp:n:{max(0, base_n - 5)}"},
                    {"text": f"{base_n}°", "callback_data": f"temp:n:{base_n}"},
                    {"text": "+5°", "callback_data": f"temp:n:{min(300, base_n + 5)}"},
                    {"text": "+10°", "callback_data": f"temp:n:{min(300, base_n + 10)}"},
                ]
            )
            rows.append(
                [
                    {"text": "🛏 -10°", "callback_data": f"temp:b:{max(0, base_b - 10)}"},
                    {"text": "-5°", "callback_data": f"temp:b:{max(0, base_b - 5)}"},
                    {"text": f"{base_b}°", "callback_data": f"temp:b:{base_b}"},
                    {"text": "+5°", "callback_data": f"temp:b:{min(120, base_b + 5)}"},
                    {"text": "+10°", "callback_data": f"temp:b:{min(120, base_b + 10)}"},
                ]
            )

        rows.append(
            [
                {"text": self._t("btn_back", lang), "callback_data": "nav:ctrl"},
                {"text": self._t("btn_refresh", lang), "callback_data": "nav:temps"},
                {"text": self._t("btn_home", lang), "callback_data": "nav:home"},
            ]
        )
        return "\n".join(lines), {"inline_keyboard": rows}

    def _screen_speed(self, cfg: OrcaCubicConfig) -> Tuple[str, Dict[str, Any]]:
        lang = self._lang(cfg)
        p, _ = self._active_printer(cfg)
        if not p:
            return self._t("no_printers", lang), {"inline_keyboard": []}
        eff = _effective_status(p)
        lines = [self._t("speed_title", lang, name=_esc(p.get("name")))]
        rows: List[List[Dict[str, str]]] = []
        if eff not in ("printing", "paused"):
            lines.append(self._t("speed_need_print", lang))
        else:
            rows.append(
                [
                    {"text": self._t("speed_1", lang), "callback_data": "act:spd:1"},
                    {"text": self._t("speed_2", lang), "callback_data": "act:spd:2"},
                    {"text": self._t("speed_3", lang), "callback_data": "act:spd:3"},
                ]
            )
        rows.append(
            [
                {"text": self._t("btn_back", lang), "callback_data": "nav:ctrl"},
                {"text": self._t("btn_home", lang), "callback_data": "nav:home"},
            ]
        )
        return "\n".join(lines), {"inline_keyboard": rows}

    def _screen_fan(self, cfg: OrcaCubicConfig) -> Tuple[str, Dict[str, Any]]:
        lang = self._lang(cfg)
        p, _ = self._active_printer(cfg)
        if not p:
            return self._t("no_printers", lang), {"inline_keyboard": []}
        eff = _effective_status(p)
        idle_k2 = _is_kobra2_printer(p) and eff not in ("printing", "paused")
        lines = [
            self._t("fan_title", lang, name=_esc(p.get("name"))),
            self._t("fan_part", lang, val=int(round(float(p.get("fan_speed_pct") or 0)))),
        ]
        rows: List[List[Dict[str, str]]] = []
        if idle_k2:
            lines.append(self._t("ctrl_k2_hint", lang))
        else:
            rows.append(
                [{"text": f"{v}%", "callback_data": f"act:fan:p:{v}"} for v in (0, 25, 50, 75, 100)]
            )
            if p.get("aux_fan_pct") is not None:
                lines.append(self._t("fan_aux", lang, val=int(round(float(p.get("aux_fan_pct") or 0)))))
                rows.append(
                    [{"text": f"Aux {v}%", "callback_data": f"act:fan:a:{v}"} for v in (0, 50, 100)]
                )
            if p.get("chamber_fan_pct") is not None:
                lines.append(
                    self._t("fan_chamber", lang, val=int(round(float(p.get("chamber_fan_pct") or 0))))
                )
                rows.append(
                    [{"text": f"Ch {v}%", "callback_data": f"act:fan:c:{v}"} for v in (0, 50, 100)]
                )
        rows.append(
            [
                {"text": self._t("btn_back", lang), "callback_data": "nav:ctrl"},
                {"text": self._t("btn_refresh", lang), "callback_data": "nav:fan"},
                {"text": self._t("btn_home", lang), "callback_data": "nav:home"},
            ]
        )
        return "\n".join(lines), {"inline_keyboard": rows}

    def _screen_printers(self, cfg: OrcaCubicConfig) -> Tuple[str, Dict[str, Any]]:
        lang = self._lang(cfg)
        active, printers = self._active_printer(cfg)
        if not printers:
            return self._t("no_printers", lang), {"inline_keyboard": []}
        act_id = int(active.get("printer_id") or 0) if active else 0

        lines = [self._t("printers_title", lang)]
        rows: List[List[Dict[str, str]]] = []
        for pr in printers:
            pid = int(pr.get("printer_id") or 0)
            is_act = pid == act_id
            badge = self._status_badge(pr, lang)
            nt = int(round(float(pr.get("nozzle_temp") or 0)))
            bt = int(round(float(pr.get("bed_temp") or 0)))
            eff = _effective_status(pr)
            extra = ""
            if eff in ("printing", "paused"):
                rem = int(pr.get("remain_time_min") or 0)
                eta = f" · ~{_fmt_eta(rem)}" if rem > 0 else ""
                extra = f"\n  <code>{_progress_bar(int(pr.get('progress') or 0), 8)}</code>{eta}"
            mark = "👉 " if is_act else "• "
            lines.append(
                f"{mark}<b>{_esc(pr.get('name'))}</b> — {badge} · 🌡<code>{nt}°</code> 🛏<code>{bt}°</code>{extra}"
            )
            btn_lbl = (f"✅ {pr.get('name')}" if is_act else f"🖨 {pr.get('name')}")[:36]
            rows.append([{"text": btn_lbl, "callback_data": f"act:selp:{pid}"}])

        # Maintenance summary for active printer
        if active and cfg.maintenance_items:
            hrs = _parse_lifetime_hours(active.get("total_print_time"))
            lines.append("")
            lines.append(
                self._t("maint_header", lang, name=_esc(active.get("name")), hrs=f"{hrs:.1f}")
            )
            m_row: List[Dict[str, str]] = []
            for idx, it in enumerate(cfg.maintenance_items[:6]):
                elapsed = max(0.0, hrs - float(it.get("last_reset_h") or 0.0))
                interval = max(1, int(it.get("interval_h") or 100))
                over = elapsed >= interval
                flag = f" {self._t('maint_overdue', lang)}" if over else ""
                lines.append(
                    f"  • {_esc(it.get('name'))}: <code>{elapsed:.1f}/{interval}h</code>{flag}"
                )
                m_row.append(
                    {
                        "text": f"🔄 {str(it.get('name'))[:14]}",
                        "callback_data": f"ask:maint:{idx}",
                    }
                )
                if len(m_row) == 2:
                    rows.append(m_row)
                    m_row = []
            if m_row:
                rows.append(m_row)

        rows.append(
            [
                {"text": self._t("btn_refresh", lang), "callback_data": "nav:printers"},
                {"text": self._t("btn_home", lang), "callback_data": "nav:home"},
            ]
        )
        return "\n".join(lines), {"inline_keyboard": rows}

    def _load_files_for_source(self, cfg: OrcaCubicConfig) -> List[Dict[str, Any]]:
        client = self._client(cfg)
        if not client:
            return []
        if self._file_src == "cloud":
            try:
                files = client.get_cloud_files(page=1, limit=50)
                return [f.to_dict() if hasattr(f, "to_dict") else dict(f) for f in files]
            except Exception:
                return []
        p, _ = self._active_printer(cfg)
        if p and self._list_printer_files:
            try:
                return list(
                    self._list_printer_files(
                        int(p.get("printer_id") or 0), self._file_src, self._file_path
                    )
                    or []
                )
            except Exception:
                return []
        return []

    def _screen_files(
        self, cfg: OrcaCubicConfig, reload_list: bool = True
    ) -> Tuple[str, Dict[str, Any]]:
        lang = self._lang(cfg)
        p, _ = self._active_printer(cfg)
        tfids = list(p.get("type_function_ids") or []) if p else []
        has_fm = 2 in tfids
        if not has_fm and self._file_src != "cloud":
            self._file_src = "cloud"
            self._file_path = "/"

        if reload_list:
            self._file_cache = self._load_files_for_source(cfg)

        src_lbl = {
            "cloud": self._t("btn_src_cloud", lang),
            "local": self._t("btn_src_local", lang),
            "udisk": self._t("btn_src_udisk", lang),
        }.get(self._file_src, self._file_src)

        lines = [self._t("files_title", lang, src=src_lbl)]
        if self._file_src != "cloud":
            lines.append(self._t("files_path", lang, path=_esc(self._file_path)))

        rows: List[List[Dict[str, str]]] = []
        src_row = [{"text": ("• " if self._file_src == "cloud" else "") + self._t("btn_src_cloud", lang), "callback_data": "fsrc:cloud"}]
        if has_fm:
            src_row.append({"text": ("• " if self._file_src == "local" else "") + self._t("btn_src_local", lang), "callback_data": "fsrc:local"})
            src_row.append({"text": ("• " if self._file_src == "udisk" else "") + self._t("btn_src_udisk", lang), "callback_data": "fsrc:udisk"})
        rows.append(src_row)

        if self._file_src != "cloud" and self._file_path not in ("", "/"):
            rows.append([{"text": self._t("btn_dir_up", lang), "callback_data": "fdir:up"}])

        per_page = 6
        total = len(self._file_cache)
        pages = max(1, (total + per_page - 1) // per_page)
        self._file_page = max(0, min(self._file_page, pages - 1))
        chunk = self._file_cache[self._file_page * per_page : (self._file_page + 1) * per_page]

        if not chunk:
            lines.append(self._t("files_empty", lang))
        else:
            for i, f in enumerate(chunk):
                idx = self._file_page * per_page + i
                name = str(f.get("name") or f.get("filename") or "file")
                is_dir = bool(f.get("is_dir"))
                icon = "📂" if is_dir else "📄"
                cb = f"fdir:{idx}" if is_dir else f"fdet:{idx}"
                rows.append([{"text": f"{icon} {name[:36]}", "callback_data": cb}])

        if pages > 1:
            nav_p: List[Dict[str, str]] = []
            if self._file_page > 0:
                nav_p.append({"text": "⬅️", "callback_data": f"fpage:{self._file_page - 1}"})
            nav_p.append({"text": f"{self._file_page + 1}/{pages}", "callback_data": "noop"})
            if self._file_page + 1 < pages:
                nav_p.append({"text": "➡️", "callback_data": f"fpage:{self._file_page + 1}"})
            rows.append(nav_p)

        rows.append(
            [
                {"text": self._t("btn_refresh", lang), "callback_data": "nav:files"},
                {"text": self._t("btn_home", lang), "callback_data": "nav:home"},
            ]
        )
        return "\n".join(lines), {"inline_keyboard": rows}

    def _screen_file_detail(self, cfg: OrcaCubicConfig, idx: int) -> Tuple[str, Dict[str, Any]]:
        lang = self._lang(cfg)
        if idx < 0 or idx >= len(self._file_cache):
            return self._screen_files(cfg, reload_list=False)
        f = self._file_cache[idx]
        name = str(f.get("name") or f.get("filename") or "file")
        size = f"{f.get('size_mb')} MB" if f.get("size_mb") is not None else "—"
        date = str(f.get("created_at") or "—")
        txt = self._t("file_detail", lang, name=_esc(name), size=_esc(size), date=_esc(date))
        kb = {
            "inline_keyboard": [
                [
                    {"text": self._t("btn_print", lang), "callback_data": f"ask:fprint:{idx}"},
                    {"text": self._t("btn_delete", lang), "callback_data": f"ask:fdel:{idx}"},
                ],
                [
                    {"text": self._t("btn_back", lang), "callback_data": "nav:files_cached"},
                    {"text": self._t("btn_home", lang), "callback_data": "nav:home"},
                ],
            ]
        }
        return txt, kb

    def _screen_history(
        self, cfg: OrcaCubicConfig, reload_list: bool = True
    ) -> Tuple[str, Dict[str, Any]]:
        lang = self._lang(cfg)
        if reload_list:
            client = self._client(cfg)
            if client:
                try:
                    self._hist_cache = list(client.get_print_history(limit=40) or [])
                except Exception:
                    self._hist_cache = []
            else:
                self._hist_cache = []

        now_ts = time.time()
        cutoff = 0.0
        if self._hist_period == "7d":
            cutoff = now_ts - 7 * 86400
        elif self._hist_period == "30d":
            cutoff = now_ts - 30 * 86400

        filtered = [
            it
            for it in self._hist_cache
            if cutoff <= 0 or _parse_created_ts(it.get("created_at")) >= cutoff
        ]
        total = len(filtered)
        ok_cnt = sum(1 for it in filtered if str(it.get("status") or "").lower() == "finished")
        rate = int(round((ok_cnt / total) * 100)) if total else 0
        tot_min = sum(int(it.get("print_time_min") or 0) for it in filtered)
        tot_mat = sum(_parse_material_m(it.get("material_used")) for it in filtered)

        p_lbl = {
            "7d": self._t("btn_p_7d", lang),
            "30d": self._t("btn_p_30d", lang),
            "all": self._t("btn_p_all", lang),
        }.get(self._hist_period, self._hist_period)

        lines = [
            self._t("hist_title", lang, period=p_lbl),
            self._t(
                "hist_stats",
                lang,
                total=total,
                rate=rate,
                time=_fmt_duration(tot_min, lang),
                mat=f"{tot_mat:.1f}",
            ),
            "",
        ]
        rows: List[List[Dict[str, str]]] = [
            [
                {"text": ("• " if self._hist_period == "7d" else "") + self._t("btn_p_7d", lang), "callback_data": "hper:7d"},
                {"text": ("• " if self._hist_period == "30d" else "") + self._t("btn_p_30d", lang), "callback_data": "hper:30d"},
                {"text": ("• " if self._hist_period == "all" else "") + self._t("btn_p_all", lang), "callback_data": "hper:all"},
            ]
        ]

        per_page = 5
        pages = max(1, (total + per_page - 1) // per_page)
        self._hist_page = max(0, min(self._hist_page, pages - 1))
        chunk = filtered[self._hist_page * per_page : (self._hist_page + 1) * per_page]

        if not chunk:
            lines.append(self._t("hist_empty", lang))
        else:
            for it in chunk:
                st = str(it.get("status") or "").lower()
                icon = "✅" if st == "finished" else ("❌" if st in ("failed", "cancelled") else "🟠")
                fn = str(it.get("gcode_name") or it.get("filename") or it.get("name") or "print")
                dur = _fmt_duration(int(it.get("print_time_min") or 0), lang)
                mat = str(it.get("material_used") or "")
                mat_s = f" · {mat}" if mat else ""
                lines.append(f"{icon} <b>{_esc(fn[:34])}</b>\n  <code>{dur}{_esc(mat_s)}</code> · <code>{_esc(it.get('created_at') or '')}</code>")
                fid = int(it.get("file_id") or 0)
                if fid > 0:
                    rows.append([{"text": f"🔁 {fn[:28]}", "callback_data": f"ask:hrep:{fid}"}])

        if pages > 1:
            nav_h: List[Dict[str, str]] = []
            if self._hist_page > 0:
                nav_h.append({"text": "⬅️", "callback_data": f"hpage:{self._hist_page - 1}"})
            nav_h.append({"text": f"{self._hist_page + 1}/{pages}", "callback_data": "noop"})
            if self._hist_page + 1 < pages:
                nav_h.append({"text": "➡️", "callback_data": f"hpage:{self._hist_page + 1}"})
            rows.append(nav_h)

        rows.append(
            [
                {"text": self._t("btn_refresh", lang), "callback_data": "nav:hist"},
                {"text": self._t("btn_home", lang), "callback_data": "nav:home"},
            ]
        )
        return "\n".join(lines), {"inline_keyboard": rows}

    def _screen_ace(self, cfg: OrcaCubicConfig) -> Tuple[str, Dict[str, Any]]:
        lang = self._lang(cfg)
        p, _ = self._active_printer(cfg)
        if not p:
            return self._t("no_printers", lang), {"inline_keyboard": []}
        boxes = list(p.get("multi_color_box") or [])
        if not boxes:
            return self._t("ace_none", lang), {
                "inline_keyboard": [[{"text": self._t("btn_home", lang), "callback_data": "nav:home"}]]
            }

        lines = [self._t("ace_title", lang, name=_esc(p.get("name")))]
        rows: List[List[Dict[str, str]]] = []
        dryable_boxes = [
            b for b_i, b in enumerate(boxes)
            if int(b.get("id") if b.get("id") is not None else b_i) >= 0
        ]
        ace_num = 0
        for b_idx, box in enumerate(boxes):
            box_id = int(box.get("id") if box.get("id") is not None else b_idx)
            if box_id >= 0:
                ace_num += 1
                dry_st = box.get("drying_status") or {}
                dry_lbl = "ON" if dry_st.get("status") else "OFF"
                if dry_st.get("temp"):
                    dry_lbl += f" ({dry_st.get('temp')}°C)"
                if len(dryable_boxes) > 1:
                    lines.append(f"<b>ACE #{ace_num}</b> — " + self._t("ace_dry_status", lang, status=dry_lbl))
                else:
                    lines.append(self._t("ace_dry_status", lang, status=dry_lbl))
            lines.append(self._t("ace_slot_pick", lang))
            slots = list(box.get("slots") or [])
            srow: List[Dict[str, str]] = []
            for s_idx, sl in enumerate(slots):
                sid = int(sl.get("index") if sl.get("index") is not None else s_idx)
                raw_mat = str(sl.get("type") or sl.get("material_type") or "").strip()
                edit_st = sl.get("edit_status")
                slot_st = sl.get("status")
                is_empty = (
                    not raw_mat
                    or (edit_st is not None and str(edit_st) == "2")
                    or (slot_st is not None and str(slot_st) != "5")
                )
                mat = "—" if is_empty else raw_mat
                disp_num = (b_idx * 4 + sid + 1) if len(boxes) > 1 else (sid + 1)
                srow.append(
                    {
                        "text": f"#{disp_num} {mat}",
                        "callback_data": f"ace:sl:{box_id}:{sid}",
                    }
                )
                if len(srow) == 2:
                    rows.append(srow)
                    srow = []
            if srow:
                rows.append(srow)
            if box_id >= 0:
                dry_btn_txt = (
                    f"{self._t('btn_drying', lang)} (ACE #{ace_num})"
                    if len(dryable_boxes) > 1
                    else self._t("btn_drying", lang)
                )
                rows.append([{"text": dry_btn_txt, "callback_data": f"ace:dry:{box_id}"}])

        rows.append(
            [
                {"text": self._t("btn_refresh", lang), "callback_data": "nav:ace"},
                {"text": self._t("btn_home", lang), "callback_data": "nav:home"},
            ]
        )
        return "\n".join(lines), {"inline_keyboard": rows}

    def _screen_ace_dry(self, cfg: OrcaCubicConfig, box_id: int) -> Tuple[str, Dict[str, Any]]:
        lang = self._lang(cfg)
        p, _ = self._active_printer(cfg)
        name = _esc(p.get("name")) if p else "Printer"
        txt = self._t(
            "ace_dry_title", lang, name=name, temp=self._ace_dry_temp, dur=self._ace_dry_dur
        )
        kb = {
            "inline_keyboard": [
                [{"text": f"{t}°C", "callback_data": f"ace:dt:{box_id}:{t}"} for t in (45, 50, 55, 65)],
                [{"text": f"{h}h", "callback_data": f"ace:dd:{box_id}:{h * 60}"} for h in (2, 4, 6, 8)],
                [
                    {"text": self._t("btn_dry_start", lang), "callback_data": f"ace:dgo:{box_id}:1"},
                    {"text": self._t("btn_dry_stop", lang), "callback_data": f"ace:dgo:{box_id}:0"},
                ],
                [
                    {"text": self._t("btn_back", lang), "callback_data": "nav:ace"},
                    {"text": self._t("btn_home", lang), "callback_data": "nav:home"},
                ],
            ]
        }
        return txt, kb

    def _screen_settings(self, cfg: OrcaCubicConfig) -> Tuple[str, Dict[str, Any]]:
        lang = self._lang(cfg)
        txt = self._t("cfg_title", lang, ver=__version__)
        p, _ = self._active_printer(cfg)
        pname = str(p.get("name") or "Printer")[:20] if p else "Printer"

        def _chk(v: bool) -> str:
            return "✅" if v else "⬜"

        rows: List[List[Dict[str, str]]] = [
            [
                {"text": self._t("cfg_lang", lang), "callback_data": "cfg:lang"},
                {"text": f"{_chk(cfg.telegram_snap_auto_open)} {self._t('cfg_snap_auto', lang)}", "callback_data": "cfg:tog:telegram_snap_auto_open"},
            ],
            [
                {"text": f"{_chk(cfg.notify_on_finish)} {self._t('cfg_n_fin', lang)}", "callback_data": "cfg:tog:notify_on_finish"},
                {"text": f"{_chk(cfg.notify_on_pause)} {self._t('cfg_n_pause', lang)}", "callback_data": "cfg:tog:notify_on_pause"},
            ],
            [
                {"text": f"{_chk(cfg.notify_on_error)} {self._t('cfg_n_err', lang)}", "callback_data": "cfg:tog:notify_on_error"},
            ],
        ]
        if p:
            rows.append([{"text": self._t("cfg_printer_opts", lang, name=pname), "callback_data": "nav:ptask"}])
        rows.append([{"text": self._t("btn_home", lang), "callback_data": "nav:home"}])
        return txt, {"inline_keyboard": rows}

    def _screen_printer_task_settings(self, cfg: OrcaCubicConfig) -> Tuple[str, Dict[str, Any]]:
        lang = self._lang(cfg)
        p, _ = self._active_printer(cfg)
        pname = _esc(p.get("name") if p else "Printer")
        txt = self._t("cfg_ptask_title", lang, name=pname)
        is_k2 = _is_kobra2_printer(p) if p else False
        has_ace = bool(p and p.get("multi_color_box"))

        def _chk(v: bool) -> str:
            return "✅" if v else "⬜"

        rows: List[List[Dict[str, str]]] = [
            [
                {"text": f"{_chk(cfg.task_auto_leveling)} {self._t('cfg_task_lvl', lang)}", "callback_data": "cfg:ptog:task_auto_leveling"},
                {"text": f"{_chk(cfg.timelapse_auto)} {self._t('cfg_task_tl_auto', lang)}", "callback_data": "cfg:ptog:timelapse_auto"},
            ]
        ]
        if not is_k2:
            rows.append(
                [
                    {"text": f"{_chk(cfg.task_ai_detect)} {self._t('cfg_task_ai', lang)}", "callback_data": "cfg:ptog:task_ai_detect"},
                    {"text": f"{_chk(cfg.task_flow_calibration)} {self._t('cfg_task_flow', lang)}", "callback_data": "cfg:ptog:task_flow_calibration"},
                ]
            )
            rows.append(
                [
                    {"text": f"{_chk(cfg.task_vibration_comp)} {self._t('cfg_task_vib', lang)}", "callback_data": "cfg:ptog:task_vibration_comp"},
                    {"text": f"{_chk(cfg.task_camera_timelapse)} {self._t('cfg_task_tl', lang)}", "callback_data": "cfg:ptog:task_camera_timelapse"},
                ]
            )
        if has_ace:
            rows.append(
                [
                    {"text": f"{_chk(cfg.ace_auto_map)} {self._t('cfg_task_ace', lang)}", "callback_data": "cfg:ptog:ace_auto_map"},
                ]
            )
        rows.append(
            [
                {"text": self._t("btn_back", lang), "callback_data": "nav:cfg"},
                {"text": self._t("btn_home", lang), "callback_data": "nav:home"},
            ]
        )
        return txt, {"inline_keyboard": rows}

    # ── Message & Callback dispatch ──────────────────────────────────────

    def _handle_message(
        self, token: str, chat_id: str, text: str, cfg: OrcaCubicConfig
    ) -> None:
        raw = text.strip()
        cmd = raw.split()[0].lower().split("@")[0] if raw else ""

        # First-run language onboarding
        if cmd == "/lang" or (cmd == "/start" and not cfg.telegram_bot_lang):
            t_msg, kb = self._screen_lang_picker()
            send_telegram_message(token, chat_id, t_msg, reply_markup=kb)
            return

        if not cfg.telegram_bot_lang:
            t_msg, kb = self._screen_lang_picker()
            send_telegram_message(token, chat_id, t_msg, reply_markup=kb)
            return

        lang = self._lang(cfg)
        # Match persistent ReplyKeyboard buttons (both RU & EN labels)
        if raw in (TG_I18N["ru"]["kb_status"], TG_I18N["en"]["kb_status"]) or cmd in ("/start", "/menu", "/status"):
            t_msg, kb = self._screen_home(cfg, force_refresh=(cmd == "/status"))
            send_telegram_message(token, chat_id, t_msg, reply_markup=kb)
            if cmd == "/start":
                send_telegram_message(token, chat_id, "⌨️", reply_markup=self._reply_keyboard(lang))
            return
        if raw in (TG_I18N["ru"]["kb_snap"], TG_I18N["en"]["kb_snap"]) or cmd == "/snap":
            self._send_snapshot(token, chat_id, cfg)
            return
        if raw in (TG_I18N["ru"]["kb_ctrl"], TG_I18N["en"]["kb_ctrl"]):
            t_msg, kb = self._screen_controls(cfg)
            send_telegram_message(token, chat_id, t_msg, reply_markup=kb)
            return
        if raw in (TG_I18N["ru"]["kb_files"], TG_I18N["en"]["kb_files"]) or cmd == "/files":
            t_msg, kb = self._screen_files(cfg, reload_list=True)
            send_telegram_message(token, chat_id, t_msg, reply_markup=kb)
            return
        if raw in (TG_I18N["ru"]["kb_printers"], TG_I18N["en"]["kb_printers"]) or cmd == "/printers":
            t_msg, kb = self._screen_printers(cfg)
            send_telegram_message(token, chat_id, t_msg, reply_markup=kb)
            return
        if raw in (TG_I18N["ru"]["kb_settings"], TG_I18N["en"]["kb_settings"]) or cmd == "/settings":
            t_msg, kb = self._screen_settings(cfg)
            send_telegram_message(token, chat_id, t_msg, reply_markup=kb)
            return
        if cmd == "/history":
            t_msg, kb = self._screen_history(cfg, reload_list=True)
            send_telegram_message(token, chat_id, t_msg, reply_markup=kb)
            return
        if cmd == "/temp":
            parts = raw.split()
            if len(parts) >= 3:
                try:
                    n_v = max(0, min(300, int(parts[1])))
                    b_v = max(0, min(120, int(parts[2])))
                    self._apply_preheat_or_confirm(token, chat_id, 0, cfg, n_v, b_v)
                    return
                except ValueError:
                    pass
            t_msg, kb = self._screen_temps(cfg)
            send_telegram_message(token, chat_id, t_msg, reply_markup=kb)
            return

        # Fallback: show Home menu + ensure ReplyKeyboard
        t_msg, kb = self._screen_home(cfg)
        send_telegram_message(token, chat_id, t_msg, reply_markup=kb)

    def _send_snapshot(self, token: str, chat_id: str, cfg: OrcaCubicConfig) -> None:
        lang = self._lang(cfg)
        send_telegram_message(token, chat_id, self._t("snap_wait", lang))
        png_bytes, reason = self._request_snapshot(bool(cfg.telegram_snap_auto_open))
        if not png_bytes:
            if reason == "camera_closed":
                send_telegram_message(token, chat_id, self._t("snap_closed", lang))
            else:
                send_telegram_message(token, chat_id, self._t("snap_timeout", lang))
            return
        p, _ = self._active_printer(cfg)
        if p:
            eff = _effective_status(p)
            prog = f" · <code>{int(p.get('progress') or 0)}%</code>" if eff in ("printing", "paused") else ""
            cap = self._t(
                "snap_caption",
                lang,
                name=_esc(p.get("name")),
                status=self._status_badge(p, lang),
                nt=int(round(float(p.get("nozzle_temp") or 0))),
                tnt=int(round(float(p.get("target_nozzle_temp") or 0))),
                bt=int(round(float(p.get("bed_temp") or 0))),
                tbt=int(round(float(p.get("target_bed_temp") or 0))),
                prog=prog,
            )
        else:
            cap = "📸 OrcaCubic"
        media_kb = {
            "inline_keyboard": [
                [
                    {"text": self._t("btn_snap", lang), "callback_data": "act:snap"},
                    {"text": self._t("btn_live", lang), "callback_data": "act:live"},
                    {"text": self._t("btn_clip", lang), "callback_data": "act:clip"},
                ]
            ]
        }
        ok, err = send_telegram_photo(token, chat_id, png_bytes, caption=cap, reply_markup=media_kb)
        if not ok:
            send_telegram_message(token, chat_id, self._t("err_prefix", lang, err=_esc(err)))

    def _media_caption(self, key: str, cfg: OrcaCubicConfig, elapsed: str = "") -> str:
        lang = self._lang(cfg)
        p, _ = self._active_printer(cfg)
        if not p:
            return "📸 OrcaCubic"
        eff = _effective_status(p)
        prog = f" · <code>{int(p.get('progress') or 0)}%</code>" if eff in ("printing", "paused") else ""
        return self._t(
            key,
            lang,
            elapsed=elapsed,
            name=_esc(p.get("name")),
            status=self._status_badge(p, lang),
            nt=int(round(float(p.get("nozzle_temp") or 0))),
            tnt=int(round(float(p.get("target_nozzle_temp") or 0))),
            bt=int(round(float(p.get("bed_temp") or 0))),
            tbt=int(round(float(p.get("target_bed_temp") or 0))),
            prog=prog,
        )

    def _start_live_stream(
        self, token: str, chat_id: str, cfg: OrcaCubicConfig, edit_msg_id: int = 0
    ) -> None:
        lang = self._lang(cfg)
        client = self._client(cfg)
        p, _ = self._active_printer(cfg)
        if not client or not p:
            send_telegram_message(token, chat_id, self._t("no_token", lang))
            return
        try:
            pid = int(p.get("printer_id") or 0)
            session = open_camera_session(client, pid)
            nt = int(round(float(p.get("nozzle_temp") or 0)))
            tnt = int(round(float(p.get("target_nozzle_temp") or 0)))
            bt = int(round(float(p.get("bed_temp") or 0)))
            tbt = int(round(float(p.get("target_bed_temp") or 0)))
            eff = _effective_status(p)
            prog = f" · {int(p.get('progress') or 0)}%" if eff in ("printing", "paused") else ""
            meta = f"{nt}°/{tnt}°C · Bed {bt}°/{tbt}°C{prog}"
            tf = (cfg.camera_transforms or {}).get(str(pid)) or {}
            payload = {
                "name": str(p.get("name") or "Anycubic"),
                "meta": meta,
                "tf": tf,
                "session": session,
            }
            raw_json = json.dumps(payload, separators=(",", ":"), ensure_ascii=False).encode("utf-8")
            frag = base64.urlsafe_b64encode(raw_json).decode("ascii").rstrip("=")
            live_url = f"{_LIVE_WEBAPP_URL}#oc={frag}"
            kb = {
                "inline_keyboard": [
                    [{"text": self._t("btn_live_open", lang), "web_app": {"url": live_url}}],
                    [
                        {"text": self._t("btn_live_ref", lang), "callback_data": "act:live_ref"},
                        {"text": self._t("btn_snap", lang), "callback_data": "act:snap"},
                        {"text": self._t("btn_clip", lang), "callback_data": "act:clip"},
                    ],
                ]
            }
            txt = self._t("live_ready", lang, name=_esc(p.get("name")))
            if edit_msg_id:
                edit_telegram_message(token, chat_id, edit_msg_id, txt, reply_markup=kb)
            else:
                send_telegram_message(token, chat_id, txt, reply_markup=kb)
        except AnycubicError as exc:
            send_telegram_message(token, chat_id, self._t("err_prefix", lang, err=_esc(str(exc))))
        except Exception as exc:
            send_telegram_message(token, chat_id, self._t("err_prefix", lang, err=_esc(type(exc).__name__)))

    def _send_clip(self, token: str, chat_id: str, cfg: OrcaCubicConfig) -> None:
        lang = self._lang(cfg)
        if not self._request_clip:
            send_telegram_message(token, chat_id, self._t("clip_failed", lang))
            return
        send_telegram_message(token, chat_id, self._t("clip_wait", lang))
        video_bytes, ext, reason = self._request_clip(bool(cfg.telegram_snap_auto_open), 8)
        if not video_bytes:
            msg_key = "snap_closed" if reason == "camera_closed" else "clip_failed"
            send_telegram_message(token, chat_id, self._t(msg_key, lang))
            return
        cap = self._media_caption("clip_caption", cfg)
        media_kb = {
            "inline_keyboard": [
                [
                    {"text": self._t("btn_snap", lang), "callback_data": "act:snap"},
                    {"text": self._t("btn_live", lang), "callback_data": "act:live"},
                    {"text": self._t("btn_clip", lang), "callback_data": "act:clip"},
                ]
            ]
        }
        ok, err = send_telegram_video(
            token, chat_id, video_bytes, ext=ext, caption=cap, reply_markup=media_kb
        )
        if not ok:
            send_telegram_message(token, chat_id, self._t("err_prefix", lang, err=_esc(err)))

    def _apply_preheat_or_confirm(
        self,
        token: str,
        chat_id: str,
        msg_id: int,
        cfg: OrcaCubicConfig,
        n_v: int,
        b_v: int,
        confirmed: bool = False,
    ) -> str:
        lang = self._lang(cfg)
        p, _ = self._active_printer(cfg)
        client = self._client(cfg)
        if not p or not client:
            return self._t("no_token", lang)
        eff = _effective_status(p)
        if eff in ("printing", "paused") and not confirmed:
            txt = self._t("confirm_temp", lang, name=_esc(p.get("name")), n=n_v, b=b_v)
            kb = {
                "inline_keyboard": [
                    [
                        {"text": self._t("btn_confirm", lang), "callback_data": f"do:pre:{n_v}:{b_v}"},
                        {"text": self._t("btn_cancel", lang), "callback_data": "nav:temps"},
                    ]
                ]
            }
            if msg_id:
                edit_telegram_message(token, chat_id, msg_id, txt, reply_markup=kb)
            else:
                send_telegram_message(token, chat_id, txt, reply_markup=kb)
            return ""
        pid = int(p.get("printer_id") or 0)
        proj = self._active_project_id(client, p)
        client.preheat_printer(pid, n_v, b_v, active_project_id=proj)
        return self._t("done_sent", lang)

    def _handle_callback(
        self,
        token: str,
        chat_id: str,
        msg_id: int,
        cb_id: str,
        data: str,
        cfg: OrcaCubicConfig,
    ) -> None:
        lang = self._lang(cfg)
        if data == "noop":
            answer_telegram_callback(token, cb_id)
            return

        # Language selection
        if data.startswith("lang:"):
            new_lang = "ru" if data == "lang:ru" else "en"
            cfg.telegram_bot_lang = new_lang
            self._save_cfg(cfg)
            if self._on_config_changed:
                self._on_config_changed()
            self._register_commands(token, new_lang)
            answer_telegram_callback(token, cb_id, self._t("lang_saved", new_lang))
            t_msg, kb = self._screen_home(cfg)
            edit_telegram_message(token, chat_id, msg_id, t_msg, reply_markup=kb)
            send_telegram_message(
                token,
                chat_id,
                self._t("lang_saved", new_lang),
                reply_markup=self._reply_keyboard(new_lang),
            )
            return

        # Navigation
        if data == "nav:home" or data == "nav:home_ref":
            answer_telegram_callback(token, cb_id)
            t_msg, kb = self._screen_home(cfg, force_refresh=(data == "nav:home_ref"))
            edit_telegram_message(token, chat_id, msg_id, t_msg, reply_markup=kb)
            return
        if data == "nav:ctrl":
            answer_telegram_callback(token, cb_id)
            t_msg, kb = self._screen_controls(cfg)
            edit_telegram_message(token, chat_id, msg_id, t_msg, reply_markup=kb)
            return
        if data == "nav:cam":
            answer_telegram_callback(token, cb_id)
            t_msg, kb = self._screen_camera(cfg)
            edit_telegram_message(token, chat_id, msg_id, t_msg, reply_markup=kb)
            return
        if data == "nav:temps":
            answer_telegram_callback(token, cb_id)
            t_msg, kb = self._screen_temps(cfg)
            edit_telegram_message(token, chat_id, msg_id, t_msg, reply_markup=kb)
            return
        if data == "nav:speed":
            answer_telegram_callback(token, cb_id)
            t_msg, kb = self._screen_speed(cfg)
            edit_telegram_message(token, chat_id, msg_id, t_msg, reply_markup=kb)
            return
        if data == "nav:fan":
            answer_telegram_callback(token, cb_id)
            t_msg, kb = self._screen_fan(cfg)
            edit_telegram_message(token, chat_id, msg_id, t_msg, reply_markup=kb)
            return
        if data == "nav:printers":
            answer_telegram_callback(token, cb_id)
            t_msg, kb = self._screen_printers(cfg)
            edit_telegram_message(token, chat_id, msg_id, t_msg, reply_markup=kb)
            return
        if data in ("nav:files", "nav:files_cached"):
            answer_telegram_callback(token, cb_id)
            t_msg, kb = self._screen_files(cfg, reload_list=(data == "nav:files"))
            edit_telegram_message(token, chat_id, msg_id, t_msg, reply_markup=kb)
            return
        if data == "nav:hist":
            answer_telegram_callback(token, cb_id)
            t_msg, kb = self._screen_history(cfg, reload_list=True)
            edit_telegram_message(token, chat_id, msg_id, t_msg, reply_markup=kb)
            return
        if data == "nav:ace":
            answer_telegram_callback(token, cb_id)
            t_msg, kb = self._screen_ace(cfg)
            edit_telegram_message(token, chat_id, msg_id, t_msg, reply_markup=kb)
            return
        if data == "nav:cfg":
            answer_telegram_callback(token, cb_id)
            t_msg, kb = self._screen_settings(cfg)
            edit_telegram_message(token, chat_id, msg_id, t_msg, reply_markup=kb)
            return
        if data == "nav:ptask":
            answer_telegram_callback(token, cb_id)
            t_msg, kb = self._screen_printer_task_settings(cfg)
            edit_telegram_message(token, chat_id, msg_id, t_msg, reply_markup=kb)
            return

        # Snapshot / Live / Clip
        if data == "act:snap":
            answer_telegram_callback(token, cb_id, self._t("snap_wait", lang))
            self._send_snapshot(token, chat_id, cfg)
            return
        if data == "act:live":
            answer_telegram_callback(token, cb_id, self._t("live_starting", lang))
            self._start_live_stream(token, chat_id, cfg, edit_msg_id=0)
            return
        if data == "act:live_ref":
            answer_telegram_callback(token, cb_id, self._t("live_starting", lang))
            self._start_live_stream(token, chat_id, cfg, edit_msg_id=msg_id)
            return
        if data == "act:clip":
            answer_telegram_callback(token, cb_id, self._t("clip_wait", lang))
            self._send_clip(token, chat_id, cfg)
            return

        # Print control actions
        try:
            client = self._client(cfg)
            p, printers = self._active_printer(cfg)

            if data == "act:pause" and client and p:
                pid = int(p.get("printer_id") or 0)
                client.pause_print(pid, self._active_project_id(client, p))
                answer_telegram_callback(token, cb_id, self._t("done_sent", lang))
                t_msg, kb = self._screen_controls(cfg)
                edit_telegram_message(token, chat_id, msg_id, t_msg, reply_markup=kb)
                return

            if data == "act:resume" and client and p:
                pid = int(p.get("printer_id") or 0)
                client.resume_print(pid, self._active_project_id(client, p))
                answer_telegram_callback(token, cb_id, self._t("done_sent", lang))
                t_msg, kb = self._screen_controls(cfg)
                edit_telegram_message(token, chat_id, msg_id, t_msg, reply_markup=kb)
                return

            if data == "ask:stop" and p:
                answer_telegram_callback(token, cb_id)
                txt = self._t("confirm_stop", lang, name=_esc(p.get("name")))
                kb = {
                    "inline_keyboard": [
                        [
                            {"text": self._t("btn_confirm", lang), "callback_data": "do:stop"},
                            {"text": self._t("btn_cancel", lang), "callback_data": "nav:ctrl"},
                        ]
                    ]
                }
                edit_telegram_message(token, chat_id, msg_id, txt, reply_markup=kb)
                return

            if data == "do:stop" and client and p:
                pid = int(p.get("printer_id") or 0)
                client.stop_print(pid, self._active_project_id(client, p))
                answer_telegram_callback(token, cb_id, self._t("done_sent", lang))
                t_msg, kb = self._screen_home(cfg, force_refresh=True)
                edit_telegram_message(token, chat_id, msg_id, t_msg, reply_markup=kb)
                return

            if data == "act:led" and client and p:
                pid = int(p.get("printer_id") or 0)
                client.set_printer_light(pid, not bool(p.get("light_on")))
                answer_telegram_callback(token, cb_id, self._t("done_sent", lang))
                t_msg, kb = self._screen_controls(cfg)
                edit_telegram_message(token, chat_id, msg_id, t_msg, reply_markup=kb)
                return

            if data.startswith("act:spd:") and client and p:
                spd = int(data.split(":")[2])
                pid = int(p.get("printer_id") or 0)
                client.update_print_settings(pid, self._active_project_id(client, p), {"print_speed_mode": spd})
                answer_telegram_callback(token, cb_id, self._t("done_sent", lang))
                t_msg, kb = self._screen_speed(cfg)
                edit_telegram_message(token, chat_id, msg_id, t_msg, reply_markup=kb)
                return

            if data.startswith("act:fan:") and client and p:
                _, _, kind, val_s = data.split(":")
                pct = max(0, min(100, int(val_s)))
                pid = int(p.get("printer_id") or 0)
                proj = self._active_project_id(client, p)
                if kind == "p":
                    if proj > 0:
                        client.update_print_settings(pid, proj, {"fan_speed_pct": pct})
                    else:
                        client.set_fan_speed(pid, pct)
                elif kind == "a":
                    client.set_aux_fan_speed(pid, pct)
                elif kind == "c":
                    client.set_chamber_fan_speed(pid, pct)
                answer_telegram_callback(token, cb_id, self._t("done_sent", lang))
                t_msg, kb = self._screen_fan(cfg)
                edit_telegram_message(token, chat_id, msg_id, t_msg, reply_markup=kb)
                return

            # Temperatures & preheat
            if data.startswith("temp:pre:"):
                _, _, ns, bs = data.split(":")
                res = self._apply_preheat_or_confirm(token, chat_id, msg_id, cfg, int(ns), int(bs), confirmed=False)
                answer_telegram_callback(token, cb_id, res)
                if res:
                    t_msg, kb = self._screen_temps(cfg)
                    edit_telegram_message(token, chat_id, msg_id, t_msg, reply_markup=kb)
                return

            if data.startswith("do:pre:"):
                _, _, ns, bs = data.split(":")
                res = self._apply_preheat_or_confirm(token, chat_id, msg_id, cfg, int(ns), int(bs), confirmed=True)
                answer_telegram_callback(token, cb_id, res)
                t_msg, kb = self._screen_temps(cfg)
                edit_telegram_message(token, chat_id, msg_id, t_msg, reply_markup=kb)
                return

            if data.startswith("temp:n:") and client and p:
                nv = max(0, min(300, int(data.split(":")[2])))
                pid = int(p.get("printer_id") or 0)
                proj = self._active_project_id(client, p)
                if proj > 0:
                    client.update_print_settings(pid, proj, {"target_nozzle_temp": nv})
                else:
                    client.set_temperature(pid, target_nozzle_temp=nv)
                answer_telegram_callback(token, cb_id, f"🌡 {nv}°C")
                t_msg, kb = self._screen_temps(cfg)
                edit_telegram_message(token, chat_id, msg_id, t_msg, reply_markup=kb)
                return

            if data.startswith("temp:b:") and client and p:
                bv = max(0, min(120, int(data.split(":")[2])))
                pid = int(p.get("printer_id") or 0)
                proj = self._active_project_id(client, p)
                if proj > 0:
                    client.update_print_settings(pid, proj, {"target_hotbed_temp": bv})
                else:
                    client.set_temperature(pid, target_hotbed_temp=bv)
                answer_telegram_callback(token, cb_id, f"🛏 {bv}°C")
                t_msg, kb = self._screen_temps(cfg)
                edit_telegram_message(token, chat_id, msg_id, t_msg, reply_markup=kb)
                return

            # Switch active printer
            if data.startswith("act:selp:"):
                pid = int(data.split(":")[2])
                cfg.printer_id = pid
                for pr in printers:
                    if int(pr.get("printer_id") or 0) == pid:
                        cfg.printer_name = str(pr.get("name") or "")
                        break
                self._save_cfg(cfg)
                if self._on_config_changed:
                    self._on_config_changed()
                answer_telegram_callback(token, cb_id, self._t("done_sent", lang))
                t_msg, kb = self._screen_printers(cfg)
                edit_telegram_message(token, chat_id, msg_id, t_msg, reply_markup=kb)
                return

            # Maintenance reset
            if data.startswith("ask:maint:") and p:
                idx = int(data.split(":")[2])
                if 0 <= idx < len(cfg.maintenance_items):
                    it = cfg.maintenance_items[idx]
                    hrs = _parse_lifetime_hours(p.get("total_print_time"))
                    txt = self._t("confirm_maint", lang, item=_esc(it.get("name")), hrs=f"{hrs:.1f}")
                    kb = {
                        "inline_keyboard": [
                            [
                                {"text": self._t("btn_confirm", lang), "callback_data": f"do:maint:{idx}"},
                                {"text": self._t("btn_cancel", lang), "callback_data": "nav:printers"},
                            ]
                        ]
                    }
                    answer_telegram_callback(token, cb_id)
                    edit_telegram_message(token, chat_id, msg_id, txt, reply_markup=kb)
                return

            if data.startswith("do:maint:") and p:
                idx = int(data.split(":")[2])
                if 0 <= idx < len(cfg.maintenance_items):
                    hrs = round(_parse_lifetime_hours(p.get("total_print_time")), 1)
                    cfg.maintenance_items[idx]["last_reset_h"] = hrs
                    self._save_cfg(cfg)
                    if self._on_config_changed:
                        self._on_config_changed()
                answer_telegram_callback(token, cb_id, self._t("done_sent", lang))
                t_msg, kb = self._screen_printers(cfg)
                edit_telegram_message(token, chat_id, msg_id, t_msg, reply_markup=kb)
                return

            # File manager navigation & actions
            if data.startswith("fsrc:"):
                self._file_src = data.split(":")[1]
                self._file_path = "/"
                self._file_page = 0
                answer_telegram_callback(token, cb_id)
                t_msg, kb = self._screen_files(cfg, reload_list=True)
                edit_telegram_message(token, chat_id, msg_id, t_msg, reply_markup=kb)
                return

            if data.startswith("fdir:"):
                arg = data.split(":")[1]
                if arg == "up":
                    parts = [x for x in self._file_path.strip("/").split("/") if x]
                    self._file_path = "/" + "/".join(parts[:-1]) if len(parts) > 1 else "/"
                else:
                    idx = int(arg)
                    if 0 <= idx < len(self._file_cache):
                        dname = str(
                            self._file_cache[idx].get("filename")
                            or self._file_cache[idx].get("name")
                            or ""
                        ).strip("/")
                        if dname:
                            base = self._file_path.rstrip("/")
                            self._file_path = f"{base}/{dname}" if base else f"/{dname}"
                self._file_page = 0
                answer_telegram_callback(token, cb_id)
                t_msg, kb = self._screen_files(cfg, reload_list=True)
                edit_telegram_message(token, chat_id, msg_id, t_msg, reply_markup=kb)
                return

            if data.startswith("fpage:"):
                self._file_page = int(data.split(":")[1])
                answer_telegram_callback(token, cb_id)
                t_msg, kb = self._screen_files(cfg, reload_list=False)
                edit_telegram_message(token, chat_id, msg_id, t_msg, reply_markup=kb)
                return

            if data.startswith("fdet:"):
                idx = int(data.split(":")[1])
                answer_telegram_callback(token, cb_id)
                t_msg, kb = self._screen_file_detail(cfg, idx)
                edit_telegram_message(token, chat_id, msg_id, t_msg, reply_markup=kb)
                return

            if data.startswith("ask:fprint:") and p:
                idx = int(data.split(":")[2])
                if 0 <= idx < len(self._file_cache):
                    f = self._file_cache[idx]
                    fn = str(f.get("name") or f.get("filename") or "file")
                    txt = self._t("confirm_print", lang, name=_esc(p.get("name")), file=_esc(fn), src=self._file_src)
                    kb = {
                        "inline_keyboard": [
                            [
                                {"text": self._t("btn_confirm", lang), "callback_data": f"do:fprint:{idx}"},
                                {"text": self._t("btn_cancel", lang), "callback_data": f"fdet:{idx}"},
                            ]
                        ]
                    }
                    answer_telegram_callback(token, cb_id)
                    edit_telegram_message(token, chat_id, msg_id, txt, reply_markup=kb)
                return

            if data.startswith("do:fprint:") and client and p:
                idx = int(data.split(":")[2])
                if 0 <= idx < len(self._file_cache):
                    f = self._file_cache[idx]
                    pid = int(p.get("printer_id") or 0)
                    ts = {
                        "auto_leveling": int(bool(cfg.task_auto_leveling)),
                        "ai_detect": int(bool(cfg.task_ai_detect)),
                        "flow_calibration": int(bool(cfg.task_flow_calibration)),
                        "vibration_compensation": int(bool(cfg.task_vibration_comp)),
                        "camera_timelapse": int(bool(cfg.task_camera_timelapse)),
                    }
                    if self._file_src == "cloud":
                        client.start_print_cloud_file(
                            printer_id=pid,
                            file_id=int(f.get("file_id") or f.get("id") or 0),
                            gcode_id=int(f.get("gcode_id") or 0),
                            file_url=str(f.get("url") or ""),
                            file_name=str(f.get("name") or f.get("filename") or "print.gcode"),
                        )
                    else:
                        client.start_print_printer_file(
                            printer_id=pid,
                            filename=str(f.get("name") or f.get("filename") or ""),
                            source=self._file_src,
                            path=self._file_path,
                        )
                answer_telegram_callback(token, cb_id, self._t("done_sent", lang))
                t_msg, kb = self._screen_home(cfg, force_refresh=True)
                edit_telegram_message(token, chat_id, msg_id, t_msg, reply_markup=kb)
                return

            if data.startswith("ask:fdel:"):
                idx = int(data.split(":")[2])
                if 0 <= idx < len(self._file_cache):
                    f = self._file_cache[idx]
                    fn = str(f.get("name") or f.get("filename") or "file")
                    txt = self._t("confirm_delete", lang, file=_esc(fn))
                    kb = {
                        "inline_keyboard": [
                            [
                                {"text": self._t("btn_confirm", lang), "callback_data": f"do:fdel:{idx}"},
                                {"text": self._t("btn_cancel", lang), "callback_data": f"fdet:{idx}"},
                            ]
                        ]
                    }
                    answer_telegram_callback(token, cb_id)
                    edit_telegram_message(token, chat_id, msg_id, txt, reply_markup=kb)
                return

            if data.startswith("do:fdel:") and client and p:
                idx = int(data.split(":")[2])
                if 0 <= idx < len(self._file_cache):
                    f = self._file_cache[idx]
                    pid = int(p.get("printer_id") or 0)
                    if self._file_src == "cloud":
                        client.delete_cloud_file(int(f.get("file_id") or f.get("id") or 0))
                    else:
                        client.delete_printer_file(
                            printer_id=pid,
                            filename=str(f.get("name") or f.get("filename") or ""),
                            source=self._file_src,
                            path=self._file_path,
                        )
                answer_telegram_callback(token, cb_id, self._t("done_sent", lang))
                t_msg, kb = self._screen_files(cfg, reload_list=True)
                edit_telegram_message(token, chat_id, msg_id, t_msg, reply_markup=kb)
                return

            # History period / pagination / reprint
            if data.startswith("hper:"):
                self._hist_period = data.split(":")[1]
                self._hist_page = 0
                answer_telegram_callback(token, cb_id)
                t_msg, kb = self._screen_history(cfg, reload_list=False)
                edit_telegram_message(token, chat_id, msg_id, t_msg, reply_markup=kb)
                return

            if data.startswith("hpage:"):
                self._hist_page = int(data.split(":")[1])
                answer_telegram_callback(token, cb_id)
                t_msg, kb = self._screen_history(cfg, reload_list=False)
                edit_telegram_message(token, chat_id, msg_id, t_msg, reply_markup=kb)
                return

            if data.startswith("ask:hrep:") and p:
                fid = int(data.split(":")[2])
                fn = f"#{fid}"
                for it in self._hist_cache:
                    if int(it.get("file_id") or 0) == fid:
                        fn = str(it.get("gcode_name") or it.get("filename") or it.get("name") or fn)
                        break
                txt = self._t("confirm_print", lang, name=_esc(p.get("name")), file=_esc(fn), src="cloud")
                kb = {
                    "inline_keyboard": [
                        [
                            {"text": self._t("btn_confirm", lang), "callback_data": f"do:hrep:{fid}"},
                            {"text": self._t("btn_cancel", lang), "callback_data": "nav:hist"},
                        ]
                    ]
                }
                answer_telegram_callback(token, cb_id)
                edit_telegram_message(token, chat_id, msg_id, txt, reply_markup=kb)
                return

            if data.startswith("do:hrep:") and client and p:
                fid = int(data.split(":")[2])
                pid = int(p.get("printer_id") or 0)
                gid = 0
                fn = "print.gcode"
                for it in self._hist_cache:
                    if int(it.get("file_id") or 0) == fid:
                        gid = int(it.get("gcode_id") or 0)
                        fn = str(it.get("gcode_name") or it.get("filename") or fn)
                        break
                client.start_print_cloud_file(printer_id=pid, file_id=fid, gcode_id=gid, file_name=fn)
                answer_telegram_callback(token, cb_id, self._t("done_sent", lang))
                t_msg, kb = self._screen_home(cfg, force_refresh=True)
                edit_telegram_message(token, chat_id, msg_id, t_msg, reply_markup=kb)
                return

            # ACE Pro slot editing & drying
            if data.startswith("ace:sl:"):
                _, _, bs, ss = data.split(":")
                self._ace_edit_slot = (int(bs), int(ss))
                txt = self._t("ace_mat_pick", lang, slot=int(ss) + 1)
                kb = {
                    "inline_keyboard": [
                        [{"text": m, "callback_data": f"ace:mat:{m}"} for m in _ACE_MATERIALS[:3]],
                        [{"text": m, "callback_data": f"ace:mat:{m}"} for m in _ACE_MATERIALS[3:]],
                        [{"text": self._t("btn_back", lang), "callback_data": "nav:ace"}],
                    ]
                }
                answer_telegram_callback(token, cb_id)
                edit_telegram_message(token, chat_id, msg_id, txt, reply_markup=kb)
                return

            if data.startswith("ace:mat:"):
                self._ace_edit_mat = data.split(":")[2]
                _, sid = self._ace_edit_slot
                txt = self._t("ace_col_pick", lang, slot=sid + 1, mat=_esc(self._ace_edit_mat))
                kb = {
                    "inline_keyboard": [
                        [{"text": em, "callback_data": f"ace:col:{i}"} for i, (em, _, _) in enumerate(_ACE_COLORS[:4])],
                        [{"text": em, "callback_data": f"ace:col:{i}"} for i, (em, _, _) in enumerate(_ACE_COLORS[4:], 4)],
                        [{"text": self._t("btn_back", lang), "callback_data": "nav:ace"}],
                    ]
                }
                answer_telegram_callback(token, cb_id)
                edit_telegram_message(token, chat_id, msg_id, txt, reply_markup=kb)
                return

            if data.startswith("ace:col:") and client and p:
                cidx = int(data.split(":")[2])
                rgb = _ACE_COLORS[cidx][2] if 0 <= cidx < len(_ACE_COLORS) else [255, 255, 255]
                box_id, slot_id = self._ace_edit_slot
                client.set_ace_slot(int(p.get("printer_id") or 0), box_id, slot_id, self._ace_edit_mat, rgb)
                answer_telegram_callback(token, cb_id, self._t("done_sent", lang))
                t_msg, kb = self._screen_ace(cfg)
                edit_telegram_message(token, chat_id, msg_id, t_msg, reply_markup=kb)
                return

            if data.startswith("ace:dry:"):
                box_id = int(data.split(":")[2])
                answer_telegram_callback(token, cb_id)
                t_msg, kb = self._screen_ace_dry(cfg, box_id)
                edit_telegram_message(token, chat_id, msg_id, t_msg, reply_markup=kb)
                return

            if data.startswith("ace:dt:"):
                _, _, bs, ts = data.split(":")
                self._ace_dry_temp = int(ts)
                answer_telegram_callback(token, cb_id)
                t_msg, kb = self._screen_ace_dry(cfg, int(bs))
                edit_telegram_message(token, chat_id, msg_id, t_msg, reply_markup=kb)
                return

            if data.startswith("ace:dd:"):
                _, _, bs, ds = data.split(":")
                self._ace_dry_dur = int(ds)
                answer_telegram_callback(token, cb_id)
                t_msg, kb = self._screen_ace_dry(cfg, int(bs))
                edit_telegram_message(token, chat_id, msg_id, t_msg, reply_markup=kb)
                return

            if data.startswith("ace:dgo:") and client and p:
                _, _, bs, on_s = data.split(":")
                box_id = int(bs)
                pid = int(p.get("printer_id") or 0)
                if box_id >= 0:
                    if on_s == "1":
                        model_id = None
                        for b in list(p.get("multi_color_box") or []):
                            bid = int(b.get("id") if b.get("id") is not None else 0)
                            if bid == box_id and b.get("model_id") is not None:
                                model_id = int(b.get("model_id"))
                                break
                        client.start_ace_drying(
                            pid,
                            temp=self._ace_dry_temp,
                            duration_min=self._ace_dry_dur,
                            box_id=box_id,
                            model_id=model_id,
                        )
                    else:
                        client.stop_ace_drying(pid, box_id=box_id)
                    answer_telegram_callback(token, cb_id, self._t("done_sent", lang))
                    t_msg, kb = self._screen_ace_dry(cfg, box_id)
                else:
                    answer_telegram_callback(token, cb_id)
                    t_msg, kb = self._screen_ace(cfg)
                edit_telegram_message(token, chat_id, msg_id, t_msg, reply_markup=kb)
                return

            # Settings toggles
            if data == "cfg:lang":
                answer_telegram_callback(token, cb_id)
                t_msg, kb = self._screen_lang_picker()
                edit_telegram_message(token, chat_id, msg_id, t_msg, reply_markup=kb)
                return

            if data.startswith("cfg:tog:") or data.startswith("cfg:ptog:"):
                is_ptog = data.startswith("cfg:ptog:")
                field = data.split(":")[2]
                allowed_fields = {
                    "telegram_snap_auto_open",
                    "notify_on_finish",
                    "notify_on_pause",
                    "notify_on_error",
                    "ace_auto_map",
                    "task_auto_leveling",
                    "task_ai_detect",
                    "task_flow_calibration",
                    "task_vibration_comp",
                    "task_camera_timelapse",
                    "timelapse_auto",
                }
                if field in allowed_fields and hasattr(cfg, field):
                    setattr(cfg, field, not bool(getattr(cfg, field)))
                    self._save_cfg(cfg)
                    if self._on_config_changed:
                        self._on_config_changed()
                answer_telegram_callback(token, cb_id)
                t_msg, kb = (
                    self._screen_printer_task_settings(cfg)
                    if is_ptog
                    else self._screen_settings(cfg)
                )
                edit_telegram_message(token, chat_id, msg_id, t_msg, reply_markup=kb)
                return

            answer_telegram_callback(token, cb_id)
        except AnycubicError as exc:
            answer_telegram_callback(token, cb_id, str(exc)[:180], show_alert=True)
        except Exception as exc:
            answer_telegram_callback(token, cb_id, f"Error: {type(exc).__name__}", show_alert=True)
