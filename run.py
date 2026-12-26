"""大o狗分发版 桌面入口（T5）：后台线程起本地服务，pywebview 开窗口指向它；关窗口 = 退出。

开发态：python run.py；打包：见 build.ps1。
失败路径：
- 端口上已有一个大o狗分发版在跑 → 不再起第二个服务（防两个队列抢同一账号），只开窗口连过去。
- 端口被别的程序占用 → 弹框说明，退出。
- 服务 20 秒内没起来（多半是数据迁移失败或库损坏）→ 弹框给日志路径，退出。
- 本机没有 WebView2 / pywebview 起不来 → 退回系统默认浏览器打开，服务继续跑，关这个进程才退出。
"""
from __future__ import annotations

import html
import json
import logging
import logging.handlers
import os
import subprocess
import sys
import threading
import time
import urllib.request

from app import config, dock, relocate

NAME = config.APP_TITLE
TITLE = f"{NAME} v{config.VERSION}"
URL = f"http://{config.SERVER_HOST}:{config.SERVER_PORT}/"
ICON = str(config.WEB_DIR / "dog.ico")   # 狗头图标，由 tools/make_icon.py 画
UI_URL = f"{URL}?v={config.VERSION}"  # 缺陷 #17：带版本号，升级后 WebView 不会用旧缓存的页面
LOG_DIR = config.DATA / "logs"
LOG_FILE = LOG_DIR / "app.log"


_STDIO = None


def _setup_logging() -> None:
    global LOG_DIR, LOG_FILE, _STDIO
    LOG_DIR = config.DATA / "logs"
    LOG_FILE = LOG_DIR / "app.log"
    LOG_DIR.mkdir(parents=True, exist_ok=True)
    fh = logging.handlers.RotatingFileHandler(LOG_FILE, maxBytes=2_000_000, backupCount=3, encoding="utf-8")
    handlers: list[logging.Handler] = [fh]
    if sys.stderr is not None and sys.stderr is not _STDIO:  # --noconsole 打包后 stdout/stderr 是 None
        handlers.append(logging.StreamHandler())
    else:
        old, _STDIO = _STDIO, open(LOG_DIR / "stdio.log", "a", encoding="utf-8", buffering=1)  # noqa: SIM115
        sys.stdout = sys.stderr = _STDIO
        if old:
            old.close()   # 搬完数据后不再占着老文件夹
    logging.basicConfig(level=logging.INFO, handlers=handlers,
                        format="%(asctime)s %(levelname)s %(name)s: %(message)s", force=True)


def _alert(msg: str) -> None:
    logging.getLogger("sph.run").error(msg)
    _close_splash()  # 闪屏是置顶的，不关会挡住报错框
    try:
        import ctypes

        ctypes.windll.user32.MessageBoxW(None, msg, NAME, 0x10)
    except Exception:  # noqa: BLE001
        print(msg, file=sys.stderr)


def _probe() -> str:
    """端口上是什么：'ours' 已有大o狗分发版 / 'free' 空闲 / 'other' 别的程序。
    先试绑定端口（瞬时）：Windows 上连一个没人监听的端口要等约 2 秒才返回「拒绝」，直接连会白白拖慢每次启动。"""
    import socket

    with socket.socket() as s:
        try:
            s.bind((config.SERVER_HOST, config.SERVER_PORT))
            return "free"
        except OSError:
            pass
    try:
        with urllib.request.urlopen(URL + "api/env", timeout=3) as r:
            return "ours" if json.loads(r.read()).get("app") == config.APP_NAME else "other"
    except Exception:  # noqa: BLE001
        return "other"


def _find_port() -> str:
    """默认端口被别的程序占着就往后找，最多看 10 个。用户自己指定了 SPH_PORT 就不换。
    先看这几个端口上有没有已经开着的大o狗分发版，免得开出第二个，两个队列抢同一批账号。"""
    global URL, UI_URL
    first = config.SERVER_PORT
    seen = {}
    for port in [first] if os.environ.get("SPH_PORT") else range(first, first + 10):
        config.SERVER_PORT, URL = port, f"http://{config.SERVER_HOST}:{port}/"
        seen[port] = _probe()
        if seen[port] == "ours":
            break
    else:
        port = next((x for x, s in seen.items() if s == "free"), first)
    config.SERVER_PORT, URL = port, f"http://{config.SERVER_HOST}:{port}/"
    UI_URL = f"{URL}?v={config.VERSION}"
    return seen[port]


