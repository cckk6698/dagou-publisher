"""备素材：画面适配、封面比例、成片自检，抖音 / 快手 / 小红书用。

只依赖 ffmpeg 和 Pillow，都是可选的：没有就用原片、原封面，写进任务日志，不拦发布。
合规格的视频直接用原文件，不复制；要转的放在数据目录 prepared/<素材校验值>/，同规格的平台共用一份。
"""
from __future__ import annotations

import re
import shutil
import subprocess
from pathlib import Path

NO_WINDOW = getattr(subprocess, "CREATE_NO_WINDOW", 0)
COVER_SIZE = (1080, 1440)  # 三个平台都传 3:4


def find_ffmpeg() -> str | None:
    try:
        import imageio_ffmpeg

        return imageio_ffmpeg.get_ffmpeg_exe()
    except Exception:  # noqa: BLE001  没装就找系统里的
        return shutil.which("ffmpeg")


def ffmpeg(*args, ok: bool = False) -> str:
    exe = find_ffmpeg()
    if not exe:
        raise RuntimeError("没有找到 ffmpeg")
    p = subprocess.run([exe, "-hide_banner", "-nostdin", *map(str, args)], capture_output=True, text=True,
                       encoding="utf-8", errors="replace", creationflags=NO_WINDOW)
    if p.returncode and not ok:
        raise RuntimeError(p.stderr.strip().splitlines()[-1] if p.stderr.strip() else "ffmpeg 出错")
    return p.stderr


def probe(path):
    log = ffmpeg("-i", path, ok=True)
    video = re.search(r"Stream #.*Video: (\w+).*", log)
    size = re.search(r"[ ,](\d{2,5})x(\d{2,5})[ ,\[]", video[0]) if video else None
    dur = re.search(r"Duration: (\d+):(\d+):([\d.]+)", log)
    if not size or not dur:
        raise RuntimeError("打不开这个视频，文件可能损坏或还没生成完")
    w, h = int(size[1]), int(size[2])
    rot = re.search(r"rotation of (-?[\d.]+)", log)
    rotated = bool(rot) and round(abs(float(rot[1]))) % 180 == 90
    if rotated:
        w, h = h, w
    sar = re.search(r"SAR (\d+):(\d+)", video[0])
    odd_sar = bool(sar) and sar[1] != sar[2]
    if odd_sar:
        w = round(w * int(sar[1]) / int(sar[2]))
    fps = re.search(r"([\d.]+) fps", video[0])
    audio = re.search(r"Stream #.*Audio: (\w+)", log)
    return {
        "w": w, "h": h, "codec": video[1], "yuv420": "yuv420p" in video[0] and "yuv420p10" not in video[0],
        "fps": float(fps[1]) if fps else 0, "audio": audio[1] if audio else "",
        "duration": int(dur[1]) * 3600 + int(dur[2]) * 60 + float(dur[3]),
        "clean": not rot and not odd_sar, "bytes": Path(path).stat().st_size,
    }


def target_size(platform, info):
    """返回这个平台要的画面大小，以及是否需要补边。"""
    ar = info["w"] / info["h"]
    if platform == "xiaohongshu" and ar > 9 / 16 + 0.02:
        return (1080, 1440), abs(ar - 3 / 4) > 0.02
    return (1080, 1920), abs(ar - 9 / 16) > 0.02


def render(src, info, platform, folder):
    """生成平台版本，同样规格的平台共用一个文件。返回 (路径, 处理说明)。"""
    (w, h), pad = target_size(platform, info)
    keep = (not pad and info["clean"] and info["codec"] == "h264" and info["yuv420"]
            and info["audio"] in ("", "aac") and info["fps"] <= 60 and 720 <= min(info["w"], info["h"]) <= 1080)
    if keep:
        return Path(src), "规格合适，直接用原片"
    folder.mkdir(parents=True, exist_ok=True)
    out = folder / f"{w}x{h}.mp4"
    note = f"虚化补边到 {w}×{h}，画面不裁切" if pad else "尺寸不变，转成各平台通用的格式"
    if out.exists():
        return out, note
    tmp = out.with_suffix(".part.mp4")
    sw, sh = w // 4 // 2 * 2, h // 4 // 2 * 2
    graph = (
        f"[0:v]scale=iw*sar:ih,setsar=1,split[a][b];"
        f"[a]scale={sw}:{sh}:force_original_aspect_ratio=increase,crop={sw}:{sh},boxblur=12:2,"
        f"eq=brightness=-0.08,scale={w}:{h},setsar=1[bg];"
        f"[b]scale={w}:{h}:force_original_aspect_ratio=decrease:force_divisible_by=2[fg];"
        f"[bg][fg]overlay=(W-w)/2:(H-h)/2,format=yuv420p[v]"
    ) if pad else f"[0:v]scale={w}:{h},setsar=1,format=yuv420p[v]"
    rate = ["-r", "60"] if info["fps"] > 60 else []
    ffmpeg("-y", "-i", src, "-filter_complex", graph, "-map", "[v]", "-map", "0:a:0?", *rate,
           "-c:v", "libx264", "-preset", "veryfast", "-crf", "19", "-c:a", "aac", "-b:a", "192k",
           "-ar", "48000", "-movflags", "+faststart", tmp)
    tmp.replace(out)
    return out, note


