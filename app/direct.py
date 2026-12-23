"""平台页面走哪条网：直接走这台电脑的网线 / Wi-Fi，不经过代理软件的虚拟网卡。

为什么要有：开着 v2rayN 一类软件（TUN 模式）时，国内网址也要先过它一遍。它或路由器查网址卡住的时候，页面打不开、视频传到
一半就失败（2026-12-23 实测：同一分钟里走网线全部成功，经过代理软件的全部卡死）。国内平台本来就不需要代理，出口地址也一样。

做法：在本机开一个只给平台窗口用的转发口（只听 127.0.0.1，只转发、不解密内容），连接时指定用真实网卡，网址向国内公共 DNS 查。
走不通就退回原来的走法。不改代理软件和系统的任何设置；账号自己选了代理的，不经过这里。顺带数出真实上传了多少，用来显示速度。
"""
from __future__ import annotations

import asyncio
import logging
import os
import random
import socket
import struct
import subprocess
import time
import urllib.request
from collections import deque
from contextlib import asynccontextmanager
from urllib.parse import urlsplit

from . import db

log = logging.getLogger("sph.direct")
DNS = ("223.5.5.5", "119.29.29.29")   # 阿里、腾讯的公共 DNS
CONNECT_SEC = 5
NIC_KEEP_SEC = 60
IP_UNICAST_IF = 31
_nic: tuple[float, int] = (0.0, 0)     # (什么时候查的, 网卡编号；0 = 没找到，照系统的走)
_job: asyncio.Task | None = None
_names: dict[str, tuple[float, list[str]]] = {}
RELAYS: dict[int, "Relay"] = {}         # 账号 id → 正在用的转发口


class _Quiet(logging.Filter):
    """对方先断开时 Python 会打一段很长的报错，其实没事，别塞满日志。"""

    def filter(self, r: logging.LogRecord) -> bool:
        return not (r.exc_info and isinstance(r.exc_info[1], ConnectionError) and "_call_connection_lost" in r.getMessage())


logging.getLogger("asyncio").addFilter(_Quiet())


# ---------------- 真实网卡 ----------------
def _find_nic() -> int:
    """能上网的真实网卡（有默认网关的物理网卡，几个里挑优先级最高的）。虚拟网卡、代理软件的隧道不算。"""
    if os.name != "nt":
        return 0
    ps = ("$n=Get-NetAdapter -Physical|?{$_.Status -eq 'Up' -and -not $_.Virtual};"
          "Get-NetRoute -AddressFamily IPv4 -DestinationPrefix '0.0.0.0/0' -ErrorAction 0|?{$_.NextHop -ne '0.0.0.0' -and $n.ifIndex -contains $_.ifIndex}|"
          "sort {$_.RouteMetric+$_.InterfaceMetric}|select -First 1 -Expand ifIndex")
    try:
        r = subprocess.run(["powershell", "-NoProfile", "-NonInteractive", "-Command", ps], capture_output=True, text=True, timeout=20,
                           stdin=subprocess.DEVNULL, creationflags=getattr(subprocess, "CREATE_NO_WINDOW", 0))
        return int(r.stdout.strip() or 0)
    except (OSError, ValueError, subprocess.SubprocessError) as e:
        log.warning("没查到真实网卡，照系统的走：%s", type(e).__name__)
        return 0


async def _refresh() -> None:
    global _nic
    _nic = (time.monotonic(), await asyncio.to_thread(_find_nic))


async def nic() -> int:
    """查一次要三四秒：先用上次的，旧了就在后台重查（中途换了网，走不通的会自动退回原来的走法）。"""
    global _job
    if not _nic[0]:
        await _refresh()
    elif time.monotonic() - _nic[0] > NIC_KEEP_SEC and (_job is None or _job.done()):
        _job = asyncio.create_task(_refresh())
    return _nic[1]


def _bind(s: socket.socket, index: int) -> None:
    if index:
        s.setsockopt(socket.IPPROTO_IP, IP_UNICAST_IF, struct.pack("!I", index))


