"""安全基础设施：密码哈希（pwdlib）+ JWT/Session 双模式令牌。

- AUTH_MODE=jwt    : 签发 access/refresh 两份无状态 JWT
- AUTH_MODE=session: 签发随机会话 token（server 端存 DB），依赖方解析
本模块不直接依赖 DB，token 的"是谁"统一对外暴露为 claims dict。
"""

import secrets
from datetime import datetime, timedelta, timezone
from functools import lru_cache

import jwt

from config import settings


@lru_cache(maxsize=1)
def _password_hash():
    """按需加载 pwdlib，别放在模块顶层。

    2026-11-11：本模块除了密码哈希，还是 `scripts/alert_pusher.resolve_webhook()`
    解密通知渠道密钥的入口。影子账号盯盘由 supervisor 以 root 启动，而 pwdlib 只装在
    应用用户的 ~/.local user site 里，root 的 sys.path 找不到它。顶层 import 会让
    「读一个 webhook 配置」直接抛 ModuleNotFoundError，钉钉推送被 try/except 吞掉，
    全天一条消息都发不出去。加解密函数本来就是函数内 import 风格，密码哈希照此办理。
    """
    from pwdlib import PasswordHash

    return PasswordHash.recommended()


def hash_password(plain: str) -> str:
    return _password_hash().hash(plain)


def verify_password(plain: str, hashed: str) -> bool:
    try:
        return _password_hash().verify(plain, hashed)
    except Exception:
        return False


# ---------------------------------------------------------------
# 通用 claims 构建
# ---------------------------------------------------------------

def _now() -> datetime:
    return datetime.now(timezone.utc)


def _sub_from_user(user_id: str) -> str:
    return f"uid:{user_id}"


def _user_id_from_sub(sub: str) -> str:
    return sub.split(":", 1)[1] if ":" in sub else sub


# ---------------------------------------------------------------
# JWT 模式
# ---------------------------------------------------------------

def create_access_token(user_id: str, extra: dict | None = None) -> str:
    payload = {
        "sub": _sub_from_user(user_id),
        "type": "access",
        "iat": _now(),
        "exp": _now() + timedelta(minutes=settings.jwt_access_expire_minutes),
    }
    if extra:
        payload.update(extra)
    return jwt.encode(payload, settings.jwt_secret, algorithm=settings.jwt_algorithm)


def create_refresh_token(user_id: str) -> str:
    payload = {
        "sub": _sub_from_user(user_id),
        "type": "refresh",
        "iat": _now(),
        "exp": _now() + timedelta(days=settings.jwt_refresh_expire_days),
    }
    return jwt.encode(payload, settings.jwt_secret, algorithm=settings.jwt_algorithm)


def decode_token(token: str, expected_type: str | None = None) -> dict:
    """校验并解码。非法/过期抛 jwt 异常，调用方捕获后转统一错误。"""
    payload = jwt.decode(
        token, settings.jwt_secret, algorithms=[settings.jwt_algorithm]
    )
    if expected_type and payload.get("type") != expected_type:
        raise jwt.InvalidTokenError(f"期望 {expected_type} 令牌，实际 {payload.get('type')}")
    return payload


# ---------------------------------------------------------------
# Session 模式
# ---------------------------------------------------------------

def create_session_token() -> str:
    """无状态随机 token，配合 server 端 sessions 表一起用。"""
    return secrets.token_urlsafe(48)


def session_cookie_max_age() -> int:
    return settings.session_expire_hours * 3600


# ---------------------------------------------------------------
# 通知渠道敏感字段落盘加密（AES-GCM）
# ---------------------------------------------------------------

def _secret_key() -> bytes:
    import hashlib

    raw = (settings.jwt_secret or "insecure-default-notify-key").encode()
    return hashlib.sha256(raw).digest()


def encrypt_secret(plaintext: str) -> str:
    """AES-GCM 对称加密：SMTP 密码、钉钉/飞书机器人 secret 等落盘前加密。"""
    if not plaintext:
        return ""
    import base64
    import os

    from cryptography.hazmat.primitives.ciphers.aead import AESGCM

    nonce = os.urandom(12)
    ct = AESGCM(_secret_key()).encrypt(nonce, plaintext.encode(), None)
    return base64.urlsafe_b64encode(nonce + ct).decode()


def decrypt_secret(token: str) -> str:
    if not token:
        return ""
    import base64

    from cryptography.hazmat.primitives.ciphers.aead import AESGCM

    raw = base64.urlsafe_b64decode(token.encode())
    return AESGCM(_secret_key()).decrypt(raw[:12], raw[12:], None).decode()
