"""视频号发布状态机：上传 -> 转码等待 -> 填表 -> 发表 -> 回执。

设计原则：
  1. 每个阶段都落库（tasks.state + task_logs），崩溃后可从断点判断，不重复发表。
  2. 定位一律走 selectors.json 的候选列表，页面改版只改配置。
  3. 幂等键 = 账号 + 素材hash + 日期窗，同一天同素材同账号不会被重复排队。
  4. T3（2026-11-25）：用户要求的字段（描述/话题/位置/原创）任何一项没填成功，就不发表，
     宁可失败也不发出和用户填写不一致的内容。发表后结果读不到时标「结果未确认」，提示先去后台核对再重试。
"""
from __future__ import annotations

import asyncio
import contextlib
import datetime
import hashlib
import json
import os
import random
import re
import time
from pathlib import Path

from playwright.async_api import Locator, Page, Response

from . import comment, config, creator, db, dispatch, dock, platforms, postfields, progress, schedule, session, turn, works
from .session import SEL
from .textutil import has_any_text

P = SEL["post"]


class StepError(RuntimeError):
    """某个阶段失败，message 直接写进 tasks.error。"""


# ---------------- 定位辅助 ----------------
async def _first_visible(page: Page, candidates: list[str], timeout: int = 3000):
    """候选选择器：先是 CSS，再退化到中文文案。"""
    for c in candidates:
        try:
            loc = page.locator(c).first
            if await loc.is_visible(timeout=timeout):
                return loc
        except Exception:
            pass
        try:
            loc = page.get_by_text(c, exact=False).first
            if await loc.is_visible(timeout=800):
                return loc
        except Exception:
            pass
    return None


async def _first_css(page: Page, candidates: list[str], wait_ms: int = 0) -> Locator | None:
    """只按 CSS 找第一个「存在」的元素（不要求可见，适合隐藏的 file input）。"""
    deadline = asyncio.get_running_loop().time() + wait_ms / 1000
    while True:
        for c in candidates:
            try:
                loc = page.locator(c).first
                if await loc.count() > 0:
                    return loc
            except Exception:
                pass
        if asyncio.get_running_loop().time() >= deadline:
            return None
        await asyncio.sleep(0.5)


async def _popup_text(page: Page) -> str:
    """当前可见的 toast / 弹窗文字（发表结果、报错都从这里读，不扫整页）。"""
    texts = []
    for c in P.get("toast_css", []) + P.get("dialog_css", []):
        try:
            loc = page.locator(c)
            for i in range(min(await loc.count(), 5)):
                el = loc.nth(i)
                if await el.is_visible():
                    t = (await el.inner_text()).strip()
                    if t and t not in texts:
                        texts.append(re.sub(r"\s+", " ", t)[:200])
        except Exception:
            continue
    return " | ".join(texts)


def _match(text: str, words: list[str]) -> str | None:
    for w in words:
        if w and w in text:
            return w
    return None


VERIFYING: dict[int, str] = {}      # 视频号任务正停着等用户扫码验证：任务 id → 给用户看的话


def live(tid: int) -> dict | None:
    """正在跑的任务给界面看的进度：抖音等三个平台见 creator.LIVE，视频号只有等验证时才有。"""
    return creator.live(tid) or (VERIFYING.get(tid) and {"phase": "verify", "message": VERIFYING[tid], "actions": []})


async def _human_check(page: Page, tid: int, aid: int) -> bool:
    """视频号弹「管理员本人验证」等：停下叫用户自己扫，扫完接着做。没弹返回 False。

    2026-12-22 在真实发表页见过：页面一打开就弹，盖住整个表单，不扫什么都点不了。
    """
    words = P.get("verify_text", [])
    if not _match(await _popup_text(page), words):
        return False
    await _wait_user(page, tid, aid, words, "视频号要管理员扫码验证，等你处理",
                     "视频号要管理员本人扫码验证。请在「正在发布」页里，用管理员的微信扫一扫，扫完会自动继续。二维码过期了就点它一下刷新", "没有完成扫码验证")
    return True


async def _wait_user(page: Page, tid: int, aid: int, words: list[str], title: str, msg: str, late: str) -> None:
    """弹窗（文字含 words）要用户本人处理：窗口拿到前面、发提醒，等弹窗消失再接着做；太久没处理就报错，不发。"""
    VERIFYING[tid] = msg
    try:
        db.log(tid, msg, "warn")
        db.add_event("need_you", title, msg, account_id=aid)
        if not dock.docked(aid):   # 在软件里显示的不用拿到前面，界面自己会切过去
            try:
                await page.bring_to_front()
            except Exception:  # noqa: BLE001
                pass
        loop = asyncio.get_running_loop()
        end = loop.time() + config.WAIT_VERIFY_SEC
        async with turn.away(tid):
            while _match(await _popup_text(page), words):
                if loop.time() > end:
                    raise StepError(f"等了 {config.WAIT_VERIFY_SEC // 60} 分钟{late}，窗口已关，没有发出，可以重试")
                await page.wait_for_timeout(1500)   # 窗口被用户关掉时这里会抛出
            VERIFYING.pop(tid, None)
            db.log(tid, "弹窗已消失，接着做")
        await page.wait_for_timeout(1500)
    finally:
        VERIFYING.pop(tid, None)


async def _submit_btn(page: Page) -> Locator | None:
    return await _first_css(page, P["submit_btn_css"], wait_ms=3000)


async def _submit_ready(page: Page) -> bool:
    """发表按钮是否可点：看 class，不看 disabled 属性（T1 实测 is_enabled 恒为 True）。"""
    btn = await _submit_btn(page)
    if btn is None:
        return False
    cls = await btn.get_attribute("class") or ""
    return P["submit_disabled_class"] not in cls


async def _snapshot(page: Page, tid: int, tag: str) -> str:
    """保存截图 + 页面文字到 data/debug/task_<tid>/，返回目录，写进日志方便排查。"""
    d = config.DEBUG_DIR / f"task_{tid}"
    d.mkdir(parents=True, exist_ok=True)
    stamp = datetime.datetime.now().strftime("%H%M%S")
    try:
        await page.screenshot(path=str(d / f"{stamp}_{tag}.png"), full_page=True)
    except Exception:
        pass
    try:
        txt = await page.evaluate("() => document.body.innerText")
        (d / f"{stamp}_{tag}.txt").write_text(f"url={page.url}\n\n{txt}", encoding="utf-8")
    except Exception:
        pass
    return str(d)


@contextlib.asynccontextmanager
async def _shot_on_fail(ctx, tid: int, mine: dict | None = None):
    """某一步失败时，趁浏览器还没关先截图。以前是关了才截，文件夹一直是空的。"""
    try:
        yield
    except BaseException as e:
        if mine is not None:   # 出了这个 with 浏览器一定是关着的，是不是用户关的只有现在看得出来
            mine["shut"] = not ctx.pages or ctx.pages[0].is_closed()
        if isinstance(e, StepError) and ctx.pages:
            db.log(tid, f"失败截图：{await _snapshot(ctx.pages[0], tid, 'step_failed')}", "warn")
        raise


def idem_key(account_id: int, asset_sha: str, draft: bool = False) -> str:
    """幂等键：同账号 + 同素材 + 同一天 = 同一条任务，避免重复发表。
    T8：存草稿单独一套键，先存草稿不会挡住当天正式发表同一素材。"""
    key = f"{account_id}:{asset_sha[:16]}:{datetime.date.today().isoformat()}"
    return key + ":draft" if draft else key


def file_sha256(path: str) -> str:
    h = hashlib.sha256()
    with open(path, "rb") as f:
        for chunk in iter(lambda: f.read(1 << 20), b""):
            h.update(chunk)
    return h.hexdigest()


def parse_topics(topics: str) -> list[str]:
    """「#话题1 #话题2」「话题1，话题2」都认。"""
    return [t for t in re.split(r"[#\s,，、]+", topics or "") if t]


