import logging

from sqlalchemy.orm import Session

from app.config import PUBLISHED_ADMIN_PASSWORD, get_settings
from app.models import AwsCredential, InstanceSetting, User
from app.security import decrypt_secret, hash_password, validate_admin_password, verify_password

logger = logging.getLogger(__name__)


def seed_admin(db: Session) -> None:
    """仅在用户表为空时创建管理员。"""
    if db.query(User.id).first():
        for (password_hash,) in db.query(User.password_hash).filter(User.is_admin.is_(True)):
            if verify_password(PUBLISHED_ADMIN_PASSWORD, password_hash):
                raise RuntimeError("已有管理员仍使用已公开的初始密码，请先通过 rotate_secrets 重置")
        return
    settings = get_settings()
    try:
        validate_admin_password(settings.admin_password)
        password_hash = hash_password(settings.admin_password)
    except ValueError as exc:
        raise RuntimeError(f"首次启动需要设置 ADMIN_PASSWORD：{exc}") from exc
    admin = User(
        username=settings.admin_username,
        password_hash=password_hash,
        is_admin=True,
    )
    db.add(admin)
    db.commit()
    logger.info("已创建初始管理员 username=%s", settings.admin_username)


def validate_stored_secrets(db: Session) -> None:
    """切换加密密钥后，在调度任务启动前核对数据库。"""
    try:
        for access_key, secret_key in db.query(
            AwsCredential.access_key_id_enc, AwsCredential.secret_access_key_enc
        ).yield_per(128):
            decrypt_secret(access_key)
            decrypt_secret(secret_key)
        for (password,) in db.query(InstanceSetting.password_enc).filter(
            InstanceSetting.password_enc.is_not(None)
        ).yield_per(128):
            if password:
                decrypt_secret(password)
    except RuntimeError as exc:
        raise RuntimeError("当前 ENCRYPTION_KEY 无法解密已有数据，请先完成密钥轮换") from exc
