"""本地服务：FastAPI + 静态 UI。默认 http://127.0.0.1:8770"""
from __future__ import annotations

import asyncio
import base64
import contextlib
import json
import logging
import os
import random
import re
import time
from pathlib import Path
from urllib.parse import urlparse
from typing import Literal

import uvicorn
from fastapi import FastAPI, HTTPException
from fastapi.responses import FileResponse, HTMLResponse
from fastapi.staticfiles import StaticFiles
from pydantic import BaseModel, Field

from . import (assetmeta, comment, comments, config, copytext, creator, db, direct, dispatch, dock, insights, media, monitor, notify, platforms, postfields, precheck, progress,
               publisher, qqbot, relocate, schedule, session, settings, transfer, verify, wecombot, works)

DESCR_MAX = 1000  # T3 实测：描述超过 1000 字页面报错、发表按钮置灰

_worker: asyncio.Task | None = None
_keepalive: asyncio.Task | None = None
# 登录任务状态：opening / waiting_scan（进行中）→ ok / expired / error: 原因（结束）
_login_jobs: dict[int, str] = {}
LOGIN_RUNNING = {"running", "opening", "waiting_scan", "reading_profile"}


def _login_running(aid: int) -> bool:
    return _login_jobs.get(aid) in LOGIN_RUNNING


# T11：手动「打开后台」的窗口。开着时队列和保鲜都跳过该账号（publisher.MANUAL_OPEN），不阻塞别的账号
_open_stops: dict[int, asyncio.Event] = {}
_open_tasks: dict[int, asyncio.Task] = {}
MAX_BACKENDS = 5   # 每个后台都是一个完整的浏览器，开太多电脑会卡
_open_jobs: dict[int, str] = {}  # opening / open → 结束后删除；出错留 "error: 原因"


def _account_occupied(aid: int) -> bool:
    return _login_running(aid) or aid in publisher.MANUAL_OPEN or _works_running(aid) or aid in _comment_accounts


# T16：「补发评论」正在跑的账号（开着该账号的浏览器）
_comment_accounts: set[int] = set()


# T13：作品同步任务。进行中 = opening / reading / 已读 N…；结束 = "ok: 摘要" / "error: 原因"。同一时间只跑一个账号
_works_jobs: dict[int, str] = {}


def _works_running(aid: int | None = None) -> bool:
    ids = [aid] if aid is not None else list(_works_jobs)
    return any(not _works_jobs.get(i, "ok").startswith(("ok", "error")) for i in ids)


# T14：「全部同步」：已登录的账号逐个同步作品，账号之间随机隔 20~60 秒（和保鲜一样，不并发）
_sync_all: asyncio.Task | None = None
_sync_all_state: dict = {}  # {done, total, current, skipped:[…], finished_at}
SYNC_ALL_GAP = (20, 60)

# T15：数据监控循环（设置里打开才干活）+ 通知循环
_monitor: asyncio.Task | None = None
_notifier: asyncio.Task | None = None
_auto: tuple[int, asyncio.Task] | None = None   # 自动同步正在跑的：账号、任务。用户要用这个软件时马上让开，见 _yield_auto
_works_auto: set[int] = set()     # 最近一次同步是自动的账号：界面不弹提示
_monitor_state: dict = {"current": "", "results": {}}  # results: 账号 → {at, result}
MONITOR_TICK = 60
MONITOR_FIRST = 40    # 刚打开软件先让用户用，过这么多秒再开始自动同步


_jobs: set[asyncio.Task] = set()   # 扫码、同步作品、补评论这些后台活；关软件时要一起停，不然浏览器会留着


def _spawn(coro) -> None:
    t = asyncio.create_task(coro)
    _jobs.add(t)
    t.add_done_callback(_jobs.discard)


async def _cancel(task: asyncio.Task | None) -> None:
    if task and not task.done():
        task.cancel()
        with contextlib.suppress(asyncio.CancelledError):
            await task


@contextlib.asynccontextmanager
async def lifespan(_app: FastAPI):
    """缺陷 #5：on_event 已废弃，改 lifespan。"""
    global _keepalive, _monitor, _notifier
    db.init_db()
    transfer.first_run()
    settings.apply()  # T15：界面里改过的运行参数
    if n := settings.seal_old():
        logging.getLogger("sph.server").info("把 %s 个旧的明文密钥换成加密的了", n)
    await wecombot.sync(settings.bots())
    # 上次异常退出：账号可能卡在 busy、任务可能卡在中间状态，启动时复位（本进程刚起，不可能有任务在跑）
    db.execute("UPDATE accounts SET status='idle' WHERE status='busy'")
    db.execute("UPDATE comments SET reply_state='unsure', reply_error='软件关了，不确定发出去没有，请到平台看一眼' WHERE reply_state='sending'")
    n = db.recover_interrupted()
    if n:
        logging.getLogger("sph.server").warning("复位了 %s 条上次中断的任务", n)
    db.fix_hidden_snapshots()
    db.backfill_snapshots()  # T14：老数据补一行当天快照
    _spawn(direct.nic())   # 先查好真实网卡，第一次开平台页面就不用等
    _keepalive = asyncio.create_task(session.keepalive_loop(skip=_account_occupied))
    _monitor = asyncio.create_task(_monitor_loop())
    _notifier = asyncio.create_task(notify.notify_loop())
    try:
        yield
    finally:
        for stop in list(_open_stops.values()):   # 开着的后台先好好关掉，登录资料才写得完
            stop.set()
        for t in list(_jobs):
            t.cancel()
        if left := [t for t in (*_open_tasks.values(), *_jobs) if not t.done()]:
            await asyncio.wait(left, timeout=12)
        await _cancel(_worker)
        await _cancel(_keepalive)
        await _cancel(_sync_all)
        await _cancel(_monitor)
        await _cancel(_notifier)
        await wecombot.sync([])


app = FastAPI(title=config.APP_TITLE, version=config.VERSION, lifespan=lifespan)


@app.middleware("http")
async def _no_stale_ui(request, call_next):
    """缺陷 #17：静态文件原来不带 Cache-Control，浏览器/WebView 按启发式缓存，升级后会拿旧 app.js 配新页面。
    改成每次回源校验（no-cache，没改动时仍是 304，不费流量）。"""
    resp = await call_next(request)
    if request.url.path == "/" or request.url.path.startswith("/static/"):
        resp.headers["Cache-Control"] = "no-cache"
    return resp


# ---------------- 模型 ----------------
class GroupIn(BaseModel):
    name: str


class AccountIn(BaseModel):
    nickname: str
    platform: str = platforms.SPH
    group_id: int | None = None


class AccountEditIn(BaseModel):
    """T11：只改传了的字段（group_id / proxy_id 传 null = 未分组 / 直连）。"""
    nickname: str | None = None
    group_id: int | None = None
    proxy_id: int | None = None
    note: str | None = None


class ProxyIn(BaseModel):
    label: str
    server: str
    username: str = ""
    password: str = ""


NOTE_MAX = 200
_PROXY_RE = re.compile(r"^(http|https|socks5)://[A-Za-z0-9.\-]+:\d{1,5}$")


class ImportIn(BaseModel):
    paths: list[str]


class PublishIn(BaseModel):
    account_ids: list[int]
    asset_ids: list[int] = []        # T7：多选素材
    asset_id: int | None = None      # 旧接口：单个素材，仍然接受
    mode: str = "all"                # T7：all | one_to_one | even（见 dispatch.MODES）
    gap_min: int | None = None       # T7：账号间隔（秒），空 = config 默认
    gap_max: int | None = None
    same_gap: int | None = None      # T7：同号间隔（秒），空 = 10 分钟
    preview: bool = False            # T7：只返回计划，不建任务
    descr: str = ""                  # T7：可含 {标题}，按素材替换
    topics: str = ""
    location: str = ""
    original: int = 0
    publish_at: str = ""             # 定时起点（北京时间）；同账号后面的条按同号间隔顺延
    short_title: str = ""            # T8：短标题 6~16 字，空=不填
    collection: str = ""             # T8：已有合集名，空=不加
    activity: str = ""               # T8：活动名（或「发起者 · 活动名」），空=不参与
    as_draft: bool = False           # T8：只存草稿不发表（不能和定时同用）
    use_sidecar: bool = False        # T9：素材同目录同名 .txt/.md 当描述（找不到就用表单描述）
    topics_from_descr: bool = False  # T9：把描述里的 #话题 摘出来放进话题
    descr_pick: str = "order"        # T9：描述框用单独一行 --- 分多条时怎么分配：order | random
    descr_seed: int | None = None    # T9：random 的种子；预览和确认排队要传同一个，结果才一致
    overrides: dict[int, "AccountOverride"] = {}  # T12：按账号单独设置，键 = 账号 id
    cover: str = ""                  # T12：通用封面图片路径（jpg/png），空 = 平台默认首帧；同名图片优先
    comment: str = ""                # T16：发表后追加的首条评论（可含 {标题}），空 = 不评论；不能和只存草稿同用
    title: str = ""                  # 抖音 / 快手 / 小红书的标题（可含 {标题}），空 = 素材标题
    ai: bool = False                 # 四个平台都有：勾「AI 生成」声明
    fit: bool = False                # 同上三个平台：上传前适配竖屏画面（横的补虚化边，不裁切）
    plat_opts: dict[str, "PlatOpts"] = {}   # 按平台单独设 ai / fit，键 = 平台代号；没写的平台用上面两个
    again: list[str] = []            # 同一账号同一视频发过或在排，用户仍勾了要发的：「账号id:素材id」
    auto: bool = False               # 用户在预览页点了「确认」：抖音 / 快手填全后自动点发布。没带就停下等用户点