# ---------------- 主流程 ----------------
async def run_task(task: dict, dry_run: bool = False) -> dict:
    """执行一条发布任务。返回 {ok, remote_id?, error?}。

    dry_run=True：填完表就停，不点发表，任务记为 failed（error 写明是演练），防止被队列当成待发。
    """
    tid = task["id"]
    # T9：队列取出到这里之间用户可能点了暂停/取消。这里和 server 的批量操作在同一个事件循环里，
    # 「查状态 + 登记 RUNNING」之间没有 await，不会被插队；登记后 server 就不会再动这条。
    cur = db.get_task(tid)
    if cur is None or cur["state"] not in RUNNABLE_STATES:
        return {"ok": False, "skipped": True, "error": f"任务当前状态 {cur and cur['state']}，不执行"}
    if why := _held(cur["account_id"]):  # T11：人正在用这个号的后台窗口，不抢（任务保持排队）
        return {"ok": False, "skipped": True, "error": why}
    RUNNING.add(tid)
    job = _JOBS[tid] = asyncio.ensure_future(_run_task(task, dry_run))
    try:
        return await job
    except asyncio.CancelledError:
        if tid not in creator.STOPPED:   # 队列整个停了
            raise
        db.set_task_state(tid, "cancelled")
        db.log(tid, "已按你的要求停下，没有发出")
        return {"ok": False, "skipped": True, "error": "用户停下"}
    finally:
        RUNNING.discard(tid)
        turn.drop(tid)
        _JOBS.pop(tid, None)
        creator.STOPPED.discard(tid)
        VERIFYING.pop(tid, None)


def stop_task(tid: int) -> str:
    """停下正在跑的这一条（没点发布之前）。空串 = 正在停，否则是停不了的原因。"""
    job, t = _JOBS.get(tid), db.get_task(tid)
    if job is None or job.done() or t is None:
        return "刚好结束了"
    a = creator.LIVE.get(tid)
    if t["state"] in ("posting", "done", "failed") or (a and (a.clicked or a.sent)):
        return "已经点了发布，停不下来。等结果出来，不想要就到平台上删"
    creator.STOPPED.add(tid)
    job.cancel()
    return ""


_JOBS: dict[int, asyncio.Future] = {}
SPH_STEPS = ["打开平台页面", "上传视频", "放封面、填描述和话题", "设置选项", "检查"]
UP_WORDS = "上传|传输|已传"            # 页面上哪种百分比才算上传进度
RUNNING: set[int] = set()          # T9：正在执行的任务 id（server 批量操作据此拒绝）
MAX_PARKED = 6                    # 最多同时开着几个等用户处理的页面，每个都是一个完整的浏览器
OTHER_GAP = (5, 15)               # 下一条是别的平台时，中间随机隔这么久（秒）
MANUAL_OPEN: set[int] = set()      # T11：手动打开了后台窗口的账号 id（队列跳过这些账号的任务）
RUNNABLE_STATES = {"queued", "ready"}
LAST: tuple[dict, float] | None = None   # 上一条做完的任务和时间：下一条据此隔一会。队列做完停了、再开也算
NEXT_AT = 0.0                      # 队列在等账号间隔时，下一条最早几点开始（time.time()）


def _held(aid: int) -> str:
    """这个账号的浏览器正被占着，任务先不发。空串 = 没占用。"""
    if aid in MANUAL_OPEN:
        return "这个账号的后台开着，关掉它的标签页就会接着发"
    acc = db.get_account(aid)
    if acc and session.profile_in_use(acc):
        return "这个账号正在扫码或同步，结束后接着发"
    return ""


def next_at(worker_on: bool) -> int:
    """两条之间随机等的那段几点结束（时间戳，毫秒）；不在等就是 0。界面拿它做倒计时。"""
    return round(NEXT_AT * 1000) if worker_on and not RUNNING - turn.PARKED and NEXT_AT > time.time() else 0


def why_waiting(tasks: list[dict], worker_on: bool) -> dict[int, str]:
    """排队中的任务各自在等什么，给任务记录看。tasks 是最近的任务。"""
    out, now = {}, time.time()
    running = next((t for t in tasks if t["id"] in RUNNING - turn.PARKED), None)
    mine = {t["account_id"]: t["id"] for t in tasks if t["id"] in RUNNING}
    ready_at = {r["id"]: (r["last_post_ts"] or 0) + (r["same_gap"] or dispatch.SAME_GAP_DEFAULT_SEC) for r in db.pending_tasks()}
    for t in tasks:
        if t["id"] in RUNNING:   # 轮到了，但平台页面还没开出来（查视频、开浏览器要十几到四十秒）
            if t["id"] in turn.BACK:
                out[t["id"]] = "你处理好了，等正在填的那条做完就接着做"
            elif t["state"] == "queued" and not live(t["id"]):
                out[t["id"]] = "轮到这条了，正在打开平台页面，大约半分钟"
            continue
        if t["state"] != "queued":
            continue
        gap = ready_at.get(t["id"], 0) - now
        if not worker_on:
            why = "队列没启动，点右上角「启动队列」"
        elif t["account_id"] in mine:
            why = f"等同一个账号的 #{mine[t['account_id']]} 做完"
        elif held := _held(t["account_id"]):
            why = held
        elif running:
            why = f"等 #{running['id']} 做完"
        elif gap > 0:
            why = f"同一个账号两条之间要隔一会，约 {max(1, round(gap / 60))} 分钟后开始"
        elif len(turn.PARKED) >= MAX_PARKED:
            why = f"有 {len(turn.PARKED)} 条开着页面等你处理，处理掉一条才会接着发"
        elif NEXT_AT > now:
            why = f"两条任务之间随机等一会，约 {max(1, round(NEXT_AT - now))} 秒后开始下一条"
        else:
            why = "马上开始"
        out[t["id"]] = why
    return out


def _fail_text(tid: int, msg: str) -> str:
    """T9：已经点了发表 / 存草稿（状态 posting）之后出的任何错，都可能已经发出去了，统一标「结果未确认」，
    这样批量重发会跳过它，避免重复发表。"""
    t = db.get_task(tid)
    if t and t["state"] == "posting" and db.UNCONFIRMED_MARK not in msg:
        return f"{db.UNCONFIRMED_MARK}（发表阶段出错，可能已发出，请先到后台核对）：{msg}"
    return msg


