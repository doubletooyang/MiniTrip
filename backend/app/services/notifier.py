from __future__ import annotations

import asyncio
import logging
from datetime import datetime, timezone
from typing import Any
from urllib.parse import urlsplit

import httpx
from sqlalchemy import select
from sqlalchemy.orm import Session

from app.config import settings
from app.models import AlertLog, NotificationChannel

logger = logging.getLogger(__name__)

ALLOWED_APPRISE_SCHEMES: frozenset[str] = frozenset(
    {
        "wecom",
        "schan",
        "wxpusher",
        "bark",
        "barks",
        "tgram",
        "mailto",
        "mailtos",
        "lark",
        "feishu",
        "dingtalk",
        "discord",
        "slack",
        "ntfy",
        "ntfys",
        "gotify",
        "gotifys",
        "pushover",
        "pbul",
        "json",
        "jsons",
        "form",
        "forms",
        "matrix",
        "matrixs",
        "msteams",
        "pushdeer",
        "pushdeers",
        "qpush",
    }
)


def validate_apprise_url(url: str) -> str:
    """Validate that a notification URL uses an explicitly whitelisted Apprise scheme
    (rejects dangerous schemes such as `file://`, `exec://`, `javascript:`, etc.).
    """
    cleaned = (url or "").strip()
    if "://" not in cleaned:
        raise ValueError("推送地址格式无效，必须包含合法协议头（例如 wecom://、tgram://、bark://）")
    scheme = cleaned.split("://", 1)[0].strip().lower()
    if scheme not in ALLOWED_APPRISE_SCHEMES:
        raise ValueError(f"不支持的推送协议 `{scheme}://`，请使用受支持的通知渠道协议")
    return cleaned


def mask_apprise_url(url: str) -> str:
    """Redact credentials/tokens from an Apprise URL before returning it from read APIs."""
    raw = (url or "").strip()
    if "://" not in raw:
        return "****"
    scheme, rest = raw.split("://", 1)
    if not rest:
        return f"{scheme}://****"
    parsed = urlsplit(f"https://{rest}")
    host_hint = ""
    if parsed.hostname and "." in parsed.hostname:
        host_hint = f"@{parsed.hostname}"
    prefix = rest[:4] if len(rest) > 8 else ""
    suffix = rest[-3:] if len(rest) > 10 and not host_hint else ""
    return f"{scheme}://{prefix}****{suffix}{host_hint}"


def emit_agent_webhook(event_type: str, data: dict[str, Any]) -> bool:
    """Push a structured JSON event (`minitrip.event.v1`) to an external 24/7 Personal Agent
    Harness webhook (`AGENT_WEBHOOK_URL`) when configured. Best-effort with a short timeout
    so monitoring loops never stall if the remote harness is temporarily unreachable.
    """
    url = (settings.agent_webhook_url or "").strip()
    if not url:
        return False
    headers = {"Content-Type": "application/json", "User-Agent": "MiniTrip-Event-Bridge/0.6.1"}
    token = (settings.agent_webhook_token or "").strip()
    if token:
        headers["Authorization"] = f"Bearer {token}"
    envelope = {
        "schema": "minitrip.event.v1",
        "event_type": event_type,
        "timestamp": datetime.now(timezone.utc).isoformat(),
        "data": data,
    }
    try:
        resp = httpx.post(url, json=envelope, headers=headers, timeout=8.0)
        return 200 <= resp.status_code < 300
    except Exception as exc:
        logger.warning("Agent webhook delivery failed (%s): %s", event_type, exc)
        return False


async def emit_agent_webhook_async(event_type: str, data: dict[str, Any]) -> bool:
    """Non-blocking async variant so background monitoring never stalls the FastAPI event loop."""
    url = (settings.agent_webhook_url or "").strip()
    if not url:
        return False
    headers = {"Content-Type": "application/json", "User-Agent": "MiniTrip-Event-Bridge/0.6.1"}
    token = (settings.agent_webhook_token or "").strip()
    if token:
        headers["Authorization"] = f"Bearer {token}"
    envelope = {
        "schema": "minitrip.event.v1",
        "event_type": event_type,
        "timestamp": datetime.now(timezone.utc).isoformat(),
        "data": data,
    }
    try:
        async with httpx.AsyncClient(timeout=8.0) as client:
            resp = await client.post(url, json=envelope, headers=headers)
        return 200 <= resp.status_code < 300
    except Exception as exc:
        logger.warning("Agent webhook delivery failed (%s): %s", event_type, exc)
        return False


