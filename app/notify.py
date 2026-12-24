"""T15：把提醒发出去——Windows 通知、飞书 / 企业微信 / 钉钉群机器人、QQ 机器人（qqbot.py）。声音在界面里放。

notify_loop 每几秒取一批没发过的提醒（events.sent=0），按当时的设置发，结果写进 sent_note，界面能看到。
失败路径：webhook 超时 / 地址失效 / 平台返回错误码 → 记 ✗ 和原因，不重试（避免刷屏）；Windows 通知起不来 → 记 ✗。
所有渠道都不影响发布和监控本身。
"""
from __future__ import annotations

import asyncio
import base64
import hashlib
import hmac
import json
import locale
import logging
import re
import subprocess
import sys
import time
import urllib.error
import urllib.parse
import urllib.request
from typing import Callable
from xml.sax.saxutils import escape

from . import config, db, qqbot, settings, wecombot

log = logging.getLogger("sph.notify")
KIND_SETTING = {"need_you": "notify_need_you", "offline": "notify_offline", "task_failed": "notify_task_failed", "comment_failed": "notify_task_failed",
                "hot": "notify_rules", "cold": "notify_rules",
                "review": "notify_review", "comment": "notify_comment", "daily": "daily_on"}
APP_TAG = f"【{config.APP_TITLE}】"


SENDING = "发送中…"
# 平台的频率限制（官方文档）：企业微信、钉钉、QQ 单个群每分钟 20 条，智能机器人 30 条，飞书每秒 5 条、每分钟 100 条。每条之间至少隔这么久
GAPS = {"wecom": 3.1, "dingtalk": 3.1, "qq": 3.1, "wecom_ai": 2.1, "feishu": 0.7, "lark": 0.7}
MAX_BYTES = {"wecom": 2048, "dingtalk": 15000, "feishu": 15000, "lark": 15000, "qq": 4000}   # 企业微信写明 2048，飞书、钉钉整个请求 20 KB
HINTS = {"feishu": {19021: "签名校验没通过：密钥不对，或这台电脑的时间不准", 19022: "机器人开了 IP 白名单，这台电脑不在里面",
                    19024: f"机器人设了自定义关键词，请把「{config.APP_TITLE}」加进关键词", 19001: "机器人地址不对，或机器人已被移出群",
                    11232: "飞书正忙（整点、半点常见），过一会再试", 9499: "飞书说格式不对"},
         "wecom": {93000: "机器人地址不对，或机器人已被移出群", 45009: "发得太快，超过每分钟 20 条"},
         "dingtalk": {310000: f"没过钉钉的安全设置：关键词要有「{config.APP_TITLE}」，或加签密钥、IP 不对", 130101: "发得太快，超过每分钟 20 条"}}
HINTS["lark"] = HINTS["feishu"]
_next: dict[str, float] = {}   # 机器人 id → 最早什么时候能发下一条


def cut(text: str, limit: int) -> str:
    """按字节截断（一个汉字 3 字节），超了整条都发不出去。"""
    return text if len(text.encode()) <= limit else text.encode()[:limit - 3].decode("utf-8", "ignore") + "…"


# ---------------- webhook ----------------
def build_request(hook: dict, text: str, now: float | None = None) -> tuple[str, dict]:
    """返回 (url, json body)。文本前加「【大o狗分发版】」：钉钉 / 企业微信机器人常设「关键词」校验，用户可以把这个当关键词。

    加签（两家公开文档的算法）：钉钉 hmac_sha256(key=secret, msg="{毫秒时间戳}\\n{secret}") → base64，放到地址参数；
    飞书 hmac_sha256(key="{秒时间戳}\\n{secret}", msg=空) → base64，放进请求体。
    """
    now = time.time() if now is None else now
    kind, url, secret = hook["kind"], hook["url"], hook.get("secret") or ""
    content = cut(f"{APP_TAG}{text}", MAX_BYTES[kind])
    content = re.sub(r"<(?=\s*(@|/?at\b))", "＜", content, flags=re.I)   # 标题、昵称里带 @所有人 的写法不能真的去 @ 人
    if kind == "wecom":
        return url, {"msgtype": "text", "text": {"content": content}}
    if kind == "dingtalk":
        if secret:
            ts = str(int(now * 1000))
            sign = base64.b64encode(hmac.new(secret.encode(), f"{ts}\n{secret}".encode(), hashlib.sha256).digest()).decode()
            url += ("&" if "?" in url else "?") + urllib.parse.urlencode({"timestamp": ts, "sign": sign})
        return url, {"msgtype": "text", "text": {"content": content}}
    # 飞书 / Lark
    body: dict = {"msg_type": "text", "content": {"text": content}}
    if secret:
        ts = str(int(now))
        body["timestamp"] = ts
        body["sign"] = base64.b64encode(hmac.new(f"{ts}\n{secret}".encode(), b"", hashlib.sha256).digest()).decode()
    return url, body