# ---------------- 查网址 ----------------
def _ask(host: str) -> bytes:
    name = b"".join(bytes([len(x)]) + x for x in (p.encode("idna") for p in host.split(".")))
    return struct.pack("!HHHHHH", random.randrange(65536), 0x0100, 1, 0, 0, 0) + name + b"\0" + struct.pack("!HH", 1, 1)


def _answer(q: bytes, r: bytes) -> tuple[list[str], int]:
    """只要 IPv4 地址。编号对不上、格式不对都当没有。"""
    if len(r) < 12 or r[:2] != q[:2] or r[3] & 15:
        return [], 0
    def skip(i: int) -> int:
        while r[i]:
            if r[i] & 0xC0:
                return i + 2
            i += r[i] + 1
        return i + 1
    i, ips, keep = skip(12) + 4, [], 600
    for _ in range(struct.unpack("!H", r[6:8])[0]):
        i = skip(i)
        kind, _cls, ttl, n = struct.unpack("!HHIH", r[i:i + 10])
        i += 10
        if kind == 1 and n == 4:
            ips.append(socket.inet_ntoa(r[i:i + 4]))
            keep = min(keep, ttl)
        i += n
    return ips, max(60, keep)


def _lookup(host: str, index: int) -> list[str]:
    q = _ask(host)
    for wait in (1, 2):     # 两家一起问，谁先答用谁的；没答再问一遍
        with socket.socket(socket.AF_INET, socket.SOCK_DGRAM) as s:
            _bind(s, index)
            end = time.monotonic() + wait
            for d in DNS:
                try:
                    s.sendto(q, (d, 53))
                except OSError:
                    pass
            while (left := end - time.monotonic()) > 0:
                s.settimeout(left)
                try:
                    r, who = s.recvfrom(4096)
                    ips, keep = _answer(q, r) if who[0] in DNS else ([], 0)
                except (OSError, IndexError, struct.error):
                    continue
                if ips:
                    _names[host] = (time.monotonic() + keep, ips)
                    return ips
    return []


async def resolve(host: str, index: int) -> list[str]:
    try:
        socket.inet_aton(host)
        return [host]
    except OSError:
        pass
    hit = _names.get(host)
    if hit and hit[0] > time.monotonic():
        return hit[1]
    return await asyncio.to_thread(_lookup, host, index) or (hit[1] if hit else [])


# ---------------- 连接 ----------------
async def _wire(host: str, port: int, index: int):
    err: Exception = OSError("查不到地址")
    for ip in (await resolve(host, index))[:3]:
        s = socket.socket(socket.AF_INET, socket.SOCK_STREAM)
        try:
            s.setblocking(False)
            s.setsockopt(socket.IPPROTO_TCP, socket.TCP_NODELAY, 1)
            _bind(s, index)
            await asyncio.wait_for(asyncio.get_running_loop().sock_connect(s, (ip, port)), CONNECT_SEC)
            return await asyncio.open_connection(sock=s)
        except (OSError, asyncio.TimeoutError) as e:
            s.close()
            err = e
    raise err


async def _usual(host: str, port: int):
    """退路：和没有这个功能时一样，走系统代理；没有系统代理就由系统决定。"""
    px = urlsplit(urllib.request.getproxies().get("https") or "")
    if not px.hostname:
        return await asyncio.wait_for(asyncio.open_connection(host, port), 20)
    r, w = await asyncio.wait_for(asyncio.open_connection(px.hostname, px.port or 80), 10)
    try:
        w.write(f"CONNECT {host}:{port} HTTP/1.1\r\nHost: {host}:{port}\r\n\r\n".encode())
        head = await asyncio.wait_for(r.readuntil(b"\r\n\r\n"), 30)
        if b" 200" not in head.split(b"\r\n")[0]:
            raise OSError("系统代理没有接通")
        return r, w
    except BaseException:
        w.close()
        raise


