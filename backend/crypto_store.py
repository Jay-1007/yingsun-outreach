import base64
import hashlib
import hmac
import os
import secrets
from pathlib import Path

from .config import get_data_dir

_PREFIX = "enc:v1:"
SECRET_SETTING_KEYS = ("gemini_api_key", "serper_api_key")


def get_master_key_file() -> Path:
    return get_data_dir() / ".master.key"


def read_master_key_file(key_file: Path) -> bytes:
    """
    读取密钥文件；不存在或长度不足时返回空。
    密钥是 32 个随机字节，首尾可能恰好是空格或换行，绝不能直接 strip，否则约 4.6% 的新密钥会被当成无效而重新生成；
    只有长度不是 32（例如手工复制时多带了换行）才去掉首尾空白
    """
    if not key_file.is_file():
        return b""
    raw = key_file.read_bytes()
    if len(raw) != 32:
        raw = raw.strip()[:32]
    return raw if len(raw) == 32 else b""


def _get_master_key() -> bytes:
    key_file = get_master_key_file()
    saved = read_master_key_file(key_file)
    if saved:
        return saved
    key = secrets.token_bytes(32)
    key_file.parent.mkdir(parents=True, exist_ok=True)
    key_file.write_bytes(key)
    try:
        os.chmod(key_file, 0o600)
    except Exception:
        pass
    return key


def _keystream(enc_key: bytes, nonce: bytes, length: int) -> bytes:
    out = bytearray()
    counter = 0
    while len(out) < length:
        block = hashlib.sha256(enc_key + nonce + counter.to_bytes(4, "big")).digest()
        out.extend(block)
        counter += 1
    return bytes(out[:length])


def encrypt_secret(plaintext: str) -> str:
    """使用当前工作空间独立主密钥执行 CTR 流加密 + HMAC-SHA256 认证保护，零外部 C 扩展依赖"""
    val = (plaintext or "").strip()
    if not val:
        return ""
    if val.startswith(_PREFIX):
        return val

    master = _get_master_key()
    enc_key = hmac.new(master, b"outreach-enc-v1", hashlib.sha256).digest()
    mac_key = hmac.new(master, b"outreach-mac-v1", hashlib.sha256).digest()

    nonce = secrets.token_bytes(16)
    pt_bytes = val.encode("utf-8")
    stream = _keystream(enc_key, nonce, len(pt_bytes))
    ct_bytes = bytes(a ^ b for a, b in zip(pt_bytes, stream))
    tag = hmac.new(mac_key, nonce + ct_bytes, hashlib.sha256).digest()[:16]

    b64_n = base64.urlsafe_b64encode(nonce).decode("ascii")
    b64_c = base64.urlsafe_b64encode(ct_bytes).decode("ascii")
    b64_t = base64.urlsafe_b64encode(tag).decode("ascii")
    return f"{_PREFIX}{b64_n}:{b64_c}:{b64_t}"


def decrypt_secret_with_key(stored: str, master: bytes) -> str:
    """使用指定主密钥解密密文（用于跨机数据包合并迁移时解开来源工作空间的密文）"""
    val = (stored or "").strip()
    if not val:
        return ""
    if not val.startswith(_PREFIX):
        return val
    if not master or len(master) < 32:
        return ""
    try:
        body = val[len(_PREFIX) :]
        b64_n, b64_c, b64_t = body.split(":", 2)
        nonce = base64.urlsafe_b64decode(b64_n.encode("ascii"))
        ct_bytes = base64.urlsafe_b64decode(b64_c.encode("ascii"))
        tag = base64.urlsafe_b64decode(b64_t.encode("ascii"))

        enc_key = hmac.new(master[:32], b"outreach-enc-v1", hashlib.sha256).digest()
        mac_key = hmac.new(master[:32], b"outreach-mac-v1", hashlib.sha256).digest()

        expected_tag = hmac.new(mac_key, nonce + ct_bytes, hashlib.sha256).digest()[:16]
        if not hmac.compare_digest(tag, expected_tag):
            return ""

        stream = _keystream(enc_key, nonce, len(ct_bytes))
        pt_bytes = bytes(a ^ b for a, b in zip(ct_bytes, stream))
        return pt_bytes.decode("utf-8")
    except Exception:
        return ""


def decrypt_secret(stored: str) -> str:
    val = (stored or "").strip()
    if not val:
        return ""
    if not val.startswith(_PREFIX):
        # 兼容平滑读取尚未迁移的旧明文
        return val
    return decrypt_secret_with_key(val, _get_master_key())


def mask_secret(plaintext: str) -> str:
    """前端展示脱敏掩码（例如 AIza••••P0Kg）"""
    s = (plaintext or "").strip()
    if not s:
        return ""
    if len(s) <= 8:
        return "••••••••"
    return f"{s[:4]}••••••••{s[-4:]}"


def is_masked_placeholder(val: str) -> bool:
    return "••••" in (val or "")
