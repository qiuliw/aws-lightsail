from datetime import datetime, timedelta, timezone
from typing import Any

import bcrypt
from cryptography.fernet import Fernet, InvalidToken
from jose import JWTError, jwt

from app.config import get_settings


def hash_password(password: str) -> str:
    encoded = password.encode("utf-8")
    if len(encoded) > 72:
        raise ValueError("密码不能超过 72 字节")
    return bcrypt.hashpw(encoded, bcrypt.gensalt()).decode("utf-8")


def validate_admin_password(password: str) -> None:
    if len(password.strip()) < 12:
        raise ValueError("管理员密码至少需要 12 个字符")


def verify_password(plain: str, hashed: str) -> bool:
    try:
        return bcrypt.checkpw(plain.encode("utf-8"), hashed.encode("utf-8"))
    except Exception:  # noqa: BLE001
        return False


def create_access_token(user_id: int, auth_id: str) -> str:
    settings = get_settings()
    expire = datetime.now(timezone.utc) + timedelta(minutes=settings.access_token_expire_minutes)
    payload = {"sub": str(user_id), "sid": auth_id, "exp": expire}
    return jwt.encode(payload, settings.secret_key, algorithm=settings.jwt_algorithm)


def decode_access_token(token: str) -> dict[str, Any]:
    settings = get_settings()
    try:
        return jwt.decode(
            token, settings.secret_key, algorithms=[settings.jwt_algorithm],
            options={"require_exp": True, "require_sub": True},
        )
    except JWTError as exc:
        raise ValueError("无效或过期的令牌") from exc


def _fernet() -> Fernet:
    settings = get_settings()
    key = (settings.encryption_key or "").strip()
    if not key:
        raise RuntimeError("未配置 ENCRYPTION_KEY，无法加密 AWS 凭证")
    try:
        return Fernet(key.encode("utf-8"))
    except Exception as exc:  # noqa: BLE001
        raise RuntimeError("ENCRYPTION_KEY 无效，请使用 Fernet.generate_key() 生成") from exc


def encrypt_secret(value: str) -> str:
    return _fernet().encrypt(value.encode("utf-8")).decode("utf-8")


def decrypt_secret(token: str) -> str:
    try:
        return _fernet().decrypt(token.encode("utf-8")).decode("utf-8")
    except InvalidToken as exc:
        raise RuntimeError("无法解密已保存的数据，请核对 ENCRYPTION_KEY") from exc


def mask_access_key(access_key_id: str) -> str:
    if len(access_key_id) <= 8:
        return "*" * len(access_key_id)
    return f"{access_key_id[:4]}****{access_key_id[-4:]}"