async def _run_task(task: dict, dry_run: bool) -> dict:
    tid = task["id"]
    account = db.get_account(task["account_id"])
    if not account:
        db.set_task_state(tid, "failed", "账号不存在")
        return {"ok": False, "error": "账号不存在"}

    asset_path = task.get("asset_path") or (db.q1("SELECT path FROM assets WHERE id=?", (task["asset_id"],)) or {}).get("path")
    if not asset_path or not Path(asset_path).exists():
        db.set_task_state(tid, "failed", "素材文件不存在")
        db.log(tid, f"素材文件不存在：{asset_path}", "error")
        return {"ok": False, "error": "素材文件不存在"}

    if platforms.of(account).code != platforms.SPH:  # 抖音 / 快手 / 小红书：填好停下，等用户发
        return await creator.run(task, account, asset_path, _snapshot, dry_run)

    # T6：定时任务执行前再按北京时间校验一次；排队太久已过点的，失败而不是变成立即发表
    try:
        when = schedule.parse(task.get("publish_at") or "")
    except ValueError as e:
        when, bad = None, str(e)
    else:
        bad = schedule.check(when, min_lead=schedule.RUN_MIN_LEAD_MIN) if when else None
    if bad:
        db.set_task_state(tid, "failed", bad)
        db.log(tid, f"{bad}。请改时间后重新发布", "error")
        return {"ok": False, "error": bad}
    # T8：附加字段执行前再查一次（老任务/手改库的情况），不合规不开浏览器
    as_draft = bool(task.get("as_draft"))
    bad = postfields.check_draft(as_draft, task.get("publish_at") or "") or postfields.check_short_title(task.get("short_title") or "")
    if bad:
        db.set_task_state(tid, "failed", bad)
        db.log(tid, bad, "error")
        return {"ok": False, "error": bad}
    cover = (task.get("cover") or "").strip()  # T12：封面图排队后被删 / 改名，开浏览器前就拦
    if cover and not Path(cover).is_file():
        bad = f"封面图片不存在：{cover}"
        db.set_task_state(tid, "failed", bad)
        db.log(tid, bad, "error")
        return {"ok": False, "error": bad}

    db.set_account_state(account["id"], status="busy")
    db.bump_attempt(tid)  # 每执行一次 +1，状态迁移不再计数（缺陷 #1）
    db.log(tid, f"开始执行，账号={account['nickname']}{'（只存草稿）' if as_draft else ''}{'（演练，不发表）' if dry_run else ''}")
    page: Page | None = None
    mine = {"up": False, "left": False, "shut": False}   # shut = 出错时窗口已经被关掉； up = 视频传完、页面能发表了；left = 还没轮到软件点，页面就去了作品列表

    def moved(frame) -> None:
        if mine["up"] and frame.parent_frame is None and any(k in frame.url for k in P["list_url_keyword"]):
            mine["left"] = True

    def by_user() -> dict | None:
        """软件还没点发表，页面却跳到了作品列表或被关掉：多半是用户在页面里自己点了发表，绝不能说没发出去。"""
        if not mine["up"] or db.get_task(tid)["state"] == "posting" or not (mine["left"] or mine["shut"]):
            return None
        msg = f"{db.UNCONFIRMED_MARK}：" + ("你可能在页面里自己点了发表，视频号已经跳到作品列表" if mine["left"] else "页面在发表前被关掉了，如果你自己点过发表，它可能已经发出去了")
        db.set_task_state(tid, "failed", msg)
        db.log(tid, msg + "。软件还没填完，AI 标注这些选项可能没选上，请到视频号里看一眼", "warn")
        db.mark_account_posting(account["id"], time.time())
        return {"ok": False, "error": msg}
    progress.begin(tid, SPH_STEPS)
    try:
        async with session.task_window(account) as ctx, _shot_on_fail(ctx, tid, mine):
            page = ctx.pages[0] if ctx.pages else await ctx.new_page()
            page.on("framenavigated", moved)

            # 1) 打开发表页 + 登录态
            try:
                await page.goto(config.SPH_POST, wait_until="domcontentloaded")
            except Exception as e:  # noqa: BLE001
                raise StepError(f"打不开发表页（断网或视频号助手异常）：{type(e).__name__}") from e
            await page.wait_for_timeout(2500)
            if not await session.check_login(page):
                db.set_account_state(account["id"], login_state="expired")
                raise StepError("登录态失效，请重新扫码")
            if P["url_keyword"] not in page.url:
                raise StepError(f"没有停在发表页，当前地址 {page.url}（入口可能改版）")
            db.log(tid, "已打开发表页，登录态正常")
            for _ in range(3):   # 验证弹窗要过几秒才出来
                if await _human_check(page, tid, account["id"]):
                    break
                await page.wait_for_timeout(1500)

            # 2) 上传
            db.set_task_state(tid, "uploading")
            progress.at(tid, "上传视频")
            file_loc = await _first_css(page, P["file_input"], wait_ms=15000)
            if file_loc is None:
                raise StepError("找不到上传控件（页面可能改版，需重新校准 selectors.json 的 file_input）")
            size_mb = Path(asset_path).stat().st_size / 1048576
            progress.uploading(tid, account["id"], asset_path)
            await file_loc.set_input_files(asset_path)
            db.log(tid, f"已选择文件 {os.path.basename(asset_path)}（{size_mb:.1f} MB）")

            # 3) 等上传/转码完成：发表按钮去掉 disabled class
            db.set_task_state(tid, "transcoding")
            await _wait_transcoded(page, tid, account["id"])
            mine["up"] = True

            # 4) 填表
            db.set_task_state(tid, "ready")
            progress.at(tid, "放封面、填描述和话题")
            await _fill_form(page, task, tid)
            progress.at(tid, "检查")
            await _human_check(page, tid, account["id"])
            if not await _submit_ready(page):
                raise StepError(f"填表后发表按钮不可点：{await _popup_text(page) or '页面无提示'}")

            if dry_run:
                path = await _snapshot(page, tid, "dryrun")
                db.log(tid, f"演练：当前弹窗/toast 文字={await _popup_text(page)!r}，描述框提示={await _desc_tip(page)!r}")
                db.log(tid, f"演练结束，未点发表。截图：{path}")
                db.set_task_state(tid, "failed", "演练模式，未点发表")
                return {"ok": True, "dry_run": True}

            # 5) 发表（T8：或只存草稿）
            db.set_task_state(tid, "posting")
            progress.at(tid, progress.LAST)
            if as_draft:
                result = await _save_draft_and_read(page, tid)  # 草稿不对外，不占同号间隔
            else:
                db.mark_account_posting(account["id"], time.time())  # T7：同号间隔从点发表起算
                result = await _post_and_read(page, tid, task, Path(asset_path).stat().st_size)
            if result["ok"]:
                db.set_task_state(tid, "done", None, result.get("remote_id"))
                db.log(tid, f"{'已存草稿' if as_draft else '发表成功'}：{result.get('evidence', '')}"
                       + (f"，remote_id={result['remote_id']}" if result.get("remote_id") else ""))
                await page.wait_for_timeout(2000)
                if (task.get("comment") or "").strip() and not as_draft:
                    if tid in turn.PARKED:
                        await turn.take(tid)
                    await _comment_after_post(page, {**task, "remote_id": result.get("remote_id")}, tid)
            else:
                path = await _snapshot(page, tid, "post_failed")
                db.set_task_state(tid, "failed", result["error"])
                db.log(tid, f"{'存草稿' if as_draft else '发表'}失败：{result['error']}（截图 {path}）", "error")
            if not as_draft and (result["ok"] or db.UNCONFIRMED_MARK in result["error"]):
                if await works.look(page, account, tid) and not result["ok"]:
                    return {"ok": True, "evidence": "作品列表里有这一条"}
            return result

    except StepError as e:
        if r := by_user():
            return r
        msg = _fail_text(tid, str(e))
        db.set_task_state(tid, "failed", msg)
        db.log(tid, msg, "error")
        return {"ok": False, "error": msg}
    except asyncio.CancelledError:
        if tid not in creator.STOPPED and db.get_task(tid)["state"] not in ("done", "failed"):   # 已经有结果的不改
            msg = _fail_text(tid, "队列被停止，窗口已关，没有发出，可以重试")
            db.set_task_state(tid, "failed", msg)
            db.log(tid, msg, "error")
        raise
    except Exception as e:  # noqa: BLE001
        if r := by_user():
            return r
        msg = f"{type(e).__name__}: {e}"
        if isinstance(e, session.ProfileBusyError):
            msg = str(e)
        elif mine["shut"]:
            msg = "视频号的浏览器窗口被关掉了"
        msg = _fail_text(tid, msg)
        db.set_task_state(tid, "failed", msg[:300])
        db.log(tid, f"异常 {msg[:500]}", "error")
        return {"ok": False, "error": msg}
    finally:
        db.set_account_state(account["id"], status="idle")


async def _comment_after_post(page: Page, task: dict, tid: int) -> None:
    """T16：发表成功后追加首条评论。定时作品还没发出去，先记 waiting，到点后在任务记录里补发。
    评论的任何异常都不能把已发表的任务改成失败。"""
    if task.get("publish_at"):
        db.set_comment_state(tid, "waiting")
        db.log(tid, f"评论：定时作品 {task['publish_at']}（北京时间）才发出，到点后在任务记录里点「补发评论」")
        return
    try:
        await comment.run_for_task(page, task)
    except Exception as e:  # noqa: BLE001
        db.set_comment_state(tid, "failed", f"{type(e).__name__}: {e}")
        db.log(tid, f"评论异常（作品已发表，不受影响）：{type(e).__name__}: {e}", "error")


