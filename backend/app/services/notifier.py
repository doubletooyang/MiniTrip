from __future__ import annotations

import asyncio
import logging
import re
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
        "wecombot",
        "schan",
        "serverchan",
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

_NATIVE_HTTPX_SCHEMES: frozenset[str] = frozenset(
    {"wecom", "wecombot", "schan", "serverchan", "wxpusher", "bark", "barks", "tgram"}
)


def validate_apprise_url(url: str) -> str:
    """Validate that a notification URL is a SINGLE URL using an explicitly whitelisted Apprise
    scheme, rejecting multi-URL delimiters (commas, whitespace, semicolons, percent-encoded
    delimiters), backslashes, and SSRF targets (loopback/private/metadata IPs & local domains).
    """
    import ipaddress
    from app.services.url_guard import _BLOCKED_HOSTNAMES, _BLOCKED_SUFFIXES, _is_disallowed_ip

    cleaned = (url or "").strip()
    if not cleaned:
        raise ValueError("推送地址不能为空")
    if any(ch.isspace() or ord(ch) < 32 or ch in (",", ";", "\\", "#") for ch in cleaned):
        raise ValueError("推送地址只能填写单条有效 URL，禁止包含逗号、分号、反斜杠、井号(#)、空格或换行符")
    low = cleaned.lower()
    if any(tok in low for tok in ("%2c", "%3b", "%0a", "%0d", "%23")):
        raise ValueError("推送地址禁止包含编码后的分隔符、锚点或换行符")
    if cleaned.count("://") != 1:
        raise ValueError("推送地址格式无效，必须且只能包含一个合法协议头（例如 wecom://、tgram://、bark://）")
    scheme, remainder = cleaned.split("://", 1)
    scheme = scheme.strip().lower()
    if not remainder.strip():
        raise ValueError("推送地址缺少目标密钥或服务器信息")
    if scheme not in ALLOWED_APPRISE_SCHEMES:
        raise ValueError(f"不支持的推送协议 `{scheme}://`，请使用受支持的通知渠道协议")

    # SSRF protection on custom-host Apprise schemes (json://, form://, bark://, ntfy://, etc.)
    if not settings.allow_private_watch_urls:
        parsed_host = (urlsplit(f"https://{remainder}").hostname or "").strip().lower().rstrip(".")
        if parsed_host:
            if parsed_host in _BLOCKED_HOSTNAMES or any(parsed_host.endswith(s) for s in _BLOCKED_SUFFIXES):
                raise ValueError(f"出于安全防护（SSRF），推送地址禁止指向本机或内网域名 `{parsed_host}`")
            try:
                ip_obj = ipaddress.ip_address(parsed_host)
            except ValueError:
                ip_obj = None
            if ip_obj is not None and _is_disallowed_ip(ip_obj):
                raise ValueError(f"出于安全防护（SSRF），推送地址禁止指向私网/回环/元数据 IP `{parsed_host}`")

    if scheme not in _NATIVE_HTTPX_SCHEMES:
        try:
            import apprise
        except ImportError as exc:
            raise ValueError(
                f"推送协议 `{scheme}://` 需要可选依赖 `apprise`。"
                "请先运行 `uv sync --extra notify-extra`，或改用免额外依赖的原生手机渠道（wecom / serverchan / wxpusher / bark / telegram）。"
            ) from exc
        try:
            probe = apprise.Apprise()
            probe.add(cleaned)
            if len(probe) > 1:
                raise ValueError("单条推送渠道仅允许配置 1 个目标地址，已拒绝复合地址")
        except ValueError:
            raise
        except Exception:
            pass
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
    headers = {"Content-Type": "application/json", "User-Agent": "MiniTrip-Event-Bridge/0.7.0"}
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
    headers = {"Content-Type": "application/json", "User-Agent": "MiniTrip-Event-Bridge/0.7.0"}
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


_CHANNEL_TYPE_ALLOWED_SCHEMES: dict[str, frozenset[str]] = {
    "wecom": frozenset({"wecom", "wecombot"}),
    "serverchan": frozenset({"schan", "serverchan"}),
    "wxpusher": frozenset({"wxpusher"}),
    "bark": frozenset({"bark", "barks"}),
    "telegram": frozenset({"tgram"}),
    "email": frozenset({"mailto", "mailtos"}),
}