class _StartLock:
    """连点两次图标会同时起两个：都看到端口空着，后一个抢不到端口就弹「启动失败」。
    所以从看端口到服务起来这一段排队，后来的等前一个起好，再把它的窗口拿到前面。进程没了锁自己就松开。"""

    def __init__(self) -> None:
        import tempfile

        self.path = os.path.join(tempfile.gettempdir(), f"dagou_start_{config.SERVER_PORT}.lock")
        self.f = None

    def acquire(self, timeout: float = 40) -> None:
        import msvcrt

        try:
            self.f = open(self.path, "a+b")
            end = time.time() + timeout
            while time.time() < end:
                try:
                    self.f.seek(0)
                    msvcrt.locking(self.f.fileno(), msvcrt.LK_NBLCK, 1)
                    return
                except OSError:
                    time.sleep(0.2)
        except OSError:   # 临时文件夹写不了：不排队，照旧启动
            pass

    def release(self) -> None:
        if self.f:
            self.f.close()   # 关文件就松开锁，哪个线程关都行
            self.f = None


LOADING_HTML = """<!doctype html><meta charset="utf-8"><body style="margin:0;height:100vh;display:flex;
align-items:center;justify-content:center;font-family:'Microsoft YaHei',sans-serif;background:#fbf1de;color:#b84d07">
<div style="text-align:center"><div style="font-size:40px;font-weight:700">大o狗分发版</div>
<div style="margin-top:10px;color:#86643f">{msg}</div></div></body>"""


class _Backend:
    """后台线程里导入 app.server 并跑 uvicorn。导入要 ~3 秒，所以和开窗口并行，窗口先显示「正在启动」。"""

    def __init__(self) -> None:
        self.server = None
        self.error: str | None = None
        self.moving = ""   # 正在搬数据时 = 要搬去的文件夹
        self.thread = threading.Thread(target=self._run, name="uvicorn", daemon=True)

    def _run(self) -> None:
        try:
            if to := relocate.pending():
                self.moving = str(to)
                done = relocate.run()
                _setup_logging()   # 日志跟着换到新位置，老文件夹才能改名
                relocate.keep_old(done)
                self.moving = ""
            import uvicorn

            from app.server import app

            self.server = uvicorn.Server(uvicorn.Config(app, host=config.SERVER_HOST, port=config.SERVER_PORT,
                                                        log_config=None, log_level="info"))
            self.server.run()
        except BaseException as e:  # noqa: BLE001  导入失败 / 迁移失败 / 端口被抢
            logging.getLogger("sph.run").exception("本地服务异常退出")
            self.error = f"{type(e).__name__}: {e}"

    def wait_ready(self, timeout: float = 30) -> str | None:
        """就绪返回 None，否则返回失败原因。"""
        deadline = time.time() + timeout
        while (self.moving or time.time() < deadline) and self.thread.is_alive() and not (self.server and self.server.started):
            time.sleep(0.05)
            if self.moving:
                deadline = time.time() + timeout
        if self.server and self.server.started:
            return None
        if self.server:
            self.server.should_exit = True
        return self.error or f"本地服务 {timeout:.0f} 秒内没起来"

    def stop(self) -> None:
        if self.server:
            self.server.should_exit = True
        self.thread.join(timeout=15)


def _confirm_close() -> bool:
    """有任务正在上传/发表时关窗口要二次确认（重启也一样）：中途退出的任务下次启动会标失败（posting 标「结果未确认」）。"""
    try:
        from app import db

        busy = db.q("SELECT id FROM tasks WHERE state IN ('uploading','transcoding','ready','posting')")
    except Exception:  # noqa: BLE001
        return True
    if not busy:
        return True
    import ctypes

    msg = f"还有 {len(busy)} 个任务正在上传或发表，现在关闭会中断它们。\n确定退出吗？"
    return ctypes.windll.user32.MessageBoxW(None, msg, NAME, 0x34) == 6  # MB_YESNO|ICONWARNING → IDYES


