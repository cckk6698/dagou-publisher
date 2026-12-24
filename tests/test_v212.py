"""0.21.2：上传失败就停住并自动重传一次；快手、小红书、抖音的作品同步。"""
import asyncio
import json
from pathlib import Path

import pytest

from app import creator, db, platforms, progress, server, works
from tests.test_core import tmpdb  # noqa: F401


def _assist(monkeypatch, outcomes):
    """outcomes：每次填写时上传的结果。返回 (Assist, 走过的步骤)。"""
    a = creator.Assist.__new__(creator.Assist)
    a.tid, a.p, a.job = 1, platforms.get("douyin"), {}
    a.missed, a.whys, a.phase, a.message = ["旧的"], {"旧的": "x"}, "filling", ""
    done = []

    async def snap(*_a):
        return "图"

    async def nop(*_a):
        return None

    async def once():
        done.append("填")
        if e := outcomes.pop(0):
            raise e
        done.append("封面")
    a.page, a.snap, a.pause, a._fill = None, snap, nop, once
    monkeypatch.setattr(db, "log", lambda *_a: None)
    progress.begin(1, ["打开平台页面", "上传视频", "等视频传完"])
    progress.at(1, "等视频传完")
    return a, done


def test_upload_failure_retries_once_from_start(monkeypatch):
    a, done = _assist(monkeypatch, [creator.UploadFailed("抖音页面提示上传失败"), None])
    asyncio.run(a.fill())
    assert done == ["填", "填", "封面"] and a.missed == [] and progress.NOW[1]["i"] == 0


def test_upload_failure_twice_is_failed_and_plain(monkeypatch):
    bad = creator.UploadFailed("抖音页面提示上传失败")
    a, done = _assist(monkeypatch, [bad, bad])
    with pytest.raises(creator.UploadFailed) as e:
        asyncio.run(a.fill())
    assert done == ["填", "填"]          # 后面的封面、声明都没有做
    r = progress.explain({"id": 1, "state": "failed", "error": str(e.value), "platform": "douyin"})
    assert "网络" in r["why"] and r["sent"] == "没有发出去" and "重试" in r["todo"]


def test_upload_timeout_does_not_wait_again(monkeypatch):
    a, done = _assist(monkeypatch, [creator.UploadFailed("等视频传完超时")])
    with pytest.raises(creator.UploadFailed):
        asyncio.run(a.fill())
    assert done == ["填"]


def test_reasons_have_no_english():
    assert creator.plain(Exception("Locator.click: Timeout 5000ms exceeded.\nCall log")).isascii() is False
    assert "Timeout" not in creator.plain(Exception("Locator.click: Timeout 5000ms exceeded."))
    assert creator.plain(creator.CreatorError("封面窗口没有关上")) == "封面窗口没有关上"


# ---------------- 作品同步 ----------------
KS = {"result": 1, "data": {"total": 2, "nextCursor": "1", "list": [
    {"workId": "k1", "title": "标题 #话题 ", "publishCoverUrl": "https://x/1.jpg", "playCount": 2899, "likeCount": 11, "commentCount": 2,
     "uploadTime": 1797335474200, "durationSecond": 17}, {"workId": "k2", "title": "二", "uploadTime": 1797335400999}]}}
XHS = {"success": True, "data": {"page": -1, "tags": [{"checked": True, "notes_count": 1}], "notes": [
    {"id": "x1", "display_title": "示例标题", "time": "2026-12-23 15:23", "visible_time": 1798010695, "schedule_post_time": 0, "permission_code": 0,
     "likes": 1, "view_count": 7, "comments_count": 3, "collected_count": 4, "shared_count": 5, "video_info": {"duration": 44},
     "images_list": [{"url": "http://a/b"}]}]}}


def test_kuaishou_and_xiaohongshu_rows():
    items, total, _ = works.ks_page(KS)
    r = works.ks_item(items[0])
    assert total == 2 and (r["object_id"], r["views"], r["likes"], r["comments"], r["duration"]) == ("k1", 2899, 11, 2, 17)
    assert r["created_at"] == "2026-12-15 19:51" and r["descr"] == "标题 #话题"
    items, total, more = works.xhs_page(XHS)
    r = works.xhs_item(items[0])
    assert (total, more, r["views"], r["forwards"], r["favs"], r["visible_type"]) == (1, False, 7, 5, 4, 1)
    assert r["created_at"] == "2026-12-23 15:24" and r["cover_url"] == "https://a/b" and r["state"] == "published"
    assert works.xhs_item({**items[0], "schedule_post_time": 1798010695}, now=1798000000)["state"] == "scheduled"
    assert works.ks_item({}) is None and works.xhs_item("坏") is None


@pytest.mark.parametrize("fn,bad", [(works.ks_page, {"result": 109, "message": "请登录"}), (works.xhs_page, {"success": False, "msg": "x"}),
                                    (works.ks_page, {"result": 1, "data": {}}), (works.xhs_page, []), (works.ks_page, None)])
def test_other_pages_reject_unknown(fn, bad):
    with pytest.raises(works.SyncError):
        fn(bad)


