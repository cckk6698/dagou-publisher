"""内置窗口：抖音用软件自带的窗口（Electron，shell/main.js），不用本机 Chrome。

抖音服务器会在扫码后拒绝程序打开的 Chrome（错误码 2156）；同一个号在这种内置窗口里能登录（2026-12-22 实测）。
窗口如实表明自己是软件内置浏览器，不隐藏自动化特征；平台不接受就如实报错。
对外只有 open_window()，给出的 context 和 Playwright 开 Chrome 得到的一样用。
"""
from __future__ import annotations

import asyncio
import ctypes
import filecmp
import json
import logging
import os
import shutil
import subprocess
import time
from contextlib import asynccontextmanager
from pathlib import Path

from playwright.async_api import Error, async_playwright

from . import config

log = logging.getLogger("sph.window")
RUNTIME = Path(os.environ.get("SPH_SHELL_DIR") or config.EXE_DIR / "runtime" / "shell")
SOURCE = config.WEB_DIR.parent / "shell"
EXE = "大o狗抖音窗口.exe"
OPEN_SEC = 40
SAVE_SEC = 10
COOKIES = "会话.dat"


class WindowError(RuntimeError):
    """原因直接给用户看。"""


def _protect(data: bytes, undo: bool = False) -> bytes:
    """用 Windows 当前用户的密钥加密，拷到别的电脑或换个用户都打不开。"""
    if os.name != "nt":
        return data

    class Blob(ctypes.Structure):
        _fields_ = [("size", ctypes.c_ulong), ("data", ctypes.POINTER(ctypes.c_char))]

    crypt, kernel = ctypes.WinDLL("crypt32", use_last_error=True), ctypes.WinDLL("kernel32", use_last_error=True)
    kernel.LocalFree.argtypes = [ctypes.c_void_p]
    source, result = Blob(len(data), ctypes.create_string_buffer(data, len(data))), Blob()
    call = crypt.CryptUnprotectData if undo else crypt.CryptProtectData
    if not call(ctypes.byref(source), None, None, None, None, 1, ctypes.byref(result)):
        raise OSError(ctypes.get_last_error(), "登录状态加密失败")
    try:
        return ctypes.string_at(result.data, result.size)
    finally:
        kernel.LocalFree(result.data)


# 大部分登录由窗口自己保存；有的用「关窗口就失效」的会话 Cookie，这里补存一份
async def _load_cookies(ctx, profile: Path) -> None:
    try:
        await ctx.add_cookies(json.loads(_protect((profile / COOKIES).read_bytes(), undo=True)))
    except FileNotFoundError:
        pass
    except (OSError, ValueError, Error) as e:
        log.warning("会话登录状态没有读出来，可能要重新扫码：%s", type(e).__name__)


async def _save_cookies(ctx, profile: Path) -> None:
    try:
        keep = [c for c in await ctx.cookies() if c["expires"] == -1]
        tmp = profile / (COOKIES + ".tmp")
        tmp.write_bytes(_protect(json.dumps(keep).encode()))
        tmp.replace(profile / COOKIES)
    except (OSError, Error) as e:
        log.warning("会话登录状态没有存上：%s", type(e).__name__)


def _prepare() -> Path:
    """把窗口程序的脚本放到位（升级后内容变了就更新）。"""
    exe = RUNTIME / EXE
    if not exe.is_file():
        raise WindowError(f"缺少抖音窗口的程序文件（{exe}），抖音暂时不能用，其他平台不受影响")
    dest = RUNTIME / "resources" / "app"
    dest.mkdir(parents=True, exist_ok=True)
    for n in ("main.js", "package.json"):
        if not (dest / n).is_file() or not filecmp.cmp(SOURCE / n, dest / n, shallow=False):
            shutil.copyfile(SOURCE / n, dest / n)
    return exe


async def _endpoint(proc: subprocess.Popen, port_file: Path) -> str:
    end = time.monotonic() + OPEN_SEC
    while time.monotonic() < end:
        if (code := proc.poll()) is not None:
            raise WindowError("这个账号的窗口已经开着，请先关掉它再试" if code == 3 else f"抖音窗口打不开（代码 {code}）")
        try:
            port, path = port_file.read_text(encoding="utf-8").split("\n")[:2]
            return f"ws://127.0.0.1:{port.strip()}{path.strip()}"
        except (OSError, ValueError):
            await asyncio.sleep(0.2)
    raise WindowError(f"等了 {OPEN_SEC} 秒，抖音窗口还没打开，请再试一次")


@asynccontextmanager
async def open_window(profile_dir: str, title: str = "", proxy: dict | None = None, mode: str = ""):
    profile = Path(profile_dir)
    profile.mkdir(parents=True, exist_ok=True)
    exe = await asyncio.to_thread(_prepare)
    port_file = profile / "DevToolsActivePort"
    port_file.unlink(missing_ok=True)
    ask = profile / "关闭"
    ask.unlink(missing_ok=True)
    env = {k: v for k, v in os.environ.items() if not k.startswith(("ELECTRON_", "NODE_", "PYTHON"))}
    env.update(DAGOU_PROFILE=str(profile), DAGOU_PARENT=str(os.getpid()), DAGOU_TITLE=title, DAGOU_MODE=mode, DAGOU_PROXY=json.dumps(proxy), DAGOU_ICON=str(config.WEB_DIR / "dog.ico"))
    proc = subprocess.Popen([str(exe)], env=env, stdin=subprocess.DEVNULL, stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL,
                            creationflags=getattr(subprocess, "CREATE_NO_WINDOW", 0))
    saver = None
    try:
        url = await _endpoint(proc, port_file)
        async with async_playwright() as p:
            browser = await p.chromium.connect_over_cdp(url)
            ctx = browser.contexts[0]
            ctx.dagou_pid = proc.pid
            end = time.monotonic() + OPEN_SEC
            while not ctx.pages:
                if time.monotonic() > end:
                    raise WindowError("抖音窗口没有准备好，请再试一次")
                await asyncio.sleep(0.2)
            await _load_cookies(ctx, profile)

            async def keep() -> None:
                while True:
                    await asyncio.sleep(SAVE_SEC)
                    await _save_cookies(ctx, profile)
            saver = asyncio.create_task(keep())
            try:
                yield ctx
            finally:
                saver.cancel()
                if browser.is_connected() and ctx.pages:
                    try:   # 窗口正弹着确认框时不会回话，别一直等；平时每 10 秒已存过一次
                        await asyncio.wait_for(_save_cookies(ctx, profile), 5)
                    except asyncio.TimeoutError:
                        log.warning("抖音窗口没有回应，用上一次存的登录状态")
    finally:
        await asyncio.shield(asyncio.to_thread(_close, proc, ask))


def _close(proc: subprocess.Popen, ask: Path) -> None:
    """先请它自己关（好把登录写到磁盘），关不掉才结束它。只结束自己打开的这一个。"""
    try:
        ask.touch()
    except OSError:
        pass
    try:
        proc.wait(10)
    except subprocess.TimeoutExpired:
        log.warning("抖音窗口 10 秒没关掉，强制结束")
        proc.kill()
    ask.unlink(missing_ok=True)
