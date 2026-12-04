"""密码哈希、JWT 登录凭证与 kubeconfig 加密。

安全约定：
- 用户密码使用 PBKDF2-HMAC-SHA256 加盐哈希，数据库不保存明文；
- JWT 使用 HS256 签名，密钥来自 SECRET_KEY；
- kubeconfig 使用 AES-256-GCM 加密，nonce 随机生成并与密文一起存储。
"""

from __future__ import annotations

import base64
import hashlib
import hmac
import os
from datetime import datetime, timedelta, timezone

import jwt
from cryptography.hazmat.primitives.ciphers.aead import AESGCM

_PBKDF2_ITERATIONS = 390_000  # 迭代次数越高越难暴力破解，但登录耗时也会增加
_ALGORITHM = "HS256"


def hash_password(password: str) -> str:
    """生成 `pbkdf2_sha256$迭代次数$盐$哈希` 格式的密码哈希。"""
    salt = os.urandom(16)
    digest = hashlib.pbkdf2_hmac(
        "sha256", password.encode("utf-8"), salt, _PBKDF2_ITERATIONS
    )
    return f"pbkdf2_sha256${_PBKDF2_ITERATIONS}${base64.urlsafe_b64encode(salt).decode()}${base64.urlsafe_b64encode(digest).decode()}"


def verify_password(password: str, encoded: str) -> bool:
    """校验明文密码与数据库中的哈希是否匹配。"""
    try:
        scheme, iterations, salt_b64, digest_b64 = encoded.split("$", 3)
    except ValueError:
        return False
    if scheme != "pbkdf2_sha256":
        return False
    salt = base64.urlsafe_b64decode(salt_b64.encode())
    expected = base64.urlsafe_b64decode(digest_b64.encode())
    actual = hashlib.pbkdf2_hmac(
        "sha256", password.encode("utf-8"), salt, int(iterations)
    )
    # 使用常量时间比较，避免时序侧信道
    return hmac.compare_digest(actual, expected)


def create_access_token(
    *, user_id: int, username: str, role: str, secret_key: str, expires_minutes: int
) -> str:
    """签发 JWT。sub 为用户 ID，role 用于接口层快速鉴权。"""
    now = datetime.now(timezone.utc)
    payload = {
        "sub": str(user_id),
        "username": username,
        "role": role,
        "iat": now,
        "exp": now + timedelta(minutes=expires_minutes),
    }
    return jwt.encode(payload, secret_key, algorithm=_ALGORITHM)


def decode_access_token(token: str, secret_key: str) -> dict:
    """解析并校验 JWT；失败统一转换为 ValueError，由依赖层返回 401。"""
    try:
        payload = jwt.decode(token, secret_key, algorithms=[_ALGORITHM])
    except jwt.PyJWTError as exc:  # pragma: no cover - 通过 API 测试覆盖
        raise ValueError("无效或已过期的登录凭证") from exc
    if "sub" not in payload:
        raise ValueError("登录凭证缺少 subject")
    return payload


class KubeconfigCipher:
    """kubeconfig 的 AES-256-GCM 加解密器。"""

    def __init__(self, key: bytes) -> None:
        """校验并保存 32 字节 AES 密钥。"""
        if len(key) != 32:
            raise ValueError("AES-256-GCM key must be 32 bytes")
        self._aes = AESGCM(key)

    def encrypt(self, plaintext: str) -> str:
        """加密字符串，返回 `base64(nonce + 密文)`。"""
        nonce = os.urandom(12)  # GCM 推荐 12 字节随机 nonce
        ciphertext = self._aes.encrypt(nonce, plaintext.encode("utf-8"), None)
        return base64.urlsafe_b64encode(nonce + ciphertext).decode()

    def decrypt(self, token: str) -> str:
        """解密 `encrypt` 生成的 token；篡改或密钥错误会抛出异常。"""
        raw = base64.urlsafe_b64decode(token.encode())
        nonce, ciphertext = raw[:12], raw[12:]
        return self._aes.decrypt(nonce, ciphertext, None).decode("utf-8")
