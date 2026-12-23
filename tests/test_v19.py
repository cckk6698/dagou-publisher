"""0.19：数据跟着软件走、搬数据、代理备注和测试、后台标签页的接口。全在临时目录里做。"""
from __future__ import annotations

import asyncio
import gc
import socket

import pytest
from fastapi import HTTPException

from app import config, db, relocate, server, session
from tests.test_core import tmpdb  # noqa: F401


@pytest.fixture()
def app_dir(tmp_path, monkeypatch):
    """假装软件装在 tmp/软件，老数据在 tmp/老/sph-publisher，里面有两个账号和登录文件。"""
    monkeypatch.delenv("SPH_DATA_DIR", raising=False)
    exe, old = tmp_path / "软件", tmp_path / "老" / "sph-publisher"
    exe.mkdir()
    for k, v in dict(EXE_DIR=exe, DEFAULT_DATA=exe / config.DATA_NAME, OLD_DATA=old, LOCATION=exe / "数据位置.json", LEGACY_DATA=tmp_path / "无").items():
        monkeypatch.setattr(config, k, v)
    for k in ("DATA", "PROFILES", "ASSETS_DIR", "DEBUG_DIR", "DB_PATH"):
        monkeypatch.setattr(config, k, getattr(config, k))   # 测试完恢复
    config.use_data(old)
    db.init_db()
    for n in ("甲", "乙"):
        a = db.get_account(db.add_account(n))
        f = old / "profiles" / a["profile_dir"].rsplit("\\", 1)[-1] / "Default" / "Network" / "Cookies"
        f.parent.mkdir(parents=True)
        f.write_bytes(n.encode() * 1000)
        c = f.parent.parent / "Cache" / "x"
        c.parent.mkdir()
        c.write_bytes(b"cache")
    gc.collect()   # 没关的数据库连接会占住文件夹；软件启动时还没有连接
    return exe, old


def test_first_start_moves_next_to_program(app_dir):
    exe, old = app_dir
    assert config._where() == old
    assert relocate.pending() == exe / config.DATA_NAME
    done = relocate.run()
    new = exe / config.DATA_NAME
    assert config.DATA == new and config.read_location()["data"] == str(new)
    accs = db.list_accounts()
    assert [a["nickname"] for a in accs] == ["甲", "乙"]
    for a in accs:
        assert a["profile_dir"].startswith(str(new)) and session.cookie_file(a["profile_dir"]).read_bytes() == a["nickname"].encode() * 1000
    assert not list(new.rglob("Cache")) and list((new / "backup").glob("sph_搬动前_*.db"))
    assert (old / "sph.db").exists()
    relocate.keep_old(done)
    kept = config.read_location()["backup"]
    assert not old.exists() and (exe.parent / "老" / kept.rsplit("\\", 1)[-1] / "sph.db").exists()
    assert config._where() == new and relocate.pending() is None and relocate.run() is None


def test_failed_move_keeps_old(app_dir, monkeypatch):
    exe, old = app_dir
    monkeypatch.setattr(relocate, "_same", lambda a, b: False)
    assert relocate.run() is None
    assert config.DATA == old and "对不上" in config.read_location()["error"]
    assert not (exe / config.DATA_NAME).exists() and not list(exe.glob("*正在搬"))
    assert len(db.list_accounts()) == 2 and relocate.pending() is None   # 不会每次启动都重试


def test_change_folder(app_dir, tmp_path):
    exe, old = app_dir
    relocate.keep_old(relocate.run())
    other = tmp_path / "别的盘"
    other.mkdir()
    (other / "我的照片.jpg").write_bytes(b"1")
    r = asyncio.run(server.move_data(server.DirIn(path=str(other))))
    assert r["to"] == str(other / config.DATA_NAME) and relocate.pending() == other / config.DATA_NAME
    relocate.cancel()
    assert relocate.pending() is None
    relocate.ask_move(str(other))
    relocate.keep_old(relocate.run())
    assert config.DATA == other / config.DATA_NAME and len(db.list_accounts()) == 2 and (other / "我的照片.jpg").exists()
    for bad in ("", "abc", str(tmp_path / "没有"), str(config.DATA), str(config.DATA / "profiles")):
        with pytest.raises(relocate.MoveError):
            relocate.ask_move(bad)
    busy = tmp_path / "占用"
    (busy / config.DATA_NAME).mkdir(parents=True)
    (busy / config.DATA_NAME / "x").write_text("x")
    with pytest.raises(relocate.MoveError, match="已经有东西"):
        relocate.ask_move(str(busy))
    (exe / "app").mkdir()
    with pytest.raises(relocate.MoveError, match="程序文件夹"):
        relocate.ask_move(str(exe / "app"))
    deep = tmp_path / ("长" * (205 - len(str(tmp_path))))
    deep.mkdir()
    with pytest.raises(relocate.MoveError, match="太长"):
        relocate.ask_move(str(deep))