def _close_splash() -> None:
    """打包版启动时 bootloader 先显示闪屏（解压 ~90MB 要几秒），主窗口出来就关掉；开发态没有 pyi_splash。"""
    try:
        import pyi_splash  # type: ignore

        pyi_splash.close()
    except Exception:  # noqa: BLE001
        pass


def _unblock_dotnet_dlls() -> None:
    """绿色版从网上下载、用资源管理器解压后，每个文件都带「来自网络」标记（Zone.Identifier）。
    .NET Framework 拒绝加载带这个标记的程序集 → pythonnet 报 Failed to resolve Python.Runtime.Loader.Initialize
    → 窗口起不来。这里只给本程序自带的 pythonnet / clr_loader / webview 目录里的 .dll 去掉标记（等同 Unblock-File），
    不碰别的文件。失败只记日志，最坏退回浏览器模式。"""
    if config.FROZEN:
        return
    import importlib.util
    from pathlib import Path

    log = logging.getLogger("sph.run")
    n = 0
    for mod in ("pythonnet", "clr_loader", "webview"):
        spec = importlib.util.find_spec(mod)
        if not spec or not spec.submodule_search_locations:
            continue
        for base in spec.submodule_search_locations:
            for dll in Path(base).rglob("*.dll"):
                try:
                    os.remove(f"{dll}:Zone.Identifier")
                    n += 1
                except FileNotFoundError:
                    pass
                except OSError as e:
                    log.warning("去掉下载标记失败 %s: %s", dll, e)
    if n:
        log.info("已为 %s 个自带 .NET 组件去掉「来自网络」标记", n)


def _fail_text(err: str) -> str:
    return f"{NAME}启动失败：{err}\n日志：{LOG_FILE}"


def _own_taskbar_icon() -> None:
    """不设的话，任务栏把窗口归到 pythonw 名下，显示 Python 的图标。要在开窗口之前调用。"""
    import ctypes

    try:
        ctypes.windll.shell32.SetCurrentProcessExplicitAppUserModelID("dagou.publisher")
    except (AttributeError, OSError):
        pass


RESTART = False


class _Api:
    """给页面用的：弹系统的选文件窗口（页面自己拿不到文件的真实路径）。"""

    def __init__(self) -> None:
        self._win = None

    def pick(self, kind: str = "video") -> list[str]:
        import webview

        if kind == "folder":
            return list(self._win.create_file_dialog(webview.FileDialog.FOLDER) or [])
        if kind == "move":
            return list(self._win.create_file_dialog(webview.FileDialog.OPEN, file_types=("大o狗搬家数据 (*.dagou)",)) or [])
        types = ("图片 (*.jpg;*.jpeg;*.png)",) if kind == "image" else ("视频 (*.mp4;*.mov;*.m4v;*.avi;*.mkv;*.flv)",)
        got = self._win.create_file_dialog(webview.FileDialog.OPEN, allow_multiple=kind != "image", file_types=types)
        return list(got or [])


    def place(self, aid: int | None, x: int = 0, y: int = 0, w: int = 0, h: int = 0) -> None:
        """账号后台显示在页面的哪个位置（像素）；aid 为空 = 都藏起来。"""
        dock.place(aid, int(x), int(y), int(w), int(h))

    def open_link(self, url: str) -> None:
        """用电脑的默认浏览器打开作品链接。只开这几个平台的网址。"""
        import webbrowser
        from urllib.parse import urlparse

        from app import platforms

        u = urlparse(str(url))
        if u.scheme == "https" and u.hostname in {urlparse(p.link).hostname for p in platforms.PLATFORMS.values() if p.link}:
            webbrowser.open(url)

    def restart(self) -> None:
        """关掉再自己打开（搬数据用）。有任务在传时会先问。"""
        global RESTART
        RESTART = True
        threading.Timer(0.2, self._win.destroy).start()


def _focus(win) -> None:
    win.restore()
    win.show()
    win.on_top = True
    win.on_top = False


