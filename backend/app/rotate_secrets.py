"""Rotate saved secrets while the API container is stopped."""

import argparse
import getpass
import sqlite3
import sys
from contextlib import closing
from pathlib import Path
from tempfile import NamedTemporaryFile
from uuid import uuid4

from cryptography.fernet import Fernet, InvalidToken, MultiFernet
from sqlalchemy.orm import Session

from app.config import get_settings
from app.database import SessionLocal, engine, init_db
from app.models import AwsCredential, InstanceSetting, User
from app.security import hash_password, validate_admin_password


def backup_database() -> Path:
    if engine.url.get_backend_name() != "sqlite" or not engine.url.database:
        raise RuntimeError("此命令适用于项目的 SQLite 数据库")
    database = Path(engine.url.database).resolve()
    if not database.is_file():
        raise RuntimeError("未找到已有的 SQLite 数据库，新部署可直接使用新密钥")
    directory = database.parent / "backups"
    directory.mkdir(mode=0o700, exist_ok=True)
    with NamedTemporaryFile(prefix=f"{database.stem}-before-rotation-", suffix=".db", dir=directory, delete=False) as file:
        backup = Path(file.name)
    try:
        with closing(sqlite3.connect(f"{database.as_uri()}?mode=ro", uri=True)) as source:
            with closing(sqlite3.connect(backup)) as destination:
                source.backup(destination)
                if destination.execute("PRAGMA integrity_check").fetchone() != ("ok",):
                    raise RuntimeError("数据库备份完整性检查失败")
    except Exception:
        backup.unlink(missing_ok=True)
        raise
    return backup


def rotate_stored_secrets(db: Session, previous_key: str, next_key: str) -> tuple[int, int]:
    try:
        cipher = MultiFernet([Fernet(next_key.encode("ascii")), Fernet(previous_key.encode("ascii"))])
    except (ValueError, UnicodeEncodeError) as exc:
        raise RuntimeError("旧 ENCRYPTION_KEY 格式有误") from exc

    credentials = 0
    password_records = 0
    try:
        for credential in db.query(AwsCredential).yield_per(128):
            credential.access_key_id_enc = cipher.rotate(credential.access_key_id_enc.encode()).decode()
            credential.secret_access_key_enc = cipher.rotate(credential.secret_access_key_enc.encode()).decode()
            credentials += 1
        for setting in db.query(InstanceSetting).filter(InstanceSetting.password_enc.is_not(None)).yield_per(128):
            if setting.password_enc:
                setting.password_enc = cipher.rotate(setting.password_enc.encode()).decode()
                password_records += 1
    except InvalidToken as exc:
        raise RuntimeError("部分记录无法解密，请核对旧密钥和数据库备份") from exc
    return credentials, password_records


def main() -> int:
    parser = argparse.ArgumentParser(description="在面板停止时轮换已有凭证和实例密码的加密密钥")
    parser.add_argument("--reset-admin", action="store_true", help="重置 ADMIN_USERNAME 的密码")
    parser.add_argument("--previous-key-stdin", action="store_true", help="从标准输入读取旧密钥")
    args = parser.parse_args()

    try:
        settings = get_settings()
        settings.validate_keys()
        if args.reset_admin:
            try:
                validate_admin_password(settings.admin_password)
                new_admin_password = hash_password(settings.admin_password)
            except ValueError as exc:
                raise RuntimeError(f"请更新 ADMIN_PASSWORD：{exc}") from exc
        if args.previous_key_stdin:
            previous_key = sys.stdin.readline().strip()
        elif sys.stdin.isatty():
            previous_key = getpass.getpass("旧 ENCRYPTION_KEY：").strip()
        else:
            raise RuntimeError("请使用交互终端或 --previous-key-stdin 传递旧密钥")
        if not previous_key:
            raise RuntimeError("请输入旧 ENCRYPTION_KEY")
        backup = backup_database()
        print(f"数据库备份：{backup}", flush=True)
        init_db()
        with SessionLocal.begin() as db:
            creds, passwords = rotate_stored_secrets(db, previous_key, settings.encryption_key)
            if args.reset_admin:
                admin = db.query(User).filter(
                    User.username == settings.admin_username, User.is_admin.is_(True)
                ).first()
                if not admin:
                    raise RuntimeError("ADMIN_USERNAME 未匹配已有管理员")
                admin.password_hash = new_admin_password
                admin.auth_id = uuid4().hex
        print(f"轮换完成。AWS 凭证 {creds} 组，实例密码 {passwords} 条。")
        return 0
    except RuntimeError as exc:
        print(f"轮换失败：{exc}", file=sys.stderr)
    except Exception:
        print("轮换失败。请检查数据库及备份目录权限，再重试。", file=sys.stderr)
    return 1


if __name__ == "__main__":
    raise SystemExit(main())