CHANNEL_TEMPLATES = [
    {
        "channel_type": "wecom",
        "label": "企业微信机器人（可直接推到普通微信，最推荐）",
        "example_url": "wecom://<webhook_key>",
        "hint": "在微信/企业微信建一个只有自己的群，添加群机器人后复制 Webhook 地址里 key= 后面的那串字符即可。",
    },
    {
        "channel_type": "serverchan",
        "label": "个人微信推送（通过 Server酱 公众号中转）",
        "example_url": "schan://<send_key>",
        "hint": "微信官方不免费开放个人推送，关注「Server酱」公众号获取 SendKey 后，程序即可通过服务号推到你的个人微信。",
    },
    {
        "channel_type": "wxpusher",
        "label": "个人微信推送（通过 WxPusher 公众号中转）",
        "example_url": "wxpusher://<app_token>/<uid>",
        "hint": "免费开源微信中转服务，填入 AppToken 和你的 UID 即可直推个人微信。",
    },
    {
        "channel_type": "bark",
        "label": "iPhone 原生强提醒（Bark App）",
        "example_url": "bark://<device_key>@api.day.app",
        "hint": "App Store 安装免费开源的 Bark 后复制里面的设备码（Key），iPhone 锁屏直接弹窗提醒。",
    },
    {
        "channel_type": "telegram",
        "label": "Telegram 机器人",
        "example_url": "tgram://<bot_token>/<chat_id>",
        "hint": "填入 @BotFather 分配的 Bot Token 和你的 Chat ID。",
    },
    {
        "channel_type": "email",
        "label": "电子邮件",
        "example_url": "mailtos://<user>:<app_password>@smtp.gmail.com?to=<target@example.com>",
        "hint": "填入发件邮箱、SMTP 授权码及收件邮箱（支持 QQ 邮箱 / 163 / Gmail）。",
    },
    {
        "channel_type": "custom_apprise",
        "label": "飞书 / 钉钉 / 其他推送地址",
        "example_url": "lark://<webhook_token>",
        "hint": "支持飞书、钉钉、Discord、Slack 等 100+ 渠道的 Webhook 或推送地址。",
    },
]


def build_apprise_url(channel_type: str, credential: str) -> str:
    """Converts a plain user credential/key into an Apprise URL (if not already a full URL)."""
    cred = (credential or "").strip()
    if "://" in cred:
        return cred
    ct = (channel_type or "").lower()
    if ct == "wecom":
        if "key=" in cred:
            cred = cred.split("key=", 1)[1].split("&", 1)[0]
        return f"wecom://{cred}"
    if ct == "serverchan":
        return f"schan://{cred}"
    if ct == "wxpusher":
        return f"wxpusher://{cred}"
    if ct == "bark":
        if cred.startswith("http"):
            cred = cred.rstrip("/").rsplit("/", 1)[-1]
        return f"bark://{cred}@api.day.app"
    if ct == "telegram":
        return f"tgram://{cred}"
    return cred


def _harden_apprise_url_against_bot_preview(url: str) -> str:
    """Disable automatic link-preview bot crawling on channels that support it (e.g. Telegram)
    so chat preview bots never trigger artificial affiliate redirect clicks.
    """
    raw = (url or "").strip()
    if raw.lower().startswith("tgram://") and "preview=" not in raw.lower():
        sep = "&" if "?" in raw else "?"
        return f"{raw}{sep}preview=no"
    return raw


def _send_via_apprise(urls: list[str], title: str, body: str) -> bool:
    if not urls:
        return False
    try:
        import apprise

        apobj = apprise.Apprise()
        for url in urls:
            apobj.add(_harden_apprise_url_against_bot_preview(url))
        return bool(apobj.notify(title=title, body=body))
    except Exception as exc:
        logger.warning("Apprise notify failed: %s", exc)
        return False