def test_fresh_install_and_broken_location(tmp_path, monkeypatch):
    monkeypatch.delenv("SPH_DATA_DIR", raising=False)
    monkeypatch.setattr(config, "EXE_DIR", tmp_path)
    monkeypatch.setattr(config, "DEFAULT_DATA", tmp_path / config.DATA_NAME)
    monkeypatch.setattr(config, "OLD_DATA", tmp_path / "无")
    monkeypatch.setattr(config, "LOCATION", tmp_path / "数据位置.json")
    assert config._where() == tmp_path / config.DATA_NAME
    config.LOCATION.write_text("坏的", encoding="utf-8")
    assert config._where() == tmp_path / config.DATA_NAME
    monkeypatch.setenv("SPH_DATA_DIR", str(tmp_path / "指定"))
    assert config._where() == tmp_path / "指定" and relocate.pending() is None


def test_proxy_rename_and_test(tmpdb):  # noqa: F811
    s = socket.create_server(("127.0.0.1", 0))
    port = s.getsockname()[1]

    async def go():
        pid = (await server.add_proxy(server.ProxyIn(label="旧名", server=f"http://127.0.0.1:{port}")))["id"]
        await server.rename_proxy(pid, server.ProxyLabel(label=" 抖音专用 "))
        assert db.list_proxies()[0]["label"] == "抖音专用"
        with pytest.raises(HTTPException):
            await server.rename_proxy(pid, server.ProxyLabel(label="  "))
        assert (await server.test_proxy(pid))["ok"]
        s.close()
        assert not (await server.test_proxy(pid))["ok"]
        with pytest.raises(HTTPException):
            await server.test_proxy(999)
    asyncio.run(go())


def test_backend_limit_and_nav_when_closed(tmpdb, monkeypatch):  # noqa: F811
    aid = db.add_account("甲")
    monkeypatch.setattr(server, "_open_stops", {i: None for i in range(100, 100 + server.MAX_BACKENDS)})
    with pytest.raises(HTTPException) as e:
        asyncio.run(server.open_backend(aid))
    assert e.value.status_code == 409 and "先关掉" in e.value.detail
    with pytest.raises(HTTPException):
        asyncio.run(server.backend_nav(aid, server.NavIn(act="back")))
    assert session.backend_info(aid) is None


def test_drop_folder_with_subfolders(tmpdb, monkeypatch):  # noqa: F811
    d = tmpdb["tmp"] / "大文件夹"
    for p in ("1.mp4", "第二层/2.MP4", "第二层/第三层/3.mov", ".隐藏/4.mp4", "第二层/说明.txt"):
        (d / p).parent.mkdir(parents=True, exist_ok=True)
        (d / p).write_bytes(p.encode())
    monkeypatch.setattr(server.media, "find_ffmpeg", lambda: "ffmpeg")
    monkeypatch.setattr(server.media, "probe", lambda p: None)
    r = asyncio.run(server.import_assets(server.ImportIn(paths=[str(d)])))
    assert [x["path"].rsplit("\\", 1)[-1] for x in r["imported"]] == ["1.mp4", "2.MP4", "3.mov"] and not r["over"]
    monkeypatch.setattr(server, "IMPORT_MAX", 2)
    r = asyncio.run(server.import_assets(server.ImportIn(paths=[str(d)])))
    assert len(r["imported"]) == 2 and r["over"] == 2   # 超过的要说出来，不能悄悄丢掉