class AccountOverride(BaseModel):
    """T12：某个账号单独用的描述 / 话题。空串 = 不覆盖（用通用设置）。描述支持 {标题}；优先级最高（高于同名文本和多条轮换）。"""
    descr: str = ""
    topics: str = ""
    comment: str = ""  # T16


class PlatOpts(BaseModel):
    ai: bool = False
    fit: bool = False
    title: str | None = None         # 这个平台单独的文案版本（可含 {标题}）；没给 = 用通用文案自动改。视频号的 title 是短标题
    descr: str | None = None
    topics: str | None = None


class DraftIn(BaseModel):
    name: str
    payload: dict
    id: int | None = None


PublishIn.model_rebuild()


# ---------------- 状态聚合 ----------------
@app.get("/api/state")
async def state() -> dict:
    # Cookie 文件没了 → 立刻标「需重扫」，不用等保鲜任务
    session.reconcile_cookie_state(skip=_account_occupied)
    accounts = db.list_accounts()
    for a in accounts:
        a["login_job"] = _login_jobs.get(a["id"], "idle")
        a["open_job"] = _open_jobs.get(a["id"], "")
        a["backend"] = session.backend_info(a["id"])
        a["works_job"] = _works_jobs.get(a["id"], "")
        a["works_auto"] = a["id"] in _works_auto
    assets = db.list_assets()
    for s in assets:
        s["missing"] = not os.path.isfile(s["path"])
    tasks = db.list_tasks(120)
    on = _worker is not None and not _worker.done()
    waiting = publisher.why_waiting(tasks, on)
    for t in tasks:
        t["live"] = publisher.live(t["id"])
        t["waiting"] = waiting.get(t["id"], "")
        t["running"] = t["id"] in publisher.RUNNING
        t["progress"] = progress.get(t)
        t["fail"] = progress.explain(t)
    return {
        "platforms": platforms.public(),
        "groups": db.list_groups(),
        "proxies": db.list_proxies(),
        "accounts": accounts,
        "assets": assets,
        "tasks": tasks,
        "worker": on,
        "next_at": publisher.next_at(on),
        "sync_all": {**_sync_all_state, "running": _sync_all_running()} if _sync_all_state else None,
        "unread": db.q1("SELECT COUNT(*) n FROM events WHERE read=0")["n"],
        "comments_unread": db.q1("SELECT COUNT(*) n FROM comments WHERE mine=0 AND seen=0")["n"],
        "monitor": {"on": bool(settings.get_all()["monitor_on"]), "current": _monitor_state["current"]},
    }


# ---------------- 环境（T5 首启引导） ----------------
@app.get("/api/env")
async def env() -> dict:
    chrome = config.find_chrome()
    return {
        "app": config.APP_NAME,
        "title": config.APP_TITLE,
        "version": config.VERSION,
        "frozen": bool(config.FROZEN),
        "data_dir": str(config.DATA),
        "data_move": {k: v for k, v in config.read_location().items() if k in ("move_to", "error", "backup")},
        "selectors": str(config.SELECTORS_PATH),
        "chrome": chrome,
        "chrome_ok": chrome is not None,
        "beijing_now": schedule.fmt(schedule.beijing_now()),
        "login_ttl_hours": config.LOGIN_TTL_HOURS,
    }


@app.post("/api/open-data-dir")
async def open_data_dir() -> dict:
    config.DATA.mkdir(parents=True, exist_ok=True)
    try:
        os.startfile(str(config.DATA))  # noqa: S606  仅本机 127.0.0.1
    except OSError as e:
        raise HTTPException(500, f"打不开数据目录：{e}") from e
    return {"ok": True, "path": str(config.DATA)}


class DirIn(BaseModel):
    path: str


@app.post("/api/data-dir")
async def move_data(b: DirIn) -> dict:
    """只登记要搬去哪；下次启动、后台服务起来之前才搬（relocate.py）。"""
    try:
        return {"to": str(await asyncio.to_thread(relocate.ask_move, b.path))}
    except relocate.MoveError as e:
        raise HTTPException(400, str(e)) from e
    except OSError as e:
        raise HTTPException(500, f"位置没有存上：{e}") from e


@app.delete("/api/data-dir")
async def cancel_move() -> dict:
    relocate.cancel()
    return {"ok": True}


@app.post("/api/transfer/export")
async def export_data(b: DirIn) -> dict:
    try:
        return await asyncio.to_thread(transfer.export, b.path)
    except transfer.TransferError as e:
        raise HTTPException(400, str(e)) from e
    except OSError as e:
        raise HTTPException(500, f"没有导出成功：{e}") from e


@app.post("/api/transfer/import")
async def import_data(b: DirIn) -> dict:
    """导进空的软件。不碰队列：没发完的任务导入后都是已取消。"""
    try:
        return await asyncio.to_thread(transfer.load, b.path)
    except transfer.TransferError as e:
        raise HTTPException(400, str(e)) from e


on_focus = None   # run.py 填：把软件窗口拿到最前面


@app.post("/api/focus")
async def focus() -> dict:
    if on_focus is None:
        raise HTTPException(409, "没有窗口")
    await asyncio.to_thread(on_focus)
    return {"ok": True}


# ---------------- 分组 / 账号 ----------------
NAME_MAX = 40


def _name(s: str | None, what: str) -> str:
    s = " ".join((s or "").split())   # 换行、连续空格会把列表撑乱
    if not s:
        raise HTTPException(400, f"{what}不能为空")
    if len(s) > NAME_MAX:
        raise HTTPException(400, f"{what}最多 {NAME_MAX} 字")
    return s


@app.post("/api/groups")
async def add_group(g: GroupIn) -> dict:
    name = _name(g.name, "分组名")
    if db.q1("SELECT id FROM groups WHERE name=?", (name,)):
        raise HTTPException(409, f"已经有「{name}」这个分组了")
    return {"id": db.add_group(name)}


@app.patch("/api/groups/{gid}")
async def edit_group(gid: int, g: GroupIn) -> dict:
    if not db.q1("SELECT id FROM groups WHERE id=?", (gid,)):
        raise HTTPException(404, "分组不存在")
    name = _name(g.name, "分组名")
    if not db.rename_group(gid, name):
        raise HTTPException(409, f"已经有「{name}」这个分组了")
    return {"ok": True}


@app.delete("/api/groups/{gid}")
async def del_group(gid: int) -> dict:
    return {"ok": bool(db.del_group(gid)), "hint": "分组已删除，里面的账号变成未分组"}


@app.post("/api/accounts")
async def add_account(a: AccountIn) -> dict:
    if a.platform not in platforms.PLATFORMS:
        raise HTTPException(400, "不支持这个平台")
    p = platforms.get(a.platform)
    if a.group_id is not None and not db.q1("SELECT id FROM groups WHERE id=?", (a.group_id,)):
        raise HTTPException(400, "分组不存在")
    aid = db.add_account(_name(a.nickname.strip() or f"{p.name}账号", "账号名称"), a.group_id, platform=a.platform)
    return {"id": aid}


@app.delete("/api/accounts/{aid}")
async def del_account(aid: int) -> dict:
    """删账号：任务、日志、作品和统计一起删，登录资料移到数据目录的「已删除的账号」里，不直接抹掉。"""
    acc = db.get_account(aid)
    if not acc:
        raise HTTPException(404, "账号不存在")
    await _yield_auto()
    if _account_occupied(aid) or acc["status"] == "busy" or session.profile_in_use(acc):
        raise HTTPException(409, "这个账号的窗口开着或正在执行任务，等它结束再删")
    src = Path(acc["profile_dir"])
    if src.is_dir():
        trash = config.DATA / "已删除的账号"
        trash.mkdir(parents=True, exist_ok=True)
        try:
            src.rename(trash / f"{src.name}_{schedule.beijing_now():%Y%m%d_%H%M%S}")
        except OSError as e:
            raise HTTPException(409, "登录资料正被别的程序占用，关掉这个账号的浏览器窗口再删") from e
    db.del_account(aid)
    for d in (_login_jobs, _open_jobs, _works_jobs):
        d.pop(aid, None)
    return {"ok": True}


@app.post("/api/accounts/{aid}/login")
async def login_account(aid: int) -> dict:
    acc = db.get_account(aid)
    if not acc:
        raise HTTPException(404, "账号不存在")
    if _login_running(aid):
        return {"state": _login_jobs[aid], "hint": "扫码窗口已经打开，请在那个窗口里扫码"}
    await _yield_auto()
    if _login_running(aid):
        return {"state": _login_jobs[aid], "hint": "扫码窗口已经打开，请在那个窗口里扫码"}
    if aid in publisher.MANUAL_OPEN:
        raise HTTPException(409, "该账号的后台窗口正开着，在那个窗口里扫码即可，或先关掉它")
    if acc["status"] == "busy" or session.profile_in_use(acc):
        raise HTTPException(409, "该账号正在发布或检查中，等它结束再扫码")

    def _set(s: str) -> None:
        _login_jobs[aid] = s

    async def _job() -> None:
        try:
            ok = await session.ensure_login(acc, on_state=_set)
            _set("ok" if ok else "expired")
        except (session.ProfileBusyError, session.LoginAborted) as e:
            logging.getLogger("sph.server").warning("扫码没有完成 账号=%s：%s", aid, e)
            _set(f"error: {e}")
        except Exception as e:  # noqa: BLE001
            logging.getLogger("sph.server").exception("扫码登录异常 账号=%s", aid)
            _set(f"error: {type(e).__name__}: {e}")

    _set("opening")
    _spawn(_job())
    return {"state": "opening", "hint": f"已弹出浏览器，请用手机{'微信' if acc['platform'] == platforms.SPH else platforms.of(acc).name + ' App '}扫码"}