class _Resp:
    def __init__(self, url, body):
        self.url, self.body = url, body
        self.request = type("R", (), {"method": "POST"})()

    async def json(self):
        return self.body


class _Page:
    def __init__(self, url, pages):
        self.api, self.todo, self.h, self.url = url, list(pages), [], ""

    def on(self, _e, fn):
        self.h.append(fn)

    def remove_listener(self, _e, fn):
        self.h.remove(fn)

    def _next(self):
        if self.todo:
            for fn in self.h:
                fn(_Resp("https://x/other", {}))
                fn(_Resp("https://x" + self.api, self.todo[0]))
            self.todo.pop(0)

    async def goto(self, url, **_k):
        self.url = url
        self._next()

    async def evaluate(self, *_a):
        self._next()

    async def wait_for_timeout(self, _ms):
        return None


def _ks(ids, total):
    return {"result": 1, "data": {"total": total, "list": [{"workId": i, "uploadTime": 1797335474200} for i in ids]}}


def test_read_other_pages_until_total(monkeypatch):
    api = works.SEL["kuaishou"]["works"]["api_path"]
    r = asyncio.run(works.read_other(_Page(api, [_ks("ab", 3), _ks("c", 3)]), "kuaishou"))
    assert len(r["rows"]) == 3 and r["complete"] and not r["note"]
    r = asyncio.run(works.read_other(_Page(api, [_ks("ab", 3)]), "kuaishou"))   # 滚不出更多：不能当成读完，免得误标已删
    assert len(r["rows"]) == 2 and not r["complete"] and "2" in r["note"]
    r = asyncio.run(works.read_other(_Page(api, [_ks("", 0)]), "kuaishou"))
    assert r["rows"] == [] and r["complete"]


def test_read_other_need_login_and_verify(monkeypatch):
    monkeypatch.setattr(works, "OTHER_WAIT_SEC", 0.01)
    say = {"login": "need_scan", "human": False}

    async def st(*_a):
        return say["login"]

    async def hu(*_a):
        return say["human"]
    monkeypatch.setattr(creator, "login_status", st)
    monkeypatch.setattr(creator, "needs_human", hu)
    with pytest.raises(works.NeedLogin):
        asyncio.run(works.read_other(_Page("/没有", []), "xiaohongshu"))
    say.update(login="unknown")
    with pytest.raises(works.SyncError, match="没等到"):
        asyncio.run(works.read_other(_Page("/没有", []), "xiaohongshu"))
    say.update(human=True)
    with pytest.raises(works.SyncError, match="安全验证"):
        asyncio.run(works.read_other(_Page("/没有", []), "xiaohongshu"))


def test_all_platforms_sync_on_their_own(tmpdb, monkeypatch):  # noqa: F811
    sel = json.loads((Path(works.__file__).parents[1] / "selectors.json").read_text(encoding="utf-8"))
    for p in platforms.PLATFORMS.values():
        if p.code == "weibo":  # 用户的号还没有视频，没见过数据格式，没接
            assert "works" not in p.supports
            continue
        assert "works" in p.supports
        if p.code != platforms.SPH:
            assert sel[p.code]["works"]["list_url"].startswith(f"https://{p.host}/") and p.code in works.READERS
            db.set_account_state(db.add_account(p.name, platform=p.code), login_state="ok")
    seen = []
    monkeypatch.setattr(server.monitor, "pick_due", lambda ids, _s: seen.extend(ids))
    db.set_account_state(tmpdb["aid"], login_state="ok")
    asyncio.run(server._monitor_tick({}))
    assert len(seen) == 5 and tmpdb["aid"] in seen


def test_douyin_rows():
    a = {"aweme_id": "d1", "create_time": 1797334410, "desc": "示例作品", "duration": 48406, "Cover": {"url_list": ["https://a/1"]},
         "statistics": {"play_count": 9, "digg_count": 8, "comment_count": 7, "share_count": 6, "collect_count": 5}, "status": {"private_status": 0}}
    items, total, more = works.dy_page({"status_code": 0, "aweme_list": [a], "total": 170, "has_more": True})
    r = works.dy_item(items[0])
    assert (total, more, r["views"], r["likes"], r["comments"], r["forwards"], r["favs"], r["duration"]) == (170, True, 9, 8, 7, 6, 5, 48)
    assert r["state"] == "published" and r["visible_type"] == 1
    assert works.dy_item({**a, "review_struct": {"status": 3}})["state"] == "disabled"
    assert works.dy_item({**a, "status": {"private_status": 1}})["visible_type"] != 1
    assert works.dy_item({**a, "status": {"is_delete": True}}) is None
    assert works.dy_page({"status_code": 0, "aweme_list": None})[0] == []
    with pytest.raises(works.SyncError):
        works.dy_page({"status_code": 8, "status_msg": "用户未登录"})


