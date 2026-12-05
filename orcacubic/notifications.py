"""Optional Telegram & Discord webhook notifications for OrcaCubic (stdlib only)."""

from __future__ import annotations

import json
import urllib.error
import urllib.request
from typing import Any, List, Tuple

from .client import build_ssl_context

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
            "User-Agent": "OrcaCubic/1.3.1",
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
            "User-Agent": "OrcaCubic/1.3.1",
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
