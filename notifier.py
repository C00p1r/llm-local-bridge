"""Unified async job completion notifier with Tampermonkey auto-type & Windows Toast fallback.

Flow:
1. When any async job finishes (Docker `job_*`, host `host_*`, or Colab `colab_*`),
   call `emit_job_event(...)`.
2. Priority 1 (Automated): Connected Tampermonkey userscript on `gemini.google.com`
   polls `GET /events/poll` on `http://127.0.0.1:8001`. One leader tab (preferring
   a tab with an active `/app/<id>` conversation and visible state) receives a
   leased event, types it into Gemini Web's input box without overwriting user drafts,
   sends it, and calls `POST /events/ack` with `delivered=true`.
3. Priority 2 (Local fallback): If no Tampermonkey client is online, if auto-send
   reports `delivered=false` (e.g. user typing a draft, DOM selector mismatch, or
   streaming stuck), or if no ack arrives within `NOTIFY_FALLBACK_DELAY_SEC`,
   a native Windows Toast notification is fired so the user can handle it manually.
"""

from __future__ import annotations

import html
import os
import platform
import subprocess
import threading
import time
import uuid
from collections import deque
from typing import Any, Optional

CLIENT_ALIVE_WINDOW_SEC = 75.0
CLIENT_PRUNE_SEC = 180.0
DEFAULT_LEASE_SEC = 30.0
DEFAULT_FALLBACK_DELAY_SEC = 15.0
BACKGROUND_FALLBACK_DELAY_SEC = 65.0
MAX_RECENT_EVENTS = 50
MAX_SUMMARY_CHARS = 1200

_LOCK = threading.Lock()
_PENDING: list[dict[str, Any]] = []
_RECENT: deque[dict[str, Any]] = deque(maxlen=MAX_RECENT_EVENTS)
_CLIENTS: dict[str, dict[str, Any]] = {}


def _env_bool(name: str, default: bool) -> bool:
    val = os.getenv(name)
    if val is None or not val.strip():
        return default
    return val.strip().lower() in ("1", "true", "yes", "on")


def _get_fallback_delay() -> float:
    raw = os.getenv("NOTIFY_FALLBACK_DELAY_SEC", "").strip()
    if not raw:
        return DEFAULT_FALLBACK_DELAY_SEC
    try:
        return max(0.0, float(raw))
    except ValueError:
        return DEFAULT_FALLBACK_DELAY_SEC


def _truncate_text(text: str, limit: int = MAX_SUMMARY_CHARS) -> str:
    clean = (text or "").strip()
    if len(clean) <= limit:
        return clean
    return "...(前略)...\n" + clean[-limit:]


def _format_notification_message(ev: dict[str, Any]) -> str:
    source = str(ev.get("source") or "async")
    source_label = {
        "docker": "Docker 沙盒",
        "host": "Windows 主機",
        "colab": "Google Colab",
        "test": "測試通知",
    }.get(source, source)
    tool_str = f" / {ev['tool']}" if ev.get("tool") else ""
    name_str = f" ({ev['job_name']})" if ev.get("job_name") and ev.get("job_name") != ev.get("job_id") else ""
    status = str(ev.get("status") or "UNKNOWN")
    exit_code = ev.get("exit_code")
    exit_part = f" | exit_code={exit_code}" if exit_code is not None else ""
    elapsed = ev.get("elapsed_seconds")
    elapsed_part = f" | 耗時: {elapsed}s" if elapsed is not None else ""
    summary = _truncate_text(str(ev.get("summary_log") or ""))

    lines = [
        f"[背景任務通知 · {source_label}]",
        f"- 任務: {ev['job_id']}{name_str}{tool_str}",
        f"- 狀態: {status}{exit_part}{elapsed_part}",
    ]
    if summary:
        lines.append("- 摘要輸出:")
        lines.append("```")
        lines.append(summary)
        lines.append("```")
    if source == "colab":
        lines.append("請檢視上述 Colab 任務結果並繼續下一步；若 VM 已不再需要，請停止實例並確認燃燒率歸零 (0.00/hr)。")
    elif source == "test":
        lines.append("這是一則通知通道連線測試，收到後簡短回覆 OK 即可。")
    else:
        lines.append("請檢視上述結果並繼續下一步。")
    return "\n".join(lines)


