"""Playwright 会话管理：每个账号一个持久化 user-data 目录。

为什么不用 storage_state：
  persistent context 会保留 localStorage / IndexedDB / ServiceWorker / 指纹缓存，
  登录态更稳，也更不容易被判定为自动化环境。

T2（2026-11-25）：
  - 登录判定细分为 ok / need_scan / unknown，URL 在 /platform 但出现二维码或「重新登录」也算未登录
  - 同一个 profile 同一时间只允许一个浏览器（进程内加锁），避免登录/保鲜/发布互相抢 profile
  - Cookie 文件缺失快速判定、登录态保鲜任务
"""
from __future__ import annotations

import asyncio
import json
import logging
import random
from contextlib import asynccontextmanager
from pathlib import Path
from typing import AsyncIterator, Callable
from urllib.parse import urlparse

from playwright.async_api import BrowserContext, Page, async_playwright

from . import config, creator, db, direct, dock, platforms, secretbox, shellwin
from .textutil import has_any_css, has_any_text

log =logging.getLogger("sph.session")


def load_selectors() -> dict:
    return json.loads(config.SELECTORS_PATH.read_text(encoding="utf-8"))


SEL = load_selectors()

# 登录判定结果
OK, NEED_SCAN, UNKNOWN = "ok", "need_scan", "unknown"


class ProfileBusyError(RuntimeError):
    """profile 已被另一个 Chrome 占用（别的进程开着，或上次没关干净）。"""


class LoginAborted(RuntimeError):
    """扫码过程中浏览器被关掉或页面打不开。"""


# ---------------- profile 锁 ----------------
_profile_locks: dict[str, asyncio.Lock] = {}


def _lock_for(profile_dir: str) -> asyncio.Lock:
    key = str(Path(profile_dir).resolve()).lower()
    if key not in _profile_locks:
        _profile_locks[key] = asyncio.Lock()
    return _profile_locks[key]


def profile_in_use(account: dict) -> bool:
    """本进程里是否有浏览器正占用该账号的 profile。"""
    return _lock_for(account["profile_dir"]).locked()


def _proxy_args(account: dict) -> dict | None:
    pid = account.get("proxy_id")
    if not pid:
        return None
    row = db.q1("SELECT * FROM proxies WHERE id=? AND enabled=1", (pid,))
    if not row:
        return None
    p = {"server": row["server"]}
    if row.get("username"):
        p["username"] = row["username"]
        pw = secretbox.unseal(row.get("password") or "")
        if pw is None:
            raise ProfileBusyError("代理的密码是在另一台电脑上存的，这里解不开。请到「设置 → 代理」删掉重新添加，再给账号选上")
        p["password"] = pw
    return p


