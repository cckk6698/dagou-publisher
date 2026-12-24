"""发布前总检查：排队前把每条任务看一遍，列出要注意的。只提醒，不替用户拦（平台明确不收的在 copytext / schedule 里已经拦了）。

画面大小和时长：有 ffmpeg 用 ffmpeg，没有就自己读 mp4 / mov 文件头，读不出就说读不出。
"""
from __future__ import annotations

import struct
from pathlib import Path

from . import copytext, media, platforms

_seen: dict = {}
VERTICAL = {"sph", "douyin", "kuaishou", "xiaohongshu"}


def _boxes(f, end: int):
    while f.tell() + 8 <= end:
        at = f.tell()
        size, kind = struct.unpack(">I4s", f.read(8))
        head = 8
        if size == 1:
            size, head = struct.unpack(">Q", f.read(8))[0], 16
        if size == 0:
            size = end - at
        if size < head:
            return
        yield kind, at + head, at + size
        f.seek(at + size)


def mp4_info(path) -> dict | None:
    """读 mp4 / mov 文件头里的画面大小和时长。"""
    out = {"w": 0, "h": 0, "duration": 0.0}
    with open(path, "rb") as f:
        total = f.seek(0, 2)
        f.seek(0)
        moov = next(((a, b) for k, a, b in _boxes(f, total) if k == b"moov"), None)
        if not moov:
            return None
        f.seek(moov[0])
        traks = []
        for k, a, b in _boxes(f, moov[1]):
            if k == b"mvhd":
                f.seek(a)
                d = f.read(32)
                scale, dur = struct.unpack(">IQ", d[20:32]) if d[0] else struct.unpack(">II", d[12:20])
                out["duration"] = dur / scale if scale else 0
            elif k == b"trak":
                traks.append((a, b))
        for a, b in traks:
            f.seek(a)
            for k, x, _y in _boxes(f, b):
                if k == b"tkhd":
                    f.seek(x)
                    d = f.read(96)
                    o = 88 if d[0] else 76
                    m = struct.unpack(">4i", d[o - 36:o - 28] + d[o - 24:o - 16])   # 旋转矩阵 a b c d
                    w, h = (v >> 16 for v in struct.unpack(">II", d[o:o + 8]))
                    if w and h:
                        out["w"], out["h"] = (h, w) if m[0] == 0 and m[1] else (w, h)
    return out if out["w"] and out["duration"] else None


def video_info(path: str) -> dict | None:
    """{w, h, duration, bytes}；读不出 → None。同一个文件只读一次。"""
    try:
        st = Path(path).stat()
    except OSError:
        return None
    key = (path, st.st_size, st.st_mtime_ns)
    if key not in _seen:
        got = None
        for how in ([media.probe] if media.find_ffmpeg() else []) + [mp4_info]:
            try:
                got = got or how(path)
            except (RuntimeError, OSError, struct.error):
                pass
        _seen[key] = got and {"w": got["w"], "h": got["h"], "duration": got["duration"], "bytes": st.st_size}
    return _seen[key]


def _hms(sec: float) -> str:
    m, s = divmod(round(sec), 60)
    return f"{m} 分 {s} 秒" if m else f"{s} 秒"


def check(row: dict, path: str, account: dict) -> list[dict]:
    """返回 [{ok, name, text, tip}]。row 是发布计划里的一条。tip = 只是说明一下，不算有问题。"""
    p, out = platforms.of(account), []

    def say(name: str, ok: bool, text: str, tip: bool = False) -> None:
        out.append({"name": name, "ok": ok, "text": text, "tip": tip})

    if account.get("login_state") == "expired":
        say("登录", False, "登录失效了，轮到这条会失败，先重新扫码")
    v = video_info(path)
    if not v:
        say("视频", False, "读不出画面大小和时长，发之前自己看一眼能不能正常播放")
    else:
        w, h = v["w"], v["h"]
        bad = []
        if min(w, h) < 720:
            bad.append("不到 720P，会不够清晰")
        if w > h and p.code in VERTICAL and not row["fit"]:
            bad.append("是横屏，竖屏更合适，可以勾「适配竖屏」" if p.code != platforms.SPH else "是横屏，视频号竖屏更合适")
        say("尺寸", not bad, f"{w}×{h}" + ("，" + "；".join(bad) if bad else ""))
        d = v["duration"]
        bad = f"超过{p.name}的上限 {_hms(p.max_sec)}" if p.max_sec and d > p.max_sec else "超过 15 分钟，有的账号没有长视频权限" if d > 900 and p.code != "bilibili" else "太短，可能不推荐" if d < 5 else ""
        say("时长", not bad, _hms(d) + (f"，{bad}" if bad else ""))
        gb = v["bytes"] / 2**30
        if p.max_gb and gb > p.max_gb:
            say("大小", False, f"{gb:.1f} GB，超过{p.name}的 {p.max_gb:g} GB")
    say("封面", bool(row["cover"]), row["cover_src"] if row["cover"] else "没有设，会用平台默认的画面。可以到「素材库」做一张", not row["cover"])
    words = copytext.risky("\n".join(filter(None, (row["post_title"], row["short_title"], row["descr"], row["topics"], row["comment"]))))
    say("用词", not words, "没有发现禁用词" if not words else "可能被平台限流：" + "、".join(words))
    say("AI 声明", bool(row["ai"]), "会勾上" if row["ai"] else "没有勾。视频是 AI 做的就要勾，不勾可能被限流", not row["ai"])
    if row["publish_at"]:
        say("定时", True, f"{row['publish_at']}，到点由{p.name}自己发，电脑可以关")
    return out