async def _wait_transcoded(page: Page, tid: int, aid: int = 0) -> None:
    """主判据：发表按钮 class 不含 disabled。辅：页面出现上传失败文案 → 立刻失败。超时 → 失败（不再硬着头皮往下填）。"""
    loop = asyncio.get_running_loop()
    t0 = loop.time()
    deadline = t0 + config.UPLOAD_TIMEOUT_SEC + config.TRANSCODE_TIMEOUT_SEC
    last_log = t0
    while loop.time() < deadline:
        began = loop.time()
        if await _human_check(page, tid, aid):
            deadline += loop.time() - began
        await progress.read_upload(page, tid, UP_WORDS)
        if await _submit_ready(page):
            db.log(tid, f"上传转码完成，用时 {loop.time() - t0:.1f} 秒")
            return
        bad = await has_any_text(page, P.get("upload_error_text", []), 300)
        if bad:
            raise StepError(f"上传失败，页面提示：{bad} {await _popup_text(page)}".strip())
        if loop.time() - last_log > 30:
            db.log(tid, f"仍在上传/转码，已等 {loop.time() - t0:.0f} 秒")
            last_log = loop.time()
        await page.wait_for_timeout(1500)
    raise StepError(f"上传转码超时（{config.UPLOAD_TIMEOUT_SEC + config.TRANSCODE_TIMEOUT_SEC} 秒），发表按钮一直不可点")


async def _fill_form(page: Page, task: dict, tid: int) -> None:
    desc = (task.get("descr") or "").strip()
    topics = parse_topics(task.get("topics") or "")

    # 封面（T12）：先换封面再填字，弹窗出问题时表单还是干净的
    await _set_cover(page, (task.get("cover") or "").strip(), tid)

    # 描述 + 话题
    if desc or topics:
        box = await _first_visible(page, P["desc_box"])
        if box is None:
            raise StepError("找不到描述输入框（需重新校准 selectors.json 的 desc_box）")
        await box.click()
        if desc:
            await box.fill(desc)
        for t in topics:
            await page.keyboard.press("Control+End")
            await page.keyboard.type(f" #{t}", delay=40)
            await page.keyboard.press("Space")
            await page.wait_for_timeout(300)
        await page.wait_for_timeout(800)
        got = (await box.inner_text()).strip()
        chips = await page.locator(P["topic_chip"][0]).count() if P.get("topic_chip") else len(topics)
        if desc and desc[: min(len(desc), 30)] not in got:
            raise StepError(f"描述没有填进去（页面上读到：{got[:40]!r}）")
        if desc and len(got.replace(" ", "")) < len(desc.replace(" ", "")):
            tip = await _desc_tip(page)
            raise StepError(f"描述被页面截断：填 {len(desc)} 字，页面只留 {len(got)} 字。{tip}".strip())
        if chips < len(topics):
            raise StepError(f"话题只成功 {chips}/{len(topics)} 个")
        tip = await _desc_tip(page)
        if tip:
            db.log(tid, f"描述框提示：{tip}", "warn")
            if _match(tip, P["error_text"]):
                # 实测：超 1000 字时页面提示「描述超过1000字限制」并把发表按钮置灰
                raise StepError(f"页面提示：{tip}")
        db.log(tid, f"描述已填写（{len(desc)} 字），话题 {chips} 个")

    progress.at(tid, "设置选项")
    # 短标题（T8）
    await _set_short_title(page, task.get("short_title") or "", tid)

    # 位置：没填也要主动选「不显示位置」，否则平台按 IP 自动带城市
    await _set_location(page, (task.get("location") or "").strip(), tid)

    # 合集、活动（T8）：只选已有的，找不到就失败，不新建、不随便选一个
    await _set_collection(page, (task.get("collection") or "").strip(), tid)
    await _set_activity(page, (task.get("activity") or "").strip(), tid)

    # 原创声明
    await _set_original(page, bool(task.get("original")), tid, task.get("account_id") or 0)

    if task.get("ai"):
        await _set_ai_mark(page, tid)

    # 定时（T6：平台自带定时，北京时间）
    await _set_schedule(page, schedule.parse(task.get("publish_at") or ""), tid)

    pop = await _popup_text(page)
    if pop and _match(pop, P["error_text"]):
        raise StepError(f"填表后页面提示：{pop}")


async def _desc_tip(page: Page) -> str:
    """描述框附近的提示（字数超限等），读 desc_box_wrap 里除输入框和快捷按钮以外的文字。"""
    try:
        wrap = await _first_css(page, P.get("desc_box_wrap", []))
        if wrap is None:
            return ""
        return await wrap.evaluate(
            """(w, sel) => { const c = w.cloneNode(true);
                 c.querySelectorAll(sel).forEach(e => e.remove());
                 return c.innerText.replace(/\\s+/g, ' ').trim(); }""",
            ", ".join(P["desc_box"][:1] + P.get("desc_quick_btns", [])),
        )
    except Exception:
        return ""


async def _set_location(page: Page, want: str, tid: int) -> None:
    none_text = P["location_none_text"][0]
    target = want or none_text
    cur_loc = await _first_css(page, P["location_current"], wait_ms=2000)
    current = (await cur_loc.inner_text()).strip() if cur_loc else ""
    if current == target:
        db.log(tid, f"位置已是「{current}」")
        return

    display = await _first_css(page, P["location_display"])
    if display is None:
        raise StepError("找不到位置选择框（需重新校准 location_display）")
    await display.click()
    await page.wait_for_timeout(1200)

    if want:
        search = await _first_css(page, P["location_search"])
        if search is None:
            raise StepError("找不到位置搜索框")
        await search.fill(want)
        await search.press("Enter")
        await page.wait_for_timeout(2500)

    options = page.locator(P["location_option"][0])
    pick = options.filter(has_text=target).first
    if not await pick.count():
        if not want:
            raise StepError(f"位置下拉里没有「{none_text}」选项")
        # 没有包含关键词的候选：取第一条真实地点（跳过「不显示位置」）
        pick = options.filter(has_not_text=none_text).first
        if not await pick.count():
            raise StepError(f"位置搜索「{want}」没有任何候选")
    picked = re.sub(r"\s+", " ", (await pick.inner_text()).strip())
    await pick.click()
    await page.wait_for_timeout(1000)

    cur_loc = await _first_css(page, P["location_current"])
    now = (await cur_loc.inner_text()).strip() if cur_loc else ""
    if want and (not now or now == none_text):
        raise StepError(f"位置没有选上（点了「{picked[:30]}」，页面显示「{now}」）")
    if not want and now and now != none_text:
        raise StepError(f"没能改成「{none_text}」，页面仍显示「{now}」")
    db.log(tid, f"位置已设置为「{now or none_text}」")


async def _blur(page: Page) -> None:
    loc = await _first_css(page, P.get("blur_target", []))
    if loc is not None:
        await loc.click()
        await page.wait_for_timeout(600)


COVER_EXTS = {".jpg", ".jpeg", ".png"}  # T12 实测：上传封面的 input accept=image/jpeg,image/jpg,image/png


async def _cover_src(page: Page) -> str:
    img = await _first_css(page, P["cover_preview_img"], wait_ms=0)
    try:
        return (await img.get_attribute("src") or "") if img else ""
    except Exception:
        return ""


