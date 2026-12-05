"""Optional Telegram & Discord webhook notifications for OrcaCubic (stdlib only)."""

from __future__ import annotations

import json
import urllib.error
import urllib.request
import uuid
from typing import Any, Dict, List, Optional, Tuple

from .client import build_ssl_context

_UA = "OrcaCubic/1.4.0"

_DISCORD_PREFIXES = (
    "https://discord.com/api/webhooks/",
    "https://discordapp.com/api/webhooks/",
)


def send_telegram(
    token: str,
    chat_id: str,
    text: str,
    timeout: float = 8.0,
) -> Tuple[bool, str]:
    """Send a plain text message via Telegram Bot API using verified SSLContext."""
    tok = str(token or "").strip()
    cid = str(chat_id or "").strip()
    msg = str(text or "").strip()
    if not tok or not cid:
        return False, "Telegram token or chat ID is missing."
    if not msg:
        return False, "Notification message is empty."

    url = f"https://api.telegram.org/bot{tok}/sendMessage"
    body = json.dumps({"chat_id": cid, "text": msg}).encode("utf-8")
    req = urllib.request.Request(
        url=url,
        data=body,
        headers={
            "Content-Type": "application/json",
            "User-Agent": _UA,
        },
        method="POST",
    )
    try:
        with urllib.request.urlopen(
            req, timeout=float(timeout), context=build_ssl_context()
        ) as resp:
            raw = resp.read().decode("utf-8", errors="replace")
            if 200 <= resp.status < 300:
                try:
                    parsed = json.loads(raw)
                    if isinstance(parsed, dict) and parsed.get("ok") is False:
                        desc = str(parsed.get("description") or "Telegram rejected request.")
                        return False, desc
                except ValueError:
                    pass
                return True, "Telegram notification sent."
            return False, f"Telegram returned HTTP {resp.status}."
    except urllib.error.HTTPError as exc:
        return False, f"Telegram HTTP {exc.code} error."
    except urllib.error.URLError as exc:
        return False, f"Telegram connection failed: {exc.reason}"
    except Exception as exc:
        return False, f"Telegram error: {type(exc).__name__}"


def send_discord(
    webhook_url: str,
    text: str,
    timeout: float = 8.0,
) -> Tuple[bool, str]:
    """Send a message to a Discord webhook URL using verified SSLContext."""
    url = str(webhook_url or "").strip()
    msg = str(text or "").strip()
    if not url:
        return False, "Discord webhook URL is missing."
    if not any(url.startswith(prefix) for prefix in _DISCORD_PREFIXES):
        return (
            False,
            "Invalid Discord webhook URL (must start with https://discord.com/api/webhooks/).",
        )
    if not msg:
        return False, "Notification message is empty."

    body = json.dumps({"content": msg}).encode("utf-8")
    req = urllib.request.Request(
        url=url,
        data=body,
        headers={
            "Content-Type": "application/json",
            "User-Agent": _UA,
        },
        method="POST",
    )
    try:
        with urllib.request.urlopen(
            req, timeout=float(timeout), context=build_ssl_context()
        ) as resp:
            if 200 <= resp.status < 300:
                return True, "Discord notification sent."
            return False, f"Discord returned HTTP {resp.status}."
    except urllib.error.HTTPError as exc:
        return False, f"Discord HTTP {exc.code} error."
    except urllib.error.URLError as exc:
        return False, f"Discord connection failed: {exc.reason}"
    except Exception as exc:
        return False, f"Discord error: {type(exc).__name__}"


def format_print_notification(
    event: str,
    printer_name: str,
    filename: str = "",
    duration_str: str = "",
    error_msg: str = "",
) -> str:
    """Format a concise notification string for print lifecycle events."""
    ev = str(event or "").strip().lower()
    pname = str(printer_name or "Anycubic Printer").strip()
    fname = str(filename or "").strip()
    dur = str(duration_str or "").strip()
    err = str(error_msg or "").strip()

    if ev == "finish":
        parts = [f"✅ Print finished on {pname}"]
        if fname:
            parts.append(f"File: {fname}")
        if dur:
            parts.append(f"Duration: {dur}")
        return "\n".join(parts)
    if ev == "pause":
        parts = [f"⏸️ Print paused on {pname}"]
        if fname:
            parts.append(f"File: {fname}")
        return "\n".join(parts)
    if ev == "error":
        parts = [f"⚠️ Print error on {pname}"]
        if fname:
            parts.append(f"File: {fname}")
        if err:
            parts.append(f"Details: {err}")
        return "\n".join(parts)
    return f"🔔 OrcaCubic test notification ({pname})"