class Relay:
    """一个平台窗口一个。"""

    def __init__(self, index: int):
        self.index, self.sent, self.marks = index, 0, deque()
        self.wire_bad = 0.0     # 网线走不通时，一分钟内先不再试它
        self.fell_back = 0
        self.tasks: set[asyncio.Task] = set()

    def speed(self) -> float:
        """最近几秒的真实上传速度，字节每秒。"""
        now = time.monotonic()
        while self.marks and now - self.marks[0][0] > 6:
            self.marks.popleft()
        if not self.marks:
            return 0.0
        return sum(n for _, n in self.marks) / max(1.0, now - self.marks[0][0])

    async def connect(self, host: str, port: int):
        if time.monotonic() > self.wire_bad:
            try:
                return await _wire(host, port, self.index)
            except (OSError, asyncio.TimeoutError):
                pass
            pair = await _usual(host, port)
            self.fell_back += 1
            if self.fell_back >= 3:       # 连着几个网址都要靠退路，说明这台电脑就是不能直接上网
                self.wire_bad, self.fell_back = time.monotonic() + 60, 0
            return pair
        return await _usual(host, port)

    async def _pipe(self, r: asyncio.StreamReader, w: asyncio.StreamWriter, up: bool) -> None:
        while data := await r.read(65536):
            w.write(data)
            await w.drain()
            if up:
                self.sent += len(data)
                self.marks.append((time.monotonic(), len(data)))
        if w.can_write_eof():
            w.write_eof()

    async def serve(self, r: asyncio.StreamReader, w: asyncio.StreamWriter) -> None:
        me = asyncio.current_task()
        self.tasks.add(me)
        out = None
        try:
            head = await asyncio.wait_for(r.readuntil(b"\r\n\r\n"), 30)
            method, target, *_ = head.split(b"\r\n", 1)[0].decode("latin-1").split(" ")
            tunnel = method == "CONNECT"
            u = urlsplit("//" + target if tunnel else target)
            host, port = u.hostname, u.port or (443 if tunnel else 80)
            if not host or port not in (80, 443, 8080, 8443) or host in ("localhost", "127.0.0.1", "::1"):
                w.write(b"HTTP/1.1 403 Forbidden\r\nContent-Length: 0\r\n\r\n")
                return
            try:
                back, out = await self.connect(host, port)
            except (OSError, asyncio.TimeoutError, asyncio.IncompleteReadError):
                w.write(b"HTTP/1.1 502 Bad Gateway\r\nContent-Length: 0\r\n\r\n")
                return
            if tunnel:
                w.write(b"HTTP/1.1 200 Connection established\r\n\r\n")
            else:                          # 普通 http：改成直接访问的写法，一次一条
                lines = [x for x in head.split(b"\r\n")[1:-2] if not x.lower().startswith((b"proxy-", b"connection:"))]
                path = (u.path or "/") + ("?" + u.query if u.query else "")
                out.write("{} {} HTTP/1.1\r\n".format(method, path).encode("latin-1") + b"\r\n".join([*lines, b"Connection: close"]) + b"\r\n\r\n")
            a, b = asyncio.create_task(self._pipe(r, out, True)), asyncio.create_task(self._pipe(back, w, False))
            try:
                await asyncio.gather(a, b)
            finally:
                a.cancel()
                b.cancel()
                await asyncio.gather(a, b, return_exceptions=True)
        except (OSError, ValueError, asyncio.TimeoutError, asyncio.IncompleteReadError, asyncio.LimitOverrunError):
            pass
        finally:
            self.tasks.discard(me)
            for x in (out, w):
                if x:
                    x.close()


def enabled() -> bool:
    return db.get_settings().get("direct_net", True) is not False


@asynccontextmanager
async def relay(account: dict, wanted: bool = True):
    """给一个平台窗口开转发口，给出代理参数；不用时给出 None（照系统的走）。"""
    index = await nic() if wanted and enabled() else 0
    if not index:
        yield None
        return
    me = Relay(index)
    srv = await asyncio.start_server(me.serve, "127.0.0.1", 0)
    RELAYS[account["id"]] = me
    try:
        yield {"server": f"http://127.0.0.1:{srv.sockets[0].getsockname()[1]}"}
    finally:
        if RELAYS.get(account["id"]) is me:
            del RELAYS[account["id"]]
        srv.close()
        for t in list(me.tasks):
            t.cancel()
        await asyncio.gather(*me.tasks, return_exceptions=True)
