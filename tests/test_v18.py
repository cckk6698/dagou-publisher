"""0.18.0：改名、分组、拖入检查、按分组看作品、机器人、删除账号。"""
from __future__ import annotations

import asyncio
import json
import os
import urllib.error

import pytest
from fastapi import HTTPException

from app import config, db, notify, qqbot, server, session, settings
from tests.test_core import tmpdb  # noqa: F401

run = asyncio.run


def code(coro) -> int:
    with pytest.raises(HTTPException) as e:
        run(coro)
    return e.value.status_code


# ---------- 名称、分组 ----------
def test_rename_everywhere(tmpdb):  # noqa: F811
    aid = run(server.add_account(server.AccountIn(nickname="  ", platform="kuaishou")))["id"]
    assert db.get_account(aid)["nickname"] == "快手账号"
    tid, _ = db.create_task(aid, tmpdb["asset"], "", "d", "", idem_key="r")
    db.add_event("offline", "账号掉线：快手账号", "", account_id=aid)
    run(server.edit_account(aid, server.AccountEditIn(nickname=" 🐶 <b>'A'</b>\n号 ")))
    name = "🐶 <b>'A'</b> 号"
    st = run(server.state())
    assert next(a for a in st["accounts"] if a["id"] == aid)["nickname"] == name
    assert next(t for t in st["tasks"] if t["id"] == tid)["nickname"] == name
    assert db.list_events()[0]["nickname"] == name
    assert code(server.edit_account(aid, server.AccountEditIn(nickname="  "))) == 400
    assert code(server.edit_account(aid, server.AccountEditIn(nickname="长" * 41))) == 400


def test_groups(tmpdb):  # noqa: F811
    g = run(server.add_group(server.GroupIn(name="示例组")))["id"]
    assert code(server.add_group(server.GroupIn(name=" 示例组 "))) == 409 and code(server.add_group(server.GroupIn(name=" "))) == 400
    g2 = run(server.add_group(server.GroupIn(name="B")))["id"]
    assert code(server.edit_group(g2, server.GroupIn(name="示例组"))) == 409
    run(server.edit_group(g, server.GroupIn(name="示例组2")))
    run(server.edit_account(tmpdb["aid"], server.AccountEditIn(group_id=g)))
    assert db.list_accounts()[0]["group_name"] == "示例组2"
    run(server.del_group(g))
    a = db.get_account(tmpdb["aid"])
    assert a and a["group_id"] is None   # 账号还在，变成未分组
    assert code(server.add_account(server.AccountIn(nickname="x", group_id=999))) == 400


def test_delete_account_moves_profile(tmpdb):  # noqa: F811
    a = db.get_account(tmpdb["aid"])
    os.makedirs(a["profile_dir"], exist_ok=True)
    open(os.path.join(a["profile_dir"], "cookie"), "w").close()
    tid, _ = db.create_task(a["id"], tmpdb["asset"], "", "d", "", idem_key="d")
    db.set_account_state(a["id"], status="busy")
    assert code(server.del_account(a["id"])) == 409 and db.get_account(a["id"])
    db.set_account_state(a["id"], status="idle")
    run(server.del_account(a["id"]))
    assert not db.get_account(a["id"]) and not db.get_task(tid) and not os.path.exists(a["profile_dir"])
    assert len(list((config.DATA / "已删除的账号").glob("*/cookie"))) == 1
    assert code(server.del_account(a["id"])) == 404


