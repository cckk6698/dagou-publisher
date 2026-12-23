"""T9 同名文件配对（对照文档第 30 项）：素材旁边同名的文本当描述、同名图片当封面候选，并从描述里提取 #话题。

只读本机文件，不碰数据库和浏览器。每次预览/排队时现读，所以导入后再改 txt 也能生效。
失败路径：文本读不出（编码不对 / 被占用 / 太大）→ 返回 note 说明原因，调用方退回表单描述，不会让整批失败。
"""
from __future__ import annotations

import re
from dataclasses import dataclass, field
from pathlib import Path

TEXT_EXTS = (".txt", ".md", ".text")
IMAGE_EXTS = (".jpg", ".jpeg", ".png", ".webp", ".bmp")
MAX_TEXT_BYTES = 64 * 1024        # 视频号描述上限 1000 字，64KB 足够；再大多半是放错了文件
_ENCODINGS = ("utf-8-sig", "gb18030")
# #话题：# 前面不能紧挨字母数字（避免把「C#」当话题），到空白 / 下一个 # / 常见分隔符为止
_TOPIC = re.compile(r"(?<![A-Za-z0-9])[#＃]([^\s#＃,，、;；。！!？?]+)")


@dataclass
class Sidecar:
    descr_file: str = ""
    descr: str | None = None      # None = 没找到或读不出
    cover_file: str = ""
    notes: list[str] = field(default_factory=list)


def _same_name(video: Path, exts: tuple[str, ...]) -> Path | None:
    """同目录、同名（不分大小写）、扩展名在 exts 里的第一个文件；按 exts 顺序优先。"""
    try:
        siblings = {p.name.lower(): p for p in video.parent.iterdir() if p.is_file()}
    except OSError:
        return None
    for ext in exts:
        hit = siblings.get((video.stem + ext).lower())
        if hit is not None:
            return hit
    return None


def read_text(path: Path) -> str:
    """按 UTF-8（含 BOM）→ GB18030 依次试；都不行抛 ValueError。"""
    if path.stat().st_size > MAX_TEXT_BYTES:
        raise ValueError(f"文件太大（{path.stat().st_size // 1024} KB），不像描述文本")
    raw = path.read_bytes()
    for enc in _ENCODINGS:
        try:
            return raw.decode(enc).replace("\r\n", "\n").replace("\r", "\n").strip()
        except UnicodeDecodeError:
            continue
    raise ValueError("编码识别不了（请另存为 UTF-8）")


def find_sidecar(video_path: str) -> Sidecar:
    out = Sidecar()
    video = Path(video_path)
    txt = _same_name(video, TEXT_EXTS)
    if txt is not None:
        out.descr_file = str(txt)
        try:
            out.descr = read_text(txt)
        except (OSError, ValueError) as e:
            out.notes.append(f"同名文本 {txt.name} 读不出：{e}")
    img = _same_name(video, IMAGE_EXTS)
    if img is not None:
        out.cover_file = str(img)
    return out


def extract_topics(text: str) -> tuple[str, list[str]]:
    """把描述里的 #话题 摘出来：返回（去掉话题后的描述, 话题列表[去重保序]）。"""
    topics = list(dict.fromkeys(m.group(1) for m in _TOPIC.finditer(text or "")))
    rest = _TOPIC.sub("", text or "")
    rest = re.sub(r"[ \t]{2,}", " ", rest)
    rest = "\n".join(line.strip() for line in rest.split("\n")).strip()
    return rest, topics


def merge_topics(form_topics: str, extra: list[str]) -> str:
    """表单话题 + 提取出的话题，去重后拼成「#a #b」。"""
    base = [t for t in re.split(r"[#＃\s,，、]+", form_topics or "") if t]
    allt = list(dict.fromkeys(base + list(extra)))
    return " ".join(f"#{t}" for t in allt)