@asynccontextmanager
async def account_context(
    account: dict, headless: bool | None = None, minimized: bool = False, docked: bool = False
) -> AsyncIterator[BrowserContext]:
    """启动该账号的浏览器上下文，退出时自动落盘 profile。

    同一 profile 在本进程内串行：后来者会等前一个浏览器关掉再启动。
    profile 被外部进程占用时抛 ProfileBusyError（而不是 Playwright 的原始报错）。
    docked=True：窗口先开在屏幕外，由 open_backend 放进主窗口（dock.py）。
    """
    plat, own = platforms.of(account), _proxy_args(account)
    async with _lock_for(account["profile_dir"]), direct.relay(account, own is None) as wire:
        if plat.shell:  # 抖音：软件自带的窗口
            hide = config.HEADLESS if headless is None else headless
            try:
                async with shellwin.open_window(account["profile_dir"], f"{plat.name} · {account['nickname']} · {config.APP_TITLE}",
                                                own or wire, "hidden" if hide else "dock" if docked else "min" if minimized else "") as ctx:
                    ctx.set_default_timeout(20_000)
                    ctx.set_default_navigation_timeout(60_000)
                    yield ctx
            except shellwin.WindowError as e:
                raise ProfileBusyError(str(e)) from e
            return
        async with async_playwright() as p:
            # 不加任何隐藏自动化的参数，浏览器如实表明是程序打开的
            args = list(config.CHROME_ARGS) if platforms.of(account).code == platforms.SPH else ["--start-maximized"]
            if minimized:
                args = [a for a in args if a != "--start-maximized"] + ["--start-minimized"]
            if docked:  # 没有标签栏和地址栏的窗口，标题里带记号好认出它
                args = [a for a in args if a != "--start-maximized"] + [
                    f"--app=data:text/html,<title>{_mark(account)}</title>", "--window-position=-32000,-32000", "--window-size=1200,800"]
            kwargs = dict(
                user_data_dir=account["profile_dir"],
                channel=config.CHROME_CHANNEL,
                headless=config.HEADLESS if headless is None else headless,
                args=args,
                no_viewport=True,
                slow_mo=config.SLOW_MO,
                locale="zh-CN",
                timezone_id="Asia/Shanghai",
            )
            if own or wire:
                kwargs["proxy"] = own or {**wire, "bypass": "localhost,127.0.0.1,[::1]"}
            try:
                ctx = await p.chromium.launch_persistent_context(**kwargs)
            except Exception as e:  # noqa: BLE001
                msg = str(e)
                if "ProcessSingleton" in msg or "already in use" in msg or "user data directory" in msg.lower():
                    raise ProfileBusyError("该账号的浏览器已在别处打开，请先关掉那个 Chrome 窗口再试") from e
                raise
            try:
                ctx.set_default_timeout(20_000)
                ctx.set_default_navigation_timeout(60_000)
                yield ctx
            finally:
                try:
                    await ctx.close()
                except Exception:
                    pass


def _mark(account: dict) -> str:
    return f"dagou-account-{account['id']}"


# ---------------- Cookie 文件快速判定 ----------------
def cookie_file(profile_dir: str) -> Path | None:
    """Chrome 新版放在 Default/Network/Cookies，旧版在 Default/Cookies；软件自带的窗口没有 Default 这一层。"""
    base = Path(profile_dir) / "Default"
    for c in (base / "Network" / "Cookies", base / "Cookies", Path(profile_dir) / "Network" / "Cookies"):
        if c.exists():
            return c
    return None


def reconcile_cookie_state(skip: Callable[[int], bool] | None = None) -> list[int]:
    """把「标着已登录、但 Cookie 文件已经没了」的账号改成 expired。

    只看文件是否存在，不开浏览器，可放在 /api/state 里每次轮询调用。
    正在用浏览器的账号跳过（浏览器运行中 Cookie 文件可能正被重建）。
    返回被改成 expired 的账号 id。
    """
    changed = []
    for a in db.q("SELECT id, profile_dir, status FROM accounts WHERE login_state='ok'"):
        if a["status"] == "busy" or profile_in_use(a) or (skip and skip(a["id"])):
            continue
        if cookie_file(a["profile_dir"]) is None:
            db.set_account_state(a["id"], login_state="expired")
            log.warning("账号 %s 的 Cookie 文件不存在，标记为需重扫", a["id"])
            changed.append(a["id"])
    return changed


# ---------------- 页面判定 ----------------
async def login_status(page: Page, platform: str = platforms.SPH) -> str:
    """判断当前页面的登录状态：OK / NEED_SCAN / UNKNOWN。下面说的是视频号，其余平台见 creator.login_status。

    实测（2026-11）：未登录访问 /platform 会被重定向到 login.html，二维码是 qrconnect iframe；
    登录成功后停在 /platform，页内有「发表视频 / 内容管理」等入口。
    顺序：URL → 二维码 / 重新登录提示 → 已登录文案 → 登录提示文案。都读不到返回 UNKNOWN。
    """
    if platform != platforms.SPH:
        return await creator.login_status(page, platforms.get(platform))
    lc = SEL["login_check"]
    if "channels.weixin.qq.com" not in page.url:
        await page.goto(config.SPH_PLATFORM, wait_until="domcontentloaded")
        await page.wait_for_timeout(1500)

    url = page.url
    if "login.html" in url or "/login" in url:
        return NEED_SCAN
    if await has_any_css(page, lc.get("qr_css", []), 500):
        return NEED_SCAN
    if await has_any_text(page, lc.get("relogin_text", []), 500):
        return NEED_SCAN
    if await has_any_text(page, lc["logged_in_text"], 1500):
        return OK
    if await has_any_text(page, lc["login_hint"], 500):
        return NEED_SCAN
    return UNKNOWN


