"""生成「免安装绿色版」：官方签名的 Python 运行时 + 依赖 + 本工程代码，双击 大o狗分发版.exe 启动。

为什么不用 PyInstaller exe：PyInstaller 每次构建都会生成一个新的、未签名的启动器 exe，
Win11「智能应用控制」没见过这个哈希，会随机拦截；网上下载来的 .bat 也会被直接拦（实测「Dangerous file extension from the web」）。
绿色版里没有任何「本机新造」的可执行文件：
- 大o狗分发版.exe = 官方 pythonw.exe 原样复制改名（Authenticode 签名不含文件名，改名后签名仍有效，签名者 Python Software Foundation）；
  大o狗分发版-调试.exe = python.exe 同理（带黑窗，能看到报错）。
- python313.dll / DLLs\\*.pyd 由 PSF 签名；Playwright 的 node.exe 由 OpenJS Foundation 签名；
  其余 .pyd 是 PyPI 官方 wheel 原样文件。
所以不需要买证书。不用每次启动解压，启动快。

无参数启动 → sitecustomize.py（Python 标准启动钩子）发现是「大o狗分发版*.exe 且没给脚本」→ 运行 run.py。

用法：python tools/make_portable.py            → dist/大o狗分发版/ + dist/大o狗分发版-<版本>-全新版.zip
      python tools/make_portable.py --move-data x.dagou  → 再多出一个「搬家版」
      python tools/make_portable.py --no-zip   → 只生成目录
不联网：运行时和依赖都从本机已安装的 Python 复制。
"""
from __future__ import annotations

import argparse
import os
import re
import shutil
import subprocess
import sys
from importlib import metadata
from pathlib import Path

ROOT = Path(__file__).resolve().parent.parent
sys.path.insert(0, str(ROOT))
from app import config  # noqa: E402

PY = Path(sys.base_prefix)
ROOTS = ["Pillow", "fastapi", "uvicorn", "playwright", "pywebview", "websockets"]   # 运行时直接依赖；其余按元数据递归
CODE = ["app", "web", "shell", "db", "run.py", "selectors.json"]
STDLIB_SKIP = {"test", "idlelib", "tkinter", "turtledemo", "ensurepip", "site-packages", "lib2to3", "venv"}
DLL_SKIP = re.compile(r"^(_tkinter\.pyd|tcl\d+t?\.dll|tk\d+t?\.dll|_test.*\.pyd|xxlimited.*\.pyd)$", re.I)
CN = "大o狗分发版"
LAUNCHERS = {"pythonw.exe": f"{CN}.exe", "python.exe": f"{CN}-调试.exe"}

# exe 和 python313.dll 在根目录，._pth 必须叫 python313._pth 放在 DLL 旁边；只认这几项路径，不读别人机器的 PYTHONPATH
PTH = "runtime\\Lib\nruntime\\DLLs\nruntime\\Lib\\site-packages\n.\nimport site\n"

SITECUSTOMIZE = '''"""大o狗分发版 绿色版启动钩子：由 make_portable.py 生成，别手改。
双击 大o狗分发版.exe（官方 pythonw.exe 改名）时没有脚本参数，Python 启动阶段会自动 import 本模块，这里转去运行 run.py。
带参数（python -c / 脚本路径）时什么都不做，便于调试。"""
import os
import sys

if len(sys.argv) <= 1 and not sys.argv[0] and os.path.basename(sys.executable).startswith("%s"):
    import logging
    import runpy

    _root = os.path.dirname(os.path.abspath(__file__))
    sys.argv = [os.path.join(_root, "run.py")]
    _code = 0
    try:
        runpy.run_path(sys.argv[0], run_name="__main__")
    except SystemExit as e:
        _code = e.code if isinstance(e.code, int) else 0
    except BaseException:
        import traceback

        _code = 1
        try:
            with open(os.path.join(_root, "崩溃记录.log"), "a",
                      encoding="utf-8") as f:
                traceback.print_exc(file=f)
        except OSError:
            pass
    logging.shutdown()
    os._exit(_code)  # 在 site 阶段，不能走正常 SystemExit（会被当成启动失败），处理完直接退出
''' % CN


