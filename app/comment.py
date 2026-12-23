"""T16：发表后给这条作品追加首条评论（视频号助手「互动管理 → 评论」页，作者身份）。

找作品：评论管理页左边是作品列表，点一条，页面自己会 POST comment_list，请求体里带这条的 exportId；
和 tasks.remote_id（发表时从后台列表核对出的 exportId）完全一致才算找到，不按标题猜。
刚发表的作品可能还没出现在列表里（处理 / 审核中），隔一会儿刷新再找，最多等 wait_sec。

评论失败不改发表结果：任务仍是 done，comment_state=failed + 原因 + 一条提醒，界面可「补发评论」。
失败路径：
  - 没有 remote_id（发表时没核对到）→ 不开页面，直接失败，提示手动评论
  - 断网 / 页面打不开 → 失败，写原因
  - 掉登录 → 账号标 expired，失败
  - 等到时间还没在列表里找到这条 → 失败「没找到这条作品」
  - 「写评论」/ 输入框 / 「评论」按钮找不到（改版）→ 失败，写哪一步、需校准 selectors.json 的 comment 段
  - 点了「评论」后接口报错 → 失败，写平台错误码
  - 点了之后既没接口回包、页面上也看不到这条评论 → 失败并写「结果未确认，可能已发出」，补发前先去后台看，避免发两条
"""
from __future__ import annotations

import asyncio
import json
import logging
import re
from typing import Callable

from playwright.async_api import Error as PlaywrightError
from playwright.async_api import Page

from . import db, session
from .session import SEL

log = logging.getLogger("sph.comment")
C = SEL["comment"]
UNSURE = "结果未确认"
CLICK_WAIT_SEC = 6     # 点一条作品后等 comment_list 请求
REFRESH_SEC = 15       # 列表里还没有这条时，隔多久刷新一次
SUBMIT_WAIT_SEC = 15   # 点「评论」后等回包 / 页面出现这条评论


class CommentError(RuntimeError):
    pass


class NeedLogin(CommentError):
    pass


def check_text(text: str) -> str:
    """评论内容预检，返回错误原因；空串 = 可以。"""
    t = (text or "").strip()
    if not t:
        return ""
    if len(t) > C["max_len"]:
        return f"首条评论 {len(t)} 字，超过 {C['max_len']} 字"
    return ""


def export_of(post_data: str | None) -> str:
    try:
        body = json.loads(post_data or "{}")
    except ValueError:
        return ""
    return str(body.get(C["export_key"]) or "") if isinstance(body, dict) else ""


def _login_page(url: str) -> bool:
    return "login.html" in url or "/login" in url


async def _open_list(page: Page) -> None:
    try:
        await page.goto(C["list_url"], wait_until="domcontentloaded")
    except PlaywrightError as e:
        raise CommentError(f"打不开评论管理页（检查网络 / 代理）：{str(e).splitlines()[0][:120]}") from e
    await page.wait_for_timeout(2500)
    if _login_page(page.url):
        raise NeedLogin("登录已失效，请先在账号管理里重新扫码")
    if await _feeds(page, wait_ms=8000):
        return
    # 直接进地址没出列表：按菜单点一遍（入口改版时的后备）
    for sel in C["menu_path"]:
        try:
            await page.locator(sel).first.click(timeout=4000)
            await page.wait_for_timeout(2000)
        except PlaywrightError:
            break


async def _feeds(page: Page, wait_ms: int = 0) -> int:
    loop = asyncio.get_running_loop()
    deadline = loop.time() + wait_ms / 1000
    while True:
        for css in C["feed_item"]:
            try:
                n = await page.locator(css).count()
            except PlaywrightError:
                n = 0
            if n:
                return n
        if loop.time() >= deadline:
            return 0
        await page.wait_for_timeout(500)


async def find_feed(page: Page, export_id: str, wait_sec: int = 120, say: Callable[[str], None] = lambda s: None) -> int:
    """在评论管理页选中 exportId 对应的作品，返回它在列表里的序号。找不到抛 CommentError。"""
    seen: list[str] = []

    def on_req(r) -> None:
        if C["list_api"] in _path(r.url) and r.method == "POST":
            seen.append(export_of(r.post_data))

    page.on("request", on_req)
    loop = asyncio.get_running_loop()
    deadline = loop.time() + wait_sec
    rounds = 0
    try:
        while True:
            rounds += 1
            await _open_list(page)
            n = await _feeds(page, wait_ms=5000)
            css = C["feed_item"][0]
            for i in range(n):
                seen.clear()
                try:
                    await page.locator(css).nth(i).click(timeout=4000)
                except PlaywrightError:
                    continue
                for _ in range(CLICK_WAIT_SEC * 2):
                    if seen:
                        break
                    await page.wait_for_timeout(500)
                if export_id in seen:
                    return i
            if not n and rounds == 1:
                say("评论管理页没出现作品列表，稍后刷新再找")
            if loop.time() + REFRESH_SEC > deadline:
                where = f"前 {n} 条作品里" if n else "评论管理页上"
                raise CommentError(f"{where}没找到这条作品（可能还在处理 / 审核中，或页面改版），等了约 {wait_sec} 秒")
            say(f"列表里还没有这条作品，{REFRESH_SEC} 秒后刷新再找")
            await page.wait_for_timeout(REFRESH_SEC * 1000)
    finally:
        page.remove_listener("request", on_req)