@app.get("/api/accounts/{aid}/login")
async def login_state(aid: int) -> dict:
    return {"state": _login_jobs.get(aid, "idle"), "account": db.get_account(aid)}


# ---------------- T11：编辑账号 / 打开后台 / 代理 ----------------
@app.patch("/api/accounts/{aid}")
async def edit_account(aid: int, a: AccountEditIn) -> dict:
    if not db.get_account(aid):
        raise HTTPException(404, "账号不存在")
    fields = {k: getattr(a, k) for k in a.model_fields_set}
    if "nickname" in fields:
        fields["nickname"] = _name(fields["nickname"], "账号名称")
    if "note" in fields:
        fields["note"] = (fields["note"] or "").strip()
        if len(fields["note"]) > NOTE_MAX:
            raise HTTPException(400, f"备注最多 {NOTE_MAX} 字")
    if fields.get("group_id") is not None and not db.q1("SELECT id FROM groups WHERE id=?", (fields["group_id"],)):
        raise HTTPException(400, "分组不存在")
    if fields.get("proxy_id") is not None and not db.q1("SELECT id FROM proxies WHERE id=?", (fields["proxy_id"],)):
        raise HTTPException(400, "代理不存在")
    db.update_account(aid, fields)
    hint = "代理下次打开浏览器时生效" if "proxy_id" in fields else ""
    return {"ok": True, "changed": sorted(fields), "hint": hint}


@app.post("/api/accounts/{aid}/open")
async def open_backend(aid: int) -> dict:
    """用该账号自己的登录打开平台后台，给人手动操作；关掉为止。顺便刷新登录态和资料。"""
    acc = db.get_account(aid)
    if not acc:
        raise HTTPException(404, "账号不存在")
    if aid in publisher.MANUAL_OPEN:
        return {"state": _open_jobs.get(aid, "open"), "hint": ""}
    if _auto and _auto[0] == aid:
        await _yield_auto()
        if aid in publisher.MANUAL_OPEN:      # 等的时候又点了一次
            return {"state": _open_jobs.get(aid, "open"), "hint": ""}
    if len(_open_stops) >= MAX_BACKENDS:
        raise HTTPException(409, f"已经开了 {MAX_BACKENDS} 个账号的后台，先关掉一个标签页")
    if _login_running(aid):
        raise HTTPException(409, "正在扫码，扫码窗口就是后台，直接用那个窗口")
    if acc["status"] == "busy" or session.profile_in_use(acc):
        raise HTTPException(409, "该账号正在发布或检查中，等它结束再打开")
    stop = asyncio.Event()
    _open_stops[aid] = stop
    publisher.MANUAL_OPEN.add(aid)
    _open_jobs[aid] = "opening"

    def _set(s: str) -> None:
        _open_jobs[aid] = s

    async def _job() -> None:
        try:
            await session.open_backend(acc, stop, on_state=_set)
            _open_jobs.pop(aid, None)
        except session.ProfileBusyError as e:
            _set(f"error: {e}")
        except Exception as e:  # noqa: BLE001
            logging.getLogger("sph.server").exception("打开后台异常 账号=%s", aid)
            _set(f"error: {type(e).__name__}: {e}")
        finally:
            publisher.MANUAL_OPEN.discard(aid)
            session.BACKENDS.pop(aid, None)
            dock.drop(aid)
            _open_stops.pop(aid, None)

    _open_tasks[aid] = asyncio.create_task(_job())
    return {"state": "opening", "hint": ""}


class NavIn(BaseModel):
    act: Literal["back", "forward", "reload", "home"]


@app.post("/api/accounts/{aid}/nav")
async def backend_nav(aid: int, b: NavIn) -> dict:
    try:
        await session.backend_nav(aid, b.act)
    except session.LoginAborted as e:
        raise HTTPException(409, str(e)) from e
    return {"ok": True}


@app.post("/api/accounts/{aid}/works/sync")
async def sync_works(aid: int) -> dict:
    """T13：最小化打开该账号的视频号助手，读作品列表入库（只读）。后台跑，进度看 /api/state 的 works_job。"""
    acc = db.get_account(aid)
    if not acc:
        raise HTTPException(404, "账号不存在")
    await _yield_auto()
    if _works_running(aid):
        return {"state": _works_jobs[aid], "hint": "正在同步这个账号"}
    if _sync_all_running():
        raise HTTPException(409, "正在同步作品，等它结束，或先点「停止」")
    if _works_running():
        raise HTTPException(409, "另一个账号正在同步作品，等它结束再同步（不同时开多个浏览器）")
    reason = _sync_block_reason(acc)
    if reason:
        raise HTTPException(400 if reason.startswith("未登录") else 409, reason)
    _works_jobs[aid] = "opening"
    _works_auto.discard(aid)
    _spawn(_run_sync(acc))
    return {"state": "opening", "hint": "正在后台打开作品管理页读列表（窗口最小化），约半分钟"}


def _sync_block_reason(acc: dict) -> str:
    """该账号现在不能同步的原因；空串 = 可以。"""
    aid = acc["id"]
    if "works" not in platforms.of(acc).supports:
        return f"{platforms.of(acc).name}暂不支持同步作品"
    if _login_running(aid) or aid in publisher.MANUAL_OPEN:
        return "该账号的扫码 / 后台窗口开着，到「账号管理」关掉它的标签页再同步"
    if acc["status"] == "busy" or session.profile_in_use(acc) or publisher.RUNNING:
        return "队列正在发布，等这条发完再同步（不同时开多个浏览器）"
    if acc["login_state"] != "ok":
        return "未登录，请先扫码"
    return ""


async def _run_sync(acc: dict) -> str:
    """跑一个账号的作品同步，结果写进 _works_jobs[aid]（ok: … / error: …）并返回。"""
    aid = acc["id"]

    def _set(s: str) -> None:
        _works_jobs[aid] = s

    try:
        s = settings.get_all()
        read = (lambda page, say: comments.read(page, acc, say)) if s["comments_on"] and comments.supported(acc) else None
        r = await works.sync_account(acc, report=_set, after=read)
        msg = f"读到 {r['fetched']} 条，新增 {r['new']}" + (f"，{r['gone']} 条已不在平台" if r["gone"] else "") + (f"，新评论 {r['comments']} 条" if r.get("comments") else "")
        _set(f"ok: {msg}" + (f"（{r['note']}）" if r["note"] else ""))
        try:  # T15：手动 / 全部 / 监控同步之后都按规则检查；规则出错不影响同步结果
            verify.alert_review(aid, r.get("bad") or [])
            verify.after_sync(aid, r["complete"])
            monitor.check_rules(aid, s)
        except Exception:  # noqa: BLE001
            logging.getLogger("sph.server").exception("规则检查异常 账号=%s", aid)
    except asyncio.CancelledError:
        _set("error: 已停止")
        raise
    except (works.SyncError, session.ProfileBusyError) as e:
        logging.getLogger("sph.server").warning("作品同步没成 账号=%s：%s", aid, e)
        _set(f"error: {e}")
    except Exception as e:  # noqa: BLE001
        logging.getLogger("sph.server").exception("作品同步异常 账号=%s", aid)
        _set(f"error: {type(e).__name__}: {e}")
    return _works_jobs[aid]


def _sync_all_running() -> bool:
    return _sync_all is not None and not _sync_all.done()


async def _sync_all_loop(ids: list[int]) -> None:
    st = _sync_all_state
    for n, aid in enumerate(ids):
        acc = db.get_account(aid)
        name = acc["nickname"] if acc else f"#{aid}"
        st.update(done=n, current=name)
        if n and any(r["ok"] for r in st["results"]):  # 账号之间随机间隔（上一个真的开过浏览器才等）
            before = [db.get_account(i) for i in ids[:n]]     # 前面开过同一个平台的才隔久一点
            same = acc and any(b and platforms.of(b).code == platforms.of(acc).code for b in before)
            gap = random.randint(*(SYNC_ALL_GAP if same else publisher.OTHER_GAP))
            st["current"] = f"{name}（{gap} 秒后开始）"
            await asyncio.sleep(gap)
            st["current"] = name
            acc = db.get_account(aid)  # 等待期间可能被删 / 掉线
        reason = "账号已删除" if not acc else _sync_block_reason(acc)
        if reason:
            st["results"].append({"nickname": name, "ok": False, "result": f"跳过：{reason}"})
            continue
        _works_jobs[aid] = "opening"
        _works_auto.discard(aid)
        res = await _run_sync(acc)
        st["results"].append({"nickname": name, "ok": res.startswith("ok"), "result": res})
    st.update(done=len(ids), current="", finished_at=schedule.fmt(schedule.beijing_now()))


class SyncAllIn(BaseModel):
    ids: list[int] | None = None     # 只同步这些账号（作品管理里点的分组）；空 = 全部


@app.post("/api/works/sync-all")
async def sync_all(only: SyncAllIn | None = None) -> dict:
    """T14：已登录的账号逐个同步作品（每天点一次，数据统计页才有每天的变化）。"""
    global _sync_all
    if _sync_all_running():
        return {"state": _sync_all_state, "hint": "正在同步作品"}
    await _yield_auto()
    if _works_running():
        raise HTTPException(409, "有账号正在同步作品，等它结束")
    ids = [a["id"] for a in db.list_accounts() if a["login_state"] == "ok" and "works" in platforms.of(a).supports
           and (only is None or only.ids is None or a["id"] in only.ids)]
    if not ids:
        raise HTTPException(400, "没有已登录、能同步作品的账号")
    _sync_all_state.clear()
    _sync_all_state.update(done=0, total=len(ids), current="", results=[], finished_at="")
    _sync_all = asyncio.create_task(_sync_all_loop(ids))
    return {"state": _sync_all_state, "hint": f"开始逐个同步 {len(ids)} 个账号，中间会随机隔一会"}


