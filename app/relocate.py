"""数据放在哪、怎么搬。

位置记在软件文件夹的「数据位置.json」：data = 现在用的文件夹；move_to = 下次启动要搬去的；error = 上次没搬成的原因。
没有这个文件时：%APPDATA%\\sph-publisher 里有老数据 → 自动搬到软件文件夹的「大o狗数据」；没有 → 直接用「大o狗数据」。
搬的步骤：复制到「…_正在搬」→ 逐个文件比对 → 改库里的账号资料路径、检查库 → 改名到位 → 记新位置 → 老文件夹改名留作备份（不删）。
任何一步失败都继续用老数据，老数据不动。只在启动时、后台服务起来之前搬，那时没有别的程序在用。
"""
from __future__ import annotations

import datetime as _dt
import json
import logging
import os
import shutil
import sqlite3
from contextlib import closing
from pathlib import Path

from . import config

log = logging.getLogger("sph.relocate")
NAME = config.DATA_NAME
# 浏览器自己会重建的缓存和运行时的锁，不用搬
_SKIP = {"cache", "code cache", "gpucache", "shadercache", "grshadercache", "graphitedawncache", "dawngraphitecache", "dawnwebgpucache",
         "component_crx_cache", "gpupersistentcache", "singletonlock", "singletoncookie", "singletonsocket", "lockfile", "devtoolsactiveport", "关闭"}


class MoveError(RuntimeError):
    """原因直接给用户看。"""


def pending() -> Path | None:
    if os.environ.get("SPH_DATA_DIR"):
        return None
    loc = config.read_location()
    if loc.get("move_to"):
        return Path(loc["move_to"])
    if not loc.get("data") and config.DATA == config.OLD_DATA and (config.OLD_DATA / "sph.db").exists():
        return config.DEFAULT_DATA
    return None


def _inside(a: Path, b: Path) -> bool:
    a, b = Path(os.path.normcase(a.resolve())), Path(os.path.normcase(b.resolve()))
    return a == b or b in a.parents


def _writable(folder: Path) -> bool:
    try:
        folder.mkdir(parents=True, exist_ok=True)
        t = folder / ".写入测试"
        t.write_text("1")
        t.unlink()
        return True
    except OSError:
        return False


def _files(src: Path):
    for root, dirs, names in os.walk(src):
        dirs[:] = [d for d in dirs if d.lower() not in _SKIP]
        for n in names:
            if n.lower() not in _SKIP and not (Path(root) == src and n.lower().startswith("sph.db")):
                yield Path(root) / n


def target_for(chosen: str) -> Path:
    """用户选的文件夹 → 实际存放的文件夹。空文件夹直接用，否则在里面建一个「大o狗数据」。"""
    if os.environ.get("SPH_DATA_DIR"):
        raise MoveError("数据位置由环境变量 SPH_DATA_DIR 指定，不能在这里改")
    folder = Path(chosen.strip().strip('"'))
    if not folder.is_absolute() or not folder.is_dir():
        raise MoveError("请选一个已经存在的文件夹")
    to = folder if folder.name == NAME or not any(folder.iterdir()) else folder / NAME
    if _inside(to, config.DATA) or _inside(config.DATA, to):
        raise MoveError("现在就放在这里，不用搬" if _inside(to, config.DATA) and _inside(config.DATA, to) else "新文件夹不能和现在的数据文件夹互相包含，请换一个")
    if any(_inside(to, config.EXE_DIR / d) for d in ("app", "web", "db", "shell", "runtime", "tests", "tools", "data")):
        raise MoveError("这是软件自己的程序文件夹，请换一个")
    if to.exists() and any(to.iterdir()):
        raise MoveError(f"「{to}」里已经有东西了，请换一个空文件夹")
    check_space(to)
    return to


def check_space(to: Path) -> None:
    base = to
    while not base.exists():
        if base.parent == base:
            raise MoveError(f"找不到这个盘：{to}")
        base = base.parent
    existed = to.exists()
    ok = _writable(to)
    if not existed and to.exists():
        to.rmdir()
    if not ok:
        raise MoveError(f"「{to}」不能写入，请换一个文件夹")
    deepest = max((len(str(f.relative_to(config.DATA))) for f in _files(config.DATA)), default=0)
    if len(str(to)) + len("_正在搬") + 1 + deepest > 255:
        raise MoveError("这个文件夹的路径太长，Windows 放不下，请换一个短一点的")
    need = sum(f.stat().st_size for f in _files(config.DATA)) + 500 * 2**20
    free = shutil.disk_usage(base).free
    if free < need:
        raise MoveError(f"空间不够：大约要 {need / 2**30:.1f} GB，这个盘只剩 {free / 2**30:.1f} GB")


def ask_move(chosen: str) -> Path:
    to = target_for(chosen)
    config.write_location({"data": str(config.DATA), "move_to": str(to)})
    return to