def dispatch_print_notification(
    cfg: Any,
    event: str,
    printer_name: str,
    filename: str = "",
    duration_str: str = "",
    error_msg: str = "",
) -> List[Tuple[str, bool, str]]:
    """Send notifications to all enabled channels without raising or leaking secrets."""
    ev = str(event or "").strip().lower()
    if ev == "finish" and not getattr(cfg, "notify_on_finish", True):
        return []
    if ev == "pause" and not getattr(cfg, "notify_on_pause", True):
        return []
    if ev == "error" and not getattr(cfg, "notify_on_error", True):
        return []

    text = format_print_notification(
        event=ev,
        printer_name=printer_name,
        filename=filename,
        duration_str=duration_str,
        error_msg=error_msg,
    )
    results: List[Tuple[str, bool, str]] = []

    tg_token = str(getattr(cfg, "notify_telegram_token", "") or "").strip()
    tg_chat = str(getattr(cfg, "notify_telegram_chat_id", "") or "").strip()
    if tg_token and tg_chat:
        try:
            ok, detail = send_telegram(tg_token, tg_chat, text)
            results.append(("telegram", ok, detail))
        except Exception as exc:
            results.append(("telegram", False, f"Telegram error: {type(exc).__name__}"))

    discord_url = str(getattr(cfg, "notify_discord_webhook", "") or "").strip()
    if discord_url:
        try:
            ok, detail = send_discord(discord_url, text)
            results.append(("discord", ok, detail))
        except Exception as exc:
            results.append(("discord", False, f"Discord error: {type(exc).__name__}"))

    return results


def tg_api_call(
    token: str,
    method: str,
    payload: Optional[Dict[str, Any]] = None,
    timeout: float = 10.0,
) -> Tuple[bool, Any, str]:
    """Call any Telegram Bot API JSON method using verified SSLContext."""
    tok = str(token or "").strip()
    meth = str(method or "").strip()
    if not tok or not meth:
        return False, None, "Missing Telegram token or method."
    url = f"https://api.telegram.org/bot{tok}/{meth}"
    body = json.dumps(payload or {}, ensure_ascii=False).encode("utf-8")
    req = urllib.request.Request(
        url=url,
        data=body,
        headers={
            "Content-Type": "application/json",
            "User-Agent": _UA,
        },
        method="POST",
    )
    try:
        with urllib.request.urlopen(
            req, timeout=float(timeout), context=build_ssl_context()
        ) as resp:
            raw = resp.read().decode("utf-8", errors="replace")
            parsed = json.loads(raw) if raw else {}
            if isinstance(parsed, dict) and parsed.get("ok") is True:
                return True, parsed.get("result"), ""
            desc = str(
                parsed.get("description") if isinstance(parsed, dict) else ""
            ) or f"Telegram HTTP {resp.status}"
            return False, parsed, desc
    except urllib.error.HTTPError as exc:
        desc = f"Telegram HTTP {exc.code}"
        try:
            err_body = exc.read().decode("utf-8", errors="replace")
            parsed_err = json.loads(err_body)
            if isinstance(parsed_err, dict) and parsed_err.get("description"):
                desc = f"HTTP {exc.code}: {parsed_err['description']}"
        except Exception:
            pass
        return False, exc.code, desc
    except urllib.error.URLError as exc:
        return False, None, f"Connection error: {exc.reason}"
    except Exception as exc:
        return False, None, f"Error: {type(exc).__name__}"


def send_telegram_message(
    token: str,
    chat_id: str,
    text: str,
    reply_markup: Optional[Dict[str, Any]] = None,
    parse_mode: Optional[str] = "HTML",
    timeout: float = 10.0,
) -> Tuple[bool, Any, str]:
    """Send a formatted Telegram message with optional Inline or Reply keyboard."""
    payload: Dict[str, Any] = {
        "chat_id": str(chat_id).strip(),
        "text": str(text),
        "disable_web_page_preview": True,
    }
    if parse_mode:
        payload["parse_mode"] = parse_mode
    if reply_markup is not None:
        payload["reply_markup"] = reply_markup
    return tg_api_call(token, "sendMessage", payload, timeout=timeout)


