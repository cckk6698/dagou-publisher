"""一次只操作一个账号：谁在上传、填写，谁拿着「轮次」。

停下等用户（扫码、验证、点发布）时把轮次交出来，让后面的账号先做，不再一个等着全都等着。
用户处理完，要接着自动填的再排队拿回来；窗口一直开着，不会丢填好的内容。
"""
from __future__ import annotations

import asyncio
import contextlib

owner: int | None = None     # 正在操作的任务
PARKED: set[int] = set()     # 窗口开着、停下等用户的任务
BACK: set[int] = set()       # 用户处理完了，等前面的做完好接着填


async def take(tid: int) -> None:
    global owner
    BACK.add(tid)
    try:
        while owner not in (None, tid):
            await asyncio.sleep(0.5)
        owner = tid
    finally:
        BACK.discard(tid)
    PARKED.discard(tid)


def park(tid: int) -> bool:
    """要等用户了。返回之前是不是拿着轮次。"""
    global owner
    if owner != tid:
        return False
    owner = None
    PARKED.add(tid)
    return True


def drop(tid: int) -> None:
    """这条结束了。"""
    global owner
    PARKED.discard(tid)
    if owner == tid:
        owner = None


@contextlib.asynccontextmanager
async def away(tid: int):
    """这段时间在等用户；等到了再把轮次拿回来接着做。中途出错就不拿了。"""
    had = park(tid)
    yield
    if had:
        await take(tid)
