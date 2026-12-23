"""准备抖音用的自带窗口：把官方 Electron 压缩包放成 runtime/shell。

1. 到 https://github.com/electron/electron/releases/tag/v45.8.2 下载 electron-v45.8.2-win32-x64.zip
2. python tools/get_shell.py 下载好的压缩包路径

只解压、改名、放进 shell/ 里的两个文件，不修改官方程序。没有这一步软件也能开，但抖音账号用不了。
"""
import shutil
import sys
import zipfile
from pathlib import Path

ROOT = Path(__file__).resolve().parent.parent
VERSION, EXE = "45.8.2", "大o狗抖音窗口.exe"


def main(zip_path: str, dst: Path = ROOT / "runtime" / "shell") -> None:
    if dst.exists():
        raise SystemExit(f"{dst} 已经有了。要重做的话先把它删掉")
    with zipfile.ZipFile(zip_path) as z:
        if z.read("version").decode().strip().lstrip("v") != VERSION:
            raise SystemExit(f"版本不对，要 {VERSION}")
        z.extractall(dst)
    (dst / "electron.exe").rename(dst / EXE)
    (dst / "resources" / "default_app.asar").unlink(missing_ok=True)
    shutil.copytree(ROOT / "shell", dst / "resources" / "app")
    print("好了：", dst)


if __name__ == "__main__":
    if len(sys.argv) != 2:
        raise SystemExit(__doc__)
    main(sys.argv[1])