@app.post("/api/works/sync-all/stop")
async def sync_all_stop() -> dict:
    if not _sync_all_running():
        return {"ok": True, "hint": "没有在同步作品"}
    await _cancel(_sync_all)
    _sync_all_state.update(current="", finished_at=schedule.fmt(schedule.beijing_now()), stopped=True)
    return {"ok": True, "hint": "已停止；已同步的账号数据保留"}


# ---------------- T15：数据监控 / 提醒 / 设置 ----------------
async def _yield_auto() -> None:
    """用户要扫码、看后台、发布、手动同步了：自动同步马上停下，等它的浏览器关掉。它没做完，过后会自己补。"""
    if _auto and not _auto[1].done():
        aid, job = _auto
        job.cancel()
        await asyncio.wait({job}, timeout=20)
        _works_jobs.pop(aid, None)
        monitor.forget(aid)


def _worker_on() -> bool:
    return _worker is not None and not _worker.done()


def _monitor_skip_reason() -> str:
    if publisher.RUNNING or _worker_on():
        return "队列正在发布"
    if _sync_all_running():
        return "正在同步作品"
    if _works_running():
        return "有账号正在同步作品"
    return ""


async def _monitor_tick(s: dict, sleep=asyncio.sleep) -> int | None:
    """监控一轮：挑一个到点的已登录账号同步。返回同步了的账号 id（没有 = None）。
    失败路径：页面打不开 / 掉登录 / 改版读不到 → _run_sync 记 error，mark_tried 让它等满一个间隔再试；
    掉登录由 works.sync_account 置 expired → 触发「账号掉线」提醒。"""
    if _monitor_skip_reason():
        return None
    global _auto
    ids = [a["id"] for a in db.list_accounts() if a["login_state"] == "ok" and "works" in platforms.of(a).supports
           and not _account_occupied(a["id"]) and (s["monitor_on"] or verify.unsure(a["id"]))]   # 自动同步关着，也要查清楚发没发出去
    aid = monitor.pick_due(ids, s)
    if aid is None:
        return None
    acc = db.get_account(aid)
    if not acc or _sync_block_reason(acc):
        monitor.mark_tried(aid)
        return None
    _monitor_state["current"] = acc["nickname"]
    _works_jobs[aid] = "opening"
    monitor.mark_tried(aid)
    _works_auto.add(aid)
    job = asyncio.create_task(_run_sync(acc))
    _auto = (aid, job)
    try:
        await asyncio.wait({job})
    finally:
        _monitor_state["current"] = ""
        await _cancel(job)
    if job.cancelled():      # 让给用户了
        return None
    res = job.result()
    monitor.mark_result(aid, not res.startswith("error"))
    _monitor_state["results"][aid] = {"at": schedule.fmt(schedule.beijing_now()), "result": res}
    await sleep(random.randint(*SYNC_ALL_GAP))  # 下一个账号前随机等一会，不连着开浏览器
    return aid


async def _monitor_loop() -> None:
    log = logging.getLogger("sph.monitor")
    await asyncio.sleep(MONITOR_FIRST)
    while True:
        try:
            s = settings.get_all()
            if day := insights.daily_due(s):
                if not db.q1("SELECT 1 x FROM events WHERE dedupe=?", (f"daily:{day}",)):
                    db.add_event("daily", **insights.daily_report(day), dedupe=f"daily:{day}")
            await _monitor_tick(s)
        except asyncio.CancelledError:
            raise
        except Exception:  # noqa: BLE001
            log.exception("监控循环异常")
        await asyncio.sleep(MONITOR_TICK)


@app.get("/api/monitor/status")
async def monitor_status() -> dict:
    s = settings.get_all()
    can = {a["id"]: "works" in platforms.of(a).supports for a in db.list_accounts()}
    rows = monitor.account_rows(s)
    for r in rows:
        r["supported"] = can.get(r["id"], False)
        last = _monitor_state["results"].get(r["id"])
        r["last_result"] = last["result"] if last else _works_jobs.get(r["id"], "")
        r["occupied"] = _account_occupied(r["id"])
    return {"on": bool(s["monitor_on"]), "current": _monitor_state["current"], "skip": _monitor_skip_reason(),
            "accounts": rows, "range": [s["monitor_min"], s["monitor_max"]], "fresh": [s["fresh_hours"], s["fresh_min"], s["fresh_max"]]}


def _ids(one: int | None, many: str | None):
    """account_ids=1,2,3（空串 = 一个都没有）优先；没传就看 account_id；都没有 = 全部。"""
    if many is None:
        return one
    try:
        return [int(x) for x in many.split(",") if x.strip()]
    except ValueError as e:
        raise HTTPException(400, "账号 id 不对") from e


@app.get("/api/monitor/flows")
async def monitor_flows(account_id: int | None = None, account_ids: str | None = None, sort: str = "rate", limit: int = 200) -> dict:
    if sort not in ("rate", "gain", "views", "time", "likes", "comments"):
        raise HTTPException(400, "排序只能是 rate / gain / views / time / likes / comments")
    rows = [r for r in db.work_flows(_ids(account_id, account_ids)) if r["state"] == "published"]
    key = {"rate": lambda r: (r["rate"] is not None, r["rate"] or 0), "gain": lambda r: (r["gain"] is not None, r["gain"] or 0),
           **{m: lambda r, m=m: (r["gains"][m] is not None, r["gains"][m] or 0, r[m]) for m in ("likes", "comments")}, "views": lambda r: r["views"], "time": lambda r: r["publish_at"] or ""}[sort]
    rows.sort(key=key, reverse=True)
    total = {}
    for m in db.FLOW_METRICS:   # 合计：平台不给这个数字的账号不算；一个能比的都没有 = None
        ok = [r for r in rows if m not in platforms.of(db.get_account(r["account_id"]) or {}).no_counts]
        got = [r["gains"][m] for r in ok if r["gains"][m] is not None]
        total[m] = {"now": sum(r[m] for r in ok) if ok else None, "gain": sum(got) if got else None}
    return {"works": rows[:max(1, min(limit, 500))], "total": total}


@app.get("/api/events")
async def events(limit: int = 100, unread: bool = False) -> dict:
    return {"events": db.list_events(max(1, min(limit, 500)), unread)}


class ReadIn(BaseModel):
    ids: list[int] = []
    all: bool = False


@app.post("/api/events/read")
async def events_read(r: ReadIn) -> dict:
    if r.all:
        n = db.execute("UPDATE events SET read=1 WHERE read=0")
    elif r.ids:
        n = db.execute(f"UPDATE events SET read=1 WHERE id IN ({','.join('?' * len(r.ids))})", r.ids)
    else:
        raise HTTPException(400, "没有要标记的提醒")
    return {"ok": True, "n": n}


@app.get("/api/settings")
async def get_settings() -> dict:
    pub = settings.public()
    for b in pub["webhooks"]:
        b["link"] = wecombot.info(b.get("id") or "")
    return {"settings": pub, "defaults": settings.defaults(), "ranges": settings.RANGES,
            "webhook_kinds": settings.BOT_NAMES, "max_webhooks": settings.MAX_WEBHOOKS}


class UiIn(BaseModel):
    """界面上记住的选择：明暗、上次看的分组和平台。"""
    theme: Literal["light", "dark", "system"] | None = None
    scopeGroup: str | None = Field(None, max_length=20)
    scopePlat: str | None = Field(None, max_length=20)


@app.put("/api/ui")
async def put_ui(u: UiIn) -> dict:
    db.put_settings({"ui": {**(db.get_settings().get("ui") or {}), **u.model_dump(exclude_none=True)}})
    return {"ok": True}


@app.put("/api/settings")
async def put_settings(changes: dict) -> dict:
    errs = settings.save(changes)
    if errs:
        raise HTTPException(400, "；".join(errs))
    return {"ok": True, "settings": settings.public(),
            "hint": "已保存" + ("；保鲜间隔要重启软件才生效" if "keepalive_hours" in changes else "")}


@app.post("/api/notify/test")
async def notify_test() -> dict:
    """用户点「发一条测试」：按当前设置发到所有已开的渠道（不写提醒记录）。"""
    s = settings.get_all()
    if not s["toast_on"] and not s["webhooks"]:
        raise HTTPException(400, "Windows 通知和机器人都没开，没有可测试的渠道")
    note = await notify.dispatch({"kind": "test", "title": "测试通知", "body": "能看到这条，说明通知设置正常。"}, s)
    return {"ok": "✗" not in note, "note": note}


# ---------------- 机器人：飞书 / 企业微信 / QQ / 钉钉 ----------------
class BotIn(BaseModel):
    id: str = ""
    kind: str = ""
    name: str = ""
    url: str = ""
    secret: str = ""
    clear_secret: bool = False
    app_id: str = ""
    target: str = "group"
    openid: str = ""
    on: bool = True


@app.post("/api/bots")
async def save_bot(b: BotIn) -> dict:
    h, err = settings.save_bot(b.model_dump())
    if err:
        raise HTTPException(400, err)
    await wecombot.sync(settings.bots())
    return {"ok": True, "bot": settings.public_bot(h)}


@app.delete("/api/bots/{bid}")
async def del_bot(bid: str) -> dict:
    ok = settings.del_bot(bid)
    await wecombot.sync(settings.bots())
    return {"ok": ok}