def edit_telegram_message(
    token: str,
    chat_id: str,
    message_id: int,
    text: str,
    reply_markup: Optional[Dict[str, Any]] = None,
    parse_mode: Optional[str] = "HTML",
    timeout: float = 10.0,
) -> Tuple[bool, Any, str]:
    """Edit an existing Telegram message in place (SPA navigation)."""
    payload: Dict[str, Any] = {
        "chat_id": str(chat_id).strip(),
        "message_id": int(message_id),
        "text": str(text),
        "disable_web_page_preview": True,
    }
    if parse_mode:
        payload["parse_mode"] = parse_mode
    if reply_markup is not None:
        payload["reply_markup"] = reply_markup
    ok, res, err = tg_api_call(token, "editMessageText", payload, timeout=timeout)
    if not ok and "message is not modified" in err.lower():
        return True, res, ""
    return ok, res, err


def answer_telegram_callback(
    token: str,
    callback_query_id: str,
    text: str = "",
    show_alert: bool = False,
    timeout: float = 6.0,
) -> Tuple[bool, Any, str]:
    """Acknowledge a Telegram inline button click."""
    payload: Dict[str, Any] = {"callback_query_id": str(callback_query_id)}
    if text:
        payload["text"] = str(text)[:190]
    if show_alert:
        payload["show_alert"] = True
    return tg_api_call(token, "answerCallbackQuery", payload, timeout=timeout)


def get_telegram_updates(
    token: str,
    offset: int = 0,
    timeout: int = 25,
) -> Tuple[bool, Any, str]:
    """Long-poll Telegram getUpdates."""
    payload: Dict[str, Any] = {
        "offset": int(offset),
        "timeout": max(0, min(50, int(timeout))),
        "allowed_updates": ["message", "callback_query"],
    }
    return tg_api_call(token, "getUpdates", payload, timeout=float(timeout) + 8.0)


def set_telegram_commands(
    token: str,
    commands: List[Dict[str, str]],
    timeout: float = 8.0,
) -> Tuple[bool, Any, str]:
    """Register bot slash commands in Telegram's menu."""
    return tg_api_call(token, "setMyCommands", {"commands": commands}, timeout=timeout)


def build_telegram_photo_multipart(
    chat_id: str,
    image_bytes: bytes,
    caption: str = "",
    filename: str = "snapshot.jpg",
    parse_mode: Optional[str] = "HTML",
    reply_markup: Optional[Dict[str, Any]] = None,
) -> Tuple[bytes, str]:
    """Build in-memory multipart/form-data body for Telegram sendPhoto (PNG or JPEG)."""
    if not image_bytes or len(image_bytes) < 16:
        raise ValueError("Invalid image bytes.")
    if image_bytes.startswith(b"\x89PNG\r\n\x1a\n"):
        mime = "image/png"
        default_name = "snapshot.png"
    elif image_bytes.startswith(b"\xff\xd8\xff"):
        mime = "image/jpeg"
        default_name = "snapshot.jpg"
    else:
        raise ValueError("Invalid PNG/JPEG image bytes.")
    boundary = f"----OrcaCubic{uuid.uuid4().hex}"
    parts: List[bytes] = []

    def _add_field(name: str, val: str) -> None:
        parts.append(
            f"--{boundary}\r\n"
            f'Content-Disposition: form-data; name="{name}"\r\n\r\n'
            f"{val}\r\n".encode("utf-8")
        )

    _add_field("chat_id", str(chat_id).strip())
    if caption:
        _add_field("caption", str(caption)[:1020])
        if parse_mode:
            _add_field("parse_mode", parse_mode)
    if reply_markup is not None:
        _add_field("reply_markup", json.dumps(reply_markup, ensure_ascii=False))

    safe_name = str(filename or default_name).replace('"', "").replace("\r", "").replace("\n", "")
    parts.append(
        f"--{boundary}\r\n"
        f'Content-Disposition: form-data; name="photo"; filename="{safe_name}"\r\n'
        f"Content-Type: {mime}\r\n\r\n".encode("utf-8")
        + image_bytes
        + b"\r\n"
    )
    parts.append(f"--{boundary}--\r\n".encode("utf-8"))
    return b"".join(parts), f"multipart/form-data; boundary={boundary}"