def _send_windows_toast(title: str, body: str) -> bool:
    if not _env_bool("NOTIFY_DESKTOP_ENABLED", True):
        return False
    if platform.system() != "Windows":
        return False

    safe_title = html.escape(title[:120], quote=True)
    safe_body = html.escape(body[:260], quote=True)
    ps_script = (
        "$ErrorActionPreference = 'Stop'; "
        "[Windows.UI.Notifications.ToastNotificationManager, Windows.UI.Notifications, ContentType = WindowsRuntime] | Out-Null; "
        "[Windows.Data.Xml.Dom.XmlDocument, Windows.Data.Xml.Dom.XmlDocument, ContentType = WindowsRuntime] | Out-Null; "
        f"$xml = New-Object Windows.Data.Xml.Dom.XmlDocument; "
        f"$xml.LoadXml(\"<toast><visual><binding template='ToastGeneric'><text>{safe_title}</text><text>{safe_body}</text></binding></visual></toast>\"); "
        "$toast = New-Object Windows.UI.Notifications.ToastNotification $xml; "
        "$appId = '{1AC14E77-02E7-4E5D-B744-2EB1AE5198B7}\\WindowsPowerShell\\v1.0\\powershell.exe'; "
        "[Windows.UI.Notifications.ToastNotificationManager]::CreateToastNotifier($appId).Show($toast)"
    )
    creationflags = getattr(subprocess, "CREATE_NO_WINDOW", 0)
    try:
        res = subprocess.run(
            ["powershell", "-NoProfile", "-WindowStyle", "Hidden", "-Command", ps_script],
            stdout=subprocess.DEVNULL,
            stderr=subprocess.DEVNULL,
            timeout=10,
            creationflags=creationflags,
        )
        return res.returncode == 0
    except Exception:
        return False


def _maybe_copy_clipboard(text: str) -> bool:
    if not _env_bool("NOTIFY_COPY_CLIPBOARD", False):
        return False
    if platform.system() != "Windows":
        return False
    creationflags = getattr(subprocess, "CREATE_NO_WINDOW", 0)
    try:
        res = subprocess.run(
            ["clip"],
            input=text.encode("utf-16le"),
            stdout=subprocess.DEVNULL,
            stderr=subprocess.DEVNULL,
            timeout=5,
            creationflags=creationflags,
        )
        return res.returncode == 0
    except Exception:
        return False


def _trigger_fallback(event_id: str, reason: str) -> None:
    with _LOCK:
        target = next((e for e in _RECENT if e["event_id"] == event_id), None)
        if not target:
            return
        if target.get("delivered") or target.get("fallback_sent"):
            return
        target["fallback_sent"] = True
        target["fallback_reason"] = reason
        ev_copy = dict(target)

    reason_label = {
        "no_tampermonkey_client": "未偵測到 Gemini Web Tampermonkey 連線",
        "ack_timeout": "Tampermonkey 未及時完成自動送出",
    }.get(reason, f"自動送出失敗: {reason}")
    title = f"Bridge 任務 {ev_copy['status']}: {ev_copy['job_id']}"
    body = f"{ev_copy.get('tool') or ev_copy.get('source')} | {ev_copy.get('elapsed_seconds', '?')}s — {reason_label}"

    _maybe_copy_clipboard(ev_copy["message"])
    _send_windows_toast(title, body)


def _prune_clients_locked(now: float) -> None:
    stale = [cid for cid, info in _CLIENTS.items() if (now - info["last_seen"]) > CLIENT_PRUNE_SEC]
    for cid in stale:
        _CLIENTS.pop(cid, None)


