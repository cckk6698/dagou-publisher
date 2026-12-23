"""T13：作品列表同步（只读，不改平台上的任何东西）。

做法：用该账号的 Chrome（最小化）打开视频号助手「内容管理 → 视频」页，监听页面**自己**发出的作品列表请求的响应，
解析后写进本地 works 表。不自己构造接口请求、不逆向签名；页面怎么加载我们就怎么读。
定位（页面地址、接口路径片段、翻页按钮）全部在 selectors.json 的 works 段。

失败路径（都不写库，job 状态写明原因）：
- 登录失效：打开后被跳到登录页 → 标需重扫，提示先扫码；
- 断网 / 页面打不开 → SyncError（页面打不开：…）；
- 20 秒内没等到列表响应（页面改版、接口路径变了）→ SyncError，提示校准 selectors.json；
- 响应 errCode≠0 / 结构不认识 → SyncError，带平台给的 errMsg；
- 翻页失败 / 超过页数上限 → 已读到的照常入库，但标 complete=0，**不据此把没读到的作品标成已删除**。
"""
from __future__ import annotations

import asyncio
import datetime
import json
import logging
import time
from typing import Callable

from playwright.async_api import Error as PlaywrightError
from playwright.async_api import Page

from . import db, schedule, session
from .session import SEL

log = logging.getLogger("sph.works")

MAX_PAGES = 50          # 每页 20 条，最多 1000 条；再多的本次不读（complete=0）
FIRST_WAIT_SEC = 20     # 打开页面后等第一页数据
NEXT_WAIT_SEC = 15      # 翻页后等下一页数据


class SyncError(RuntimeError):
    """同步失败，message 直接给界面看。"""


class NeedLogin(SyncError):
    pass


def _int(v) -> int:
    try:
        return int(v)
    except (TypeError, ValueError):
        return 0


def _ts(v) -> str | None:
    n = _int(v)
    return schedule.fmt(datetime.datetime.fromtimestamp(n, schedule.BJ)) if n > 0 else None


def parse_item(it: dict, now: float | None = None) -> dict | None:
    """平台列表里的一条 → works 表的一行。没有作品 ID 的丢弃（返回 None）。

    状态：disableInfo.isDisabled → disabled；effectiveTime 在将来 → scheduled（定时，还没发出）；其余 published。
    """
    if not isinstance(it, dict):
        return None
    oid = it.get("exportId") or it.get("objectId")
    if not oid:
        return None
    desc = it.get("desc") or {}
    media = (desc.get("media") or [{}])[0] or {}
    st = desc.get("shortTitle") or []
    short = st[0].get("shortTitle", "") if st and isinstance(st[0], dict) else ""
    eff = _int(it.get("effectiveTime"))
    now = time.time() if now is None else now
    if (it.get("disableInfo") or {}).get("isDisabled"):
        state = "disabled"
    elif eff and eff > now:
        state = "scheduled"
    else:
        state = "published"
    created = _ts(it.get("createTime"))
    return {
        "object_id": str(oid),
        "descr": (desc.get("description") or "").strip(),
        "short_title": (short or "").strip(),
        "cover_url": media.get("coverUrl") or media.get("thumbUrl") or "",
        "duration": _int(media.get("videoPlayLen")) or None,
        "created_at": created,
        "publish_at": _ts(eff) or created,
        "state": state,
        "visible_type": it.get("visibleType"),
        "views": _int(it.get("readCount")),
        "likes": _int(it.get("likeCount")),
        "comments": _int(it.get("commentCount")),
        "forwards": _int(it.get("forwardCount")),
        "favs": _int(it.get("favCount")),
        "follows": _int(it.get("followCount")),
    }


def parse_page(body) -> tuple[list, int | None, bool]:
    """一页响应 → (原始条目, 平台总数, 是否还有下一页)。结构不对抛 SyncError。"""
    if not isinstance(body, dict):
        raise SyncError("作品列表数据格式变了（不是 JSON 对象），需要重新实测")
    if _int(body.get("errCode")) != 0:
        raise SyncError(f"视频号助手返回错误：{body.get('errMsg') or body.get('errCode')}")
    data = body.get("data")
    if not isinstance(data, dict) or not isinstance(data.get("list"), list):
        raise SyncError("作品列表数据格式变了（没有 data.list），需要重新实测")
    total = data.get("totalCount")
    return data["list"], (_int(total) if total is not None else None), bool(data.get("continueFlag"))


def _is_login_page(url: str) -> bool:
    return "login.html" in url or "/login" in url


