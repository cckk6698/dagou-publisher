"""换电脑：导出不带登录和密钥，导入不排队、只进空软件、失败时一条都不进。"""
from __future__ import annotations

import json
import zipfile

import pytest

from app import config, db, transfer
from tests.test_core import tmpdb  # noqa: F401


def _wipe():
    with db.conn() as c:
        for t in ("tasks", "accounts", "assets", "groups", "drafts", "batches", "settings", "proxies"):
            c.execute(f"DELETE FROM {t}")


def _fill(tmp):
    _wipe()
    g = db.add_group("示例组")
    pid = db.insert("INSERT INTO proxies(label,server,username,password) VALUES('p','http://1.2.3.4:1','u','PROXYPASS')")
    a, b = db.add_account("甲", g, pid, "sph"), db.add_account("乙", None, None, "douyin")
    db.execute("UPDATE accounts SET login_state='ok', login_at='2026-01-01'")
    s = db.add_asset(str(tmp / "a.mp4"), "video", 1, "HASH")
    db.put_settings({"webhooks": [{"secret": "BOTSECRET"}]})
    for i, st in enumerate(("done", "queued", "paused", "ready", "posting", "failed")):
        t = db.create_task([a, b][i % 2], s, "t", "描述", "#x", idem_key=f"k{i}")[0]
        db.execute("UPDATE tasks SET state=? WHERE id=?", (st, t))
    return a, b, s


def test_roundtrip(tmpdb):  # noqa: F811
    a, b, s = _fill(tmpdb["tmp"])
    old = {x["profile_dir"] for x in db.list_accounts()}
    f = transfer.export(str(tmpdb["tmp"]))["path"]
    raw = zipfile.ZipFile(f).read("data.json").decode()
    for bad in ("PROXYPASS", "BOTSECRET", "profile_dir", "login_at", "webhooks", str(config.PROFILES).replace("\\", "\\\\")):
        assert bad not in raw, bad
    with pytest.raises(transfer.TransferError, match="已经有账号"):
        transfer.load(f)
    _wipe()
    assert transfer.load(f)["accounts"] == 2
    accs = db.list_accounts()
    assert {x["nickname"] for x in accs} == {"甲", "乙"} and all(x["login_state"] == "expired" and x["proxy_id"] is None for x in accs)
    assert not old & {x["profile_dir"] for x in accs} and any(x["group_name"] == "示例组" for x in accs)
    st = [r["state"] for r in db.q("SELECT state FROM tasks ORDER BY id")]
    assert st == ["done", "cancelled", "cancelled", "cancelled", "failed", "failed"]
    assert not db.q("SELECT 1 FROM settings") and not db.q("SELECT 1 FROM proxies")
    assert db.same_video(a, s, 0)        # 旧电脑发过的，新电脑仍然认得


def test_bad_files_leave_nothing(tmpdb):  # noqa: F811
    _wipe()
    f = tmpdb["tmp"] / "x.dagou"
    f.write_bytes(b"nope")
    with pytest.raises(transfer.TransferError):
        transfer.load(str(f))
    for tables in ({"groups": [{"id": 1, "name": "g"}], "accounts": [{"id": 1, "platform": "未知", "nickname": "x"}]},
                   {"groups": [{"id": 1, "name": "g"}, {"id": 1, "name": "h"}]}, {"accounts": ["x"]}):
        with zipfile.ZipFile(f, "w") as z:
            z.writestr("data.json", json.dumps({"kind": transfer.KIND, "tables": tables}))
        with pytest.raises(transfer.TransferError):
            transfer.load(str(f))
        assert transfer.is_empty()


def test_first_run_once(tmpdb, monkeypatch):  # noqa: F811
    _fill(tmpdb["tmp"])
    transfer.export(str(tmpdb["tmp"]), transfer.FIRST_RUN)
    monkeypatch.setattr(config, "EXE_DIR", tmpdb["tmp"])
    monkeypatch.setenv("DAGOU_FIRST_RUN", "1")
    transfer.first_run()                  # 已经有数据：不动
    assert (tmpdb["tmp"] / transfer.FIRST_RUN).is_file()
    _wipe()
    transfer.first_run()
    assert len(db.list_accounts()) == 2 and not (tmpdb["tmp"] / transfer.FIRST_RUN).exists()