@app.post("/api/bots/{bid}/test")
async def test_bot(bid: str) -> dict:
    """用户点「发测试消息」：只发给这一个机器人。"""
    h = settings.get_bot(bid)
    if not h:
        raise HTTPException(404, "这个机器人已经删掉了")
    err = await notify.send_webhook(h, "测试消息：能看到这条，说明机器人接好了。")
    logging.getLogger("sph.notify").info("机器人测试 %s → %s", settings.BOT_NAMES[h["kind"]], err or "成功")
    return {"ok": not err, "error": err}


@app.post("/api/bots/{bid}/listen")
async def listen_bot(bid: str) -> dict:
    """等用户在群里 @ 机器人（或私聊它）一句。QQ：拿到会话 ID 就保存；企业微信：先返回是谁发的，用户确认后再绑定。"""
    h = settings.get_bot(bid)
    if not h or h["kind"] not in ("qq", "wecom_ai"):
        raise HTTPException(404, "这个机器人已经删掉了")
    if h["kind"] == "wecom_ai":
        try:
            c = await wecombot.listen(h)
        except wecombot.BotError as e:
            raise HTTPException(409, str(e)) from e
        return {"ok": True, "confirm": {k: c[k] for k in ("target", "who", "said")}}
    try:
        openid = await qqbot.wait_openid(h)
    except qqbot.QQError as e:
        raise HTTPException(409, str(e)) from e
    _, err = settings.save_bot({**h, "secret": "", "openid": openid})
    if err:
        raise HTTPException(400, err)
    return {"ok": True}


@app.post("/api/bots/{bid}/bind")
async def bind_bot(bid: str) -> dict:
    """企业微信智能机器人：用户确认刚才那句话是自己发的，以后就发到那个会话。"""
    h = settings.get_bot(bid)
    if not h or h["kind"] != "wecom_ai":
        raise HTTPException(404, "这个机器人已经删掉了")
    try:
        c = wecombot.candidate(h)
    except wecombot.BotError as e:
        raise HTTPException(409, str(e)) from e
    settings.bind_bot(bid, c["openid"], c["target"])
    return {"ok": True}


@app.post("/api/bots/{bid}/reconnect")
async def reconnect_bot(bid: str) -> dict:
    h = settings.get_bot(bid)
    if not h or h["kind"] != "wecom_ai":
        raise HTTPException(404, "这个机器人已经删掉了")
    try:
        wecombot.again(h)
    except wecombot.BotError as e:
        raise HTTPException(409, str(e)) from e
    return {"ok": True}


@app.post("/api/tasks/{tid}/comment")
async def comment_again(tid: int) -> dict:
    """T16：补发首条评论（发表时评论失败，或定时作品到点后）。后台最小化开该账号的浏览器做一次。"""
    t = db.get_task(tid)
    if not t:
        raise HTTPException(404, "任务不存在")
    if t["state"] != "done" or t["as_draft"]:
        raise HTTPException(400, "这条任务还没发表（或只存了草稿），不能评论")
    if not (t["comment"] or "").strip():
        raise HTTPException(400, "这条任务没填首条评论")
    if t["comment_state"] == "done":
        raise HTTPException(409, "已经评论过了")
    if t["comment_state"] == "running" or t["account_id"] in _comment_accounts:
        return {"state": "running", "hint": "正在评论"}
    when = schedule.parse(t["publish_at"] or "") if t["publish_at"] else None
    if when and when > schedule.beijing_now():
        raise HTTPException(400, f"定时作品 {t['publish_at']}（北京时间）才发出，到点后再补发")
    acc = db.get_account(t["account_id"])
    if not acc:
        raise HTTPException(404, "账号不存在")
    await _yield_auto()
    if _works_running() or _sync_all_running():
        raise HTTPException(409, "有账号正在同步作品，等它结束（不同时开多个浏览器）")
    reason = _sync_block_reason(acc)
    if reason:
        raise HTTPException(400 if reason.startswith("未登录") else 409, reason)
    _comment_accounts.add(acc["id"])
    db.set_comment_state(tid, "running")

    async def _job() -> None:
        try:
            await comment.comment_later(dict(t), acc)
        except Exception as e:  # noqa: BLE001  打不开浏览器 / profile 被占用等
            db.set_comment_state(tid, "failed", f"{type(e).__name__}: {e}")
            db.log(tid, f"补发评论异常：{type(e).__name__}: {e}", "error")
        finally:
            _comment_accounts.discard(acc["id"])

    _spawn(_job())
    return {"state": "running", "hint": "正在后台打开视频号助手补发评论（窗口最小化），结果看任务日志"}


@app.get("/api/stats/overview")
async def stats_overview(days: int = 30, account_id: int | None = None) -> dict:
    """T14：数据统计页。快照来自作品同步和资料读取，不额外打开浏览器。"""
    if account_id is not None and not db.get_account(account_id):
        raise HTTPException(404, "账号不存在")
    return db.daily_overview(min(max(days, 7), 90), account_id)


@app.get("/api/works")
async def list_works(account_id: int | None = None, account_ids: str | None = None, q: str = "", state: str = "", sort: str = "time",
                     limit: int = 500) -> dict:
    if state and state not in ("published", "scheduled", "disabled", "gone", "hidden"):
        raise HTTPException(400, "状态筛选只能是 published / scheduled / disabled / gone / hidden")
    rows = db.list_works(_ids(account_id, account_ids), q.strip(), state, sort, limit=limit)
    keys = ("views", "likes", "comments", "forwards", "favs")
    shown = [r for r in rows if r["visible_type"] != db.HIDDEN]   # 抖音私密作品没有数字，不算进合计
    summary = {"count": len(shown), "hidden": len(rows) - len(shown), **{k: sum(r[k] or 0 for r in shown) for k in keys}}
    sync = db.q1("SELECT * FROM works_sync WHERE account_id=?", (account_id,)) if account_id else None
    return {"works": rows, "summary": summary, "sync": sync}


@app.get("/api/works/stats")
async def works_stats() -> dict:
    return {"accounts": db.works_stats()}


@app.post("/api/accounts/{aid}/close")
async def close_backend(aid: int) -> dict:
    stop = _open_stops.get(aid)
    if not stop:
        return {"ok": True, "hint": "窗口没开着"}
    stop.set()
    return {"ok": True}


@app.post("/api/proxies")
async def add_proxy(p: ProxyIn) -> dict:
    label, server = p.label.strip(), p.server.strip()
    if not label:
        raise HTTPException(400, "代理名称不能为空")
    if not _PROXY_RE.match(server):
        raise HTTPException(400, "代理地址格式应为 http://主机:端口 或 socks5://主机:端口")
    if server.startswith("socks5://") and p.username:
        raise HTTPException(400, "Chrome 不支持带账号密码的 socks5 代理，请换 http 代理或去掉账号密码")
    return {"id": db.add_proxy(label, server, p.username.strip(), p.password)}


class ProxyLabel(BaseModel):
    label: str


@app.patch("/api/proxies/{pid}")
async def rename_proxy(pid: int, b: ProxyLabel) -> dict:
    label = b.label.strip()[:NAME_MAX]
    if not label:
        raise HTTPException(400, "备注名不能为空")
    if not db.execute("UPDATE proxies SET label=? WHERE id=?", (label, pid)):
        raise HTTPException(404, "代理不存在")
    return {"ok": True}


@app.post("/api/proxies/{pid}/test")
async def test_proxy(pid: int) -> dict:
    """只看代理那台机器的端口连不连得上，不经过它访问别的网站。"""
    row = db.q1("SELECT server FROM proxies WHERE id=?", (pid,))
    if not row:
        raise HTTPException(404, "代理不存在")
    u = urlparse(row["server"])
    try:
        _, w = await asyncio.wait_for(asyncio.open_connection(u.hostname, u.port), 6)
        w.close()
        return {"ok": True, "note": "能连上这个代理。账号密码对不对，要用它打开一次账号窗口才知道"}
    except (OSError, ValueError, asyncio.TimeoutError):
        return {"ok": False, "note": "连不上：地址或端口不对，或者代理没有开"}


@app.delete("/api/proxies/{pid}")
async def del_proxy(pid: int) -> dict:
    return {"ok": bool(db.del_proxy(pid)), "hint": "用这个代理的账号已改回直连"}


# ---------------- 素材 ----------------
VIDEO_EXTS = {".mp4", ".mov", ".m4v", ".avi", ".mkv", ".flv"}
IMPORT_MAX = 200
_import_lock = asyncio.Lock()


def _expand(paths: list[str]) -> list[str]:
    out: list[str] = []
    for p in paths:
        p = p.strip().strip('"')
        if not p:
            continue
        if os.path.isdir(p):
            inside: list[str] = []   # 子文件夹也算；打不开的跳过；整个硬盘拖进来时找够就停
            for root, dirs, files in os.walk(p):
                dirs[:] = sorted(d for d in dirs if not d.startswith((".", "$")))
                inside += [os.path.join(root, f) for f in sorted(files) if Path(f).suffix.lower() in VIDEO_EXTS]
                if len(inside) > IMPORT_MAX:
                    break
            out += inside or [p]
        else:
            out.append(p)
    return list(dict.fromkeys(out))


def _import_one(p: str) -> dict:
    path = Path(p)
    bad = lambda why: {"path": p, "ok": False, "error": why}  # noqa: E731
    try:
        if path.is_dir():
            return bad("这个文件夹里没有视频")
        if not path.is_file():
            return bad("文件不存在")
        if path.suffix.lower() not in VIDEO_EXTS:
            return bad("不是支持的视频格式（可以用 mp4 / mov / m4v / avi / mkv / flv）")
        size = path.stat().st_size
        if not size:
            return bad("文件是空的（0 字节）")
        if media.find_ffmpeg():
            try:
                media.probe(str(path))
            except RuntimeError as e:
                return bad(str(e))
        sha = publisher.file_sha256(str(path))
    except OSError as e:
        return bad(f"读不了这个文件（{e.strerror or type(e).__name__}）")
    aid = db.find_asset(str(path), sha) or db.add_asset(str(path), "video", size, sha, title=path.stem)
    return {"id": aid, "path": str(path), "ok": True, "kind": "video", "sha256": sha}