_checked: dict = {}


def check_video(path, info, size):
    """同一个文件查过一次就记住：一条视频发几个平台，不用每个平台都从头解码一遍。"""
    st = Path(path).stat()
    key = (str(path), st.st_size, st.st_mtime_ns, size)
    if key not in _checked:
        _checked[key] = _check(path, info, size)
    errors, warnings = _checked[key]
    return list(errors), list(warnings)


def _check(path, info, size):
    """检查成片：能否完整解码、尺寸、时长、黑屏、静音。size 为 None 时不核对尺寸。"""
    errors, warnings = [], []
    got = probe(path)
    if size and (got["w"], got["h"]) != size:
        errors.append(f"成片尺寸是 {got['w']}×{got['h']}，应为 {size[0]}×{size[1]}")
    if abs(got["duration"] - info["duration"]) > max(0.5, info["duration"] * 0.02):
        errors.append(f"成片时长 {got['duration']:.1f} 秒，和原片 {info['duration']:.1f} 秒对不上")
    if bad := ffmpeg("-v", "error", "-i", path, "-f", "null", "-", ok=True).strip():
        errors.append("视频有损坏的画面或声音：" + bad.splitlines()[0][-120:])
    af = ["-af", "silencedetect=n=-50dB:d=1"] if got["audio"] else ["-an"]
    log = ffmpeg("-i", path, "-vf", "scale=320:-2,blackdetect=d=0.4:pix_th=0.10", *af, "-f", "null", "-", ok=True)
    total = got["duration"] or 1
    black = [(float(a), float(b)) for a, b in re.findall(r"black_start:([\d.]+) black_end:([\d.]+)", log)]
    if sum(b - a for a, b in black) > total * 0.8:
        errors.append("画面几乎全黑")
    elif black and black[0][0] < 0.1:
        warnings.append(f"开头有 {black[0][1]:.1f} 秒黑屏")
    silence = sum(float(x) for x in re.findall(r"silence_duration: ([\d.]+)", log))
    if not got["audio"]:
        warnings.append("视频没有声音")
    elif silence > total * 0.9:
        warnings.append("声音几乎全程静音")
    if total < 5:
        warnings.append(f"时长只有 {total:.1f} 秒")
    if total > 900:
        warnings.append("超过 15 分钟，部分账号可能没有长视频权限")
    if min(info["w"], info["h"]) < 720:
        warnings.append(f"原片只有 {info['w']}×{info['h']}，放大后会不够清晰")
    return errors, warnings


def frame(video, out):
    """从视频里截一张有代表性的画面（前面一小段里挑，避开开头的黑屏）。"""
    out.parent.mkdir(parents=True, exist_ok=True)
    start = min(1.0, (probe(video).get("duration") or 0) * 0.1)
    ffmpeg("-y", "-ss", f"{start:.2f}", "-t", "20", "-i", video, "-vf", "fps=2,thumbnail=20", "-frames:v", "1", out)
    if not out.is_file():
        raise RuntimeError("没有截到画面")
    return out


def make_cover(image, size, out):
    """把封面改成目标比例。比例不同就补虚化背景，不裁掉封面上的字。"""
    w, h = size
    from PIL import Image, ImageFilter, ImageOps

    out.parent.mkdir(parents=True, exist_ok=True)
    src = Image.open(image).convert("RGB")
    fit = min(w / src.width, h / src.height)
    fg = src.resize((round(src.width * fit), round(src.height * fit)), Image.LANCZOS)
    canvas = ImageOps.fit(src, (w // 4, h // 4)).filter(ImageFilter.GaussianBlur(10)).resize((w, h))
    canvas = canvas.point(lambda v: int(v * 0.8))
    canvas.paste(fg, ((w - fg.width) // 2, (h - fg.height) // 2))
    canvas.save(out, quality=93)
    return out