# ---------- 拖入 ----------
def test_import(tmpdb, monkeypatch):  # noqa: F811
    tmp = tmpdb["tmp"]
    d, empty = tmp / "文件 夹'🐶", tmp / "空"
    d.mkdir(); empty.mkdir()
    (d / "a b.MP4").write_bytes(b"1"); (d / "说明.txt").write_bytes(b"1")
    (tmp / "zero.mp4").write_bytes(b""); (tmp / "x.txt").write_bytes(b"1"); (tmp / "坏.mp4").write_bytes(b"bad")

    def probe(p):
        if "坏" in p:
            raise RuntimeError("视频读不出来，可能损坏了")
    monkeypatch.setattr(server.media, "find_ffmpeg", lambda: "ffmpeg")
    monkeypatch.setattr(server.media, "probe", probe)
    n = len(db.list_assets())
    paths = [str(d), str(empty), f'"{d / "a b.MP4"}"', str(tmp / "zero.mp4"), str(tmp / "x.txt"), str(tmp / "坏.mp4"), str(tmp / "无.mp4"), " "]
    r = run(server.import_assets(server.ImportIn(paths=paths)))["imported"]
    assert [x["ok"] for x in r] == [True, False, False, False, False, False]   # 文件夹里那个和单独拖的是同一个
    why = " ".join(x.get("error", "") for x in r)
    for w in ("没有视频", "空的", "格式", "损坏", "不存在"):
        assert w in why
    again = run(server.import_assets(server.ImportIn(paths=[str(d)])))["imported"]
    assert again[0]["id"] == r[0]["id"] and len(db.list_assets()) == n + 1   # 再拖一次不会变两个


def test_moved_or_changed_file_stops_queueing(tmpdb):  # noqa: F811
    f = tmpdb["tmp"] / "a.mp4"
    body = lambda: server.PublishIn(account_ids=[tmpdb["aid"]], asset_ids=[tmpdb["asset"]], descr="d")  # noqa: E731
    assert server._plan_rows(body())
    f.write_bytes(b"longer")
    with pytest.raises(HTTPException) as e:
        server._plan_rows(body())
    assert "改过" in e.value.detail
    f.unlink()
    with pytest.raises(HTTPException) as e:
        server._plan_rows(body())
    assert "找不到" in e.value.detail
    assert run(server.state())["assets"][0]["missing"] is True
    db.create_task(tmpdb["aid"], tmpdb["asset"], "", "d", "", idem_key="q")
    assert code(server.del_asset(tmpdb["asset"])) == 409   # 排队里还要用


# ---------- 作品 / 监控按账号范围 ----------
def test_scope_filters(tmpdb):  # noqa: F811
    b = db.add_account("B")
    for aid, eid, desc in ((tmpdb["aid"], "e1", "100%真"), (b, "e2", "100分")):
        db.execute("INSERT INTO works(account_id, object_id, descr, state, views, first_seen, synced_at) VALUES(?,?,?,'published',5,'2026-12-22 10:00','2026-12-22 10:00')", (aid, eid, desc))
    names = lambda **k: [w["descr"] for w in run(server.list_works(**k))["works"]]  # noqa: E731
    assert len(names()) == 2 and names(account_ids=str(b)) == ["100分"] and names(account_ids="") == []
    assert len(names(account_ids=f"{b},{tmpdb['aid']}")) == 2 and names(q="100%") == ["100%真"]
    assert len(run(server.monitor_flows(account_ids=str(b)))["works"]) == 1
    assert run(server.monitor_flows(account_ids=""))["works"] == []
    assert code(server.list_works(account_ids="a")) == 400
    k = db.add_account("快", platform="kuaishou")
    rows = {r["id"]: r for r in run(server.monitor_status())["accounts"]}
    assert rows[k]["supported"] and rows[b]["supported"] and rows[b]["timed"] and not rows[k]["timed"]
    st = {a["id"]: a for a in run(server.state())["accounts"]}
    assert st[b]["synced_at"] is None and st[b]["synced_n"] == 1
    db.set_account_state(k, login_state="ok")
    assert code(server.sync_all(server.SyncAllIn(ids=[b]))) == 400          # b 还没登录


# ---------- 机器人 ----------
FS = "https://open.feishu.cn/open-apis/bot/v2/hook/abcdefgh1234"


