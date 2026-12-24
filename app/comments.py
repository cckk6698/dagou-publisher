"""评论：在各平台自己的评论管理页里读，用户点了「回复」才替他回那一条。

读：打开评论管理页，点开作品，页面自己会加载评论，我们只听它加载的内容，不自己拼请求。
只点开评论数变了的作品（最近的十几条），一次最多 MAX_WORKS 条。
回：重新打开那条作品，按人名和内容找到那一条，填好、读回核对，再点一次发送。只点一次；
找不到、有两条一模一样分不清、内容没填对，都不发。点了没看到结果记「结果未确认」，不重发。
小红书的网页后台没有评论管理，读不到。
"""
from __future__ import annotations

import datetime as dt
import logging
import re
import time
from urllib.parse import unquote

from playwright.async_api import Error, Locator, Page

from . import creator, db, platforms, schedule
from .session import SEL

log = logging.getLogger("sph.comments")
MAX_WORKS = 5
MAX_LEN = 100          # 几个平台里最短的上限附近，留点余量
UNSURE = "结果未确认"
OPEN_SEC = 60
SEND_SEC = 15


class CommentsError(RuntimeError):
    pass


def _at(sec) -> str | None:
    try:
        return schedule.fmt(dt.datetime.fromtimestamp(int(sec), schedule.BJ))
    except (TypeError, ValueError, OSError):
        return None


def _n(v) -> int:
    try:
        return int(v or 0)
    except (TypeError, ValueError):
        return 0


def _row(cid, name, text, at, parent="", avatar="", likes=0, replies=0, mine=False) -> dict:
    return {"comment_id": str(cid), "parent_id": str(parent or ""), "user_name": (name or "").strip(), "avatar": avatar or "", "text": (text or "").strip(),
            "at": at, "likes": _n(likes), "replies": _n(replies), "mine": int(bool(mine))}


# ---------- 各平台的数据长什么样（2026-12-24 真实页面实测） ----------
def parse_douyin(b: dict) -> list[dict]:
    """评论页有两种数据：平时是 comments，另一种是 comment_info_list，都见过。"""
    out = []
    for c in b.get("comments") or []:
        u = c.get("user") or {}
        text = c.get("text") or ("[图片]" if c.get("image_list") else "")
        out.append(_row(c["cid"], u.get("nickname"), text, _at(c.get("create_time")), avatar=next(iter((u.get("avatar_thumb") or {}).get("url_list") or []), ""),
                        likes=c.get("digg_count"), replies=c.get("reply_comment_total"), mine="作者" in str(c.get("label_text") or "")))
    for c in b.get("comment_info_list") or []:
        u = c.get("user_info") or {}
        text = c.get("text") or ("[图片]" if c.get("image_list") else "")
        out.append(_row(c["comment_id"], u.get("screen_name"), text, _at(c.get("create_time")), avatar=u.get("avatar_url"), likes=c.get("digg_count"),
                        replies=c.get("reply_count"), mine=c.get("is_author")))
    return out