async def _set_cover(page: Page, path: str, tid: int) -> None:
    """T12：用本地图片替换封面。空 = 不动（平台默认取首帧）。

    步骤：悬停封面预览 → 点「编辑」→ 弹窗里给「上传封面」的 file input 设文件 → 点「确认」→ 弹窗关闭且预览图 src 变化。
    失败路径（都失败不发，不带着默认封面发出去）：文件不在 / 格式不对；找不到编辑按钮或弹窗（改版）；
    确认后弹窗不关（图片被拒，读弹窗/toast 文字）；预览没变（上传没生效，断网等）。出错时尽量点「取消」关掉弹窗再抛。
    """
    if not path:
        return
    f = Path(path)
    if not f.is_file():
        raise StepError(f"封面图片不存在：{path}")
    if f.suffix.lower() not in COVER_EXTS:
        raise StepError(f"封面只支持 jpg / png：{f.name}")
    before = await _cover_src(page)
    edit = await _first_css(page, P["cover_edit_btn"], wait_ms=8000)
    if edit is None:
        raise StepError("找不到封面「编辑」按钮（需重新校准 selectors.json 的 cover_edit_btn）")
    hover = await _first_css(page, P["cover_hover"])
    try:
        if hover is not None:
            await hover.hover()
            await page.wait_for_timeout(400)
        await edit.click(timeout=3000)
    except Exception:  # 实测：编辑按钮是悬停浮层，常被图片挡住，派发 click 一样能打开
        await edit.dispatch_event("click")
    dialog = await _first_visible(page, P["cover_dialog"], timeout=5000)
    if dialog is None:
        raise StepError("点了封面「编辑」但没弹出编辑封面窗口（需重新校准 cover_dialog）")
    try:
        inp = await _first_css(page, P["cover_file_input"], wait_ms=3000)
        if inp is None:
            raise StepError("编辑封面窗口里找不到「上传封面」（需重新校准 cover_file_input）")
        await inp.set_input_files(str(f))
        await page.wait_for_timeout(2500)  # 等裁剪区载入图片
        ok = await _first_css(page, P["cover_confirm"], wait_ms=3000)
        if ok is None:
            raise StepError("编辑封面窗口里找不到「确认」按钮")
        await ok.click()
        loop = asyncio.get_running_loop()
        deadline = loop.time() + 20
        while loop.time() < deadline:
            await page.wait_for_timeout(1000)
            if not await dialog.is_visible():
                break
        else:
            pop = await _popup_text(page)
            raise StepError(f"封面确认后窗口没关：{pop or '页面无提示'}（图片可能太大或尺寸不合适）")
    except StepError:
        cancel = await _first_css(page, P["cover_cancel"])
        if cancel is not None:
            try:
                await cancel.click(timeout=2000)
            except Exception:
                pass
        raise
    after = ""
    for _ in range(10):  # 确认后预览图要等上传完才换地址
        after = await _cover_src(page)
        if after and after != before:
            break
        await page.wait_for_timeout(1000)
    if not after or after == before:
        raise StepError("封面没换成功：预览图还是原来的（上传可能失败，检查网络后重试）")
    db.log(tid, f"封面已换成 {f.name}")


async def _set_short_title(page: Page, want: str, tid: int) -> None:
    """T8：填短标题并读回；页面在输入框下给出 .error-title（字数/符号不合规）→ 失败不发。

    失败路径：输入框找不到（改版）/ 读回不一致 / 页面报不合规。空 = 不填，但页面上若残留旧值要清掉。
    """
    box = await _first_css(page, P["title_box"], wait_ms=2000)
    if box is None:
        if want:
            raise StepError("找不到短标题输入框（需重新校准 selectors.json 的 title_box）")
        return
    if not want and not (await box.input_value()):
        return
    await box.fill(want)
    await _blur(page)
    got = await box.input_value()
    if got != want:
        raise StepError(f"短标题没填对：要「{want}」，页面是「{got}」")
    err = await _first_css(page, P["short_title_error"])
    if err is not None and await err.is_visible():
        raise StepError(f"短标题不合规，页面提示：{(await err.inner_text()).strip()}")
    if want:
        db.log(tid, f"短标题已填写「{want}」")


async def _pick_option(page: Page, options: Locator, want: str, what: str,
                       name_css: str | None = None, creator_css: str | None = None) -> Locator:
    """在下拉选项里找「名称」恰好等于 want 的一项；want 也可写成「发起者 · 名称」消除重名。
    找不到 / 重名分不清 → StepError（不会随便选一个）。"""
    hits, seen = [], []
    for i in range(min(await options.count(), 60)):
        op = options.nth(i)
        name = (await op.locator(name_css).first.inner_text() if name_css and await op.locator(name_css).count()
                else await op.inner_text()).strip()
        creator = ""
        if creator_css and await op.locator(creator_css).count():
            creator = (await op.locator(creator_css).first.inner_text()).strip().rstrip("·").strip()
        full = f"{creator} · {name}" if creator else name
        seen.append(full)
        if want in (name, full):
            hits.append((op, full))
    if not hits:
        shown = "、".join(seen[:6]) or "无"
        raise StepError(f"没找到{what}「{want}」（下拉里有：{shown}）")
    if len(hits) > 1:
        raise StepError(f"{what}「{want}」有重名：{'、'.join(h[1] for h in hits[:5])}，请写成「发起者 · 名称」")
    return hits[0][0]


async def _set_collection(page: Page, want: str, tid: int) -> None:
    """T8：加入已有合集（结构见 selectors.json `_collection_note`）。只按 .name 精确比对，
    读回看 .collection-text。失败路径：控件改版 / 没有同名合集 / 重名 / 读回不一致 → StepError，
    不发表，也不会新建合集。空 = 不加（新开的发表页默认就是不加）。"""
    if not want:
        return
    display = await _first_css(page, P["collection_display"], wait_ms=2000)
    if display is None:
        raise StepError("找不到「添加到合集」（需重新校准 collection_display）")
    await display.click()
    await page.wait_for_timeout(1500)
    pick = await _pick_option(page, page.locator(P["collection_option"][0]), want, "合集",
                              P["collection_option_name"][0])
    await pick.click()
    await page.wait_for_timeout(800)
    cur = await _first_css(page, P["collection_current"])
    now = (await cur.inner_text()).strip() if cur else ""
    if now != want:
        raise StepError(f"合集没选上：要「{want}」，页面显示「{now}」")
    db.log(tid, f"已加入合集「{now}」")


async def _set_activity(page: Page, want: str, tid: int) -> None:
    """T8：参与活动。先在「搜索活动」里搜名称，再点名称完全一致的那一项，最后读回显示。
    失败路径：搜不到 / 重名 / 读回不一致 / 控件改版 → StepError，不发表。空 = 确保「不参与活动」。"""
    none_text = P["activity_none_text"][0]
    cur = await _first_css(page, P["activity_current"], wait_ms=2000)
    current = (await cur.inner_text()).strip() if cur else ""
    if not want and (not current or current == none_text):
        return
    display = await _first_css(page, P["activity_display"])
    if display is None:
        if want:
            raise StepError("找不到「活动」选择框（需重新校准 activity_display）")
        return
    await display.click()
    await page.wait_for_timeout(1000)
    if want:
        search = await _first_css(page, P["activity_search"])
        if search is None:
            raise StepError("找不到活动搜索框（需重新校准 activity_search）")
        keyword = want.split("·")[-1].strip()
        await search.fill(keyword)
        await search.press("Enter")
        await page.wait_for_timeout(2500)
    options = page.locator(P["activity_option"][0])
    pick = await _pick_option(page, options, want or none_text, "活动",
                              P["activity_option_name"][0], P["activity_option_creator"][0])
    await pick.click()
    await page.wait_for_timeout(800)
    cur = await _first_css(page, P["activity_current"])
    now = (await cur.inner_text()).strip() if cur else ""
    target = want.split("·")[-1].strip() if want else none_text
    if target not in now:
        raise StepError(f"活动没选上：要「{want or none_text}」，页面显示「{now}」")
    db.log(tid, f"活动已设置为「{now}」")


async def _box_on(box: Locator) -> bool:
    """勾没勾以页面显示的为准：点「取消」后 input.checked 还是 true，框却是空的（2026-12-24 真实页面）。"""
    return await box.evaluate("(e, [wrap, on]) => { const b = e.closest(wrap); return b ? b.classList.contains(on) : e.checked; }",
                              [P["original_wrap"], P["original_on_class"]])


