"""QQ 官方机器人：发消息，以及拿会话 ID（openid）。文档 https://bot.q.qq.com/wiki/develop/api-v2/ （2026-12-22 查）。

  - 凭证：POST /app/getAppAccessToken {appId, clientSecret}；错误看返回里的 code，不看 HTTP 状态。
  - 发消息：POST /v2/groups/{group_openid}/messages 或 /v2/users/{openid}/messages，msg_type=0 + content，成功返回 id。
  - 会话 ID 不是群号 / QQ 号，每个机器人都不一样，只能从「有人 @ 它 / 私聊它」的事件里拿，所以要连一次 WebSocket 等用户发一句。
没有拿真实的机器人试过。
"""
from __future__ import annotations

import asyncio
import json
import time
import urllib.error
import urllib.request
from urllib.parse import urlparse

API = "https://api.bot.qq.com"
INTENTS = 1 << 25          # 群里 @ 机器人、用户私聊机器人
LISTEN_SEC = 120
HINTS = {100007: "AppID 不对，或机器人被停用", 100016: "AppID 或 AppSecret 不对", 10004: "没有这个机器人，请检查 AppID",
         100001: "请求太频繁，过一会再试", 40034105: "群主或管理员没有打开「机器人主动在群聊内发言」",
         40034100: "发得太快，超过 QQ 的频率限制", 40034101: "机器人不在这个群里，请先把它加进群", 40054003: "机器人不在这个群里，请先把它加进群",
         40054002: "机器人在群里被禁言了", 40054007: "消息太长", 40054010: "QQ 不让机器人发网址", 40054016: "机器人已下线，请到 QQ 开放平台看状态",
         40034006: "QQ 认为内容违规"}
_tokens: dict[str, tuple[str, str, float]] = {}   # AppID → (密钥, 凭证, 到期)


class QQError(RuntimeError):
    """原因直接给用户看。"""


def _call(path: str, body: dict | None = None, token: str = "") -> dict:
    data = None if body is None else json.dumps(body, ensure_ascii=False).encode()
    req = urllib.request.Request(API + path, data=data, headers={
        "Content-Type": "application/json", **({"Authorization": f"QQBot {token}"} if token else {})})
    try:
        with urllib.request.urlopen(req, timeout=10) as r:  # noqa: S310  地址写死
            raw = r.read()
    except urllib.error.HTTPError as e:
        raw = e.read() or b"{}"
        if e.code == 401:
            _tokens.clear()
    try:
        j = json.loads(raw)
    except ValueError as e:
        raise QQError("QQ 返回的内容看不懂") from e
    return j if isinstance(j, dict) else {}


def _why(j: dict) -> str:
    code = j.get("err_code") or j.get("code")
    return f"{HINTS.get(code) or j.get('message') or '没有说明原因'}（QQ 错误码 {code}）"


def _token(hook: dict) -> str:
    have = _tokens.get(hook["app_id"])
    if have and have[0] == hook["secret"] and have[2] > time.time():
        return have[1]
    j = _call("/app/getAppAccessToken", {"appId": hook["app_id"], "clientSecret": hook["secret"]})
    if not j.get("access_token"):
        raise QQError(_why(j))
    _tokens[hook["app_id"]] = (hook["secret"], j["access_token"], time.time() + int(j.get("expires_in") or 0) - 60)
    return j["access_token"]


def _send(hook: dict, text: str) -> str:
    where = "groups" if hook["target"] == "group" else "users"
    j = _call(f"/v2/{where}/{hook['openid']}/messages", {"msg_type": 0, "content": text}, _token(hook))
    return "" if j.get("id") else _why(j)


async def send(hook: dict, text: str) -> str:
    """空串 = 成功，否则原因。"""
    from .notify import net_error

    if not hook.get("openid"):
        return "还没选好发到哪个群或哪个人，请在机器人设置里点「获取会话」"
    try:
        return await asyncio.to_thread(_send, hook, text)
    except QQError as e:
        return str(e)
    except Exception as e:  # noqa: BLE001
        return net_error(e)


def pick_openid(ev: dict, target: str) -> str:
    """从事件里取会话 ID；不是要等的那种返回空串。"""
    d = ev.get("d") if isinstance(ev.get("d"), dict) else {}
    if target == "group" and ev.get("t") in ("GROUP_AT_MESSAGE_CREATE", "GROUP_MESSAGE_CREATE"):
        return d.get("group_openid") or ""
    if target == "user" and ev.get("t") == "C2C_MESSAGE_CREATE":
        return (d.get("author") or {}).get("user_openid") or ""
    return ""


async def wait_openid(hook: dict, wait: float = LISTEN_SEC) -> str:
    """连上 QQ 等一条消息，最多 wait 秒，拿到就断开。不读取、不保存消息内容。"""
    from .notify import net_error

    try:
        import websockets
    except ImportError as e:
        raise QQError("缺少 websockets 组件，收不到 QQ 的消息") from e
    try:
        token = await asyncio.to_thread(_token, hook)
        gate = await asyncio.to_thread(_call, "/gateway/bot", None, token)
        url = gate.get("url") or ""
        if urlparse(url).scheme != "wss" or not (urlparse(url).hostname or "").endswith(".qq.com"):
            raise QQError(_why(gate))
        async with asyncio.timeout(wait):
            async with websockets.connect(url, open_timeout=15, close_timeout=3) as ws:
                seq, beat = None, None
                try:
                    async for raw in ws:
                        ev = json.loads(raw)
                        seq = ev.get("s") or seq
                        if ev.get("op") == 10:
                            await ws.send(json.dumps({"op": 2, "d": {"token": f"QQBot {token}", "intents": INTENTS, "shard": [0, 1]}}))

                            async def _beat(every=ev["d"]["heartbeat_interval"] / 1000):
                                while True:
                                    await asyncio.sleep(every)
                                    await ws.send(json.dumps({"op": 1, "d": seq}))
                            beat = asyncio.create_task(_beat())
                        elif ev.get("op") == 9:
                            raise QQError("QQ 没有接受登录，请检查 AppID、AppSecret 和机器人状态")
                        elif got := pick_openid(ev, hook["target"]):
                            return got
                finally:
                    if beat:
                        beat.cancel()
        raise QQError("QQ 断开了连接，请再试一次")
    except TimeoutError:
        what = "在群里 @ 机器人发的消息" if hook["target"] == "group" else "私聊机器人的消息"
        raise QQError(f"等了 {wait:.0f} 秒，没有收到{what}") from None
    except QQError:
        raise
    except Exception as e:  # noqa: BLE001
        if code := getattr(getattr(e, "rcvd", None), "code", None):
            raise QQError(f"QQ 断开了连接（代码 {code}），请检查机器人状态和权限") from e
        raise QQError(net_error(e)) from e