def send_telegram_photo_msg(
    token: str,
    chat_id: str,
    png_bytes: bytes,
    caption: str = "",
    filename: str = "snapshot.jpg",
    parse_mode: Optional[str] = "HTML",
    reply_markup: Optional[Dict[str, Any]] = None,
    timeout: float = 20.0,
) -> Tuple[bool, int, str]:
    """Upload a PNG/JPEG photo and return (ok, message_id, status_text)."""
    tok = str(token or "").strip()
    cid = str(chat_id or "").strip()
    if not tok or not cid:
        return False, 0, "Telegram token or chat ID is missing."
    try:
        body, content_type = build_telegram_photo_multipart(
            chat_id=cid,
            image_bytes=png_bytes,
            caption=caption,
            filename=filename,
            parse_mode=parse_mode,
            reply_markup=reply_markup,
        )
    except ValueError as exc:
        return False, 0, str(exc)

    url = f"https://api.telegram.org/bot{tok}/sendPhoto"
    req = urllib.request.Request(
        url=url,
        data=body,
        headers={
            "Content-Type": content_type,
            "User-Agent": _UA,
        },
        method="POST",
    )
    try:
        with urllib.request.urlopen(
            req, timeout=float(timeout), context=build_ssl_context()
        ) as resp:
            raw = resp.read().decode("utf-8", errors="replace")
            if 200 <= resp.status < 300:
                msg_id = 0
                try:
                    parsed = json.loads(raw)
                    if isinstance(parsed, dict):
                        if parsed.get("ok") is False:
                            return False, 0, str(parsed.get("description") or "Telegram rejected photo.")
                        res = parsed.get("result")
                        if isinstance(res, dict):
                            msg_id = int(res.get("message_id") or 0)
                except ValueError:
                    pass
                return True, msg_id, "Snapshot sent to Telegram."
            return False, 0, f"Telegram returned HTTP {resp.status}."
    except urllib.error.HTTPError as exc:
        return False, 0, f"Telegram HTTP {exc.code} error."
    except urllib.error.URLError as exc:
        return False, 0, f"Telegram connection failed: {exc.reason}"
    except Exception as exc:
        return False, 0, f"Telegram error: {type(exc).__name__}"


def send_telegram_photo(
    token: str,
    chat_id: str,
    png_bytes: bytes,
    caption: str = "",
    filename: str = "snapshot.jpg",
    parse_mode: Optional[str] = "HTML",
    reply_markup: Optional[Dict[str, Any]] = None,
    timeout: float = 20.0,
) -> Tuple[bool, str]:
    """Upload a PNG/JPEG snapshot directly from memory to Telegram via sendPhoto."""
    ok, _mid, detail = send_telegram_photo_msg(
        token=token,
        chat_id=chat_id,
        png_bytes=png_bytes,
        caption=caption,
        filename=filename,
        parse_mode=parse_mode,
        reply_markup=reply_markup,
        timeout=timeout,
    )
    return ok, detail


def edit_telegram_media_photo(
    token: str,
    chat_id: str,
    message_id: int,
    image_bytes: bytes,
    caption: str = "",
    parse_mode: Optional[str] = "HTML",
    reply_markup: Optional[Dict[str, Any]] = None,
    timeout: float = 15.0,
) -> Tuple[bool, str]:
    """Update an existing photo message in-place via editMessageMedia (Live stream mode)."""
    tok = str(token or "").strip()
    cid = str(chat_id or "").strip()
    if not tok or not cid or not message_id:
        return False, "Missing Telegram parameters."
    if not image_bytes or len(image_bytes) < 16:
        return False, "Invalid image bytes."
    if image_bytes.startswith(b"\x89PNG\r\n\x1a\n"):
        mime, fname = "image/png", "live.png"
    elif image_bytes.startswith(b"\xff\xd8\xff"):
        mime, fname = "image/jpeg", "live.jpg"
    else:
        return False, "Invalid PNG/JPEG image bytes."

    boundary = f"----OrcaCubic{uuid.uuid4().hex}"
    parts: List[bytes] = []

    def _add(name: str, val: str) -> None:
        parts.append(
            f"--{boundary}\r\n"
            f'Content-Disposition: form-data; name="{name}"\r\n\r\n'
            f"{val}\r\n".encode("utf-8")
        )

    media_obj: Dict[str, Any] = {"type": "photo", "media": "attach://photo"}
    if caption:
        media_obj["caption"] = str(caption)[:1020]
        if parse_mode:
            media_obj["parse_mode"] = parse_mode

    _add("chat_id", cid)
    _add("message_id", str(int(message_id)))
    _add("media", json.dumps(media_obj, ensure_ascii=False))
    if reply_markup is not None:
        _add("reply_markup", json.dumps(reply_markup, ensure_ascii=False))

    parts.append(
        f"--{boundary}\r\n"
        f'Content-Disposition: form-data; name="photo"; filename="{fname}"\r\n'
        f"Content-Type: {mime}\r\n\r\n".encode("utf-8")
        + image_bytes
        + b"\r\n"
    )
    parts.append(f"--{boundary}--\r\n".encode("utf-8"))
    body = b"".join(parts)

    url = f"https://api.telegram.org/bot{tok}/editMessageMedia"
    req = urllib.request.Request(
        url=url,
        data=body,
        headers={
            "Content-Type": f"multipart/form-data; boundary={boundary}",
            "User-Agent": _UA,
        },
        method="POST",
    )
    try:
        with urllib.request.urlopen(
            req, timeout=float(timeout), context=build_ssl_context()
        ) as resp:
            raw = resp.read().decode("utf-8", errors="replace")
            if 200 <= resp.status < 300:
                try:
                    parsed = json.loads(raw)
                    if isinstance(parsed, dict) and parsed.get("ok") is False:
                        return False, str(parsed.get("description") or "Telegram rejected media edit.")
                except ValueError:
                    pass
                return True, "Updated."
            return False, f"Telegram HTTP {resp.status}."
    except urllib.error.HTTPError as exc:
        return False, f"Telegram HTTP {exc.code}."
    except urllib.error.URLError as exc:
        return False, f"Connection error: {exc.reason}"
    except Exception as exc:
        return False, f"Error: {type(exc).__name__}"