async def check_login(page: Page) -> bool:
    """兼容旧接口：True=已登录。

    UNKNOWN 时多等 2 秒再判一次；仍读不到文案但 URL 在 /platform 内，按已登录处理（避免误杀）。
    页面异常（断网等）返回 False。
    """
    try:
        st = await login_status(page)
        if st == UNKNOWN:
            await page.wait_for_timeout(2000)
            st = await login_status(page)
        if st == UNKNOWN:
            return "/platform" in page.url
        return st == OK
    except Exception as e:  # noqa: BLE001
        log.warning("check_login 异常：%s: %s", type(e).__name__, e)
        return False


# ---------------- T11：账号资料 ----------------
def parse_count(text: str, units: dict[str, int]) -> int | None:
    """「1,234」「1.2万」「3w」→ 整数；读不懂返回 None。单位表来自 selectors.json（代码里不写页面文案）。"""
    s = (text or "").strip().replace(",", "").replace(" ", "").rstrip("+")
    if not s:
        return None
    mult = 1
    for u, m in units.items():
        if s.lower().endswith(u.lower()):
            s, mult = s[: -len(u)], m
            break
    try:
        return int(round(float(s) * mult))
    except ValueError:
        return None


async def _first_text(page: Page, css: list[str], attr: str | None = None) -> str:
    for c in css:
        try:
            loc = page.locator(c).first
            if await loc.count() == 0:
                continue
            v = await (loc.get_attribute(attr, timeout=1500) if attr else loc.inner_text(timeout=1500))
            if v and v.strip():
                return v.strip()
        except Exception:
            continue
    return ""


def _on_home(url: str) -> bool:
    return urlparse(url).path.rstrip("/") == urlparse(config.SPH_PLATFORM).path


async def read_profile(page: Page, navigate: bool = True) -> dict:
    """从已打开的视频号助手首页读资料（同一个页面内，不另开窗口）。读不到的字段为 None，不抛异常。

    不在首页时：navigate=True 先回首页；False（人正在用的窗口）直接放弃，不抢页面。
    页面改版时只会读不到（界面显示「未识别」），不影响登录判定和发布。
    """
    pf = SEL.get("profile") or {}
    out: dict = {k: None for k in db.PROFILE_FIELDS}
    if not pf:
        return out
    try:
        if not _on_home(page.url):
            if not navigate:
                return out
            await page.goto(config.SPH_PLATFORM, wait_until="domcontentloaded")
        await has_any_css(page, pf.get("ready", []), 8000)
        name = await _first_text(page, pf.get("name", []))
        sid = await _first_text(page, pf.get("id", []))
        for pre in pf.get("id_strip", []):
            sid = sid.replace(pre, "")
        avatar = await _first_text(page, pf.get("avatar", []), attr="src")
        units = pf.get("count_units", {})
        out.update(
            sph_name=name or None,
            sph_id=sid.strip() or None,
            avatar_url=avatar if avatar.startswith("http") else None,
            fans=parse_count(await _first_text(page, pf.get("fans", [])), units),
            works=parse_count(await _first_text(page, pf.get("works", [])), units),
        )
    except Exception as e:  # noqa: BLE001
        log.warning("读取账号资料失败：%s: %s", type(e).__name__, e)
    return out


