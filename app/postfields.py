"""T8 发表页附加字段的本地预检（短标题 / 草稿与定时互斥）。纯函数，建任务时调用；执行时仍以页面提示为准。

2026-11-26 实测短标题规则（selectors.json `_short_title_note`）：
  - 至少 6 个字（按字符数，空格也算）；
  - 最多 16 个字（中文算 1，英文/数字/空格算半个）；
  - 符号只支持书名号、引号、冒号、加号、问号、百分号、℃，逗号用空格代替；表情、#、@、中文逗号/叹号都会被拒。
本地只拦「肯定不行」的，拿不准的放过去交给页面判断（页面报错时任务失败、不发表）。
"""
from __future__ import annotations

import re

SHORT_MIN = 6
SHORT_MAX = 16
# 允许：中日韩文字、字母、数字、空白，以及页面列出的符号
_ALLOWED = re.compile(r"^[一-鿿㐀-䶿A-Za-z0-9\s《》〈〉“”‘’\"'：:+＋?？%％℃]*$")


def _weight(s: str) -> float:
    return sum(0.5 if ord(ch) < 128 else 1 for ch in s)


def check_short_title(text: str) -> str | None:
    """合规返回 None，否则返回给用户看的原因。空串 = 不填，合规。"""
    s = text or ""
    if not s.strip():
        return None
    if len(s) < SHORT_MIN:
        return f"短标题至少 {SHORT_MIN} 个字（现在 {len(s)} 个）"
    if _weight(s) > SHORT_MAX:
        return f"短标题最多 {SHORT_MAX} 个字（英文数字算半个），现在约 {_weight(s):g} 个"
    if not _ALLOWED.match(s):
        bad = "".join(dict.fromkeys(ch for ch in s if not _ALLOWED.match(ch)))
        return f"短标题里有不支持的符号「{bad}」：只支持书名号、引号、冒号、加号、问号、百分号、℃，逗号请用空格代替"
    return None


def check_draft(as_draft: bool, publish_at: str) -> str | None:
    """页面实测：「使用定时发表将无法保存草稿」。"""
    if as_draft and (publish_at or "").strip():
        return "存草稿不能同时设定时（视频号规定）：请清空定时，或取消「只存草稿」"
    return None