def _req_names(dist: metadata.Distribution) -> list[str]:
    from packaging.markers import default_environment
    from packaging.requirements import Requirement

    env = default_environment()
    out = []
    for r in dist.requires or []:
        req = Requirement(r)
        if req.marker and not req.marker.evaluate({**env, "extra": ""}):
            continue  # 平台不符或属于可选 extras
        out.append(req.name)
    return out


def resolve(roots: list[str]) -> list[metadata.Distribution]:
    seen: dict[str, metadata.Distribution] = {}
    todo = list(roots)
    while todo:
        name = todo.pop()
        key = re.sub(r"[-_.]+", "-", name).lower()
        if key in seen:
            continue
        dist = metadata.distribution(name)
        seen[key] = dist
        todo.extend(_req_names(dist))
    return sorted(seen.values(), key=lambda d: d.metadata["Name"].lower())


def copy_runtime(dst: Path) -> None:
    rt = dst / "runtime"
    rt.mkdir(parents=True)
    for f in PY.iterdir():
        if f.is_file() and f.suffix.lower() == ".dll":
            shutil.copy2(f, dst / f.name)
    for src, name in LAUNCHERS.items():
        shutil.copy2(PY / src, dst / name)
    (rt / "DLLs").mkdir()
    for f in (PY / "DLLs").iterdir():
        if f.is_file() and not DLL_SKIP.match(f.name):
            shutil.copy2(f, rt / "DLLs" / f.name)
    shutil.copytree(PY / "Lib", rt / "Lib",
                    ignore=lambda d, names: [n for n in names if n == "__pycache__" or Path(d) == PY / "Lib" and n in STDLIB_SKIP])
    (dst / "python313._pth").write_text(PTH, encoding="utf-8")
    (dst / "sitecustomize.py").write_text(SITECUSTOMIZE, encoding="utf-8")


def copy_deps(dst: Path, dists: list[metadata.Distribution]) -> None:
    sp = dst / "runtime" / "Lib" / "site-packages"
    sp.mkdir(parents=True, exist_ok=True)
    for d in dists:
        for rel in d.files or []:
            s = str(rel)
            if s.startswith("..") or "__pycache__" in s or rel.name in ("direct_url.json", "RECORD", "INSTALLER", "REQUESTED"):
                continue  # Scripts/ 下的入口 exe（pip 现场生成、未签名）不要
            src = Path(d.locate_file(rel))  # 各包可能装在系统或用户 site-packages，按包自己的位置找
            if src.is_file():
                (sp / rel).parent.mkdir(parents=True, exist_ok=True)
                shutil.copy2(src, sp / rel)


def copy_code(dst: Path) -> None:
    for name in CODE:
        src = ROOT / name
        if src.is_dir():
            shutil.copytree(src, dst / name, ignore=shutil.ignore_patterns("__pycache__"))
        else:
            shutil.copy2(src, dst / name)
    for n in ("第三方许可.txt", "功能介绍.html"):
        shutil.copy2(ROOT / "docs" / n, dst / n)
    (dst / "使用说明.txt").write_text(
        f"大o狗分发版 v{config.VERSION}\r\n\r\n"
        "详细用法看「功能介绍.html」。\r\n\r\n1. 先把压缩包整个解压到一个固定的文件夹（不要在压缩包里直接双击），再双击「大o狗分发版.exe」。想放桌面：右键它 → 显示更多选项 → 发送到 → 桌面快捷方式。\r\n"
        "2. 需要本机已安装 Google Chrome。\r\n"
        "3. 打不开时双击「大o狗分发版-调试.exe」，黑窗里会显示报错；日志在「大o狗数据\\logs」。\r\n"
        "4. 账号和数据保存在本文件夹的「大o狗数据」里（可在设置里换地方）。升级时把新版解压到这里覆盖，不要删「大o狗数据」和「数据位置.json」，否则账号要重新扫码。\r\n"
        "5. 每台电脑都要自己扫码登录，机器人密钥也要重新填。同一个账号只在一台电脑上发，不然会发重。\r\n"
        "6. 搬家版第一次打开会自动带进账号名称、分组、素材记录和发布记录，没发完的任务不会带来排队。\r\n"
        "7. 页面改版时只需替换本目录下的 selectors.json。\r\n",
        encoding="utf-8-sig",
    )