async def refresh_profile(account: dict, page: Page, navigate: bool = True) -> dict:
    """读资料并写库；返回读到的 dict（含 None）。失败只记日志。"""
    prof = await read_profile(page, navigate)
    got = db.set_account_profile(account["id"], prof)
    miss = [k for k in db.PROFILE_FIELDS if k not in got]
    if miss:
        log.info("账号 %s 资料未读到的字段：%s", account["id"], miss)
    return prof


def _pick_page(ctx: BrowserContext, platform: str = platforms.SPH) -> Page | None:
    """扫码后微信可能在新标签打开平台页：优先取已在 /platform 的那页。"""
    pages = [pg for pg in ctx.pages if not pg.is_closed()]
    if not pages:
        return None
    if platform != platforms.SPH:
        host = platforms.get(platform).host
        return next((pg for pg in reversed(pages) if urlparse(pg.url).hostname == host), pages[-1])
    for pg in reversed(pages):
        if "/platform" in pg.url and "login" not in pg.url:
            return pg
    return pages[-1]


# ---------------- 扫码登录 ----------------
async def ensure_login(
    account: dict,
    wait_sec: int | None = None,
    on_state: Callable[[str], None] | None = None,
) -> bool:
    """打开账号窗口，未登录则等用户扫码（有界面可见）。返回最终登录状态。

    on_state 回调依次收到：opening → waiting_scan → ok / expired。
    失败路径：
      - profile 被占用 → ProfileBusyError（登录态不改）
      - 页面打不开 / 浏览器被用户关掉 → LoginAborted（登录态不改）
      - 等待超时 → 返回 False，login_state=expired
    """
    report = on_state or (lambda _s: None)
    wait_sec = config.LOGIN_WAIT_SEC if wait_sec is None else wait_sec
    plat = platforms.of(account)
    sph = plat.code == platforms.SPH
    report("opening")
    async with account_context(account, headless=False) as ctx:
        page = ctx.pages[0] if ctx.pages else await ctx.new_page()
        try:
            await page.goto(plat.login_url if plat.login_url and account["login_state"] != "ok" else plat.home_url, wait_until="domcontentloaded")
        except Exception as e:  # noqa: BLE001
            raise LoginAborted(f"打不开{'视频号助手' if sph else plat.name}（网络或页面错误）：{type(e).__name__}") from e
        await page.wait_for_timeout(2000)

        loop = asyncio.get_running_loop()
        deadline = loop.time() + wait_sec
        waiting_reported = seen_scan = False
        qr_tries = 0
        lost, landed = 0, page.url  # 非视频号：登录后跳到了别的页面、看不到上传入口的次数
        while True:
            page = _pick_page(ctx, plat.code)
            if page is None:
                raise LoginAborted("扫码窗口被关闭")
            try:
                st = await login_status(page, plat.code)
            except Exception as e:  # noqa: BLE001
                if not ctx.pages or all(pg.is_closed() for pg in ctx.pages):
                    raise LoginAborted("扫码窗口被关闭") from e
                log.warning("登录检测异常（继续等待）：%s: %s", type(e).__name__, e)
                st = UNKNOWN

            if not sph:
                if st == OK:
                    await page.wait_for_timeout(1500)
                    if await login_status(page, plat.code) == OK:  # 二次确认，免得登录框还没弹出来就当成已登录
                        db.set_account_state(account["id"], login_state="ok", status="idle")
                        db.mark_login(account["id"])
                        report("ok")
                        return True
                elif st == NEED_SCAN:
                    if qr_tries < 4:  # 页面可能还没加载完，多试几次；用户自己换回短信登录后不再切
                        qr_tries = 4 if await creator.to_qr(page, plat.code) else qr_tries + 1
                        if qr_tries == 4:  # 页面加载慢不占用户扫码的时间，二维码出来才开始算
                            deadline = loop.time() + wait_sec
                    await creator.renew_qr(page, plat.code)
                    if not waiting_reported:
                        report("waiting_scan")
                        waiting_reported = True
                # 网址没变就是还在加载（网络慢时很常见），不刷新，刷新只会从头再来
                lost = lost + 1 if st == UNKNOWN and page.url != landed else 0
                if lost >= 4:
                    lost = 0
                    try:
                        await page.goto(plat.home_url, wait_until="domcontentloaded")
                        landed = page.url
                    except Exception as e:  # noqa: BLE001
                        log.warning("回到%s发布页失败：%s", plat.name, type(e).__name__)
            elif st == OK or (st == UNKNOWN and "/platform" in page.url and "login" not in page.url):
                # 二次确认：等 1.5 秒再判一次，避免跳转中途的瞬时状态
                await page.wait_for_timeout(1500)
                if await check_login(page):
                    db.set_account_state(account["id"], login_state="ok", status="idle")
                    db.mark_login(account["id"])
                    report("reading_profile")
                    await refresh_profile(account, page)  # T11：就用这个已登录的页面，不另开
                    report("ok")
                    return True
            elif st == NEED_SCAN and not waiting_reported:
                report("waiting_scan")
                waiting_reported = True

            seen_scan = seen_scan or st == NEED_SCAN
            if loop.time() >= deadline:
                break
            await asyncio.sleep(3)

    if not seen_scan:  # 登录框和首页都没出来过：是网络慢 / 页面没加载完，不是掉登录，原来的状态不动
        raise LoginAborted(f"等了 {wait_sec} 秒，{plat.name}的页面一直没加载完，登录状态没有改。请检查网络再试")

    db.set_account_state(account["id"], login_state="expired", status="idle")
    report("expired")
    return False