def send_telegram_video(
    token: str,
    chat_id: str,
    video_bytes: bytes,
    ext: str = "mp4",
    caption: str = "",
    parse_mode: Optional[str] = "HTML",
    reply_markup: Optional[Dict[str, Any]] = None,
    timeout: float = 40.0,
) -> Tuple[bool, str]:
    """Upload a short MP4/WebM camera clip directly from memory via sendVideo."""
    tok = str(token or "").strip()
    cid = str(chat_id or "").strip()
    if not tok or not cid:
        return False, "Telegram token or chat ID is missing."
    if not video_bytes or len(video_bytes) < 12:
        return False, "Empty video clip."
    clean_ext = "mp4" if str(ext or "mp4").lower() == "mp4" else "webm"
    if clean_ext == "mp4" and b"ftyp" not in video_bytes[:16]:
        return False, "Invalid MP4 header."
    if clean_ext == "webm" and not video_bytes.startswith(b"\x1a\x45\xdf\xa3"):
        return False, "Invalid WebM header."
    mime = "video/mp4" if clean_ext == "mp4" else "video/webm"

    boundary = f"----OrcaCubic{uuid.uuid4().hex}"
    parts: List[bytes] = []

    def _add(name: str, val: str) -> None:
        parts.append(
            f"--{boundary}\r\n"
            f'Content-Disposition: form-data; name="{name}"\r\n\r\n'
            f"{val}\r\n".encode("utf-8")
        )

    _add("chat_id", cid)
    _add("supports_streaming", "true")
    if caption:
        _add("caption", str(caption)[:1020])
        if parse_mode:
            _add("parse_mode", parse_mode)
    if reply_markup is not None:
        _add("reply_markup", json.dumps(reply_markup, ensure_ascii=False))

    parts.append(
        f"--{boundary}\r\n"
        f'Content-Disposition: form-data; name="video"; filename="clip.{clean_ext}"\r\n'
        f"Content-Type: {mime}\r\n\r\n".encode("utf-8")
        + video_bytes
        + b"\r\n"
    )
    parts.append(f"--{boundary}--\r\n".encode("utf-8"))
    body = b"".join(parts)

    url = f"https://api.telegram.org/bot{tok}/sendVideo"
    req = urllib.request.Request(
        url=url,
        data=body,
        headers={
            "Content-Type": f"multipart/form-data; boundary={boundary}",
            "User-Agent": _UA,
        },
        method="POST",
    )
    try:
        with urllib.request.urlopen(
            req, timeout=float(timeout), context=build_ssl_context()
        ) as resp:
            raw = resp.read().decode("utf-8", errors="replace")
            if 200 <= resp.status < 300:
                try:
                    parsed = json.loads(raw)
                    if isinstance(parsed, dict) and parsed.get("ok") is False:
                        return False, str(parsed.get("description") or "Telegram rejected video.")
                except ValueError:
                    pass
                return True, "Video clip sent to Telegram."
            return False, f"Telegram HTTP {resp.status}."
    except urllib.error.HTTPError as exc:
        return False, f"Telegram HTTP {exc.code}."
    except urllib.error.URLError as exc:
        return False, f"Connection error: {exc.reason}"
    except Exception as exc:
        return False, f"Error: {type(exc).__name__}"
