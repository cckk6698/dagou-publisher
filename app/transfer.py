"""换电脑：把账号名、分组、素材记录、文案、发布记录导出成一个文件，在另一台电脑的空软件里导入。

不带走：平台登录（每台自己扫码）、机器人密钥、代理（有密码）、设置、日志、截图、视频和封面文件本身。
没发完的任务导入后一律是「已取消」：两台电脑都排着同一条会发两遍，要发就在新电脑上重新排。
"""
from __future__ import annotations

import json
import logging
import os
import sqlite3
import uuid
import zipfile
from contextlib import closing
from datetime import datetime
from pathlib import Path

from . import config, db, platforms

log = logging.getLogger("sph.transfer")
EXT = ".dagou"
FIRST_RUN = "搬家数据" + EXT       # 搬家版放在软件文件夹里，第一次打开时自动导入
KIND = "dagou-move"
MAX_BYTES = 300 * 2**20
# 先父后子。没列在这里的表和列都不带走
KEEP: dict[str, tuple[str, ...]] = {
    "groups": ("id", "name", "sort", "created_at"),
    "accounts": ("id", "platform", "nickname", "group_id", "note", "last_post_ts", "sph_name", "sph_id", "avatar_url", "fans", "works", "profile_at", "created_at"),
    "batches": ("id", "mode", "gap_min", "gap_max", "same_gap", "created_at"),
    "assets": ("id", "path", "kind", "size", "duration_ms", "sha256", "title", "cover", "created_at"),
    "tasks": ("id", "account_id", "asset_id", "title", "descr", "topics", "location", "cover", "original", "publish_at", "state", "idem_key", "attempt", "error",
              "remote_id", "batch_id", "short_title", "collection", "activity", "as_draft", "comment", "comment_state", "comment_error", "post_title", "ai", "fit", "work_id", "verify",
              "created_at", "updated_at"),
    "drafts": ("id", "name", "payload", "created_at", "updated_at"),
    "works": ("account_id", "object_id", "descr", "short_title", "cover_url", "duration", "created_at", "publish_at", "state", "visible_type", "views", "likes",
              "comments", "forwards", "favs", "follows", "url", "review_state", "review", "gone", "first_seen", "synced_at"),
    "works_sync": ("account_id", "synced_at", "total", "fetched", "complete", "note"),
    "account_daily": ("account_id", "day", "fans", "works", "synced", "views", "likes", "comments", "forwards", "favs", "follows", "updated_at"),
    "work_samples": ("account_id", "object_id", "ts", "views", "likes", "comments", "forwards"),
}
FINAL = ("done", "failed", "cancelled")
NOT_SENT = "在原来的电脑上还没发，没有带过来排队。要在这台电脑发，请重新添加"


class TransferError(ValueError):
    """原因直接给用户看。"""


def _settle(t: dict) -> dict:
    """没发完的变成已取消；正在点发布时导出的，按结果未确认算，免得重发。"""
    if t["state"] == "posting":
        t.update(state="failed", error=f"{db.UNCONFIRMED_MARK}：导出时正在发布，请先到平台作品列表核对")
    elif t["state"] not in FINAL:
        t.update(state="cancelled", error=NOT_SENT, idem_key=None)
    if t.get("comment_state") in ("waiting", "running"):
        t.update(comment_state="failed", comment_error="请在原来的电脑上补发评论")
    return t