# ---------------- T11：手动打开后台 ----------------
async def open_backend(
    account: dict, stop: asyncio.Event, on_state: Callable[[str], None] | None = None, max_hours: float = 12
) -> None:
    """用该账号的 profile 打开平台后台给人手动操作（能放进主窗口就放进去，见 dock.py），直到窗口全部关掉 / stop 被置位 / 超过 max_hours。

    打开后读一次登录态：已登录 → 刷新资料；未登录 → 标需重扫（人可以直接在这个窗口扫码，
    扫完下一轮检测到就改回已登录并读资料）。
    失败路径：profile 被占用 → ProfileBusyError；页面打不开 → 窗口留着给人看（断网时人能看到浏览器报错），只记日志。
    """
    report = on_state or (lambda _s: None)
    plat = platforms.of(account)
    report("opening")
    aid = account["id"]
    async with account_context(account, headless=False, docked=bool(dock.host)) as ctx:
        closed = asyncio.Event()
        ctx.on("close", lambda *_: closed.set())
        page = ctx.pages[0] if ctx.pages else await ctx.new_page()
        ctx.on("dialog", lambda _d: None)   # 网页弹的确认框留给人点，不自动取消
        inside = await _dock(account, ctx, plat.shell) if dock.host else False
        if inside:
            page = next(pg for pg in ctx.pages if not pg.is_closed())
            ctx.on("page", lambda pg: asyncio.ensure_future(_same_tab(ctx, page, pg)))
        BACKENDS[aid] = {"ctx": ctx, "docked": inside, "code": plat.code}
        report("open")
        try:
            await page.goto(plat.home_url, wait_until="domcontentloaded")
            await page.wait_for_timeout(2500)
        except Exception as e:  # noqa: BLE001
            log.warning("打开后台 账号=%s 页面打不开：%s: %s", account["id"], type(e).__name__, e)
        logged = None
        loop = asyncio.get_running_loop()
        deadline = loop.time() + max_hours * 3600
        seen = loop.time()
        while not closed.is_set() and not stop.is_set() and loop.time() < deadline:
            pg = _pick_page(ctx, plat.code)
            if pg is None:
                break
            if not inside or dock.shown == aid:
                seen = loop.time()
            elif loop.time() - seen > BACKEND_IDLE_SEC:
                log.info("打开后台 账号=%s 很久没看，关掉省内存", aid)
                break
            try:
                st = await login_status(pg, plat.code) if plat.host in pg.url else UNKNOWN
            except Exception:  # noqa: BLE001  人在操作页面，跳转中途读不到很正常
                st = UNKNOWN
            if st == OK and logged is not True:
                db.set_account_state(account["id"], login_state="ok")
                if logged is False:  # 在这个窗口里重新扫了码
                    db.mark_login(account["id"])
                if plat.code == platforms.SPH:
                    await refresh_profile(account, pg, navigate=False)
                logged = True
            elif st == NEED_SCAN and logged is not False:
                db.set_account_state(account["id"], login_state="expired")
                logged = False
            # 窗口被关 / 界面点「关闭」任一发生就立刻退出，否则 5 秒后再看一次登录态
            waits = [asyncio.ensure_future(closed.wait()), asyncio.ensure_future(stop.wait())]
            await asyncio.wait(waits, timeout=5, return_when=asyncio.FIRST_COMPLETED)
            for w in waits:
                w.cancel()
        log.info("打开后台 账号=%s 结束（%s），正在关闭浏览器", account["id"],
                 "窗口被关" if closed.is_set() else "界面点了关闭" if stop.is_set() else "超时或页面全关")
        BACKENDS.pop(aid, None)
        dock.drop(aid)
    log.info("打开后台 账号=%s 浏览器已关闭", account["id"])
    report("closed")