def parse_reply(kind: str, status: int, raw: bytes) -> str:
    """平台回包 → 空串 = 成功，否则是原因。三家成功都是 errcode/code = 0。"""
    try:
        j = json.loads(raw.decode("utf-8", "replace") or "{}")
    except ValueError:
        j = None
    if not isinstance(j, dict):
        return "对方返回的内容看不懂" if status == 200 else f"HTTP {status}"
    code = j.get("errcode", j.get("code", j.get("StatusCode")))
    if status == 200 and code in (0, "0"):
        return ""
    if code is None:
        return f"HTTP {status}"
    if hint := HINTS.get(kind, {}).get(code):
        return f"{hint}（错误码 {code}）"
    return f"{code} {j.get('errmsg') or j.get('msg') or j.get('StatusMessage') or ''}".strip()


def _http_post(url: str, body: dict, timeout: float = 10) -> tuple[int, bytes]:
    req = urllib.request.Request(url, data=json.dumps(body, ensure_ascii=False).encode(), method="POST",
                                 headers={"Content-Type": "application/json; charset=utf-8"})
    try:
        with urllib.request.urlopen(req, timeout=timeout) as r:  # noqa: S310  地址已限定为三家机器人域名
            return r.status, r.read()
    except urllib.error.HTTPError as e:
        return e.code, e.read() or b""


def net_error(e: Exception) -> str:
    """断网、超时说人话。超时的可能其实已经送到，所以不自动补发。"""
    why = getattr(e, "reason", e)
    if isinstance(why, TimeoutError) or "timed out" in str(why):
        return "超时，没等到对方回应（可能已送到，没有自动补发）"
    if isinstance(e, (urllib.error.URLError, OSError)):
        return f"连不上网络或对方服务器（{str(why)[:60]}）"
    return type(e).__name__   # 不带原文：里面可能有机器人地址


async def send_webhook(hook: dict, text: str, poster: Callable = _http_post) -> str:
    """发一条；返回空串 = 成功，否则原因。地址在保存时已校验，这里再校验一次（防手改数据库）。"""
    ok, err = settings.check_webhook(hook)
    if err:
        return err
    now = time.monotonic()
    at = _next[ok["id"]] = max(now, _next.get(ok["id"], 0) + GAPS[ok["kind"]])
    if at > now:
        await asyncio.sleep(at - now)
    if ok["kind"] == "wecom_ai":
        return await wecombot.send(ok, f"{APP_TAG}{text}")
    if ok["kind"] == "qq":
        return await qqbot.send(ok, cut(f"{APP_TAG}{text}", MAX_BYTES["qq"]))
    url, body = build_request(ok, text)
    try:
        status, raw = await asyncio.to_thread(poster, url, body)
    except Exception as e:  # noqa: BLE001  断网 / 超时 / DNS
        return net_error(e)
    return parse_reply(hook["kind"], status, raw)


# ---------------- Windows 通知 ----------------
_PS_AUMID = r"{1AC14E77-02E7-4E5D-B744-2EB1AE5198B7}\WindowsPowerShell\v1.0\powershell.exe"