def build_apprise_url(channel_type: str, credential: str) -> str:
    """Converts a plain user credential/webhook URL into a strictly typed Apprise URL.
    Enforces that named channel types cannot be used to smuggle unrelated schemes (e.g. `json://`).
    """
    cred = (credential or "").strip()
    ct = (channel_type or "").strip().lower()

    # Handle full HTTPS webhook URLs pasted by users BEFORE generic scheme pass-through
    if ct == "wecom":
        if cred.lower().startswith(("http://", "https://")) and "key=" in cred:
            key = cred.split("key=", 1)[1].split("&", 1)[0].strip()
            return f"wecom://{key}"
        if "://" not in cred:
            if "key=" in cred:
                cred = cred.split("key=", 1)[1].split("&", 1)[0].strip()
            return f"wecom://{cred}"
    elif ct == "bark":
        if cred.lower().startswith(("http://", "https://")):
            parsed = urlsplit(cred)
            key = parsed.path.strip("/").split("/", 1)[0]
            host = parsed.netloc or "api.day.app"
            scheme = "barks" if parsed.scheme.lower() == "https" else "bark"
            return f"{scheme}://{key}@{host}"
        if "://" not in cred:
            return f"bark://{cred}@api.day.app"
    elif ct == "serverchan" and "://" not in cred:
        return f"schan://{cred}"
    elif ct == "wxpusher" and "://" not in cred:
        return f"wxpusher://{cred}"
    elif ct == "telegram" and "://" not in cred:
        return f"tgram://{cred}"

    if "://" in cred:
        scheme = cred.split("://", 1)[0].strip().lower()
        expected = _CHANNEL_TYPE_ALLOWED_SCHEMES.get(ct)
        if expected is not None and scheme not in expected:
            raise ValueError(
                f"渠道类型 `{ct}` 不允许使用 `{scheme}://` 协议（如需自定义协议请选择 custom_apprise）"
            )
        return cred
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


def _send_native_httpx(safe_url: str, title: str, body: str) -> bool | None:
    """Zero-Apprise lightweight `httpx` direct push for the 5 core mobile personal channels:
    WeCom webhook (`wecom://`), ServerChan (`schan://`), WxPusher (`wxpusher://`),
    Bark (`bark://`/`barks://`), and Telegram (`tgram://`, always disabling link previews).
    Returns `True`/`False` when handled natively, or `None` for non-core schemes handled by optional `apprise`.
    """
    from app.services.browser_session import resolve_proxy_url
    from app.services.url_guard import validate_outbound_url

    scheme, remainder = safe_url.split("://", 1)
    scheme = scheme.strip().lower()
    if scheme not in _NATIVE_HTTPX_SCHEMES:
        return None

    # Strip query & fragment strictly so `#` or `?` can never spoof host/path/parameters
    clean_rem = remainder.split("#", 1)[0].split("?", 1)[0].strip("/")
    proxy_url = resolve_proxy_url()
    client_kwargs: dict[str, Any] = {"timeout": 10.0, "follow_redirects": False}
    if proxy_url:
        client_kwargs["proxy"] = proxy_url

    try:
        with httpx.Client(**client_kwargs) as client:
            if scheme in ("wecom", "wecombot"):
                key = clean_rem.split("/", 1)[0].strip()
                if not re.fullmatch(r"[A-Za-z0-9_-]{4,128}", key):
                    return False
                resp = client.post(
                    "https://qyapi.weixin.qq.com/cgi-bin/webhook/send",
                    params={"key": key},
                    json={"msgtype": "markdown", "markdown": {"content": f"**{title}**\n{body}"}},
                )
                return resp.status_code == 200 and int((resp.json() or {}).get("errcode", 0)) == 0

            if scheme in ("schan", "serverchan"):
                send_key = clean_rem.split("/", 1)[0].strip()
                if not re.fullmatch(r"[A-Za-z0-9_-]{4,128}", send_key):
                    return False
                m_sctp = re.fullmatch(r"sctp(\d+)t[A-Za-z0-9_-]+", send_key, re.IGNORECASE)
                if m_sctp:
                    uid = m_sctp.group(1)
                    ep = f"https://{uid}.push.ft07.com/send/{send_key}.send"
                else:
                    ep = f"https://sctapi.ftqq.com/{send_key}.send"
                validate_outbound_url(ep, has_proxy=bool(proxy_url))
                resp = client.post(ep, json={"title": title[:256], "desp": body})
                if not (200 <= resp.status_code < 300):
                    return False
                data = resp.json() if resp.content else {}
                return int(data.get("code", 0)) == 0

            if scheme == "wxpusher":
                parts = [p for p in clean_rem.split("/") if p]
                if len(parts) < 2:
                    return False
                app_token, uids = parts[0], parts[1:]
                if not re.fullmatch(r"[A-Za-z0-9_-]{4,128}", app_token):
                    return False
                if not all(re.fullmatch(r"[A-Za-z0-9_-]{2,128}", u) for u in uids):
                    return False
                resp = client.post(
                    "https://wxpusher.zjiecode.com/api/send/message",
                    json={
                        "appToken": app_token,
                        "content": f"{title}\n\n{body}",
                        "summary": title[:100],
                        "contentType": 1,
                        "uids": uids,
                    },
                )
                return resp.status_code == 200 and int((resp.json() or {}).get("code", 0)) == 1000

            if scheme in ("bark", "barks"):
                auth_tuple: tuple[str, str] | None = None
                if "@" in clean_rem:
                    # Support BOTH `bark://<device_key>@host[:port]` AND `bark://user:pass@host[:port]/<device_key>`
                    if clean_rem.count("@") != 1:
                        return False
                    left, right = clean_rem.split("@", 1)
                    if "/" in right:
                        host_netloc, path_key = right.split("/", 1)
                        device_key = path_key.strip("/").split("/", 1)[0]
                        if ":" in left:
                            u, pw = left.split(":", 1)
                            auth_tuple = (u, pw)
                    else:
                        host_netloc = right.strip() or "api.day.app"
                        device_key = left.strip("/")
                elif "/" in clean_rem:
                    host_netloc, path_key = clean_rem.split("/", 1)
                    device_key = path_key.strip("/").split("/", 1)[0]
                else:
                    device_key, host_netloc = clean_rem, "api.day.app"

                if not device_key or not host_netloc or not re.fullmatch(r"[A-Za-z0-9_.-]{2,128}", device_key):
                    return False
                if any(ch in host_netloc for ch in ("@", "#", "?", "/", "\\")):
                    return False
                parsed_host = urlsplit(f"https://{host_netloc}")
                hostname = (parsed_host.hostname or "").lower()
                if not hostname:
                    return False
                proto = "https" if (scheme == "barks" or hostname == "api.day.app") else "http"
                push_url = f"{proto}://{parsed_host.netloc}/push"
                validate_outbound_url(push_url, has_proxy=bool(proxy_url))
                post_kwargs: dict[str, Any] = {
                    "json": {"device_key": device_key, "title": title, "body": body}
                }
                if auth_tuple is not None:
                    post_kwargs["auth"] = auth_tuple
                resp = client.post(push_url, **post_kwargs)
                return resp.status_code == 200 and int((resp.json() or {}).get("code", 200)) == 200

            if scheme == "tgram":
                parts = [p for p in clean_rem.split("/") if p]
                if len(parts) < 2:
                    return False
                raw_token = re.sub(r"^bot(?=\d+:)", "", parts[0], flags=re.IGNORECASE)
                chat_id = parts[1]
                if not re.fullmatch(r"\d+:[A-Za-z0-9_-]{8,128}", raw_token):
                    return False
                if not re.fullmatch(r"-?\d+|@[A-Za-z0-9_]{3,64}", chat_id):
                    return False
                resp = client.post(
                    f"https://api.telegram.org/bot{raw_token}/sendMessage",
                    json={
                        "chat_id": chat_id,
                        "text": f"{title}\n\n{body}",
                        "disable_web_page_preview": True,
                    },
                )
                return resp.status_code == 200 and bool((resp.json() or {}).get("ok"))
    except Exception as exc:
        logger.warning("Native httpx push failed (%s): %s", scheme, exc)
        return False
    return None