def test_bot_crud_and_masking(tmpdb):  # noqa: F811
    r = run(server.save_bot(server.BotIn(kind="feishu", url=FS, secret="SECRET", name="群")))["bot"]
    out = json.dumps(run(server.get_settings()), ensure_ascii=False)
    assert "abcdefgh1234" not in out and "SECRET" not in out and "****1234" in out
    run(server.save_bot(server.BotIn(id=r["id"], name="新名", on=False)))   # 地址密钥留空 = 不改
    h = settings.get_bot(r["id"])
    assert (h["url"], h["secret"], h["name"], h["on"]) == (FS, "SECRET", "新名", False)
    run(server.save_bot(server.BotIn(id=r["id"], clear_secret=True)))
    assert settings.get_bot(r["id"])["secret"] == ""
    for bad in (dict(kind="feishu", url=FS), dict(kind="feishu", url=""), dict(kind="feishu", url="https://open.feishu.cn/open-apis/bot/v2/hook/"),
                dict(kind="wecom", url=FS), dict(kind="qq", app_id="abc", secret="s"), dict(kind="qq", app_id="123456"),
                dict(kind="qq", app_id="123456", secret="s", openid="群号 1"), dict(kind="x"), dict(id="没有的")):
        assert code(server.save_bot(server.BotIn(**bad))) == 400, bad
    for i in range(settings.MAX_WEBHOOKS - 1):
        run(server.save_bot(server.BotIn(kind="wecom", url=f"https://qyapi.weixin.qq.com/cgi-bin/webhook/send?key={i}")))
    assert code(server.save_bot(server.BotIn(kind="wecom", url="https://qyapi.weixin.qq.com/cgi-bin/webhook/send?key=z"))) == 400
    assert run(server.del_bot(r["id"]))["ok"] and not settings.get_bot(r["id"])


def test_old_webhooks_get_ids(tmpdb):  # noqa: F811
    db.put_settings({"webhooks": [{"kind": "wecom", "url": "https://qyapi.weixin.qq.com/cgi-bin/webhook/send?key=old", "secret": "", "name": "旧的"}]})
    a, b = settings.bots()[0], settings.bots()[0]
    assert a["id"] == b["id"] and a["on"] and a["url"].endswith("old")


def test_qq_send_and_token(tmpdb, monkeypatch):  # noqa: F811
    calls, reply = [], {"id": "m1"}

    def call(path, body=None, token=""):
        calls.append((path, body, token))
        return {"access_token": "T", "expires_in": "7200"} if "Token" in path else reply
    monkeypatch.setattr(qqbot, "_call", call)
    qqbot._tokens.clear()
    bid = run(server.save_bot(server.BotIn(kind="qq", app_id="123456", secret="S")))["bot"]["id"]
    assert "会话" in run(server.test_bot(bid))["error"] and not calls   # 没选会话：不发，说清楚
    run(server.save_bot(server.BotIn(id=bid, app_id="123456", openid="OPENID_12345")))
    assert run(server.test_bot(bid))["ok"] and run(server.test_bot(bid))["ok"]
    assert [c[0] for c in calls] == ["/app/getAppAccessToken"] + ["/v2/groups/OPENID_12345/messages"] * 2   # 凭证没过期就复用
    assert calls[1][1]["msg_type"] == 0 and calls[1][1]["content"].startswith("【大o狗分发版】") and calls[1][2] == "T"
    reply = {"err_code": 40034105, "message": "x"}
    assert "机器人主动在群聊内发言" in run(server.test_bot(bid))["error"]
    run(server.save_bot(server.BotIn(id=bid, app_id="999999", openid="OPENID_12345")))
    assert settings.get_bot(bid)["openid"] == ""   # 换了机器人，旧会话作废
    qqbot._tokens.clear()


def test_qq_pick_openid():
    g = {"op": 0, "t": "GROUP_AT_MESSAGE_CREATE", "d": {"group_openid": "G", "author": {"member_openid": "M"}}}
    u = {"op": 0, "t": "C2C_MESSAGE_CREATE", "d": {"author": {"user_openid": "U"}}}
    assert qqbot.pick_openid(g, "group") == "G" and qqbot.pick_openid(u, "user") == "U"
    assert not qqbot.pick_openid(g, "user") and not qqbot.pick_openid(u, "group") and not qqbot.pick_openid({"op": 11}, "group")