def _wire_drop(win) -> None:
    """拖文件进窗口：只有 pywebview 这一侧拿得到完整路径，拿到后交给页面处理。页面每次加载完都要重新挂。"""
    from webview.dom import DOMEventHandler

    def dropped(ev: dict) -> None:
        files = (ev.get("dataTransfer") or {}).get("files") or []
        paths = [f["pywebviewFullPath"] for f in files if f.get("pywebviewFullPath")]
        win.evaluate_js(f"window.onFilesDropped && onFilesDropped({json.dumps(paths)}, {len(files)})")

    def loaded() -> None:
        try:
            if (win.get_current_url() or "").startswith(URL):
                win.dom.document.events.drop += DOMEventHandler(dropped, prevent_default=True, stop_propagation=False)
        except Exception:  # noqa: BLE001  拖不进来还能用「选择视频」
            logging.getLogger("sph.run").exception("拖文件功能没挂上")

    win.events.loaded += loaded


def _open_window(backend: _Backend | None) -> bool:
    """开窗口。backend 不为 None 时先显示「正在启动」，服务就绪后再切到主界面。返回 False 表示退回了浏览器模式。"""
    _unblock_dotnet_dlls()
    _own_taskbar_icon()
    try:
        import webview

        api = _Api()
        if backend is None:
            win = webview.create_window(TITLE, UI_URL, width=1320, height=860, min_size=(1000, 640), js_api=api)
        else:
            win = webview.create_window(TITLE, html=LOADING_HTML.format(msg="正在启动，请稍候…"),
                                        width=1320, height=860, min_size=(1000, 640), js_api=api)
        api._win = win
        _wire_drop(win)
        def closing() -> bool:
            global RESTART
            ok = _confirm_close()
            RESTART = RESTART and ok   # 选了不退出，就不重启
            if ok:
                dock.release_all()
            return ok

        win.events.closing += closing
        win.events.shown += _close_splash

        def _switch(w) -> None:  # pywebview 在 GUI 起来后于独立线程里调用
            time.sleep(0.3)
            if backend.moving:
                w.load_html(LOADING_HTML.format(msg=f"正在把数据搬到 {html.escape(backend.moving)}<br>可能要几分钟，请不要关闭"))
            err = backend.wait_ready()
            if err:
                w.load_html(LOADING_HTML.format(msg="启动失败，请查看日志后重开"))
                _alert(_fail_text(err))
            else:
                from app import server

                try:
                    dock.start(w.native.Handle.ToInt64())
                except Exception:  # noqa: BLE001  后台就用单独窗口
                    logging.getLogger("sph.run").exception("账号后台不能放进主窗口")
                w.events.loaded.clear()
                w.load_url(UI_URL)
                w.events.loaded.wait(20)
                time.sleep(1)
                server.on_focus = lambda: _focus(w)   # 页面还在加载时去动窗口会把界面卡死，所以加载完才给

        if backend is None:
            webview.start(icon=ICON)
        else:
            webview.start(func=_switch, args=(win,), icon=ICON)
        return True
    except Exception:  # noqa: BLE001
        logging.getLogger("sph.run").exception("pywebview 窗口起不来，改用系统浏览器")
        _close_splash()
        if backend is not None:
            err = backend.wait_ready()
            if err:
                _alert(_fail_text(err))
                return True
        import webbrowser

        webbrowser.open(UI_URL)
        return False


def _get(path: str, data: bytes | None = None) -> dict:
    with urllib.request.urlopen(urllib.request.Request(URL + path, data=data), timeout=5) as r:
        return json.loads(r.read())


def _others() -> list[int]:
    """除了自己，还开着的大o狗：占着端口的后台，和同一个 run.py 开的窗口。"""
    me = str(config.ROOT / "run.py").replace("'", "''")
    ps = (f"$o=(Get-NetTCPConnection -State Listen -LocalPort {config.SERVER_PORT} -ErrorAction SilentlyContinue).OwningProcess;"
          f"Get-CimInstance Win32_Process | Where-Object {{ $_.ProcessId -in $o -or ($_.Name -like '*.exe' -and $_.Name -notlike 'powershell*' "
          f"-and \"$($_.CommandLine)\".Contains('{me}')) }} | ForEach-Object {{ $_.ProcessId }}")
    r = subprocess.run(["powershell", "-NoProfile", "-Command", ps], capture_output=True, text=True, timeout=40,
                       creationflags=getattr(subprocess, "CREATE_NO_WINDOW", 0))
    return [int(x) for x in r.stdout.split() if x.isdigit() and int(x) not in (os.getpid(), os.getppid())]


