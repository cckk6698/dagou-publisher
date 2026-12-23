"""T7 批量分发与队列调度：全是纯函数，便于测试（不碰数据库、不碰浏览器）。

分发模式（对照文档第 3~5 项）：
  all        每个账号都发全部素材（「多对一」= 1 个账号；原来的「一个素材发多个账号」= 1 个素材）
  one_to_one 第 i 个素材 → 第 i 个账号，数量必须相等
  even       均分：素材轮流分给各账号，每个素材只发一次
排序：按「轮」交错（第 1 轮每个账号各一条，再第 2 轮…），这样同号间隔等待时队列可以先跑别的账号。

间隔（对照文档第 7、8 项）：
  账号间隔 gap_min~gap_max 秒：任意两条任务之间随机等待，下限 30 秒（默认沿用 config 的 30~120，不改默认值）
  同号间隔 same_gap 秒：同一账号两次发表之间至少隔这么久，默认 10 分钟、下限 5 分钟
"""
from __future__ import annotations

import datetime as _dt
import random
import re
from dataclasses import dataclass

MODES = {"all": "每个账号都发全部", "one_to_one": "一对一", "even": "均分"}
GAP_FLOOR_SEC = 30
SAME_GAP_DEFAULT_SEC = 600
SAME_GAP_FLOOR_SEC = 300
TITLE_TOKEN = "{标题}"


@dataclass
class Planned:
    account_id: int
    asset_id: int
    round: int          # 该账号的第几条（0 起），用于定时错开


def plan(mode: str, asset_ids: list[int], account_ids: list[int]) -> list[Planned]:
    """按模式生成 (账号, 素材) 列表；输入不合法抛 ValueError（原因可直接给用户看）。"""
    assets = list(dict.fromkeys(asset_ids))      # 去重保序
    accounts = list(dict.fromkeys(account_ids))
    if not assets:
        raise ValueError("没有选素材")
    if not accounts:
        raise ValueError("没有选账号")
    if mode not in MODES:
        raise ValueError(f"未知的分发模式 {mode!r}")

    per_account: dict[int, list[int]] = {a: [] for a in accounts}
    if mode == "all":
        for a in accounts:
            per_account[a] = list(assets)
    elif mode == "one_to_one":
        if len(assets) != len(accounts):
            raise ValueError(f"一对一需要素材数 = 账号数，现在是 {len(assets)} 个素材、{len(accounts)} 个账号")
        for a, s in zip(accounts, assets):
            per_account[a] = [s]
    else:  # even
        for i, s in enumerate(assets):
            per_account[accounts[i % len(accounts)]].append(s)

    out: list[Planned] = []
    rounds = max(len(v) for v in per_account.values())
    for r in range(rounds):
        for a in accounts:
            if r < len(per_account[a]):
                out.append(Planned(a, per_account[a][r], r))
    return out


def check_gaps(gap_min: int | None, gap_max: int | None, same_gap: int | None,
               default_min: int, default_max: int) -> tuple[int, int, int]:
    """补默认值并校验下限，返回 (gap_min, gap_max, same_gap) 秒。"""
    gmin = default_min if gap_min in (None, "") else int(gap_min)
    gmax = default_max if gap_max in (None, "") else int(gap_max)
    same = SAME_GAP_DEFAULT_SEC if same_gap in (None, "") else int(same_gap)
    if gmin < GAP_FLOOR_SEC:
        raise ValueError(f"账号间隔最少 {GAP_FLOOR_SEC} 秒（现在 {gmin} 秒），太密容易触发风控")
    if gmax < gmin:
        raise ValueError(f"账号间隔上限 {gmax} 秒不能小于下限 {gmin} 秒")
    if same < SAME_GAP_FLOOR_SEC:
        raise ValueError(f"同号间隔最少 {SAME_GAP_FLOOR_SEC // 60} 分钟（现在 {same // 60} 分钟）")
    return gmin, gmax, same


def stagger(start: _dt.datetime | None, rnd: int, same_gap_sec: int) -> _dt.datetime | None:
    """同一账号的第 rnd 条定时 = 起点 + rnd × 同号间隔（向上取整到分钟，页面只能选到分钟）。"""
    if start is None:
        return None
    mins = -(-(rnd * same_gap_sec) // 60)
    return start + _dt.timedelta(minutes=mins)


def render_descr(template: str, title: str) -> str:
    return (template or "").replace(TITLE_TOKEN, title or "")


# ---------------- T9：多条描述轮换（对照文档第 31 项） ----------------
VARIANT_SEP = re.compile(r"^\s*-{3,}\s*$", re.M)   # 单独一行 --- 分隔多条描述
PICK_MODES = {"order": "按顺序", "random": "随机"}


def split_variants(text: str) -> list[str]:
    """描述框按单独一行的 --- 拆成多条；空条丢掉。只有一条（或空）时返回 [原文]。"""
    parts = [p.strip() for p in VARIANT_SEP.split(text or "")]
    parts = [p for p in parts if p]
    return parts or [(text or "").strip()]


def pick_variants(n_rows: int, n_variants: int, mode: str = "order", seed: int | None = None) -> list[int]:
    """给计划里的每一行选一条描述的下标。

    order：第 i 行用第 i % n 条（计划按「轮」交错排，所以同一素材发到不同账号时会拿到不同描述）。
    random：用 seed 固定的随机数，预览和确认排队传同一个 seed，结果完全一样；每 n 行内不重复，尽量用匀。
    """
    if mode not in PICK_MODES:
        raise ValueError(f"未知的描述分配方式 {mode!r}")
    if n_variants <= 1:
        return [0] * n_rows
    if mode == "order":
        return [i % n_variants for i in range(n_rows)]
    rng = random.Random(seed)
    out: list[int] = []
    while len(out) < n_rows:
        deck = list(range(n_variants))
        rng.shuffle(deck)
        out += deck
    return out[:n_rows]


def next_runnable(tasks: list[dict], now_ts: float, busy_accounts: set[int] | None = None) -> tuple[dict | None, float]:
    """从待执行任务（按 id 升序）里挑第一条「它的账号已过同号间隔」的。

    task 需要的键：account_id、last_post_ts（账号上次进入发表的时间戳，可空）、same_gap（秒，可空=默认）。
    返回 (任务, 0) 或 (None, 最早还要等几秒)。
    """
    busy_accounts = busy_accounts or set()
    wait = float("inf")
    for t in tasks:
        if t["account_id"] in busy_accounts:
            continue
        last = t.get("last_post_ts") or 0
        gap = t.get("same_gap") or SAME_GAP_DEFAULT_SEC
        ready_at = last + gap
        if ready_at <= now_ts:
            return t, 0.0
        wait = min(wait, ready_at - now_ts)
    return None, (0.0 if wait == float("inf") else wait)