async def _first(page: Page, cands: list[str], timeout: int = 4000):
    for c in cands:
        loc = page.locator(c).first
        try:
            await loc.wait_for(state="visible", timeout=timeout)
            return loc
        except PlaywrightError:
            continue
    return None


def _path(url: str) -> str:
    # 页面上很多无关请求的 query 里带着当前页地址（…/interaction/comment），只能看路径
    return url.split("?", 1)[0]


def _is_create(url: str) -> bool:
    url = _path(url)
    if "/comment/" not in url:
        return False
    if C.get("create_api"):
        return C["create_api"] in url
    return not any(x in url for x in C["create_api_exclude"])


async def write(page: Page, text: str, say: Callable[[str], None] = lambda s: None) -> str:
    """已选中作品后：写评论 → 填字 → 点「评论」→ 确认。返回证据文字。"""
    btn = await _first(page, C["write_btn"])
    if btn is None:
        raise CommentError("找不到「写评论」（页面可能改版，需校准 selectors.json 的 comment.write_btn）")
    try:
        await btn.click(timeout=5000)
    except PlaywrightError as e:
        raise CommentError(f"「写评论」点不动（被别的元素挡住或改版，需校准 comment.write_btn）：{str(e).splitlines()[0][:100]}") from e
    box = await _first(page, C["input"])
    if box is None:
        raise CommentError("点了「写评论」但没出现输入框（需校准 comment.input）")
    await box.fill(text)
    if (await box.input_value()).strip() != text.strip():
        raise CommentError("评论内容没填进去（输入框读回不一致），没有提交")
    sub = await _first(page, C["submit_btn"], timeout=3000)
    if sub is None:
        raise CommentError("找不到「评论」提交按钮（需校准 comment.submit_btn），没有提交")
    for _ in range(6):
        if C["submit_disabled_class"] not in (await sub.get_attribute("class") or ""):
            break
        await page.wait_for_timeout(500)
    else:
        raise CommentError("「评论」按钮一直是灰的（内容可能不合规），没有提交")

    replies: list[dict] = []

    async def on_resp(r) -> None:
        if r.request.method != "POST" or not _is_create(r.url):
            return
        try:
            body = await r.json()
        except Exception:  # noqa: BLE001
            body = {}
        replies.append({"url": r.url.split("?")[0], "body": body if isinstance(body, dict) else {}})

    page.on("response", on_resp)
    try:
        await sub.click()
        say("已点「评论」，等结果")
        snippet = text.strip()[:15]
        for _ in range(SUBMIT_WAIT_SEC * 2):
            await page.wait_for_timeout(500)
            if replies:
                r = replies[-1]
                code = r["body"].get("errCode")
                api = r["url"].rsplit("/", 1)[-1]
                if code == 0:
                    return f"评论接口 {api} errCode=0"
                raise CommentError(f"平台拒绝了这条评论：{api} errCode={code} {r['body'].get('errMsg', '')}".strip())
        if snippet and await page.get_by_text(snippet, exact=False).count():
            return "没读到接口回包，但评论列表里已出现这条"
        raise CommentError(f"{UNSURE}：点了「评论」后 {SUBMIT_WAIT_SEC} 秒没读到结果，可能已发出，补发前先去「互动管理 → 评论」看一眼")
    finally:
        page.remove_listener("response", on_resp)


async def add_comment(page: Page, export_id: str, text: str, tid: int, wait_sec: int = 120) -> str:
    """找到作品并评论；记日志。成功返回证据，失败抛 CommentError。"""
    def say(s: str) -> None:
        db.log(tid, f"评论：{s}")

    say(f"打开评论管理页找这条作品（{export_id[-10:]}）")
    idx = await find_feed(page, export_id, wait_sec, say)
    say(f"找到了（列表第 {idx + 1} 条），开始写评论")
    return await write(page, text, say)


def _err_text(e: Exception) -> str:
    return re.sub(r"\s+", " ", str(e))[:300] or type(e).__name__


async def run_for_task(page: Page, task: dict, wait_sec: int = 120) -> bool:
    """发表成功后在同一个浏览器里评论；结果写 comment_state。返回是否成功。"""
    tid, text = task["id"], (task.get("comment") or "").strip()
    rid = task.get("remote_id") or (db.get_task(tid) or {}).get("remote_id") or ""
    if not rid:
        db.set_comment_state(tid, "failed", "发表时没核对到作品 ID，找不到要评论哪一条，请到视频号助手手动评论")
        db.log(tid, "评论：没有作品 ID，跳过", "warn")
        return False
    db.set_comment_state(tid, "running")
    try:
        ev = await add_comment(page, rid, text, tid, wait_sec)
    except NeedLogin as e:
        db.set_account_state(task["account_id"], login_state="expired")
        db.set_comment_state(tid, "failed", _err_text(e))
        db.log(tid, f"评论失败：{e}", "error")
        return False
    except (CommentError, PlaywrightError) as e:
        db.set_comment_state(tid, "failed", _err_text(e))
        db.log(tid, f"评论失败（作品已发表，不受影响）：{_err_text(e)}", "error")
        return False
    db.set_comment_state(tid, "done")
    db.log(tid, f"评论成功：{ev}")
    return True


async def comment_later(task: dict, account: dict) -> bool:
    """补发评论：单独开该账号的浏览器（最小化）做一次。"""
    async with session.account_context(account, headless=False, minimized=True) as ctx:
        page = ctx.pages[0] if ctx.pages else await ctx.new_page()
        return await run_for_task(page, task, wait_sec=30)