def _asset_problem(a: dict) -> str:
    """排队前看一眼原文件还在不在、是不是导入时那份。"""
    try:
        size = os.stat(a["path"]).st_size
    except OSError:
        return "原文件找不到了（被移动、改名或删除），请重新拖进来"
    if a["kind"] != "video":
        return "不是视频，不能发布"
    if a["size"] and size != a["size"]:
        return "原文件在导入后改过了，请重新拖进来"
    return ""
@app.post("/api/assets/import")
async def import_assets(payload: ImportIn) -> dict:
    """登记视频：只记路径和校验值。文件夹连同子文件夹一起找，一次最多 IMPORT_MAX 个；同一个文件再拖一次用原来那条。大文件算校验值要几秒，放到线程里。"""
    out = []
    async with _import_lock:   # 连着拖两次时排队，免得同一个文件登记两遍
        paths = await asyncio.to_thread(_expand, payload.paths)
        for p in paths[:IMPORT_MAX]:
            out.append(await asyncio.to_thread(_import_one, p))
    return {"imported": out, "over": IMPORT_MAX if len(paths) > IMPORT_MAX else 0}


@app.delete("/api/assets/{aid}")
async def del_asset(aid: int) -> dict:
    bad = db.del_asset(aid)
    if bad:
        raise HTTPException(409, bad)
    return {"ok": True}


# ---------------- 发布 ----------------
RATIOS = {"3x4": (1080, 1440), "4x3": (1440, 1080), "16x9": (1440, 810)}


def _cover_for(path: str, plat) -> str:
    """封面制作会一次出几种比例：按平台挑对应的那张；自己选的图片原样用。"""
    f = Path(path)
    want = next((k for k, v in RATIOS.items() if v == plat.cover), "3x4")
    if f.parent.parent == config.DATA / "covers" and (other := f.with_name(want + f.suffix)).is_file():
        return str(other)
    return path


class CoverIn(BaseModel):
    images: dict[str, str]           # 比例 → data:image/jpeg;base64,…（界面里画好的）


@app.get("/api/assets/{aid}/file")
async def asset_file(aid: int) -> FileResponse:
    """素材原文件，给封面制作里的播放器看。只在本机。"""
    a = db.q1("SELECT path FROM assets WHERE id=? AND kind='video'", (aid,))
    if not a or not os.path.isfile(a["path"]):
        raise HTTPException(404, "原文件找不到了")
    return FileResponse(a["path"])


@app.get("/api/assets/{aid}/cover")
async def asset_cover(aid: int) -> FileResponse:
    a = db.q1("SELECT cover FROM assets WHERE id=?", (aid,))
    if not a or not a["cover"] or not os.path.isfile(a["cover"]):
        raise HTTPException(404, "没有封面")
    return FileResponse(a["cover"], headers={"Cache-Control": "no-store"})


@app.post("/api/assets/{aid}/cover")
async def save_cover(aid: int, b: CoverIn) -> dict:
    """存封面。放在数据文件夹的 covers 里，每次一个新文件夹，排着队的任务用的旧封面不会被换掉。"""
    if not db.q1("SELECT 1 x FROM assets WHERE id=?", (aid,)):
        raise HTTPException(404, "素材不存在")
    if set(b.images) - set(RATIOS) or "3x4" not in b.images:
        raise HTTPException(400, "封面比例不对")
    made = {}
    for k, v in b.images.items():
        try:
            head, _, raw = v.partition(",")
            made[k] = base64.b64decode(raw, validate=True)
        except ValueError as e:
            raise HTTPException(400, "封面图片读不出来") from e
        if head != "data:image/jpeg;base64" or made[k][:2] != b"\xff\xd8" or len(made[k]) > 8 * 2**20:
            raise HTTPException(400, "封面图片读不出来")
    folder = config.DATA / "covers" / f"{aid}_{time.time_ns():x}"
    folder.mkdir(parents=True)
    for k, raw in made.items():
        (folder / f"{k}.jpg").write_bytes(raw)
    db.execute("UPDATE assets SET cover=? WHERE id=?", (str(folder / "3x4.jpg"), aid))
    return {"ok": True, "folder": str(folder)}


@app.delete("/api/assets/{aid}/cover")
async def drop_cover(aid: int) -> dict:
    """不用这张封面了。图片文件留着，可能有排队的任务还要用。"""
    db.execute("UPDATE assets SET cover=NULL WHERE id=?", (aid,))
    return {"ok": True}


class AdaptIn(BaseModel):
    codes: list[str]
    title: str = ""
    descr: str = ""
    topics: str = ""


@app.post("/api/adapt")
async def adapt(b: AdaptIn) -> dict:
    """一份文案改成各平台的版本，给用户看和改。"""
    return {"versions": {c: copytext.version(platforms.PLATFORMS[c], b.title, b.descr, b.topics) for c in b.codes if c in platforms.PLATFORMS}}


# ---------------- 日历 / 对比 / 最佳时间 / 日报 ----------------
@app.get("/api/calendar")
async def get_calendar(start: str = "", days: int = 14) -> dict:
    try:
        return insights.calendar(start, min(max(days, 7), 35))
    except ValueError as e:
        raise HTTPException(400, "日期不对") from e


@app.get("/api/compare")
async def get_compare() -> dict:
    return {"groups": insights.compare()}


@app.get("/api/best-times")
async def get_best_times() -> dict:
    rows = insights.best_times()
    for r in rows:
        r["next"] = insights.next_slot(r["best"], platforms.get(r["platform"])) if "best" in r and platforms.get(r["platform"]).sched else ""
    return {"accounts": rows, "need": insights.NEED}


@app.get("/api/daily")
async def get_daily() -> dict:
    """看看今天的日报长什么样，不发出去。"""
    return insights.daily_report()


# ---------------- 评论 ----------------
@app.get("/api/comments")
async def get_comments(account_ids: str | None = None, unread: bool = False) -> dict:
    ids = _ids(None, account_ids)
    return {"comments": comments.listing(ids, unread), "unread": db.q1("SELECT COUNT(*) n FROM comments WHERE mine=0 AND seen=0")["n"],
            "accounts": [{"id": a["id"], "ok": comments.supported(a)} for a in db.list_accounts()]}


class SeenIn(BaseModel):
    ids: list[int] | None = None     # 空 = 全部


@app.post("/api/comments/seen")
async def comments_seen(b: SeenIn) -> dict:
    if b.ids is None:
        db.execute("UPDATE comments SET seen=1")
    elif b.ids:
        db.execute(f"UPDATE comments SET seen=1 WHERE id IN ({','.join('?' * len(b.ids))})", tuple(b.ids))
    return {"ok": True}


class ReplyIn(BaseModel):
    text: str


@app.post("/api/comments/{cid}/reply")
async def reply_comment(cid: int, b: ReplyIn) -> dict:
    """用户点了「发出回复」才会到这里。只发一次；结果不明的不能再点，先去平台看。"""
    c, text = db.q1("SELECT * FROM comments WHERE id=?", (cid,)), b.text.strip()
    if not c:
        raise HTTPException(404, "评论不存在")
    if not text or len(text) > comments.MAX_LEN:
        raise HTTPException(400, f"回复要写 1~{comments.MAX_LEN} 个字")
    if c["reply_state"] == "sending":
        raise HTTPException(409, "正在发这条回复")
    if c["reply_state"] == "unsure" and c["reply"] == text:
        raise HTTPException(409, "上一次可能已经发出去了，先到平台看一眼，免得发两遍")
    acc = db.get_account(c["account_id"])
    if not acc or not comments.supported(acc):
        raise HTTPException(400, "这个平台不能在这里回复")
    await _yield_auto()
    if _works_running() or _sync_all_running():
        raise HTTPException(409, "正在同步作品，等它结束再回")
    if reason := _sync_block_reason(acc):
        raise HTTPException(409, reason)
    if acc["id"] in _comment_accounts:
        raise HTTPException(409, "这个账号正在回另一条，等它发完")
    _comment_accounts.add(acc["id"])
    db.execute("UPDATE comments SET reply=?, reply_state='sending', reply_error='', seen=1 WHERE id=?", (text, cid))

    async def job() -> None:
        state, err = "failed", ""
        try:
            async with session.account_context(acc, headless=False, minimized=True) as ctx:
                await comments.reply(ctx.pages[0] if ctx.pages else await ctx.new_page(), acc, cid, text)
            state = "done"
        except asyncio.CancelledError:
            state, err = "unsure", "软件关了，不确定发出去没有，请到平台看一眼"
            raise
        except (comments.CommentsError, session.ProfileBusyError) as e:
            state, err = "unsure" if comments.UNSURE in str(e) else "failed", str(e)
        except Exception as e:  # noqa: BLE001
            logging.getLogger("sph.server").exception("回复评论异常 #%s", cid)
            err = "页面当时不听使唤，没有发出" + ("" if "Timeout" in type(e).__name__ else f"（{type(e).__name__}）")
        finally:
            _comment_accounts.discard(acc["id"])
            db.execute("UPDATE comments SET reply_state=?, reply_error=? WHERE id=?", (state, err[:300], cid))

    _spawn(job())
    return {"ok": True}