def _pick_leader_client_locked(now: float) -> Optional[str]:
    _prune_clients_locked(now)
    alive = [
        (cid, info)
        for cid, info in _CLIENTS.items()
        if (now - info["last_seen"]) <= CLIENT_ALIVE_WINDOW_SEC
    ]
    if not alive:
        return None
    # Prefer tabs with an active conversation URL, then visible, then most recent heartbeat
    alive.sort(
        key=lambda item: (
            1 if item[1].get("auto_send", True) else 0,
            1 if item[1].get("has_conv") else 0,
            1 if item[1].get("visible") else 0,
            item[1]["last_seen"],
        ),
        reverse=True,
    )
    return alive[0][0]


def emit_job_event(
    *,
    source: str,
    job_id: str,
    status: str,
    job_name: str = "",
    tool: str = "",
    exit_code: Optional[int] = None,
    elapsed_seconds: Optional[float] = None,
    summary_log: str = "",
    extra: Optional[dict[str, Any]] = None,
) -> dict[str, Any]:
    now = time.time()
    event_id = f"ev_{uuid.uuid4().hex[:10]}"
    ev: dict[str, Any] = {
        "event_id": event_id,
        "source": source,
        "job_id": job_id,
        "job_name": job_name or job_id,
        "tool": tool,
        "status": status.upper(),
        "exit_code": exit_code,
        "elapsed_seconds": elapsed_seconds,
        "summary_log": _truncate_text(summary_log),
        "timestamp": time.strftime("%Y-%m-%d %H:%M:%S", time.localtime(now)),
        "created_at": now,
        "delivered": False,
        "fallback_sent": False,
        "fallback_reason": "",
        "lease_owner": None,
        "lease_until": 0.0,
        "attempts": 0,
        "last_error": "",
    }
    if extra:
        ev["extra"] = extra
    ev["message"] = _format_notification_message(ev)

    with _LOCK:
        _PENDING.append(ev)
        _RECENT.appendleft(ev)
        leader_id = _pick_leader_client_locked(now)
        has_alive_client = leader_id is not None
        leader_visible = bool(_CLIENTS[leader_id].get("visible")) if leader_id else False

    if not has_alive_client:
        threading.Thread(
            target=_trigger_fallback,
            args=(event_id, "no_tampermonkey_client"),
            daemon=True,
        ).start()
    else:
        raw_env = os.getenv("NOTIFY_FALLBACK_DELAY_SEC", "").strip()
        if raw_env:
            delay = _get_fallback_delay()
        else:
            delay = DEFAULT_FALLBACK_DELAY_SEC if leader_visible else BACKGROUND_FALLBACK_DELAY_SEC
        timer = threading.Timer(delay, _trigger_fallback, args=(event_id, "ack_timeout"))
        timer.daemon = True
        timer.start()

    return _public_event_view(ev)


def _public_event_view(ev: dict[str, Any]) -> dict[str, Any]:
    return {
        "event_id": ev["event_id"],
        "source": ev["source"],
        "job_id": ev["job_id"],
        "job_name": ev["job_name"],
        "tool": ev["tool"],
        "status": ev["status"],
        "exit_code": ev["exit_code"],
        "elapsed_seconds": ev["elapsed_seconds"],
        "summary_log": ev["summary_log"],
        "timestamp": ev["timestamp"],
        "message": ev["message"],
        "delivered": ev["delivered"],
        "fallback_sent": ev["fallback_sent"],
        "fallback_reason": ev["fallback_reason"],
        "last_error": ev["last_error"],
    }