def _replace_old() -> bool:
    """已经开着的是别的版本：问用户，同意就关掉它。返回 True = 可以接着开新版。"""
    import ctypes

    try:
        old = _get("api/env").get("version") or "旧版"
        busy = [t for t in _get("api/state").get("tasks", []) if t["state"] in ("uploading", "transcoding", "ready", "posting")]
    except Exception:  # noqa: BLE001
        old, busy = "旧版", []
    _close_splash()
    if busy:
        _alert(f"旧版本（v{old}）还开着，并且正在发布。\n等它做完、关掉它，再打开新版。")
        return False
    msg = f"旧版本（v{old}）还开着，要关掉它才能用新版（v{config.VERSION}）。\n\n点「是」关掉旧版并打开新版。账号和设置不会丢。"
    if ctypes.windll.user32.MessageBoxW(None, msg, NAME, 0x24 | 0x40000) != 6:   # 是 / 否，置顶
        return False
    pids = _others()
    for p in pids:
        subprocess.run(["taskkill", "/PID", str(p)], capture_output=True, creationflags=0x08000000)
    end = time.time() + 10
    while time.time() < end and _probe() == "ours":
        time.sleep(0.5)
    for p in _others():
        subprocess.run(["taskkill", "/F", "/PID", str(p)], capture_output=True, creationflags=0x08000000)
    time.sleep(1)
    return True


def main() -> None:
    if not config.DATA.exists() and config.read_location().get("data") and not os.environ.get("SPH_DATA_DIR"):
        _alert(f"找不到数据文件夹：{config.DATA}\n如果它在移动硬盘上，请先插上再打开。如果改过名字，请改回来。")   # 不建空的，免得像是账号都丢了
        return
    _setup_logging()
    log = logging.getLogger("sph.run")
    log.info("启动 %s，数据目录 %s，Chrome=%s", TITLE, config.DATA, config.find_chrome())
    if os.environ.pop("DAGOU_RESTART", ""):   # 自己重启的：等上一个完全退出
        for _ in range(60):
            if _find_port() != "ours":
                break
            time.sleep(0.5)
        config.SERVER_PORT = int(os.environ.get("SPH_PORT", "8770"))
    lock = _StartLock()
    lock.acquire()
    state = _find_port()
    if state == "other":
        _alert(f"端口 {config.SERVER_PORT} 被别的程序占用了。\n关掉它，或设置环境变量 SPH_PORT 换一个端口再打开{NAME}。")
        return
    if state == "ours":
        try:
            if _get("api/env").get("version") == config.VERSION:
                for i in range(80):   # 前一个可能刚起来，窗口还没好
                    try:
                        _get("api/focus", b"")
                        break
                    except Exception:  # noqa: BLE001
                        if i == 79:
                            raise
                        time.sleep(0.3)
                log.info("已经开着，把那个窗口拿到最前面")
                return
        except Exception:  # noqa: BLE001  窗口还没起来，或者是用浏览器打开的
            _open_window(None)
            return
        if not _replace_old():
            return
        state = _find_port()
        if state == "ours":
            _alert("旧版本没有关掉，请手动关掉它的窗口再打开新版。")
            return
    backend = _Backend()
    backend.thread.start()  # 和开窗口并行

    def ready() -> None:
        while backend.thread.is_alive() and not (backend.server and backend.server.started):
            time.sleep(0.05)
        lock.release()
    threading.Thread(target=ready, daemon=True).start()
    if not _open_window(backend):
        backend.thread.join()  # 浏览器模式：服务一直跑到进程被关
        return
    log.info("窗口已关闭，停止服务")
    backend.stop()
    if RESTART:
        subprocess.Popen([sys.executable] if config.FROZEN else [sys.executable, str(config.ROOT / "run.py")], cwd=str(config.EXE_DIR),
                         env={**os.environ, "DAGOU_RESTART": "1"})


if __name__ == "__main__":
    main()