def _plan_rows(p: PublishIn) -> tuple[list[dict], tuple[int, int, int]]:
    """T7：校验输入并算出每条任务（账号、素材、定时、描述、幂等键）；不合法抛 HTTPException(400/404)。"""
    asset_ids = list(p.asset_ids) or ([p.asset_id] if p.asset_id else [])
    try:
        gaps = dispatch.check_gaps(p.gap_min, p.gap_max, p.same_gap, config.MIN_GAP_SEC, config.MAX_GAP_SEC)
        planned = dispatch.plan(p.mode, asset_ids, p.account_ids)
        start_text = schedule.normalize(p.publish_at)  # T6：北京时间，建任务时至少晚 10 分钟
    except ValueError as e:
        raise HTTPException(400, str(e)) from e
    p.short_title, p.collection, p.activity = p.short_title.strip(), p.collection.strip(), p.activity.strip()
    p.cover = p.cover.strip().strip('"')
    if p.cover:
        cf = Path(p.cover)
        if not cf.is_file():
            raise HTTPException(400, f"封面图片不存在：{p.cover}")
        if cf.suffix.lower() not in publisher.COVER_EXTS:
            raise HTTPException(400, f"封面只支持 jpg / png：{cf.name}")
    bad = postfields.check_draft(p.as_draft, start_text)  # 短标题可含 {标题}，换成各素材标题后逐条查
    if bad:
        raise HTTPException(400, bad)
    variants = dispatch.split_variants(p.descr)
    try:
        picks = dispatch.pick_variants(len(planned), len(variants), p.descr_pick, p.descr_seed)
    except ValueError as e:
        raise HTTPException(400, str(e)) from e
    assets = {a["id"]: a for a in db.list_assets()}
    accounts = {a["id"]: a for a in db.list_accounts()}
    missing = [f"素材 {i}" for i in dict.fromkeys(asset_ids) if i not in assets]
    missing += [f"账号 {i}" for i in dict.fromkeys(p.account_ids) if i not in accounts]
    stray = [i for i in p.overrides if i not in p.account_ids]
    if stray:  # 单独设置了却没选这个账号：多半是忘了勾，宁可拦下来说清楚
        raise HTTPException(400, "这些账号有单独设置但没被选中：" + "、".join(
            accounts[i]["nickname"] if i in accounts else f"账号 {i}" for i in stray))
    if missing:
        raise HTTPException(404, "不存在：" + "、".join(missing))
    if gone := [f"{assets[i]['title'] or assets[i]['path']}：{w}" for i in dict.fromkeys(asset_ids) if (w := _asset_problem(assets[i]))]:
        raise HTTPException(400, "；".join(gone))
    others = [accounts[i] for i in dict.fromkeys(p.account_ids) if platforms.of(accounts[i]).code != platforms.SPH]
    others = [a for a in others if p.as_draft or start_text and not platforms.of(a).sched]
    if others:  # 不能悄悄改成马上发 / 直接发，要用户自己分开排
        names = "、".join(f"{platforms.of(a).name} · {a['nickname']}" for a in others)
        raise HTTPException(400, f"{names} 不支持{'只存草稿' if p.as_draft else '定时'}：请去掉这个选项，或先取消选中这些账号")

    start = schedule.parse(start_text)
    sidecars: dict[int, assetmeta.Sidecar] = {}
    seen: set[str] = set()
    rows = []
    for i, it in enumerate(planned):
        asset, acc = assets[it.asset_id], accounts[it.account_id]
        title = asset["title"] or ""
        notes: list[str] = []
        sc = None
        if p.use_sidecar:
            sc = sidecars.get(it.asset_id) or sidecars.setdefault(it.asset_id, assetmeta.find_sidecar(asset["path"]))
            notes += sc.notes
        plat = platforms.of(acc)
        own = p.plat_opts.get(plat.code)
        ov = p.overrides.get(it.account_id)
        ov_descr = ov.descr.strip() if ov else ""
        if ov_descr:
            base, src = ov_descr, "账号单独描述"
            if sc is not None and sc.descr is not None:
                notes.append(f"同名文本 {Path(sc.descr_file).name} 被该账号的单独描述覆盖")
        elif sc is not None and sc.descr is not None:
            base, src = sc.descr, f"同名文本 {Path(sc.descr_file).name}"
        elif own and own.descr is not None:
            base, src = own.descr, f"{plat.name}的版本"
        else:
            base = variants[picks[i]]
            src = f"第 {picks[i] + 1}/{len(variants)} 条描述" if len(variants) > 1 else "表单描述"
            if sc is not None and not sc.descr_file:
                notes.append("没找到同名文本，用了" + src)
        base_topics = ov.topics.strip() if ov and ov.topics.strip() else own.topics if own and own.topics is not None else p.topics
        descr, topics = dispatch.render_descr(base, title), base_topics
        if p.topics_from_descr:
            descr, extra = assetmeta.extract_topics(descr)
            topics = assetmeta.merge_topics(base_topics, extra)
        post_title = ""
        if plat.code != platforms.SPH:
            head = dispatch.render_descr(own.title if own and own.title is not None else p.title, title).strip() or title
            if not plat.title_max and src == f"{plat.name}的版本" and descr.strip():
                head = descr.strip().split("\n")[0]   # 用户看过的版本里第一行就是标题，不再另加
            c = copytext.adapt(plat, head, descr, topics)
            if c["errors"]:
                raise HTTPException(400, f"{plat.name} · {acc['nickname']} · {title}：{'；'.join(c['errors'])}")
            post_title, descr, topics = c["title"], c["descr"], " ".join("#" + t for t in c["tags"])
            notes += [n for n in c["notes"] if not n.startswith("有绝对化用词")]   # 「发布前检查」里会说
            ignored = [n for n, v in (("短标题", p.short_title), ("合集", p.collection), ("活动", p.activity),
                                      ("位置", p.location.strip()), ("声明原创", p.original and "original" not in plat.supports),
                                      ("首条评论", p.comment.strip() or (ov and ov.comment.strip()))) if v]
            if ignored:
                notes.append(f"{plat.name}不支持，会忽略：" + "、".join(ignored))
        elif len(descr) > DESCR_MAX:
            raise HTTPException(400, f"{acc['nickname']} · {title}：描述 {len(descr)} 字，超过视频号 {DESCR_MAX} 字上限（来源：{src}）")
        short = dispatch.render_descr(own.title if own and own.title is not None else p.short_title, title) if plat.code == platforms.SPH else ""
        bad = postfields.check_short_title(short)
        if bad:
            raise HTTPException(400, f"{title}：{bad}" if dispatch.TITLE_TOKEN in p.short_title else bad)
        if sc is not None and sc.cover_file and Path(sc.cover_file).suffix.lower() in publisher.COVER_EXTS:
            cover, cover_src = sc.cover_file, f"同名图片 {Path(sc.cover_file).name}"
        elif p.cover:
            cover, cover_src = p.cover, f"通用封面 {Path(p.cover).name}"
        elif asset["cover"]:
            cover, cover_src = _cover_for(asset["cover"], plat), "素材库里的封面"
        else:
            cover, cover_src = "", "自动截一张视频画面" if plat.code == "bilibili" else "平台默认首帧"
        if sc is not None and sc.cover_file and not cover_src.startswith("同名"):
            notes.append(f"同名图片 {Path(sc.cover_file).name} 不是 jpg/png，没用作封面")
        ov_comment = ov.comment.strip() if ov else ""
        cmt = dispatch.render_descr(ov_comment or p.comment.strip(), title).strip() if "comment" in plat.supports else ""
        if cmt:
            if p.as_draft:
                raise HTTPException(400, "只存草稿的作品还没发表，不能追加评论：去掉首条评论，或不勾「只存草稿」")
            bad = comment.check_text(cmt)
            if bad:
                raise HTTPException(400, f"{acc['nickname']} · {title}：{bad}")
        when = dispatch.stagger(start, it.round, gaps[2])
        if when is not None:
            if not it.round and (bad := schedule.check_for(plat, when)):   # 每个平台收的范围不一样
                raise HTTPException(400, f"{plat.name} · {acc['nickname']}：{bad}")
            if schedule.check_for(plat, when):  # 起点已校验过，顺延后只可能「太远」
                raise HTTPException(400, f"{acc['nickname']} 的第 {it.round + 1} 条按同号间隔顺延到 {schedule.fmt(when)}，"
                                    f"超出{plat.name} {plat.sched[1]} 天上限：请减少素材、调小同号间隔或提前起点")
            if cmt:
                notes.append("定时作品到点后才发出，评论要到时在任务记录里点「补发评论」")
        key = publisher.idem_key(it.account_id, asset["sha256"] or "", draft=p.as_draft)
        opt = p.plat_opts.get(plat.code) or p
        old = db.same_video(it.account_id, it.asset_id, int(p.as_draft))
        before = old["why"] if old else "这次已经选了内容一样的视频" if key in seen else ""
        seen.add(key)
        rows.append({
            "account_id": it.account_id, "nickname": acc["nickname"], "platform": plat.code, "platform_name": plat.name,
            "post_title": post_title, "ai": int(opt.ai and "ai" in plat.supports), "fit": int(opt.fit and plat.code != platforms.SPH), "one_click": plat.one_click,
            "original": bool(p.original) and "original" in plat.supports, "location": p.location.strip() if plat.code == platforms.SPH else "",
            "asset_id": it.asset_id, "title": title, "cover": cover, "cover_src": cover_src,
            "round": it.round, "publish_at": schedule.fmt(when) if when else "",
            "descr": descr, "descr_src": src, "topics": topics, "short_title": short, "notes": notes,
            "comment": cmt, "idem_key": key, "before": before, "before_id": old["id"] if old else 0,
            "again": bool(old) and f"{it.account_id}:{it.asset_id}" in p.again,
            "duplicate": bool(before) and not (old and f"{it.account_id}:{it.asset_id}" in p.again),
        })
    # 要用户自己点最后一下的（小红书）排到最后，不挡住能自动发的
    rows.sort(key=lambda r: r["platform"] != platforms.SPH and not r["one_click"])
    for r in rows:
        r["checks"] = precheck.check(r, assets[r["asset_id"]]["path"], accounts[r["account_id"]])
        if r["platform"] not in dict.fromkeys(c for c, x in platforms.PLATFORMS.items() if "ai" in x.supports):
            r["checks"] = [{**c, "text": "请在平台页面里自己选"} if c["name"] == "AI 声明" else c for c in r["checks"]]
    return rows, gaps