def toast_script(title: str, body: str) -> str:
    """用系统自带的 Windows.UI.Notifications 弹通知（借 PowerShell 的应用 ID，不用装模块）。"""
    xml = (f'<toast><visual><binding template="ToastGeneric"><text>{escape(title)}</text>'
           f"<text>{escape(body)}</text></binding></visual></toast>")
    return (
        "$ProgressPreference = 'SilentlyContinue';"
        "[Windows.UI.Notifications.ToastNotificationManager, Windows.UI.Notifications, ContentType = WindowsRuntime] > $null;"
        "[Windows.Data.Xml.Dom.XmlDocument, Windows.Data.Xml.Dom.XmlDocument, ContentType = WindowsRuntime] > $null;"
        "$x = New-Object Windows.Data.Xml.Dom.XmlDocument;"
        f"$x.LoadXml('{xml.replace(chr(39), chr(39) * 2)}');"  # PowerShell 单引号字符串里 ' 写成 ''
        "$t = [Windows.UI.Notifications.ToastNotification]::new($x);"
        f"[Windows.UI.Notifications.ToastNotificationManager]::CreateToastNotifier('{_PS_AUMID}').Show($t)"
    )


async def send_toast(title: str, body: str) -> str:
    if sys.platform != "win32":
        return "不是 Windows"
    enc = base64.b64encode(toast_script(APP_TAG + title, body[:200]).encode("utf-16-le")).decode()
    try:
        p = await asyncio.create_subprocess_exec(
            "powershell", "-NoProfile", "-NonInteractive", "-EncodedCommand", enc,
            stdout=asyncio.subprocess.DEVNULL, stderr=asyncio.subprocess.PIPE,
            creationflags=getattr(subprocess, "CREATE_NO_WINDOW", 0))
        _, err = await asyncio.wait_for(p.communicate(), timeout=20)
    except Exception as e:  # noqa: BLE001
        return f"{type(e).__name__}"
    return "" if p.returncode == 0 else ps_error(err or b"") or f"退出码 {p.returncode}"


def ps_error(raw: bytes) -> str:
    """PowerShell 的 stderr 是 CLIXML 包着的（中文系统下是本机编码），取第一条错误的正文。"""
    try:
        text = raw.decode("utf-8")
    except UnicodeDecodeError:
        text = raw.decode(locale.getpreferredencoding(False), "replace")
    m = re.search(r'<S S="Error">(.*?)</S>', text)
    msg = m.group(1) if m else text
    return re.sub(r"_x000[DA]_", " ", msg).strip()[:120]


# ---------------- 派发 ----------------
async def dispatch(ev: dict, s: dict | None = None, poster: Callable = _http_post, toaster: Callable | None = None) -> str:
    """按设置发一条提醒，返回各渠道结果；这类提醒被关掉了返回「未开启」。"""
    s = s or settings.get_all()
    if not s.get(KIND_SETTING.get(ev["kind"], ""), True):
        return "这类提醒已关闭"
    notes = []
    if s["toast_on"]:
        err = await (toaster or send_toast)(ev["title"], ev["body"])
        notes.append("Windows 通知 " + ("✓" if not err else f"✗ {err}"))
    text = f"{ev['title']}\n{ev['body']}".strip()
    for h in s["webhooks"]:
        if not h.get("on", True):
            continue
        err = await send_webhook(h, text, poster)
        notes.append(f"{h.get('name') or settings.BOT_NAMES[h['kind']]} " + ("✓" if not err else f"✗ {err}"))
    return "；".join(notes) or "没有开启任何通知渠道（只在界面里显示）"


async def notify_loop(tick: float = 5) -> None:
    # 上次发到一半程序关了：不知道送到没有，不重发，写明
    db.execute("UPDATE events SET sent_note='发送途中程序关闭，结果未确认，没有补发' WHERE sent=1 AND sent_note=?", (SENDING,))
    while True:
        try:
            for ev in db.q("SELECT * FROM events WHERE sent=0 ORDER BY id LIMIT 10"):
                # 先记成「发过了」再发：中途出错或关程序，下次不会重复发给群里
                db.execute("UPDATE events SET sent=1, sent_note=? WHERE id=?", (SENDING, ev["id"]))
                try:
                    note = await dispatch(ev)
                except Exception as e:  # noqa: BLE001
                    log.exception("提醒 #%s 发送异常", ev["id"])
                    note = f"✗ {type(e).__name__}"
                db.execute("UPDATE events SET sent=1, sent_note=? WHERE id=?", (note[:500], ev["id"]))
                log.info("提醒 #%s %s → %s", ev["id"], ev["title"], note)
        except asyncio.CancelledError:
            raise
        except Exception:  # noqa: BLE001
            log.exception("通知循环异常")
        await asyncio.sleep(tick)