async def _set_ai_mark(page: Page, tid: int) -> None:
    """「视频标注」选「含AI生成内容」。没选上就不发。"""
    box = await _first_css(page, P["mark_select"], wait_ms=3000)
    if box is None:
        raise StepError("找不到「视频标注」，AI 声明没有选上")
    now = ""
    for i in range(3):   # 2026-12-26 真实遇到点了没选上：读回来不对就再选一次
        opt = await _first_css(page, P["mark_ai_option"])
        if opt is None or not await opt.is_visible():   # 已经展开着就别再点，再点会收起来
            await box.click()
            await page.wait_for_timeout(1000)
            opt = await _first_css(page, P["mark_ai_option"], wait_ms=3000)
        if opt is None:
            raise StepError("「视频标注」里没有「含AI生成内容」这一项，AI 声明没有选上")
        try:
            await opt.click(timeout=5000)
        except Exception as e:  # noqa: BLE001
            if page.is_closed():
                raise
            db.log(tid, f"「视频标注」第 {i + 1} 次没点到：{type(e).__name__}")
        await page.wait_for_timeout(1200)
        now = " ".join((await box.inner_text()).split())
        if now == P["mark_ai_text"][0]:   # 收起后框里只剩选中的那一项
            break
        db.log(tid, f"「视频标注」第 {i + 1} 次没选上，页面显示「{now[:40]}」")
    else:
        raise StepError(f"「视频标注」试了 3 次都没选上「含AI生成内容」，页面显示「{now[:40]}」")
    db.log(tid, f"视频标注已选「{now}」")


async def _agree_original(page: Page, tid: int) -> bool:
    """「原创权益」弹窗：勾同意、点「声明原创」。用户 2026-12-26 明确要求代点，只用于自己勾了「声明原创」的视频。
    和见过的样子不一样、或按钮不亮，就返回 False，照旧停下等用户。"""
    dialog = await _first_css(page, P["dialog_css"][:1])
    if dialog is None:
        return False
    try:
        agree, go = dialog.locator(P["original_agree"]), dialog.locator(P["original_go"])
        if await agree.count() != 1 or await go.count() != 1 or (await go.inner_text()).strip() != P["original_text"][0]:
            return False
        if not await _box_on(dialog.locator(P["original_agree_box"])):
            await agree.click(timeout=5000)
            await page.wait_for_timeout(700)
        if P["submit_disabled_class"] in (await go.get_attribute("class") or ""):
            return False
        await go.click(timeout=5000)
        for _ in range(10):
            await page.wait_for_timeout(500)
            if not _match(await _popup_text(page), P["original_dialog_text"]):
                db.log(tid, "已按你的设置同意《原创声明须知》和《使用条款》，点了「声明原创」")
                return True
    except Exception as e:  # noqa: BLE001
        if page.is_closed():
            raise
        db.log(tid, f"自动点「声明原创」没成功（{type(e).__name__}），改为等你点", "warn")
    return False


async def _set_original(page: Page, want: bool, tid: int, aid: int = 0) -> None:
    box = await _first_css(page, P["original_checkbox"], wait_ms=2000)
    if box is None:
        if want:
            raise StepError("找不到原创声明勾选框（账号可能没有原创资格）")
        return
    checked = await _box_on(box)
    if checked == want:
        if want:
            db.log(tid, "原创声明已勾选")
        return
    await box.click(force=True)
    await page.wait_for_timeout(1000)
    pop = await _popup_text(page)
    if want and _match(pop, P["original_dialog_text"]):
        # 2026-12-22 真实页面见过：要勾「我已阅读并同意《原创声明须知》」
        if not await _agree_original(page, tid):
            await _wait_user(page, tid, aid, P["original_dialog_text"], "视频号要你确认原创声明，等你处理",
                             "你勾了「声明原创」，但软件没能自动点成。请在「正在发布」页里看一遍：同意就勾上，再点「声明原创」；"
                             "不想声明就点「取消」，会不带原创接着发。之后软件还要选 AI 标注，会自动发表，请不要自己点「发表」", "没有确认原创声明")
        if not await _box_on(box):
            db.log(tid, "你没有声明原创，按不带原创接着发", "warn")
            return
    elif pop:
        raise StepError(f"勾选原创声明后出现没见过的弹窗，没有发出：{pop}")
    if await _box_on(box) != want:
        raise StepError("原创声明勾选状态没变")
    db.log(tid, f"原创声明已{'勾选' if want else '取消'}")


async def _radio_checked(page: Page, key: str) -> bool:
    loc = await _first_css(page, P.get(key, []))
    return bool(loc and await loc.is_checked())


async def _click_item(panel: Locator, css: str, text: str, what: str) -> None:
    """在面板里点文字恰好为 text 的一项（日 / 时 / 分）；项被禁用（不在可选范围）→ StepError。"""
    item = panel.locator(css).filter(has_text=re.compile(rf"^\s*0*{int(text)}\s*$")).first
    if not await item.count():
        raise StepError(f"定时面板里找不到{what}「{text}」")
    cls = await item.get_attribute("class") or ""
    if P.get("schedule_disabled_class", "") and P["schedule_disabled_class"] in cls:
        raise StepError(f"定时面板里{what}「{text}」不可选（超出平台允许的范围）")
    await item.click()
    await panel.page.wait_for_timeout(300)


async def _set_schedule(page: Page, when: datetime.datetime | None, tid: int) -> None:
    """T6：不定时 → 确保选中「不定时」；定时 → 选「定时」，依次点 日 → 时 → 分，最后读回输入框核对。

    失败路径：面板改版找不到元素 / 目标日期被禁用（超出 30 天或已过）/ 读回的值对不上 → StepError，不发表。
    """
    if when is None:
        if await _radio_checked(page, "schedule_on_radio"):
            off = await _first_css(page, P["schedule_off_label"])
            if off is None:
                raise StepError("页面处于「定时」，但找不到「不定时」选项")
            await off.click()
            await page.wait_for_timeout(500)
            if await _radio_checked(page, "schedule_on_radio"):
                raise StepError("没能切回「不定时」")
        return

    want = schedule.fmt(when)
    if not await _radio_checked(page, "schedule_on_radio"):
        on = await _first_css(page, P["schedule_on_label"], wait_ms=3000)
        if on is None:
            raise StepError("找不到「定时」选项（需重新校准 schedule_on_label）")
        await on.click()
        await page.wait_for_timeout(600)
    box = await _first_css(page, P["schedule_input"], wait_ms=3000)
    if box is None:
        raise StepError("选了「定时」但没出现发表时间输入框（需重新校准 schedule_input）")

    day_panel = page.locator(P["schedule_day_panel"][0])
    time_panel = page.locator(P["schedule_time_panel"][0])

    async def _open_day_panel() -> None:
        if not await day_panel.is_visible():
            await box.click()
            await page.wait_for_timeout(500)
        if not await day_panel.is_visible():
            raise StepError("点了发表时间但日历没弹出来")

    # 1) 翻到目标年月
    await _open_day_panel()
    for _ in range(4):
        label = " ".join(await day_panel.locator(P["schedule_month_label"][0]).all_inner_texts())
        nums = [int(x) for x in re.findall(r"\d+", label)]
        if len(nums) < 2:
            raise StepError(f"读不懂日历标题「{label}」")
        diff = (when.year - nums[0]) * 12 + (when.month - nums[1])
        if diff == 0:
            break
        btn = day_panel.locator(P["schedule_next_month" if diff > 0 else "schedule_prev_month"][0])
        if not await btn.is_visible():
            raise StepError(f"日历翻不到 {when:%Y年%m月}（停在「{label}」，超出平台允许的范围）")
        await btn.click()
        await page.wait_for_timeout(400)
    else:
        raise StepError(f"日历翻不到 {when:%Y年%m月}")

    # 2) 日 → 时 → 分
    await _click_item(day_panel, P["schedule_day_cell"][0], str(when.day), "日期")
    await _open_day_panel()
    t_in = day_panel.locator(P["schedule_time_input"][0])
    await t_in.click()
    await page.wait_for_timeout(400)
    if not await time_panel.is_visible():
        raise StepError("点了时间框但时/分下拉没弹出来")
    await _click_item(time_panel, P["schedule_hour_item"][0], f"{when.hour:02d}", "小时")
    await _click_item(time_panel, P["schedule_minute_item"][0], f"{when.minute:02d}", "分钟")

    # 3) 收起面板并核对
    blur = await _first_css(page, P.get("schedule_blur_target", []))
    if blur is not None:
        await blur.click()
        await page.wait_for_timeout(500)
    got = (await box.input_value()).strip()
    if got != want:
        raise StepError(f"定时没设对：要 {want}，页面显示「{got}」")
    db.log(tid, f"已设置平台定时：北京时间 {want}（到点由视频号发出，本机可关机）")