# ---------------- 直接走网线、速度 ----------------
def test_dns_answer_parsing():
    import struct

    from app import direct
    q = direct._ask("a.cn")
    ans = b"\xc0\x0c" + struct.pack("!HHIH", 5, 1, 9, 2) + b"\xc0\x0c" + b"\xc0\x0c" + struct.pack("!HHIH", 1, 1, 300, 4) + bytes([1, 2, 3, 4])
    r = q[:2] + b"\x81\x80" + struct.pack("!HHHH", 1, 2, 0, 0) + q[12:] + ans
    assert direct._answer(q, r) == (["1.2.3.4"], 300)
    assert direct._answer(q, b"xx" + r[2:]) == ([], 0)      # 编号对不上不认
    assert direct._answer(q, r[:3] + b"\x83" + r[4:]) == ([], 0)


def test_relay_forwards_counts_and_falls_back(tmpdb, monkeypatch):  # noqa: F811
    from app import direct

    async def go():
        async def echo(r, w):
            w.write(await r.read(5))
            await w.drain()
            w.close()
        srv = await asyncio.start_server(echo, "127.0.0.1", 0)
        port, used = srv.sockets[0].getsockname()[1], []

        async def wire(host, _p, _i):
            used.append("网线")
            if host == "bad.cn":
                raise OSError("不通")
            return await asyncio.open_connection("127.0.0.1", port)

        async def usual(_h, _p):
            used.append("退路")
            return await asyncio.open_connection("127.0.0.1", port)

        async def nic():
            return 7
        monkeypatch.setattr(direct, "_wire", wire)
        monkeypatch.setattr(direct, "_usual", usual)
        monkeypatch.setattr(direct, "nic", nic)

        async def ask(px, target):
            r, w = await asyncio.open_connection("127.0.0.1", px)
            w.write(f"CONNECT {target} HTTP/1.1\r\n\r\n".encode())
            head = await r.readuntil(b"\r\n\r\n")
            if b" 200" in head:
                w.write(b"hello")
                assert await r.read(5) == b"hello"
            w.close()
            return head
        async with direct.relay({"id": 3}) as p:
            px = int(p["server"].rsplit(":", 1)[1])
            me = direct.RELAYS[3]
            await ask(px, "ok.cn:443")
            assert used == ["网线"] and me.sent == 5 and me.speed() > 0
            for _ in range(3):
                await ask(px, "bad.cn:443")
            used.clear()
            await ask(px, "ok.cn:443")                       # 连着走不通：先不再试网线
            assert used == ["退路"]
            assert b"403" in await ask(px, "127.0.0.1:8770") and b"403" in await ask(px, "ok.cn:25")   # 不能拿来连本机和别的端口
        assert direct.RELAYS == {}
        db.put_settings({"direct_net": False})
        async with direct.relay({"id": 3}) as p:
            assert p is None
        async with direct.relay({"id": 3}, wanted=False) as p:   # 账号自己选了代理
            assert p is None
        srv.close()
    asyncio.run(go())


def test_speed_and_time_left(tmp_path):
    f = tmp_path / "v.mp4"
    f.write_bytes(b"0" * 1000_000)
    r = type("R", (), {"sent": 100, "speed": lambda self: 50_000})()
    from app import direct
    direct.RELAYS[9] = r
    try:
        progress.begin(5, ["打开平台页面", "上传视频", "放封面"])
        progress.at(5, "上传视频")
        progress.uploading(5, 9, f)
        t = {"id": 5, "state": "uploading"}
        assert progress.get(t)["speed"] is None                    # 还没开始传，不瞎报
        r.sent += 500_000
        g = progress.get(t)
        assert (g["speed"], g["left"], g["up"], g["pct"]) == (50_000, 10, 50, 37)
        r.sent += 600_000
        assert progress.get(t)["left"] is None                     # 传完了在等平台
        progress.at(5, "放封面")
        assert progress.get(t)["speed"] is None
    finally:
        direct.RELAYS.pop(9)


def test_check_video_once_per_file(tmp_path, monkeypatch):
    from app import media
    f, n = tmp_path / "a.mp4", []
    f.write_bytes(b"1")
    monkeypatch.setattr(media, "_check", lambda *_a: (n.append(1), ([], ["提醒"]))[1])
    for _ in range(3):
        assert media.check_video(f, {}, None) == ([], ["提醒"])
    f.write_bytes(b"22")
    media.check_video(f, {}, None)
    assert len(n) == 2


def test_short_gap_between_different_platforms(tmpdb, monkeypatch):  # noqa: F811
    from app import publisher
    ids = [db.add_account(c, platform=c) for c in ("douyin", "kuaishou")] + [db.add_account("d2", platform="kuaishou")]
    for i, a in enumerate(ids):
        db.create_task(a, tmpdb["asset"], "", "", "", idem_key=f"g{i}")
    sleeps = []

    async def fake_run(task, dry_run=False):
        for s in ("uploading", "transcoding", "ready", "posting", "done"):
            db.set_task_state(task["id"], s)
        return {"ok": True}

    async def fake_sleep(sec):
        sleeps.append(sec)
    monkeypatch.setattr(publisher, "run_task", fake_run)
    monkeypatch.setattr(publisher.asyncio, "sleep", fake_sleep)
    asyncio.run(publisher.worker_loop())
    assert len(sleeps) == 2 and 4.5 <= sleeps[0] <= 15 and sleeps[1] >= 29.5      # 抖音→快手换了平台；快手→快手还是老规矩
