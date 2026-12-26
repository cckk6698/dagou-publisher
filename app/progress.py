"""发布进度和失败说明。只给界面看，不影响发布本身。

- 百分比 = 做完的步数 / 总步数；上传那一步按平台页面上自己显示的百分比往里折算，页面上读不到就只按步数，不估。
- 失败说明：把报错翻成人话，分三句：为什么、发出去没有、接下来怎么做。
"""
from __future__ import annotations

import os
import re
import time

from . import db, direct, platforms

LAST = "发布"
UPLOADING = ("上传视频", "填标题", "填描述", "打话题", "等视频传完")   # 边传边填，这几步都可能还在传
NOW: dict[int, dict] = {}   # 任务 id → {"steps", "i", "up"}；做完或失败后留着，重试时覆盖

# 页面上自己显示的上传百分比：只认旁边写着「上传 / 传输」的，免得把别的百分号当进度
READ_UP = """words => { const re = /(\\d{1,3}(?:\\.\\d+)?)\\s*%/, has = new RegExp(words);
  const scan = root => { for (const e of root.querySelectorAll('*')) {
      if (e.shadowRoot) { const r = scan(e.shadowRoot); if (r !== null) return r; }
      if (['SCRIPT', 'STYLE'].includes(e.tagName)) continue;
      const own = [...e.childNodes].filter(n => n.nodeType === 3).map(n => n.data).join('');
      const near = own.trim() ? (e.innerText || '') : '', m = near.length < 60 && near.match(re);
      if (!m || !e.getClientRects().length || +m[1] > 100) continue;
      for (let p = e, i = 0; p && i < 5; p = p.parentElement, i++) {
        const t = p.innerText || ''; if (t.length > 300) break; if (has.test(t)) return +m[1]; } }
    return null; };
  return scan(document); }"""


def begin(tid: int, steps: list[str]) -> None:
    NOW[tid] = {"steps": [*steps, LAST], "i": 0, "up": None}


def at(tid: int, name: str) -> None:
    """走到哪一步。只往前走；不在单子里的步骤不动。"""
    p = NOW.get(tid)
    if p and name in p["steps"] and (i := p["steps"].index(name)) > p["i"]:
        p.update(i=i, up=None)


def again(tid: int) -> None:
    """从头再来（上传失败自动重传）。"""
    if p := NOW.get(tid):
        p.update(i=0, up=None, file=None)


def uploading(tid: int, aid: int, path) -> None:
    """开始传了：记下文件多大、这个窗口此前已经上传过多少，用来算速度和还要多久。"""
    p, r = NOW.get(tid), direct.RELAYS.get(aid)
    if p and r:
        p["file"] = (r, r.sent, os.path.getsize(path))


def _pace(p: dict) -> dict:
    """真实上传速度和还要多久。只在传视频的几步里有；没有数到就不显示，不估。"""
    if not p.get("file") or p["steps"][p["i"]] not in UPLOADING:
        return {"speed": None, "left": None}
    got: dict = {}
    r, before, size = p["file"]
    v, done = r.speed(), min(size, r.sent - before)
    if done < size * 0.02 and not p["up"] or (p["up"] or 0) >= 99 or done >= size:   # 刚开始，或已经传完在等平台处理
        return {"speed": None, "left": None}
    if not p["up"]:
        got["up"] = min(99, round(done / size * 100))   # 平台页面没写百分比，用真实传出去的字节数
    rest = size * (1 - p["up"] / 100) if p["up"] else size - done
    return {**got, "speed": round(v), "left": round(rest / v) if v > 10240 else None}


async def read_upload(page, tid: int, words: str) -> None:
    """读一次平台自己显示的上传百分比。读不到就算了。"""
    p = NOW.get(tid)
    if not p:
        return
    for f in page.frames:
        try:
            v = await f.evaluate(READ_UP, words)
        except Exception:  # noqa: BLE001  页面正在跳转
            continue
        if v is not None:
            p["up"] = max(v, p["up"] or 0)
            return


def get(t: dict) -> dict | None:
    p = NOW.get(t["id"])
    if not p or t["state"] in ("queued", "paused", "cancelled") and not t.get("running"):
        return None
    n, i = len(p["steps"]), p["i"]
    r = {"up": None if p["up"] is None else round(p["up"]), **_pace(p)}
    pct = 100 if t["state"] == "done" else min(99, int((i + (r["up"] or 0) / 100) / n * 100))
    return {"pct": pct, "step": i + 1, "total": n, "name": p["steps"][i], **r}


