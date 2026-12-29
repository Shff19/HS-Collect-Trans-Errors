"""User-scoped Windows DPAPI or environment references; never return secrets."""
import base64
import ctypes
import os


class Blob(ctypes.Structure):
    _fields_ = [("size", ctypes.c_ulong), ("data", ctypes.POINTER(ctypes.c_ubyte))]


def _dpapi(value, decrypt=False):
    raw = ctypes.create_string_buffer(value)
    source = Blob(len(value), ctypes.cast(raw, ctypes.POINTER(ctypes.c_ubyte)))
    result = Blob()
    fn = ctypes.windll.crypt32.CryptUnprotectData if decrypt else ctypes.windll.crypt32.CryptProtectData
    if not fn(ctypes.byref(source), None, None, None, None, 1, ctypes.byref(result)):
        raise ValueError("Windows 凭据加解密失败，请重新输入密钥或使用环境变量。")
    try:
        return ctypes.string_at(result.data, result.size)
    finally:
        ctypes.windll.kernel32.LocalFree(result.data)


def protect(value):
    if os.name != "nt":
        raise ValueError("非 Windows 平台请使用密钥环境变量。")
    return "dpapi:" + base64.b64encode(_dpapi(value.encode())).decode()


def reveal(settings):
    if settings.get("key_env"):
        key = os.environ.get(settings["key_env"], "")
        if not key:
            raise ValueError("密钥环境变量为空，请设置后重新启动。")
        return key
    secret = settings.get("secret", "")
    if not secret:
        return ""
    if not secret.startswith("dpapi:") or os.name != "nt":
        raise ValueError("当前用户无法读取密钥，请重新配置。")
    return _dpapi(base64.b64decode(secret[6:]), True).decode()


def public_settings(settings):
    return {**{k: v for k, v in settings.items() if k not in ("secret", "api_key", "clear_key")},
            "has_key": bool(settings.get("secret") or settings.get("key_env"))}