async def _post_and_read(page: Page, tid: int, task: dict, file_size: int, wait_sec: int = 40) -> dict:
    """点发表并读回执。

    实测（2026-11-25）：
      - 发表接口 .../post/post_create，成功返回 {"errCode":0,...}，不带作品 id
      - 成功后页面跳到 /platform/post/list，并请求 .../post/post_list，
        列表项里有 objectId / createTime / desc.description / desc.media[0].fileSize
    判据：post_create 的 errCode 为主；toast / 跳转为辅。作品 id 从 post_list 里按「文件大小+描述+时间」匹配。
    """
    captured: list[dict] = []
    api = P.get("api", {})
    create_kw = api.get("create", "/post/post_create")
    list_kw = api.get("list", "/post/post_list")

    async def _on_resp(r: Response) -> None:
        try:
            if r.request.method != "POST" or "channels.weixin.qq.com" not in r.url:
                return
            if create_kw not in r.url and list_kw not in r.url:
                return
            body = await r.text()
            captured.append({"url": r.url.split("?")[0], "status": r.status, "body": body[:500_000]})
        except Exception:
            pass

    page.on("response", _on_resp)
    url_before = page.url
    btn = await _submit_btn(page)
    if btn is None:
        return {"ok": False, "error": "找不到发表按钮"}
    click_ts = int(datetime.datetime.now().timestamp())
    await btn.click()
    db.log(tid, "已点击发表，等待结果")

    def _json(kw: str) -> list[dict]:
        out = []
        for c in captured:
            if kw in c["url"]:
                try:
                    out.append(json.loads(c["body"]))
                except Exception:
                    pass
        return out

    loop = asyncio.get_running_loop()
    deadline = loop.time() + wait_sec
    seen_pop, verifying = "", False
    result: dict | None = None
    while loop.time() < deadline:
        await page.wait_for_timeout(1000)
        pop = await _popup_text(page)
        if pop and pop != seen_pop:
            db.log(tid, f"页面弹出：{pop}")
            seen_pop = pop
        ask = not _json(create_kw) and _match(pop, P.get("verify_text", []))
        if ask and not verifying:   # 平台要扫码 / 验证身份：停下叫用户，别在用户扫到一半时关窗口
            verifying = True
            turn.park(tid)   # 点过发表了，后面只看结果，不用再拿回来
            deadline = loop.time() + config.WAIT_VERIFY_SEC
            db.log(tid, f"视频号要求验证（{ask}），请在「正在发布」页里自己完成", "warn")
            VERIFYING[tid] = "已点发表，视频号要管理员本人扫码验证。请在「正在发布」页里用微信扫一扫，二维码过期了就点它一下刷新"
            db.add_event("need_you", "视频号要管理员扫码验证，等你处理", VERIFYING[tid], account_id=task["account_id"])
        elif verifying and not ask:
            verifying = False
            VERIFYING.pop(tid, None)
            deadline = loop.time() + wait_sec
        if ask:
            continue
        creates = _json(create_kw)
        if creates:
            c0 = creates[-1]
            if c0.get("errCode") == 0:
                result = {"ok": True, "evidence": "发表接口 post_create errCode=0"}
            else:
                result = {"ok": False, "error": f"发表接口报错：errCode={c0.get('errCode')} {c0.get('errMsg', '')} {pop}".strip()}
            break
        if pop and _match(pop, P["error_text"]):
            result = {"ok": False, "error": f"页面提示：{pop}"}
            break
        if pop and _match(pop, P["success_text"]):
            result = {"ok": True, "evidence": f"提示「{pop}」"}
            break
        if any(k in page.url for k in P["list_url_keyword"]) and page.url != url_before:
            result = {"ok": True, "evidence": f"已跳转 {page.url.split('?')[0]}"}
            break

    # 成功后等列表接口回来，按文件大小 + 描述 + 时间匹配这一条
    match = None
    if result and result["ok"]:
        for _ in range(15):
            match = _match_listed(_json(list_kw), task, file_size, click_ts)
            if match:
                break
            await page.wait_for_timeout(1000)
    page.remove_listener("response", _on_resp)

    d = config.DEBUG_DIR / f"task_{tid}"
    d.mkdir(parents=True, exist_ok=True)
    (d / "post_responses.json").write_text(json.dumps(captured, ensure_ascii=False, indent=1), encoding="utf-8")

    if result is None:
        return {"ok": False, "error": f"结果未确认：{wait_sec} 秒内没读到成功或失败提示，可能已发出，请先到后台「内容管理」核对再决定是否重试"}
    if match:
        result["remote_id"] = match["objectId"]
        sched = f"，平台定时 {match['effective']}（北京时间）" if task.get("publish_at") else ""
        db.log(tid, f"后台列表核对：描述={match['description']!r}，文件大小一致，提交时间 {match['when']}（北京时间）{sched}")
        if match["mismatch"]:
            db.log(tid, f"后台列表核对有出入：{match['mismatch']}", "warn")
    elif result["ok"]:
        db.log(tid, "发表成功，但没在后台列表接口里匹配到这一条（remote_id 留空）", "warn")
    return result


async def _save_draft_and_read(page: Page, tid: int, wait_sec: int = 30) -> dict:
    """T8：点「保存草稿」并读回执。

    实测（2026-11-26）：调 .../post/post_draft，成功 {"errCode":0,"data":{"objectId":"export/..."}}，页面不跳转。
    判据只认这个接口（页面没有可靠的成功提示）；读不到 → 「结果未确认」，提示去草稿箱核对。
    """
    api = P.get("api", {})
    draft_kw = api.get("draft", "/post/post_draft")
    got: list[dict] = []

    async def _on_resp(r: Response) -> None:
        try:
            if r.request.method == "POST" and draft_kw in r.url:
                got.append(json.loads(await r.text()))
        except Exception:
            got.append({"errCode": "unreadable"})

    btn = await _first_css(page, P["draft_btn"], wait_ms=3000)
    if btn is None:
        return {"ok": False, "error": "找不到「保存草稿」按钮（需重新校准 draft_btn）"}
    page.on("response", _on_resp)
    await btn.click()
    db.log(tid, "已点击保存草稿，等待结果")
    loop = asyncio.get_running_loop()
    deadline = loop.time() + wait_sec
    pop_seen = ""
    try:
        while loop.time() < deadline and not got:
            await page.wait_for_timeout(1000)
            pop = await _popup_text(page)
            if pop and pop != pop_seen:
                db.log(tid, f"页面弹出：{pop}")
                pop_seen = pop
                if _match(pop, P["error_text"]):
                    return {"ok": False, "error": f"页面提示：{pop}"}
    finally:
        page.remove_listener("response", _on_resp)
    if not got:
        return {"ok": False, "error": f"结果未确认：{wait_sec} 秒内没收到存草稿接口的回应，请先到后台「草稿箱」核对再决定是否重试"}
    r0 = got[-1]
    if r0.get("errCode") != 0:
        return {"ok": False, "error": f"存草稿接口报错：errCode={r0.get('errCode')} {r0.get('errMsg', '')}".strip()}
    oid = ((r0.get("data") or {}).get("objectId")) or None
    return {"ok": True, "remote_id": oid, "evidence": "存草稿接口 post_draft errCode=0"}