def export(folder: str, name: str = "") -> dict:
    out = Path(folder)
    if not out.is_dir():
        raise TransferError("文件夹不存在")
    data = {}
    with closing(db.conn()) as c:
        c.execute("BEGIN")          # 同一时刻的一份，不会一半新一半旧
        for t, cols in KEEP.items():
            data[t] = [dict(r) for r in c.execute(f"SELECT {', '.join(cols)} FROM {t}")]
    data["tasks"] = [_settle(t) for t in data["tasks"]]
    f = out / (name or f"大o狗搬家数据_{datetime.now():%Y%m%d_%H%M%S}{EXT}")
    tmp = f.with_name(f.name + ".tmp")
    with zipfile.ZipFile(tmp, "w", zipfile.ZIP_DEFLATED) as z:
        z.writestr("data.json", json.dumps({"kind": KIND, "version": config.VERSION, "tables": data}, ensure_ascii=False))
    tmp.replace(f)
    return {"path": str(f), "accounts": len(data["accounts"]), "assets": len(data["assets"]), "tasks": len(data["tasks"])}


def is_empty() -> bool:
    return not any(db.q1(f"SELECT 1 AS x FROM {t} LIMIT 1") for t in ("accounts", "tasks", "assets", "groups", "drafts"))


def _read(path: Path) -> dict:
    try:
        with zipfile.ZipFile(path) as z:
            info = z.getinfo("data.json")
            if info.file_size > MAX_BYTES:
                raise TransferError("文件太大，不像是大o狗导出的")
            d = json.loads(z.read(info))
    except (OSError, KeyError, ValueError, zipfile.BadZipFile) as e:
        if isinstance(e, TransferError):
            raise
        raise TransferError("这个文件读不出来，不是大o狗导出的搬家数据，或者没有复制完整") from e
    if not isinstance(d, dict) or d.get("kind") != KIND or not isinstance(d.get("tables"), dict):
        raise TransferError("这不是大o狗导出的搬家数据")
    return d["tables"]


def load(path: str) -> dict:
    """只能导进空的软件：两边的记录混在一起，会分不清哪条发过。要么全部导入，要么一条都不进。"""
    if not is_empty():
        raise TransferError("这台电脑的大o狗里已经有账号或记录了。搬家数据只能导进刚装好、还没用过的大o狗")
    tables = _read(Path(path))
    made: list[Path] = []
    try:
        with closing(db.conn()) as c, c:
            for t, cols in KEEP.items():
                for row in tables.get(t) or []:
                    r = {k: row.get(k) for k in cols if row.get(k) is not None}
                    if t == "accounts":
                        if r.get("platform") not in platforms.PLATFORMS:
                            raise TransferError("里面有这个版本不认识的平台，请先把大o狗升级到最新")
                        p = config.PROFILES / f"{r['platform']}_{uuid.uuid4().hex[:12]}"
                        p.mkdir(parents=True, exist_ok=True)
                        made.append(p)
                        r.update(profile_dir=str(p), login_state="expired", status="idle")   # 要在这台电脑上重新扫码
                    elif t == "tasks":
                        r = {k: v for k, v in _settle({"state": "queued", **r}).items() if v is not None}
                    c.execute(f"INSERT INTO {t}({', '.join(r)}) VALUES({', '.join('?' * len(r))})", tuple(r.values()))
    except (sqlite3.Error, AttributeError, TypeError, KeyError, TransferError) as e:
        for p in made:
            try:
                p.rmdir()
            except OSError:
                pass
        if isinstance(e, TransferError):
            raise
        log.exception("导入搬家数据失败")
        raise TransferError("搬家数据里的内容对不上，一条都没有导入") from e
    return {t: db.q1(f"SELECT COUNT(*) AS n FROM {t}")["n"] for t in ("accounts", "groups", "assets", "tasks")}


def first_run() -> None:
    """搬家版：软件文件夹里带着搬家数据，第一次打开时导入，然后改名，以后不再碰。"""
    f = config.EXE_DIR / FIRST_RUN
    if os.environ.get("SPH_DATA_DIR") and not os.environ.get("DAGOU_FIRST_RUN") or not f.is_file() or not is_empty():
        return
    try:
        log.info("第一次打开，导入搬家数据：%s", load(str(f)))
        f.replace(f.with_name(f"搬家数据_已导入{EXT}"))
    except (TransferError, OSError) as e:
        log.warning("搬家数据没有导入：%s", e)