def selfcheck(dst: Path) -> None:
    code = "import fastapi, uvicorn, playwright.async_api, webview, clr_loader, app.server, sys; print(sys.version.split()[0], sys.path[:3])"
    env = {k: v for k, v in os.environ.items() if not k.upper().startswith("PYTHON")}  # 模拟别人机器：不带本机 PYTHONPATH
    r = subprocess.run([str(dst / LAUNCHERS["python.exe"]), "-c", code], cwd=dst, capture_output=True, text=True, errors="replace", env=env)
    if r.returncode:
        raise SystemExit(f"自检失败：\n{r.stderr}")
    print("自检通过：", r.stdout.strip())


def check_clean(dst: Path) -> None:
    """全新版里不能有本机的东西：用户名、数据库、登录资料、日志、数据位置。"""
    bad = [str(f.relative_to(dst)) for f in dst.rglob("*")
           if f.name in (config.DATA_NAME, "数据位置.json", "profiles", "Cookies", "会话.dat") or f.suffix in (".log", ".db", ".dagou", ".db-wal")]
    marks = [w.encode(e) for w in {Path.home().name, str(ROOT), config.DATA_NAME + "\\profiles"} for e in ("utf-8", "utf-16-le")]
    for f in dst.rglob("*"):
        if f.is_file() and any(m in f.read_bytes() for m in marks):
            bad.append(f"{f.relative_to(dst)}（里面有本机信息）")
    if bad:
        raise SystemExit("全新版里有不该有的东西：\n" + "\n".join(bad))
    print("检查通过：没有本机用户名、账号、记录、登录、日志")


def zip_as(out: Path, dst: Path, tag: str) -> None:
    z = shutil.make_archive(str(out / f"{CN}-{config.VERSION}-{tag}"), "zip", dst.parent, dst.name)
    print(f"压缩包：{z}  {Path(z).stat().st_size / 2**20:.1f} MB")


def main() -> None:
    ap = argparse.ArgumentParser()
    ap.add_argument("--out", default=str(ROOT / "dist"))
    ap.add_argument("--no-zip", action="store_true")
    ap.add_argument("--move-data", help="「导出搬家数据」得到的文件；给了就多出一个搬家版")
    a = ap.parse_args()
    dst = Path(a.out) / CN
    if dst.exists():
        shutil.rmtree(dst)
    dists = resolve(ROOTS)
    print("依赖：", ", ".join(f"{d.metadata['Name']}=={d.version}" for d in dists))
    copy_runtime(dst)
    copy_deps(dst, dists)
    copy_code(dst)
    if (ROOT / "runtime" / "shell").is_dir():   # 抖音用的自带窗口
        shutil.copytree(ROOT / "runtime" / "shell", dst / "runtime" / "shell")
    check_clean(dst)
    selfcheck(dst)
    for d in list(dst.rglob("__pycache__")):   # 自检时生成的，里面有本机路径
        shutil.rmtree(d)
    mb = sum(f.stat().st_size for f in dst.rglob("*") if f.is_file()) / 2**20
    print(f"目录：{dst}  {mb:.1f} MB")
    if not a.no_zip:
        zip_as(Path(a.out), dst, "全新版")
        if a.move_data:
            shutil.copyfile(a.move_data, dst / "搬家数据.dagou")
            zip_as(Path(a.out), dst, "搬家版")


if __name__ == "__main__":
    main()
