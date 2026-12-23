"""T5：数据目录从工程内 data/ 迁到 %APPDATA%\\sph-publisher 的一次性迁移。

触发条件（全部满足才迁）：新目录还没有 sph.db、旧目录 data/sph.db 存在、两者不是同一目录、
DB_PATH 没被改到别处（测试用临时库时不迁）。打包后的 exe 里没有旧目录，自然跳过。

失败路径：
- 复制 profile 时 Chrome 还开着 → 部分文件被锁，copytree 抛错 → 删掉半成品临时库，旧目录不动，抛 MigrationError；
  不建空库（否则下次会当成已迁过），启动失败并提示原因，关掉 Chrome 重启即重迁。
- 写库到一半断电 → 先写 sph.db.migrating 再改名，新目录不会留下「看起来完整」的半个库。
旧目录保留不删，确认无误后用户自己删。
"""
from __future__ import annotations

import logging
import shutil
import sqlite3
from contextlib import closing
from pathlib import Path

from . import config

log = logging.getLogger("sph.migrate")

# Chrome 运行时锁文件，复制了反而会让新 profile 以为「正被别的进程占用」
_SKIP = shutil.ignore_patterns("SingletonLock", "SingletonCookie", "SingletonSocket", "lockfile", "LOCK")


class MigrationError(RuntimeError):
    pass


def _norm(p: Path | str) -> str:
    return str(Path(p).resolve()).lower()


def needed(src: Path | None = None, dst: Path | None = None) -> bool:
    src = src or config.LEGACY_DATA
    dst = dst or config.DATA
    return (
        config.DB_PATH == dst / "sph.db"
        and not (dst / "sph.db").exists()
        and (src / "sph.db").exists()
        and _norm(src) != _norm(dst)
    )


def migrate_legacy(src: Path | None = None, dst: Path | None = None) -> dict | None:
    """需要时执行迁移，返回摘要；不需要返回 None。"""
    src = src or config.LEGACY_DATA
    dst = dst or config.DATA
    if not needed(src, dst):
        return None
    dst.mkdir(parents=True, exist_ok=True)
    tmp_db = dst / "sph.db.migrating"
    try:
        for sub in ("profiles", "assets", "debug"):
            if (src / sub).is_dir():
                shutil.copytree(src / sub, dst / sub, ignore=_SKIP, dirs_exist_ok=True)
        # 用 sqlite backup，WAL 里没 checkpoint 的数据也带上
        tmp_db.unlink(missing_ok=True)
        # 注意：sqlite3 的 with 只提交不关闭，Windows 上文件会一直被锁、后面 replace 失败，必须 closing
        with closing(sqlite3.connect(src / "sph.db")) as s, closing(sqlite3.connect(tmp_db)) as d:
            s.backup(d)
        old_prefix, new_prefix = str(src / "profiles"), str(dst / "profiles")
        with closing(sqlite3.connect(tmp_db)) as d, d:
            rows = d.execute("SELECT id, profile_dir FROM accounts").fetchall()
            moved = 0
            for aid, pd in rows:
                if pd and pd.lower().startswith(old_prefix.lower()):
                    d.execute("UPDATE accounts SET profile_dir=? WHERE id=?", (new_prefix + pd[len(old_prefix):], aid))
                    moved += 1
        tmp_db.replace(dst / "sph.db")
    except Exception as e:  # noqa: BLE001
        tmp_db.unlink(missing_ok=True)
        log.error("数据迁移失败（旧目录未改动）：%s → %s：%s: %s", src, dst, type(e).__name__, e)
        raise MigrationError(f"{type(e).__name__}: {e}") from e
    summary = {"from": str(src), "to": str(dst), "accounts": len(rows), "profiles_rewritten": moved}
    log.warning("已把旧数据迁到新目录：%s", summary)
    return summary
