"""企业微信「智能机器人」（BotID + Secret，API 模式里选「使用长连接」）。
文档 https://developer.work.weixin.qq.com/document/path/101463 （2026-12-22 查，页面更新于 2026-10-10）。

  - 电脑主动连 wss://openws.work.weixin.qq.com，发 aibot_subscribe（bot_id + secret），之后每 30 秒 ping 一次。
  - 同一个机器人只能有一个长连接，后连的把先连的踢掉：收到 disconnected_event 就停下，不抢回来，等用户点「重新连接」。
  - 订阅有频率保护：密钥不对就停下，不反复试；断网重连的间隔逐渐拉长。
  - 要用户先给机器人发一句，机器人才能主动发到那个会话。收到后先给用户看是谁发的，用户点了确认才绑定。
  - 主动发只有 markdown，没有纯文本：标题、昵称里的特殊符号换成全角，免得变成 @、链接或排版。
只用来发提醒，不听命令，不保存收到的聊天内容。
"""
from __future__ import annotations

import asyncio
import json
import logging
import re
import time
import uuid

log = logging.getLogger("sph.wecombot")
URL = "wss://openws.work.weixin.qq.com"
PING_SEC = 30
REPLY_SEC = 10
LISTEN_SEC = 120
BACKOFF = (3, 10, 30, 60, 120, 300)
STEADY_SEC = 60            # 连上满这么久才算稳定，重连间隔从头算
CONTENT_MAX = 20480        # 字节
HINTS = {853000: "Bot ID 或 Secret 不对。请到企业微信后台点复制图标重新复制（大写 I 和小写 l 看起来一样，不要照着截图打）"}
STATES = {"connecting": "正在连接", "ok": "已连接", "retry": "连接断了，正在自动重连", "bad": "没连上", "kicked": "被别的程序顶掉了"}


class BotError(RuntimeError):
    """原因直接给用户看。"""


_FULL = str.maketrans({"<": "＜", ">": "＞", "[": "［", "]": "］", "*": "＊", "`": "｀", "|": "｜", "~": "～", "_": "＿", "\\": "＼"})


def plain(text: str) -> str:
    """让 markdown 原样显示文字：不变成 @、链接、标题。"""
    out = []
    for line in text.replace("\r", "").split("\n"):
        line = re.sub(r"(?i)(https?|ftp):/", r"\1：/", line.translate(_FULL)).strip()
        out.append(re.sub(r"^(#+|-{3,}|=+)", lambda m: m[0].replace("#", "＃").replace("-", "－").replace("=", "＝"), line))
    return "\n\n".join(x for x in out if x)


def why(j: dict) -> str:
    code = j.get("errcode")
    msg = re.split(r",\s*(hint|from ip|more info)", str(j.get("errmsg") or ""))[0][:80]
    return f"{HINTS.get(code) or msg or '没有说明原因'}（企业微信错误码 {code}）"