def _send_via_apprise(urls: list[str], title: str, body: str) -> bool:
    if not urls:
        return False
    any_ok = False
    apprise_urls: list[str] = []

    for url in urls:
        try:
            safe_url = validate_apprise_url(url)
        except ValueError as exc:
            logger.warning("Skipping invalid stored notification URL: %s", exc)
            continue
        native_res = _send_native_httpx(safe_url, title=title, body=body)
        if native_res is not None:
            if native_res:
                any_ok = True
            continue
        apprise_urls.append(safe_url)

    if not apprise_urls:
        return any_ok

    try:
        import apprise
    except ImportError:
        logger.warning(
            "扩展推送渠道（%s）需要可选依赖 apprise，请运行 `uv sync --extra notify-extra` 安装。",
            ", ".join(u.split("://", 1)[0] for u in apprise_urls),
        )
        return any_ok

    try:
        apobj = apprise.Apprise()
        for safe_url in apprise_urls:
            before = len(apobj)
            apobj.add(_harden_apprise_url_against_bot_preview(safe_url))
            if len(apobj) - before > 1:
                logger.warning("Blocked multi-target Apprise URL expansion during notify")
                return any_ok
        if len(apobj) == 0:
            return any_ok
        return bool(apobj.notify(title=title, body=body)) or any_ok
    except Exception as exc:
        logger.warning("Apprise notify failed: %s", exc)
        return any_ok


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
        elif severity in ("drop", "availability") and ch.notify_on_drop:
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
                elif severity in ("drop", "availability") and ch.notify_on_drop:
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