def test_notify_sent_once(tmpdb, monkeypatch):  # noqa: F811
    """发到一半出错或关程序，都不会重复发；断网的也不自动重发，写明原因。"""
    n = []

    async def boom(ev, *a, **k):
        n.append(ev["id"])
        assert db.q1("SELECT sent FROM events WHERE id=?", (ev["id"],))["sent"] == 1   # 先记账再发
        raise RuntimeError("x")
    monkeypatch.setattr(notify, "dispatch", boom)
    db.add_event("offline", "a")

    async def loop():
        t = asyncio.create_task(notify.notify_loop(tick=0.02))
        await asyncio.sleep(0.3)
        t.cancel()
    run(loop())
    assert len(n) == 1 and "✗" in db.list_events()[0]["sent_note"]
    db.execute("UPDATE events SET sent_note=?", (notify.SENDING,))   # 模拟发到一半关程序，再启动
    run(loop())
    assert len(n) == 1 and "没有补发" in db.list_events()[0]["sent_note"]


def test_need_you_switch_and_bot_off(tmpdb):  # noqa: F811
    async def toast(*a):
        return ""
    got = []
    poster = lambda url, body: (got.append(url), (200, b'{"errcode":0}'))[1]  # noqa: E731
    ev = {"kind": "need_you", "title": "t", "body": ""}
    hook = {"kind": "wecom", "url": "https://qyapi.weixin.qq.com/cgi-bin/webhook/send?key=1", "on": False}
    s = {**settings.defaults(), "webhooks": [hook]}
    run(notify.dispatch(ev, s, poster=poster, toaster=toast))
    assert not got
    run(notify.dispatch(ev, {**s, "webhooks": [{**hook, "on": True}]}, poster=poster, toaster=toast))
    assert len(got) == 1
    assert "关闭" in run(notify.dispatch(ev, {**s, "notify_need_you": False}, poster=poster, toaster=toast))


def test_net_errors_are_plain():
    assert "连不上" in notify.net_error(urllib.error.URLError(OSError(11001, "getaddrinfo failed")))
    assert "超时" in notify.net_error(TimeoutError()) and "超时" in notify.net_error(urllib.error.URLError(TimeoutError("timed out")))
    long = notify.build_request({"kind": "wecom", "url": "u"}, "字" * 3000)[1]["text"]["content"]
    assert len(long.encode()) <= 2048


def test_page_never_loads_keeps_login(tmpdb, monkeypatch):  # noqa: F811
    """网络慢、登录页一直没出来：不能把已登录的账号改成「需重扫」。"""
    from contextlib import asynccontextmanager
    aid = db.add_account("快", platform="kuaishou")
    db.set_account_state(aid, login_state="ok")

    class Page:
        url = "https://cp.kuaishou.com/article/publish/video"

        async def goto(self, *a, **k):
            pass

        wait_for_timeout = goto

    class Ctx:
        pages = [Page()]

    @asynccontextmanager
    async def ctx(*a, **k):
        yield Ctx()

    async def unknown(*a):
        return session.UNKNOWN
    monkeypatch.setattr(session, "account_context", ctx)
    monkeypatch.setattr(session, "login_status", unknown)
    monkeypatch.setattr(session, "_pick_page", lambda c, code: c.pages[0])
    with pytest.raises(session.LoginAborted):
        run(session.ensure_login(db.get_account(aid), wait_sec=0))
    assert db.get_account(aid)["login_state"] == "ok"


def test_ui_choices_survive_restart(tmpdb):  # noqa: F811
    run(server.put_ui(server.UiIn(theme="dark", scopeGroup="3")))
    run(server.put_ui(server.UiIn(scopePlat="</script>")))
    html = run(server.index()).body.decode()
    assert '"theme": "dark"' in html and '"scopeGroup": "3"' in html and '"\\u003c/script>"' in html
    assert "ui" not in settings.get_all()
