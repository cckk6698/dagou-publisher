"""全局配置：路径、常量、可调参数。"""
from __future__ import annotations

import json
import os
import sys
from pathlib import Path

VERSION = "0.21.2"
APP_NAME = "sph-publisher"   # 数据目录名，也用来认「已经开着的那个」，改名不动它
APP_TITLE = "大o狗分发版"    # 界面上显示的名字

# T5：打包后（PyInstaller）只读资源在 sys._MEIPASS；selectors.json 优先用 exe 同级的外部文件，页面改版只改它不重打包
FROZEN = getattr(sys, "frozen", False)
ROOT = Path(__file__).resolve().parent.parent          # 开发态：工程根目录
BUNDLE = Path(getattr(sys, "_MEIPASS", ROOT))            # 只读资源（web / db / 内置 selectors.json）
EXE_DIR = Path(sys.executable).resolve().parent if FROZEN else ROOT

# 数据跟着软件走：默认放软件文件夹里的「大o狗数据」，用户可以在设置里换（relocate.py）；SPH_DATA_DIR 可覆盖（测试用）
DATA_NAME = "大o狗数据"
DEFAULT_DATA = EXE_DIR / DATA_NAME
OLD_DATA = Path(os.environ.get("APPDATA", Path.home())) / APP_NAME   # 0.18.0 以前放这里
LOCATION = EXE_DIR / "数据位置.json"


def read_location() -> dict:
    try:
        d = json.loads(LOCATION.read_text(encoding="utf-8"))
        return d if isinstance(d, dict) else {}
    except (OSError, ValueError):
        return {}


def write_location(d: dict) -> None:
    tmp = LOCATION.with_suffix(".tmp")
    tmp.write_text(json.dumps(d, ensure_ascii=False, indent=1), encoding="utf-8")
    tmp.replace(LOCATION)


def _where() -> Path:
    if env := os.environ.get("SPH_DATA_DIR"):
        return Path(env)
    if d := read_location().get("data"):
        return Path(d)
    if (OLD_DATA / "sph.db").exists() or (not DEFAULT_DATA.exists() and not os.access(EXE_DIR, os.W_OK)):
        return OLD_DATA
    return DEFAULT_DATA


LEGACY_DATA = ROOT / "data"                              # T1~T4 用的工程内目录，首启时迁移
DATA = _where()
PROFILES = DATA / "profiles"
ASSETS_DIR = DATA / "assets"
DEBUG_DIR = DATA / "debug"          # 任务失败/发表后的截图与页面文本，排查用
DB_PATH = DATA / "sph.db"


def use_data(folder: Path) -> None:
    """启动时搬完数据后改用新位置。只能在后台服务导入之前调用。"""
    global DATA, PROFILES, ASSETS_DIR, DEBUG_DIR, DB_PATH
    DATA = folder
    PROFILES, ASSETS_DIR, DEBUG_DIR, DB_PATH = folder / "profiles", folder / "assets", folder / "debug", folder / "sph.db"


SCHEMA_PATH = BUNDLE / "db" / "schema.sql"
SELECTORS_PATH = EXE_DIR / "selectors.json"
if not SELECTORS_PATH.exists():
    SELECTORS_PATH = BUNDLE / "selectors.json"
WEB_DIR = BUNDLE / "web"


# --- 视频号助手 ---
SPH_HOME = "https://channels.weixin.qq.com/"
SPH_PLATFORM = "https://channels.weixin.qq.com/platform"
SPH_POST = "https://channels.weixin.qq.com/platform/post/create"  # 2026-11-25 T1 实测：首页点「发表视频」即到此 URL

# --- 浏览器 ---
CHROME_CHANNEL = os.environ.get("SPH_CHROME_CHANNEL", "chrome")
HEADLESS = os.environ.get("SPH_HEADLESS", "0") == "1"
SLOW_MO = int(os.environ.get("SPH_SLOW_MO", "0"))

# 只放普通启动参数，不隐藏「由程序控制」
CHROME_ARGS = [
    "--no-default-browser-check",
    "--no-first-run",
    "--start-maximized",
]

# --- 节奏控制（单号串行，别并发） ---
MIN_GAP_SEC = int(os.environ.get("SPH_MIN_GAP", "30"))
MAX_GAP_SEC = int(os.environ.get("SPH_MAX_GAP", "120"))
UPLOAD_TIMEOUT_SEC = int(os.environ.get("SPH_UPLOAD_TIMEOUT", "900"))
TRANSCODE_TIMEOUT_SEC = int(os.environ.get("SPH_TRANSCODE_TIMEOUT", "1200"))
LOGIN_WAIT_SEC = int(os.environ.get("SPH_LOGIN_WAIT", "240"))
# 登录态保鲜：距上次检查超过 N 小时的已登录账号，开一个最小化短会话检查；0 = 关闭
KEEPALIVE_HOURS = float(os.environ.get("SPH_KEEPALIVE_HOURS", "6"))
# T11：界面提示「登录多久后可能要重扫」用（只提醒，不据此改登录态；视频号助手官方时效未实测）
LOGIN_TTL_HOURS = float(os.environ.get("SPH_LOGIN_TTL_HOURS", "24"))

# 抖音 / 快手 / 小红书：填好后停下等用户看、点发布；出现安全验证时等用户处理
WAIT_USER_SEC = int(os.environ.get("SPH_WAIT_USER", "3600"))
WAIT_VERIFY_SEC = int(os.environ.get("SPH_WAIT_VERIFY", "1800"))

SERVER_HOST = os.environ.get("SPH_HOST", "127.0.0.1")
SERVER_PORT = int(os.environ.get("SPH_PORT", "8770"))


def find_chrome() -> str | None:
    """T5 首启检测：本机 Chrome 装在哪；找不到返回 None（UI 给安装指引，不下载 chromium）。"""
    cands = []
    try:
        import winreg

        for hive in (winreg.HKEY_LOCAL_MACHINE, winreg.HKEY_CURRENT_USER):
            try:
                with winreg.OpenKey(hive, r"SOFTWARE\Microsoft\Windows\CurrentVersion\App Paths\chrome.exe") as k:
                    cands.append(winreg.QueryValue(k, None))
            except OSError:
                pass
    except ImportError:  # 非 Windows
        pass
    for env in ("PROGRAMFILES", "PROGRAMFILES(X86)", "LOCALAPPDATA"):
        base = os.environ.get(env)
        if base:
            cands.append(os.path.join(base, "Google", "Chrome", "Application", "chrome.exe"))
    return next((c for c in cands if c and os.path.isfile(c)), None)