@app.post("/api/publish")
async def publish(payload: PublishIn) -> dict:
    rows, (gmin, gmax, same) = _plan_rows(payload)
    summary = {"mode": payload.mode, "gap_min": gmin, "gap_max": gmax, "same_gap": same, "as_draft": payload.as_draft,
               "short_title": payload.short_title, "collection": payload.collection, "activity": payload.activity,
               "descr_variants": len(dispatch.split_variants(payload.descr)), "descr_pick": payload.descr_pick,
               "use_sidecar": payload.use_sidecar, "topics_from_descr": payload.topics_from_descr,
               "overrides": sum(1 for o in payload.overrides.values() if o.descr.strip() or o.topics.strip() or o.comment.strip()),
               "comments": sum(1 for r in rows if r["comment"])}
    if payload.preview:
        return {"preview": True, "plan": [{k: v for k, v in r.items() if k != "idem_key"} for r in rows], **summary}

    batch_id = db.add_batch(payload.mode, gmin, gmax, same)
    created, skipped = [], []
    for r in rows:
        if r["duplicate"]:
            skipped.append(r["before_id"])
            continue
        r["idem_key"] = db.free_idem(r["idem_key"])
        tid, is_new = db.create_task(
            r["account_id"], r["asset_id"], r["title"], r["descr"], r["topics"], payload.location,
            r["cover"], int(r["original"]), r["publish_at"], r["idem_key"], batch_id,
            r["short_title"], payload.collection, payload.activity, int(payload.as_draft), r["comment"],
            r["post_title"], r["ai"], r["fit"], int(payload.auto and r["one_click"]),
        )
        (created if is_new else skipped).append(tid)
    if not created:
        db.execute("DELETE FROM batches WHERE id=?", (batch_id,))
        return {"created": [], "note": "没有新任务：这些视频在这些账号上已经发过，或者还在排队", "existing": skipped, **summary}
    return {"created": created, "existing": skipped, "batch_id": batch_id, **summary}


# ---------------- T12：本地草稿箱 / 任务统计 ----------------
DRAFT_MAX_BYTES = 256 * 1024


@app.get("/api/drafts")
async def drafts() -> dict:
    out = []
    for d in db.list_drafts():
        try:
            d["payload"] = json.loads(d["payload"])
        except ValueError:  # 手改坏了的库：列出来但标明，不让整页报错
            d["payload"], d["broken"] = {}, True
        out.append(d)
    return {"drafts": out}


@app.post("/api/drafts")
async def save_draft(d: DraftIn) -> dict:
    name = d.name.strip()[:40]
    if not name:
        raise HTTPException(400, "草稿名不能为空")
    text = json.dumps(d.payload, ensure_ascii=False)
    if len(text.encode()) > DRAFT_MAX_BYTES:
        raise HTTPException(400, "草稿太大（超过 256 KB），描述是不是贴了整篇文章？")
    did = db.save_draft(name, text, d.id)
    if not did:
        raise HTTPException(404, "要覆盖的草稿已经不在了，请另存为新草稿")
    return {"id": did}


@app.delete("/api/drafts/{did}")
async def del_draft(did: int) -> dict:
    return {"ok": bool(db.del_draft(did))}


@app.get("/api/tasks/stats")
async def tasks_stats(days: int = 14) -> dict:
    return db.task_stats(min(max(days, 1), 90))


@app.post("/api/tasks/{tid}/retry")
async def retry(tid: int) -> dict:
    t = db.get_task(tid)
    if not t:
        raise HTTPException(404, "任务不存在")
    if t["state"] != "failed":
        raise HTTPException(409, f"只有失败的任务能重试，当前状态 {t['state']}")
    if old := db.same_video(t["account_id"], t["asset_id"], t["as_draft"], tid):
        raise HTTPException(409, f"没有重试：同一个账号同一个视频{old['why']}，再发就重复了")
    if verify.pending(tid):
        raise HTTPException(409, "没有重试：平台的作品列表里已经有这一条了，再发就重复了")
    db.reset_for_retry(tid)
    db.log(tid, f"手动重试（上次失败原因：{t['error'] or '无'}）")
    return {"ok": True, "worker": await _go_on()}


class MarkIn(BaseModel):
    sent: bool


@app.post("/api/tasks/{tid}/mark")
async def task_mark(tid: int, b: MarkIn) -> dict:
    """「结果未确认」的，用户自己知道结果，直接登记。"""
    t = db.get_task(tid)
    if not t:
        raise HTTPException(404, "任务不存在")
    if t["state"] != "failed" or db.UNCONFIRMED_MARK not in (t["error"] or ""):
        raise HTTPException(409, "这条已经有结果了")
    if b.sent:
        db.execute("UPDATE tasks SET state='done', error=NULL WHERE id=?", (tid,))
    else:
        db.execute("UPDATE tasks SET error=? WHERE id=?", ("你登记为没发出去", tid))
    db.log(tid, "你登记为已发布" if b.sent else "你登记为没发出去，可以重试")
    return {"ok": True}


class ActIn(BaseModel):
    action: str          # publish 点一次发布（抖音 / 快手）| sent 登记已发布 | not_sent 登记没发布


@app.post("/api/tasks/{tid}/act")
async def task_act(tid: int, a: ActIn) -> dict:
    """抖音 / 快手 / 小红书填好停下后，用户在任务记录里点的按钮。"""
    bad = creator.act(tid, a.action)
    if bad:
        raise HTTPException(409, bad)
    return {"ok": True}


class BulkIn(BaseModel):
    action: str          # pause | resume | cancel | resend（见 db.BULK_ACTIONS）
    ids: list[int]


@app.post("/api/tasks/bulk")
async def tasks_bulk(b: BulkIn) -> dict:
    """T9：批量暂停 / 继续 / 取消 / 重发。逐条处理，做不了的列出原因；正在执行的那条不动。"""
    if not b.ids:
        raise HTTPException(400, "没有选任务")
    stopped, no = [], []
    if b.action == "cancel":   # 正在跑的：点发布之前都能停
        for tid in set(b.ids) & publisher.RUNNING:
            why = publisher.stop_task(tid)
            no.append({"id": tid, "reason": why}) if why else stopped.append(tid)
    seen = {*stopped, *(x["id"] for x in no)}
    try:
        r = db.bulk_task_action(b.action, [i for i in b.ids if i not in seen], running=set(publisher.RUNNING))
    except ValueError as e:
        raise HTTPException(400, str(e)) from e
    on = await _go_on() if b.action in ("resume", "resend") and r["done"] else _worker_on()
    return {"done": stopped + r["done"], "skipped": no + r["skipped"], "stopping": stopped, "worker": on}


@app.get("/api/tasks/{tid}/logs")
async def task_logs(tid: int) -> dict:
    return {"logs": db.list_logs(tid)}


# ---------------- 队列开关 ----------------
@app.post("/api/worker/start")
async def worker_start() -> dict:
    """没有要发的就不开；都做完会自己停（publisher.worker_loop）。"""
    if not db.pending_tasks():
        return {"worker": _worker_on(), "hint": "" if _worker_on() else "没有要发的"}
    await _start_worker()
    return {"worker": True, "hint": ""}


async def _start_worker() -> None:
    global _worker
    if not _worker_on():
        _worker = asyncio.create_task(publisher.worker_loop())   # 先登记再让路，免得等的时候又开一次、或又开始自动同步
        await _yield_auto()


async def _go_on() -> bool:
    """用户点了重试 / 继续 / 重发：队列是「做完自动停」的就接着开；用户自己停的、还没开过的不动。返回队列开没开着。"""
    if _worker is not None and _worker.done() and not _worker.cancelled() and db.pending_tasks():
        await _start_worker()
    return _worker_on()


@app.post("/api/worker/stop")
async def worker_stop() -> dict:
    global _worker
    if _worker and not _worker.done():
        _worker.cancel()
        with contextlib.suppress(asyncio.CancelledError):
            await _worker
    _worker = None
    return {"worker": False}


# ---------------- 静态 UI ----------------
app.mount("/static", StaticFiles(directory=str(config.WEB_DIR)), name="static")


@app.get("/")
async def index() -> HTMLResponse:
    # 缺陷 #17：静态文件链接带版本号，升级后不会拿到旧缓存的 app.js / style.css
    html = (config.WEB_DIR / "index.html").read_text(encoding="utf-8")
    for f in ("style.css", "help.js", "app.js"):
        html = html.replace(f'"/static/{f}"', f'"/static/{f}?v={config.VERSION}"')
    import json

    ui = json.dumps(db.get_settings().get("ui") or {}, ensure_ascii=False).replace("<", "\\u003c")
    html = html.replace("<script>", f"<script>Object.entries({ui}).forEach(([k,v])=>localStorage.setItem(k,v));</script>\n<script>", 1)
    return HTMLResponse(html)


def main() -> None:
    logging.basicConfig(level=logging.INFO, format="%(asctime)s %(levelname)s %(name)s: %(message)s")
    uvicorn.run(app, host=config.SERVER_HOST, port=config.SERVER_PORT, log_level="info")


if __name__ == "__main__":
    main()