async def _next_page(page: Page, q: asyncio.Queue) -> bool:
    """触发下一页：先滚到底等页面自己加载，不行再点翻页按钮。未实测（实测账号不到 20 条）。"""
    try:
        await page.mouse.wheel(0, 20000)
        await page.wait_for_timeout(3000)
        if not q.empty():
            return True
        for css in SEL["works"].get("pager_next", []):
            loc = page.locator(css).first
            if await loc.count() and await loc.is_visible():
                cls = (await loc.get_attribute("class")) or ""
                if "disabled" in cls:
                    return False
                await loc.click(timeout=3000)
                return True
    except PlaywrightError as e:
        log.warning("作品翻页失败：%s", e)
    return False


async def read_works(page: Page, report: Callable[[str], None] | None = None) -> dict:
    """在已打开的浏览器页上读作品列表。返回 {rows, total, complete, note}。"""
    W = SEL["works"]
    say = report or (lambda _s: None)
    q: asyncio.Queue = asyncio.Queue()

    def on_resp(resp) -> None:
        if W["api_path"] not in resp.url:
            return
        try:
            req = json.loads(resp.request.post_data or "{}")
        except ValueError:
            req = {}
        kind = req.get(W["page_type_key"]) if isinstance(req, dict) else None
        if kind is not None and kind != W["video_page_type"]:
            return  # 图文等其他列表
        q.put_nowait(resp)

    page.on("response", on_resp)
    rows: dict[str, dict] = {}
    total, complete, note = None, False, ""
    try:
        try:
            await page.goto(W["list_url"], wait_until="domcontentloaded")
        except PlaywrightError as e:
            raise SyncError(f"页面打不开（检查网络 / 代理）：{str(e).splitlines()[0][:120]}") from e
        await page.wait_for_timeout(1500)
        if _is_login_page(page.url):
            raise NeedLogin("登录已失效，请先在账号管理里重新扫码")
        for n in range(MAX_PAGES):
            try:
                resp = await asyncio.wait_for(q.get(), timeout=FIRST_WAIT_SEC if n == 0 else NEXT_WAIT_SEC)
            except asyncio.TimeoutError:
                if n == 0:
                    if _is_login_page(page.url) or await session.login_status(page) == session.NEED_SCAN:
                        raise NeedLogin("登录已失效，请先在账号管理里重新扫码") from None
                    raise SyncError(f"{FIRST_WAIT_SEC} 秒内没读到作品列表（网络慢，或页面改版需校准 selectors.json 的 works 段）") from None
                note = f"翻到第 {n + 1} 页后没等到数据，只同步到一部分"
                break
            try:
                body = await resp.json()
            except Exception as e:  # noqa: BLE001  响应体读不到（页面已跳走等）
                if n == 0:
                    raise SyncError(f"读不到作品列表数据：{type(e).__name__}") from e
                note = f"第 {n + 1} 页数据读不到，只同步到一部分"
                break
            items, total, more = parse_page(body)
            for it in items:
                r = parse_item(it)
                if r:
                    rows[r["object_id"]] = r
            say(f"已读 {len(rows)}" + (f" / {total}" if total is not None else ""))
            if not more:
                complete = True
                break
            if not await _next_page(page, q):
                note = "还有更多作品但翻不了页（需校准 selectors.json 的 works.pager_next），只同步到一部分"
                break
        else:
            note = f"超过 {MAX_PAGES} 页，只同步了前 {len(rows)} 条"
    finally:
        page.remove_listener("response", on_resp)
    return {"rows": list(rows.values()), "total": total, "complete": complete, "note": note}


async def sync_account(account: dict, report: Callable[[str], None] | None = None) -> dict:
    """开该账号的浏览器（最小化）读一次作品列表并入库。返回 {fetched, new, gone, total, complete, note}。"""
    say = report or (lambda _s: None)
    say("opening")
    async with session.account_context(account, headless=False, minimized=True) as ctx:
        page = ctx.pages[0] if ctx.pages else await ctx.new_page()
        say("reading")
        try:
            res = await read_works(page, say)
        except NeedLogin:
            db.set_account_state(account["id"], login_state="expired")
            raise
    saved = db.save_works(account["id"], res["rows"], res["total"], res["complete"], res["note"])
    db.set_account_state(account["id"], login_state="ok")
    log.info("作品同步 账号=%s 读到 %s 条（平台总数 %s，完整=%s）%s", account["id"], saved["fetched"],
             res["total"], res["complete"], res["note"])
    return {**saved, "total": res["total"], "complete": res["complete"], "note": res["note"]}