class Link:
    """一个机器人的长连接。run() 一直跑到被取消；密钥不对或被顶掉时停住，等 again()。"""

    def __init__(self, hook: dict):
        self.key = (hook["app_id"], hook["secret"])
        self.state, self.error = "connecting", ""
        self.candidate: dict | None = None          # 最近给机器人发话的会话，等用户确认
        self.heard = asyncio.Event()
        self._ws = None
        self._wait: dict[str, asyncio.Future] = {}
        self._changed = asyncio.Event()
        self._wake = asyncio.Event()
        self.task = asyncio.create_task(self.run())

    def _set(self, state: str, error: str = "") -> None:
        if (state, error) != (self.state, self.error):
            log.info("企业微信智能机器人：%s %s", STATES[state], error)
        self.state, self.error = state, error
        self._changed.set()

    def info(self) -> dict:
        return {"state": self.state, "text": STATES[self.state] + (f"：{self.error}" if self.error else "")}

    def again(self) -> None:
        """用户点「重新连接」。已连上的不动。"""
        if self.state != "ok":
            self._set("connecting")
            self._wake.set()

    async def _nap(self, sec: float | None) -> None:
        self._wake.clear()
        try:
            await asyncio.wait_for(self._wake.wait(), sec)
        except TimeoutError:
            pass

    async def run(self) -> None:
        tries = 0
        while True:
            began, stop = time.monotonic(), False
            try:
                stop = await self._once()
            except asyncio.CancelledError:
                raise
            except BotError as e:
                self._set("bad", str(e))
                stop = True
            except Exception as e:  # noqa: BLE001  断网、对方断开
                from .notify import net_error

                name = type(e).__name__
                self._set("retry", "" if name.startswith("ConnectionClosed") else net_error(e))
            finally:
                self._ws = None
                for f in self._wait.values():
                    if not f.done():
                        f.set_exception(ConnectionError("连接断了"))
                self._wait.clear()
            if stop:
                tries = 0
                await self._nap(None)
                continue
            tries = 0 if time.monotonic() - began > STEADY_SEC else tries
            await self._nap(BACKOFF[min(tries, len(BACKOFF) - 1)])
            tries += 1

    async def _once(self) -> bool:
        """连一次，直到断开。返回 True = 不要自动重连。"""
        import websockets

        async with websockets.connect(URL, open_timeout=15, close_timeout=3, ping_interval=None) as ws:
            self._ws = ws
            reader = asyncio.create_task(self._read(ws))
            beat = None
            try:
                sub = asyncio.create_task(self._ask("aibot_subscribe", {"bot_id": self.key[0], "secret": self.key[1]}))
                await asyncio.wait({sub, reader}, return_when=asyncio.FIRST_COMPLETED)
                if not sub.done():
                    sub.cancel()
                    return await reader
                j = sub.result()
                if j.get("errcode") != 0:
                    raise BotError(why(j))
                self._set("ok")
                beat = asyncio.create_task(self._beat())
                await asyncio.wait({beat, reader}, return_when=asyncio.FIRST_COMPLETED)
                return await (reader if reader.done() else beat)
            finally:
                for t in (reader, beat):
                    if t and not t.done():
                        t.cancel()

    async def _beat(self) -> bool:
        while True:
            await asyncio.sleep(PING_SEC)
            await self._ask("ping")            # 没回应会超时，外面当断线重连

    async def _read(self, ws) -> bool:
        async for raw in ws:
            try:
                j = json.loads(raw)
            except ValueError:
                continue
            if not isinstance(j, dict):
                continue
            rid = (j.get("headers") or {}).get("req_id")
            if f := self._wait.pop(rid, None):
                if not f.done():
                    f.set_result(j)
                continue
            b = j.get("body") or {}
            if j.get("cmd") == "aibot_msg_callback":
                self._hear(b)
            elif j.get("cmd") == "aibot_event_callback" and (b.get("event") or {}).get("eventtype") == "disconnected_event":
                self._set("kicked", "同一个机器人只能连一处。关掉另一个用它的程序，再点「重新连接」")
                return True
        raise ConnectionError("对方断开了连接")

    def _hear(self, b: dict) -> None:
        user = (b.get("from") or {}).get("userid") or ""
        group = b.get("chattype") == "group"
        chat = b.get("chatid") if group else user
        if not chat or b.get("compat_info"):   # 带 compat_info 的不是普通用户消息
            return
        said = str((b.get("text") or {}).get("content") or "")[:30]
        self.candidate = {"openid": chat, "target": "group" if group else "user", "who": user[:40], "said": said}
        self.heard.set()

    async def _ask(self, cmd: str, body: dict | None = None) -> dict:
        ws = self._ws
        if ws is None:
            raise ConnectionError("还没连上")
        rid = uuid.uuid4().hex
        f = self._wait[rid] = asyncio.get_running_loop().create_future()
        try:
            await ws.send(json.dumps({"cmd": cmd, "headers": {"req_id": rid}, **({"body": body} if body else {})}, ensure_ascii=False))
            return await asyncio.wait_for(f, REPLY_SEC)
        finally:
            self._wait.pop(rid, None)

    async def ready(self, sec: float = 20) -> None:
        """等到连上；连不上说明原因。"""
        end = time.monotonic() + sec
        while self.state != "ok":
            left = end - time.monotonic()
            if self.state in ("bad", "kicked") or left <= 0:
                raise BotError(self.info()["text"] + "，没有发出")
            self._changed.clear()
            try:
                await asyncio.wait_for(self._changed.wait(), left)
            except TimeoutError:
                pass

    async def close(self) -> None:
        self.task.cancel()
        try:
            await self.task
        except (asyncio.CancelledError, Exception):  # noqa: BLE001
            pass


_links: dict[str, Link] = {}


async def sync(bots: list[dict]) -> None:
    """让长连接和设置一致：新加的连上，删掉、关掉、换了密钥的断开。"""
    want = {b["id"]: b for b in bots if b["kind"] == "wecom_ai" and b.get("on", True) and not b.get("broken")}
    for bid, link in list(_links.items()):
        if bid not in want or link.key != (want[bid]["app_id"], want[bid]["secret"]):
            _links.pop(bid)
            await link.close()
    for bid, b in want.items():
        if bid not in _links:
            _links[bid] = Link(b)


def info(bid: str) -> dict | None:
    return _links[bid].info() if bid in _links else None


def _link(hook: dict) -> Link:
    if hook["id"] not in _links:
        raise BotError("这个机器人是关着的，先打开左边的开关")
    return _links[hook["id"]]


def again(hook: dict) -> None:
    _link(hook).again()


async def listen(hook: dict, wait: float = LISTEN_SEC) -> dict:
    """等用户给机器人发一句话，返回是谁、在哪发的，还没有绑定。"""
    link = _link(hook)
    await link.ready()
    link.candidate = None
    link.heard.clear()
    try:
        await asyncio.wait_for(link.heard.wait(), wait)
    except TimeoutError:
        raise BotError(f"等了 {wait:.0f} 秒，没有收到你发给机器人的话") from None
    return dict(link.candidate)


def candidate(hook: dict) -> dict:
    c = _link(hook).candidate
    if not c:
        raise BotError("没有等确认的会话，请重新点「获取会话」")
    return dict(c)


async def send(hook: dict, text: str) -> str:
    """空串 = 成功，否则原因。"""
    if not hook.get("openid"):
        return "还没选好发到哪，请在机器人设置里点「获取会话」"
    data = plain(text)
    if len(data.encode()) > CONTENT_MAX:
        data = data.encode()[:CONTENT_MAX - 10].decode("utf-8", "ignore") + "…"
    try:
        link = _link(hook)
        await link.ready()
        j = await link._ask("aibot_send_msg", {"chatid": hook["openid"], "chat_type": 2 if hook["target"] == "group" else 1,
                                               "msgtype": "markdown", "markdown": {"content": data}})
    except BotError as e:
        return str(e)
    except (TimeoutError, OSError) as e:
        return "没等到企业微信回应（可能已送到，没有自动补发）" if isinstance(e, TimeoutError) else "发送时连接断了，结果不确定，没有自动补发"
    except Exception as e:  # noqa: BLE001
        return f"发送时连接断了（{type(e).__name__}），结果不确定，没有自动补发"
    return "" if j.get("errcode") == 0 else why(j)