BACKEND_IDLE_SEC = 20 * 60        # 后台标签页这么久没看就自己关：每个要占 400~800MB 内存
BACKENDS: dict[int, dict] = {}   # 开着的后台：账号 id → {ctx, docked, code}


async def _dock(account: dict, ctx: BrowserContext, shell: bool, keep: bool = False) -> bool:
    hwnd = 0
    for _ in range(40):
        hwnd = dock.find(pid=ctx.dagou_pid) if shell else dock.find(title=_mark(account))
        if hwnd:
            break
        await asyncio.sleep(0.15)
    if dock.attach(account["id"], hwnd, chrome=not shell, keep=keep):
        return True
    dock.free(hwnd)
    return False


@asynccontextmanager
async def task_window(account: dict) -> AsyncIterator[BrowserContext]:
    """发视频用的窗口：放进大o狗的「正在发布」页里显示。放不进去（没有主窗口、系统不允许）就用单独窗口，发布照常。

    和看后台不同：平台弹的新页面不在原页面里打开，不然填到一半的表单会没掉。
    """
    if not dock.host:
        async with account_context(account, headless=False) as ctx:
            yield ctx
        return
    aid, plat = account["id"], platforms.of(account)
    async with account_context(account, headless=False, docked=True) as ctx:
        inside = await _dock(account, ctx, plat.shell, keep=True)
        BACKENDS[aid] = {"ctx": ctx, "docked": inside, "code": plat.code, "task": True}
        try:
            yield ctx
        finally:
            BACKENDS.pop(aid, None)
            dock.drop(aid)


async def _same_tab(ctx: BrowserContext, main: Page, new: Page) -> None:
    """放进主窗口后没有标签栏，平台要开新页面时就在原来的页面里打开。"""
    try:
        for _ in range(30):
            if new.is_closed():
                return
            if new.url.startswith("http"):
                break
            await asyncio.sleep(0.1)
        url = new.url
        if url.startswith("http") and not main.is_closed():
            await new.close()
            await main.goto(url, wait_until="domcontentloaded")
    except Exception as e:  # noqa: BLE001
        log.info("新页面没有转到原来的页面：%s", type(e).__name__)


def backend_info(aid: int) -> dict | None:
    b = BACKENDS.get(aid)
    if not b:
        return None
    pg = _pick_page(b["ctx"], b["code"])
    url = pg.url if pg else ""
    return {"docked": b["docked"], "url": url if url.startswith("http") else "", "task": bool(b.get("task"))}