def dispatch_alert(
    db: Session,
    severity: str,
    title: str,
    message: str,
    watch_id: int | None = None,
    extra_webhook_data: dict[str, Any] | None = None,
) -> AlertLog:
    """Sends notifications to all enabled channels matching the severity and persists AlertLog."""
    channels = list(db.scalars(select(NotificationChannel).where(NotificationChannel.is_enabled.is_(True))))

    matched: list[NotificationChannel] = []
    for ch in channels:
        if severity == "bug_deal" and ch.notify_on_bug_deal:
            matched.append(ch)
        elif severity == "drop" and ch.notify_on_drop:
            matched.append(ch)
        elif severity == "verification" and ch.notify_on_verification:
            matched.append(ch)
        elif severity == "info":
            matched.append(ch)

    urls = [c.apprise_url for c in matched]
    channel_names = ", ".join(c.name for c in matched)
    delivered = _send_via_apprise(urls, title=title, body=message) if urls else False

    log_entry = AlertLog(
        watch_id=watch_id,
        severity=severity,
        title=title,
        message=message,
        channels_sent=channel_names or "未配置推送渠道（仅站内记录）",
        delivered=delivered,
    )
    db.add(log_entry)
    db.commit()
    db.refresh(log_entry)
    webhook_payload: dict[str, Any] = {
        "alert_id": log_entry.id,
        "watch_id": watch_id,
        "severity": severity,
        "title": title,
        "message": message,
        "delivered_to_channels": delivered,
    }
    if extra_webhook_data:
        webhook_payload.update(extra_webhook_data)
    emit_agent_webhook(f"alert.{severity}", webhook_payload)
    return log_entry


async def dispatch_alert_async(
    severity: str,
    title: str,
    message: str,
    watch_id: int | None = None,
    extra_webhook_data: dict[str, Any] | None = None,
) -> int:
    """Non-blocking alert dispatcher for async scheduler tasks.
    Runs DB + Apprise I/O in a worker thread with its own Session and dispatches webhooks asynchronously.
    """
    from app.database import SessionLocal

    def _run_sync() -> tuple[int, bool]:
        with SessionLocal() as local_db:
            channels = list(
                local_db.scalars(select(NotificationChannel).where(NotificationChannel.is_enabled.is_(True)))
            )
            matched: list[NotificationChannel] = []
            for ch in channels:
                if severity == "bug_deal" and ch.notify_on_bug_deal:
                    matched.append(ch)
                elif severity == "drop" and ch.notify_on_drop:
                    matched.append(ch)
                elif severity == "verification" and ch.notify_on_verification:
                    matched.append(ch)
                elif severity == "info":
                    matched.append(ch)

            urls = [c.apprise_url for c in matched]
            channel_names = ", ".join(c.name for c in matched)
            delivered = _send_via_apprise(urls, title=title, body=message) if urls else False

            log_entry = AlertLog(
                watch_id=watch_id,
                severity=severity,
                title=title,
                message=message,
                channels_sent=channel_names or "未配置推送渠道（仅站内记录）",
                delivered=delivered,
            )
            local_db.add(log_entry)
            local_db.commit()
            local_db.refresh(log_entry)
            return log_entry.id, delivered

    alert_id, delivered = await asyncio.to_thread(_run_sync)
    webhook_payload: dict[str, Any] = {
        "alert_id": alert_id,
        "watch_id": watch_id,
        "severity": severity,
        "title": title,
        "message": message,
        "delivered_to_channels": delivered,
    }
    if extra_webhook_data:
        webhook_payload.update(extra_webhook_data)
    await emit_agent_webhook_async(f"alert.{severity}", webhook_payload)
    return alert_id


def test_single_channel(channel: NotificationChannel) -> tuple[bool, str]:
    ok = _send_via_apprise(
        [channel.apprise_url],
        title="MiniTrip 通知测试 ✅",
        body=f"恭喜！通道「{channel.name}」({channel.channel_type}) 配置成功，后续降价与 Bug 价将通过此通道第一时间送达。",
    )
    if ok:
        return True, "测试推送已成功发送！"
    return False, "推送发送失败，请检查 Apprise URL、密钥或当前网络连通性。"