# ---------------- 失败说明 ----------------
RETRY = "处理好后点「重试」"
RULES: list[tuple[str, str, str]] = [   # 报错里有什么 → 为什么、怎么办；从上往下第一条命中的算
    (r"登录.{0,3}失效|need_scan", "这个账号的登录过期了", "到「账号管理」右键这个账号重新扫码，再点「重试」"),
    (r"软件被关掉|队列被停止", "发到一半，软件被关掉或队列被停止了", "点「重试」会从头再发一遍，发完之前别关软件"),
    (r"窗口被关掉", "发到一半，平台的页面被关掉了", "点「重试」会从头再发一遍"),
    (r"登记为没发出去", "你登记为没有发出去", "点「重试」会从头再发一遍"),
    (r"核对过了", "点了发布，但平台没有发出去", "点「重试」会从头再发一遍"),
    (r"安全验证超时|没有完成扫码验证|没有完成.*同意|分钟没有完成", "平台要求本人验证或同意，时间内没有完成", "点「重试」，页面弹出验证时在「正在发布」里完成它"),
    (r"分钟没有点发布|登记为没有发布", "填好了，但没有点发布", "点「重试」，填好后在「正在发布」里点「发布」"),
    (r"素材文件不存在", "找不到视频文件，可能被移动、改名或删除了", "把视频放回原来的位置，或重新拖进来再发"),
    (r"封面图片(不存在|打不开)", "找不到或打不开封面图片", "重新选一张封面再发。从微信拖来的图可能会被微信清理，先另存一份"),
    (r"视频检查没通过", "视频文件没通过检查", "用播放器看一下视频是否正常，或重新导出后再发"),
    (r"重传了一次还是不行", "视频传到一半失败了，自动重传一次也没成功，多半是网络不稳", "先看看网络（开着代理的话换个线路，或在代理里让国内网站直连），再点「重试」"),
    (r"上传失败|格式不支持|文件过大", "平台没有收下这个视频", "看看网络、视频格式和大小，再点「重试」"),
    (r"传完超时|转码超时", "等了很久，视频还没传完", "网络可能太慢。换个时间或关掉别的下载，再点「重试」"),
    (r"打不开.{0,8}(发布|发表)页|ERR_|无法访问", "平台的页面打不开，多半是网络问题", "先看看网页能不能上，再点「重试」"),
    (r"上传框不见|set_input_files", "平台页面反应太慢，视频没放进去", "关掉不用的账号后台和别的大软件，再点「重试」"),
    (r"Timeout|超时", "平台页面反应太慢，软件等不到", "关掉不用的账号后台和别的大软件，再点「重试」"),
    (r"正在扫码|正在同步|占用|正在使用", "这个账号当时正被别的操作用着", "等那边结束，再点「重试」"),
    (r"上传入口|上传控件|没找到对应位置|找不到.*重新校准|入口可能改版", "页面和软件认识的不一样，可能是平台改版，或账号没有发布权限",
     "先在「账号管理」打开它的后台，看自己能不能正常发；能的话把这条的「日志」截图发给我"),
]


def explain(t: dict) -> dict | None:
    if t["state"] != "failed":
        return None
    err = (t.get("error") or "").strip()
    name = platforms.of(t).name if t.get("platform") else "平台"
    unsure = db.UNCONFIRMED_MARK in err
    hit = next(((w, n) for r, w, n in RULES if re.search(r, err)), None)
    raw = re.sub(r"^(\w*(Error|Exception)):\s*", "", err)
    raw = re.sub(r"（[^（）]*重新校准[^（）]*）|（截图 [^（）]*）", "", raw).splitlines()[0] if raw else ""
    why, todo = hit or (raw or "没有记下原因", f"按上面说的改好，再点「重试」")
    if not hit and re.match(r"[A-Za-z]\w*(:|$)", err):   # 程序自己的错，原文对用户没用
        why, todo = "软件在这一步出错了", "先点「重试」；还是不行，把这条的「日志」截图发给我"
    if "演练" in err:
        return {"why": "这是演练，只填写不发布", "sent": "没有发出去", "todo": ""}
    if name == "视频号" and "窗口被关掉" in err and not unsure:   # 老版本记的，那时没分清是谁点的
        unsure = True
    if not unsure:
        return {"why": why, "sent": "没有发出去", "todo": todo}
    try:
        old = time.time() - time.mktime(time.strptime(t.get("updated_at") or "", "%Y-%m-%d %H:%M:%S")) > 2 * 3600
    except ValueError:
        old = True
    maybe = "，多半没有，软件没有点过发布" if "没有点过发布" in err else ""
    return {"why": why if hit else "没看到平台的成功提示", "unsure": True, "sent": ("没能核对出来" if old else "软件正在自己核对") + maybe,
            "todo": f"软件没能在{name}作品列表里查清楚。你到平台看一眼，再点「已发布」或「没发布」" if old else
                    f"软件会隔几分钟到{name}作品列表里找一次，找到了自动改成「已完成」，最晚一小时给结论，先别重试。你已经知道结果的话，直接点「已发布」或「没发布」"}