async def backend_nav(aid: int, act: str) -> None:
    b = BACKENDS.get(aid)
    if b and b.get("task"):
        raise LoginAborted("正在发视频，这时刷新或换页面，填好的内容会没掉")
    pg = b and _pick_page(b["ctx"], b["code"])
    if not pg:
        raise LoginAborted("后台没有开着")
    go = {"back": pg.go_back, "forward": pg.go_forward, "reload": pg.reload}.get(act)
    try:
        await (go(wait_until="commit", timeout=15_000) if go else pg.goto(platforms.get(b["code"]).home_url, wait_until="commit", timeout=30_000))
    except Exception as e:  # noqa: BLE001  页面自己跳转会打断，不用报
        log.info("后台页面 %s：%s", act, type(e).__name__)


# ---------------- 登录态保鲜 ----------------
async def quick_check(account: dict) -> str:
    """独立短会话：最小化打开 /platform 读登录态，立刻关闭。返回 OK / NEED_SCAN / UNKNOWN。

    OK → login_state=ok（刷新 last_check_at）；NEED_SCAN → expired；UNKNOWN（断网等）→ 不改。
    """
    async with account_context(account, headless=False, minimized=True) as ctx:
        page = ctx.pages[0] if ctx.pages else await ctx.new_page()
        try:
            await page.goto(config.SPH_PLATFORM, wait_until="domcontentloaded")
            await page.wait_for_timeout(2500)
            st = await login_status(page)
            if st == UNKNOWN:
                await page.wait_for_timeout(2000)
                st = await login_status(page)
            if st == OK:
                await refresh_profile(account, page)  # T11：保鲜时顺便更新粉丝数等，不增加打开次数
        except Exception as e:  # noqa: BLE001
            log.warning("保鲜检查账号 %s 打开页面失败：%s: %s", account["id"], type(e).__name__, e)
            return UNKNOWN
    if st == OK:
        db.set_account_state(account["id"], login_state="ok")
    elif st == NEED_SCAN:
        db.set_account_state(account["id"], login_state="expired")
    return st


async def keepalive_loop(skip: Callable[[int], bool] | None = None, tick_sec: int = 600) -> None:
    """每 tick_sec 看一次：login_state=ok 且距上次检查超过 KEEPALIVE_HOURS 的空闲账号，逐个短会话检查。

    账号之间随机间隔 20~60 秒，不并发。正在发布 / 扫码的账号跳过。
    """
    hours = config.KEEPALIVE_HOURS
    if hours <= 0:
        log.info("登录态保鲜已关闭（SPH_KEEPALIVE_HOURS=0）")
        return
    while True:
        try:
            due = db.q(
                """SELECT * FROM accounts
                   WHERE login_state='ok' AND status='idle' AND platform='sph'
                     AND (last_check_at IS NULL OR last_check_at < datetime('now','localtime', ?))
                   ORDER BY last_check_at""",
                (f"-{hours} hours",),
            )
            for i, acc in enumerate(due):
                if profile_in_use(acc) or (skip and skip(acc["id"])):
                    continue
                if i:
                    await asyncio.sleep(random.randint(20, 60))
                try:
                    st = await quick_check(acc)
                    log.info("保鲜检查 账号=%s 结果=%s", acc["id"], st)
                except ProfileBusyError:
                    log.info("保鲜检查 账号=%s 浏览器被占用，跳过", acc["id"])
                except Exception as e:  # noqa: BLE001
                    log.warning("保鲜检查 账号=%s 异常：%s: %s", acc["id"], type(e).__name__, e)
        except asyncio.CancelledError:
            raise
        except Exception as e:  # noqa: BLE001
            log.warning("保鲜循环异常：%s: %s", type(e).__name__, e)
        await asyncio.sleep(tick_sec)