def parse_kuaishou(b: dict) -> list[dict]:
    out = []
    for c in (b.get("data") or {}).get("list") or []:
        parent = c.get("replyTo")
        out.append(_row(c["commentId"], c.get("authorName"), c.get("content"), _at(_n(c.get("timestamp")) // 1000), parent if _n(parent) else "", c.get("headurl"),
                        c.get("likedCount"), c.get("subCommentCount"), c.get("isAuthor") or c.get("author") is True))
    return out


def parse_sph(b: dict) -> list[dict]:
    out = []
    for c in (b.get("data") or {}).get("comment") or []:
        subs = c.get("levelTwoComment") or []
        out.append(_row(c["commentId"], c.get("commentNickname"), c.get("commentContent"), _at(c.get("commentCreatetime")), "", c.get("commentHeadurl"),
                        c.get("commentLikeCount"), len(subs)))
        out += [_row(s["commentId"], s.get("commentNickname"), s.get("commentContent"), _at(s.get("commentCreatetime")), c["commentId"], s.get("commentHeadurl"),
                     s.get("commentLikeCount")) for s in subs]
    return out


PARSE = {"douyin": parse_douyin, "kuaishou": parse_kuaishou, "sph": parse_sph}


def _dig(body, path: str) -> list:
    for k in path.split("."):
        body = body.get(k) if isinstance(body, dict) else None
    return body if isinstance(body, list) else []


def supported(account: dict) -> bool:
    p = platforms.of(account)
    return "comments" in p.supports and p.code in PARSE and "comments" in SEL


def changed_works(aid: int) -> list[dict]:
    """平台显示的评论数和上次读的时候不一样的作品，新的在前。"""
    return db.q(f"""SELECT w.object_id, w.comments FROM works w LEFT JOIN comments_sync s ON s.account_id=w.account_id AND s.object_id=w.object_id
                    WHERE w.account_id=? AND w.gone=0 AND w.state='published' AND {db._SHOWN} AND w.comments<>COALESCE(s.n, 0)
                    ORDER BY w.publish_at DESC LIMIT ?""", (aid, MAX_WORKS))


def store(aid: int, oid: str, rows: list[dict], n: int, first: bool, self_names: set[str] = frozenset()) -> int:
    """存评论，返回新的有几条（不算自己发的）。第一次读一条作品时，老评论不算新的。"""
    new, old = 0, schedule.fmt(schedule.beijing_now() - dt.timedelta(days=3))
    with db.conn() as c:
        for r in rows:
            mine = r["mine"] or int(r["user_name"] in self_names)
            seen = int(mine or first and (r["at"] or "") < old)
            cur = c.execute("""INSERT OR IGNORE INTO comments(account_id, object_id, comment_id, parent_id, user_name, avatar, text, at, likes, replies, mine, seen)
                               VALUES(?,?,?,?,?,?,?,?,?,?,?,?)""",
                            (aid, oid, r["comment_id"], r["parent_id"], r["user_name"], r["avatar"], r["text"], r["at"], r["likes"], r["replies"], mine, seen))
            if cur.rowcount == 1:
                new += not seen
            else:
                c.execute("UPDATE comments SET likes=?, replies=?, text=?, avatar=? WHERE account_id=? AND comment_id=?",
                          (r["likes"], r["replies"], r["text"], r["avatar"], aid, r["comment_id"]))
        c.execute("""INSERT INTO comments_sync(account_id, object_id, n) VALUES(?,?,?)
                     ON CONFLICT(account_id, object_id) DO UPDATE SET n=excluded.n, at=datetime('now','localtime')""", (aid, oid, n))
    return new


class Desk:
    """一个平台的评论管理页。"""

    def __init__(self, page: Page, code: str):
        self.page, self.code, self.C = page, code, SEL["comments"][code]
        self.works: list[dict] = []           # 页面加载出来的作品，顺序和页面上一样：{"ids": {…}}
        self.loaded: list[tuple[str, dict]] = []   # (请求里带的作品标识, 评论数据)
        page.on("response", self._hear)

    async def _hear(self, r) -> None:
        path = r.url.split("?", 1)[0]
        kind = "works" if self.C["list_api"] in path else "comments" if re.search(self.C["api"], path) else ""
        if not kind or r.request.method == "OPTIONS":
            return
        try:
            body = await r.json()
        except Exception:  # noqa: BLE001  页面已跳走
            return
        if kind == "comments":
            self.loaded.append((unquote(f"{r.url} {r.request.post_data or ''}"), body))
            return
        for it in _dig(body, self.C["list_path"]):
            ids = {str(it[k]) for k in self.C["ids"] if it.get(k)}
            if ids and not any(ids & w for w in self.works):
                self.works.append(ids)

    async def _until(self, ok, sec: float) -> bool:
        end = time.monotonic() + sec
        while time.monotonic() < end:
            if ok():
                return True
            await self.page.wait_for_timeout(400)
        return False

    async def open(self) -> None:
        try:
            await self.page.goto(self.C["url"], wait_until="commit")
        except Error as e:
            raise CommentsError("打不开评论管理页，看看网络") from e
        pick = self.C.get("picker")
        end = time.monotonic() + OPEN_SEC
        while time.monotonic() < end:
            if self.works and not pick or pick and await creator.find(self.page, pick):
                break
            if re.search(r"login|passport", self.page.url):
                raise CommentsError("登录已失效，请重新扫码")
            await self.page.wait_for_timeout(500)
        else:
            raise CommentsError("评论管理页没加载出来，可能网络慢，过一会再试")
        await self.page.wait_for_timeout(1500)

    async def pick(self, oid: str) -> dict | None:
        """点开一条作品，返回它的评论数据；不在列表里（太旧）返回 None。"""
        items = self.page.locator(self.C["item"])
        if self.C.get("picker"):
            await self.page.wait_for_timeout(1200)     # 上一次选完，列表可能还在收起来的半路上
            if not (await items.count() and await items.first.is_visible()):
                await self.page.locator(self.C["picker"]).first.click(timeout=8000)
                await self.page.wait_for_timeout(1000)
            await self._until(lambda: self.works, 15)
            await self.page.wait_for_timeout(1500)
        i = next((i for i, ids in enumerate(self.works) if oid in ids), None)
        for _ in range(16):      # 列表重新打开时是一条一条画出来的
            if i is None or i < await items.count():
                break
            await self.page.wait_for_timeout(500)
        if i is None or i >= await items.count():
            return None
        ids = self.works[i]
        self.loaded.clear()
        await items.nth(i).click(timeout=8000)
        hit = lambda: next((b for sent, b in self.loaded if any(x in sent for x in ids)), None)  # noqa: E731
        if not await self._until(hit, 12):
            # 点的这条本来就开着，页面不会再加载一遍：换一条再点回来
            if len(self.works) > 1 and not self.loaded:
                other = 1 if i == 0 else 0
                if self.C.get("picker") and not await items.first.is_visible():
                    await self.page.locator(self.C["picker"]).first.click(timeout=8000)
                    await self.page.wait_for_timeout(1500)
                await items.nth(other).click(timeout=8000)
                await self.page.wait_for_timeout(2500)
                if self.C.get("picker") and not await items.first.is_visible():
                    await self.page.locator(self.C["picker"]).first.click(timeout=8000)
                    await self.page.wait_for_timeout(1500)
                await items.nth(i).click(timeout=8000)
                await self._until(hit, 12)
        got = hit()
        if got is None:
            raise CommentsError("点开了作品，但没等到它的评论")
        await self.page.wait_for_timeout(1200)
        return got

    # ---------- 回复 ----------
    async def node(self, c: dict) -> Locator:
        """页面上的那一条评论。认不准就不回。"""
        if "node_id" in self.C:
            loc = self.page.locator(self.C["node_id"].format(id=c["comment_id"]))
            if await loc.count() == 1:
                return loc
            raise CommentsError("页面上没找到这条评论（可能删了，或太靠后），没有回复")
        hits = []
        for n in await self.page.locator(self.C["node"]).all():
            name = (await n.locator(self.C["name"]).first.inner_text()).strip()
            if _plain(name) == _plain(c["user_name"]) and _plain(await n.locator(self.C["text"]).first.inner_text()) == _plain(c["text"]):
                hits.append(n)
        if len(hits) == 1:
            return hits[0]
        raise CommentsError("有两条一模一样的评论，分不清是哪一条，请到平台上回" if hits else "页面上没找到这条评论（可能删了，或太靠后），没有回复")

    async def reply(self, c: dict, text: str, dry: bool = False) -> str:
        """返回证据；没发出去抛 CommentsError。"""
        n = await self.node(c)
        await n.scroll_into_view_if_needed(timeout=5000)
        await n.locator(self.C["reply_btn"]).first.click(timeout=8000)
        box = n.locator(self.C["box"]).first
        await box.wait_for(state="visible", timeout=8000)
        await box.click(timeout=5000)
        await self.page.keyboard.insert_text(text)
        await self.page.wait_for_timeout(600)
        got = await box.evaluate("e => 'value' in e ? e.value : e.innerText")
        if re.sub(r"\s", "", got) != re.sub(r"\s", "", text):
            raise CommentsError("回复没有完整填进去，没有发送")
        send = n.locator(self.C["send_btn"]).first
        if not await send.is_visible():
            raise CommentsError("没找到发送按钮，没有发送")
        if dry:
            return "演练：填好了，没有发送"
        heard: list[dict] = []

        async def hear(r) -> None:
            path = r.url.split("?", 1)[0]
            if r.request.method == "POST" and re.search("comment|reply", path, re.I) and not any(x in path for x in self.C["not_send"]):
                try:
                    heard.append(await r.json())
                except Exception:  # noqa: BLE001
                    pass

        self.page.on("response", hear)
        try:
            await send.click(timeout=5000, no_wait_after=True)
        except Error as e:
            self.page.remove_listener("response", hear)
            raise CommentsError(f"{UNSURE}：点发送时页面没反应，可能已经发出，请先到平台看一眼") from e
        end = time.monotonic() + SEND_SEC
        try:
            while time.monotonic() < end:
                await self.page.wait_for_timeout(500)
                for b in heard:
                    code = next((b[k] for k in ("errCode", "status_code", "result", "code") if isinstance(b, dict) and k in b), None)
                    if code == self.C["ok_code"]:
                        return "平台返回成功"
                    if code is not None:
                        why = next((str(b[k]) for k in ("errMsg", "status_msg", "error_msg", "message", "msg") if b.get(k)), "")
                        raise CommentsError(f"平台没有接受这条回复：{why or code}")
        except Error as e:   # 点了发送之后窗口没了
            raise CommentsError(f"{UNSURE}：点了发送后窗口关了，可能已经发出，请先到平台看一眼") from e
        finally:
            self.page.remove_listener("response", hear)
        raise CommentsError(f"{UNSURE}：点了发送，没看到平台的结果，可能已经发出，请先到平台看一眼")


def _plain(s: str) -> str:
    """表情在页面上是图片，读不出来；只比字。"""
    return re.sub(r"\[[^\[\]]{1,6}\]|\s", "", s or "")


async def read(page: Page, account: dict, say=lambda _s: None) -> int:
    """读评论数变了的作品。返回新评论条数。"""
    aid, code = account["id"], platforms.of(account).code
    todo = changed_works(aid)
    if not supported(account) or not todo:
        return 0
    desk, new = Desk(page, code), 0
    await desk.open()
    names = {x for x in (account.get("sph_name"),) if x}
    for w in todo:
        first = not db.q1("SELECT 1 x FROM comments_sync WHERE account_id=? AND object_id=?", (aid, w["object_id"]))
        say(f"读评论（{w['comments']} 条）")
        body = await desk.pick(w["object_id"])
        # 太旧的不在列表里：记下数字，免得每次都来找
        new += store(aid, w["object_id"], PARSE[code](body) if body else [], w["comments"], first, names)
        if await creator.needs_human(page, code):
            raise CommentsError(f"{platforms.of(account).name}要求安全验证，停下了。到「账号管理」点这个账号自己完成")
        await page.wait_for_timeout(1500)
    if new:
        p = platforms.of(account)
        db.add_event("comment", f"{new} 条新评论：{p.name} · {account['nickname']}", "到「作品管理 → 评论」看和回复", account_id=aid)
    return new


async def reply(page: Page, account: dict, cid: int, text: str, dry: bool = False) -> str:
    c = db.q1("SELECT * FROM comments WHERE id=?", (cid,))
    desk = Desk(page, platforms.of(account).code)
    await desk.open()
    if await desk.pick(c["object_id"]) is None:
        raise CommentsError("这条作品太旧，评论页的列表里没有它，请到平台上回")
    return await desk.reply(c, text, dry)


def listing(aids: list[int] | None = None, unread: bool = False, limit: int = 300) -> list[dict]:
    where, args = ["c.parent_id=''"], []
    if aids is not None:
        where.append(f"c.account_id IN ({','.join('?' * len(aids)) or 'NULL'})")
        args += aids
    if unread:
        where.append("c.mine=0 AND c.seen=0")
    rows = db.q(f"""SELECT c.*, a.nickname, a.platform, w.short_title, w.descr, w.url FROM comments c JOIN accounts a ON a.id=c.account_id
                    LEFT JOIN works w ON w.account_id=c.account_id AND w.object_id=c.object_id
                    WHERE {' AND '.join(where)} ORDER BY c.at DESC LIMIT ?""", (*args, limit))
    subs: dict = {}
    for s in db.q("SELECT account_id, parent_id, user_name, text, at, mine FROM comments WHERE parent_id<>'' ORDER BY at"):
        subs.setdefault((s["account_id"], s["parent_id"]), []).append(s)
    for r in rows:
        r["work"] = r.pop("short_title") or r.pop("descr") or ""
        r.pop("descr", None)
        r["subs"] = subs.get((r["account_id"], r["comment_id"]), [])
    return rows