def _bj(ts: int) -> datetime.datetime:
    """秒级时间戳 → naive 北京时间。"""
    return datetime.datetime.fromtimestamp(ts, schedule.BJ).replace(tzinfo=None)


def _match_listed(lists: list[dict], task: dict, file_size: int, click_ts: int) -> dict | None:
    """在 post_list 响应里找刚发的作品：文件大小相同、发表时间不早于点击前 2 分钟，优先描述也相同的。"""
    desc = (task.get("descr") or "").strip()
    topics = parse_topics(task.get("topics") or "")
    best = None
    for data in lists:
        items = ((data or {}).get("data") or {}).get("list") or []
        for it in items:
            try:
                media = (it.get("desc") or {}).get("media") or [{}]
                size = int(media[0].get("fileSize") or 0)
                ct = int(it.get("createTime") or 0)
            except Exception:
                continue
            if size != file_size or ct < click_ts - 120:
                continue
            text = ((it.get("desc") or {}).get("description") or "").strip()
            miss = []
            if desc and desc not in text:
                miss.append("描述不一致")
            miss += [f"缺话题#{t}" for t in topics if f"#{t}" not in text]
            # T6 实测：定时作品的 effectiveTime = 定时时刻（秒级时间戳）；不定时的等于发表时刻
            eff = int(it.get("effectiveTime") or 0)
            eff_bj = schedule.fmt(_bj(eff)) if eff else ""
            want = (task.get("publish_at") or "").strip()
            if want and eff_bj != want:
                miss.append(f"平台定时是 {eff_bj or '空'}，应为 {want}")
            # T8：短标题、活动（字段位置按草稿列表实测，见 selectors.json `_draft_note`）
            d = it.get("desc") or {}
            st = (task.get("short_title") or "").strip()
            got_st = ((d.get("shortTitle") or [{}])[0] or {}).get("shortTitle", "") if isinstance(d.get("shortTitle"), list) else ""
            if st and got_st.strip() != st:
                miss.append(f"短标题是「{got_st}」，应为「{st}」")
            act = (task.get("activity") or "").split("·")[-1].strip()
            got_act = ((d.get("event") or {}).get("eventName") or "").strip()
            if act and got_act != act:
                miss.append(f"活动是「{got_act or '无'}」，应为「{act}」")
            cand = {
                "objectId": it.get("objectId") or it.get("exportId"),
                "description": text,
                "when": _bj(ct).strftime("%m-%d %H:%M:%S"),   # 北京时间（缺陷 #9：别用本机时区）
                "effective": eff_bj,
                "mismatch": "，".join(miss),
            }
            if not miss:
                return cand
            best = best or cand
    return best


# ---------------- 队列 ----------------
def _gap_after(task: dict, pending: list[dict]) -> int:
    """做完 task 之后隔几秒。剩下的都是别的平台：不用等满，还是随机隔一会。"""
    lo = task.get("gap_min") or config.MIN_GAP_SEC
    gap = random.randint(lo, max(lo, task.get("gap_max") or config.MAX_GAP_SEC))
    plat = lambda aid: platforms.of(db.get_account(aid) or {}).code  # noqa: E731
    if all(plat(t["account_id"]) != plat(task["account_id"]) for t in pending):
        gap = min(gap, random.randint(*OTHER_GAP))
    return gap


async def worker_loop(poll_sec: int = 5, max_idle_wait: int = 30) -> None:
    """队列：一次只操作一个账号。没有要发的了就自己结束（0.22.0），不用用户点停止。

    0.23.2：某条停下等用户（扫码、验证、点发布）时，页面留着，先做后面的账号，见 turn.py。

    T7：挑「账号已过同号间隔」的第一条（dispatch.next_runnable），都没到点就睡到最早那条（最多 max_idle_wait 秒再看，
    期间新加的任务也能被看到）；每条跑完按它所在批次的账号间隔随机等待（无批次用 config 默认 30~120 秒）。
    """
    log = __import__("logging").getLogger("sph.worker")
    waiting_logged: set[int] = set()
    held_logged: set[int] = set()
    jobs: dict[asyncio.Task, dict] = {}     # 没做完的：正在操作的那条，加上开着页面等用户的
    try:
        await _loop(jobs, waiting_logged, held_logged, log, poll_sec, max_idle_wait)
    finally:      # 队列被停：等用户的那些也一起停
        for j in jobs:
            j.cancel()
        if jobs:
            await asyncio.wait(jobs)
        for t in jobs.values():
            turn.drop(t["id"])


def _reap(jobs: dict, log) -> bool:
    """收走做完的。有出错的返回 True。"""
    global LAST
    bad = False
    for j in [j for j in jobs if j.done()]:
        task = jobs.pop(j)
        if j.cancelled():
            continue
        if e := j.exception():
            log.error("任务 %s 出错", task["id"], exc_info=e)
            bad = True
        elif not j.result().get("skipped"):   # T9：取出后被暂停/取消了，没开浏览器，不用等账号间隔
            LAST = (task, time.time())
    return bad


async def _loop(jobs: dict, waiting_logged: set, held_logged: set, log, poll_sec: int, max_idle_wait: int) -> None:
    global NEXT_AT, LAST
    while True:
        try:
            if _reap(jobs, log):
                await asyncio.sleep(poll_sec)
            busy = {t["id"] for t in jobs.values()}
            tasks = [t for t in db.pending_tasks() if t["id"] not in busy]
            if not tasks and not jobs:
                return
            if not tasks or turn.owner is not None or turn.BACK or len(jobs) >= MAX_PARKED:
                await asyncio.wait(jobs, timeout=1) if jobs else await asyncio.sleep(1)
                continue
            using = {t["account_id"] for t in jobs.values()}
            tasks = [t for t in tasks if t["account_id"] not in using]
            if not tasks:
                await asyncio.wait(jobs, timeout=1)
                continue
            if LAST:
                gap = _gap_after(LAST[0], tasks)
                NEXT_AT = LAST[1] + gap
                if (left := NEXT_AT - time.time()) > 0:
                    db.log(LAST[0]["id"], f"队列：下一条任务前随机等待 {gap} 秒")
                    await asyncio.sleep(left)
                LAST = None
                continue
            held = {a: why for a in {t["account_id"] for t in tasks} if (why := _held(a))}
            for t in tasks:  # T11：浏览器正被占着的账号先不发，每条只记一次
                if t["account_id"] in held and t["id"] not in held_logged:
                    held_logged.add(t["id"])
                    db.log(t["id"], f"队列：先跑其他账号。{held[t['account_id']]}")
            tasks = [t for t in tasks if t["account_id"] not in held]
            if not tasks:
                await asyncio.sleep(poll_sec)
                continue
            task, wait = dispatch.next_runnable(tasks, time.time())
            if task is None:
                head = tasks[0]
                if head["id"] not in waiting_logged:  # 每条只记一次，别刷屏
                    waiting_logged.add(head["id"])
                    db.log(head["id"], f"队列：同号间隔未到，约 {wait / 60:.1f} 分钟后可发（期间先跑其他账号）")
                await asyncio.sleep(max(1.0, min(wait, max_idle_wait)))
                continue
            await turn.take(task["id"])
            job = asyncio.create_task(run_task(task))
            jobs[job] = task
            while not job.done() and turn.owner == task["id"]:
                await asyncio.wait({job}, timeout=1)
            if job.done():
                turn.drop(task["id"])
            else:
                db.log(task["id"], "停下等你处理，页面留着，先做后面的账号")
                LAST = (task, time.time())
        except asyncio.CancelledError:
            raise
        except Exception:  # noqa: BLE001
            log.exception("队列循环异常，%s 秒后继续", poll_sec)
            await asyncio.sleep(poll_sec)
