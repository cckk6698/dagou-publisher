"""密钥加密后再存进数据库：用 Windows 自带的 DPAPI，只有这台电脑上的这个 Windows 用户能解开。

存成 "dpapi:" + base64。没有这个开头的是旧版留下的明文，seal_old() 启动时换成加密的。
换电脑、换用户后解不开：unseal 返回 None，调用方提示用户重新填，不报错也不清掉原值。
"""
from __future__ import annotations

import base64
import ctypes
import sys
from ctypes import wintypes

HEAD = "dpapi:"


class _Blob(ctypes.Structure):
    _fields_ = [("n", wintypes.DWORD), ("p", ctypes.POINTER(ctypes.c_char))]


def _crypt(name: str, data: bytes) -> bytes:
    fn = getattr(ctypes.WinDLL("crypt32", use_last_error=True), name)
    fn.argtypes = [ctypes.POINTER(_Blob), ctypes.c_void_p, ctypes.c_void_p, ctypes.c_void_p, ctypes.c_void_p, wintypes.DWORD, ctypes.POINTER(_Blob)]
    fn.restype = wintypes.BOOL
    free = ctypes.WinDLL("kernel32").LocalFree
    free.argtypes = [ctypes.c_void_p]
    buf, out = ctypes.create_string_buffer(data, len(data)), _Blob()
    src = _Blob(len(data), ctypes.cast(buf, ctypes.POINTER(ctypes.c_char)))
    if not fn(ctypes.byref(src), None, None, None, None, 1, ctypes.byref(out)):  # 1 = 不弹任何窗口
        raise OSError(ctypes.get_last_error(), name)
    try:
        return ctypes.string_at(out.p, out.n)
    finally:
        free(ctypes.cast(out.p, ctypes.c_void_p))


def seal(text: str) -> str:
    if not text or text.startswith(HEAD) or sys.platform != "win32":
        return text
    return HEAD + base64.b64encode(_crypt("CryptProtectData", text.encode())).decode()


def unseal(text: str) -> str | None:
    """解不开返回 None。"""
    if not (text or "").startswith(HEAD):
        return text or ""
    try:
        return _crypt("CryptUnprotectData", base64.b64decode(text[len(HEAD):])).decode()
    except (OSError, ValueError, AttributeError):
        return None