def cancel() -> None:
    config.write_location({"data": str(config.DATA)})


def _same(a: Path, b: Path) -> bool:
    if a.stat().st_size != b.stat().st_size:
        return False
    with a.open("rb") as x, b.open("rb") as y:
        while True:
            p, q = x.read(1 << 20), y.read(1 << 20)
            if p != q:
                return False
            if not p:
                return True


def _counts(db: Path) -> dict:
    with closing(sqlite3.connect(db)) as c:
        if c.execute("PRAGMA integrity_check").fetchone()[0] != "ok":
            raise MoveError("数据库检查没通过")
        names = [r[0] for r in c.execute("SELECT name FROM sqlite_master WHERE type='table' AND name NOT LIKE 'sqlite_%'")]
        return {n: c.execute(f'SELECT COUNT(*) FROM "{n}"').fetchone()[0] for n in names}


def move(src: Path, to: Path) -> None:
    """复制、比对、改路径；成功后 to 是完整的一份，src 不动。"""
    tmp = to.with_name(to.name + "_正在搬")
    if tmp.exists():
        shutil.rmtree(tmp)   # 上次搬到一半留下的半成品
    tmp.mkdir(parents=True)
    try:
        for f in _files(src):
            d = tmp / f.relative_to(src)
            d.parent.mkdir(parents=True, exist_ok=True)
            shutil.copy2(f, d)
            if f.parent.name != "logs" and not _same(f, d):   # 日志正在写，不比
                raise MoveError(f"复制后对不上：{f.name}")
        with closing(sqlite3.connect(src / "sph.db")) as s, closing(sqlite3.connect(tmp / "sph.db")) as d:
            s.backup(d)
        (tmp / "backup").mkdir(exist_ok=True)
        shutil.copy2(tmp / "sph.db", tmp / "backup" / f"sph_搬动前_{_dt.datetime.now():%Y%m%d_%H%M%S}.db")
        if _counts(src / "sph.db") != _counts(tmp / "sph.db"):
            raise MoveError("数据库条数对不上")
        old = str(src).rstrip("\\/")
        with closing(sqlite3.connect(tmp / "sph.db")) as c, c:
            for aid, p in c.execute("SELECT id, profile_dir FROM accounts").fetchall():
                if p and os.path.normcase(p).startswith(os.path.normcase(old + os.sep)):
                    c.execute("UPDATE accounts SET profile_dir=? WHERE id=?", (str(to) + p[len(old):], aid))
            for table in ("assets", "tasks"):   # 软件里做的封面也在数据文件夹里
                for i, p in c.execute(f"SELECT id, cover FROM {table} WHERE cover<>''").fetchall():
                    if os.path.normcase(p).startswith(os.path.normcase(old + os.sep)):
                        c.execute(f"UPDATE {table} SET cover=? WHERE id=?", (str(to) + p[len(old):], i))
        if to.exists():
            to.rmdir()   # target_for 保证是空的；不空会报错，不会覆盖
        tmp.rename(to)
    except BaseException:
        shutil.rmtree(tmp, ignore_errors=True)
        raise


def run() -> str | None:
    """启动时调用。搬了返回新位置；不用搬返回 None；没搬成记下原因，继续用老数据。"""
    to = pending()
    if to is None:
        return None
    src = config.DATA
    log.warning("搬数据：%s → %s", src, to)
    try:
        if to.exists() and any(to.iterdir()):
            raise MoveError(f"「{to}」里已经有东西了")
        check_space(to)
        move(src, to)
        config.write_location({"data": str(to)})
    except Exception as e:  # noqa: BLE001
        why = str(e) if isinstance(e, MoveError) else "有文件正被占用，请先关掉软件打开的浏览器窗口" if isinstance(e, PermissionError) else f"{type(e).__name__}: {e}"
        log.exception("数据没有搬成，继续用原来的")
        try:
            config.write_location({"data": str(src), "error": why[:200]})
        except OSError:
            pass
        return None
    config.use_data(to)
    old = src.with_name(f"{src.name}_旧数据备份_{_dt.datetime.now():%Y%m%d_%H%M%S}")
    return f"{to}|{old}"


def keep_old(result: str | None) -> None:
    """老文件夹改名留着：旧版软件打开时不会再用到老账号，免得同一条发两次。改不了名就算了。"""
    if not result:
        return
    old = Path(result.split("|")[1])
    src = old.with_name(old.name.rsplit("_旧数据备份_", 1)[0])
    try:
        src.rename(old)
        config.write_location({"data": str(config.DATA), "backup": str(old)})
        log.warning("原来的数据留在 %s", old)
    except OSError as e:
        config.write_location({"data": str(config.DATA), "backup": str(src)})
        log.warning("原来的数据文件夹没改成名：%s", e)