def poll_events(
    *,
    client_id: str = "",
    visible: bool = False,
    has_conv: bool = False,
    auto_send: bool = True,
    url: str = "",
    max_items: int = 5,
) -> dict[str, Any]:
    now = time.time()
    cid = (client_id or "default").strip()[:64]
    with _LOCK:
        _CLIENTS[cid] = {
            "last_seen": now,
            "visible": bool(visible),
            "has_conv": bool(has_conv),
            "auto_send": bool(auto_send),
            "url": (url or "")[:200],
        }
        leader = _pick_leader_client_locked(now)
        is_leader = (leader == cid)

        leased: list[dict[str, Any]] = []
        if is_leader:
            for ev in _PENDING:
                if ev.get("delivered"):
                    continue
                if ev.get("lease_until", 0.0) > now and ev.get("lease_owner") != cid:
                    continue
                if ev.get("lease_until", 0.0) > now and ev.get("lease_owner") == cid:
                    continue
                # Stop hammering auto-retry after 3 explicit client errors; still readable in recent list
                if ev.get("attempts", 0) >= 3:
                    continue
                ev["lease_owner"] = cid
                ev["lease_until"] = now + DEFAULT_LEASE_SEC
                ev["attempts"] = int(ev.get("attempts", 0)) + 1
                leased.append(_public_event_view(ev))
                if len(leased) >= max(1, max_items):
                    break

        pending_count = sum(1 for e in _PENDING if not e.get("delivered"))
        return {
            "status": "ok",
            "client_id": cid,
            "is_leader": is_leader,
            "leader_client_id": leader,
            "pending_count": pending_count,
            "events": leased,
            "recent_undelivered": [
                _public_event_view(e) for e in list(_PENDING)[-10:] if not e.get("delivered")
            ],
        }


def ack_event(
    *,
    event_id: str,
    delivered: bool,
    reason: str = "",
    client_id: str = "",
    release_lease: bool = False,
) -> dict[str, Any]:
    ev_id = (event_id or "").strip()
    if not ev_id:
        return {"status": "error", "message": "Missing event_id"}

    should_fallback = False
    with _LOCK:
        target = next((e for e in _RECENT if e["event_id"] == ev_id), None)
        if not target:
            return {"status": "not_found", "event_id": ev_id}
        if delivered:
            target["delivered"] = True
            target["delivered_at"] = time.time()
            target["delivered_by"] = client_id
            target["last_error"] = ""
            # Drop from pending list
            _PENDING[:] = [e for e in _PENDING if e["event_id"] != ev_id]
        else:
            target["last_error"] = (reason or "auto_send_failed")[:200]
            if release_lease:
                target["lease_owner"] = None
                target["lease_until"] = 0.0
            should_fallback = not target.get("fallback_sent")

    if should_fallback:
        threading.Thread(
            target=_trigger_fallback,
            args=(ev_id, reason or "auto_send_failed"),
            daemon=True,
        ).start()

    return {
        "status": "ok",
        "event_id": ev_id,
        "delivered": bool(delivered),
        "fallback_triggered": should_fallback,
    }


def get_notifier_status() -> dict[str, Any]:
    now = time.time()
    with _LOCK:
        _prune_clients_locked(now)
        leader = _pick_leader_client_locked(now)
        clients = [
            {
                "client_id": cid,
                "is_leader": cid == leader,
                "age_sec": round(now - info["last_seen"], 1),
                "visible": info.get("visible", False),
                "has_conv": info.get("has_conv", False),
                "auto_send": info.get("auto_send", True),
                "url": info.get("url", ""),
            }
            for cid, info in _CLIENTS.items()
        ]
        pending_count = sum(1 for e in _PENDING if not e.get("delivered"))
        return {
            "tampermonkey_online": leader is not None,
            "connected_clients": len(clients),
            "leader_client_id": leader,
            "clients": clients,
            "pending_count": pending_count,
            "desktop_fallback_enabled": _env_bool("NOTIFY_DESKTOP_ENABLED", True),
            "clipboard_copy_enabled": _env_bool("NOTIFY_COPY_CLIPBOARD", False),
            "fallback_delay_sec": _get_fallback_delay(),
            "recent_events": [_public_event_view(e) for e in list(_RECENT)[:10]],
        }
