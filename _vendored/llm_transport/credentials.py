"""Unified Credential Abstraction (Windows DPAPI / AES-GCM / Env Fallback).

Adheres strictly to AGENTS.md Rule 6:
  - Secrets NEVER leave the local Python backend or appear in HTTP responses.
  - Supports Windows DPAPI when running on Windows, AES-GCM local vault when
    `cryptography` is installed, and environment variable fallback.
"""
from __future__ import annotations

import base64
import hashlib
import json
import os
import sys
from pathlib import Path

try:
    from cryptography.hazmat.primitives.ciphers.aead import AESGCM
except ImportError:  # pragma: no cover
    AESGCM = None


def redact_secret(value: str | None) -> str:
    if not value:
        return ""
    s = str(value)
    if len(s) <= 8:
        return "***"
    return f"{s[:4]}...{s[-4:]}"


class CredentialStore:
    """Local encrypted credential store with zero browser/log exposure."""

    def __init__(self, vault_path: Path, *, master_secret: bytes | None = None) -> None:
        self.vault_path = Path(vault_path)
        self._master_secret = master_secret
        self._cached_master_key: bytes | None = None

    @property
    def _master_key(self) -> bytes:
        if self._cached_master_key is None:
            self._cached_master_key = self._derive_key(self._master_secret, self.vault_path)
        return self._cached_master_key

    @staticmethod
    def _derive_key(master_secret: bytes | None, vault_path: Path | None = None) -> bytes:
        if master_secret:
            return hashlib.sha256(master_secret).digest()
        env_seed = os.environ.get("HS_DASHBOARD_VAULT_SEED", "").strip()
        if env_seed:
            return hashlib.sha256(env_seed.encode("utf-8")).digest()
        # Generate or load a machine-local random 32-byte key alongside the vault (never a hardcoded constant).
        key_file = (vault_path.parent if vault_path is not None else Path.home()) / ".hs_vault.key"
        if key_file.is_file():
            raw = key_file.read_bytes()
            if len(raw) >= 32:
                return hashlib.sha256(raw).digest()
        key_file.parent.mkdir(parents=True, exist_ok=True)
        raw = os.urandom(32)
        flags = os.O_WRONLY | os.O_CREAT | os.O_EXCL
        if hasattr(os, "O_BINARY"):
            flags |= os.O_BINARY
        try:
            fd = os.open(str(key_file), flags, 0o600)
            try:
                os.write(fd, raw)
            finally:
                os.close(fd)
        except FileExistsError:
            existing = key_file.read_bytes()
            if len(existing) >= 32:
                return hashlib.sha256(existing).digest()
            key_file.write_bytes(raw)
        try:
            os.chmod(key_file, 0o600)
        except OSError:
            pass
        return hashlib.sha256(raw).digest()

    def _encrypt_bytes(self, plaintext: bytes) -> dict[str, str]:
        if sys.platform == "win32":  # pragma: no cover
            try:
                return {"scheme": "dpapi", "blob": self._dpapi_protect(plaintext)}
            except Exception:
                pass
        if AESGCM is not None:
            nonce = os.urandom(12)
            ct = AESGCM(self._master_key).encrypt(nonce, plaintext, None)
            return {
                "scheme": "aes-256-gcm",
                "nonce": base64.b64encode(nonce).decode("ascii"),
                "blob": base64.b64encode(ct).decode("ascii"),
            }
        raise RuntimeError("No secure encryption backend available (install cryptography or run on Windows DPAPI)")

    def _decrypt_bytes(self, record: dict[str, str]) -> bytes:
        scheme = record.get("scheme")
        if scheme == "dpapi" and sys.platform == "win32":  # pragma: no cover
            return self._dpapi_unprotect(record["blob"])
        if scheme == "aes-256-gcm" and AESGCM is not None:
            nonce = base64.b64decode(record["nonce"])
            ct = base64.b64decode(record["blob"])
            return AESGCM(self._master_key).decrypt(nonce, ct, None)
        raise RuntimeError(f"Unsupported credential encryption scheme: {scheme}")

    @staticmethod
    def _dpapi_protect(data: bytes) -> str:  # pragma: no cover
        import ctypes
        from ctypes import wintypes

        class DATA_BLOB(ctypes.Structure):
            _fields_ = [("cbData", wintypes.DWORD), ("pbData", ctypes.POINTER(ctypes.c_char))]

        in_blob = DATA_BLOB(len(data), ctypes.create_string_buffer(data, len(data)))
        out_blob = DATA_BLOB()
        if not ctypes.windll.crypt32.CryptProtectData(
            ctypes.byref(in_blob), None, None, None, None, 0, ctypes.byref(out_blob)
        ):
            raise OSError("CryptProtectData failed")
        try:
            raw = ctypes.string_at(out_blob.pbData, out_blob.cbData)
            return base64.b64encode(raw).decode("ascii")
        finally:
            ctypes.windll.kernel32.LocalFree(out_blob.pbData)

    @staticmethod
    def _dpapi_unprotect(blob_b64: str) -> bytes:  # pragma: no cover
        import ctypes
        from ctypes import wintypes

        class DATA_BLOB(ctypes.Structure):
            _fields_ = [("cbData", wintypes.DWORD), ("pbData", ctypes.POINTER(ctypes.c_char))]

        data = base64.b64decode(blob_b64)
        in_blob = DATA_BLOB(len(data), ctypes.create_string_buffer(data, len(data)))
        out_blob = DATA_BLOB()
        if not ctypes.windll.crypt32.CryptUnprotectData(
            ctypes.byref(in_blob), None, None, None, None, 0, ctypes.byref(out_blob)
        ):
            raise OSError("CryptUnprotectData failed")
        try:
            return ctypes.string_at(out_blob.pbData, out_blob.cbData)
        finally:
            ctypes.windll.kernel32.LocalFree(out_blob.pbData)

    def _load_vault(self) -> dict[str, dict[str, str]]:
        if not self.vault_path.is_file():
            return {}
        return json.loads(self.vault_path.read_text(encoding="utf-8"))

    def set_secret(self, provider: str, secret: str) -> None:
        vault = self._load_vault()
        vault[provider] = self._encrypt_bytes(secret.encode("utf-8"))
        self.vault_path.parent.mkdir(parents=True, exist_ok=True)
        self.vault_path.write_text(json.dumps(vault, indent=2) + "\n", encoding="utf-8", newline="\n")

    def get_secret(self, provider: str, *, env_var: str | None = None) -> str | None:
        if env_var and os.environ.get(env_var):
            return os.environ[env_var]
        vault = self._load_vault()
        rec = vault.get(provider)
        if not rec:
            return None
        return self._decrypt_bytes(rec).decode("utf-8")

    def public_status(self) -> dict[str, bool]:
        """Safe status payload for UI/HTTP responses (never leaks secrets)."""
        vault = self._load_vault()
        return {k: True for k in sorted(vault.keys())}
