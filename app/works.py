"""T13：作品列表同步（只读，不改平台上的任何东西）。下面先是视频号，抖音 / 快手 / 小红书见 read_other。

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
import re
import time
from typing import Callable
from urllib.parse import urlencode, urljoin

from playwright.async_api import Error as PlaywrightError
from playwright.async_api import Page

from . import comments, creator, db, platforms, schedule, session
from .session import SEL

log = logging.getLogger("sph.works")

MAX_PAGES = 50          # 每页 20 条，最多 1000 条；再多的本次不读（complete=0）
FIRST_WAIT_SEC = 20     # 打开页面后等第一页数据
OTHER_WAIT_SEC = 40     # 抖音 / 快手 / 小红书的页面打开得慢些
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
        "review_state": "rejected" if state == "disabled" else "", "review": (it.get("disableInfo") or {}).get("disableMsg") or "" if state == "disabled" else "",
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


# ---------------- 抖音 / 快手 / 小红书 ----------------
# 同一个做法：打开平台自己的作品管理页，只看页面自己加载的列表。字段 2026-12-23 在真实账号上看过。
def _row(oid, **kw) -> dict:
    base = {"object_id": str(oid), "descr": "", "short_title": "", "cover_url": "", "duration": None, "created_at": None, "publish_at": None,
            "url": "", "review_state": "", "review": "", "state": "published", "visible_type": None, "views": 0, "likes": 0, "comments": 0, "forwards": 0, "favs": 0, "follows": 0}
    return {**base, **kw}


def _list(data, key: str) -> list:
    if not isinstance(data, dict) or not isinstance(data.get(key), list):
        raise SyncError("作品列表数据格式变了，需要重新实测")
    return data[key]


def ks_page(body) -> tuple[list, int | None, bool | None]:
    if not isinstance(body, dict) or _int(body.get("result")) != 1:
        raise SyncError(f"快手返回错误：{(body or {}).get('message') if isinstance(body, dict) else '不认识的数据'}")
    items = _list(body.get("data"), "list")
    total = body["data"].get("total")
    return items, (_int(total) if total is not None else None), None   # 没说还有没有下一页，按总数判断


def _link(code: str, oid) -> str:
    return platforms.get(code).link.format(id=oid)


def judge(text: str, limited: bool = False) -> tuple[str, str]:
    """平台写的审核说明 → (状态, 原话)。"""
    t = (text or "").strip()
    if not t and not limited:
        return "", ""
    if re.search(r"审核中|待审核|处理中", t):
        return "reviewing", t
    if re.search(r"未通过|不通过|驳回|违规|下架|删除|封禁|不可见|仅自己可见", t) and not limited:
        return "rejected", t
    return "limited", t


def ks_item(it: dict, now: float | None = None) -> dict | None:
    if not isinstance(it, dict) or not it.get("workId"):
        return None
    at = _ts(_int(it.get("uploadTime")) // 1000)
    rs, why = judge(it.get("judgementTitle"))
    return _row(it["workId"], url=_link("kuaishou", it["workId"]), review_state=rs, review=why, state="disabled" if rs == "rejected" else "published", descr=(it.get("title") or "").strip(), cover_url=it.get("publishCoverUrl") or "",
                duration=_int(it.get("durationSecond")) or None, created_at=at, publish_at=at,
                views=_int(it.get("playCount")), likes=_int(it.get("likeCount")), comments=_int(it.get("commentCount")))


def xhs_page(body) -> tuple[list, int | None, bool]:
    if not isinstance(body, dict) or not body.get("success"):
        raise SyncError(f"小红书返回错误：{body.get('msg') if isinstance(body, dict) else '不认识的数据'}")
    data = body.get("data")
    items = _list(data, "notes")
    total = next((_int(t.get("notes_count")) for t in data.get("tags") or [] if t.get("checked")), None)
    return items, total, _int(data.get("page")) >= 0   # page=-1 就是最后一页


def xhs_item(it: dict, now: float | None = None) -> dict | None:
    if not isinstance(it, dict) or not it.get("id"):
        return None
    plan = _int(it.get("schedule_post_time"))
    plan = plan // 1000 if plan > 10**11 else plan
    at = _ts(it.get("visible_time")) or it.get("time") or None
    tab, why = _int(it.get("tab_status")), (it.get("permission_msg") or "").strip()   # 页面上的三个标签：1 已发布，2 审核中，3 未通过
    token = it.get("xsec_token") or ""   # 不带它，网页版会说「暂时无法浏览」
    return _row(it["id"], url=_link("xiaohongshu", it["id"]) + (f"?{urlencode({'xsec_token': token, 'xsec_source': it.get('xsec_source') or 'pc_creatormng'})}" if token else ""),
                review_state={2: "reviewing", 3: "rejected"}.get(tab, ""), review=why, short_title=(it.get("display_title") or "").strip(),
                cover_url=((it.get("images_list") or [{}])[0].get("url") or "").replace("http://", "https://", 1),
                duration=_int((it.get("video_info") or {}).get("duration")) or None, created_at=at, publish_at=_ts(plan) or at,
                state="scheduled" if plan > (time.time() if now is None else now) else "disabled" if tab == 3 else "published",
                visible_type=1 if not _int(it.get("permission_code")) else 200 + _int(it["permission_code"]),
                views=_int(it.get("view_count")), likes=_int(it.get("likes")), comments=_int(it.get("comments_count")),
                forwards=_int(it.get("shared_count")), favs=_int(it.get("collected_count")))


def dy_page(body) -> tuple[list, int | None, bool]:
    if not isinstance(body, dict) or _int(body.get("status_code")) != 0:
        raise SyncError(f"抖音返回错误：{body.get('status_msg') or body.get('status_code') if isinstance(body, dict) else '不认识的数据'}")
    items = body["aweme_list"] if body.get("aweme_list") else [] if "aweme_list" in body else _list(body, "aweme_list")   # 一条都没有时是 null
    total = body.get("total")
    return items, (_int(total) if total is not None else None), bool(body.get("has_more"))


def dy_item(it: dict, now: float | None = None) -> dict | None:
    if not isinstance(it, dict) or not it.get("aweme_id"):
        return None
    st, n, at = it.get("status") or {}, it.get("statistics") or {}, _int(it.get("create_time"))
    if st.get("is_delete"):
        return None
    bad = st.get("is_prohibited") or _int((it.get("review_struct") or {}).get("status")) == 3   # 3 = 页面上标「流量减少」
    rv = it.get("review_struct") or {}
    try:
        more = json.loads(rv.get("extra") or "{}")
    except (ValueError, TypeError):
        more = {}
    why = "：".join(filter(None, [rv.get("status_desc") or "", more.get("reason_brief") or "" if isinstance(more, dict) else ""]))
    rs = "rejected" if st.get("is_prohibited") else "reviewing" if st.get("in_reviewing") else judge(why, _int(rv.get("status")) == 3)[0]
    return _row(it["aweme_id"], url="" if st.get("private_status") or st.get("is_private") else _link("douyin", it["aweme_id"]), review_state=rs, review=why, descr=(it.get("desc") or "").strip(), cover_url=((it.get("Cover") or {}).get("url_list") or [""])[0],
                duration=_int(it.get("duration")) // 1000 or None, created_at=_ts(at), publish_at=_ts(at),
                state="disabled" if bad else "scheduled" if at > (time.time() if now is None else now) else "published",
                visible_type=100 + _int(st.get("private_status")) if _int(st.get("private_status")) else db.HIDDEN if st.get("is_private") else 1,
                views=_int(n.get("play_count")), likes=_int(n.get("digg_count")), comments=_int(n.get("comment_count")),
                forwards=_int(n.get("share_count")), favs=_int(n.get("collect_count")))


def bili_page(d: dict) -> tuple[list[dict], int | None, bool | None]:
    data = d.get("data") or {}
    pg = data.get("page") or {}
    items = data.get("arc_audits") or []
    n, size, total = _int(pg.get("pn")), _int(pg.get("ps")), _int(pg.get("count"))
    return items, total, n * size < total if size else False


def bili_item(it: dict) -> dict | None:
    """2026-12-26 在真实账号上核对过已发布的；没通过、审核中的还没遇到。state < 0 = 没通过或审核中，说明在 state_desc / reject_reason。"""
    a, st = it.get("Archive") or {}, it.get("stat") or {}
    if not a.get("bvid"):
        return None
    why = a.get("reject_reason") or (a.get("state_desc") or "" if _int(a.get("state")) < 0 else "")
    rs = judge(why)[0] if why else ""
    rs = "rejected" if _int(a.get("state")) in (-2, -4, -16) else rs
    at = _ts(a.get("ptime") or a.get("ctime"))
    return _row(a["bvid"], url=_link("bilibili", a["bvid"]) if not rs else "", review_state=rs, review=why, state="disabled" if rs == "rejected" else "published",
                descr=a.get("desc") or "", short_title=a.get("title") or "", cover_url=a.get("cover") or "", duration=_int(a.get("duration")) or None,
                created_at=at, publish_at=at, visible_type=1, views=_int(st.get("view")), likes=_int(st.get("like")), comments=_int(st.get("reply")),
                forwards=_int(st.get("share")), favs=_int(st.get("favorite")))


def wb_page(body) -> tuple[list, int | None, bool]:
    if not isinstance(body, dict) or _int(body.get("ok")) != 1:
        raise SyncError("微博没有给出作品列表，过一会再同步")
    items = _list(body.get("data"), "list")
    return items, None, bool(body["data"].get("since_id"))   # total 把不带视频的微博也算上了，不用


def wb_item(it: dict) -> dict | None:
    """自己主页的微博里带视频的。2026-12-26 在真实账号上看过。微博网页只给阅读数，没有播放数，播放一栏放阅读数。"""
    pi = it.get("page_info") or {}
    if pi.get("object_type") != "video" or not it.get("mblogid") or it.get("retweeted_status"):
        return None
    m = pi.get("media_info") or {}
    try:
        at = _ts(int(datetime.datetime.strptime(it.get("created_at") or "", "%a %b %d %H:%M:%S %z %Y").timestamp()))
    except ValueError:
        at = None
    uid = (it.get("user") or {}).get("idstr") or ""
    return _row(it["mblogid"], url=f"https://weibo.com/{uid}/{it['mblogid']}" if uid else "", descr=(it.get("text_raw") or m.get("next_title") or "").strip(),
                short_title=(m.get("video_title") or m.get("kol_title") or "").strip(), cover_url=pi.get("page_pic") or "", duration=_int(m.get("duration")) or None,
                created_at=at, publish_at=at, visible_type=1, views=_int(it.get("reads_count")), likes=_int(it.get("attitudes_count")),
                comments=_int(it.get("comments_count")), forwards=_int(it.get("reposts_count")))


READERS: dict[str, tuple[Callable, Callable]] = {"weibo": (wb_page, wb_item), "bilibili": (bili_page, bili_item), "douyin": (dy_page, dy_item), "kuaishou": (ks_page, ks_item), "xiaohongshu": (xhs_page, xhs_item)}


async def read_other(page: Page, code: str, report: Callable[[str], None] | None = None) -> dict:
    """抖音 / 快手 / 小红书：打开作品管理页读列表。返回和 read_works 一样。"""
    p, W, (parse, item) = platforms.get(code), SEL[code]["works"], READERS[code]
    say = report or (lambda _s: None)
    q: asyncio.Queue = asyncio.Queue()

    def on_resp(resp) -> None:
        if W["api_path"] in resp.url and W.get("api_query", "") in resp.url and resp.request.method != "OPTIONS":
            q.put_nowait(resp)

    async def gone() -> bool:
        return await creator.login_status(page, p) == "need_scan"

    page.on("response", on_resp)
    rows: dict[str, dict] = {}
    total, complete, note = None, False, ""
    try:
        try:
            await page.goto(W["list_url"], wait_until="domcontentloaded")
            if "mine" in W and not await _to_mine(page, W["mine"]):   # 微博：列表在自己的主页上，从顶上的头像进去
                if await gone():
                    raise NeedLogin("登录已失效，请先在账号管理里重新扫码")
                raise SyncError(f"没找到{p.name}自己主页的入口，过一会再同步；一直不行就是平台改版了")
        except PlaywrightError as e:
            raise SyncError(f"打不开{p.name}的作品管理页，看看网络") from e
        for n in range(MAX_PAGES):
            end = time.monotonic() + (OTHER_WAIT_SEC if n == 0 else NEXT_WAIT_SEC)
            resp = None
            while resp is None and time.monotonic() < end:
                try:
                    resp = await asyncio.wait_for(q.get(), timeout=2)
                except asyncio.TimeoutError:
                    if await creator.needs_human(page, code) and not await gone():
                        raise SyncError(f"{p.name}要求安全验证。到「账号管理」点这个账号，在它的后台里自己完成验证，再同步") from None
            if resp is None:
                if n:
                    note = f"翻到第 {n + 1} 页后没等到数据，只同步到一部分"
                    break
                if await gone():
                    raise NeedLogin("登录已失效，请先在账号管理里重新扫码")
                raise SyncError(f"没等到{p.name}的作品列表。可能网络慢，过一会再同步；一直不行就是平台改版了")
            try:
                body = await resp.json()
            except Exception as e:  # noqa: BLE001  页面已跳走、响应体读不到
                if n == 0:
                    raise SyncError(f"读不到{p.name}的作品列表，再同步一次试试") from e
                note = f"第 {n + 1} 页数据读不到，只同步到一部分"
                break
            items, t, more = parse(body)
            total = t if t is not None else total
            before = len(rows)
            for r in filter(None, map(item, items)):
                rows[r["object_id"]] = r
            say(f"已读 {len(rows)}" + (f" / {total}" if total is not None else ""))
            if not (len(rows) < (total or 0) if more is None else more):
                complete = True
                break
            if n and len(rows) == before or not await _scroll_more(page, q):
                note = f"作品太多，只同步到最近的 {len(rows)} 条"
                break
    finally:
        page.remove_listener("response", on_resp)
    return {"rows": list(rows.values()), "total": total, "complete": complete, "note": note}


async def _to_mine(page: Page, css: str) -> bool:
    try:
        href = await page.locator(css).first.get_attribute("href", timeout=OTHER_WAIT_SEC * 1000)
    except PlaywrightError:
        return False
    await page.goto(urljoin(page.url, href or ""), wait_until="domcontentloaded")
    return True


LOOK = True              # 测试里关掉
LOOK_WAITS = (2, 20)     # 发完隔几秒去看作品列表；第一次没有，再看一次


async def look(page: Page, acc: dict, tid: int) -> bool:
    """发完马上在同一个窗口里读一次作品列表，核对这一条在不在。读不到不算错，monitor 过一会再查。
    结果写进任务：找到 = 已核对；原来标「结果未确认」的改成已完成（见 verify.after_sync）。"""
    from . import monitor, verify

    p = platforms.of(acc)
    if not LOOK or "works" not in p.supports:
        return False
    for n, sec in enumerate(LOOK_WAITS):
        try:
            await page.wait_for_timeout(sec * 1000)
            if not n:
                db.log(tid, f"正在到{p.name}的作品列表里核对有没有发出去")
            res = await asyncio.wait_for(read_works(page) if p.code == platforms.SPH else read_other(page, p.code), 90)
            db.save_works(acc["id"], res["rows"], res["total"], res["complete"], res["note"])
            monitor.mark_tried(acc["id"])
            verify.after_sync(acc["id"], res["complete"])
        except (PlaywrightError, SyncError, asyncio.TimeoutError) as e:
            log.warning("发完没读到作品列表 任务=%s：%s", tid, str(e)[:200])
            db.log(tid, "这次没读到作品列表，过一会自动再查")
            return False
        if (db.get_task(tid) or {}).get("work_id"):
            return True
    db.log(tid, "作品列表里暂时还没有这一条，可能平台还在处理，过一会自动再查")
    return False


async def _scroll_more(page: Page, q: asyncio.Queue) -> bool:
    """滚到底，让页面自己加载下一页。列表常在页面里的一块小框里滚，所以把能滚的都滚到底。"""
    for _ in range(4):
        try:
            await page.evaluate("""() => { for (const e of [document.scrollingElement, ...document.querySelectorAll('div,main,section')])
                if (e && e.scrollHeight > e.clientHeight + 40 && /auto|scroll|overlay/.test(getComputedStyle(e).overflowY + (e === document.scrollingElement ? 'auto' : '')))
                  e.scrollTop = e.scrollHeight; }""")
        except PlaywrightError:
            return False
        await page.wait_for_timeout(1500)
        if not q.empty():
            return True
    return False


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


async def sync_account(account: dict, report: Callable[[str], None] | None = None, after: Callable | None = None) -> dict:
    """开该账号的浏览器（最小化）读一次作品列表并入库。返回 {fetched, new, gone, total, complete, note}。"""
    say = report or (lambda _s: None)
    say("opening")
    async with session.account_context(account, headless=False, minimized=True) as ctx:
        page = ctx.pages[0] if ctx.pages else await ctx.new_page()
        say("reading")
        try:
            code = platforms.of(account).code
            res = await (read_works(page, say) if code == platforms.SPH else read_other(page, code, say))
        except NeedLogin:
            db.set_account_state(account["id"], login_state="expired")
            raise
        saved = db.save_works(account["id"], res["rows"], res["total"], res["complete"], res["note"])
        db.set_account_state(account["id"], login_state="ok")
        if after:    # 同一个窗口里顺便读评论；读不到不影响作品同步
            try:
                saved["comments"] = await after(page, say)
            except (PlaywrightError, comments.CommentsError) as e:
                log.warning("评论没读到 账号=%s：%s", account["id"], str(e)[:200])
                saved["comments_error"] = str(e).splitlines()[0][:120] if isinstance(e, comments.CommentsError) else "评论页没读完"
    log.info("作品同步 账号=%s 读到 %s 条（平台总数 %s，完整=%s）%s", account["id"], saved["fetched"],
             res["total"], res["complete"], res["note"])
    return {**saved, "total": res["total"], "complete": res["complete"], "note": res["note"]}
