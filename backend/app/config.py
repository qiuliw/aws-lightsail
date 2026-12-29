from base64 import urlsafe_b64decode, urlsafe_b64encode
from binascii import Error as Base64Error
from functools import lru_cache
from hashlib import sha256
from typing import Literal

from pydantic import Field
from pydantic_settings import BaseSettings, SettingsConfigDict


# Fingerprints of the published keys. The keys themselves are never shipped in configuration.
_PUBLISHED_SIGNING_KEY = "e6bba4927c275156f5f0a871cbafda7e65186f2f9283cf109ec3241a891c65f2"
_PUBLISHED_ENCRYPTION_KEY = "31f4fb2b8c3be0d024fff0adeba1874cd781a2e6cede017e628f016e60820153"
PUBLISHED_ADMIN_PASSWORD = "admin123"


class Settings(BaseSettings):
    model_config = SettingsConfigDict(env_file=".env", extra="ignore")

    secret_key: str = Field(default="", repr=False)
    encryption_key: str = Field(default="", repr=False)
    admin_username: str = "admin"
    admin_password: str = Field(default="", repr=False)
    database_url: str = "sqlite:////data/app.db"
    collect_interval_minutes: int = 60
    cors_origins: str = ""
    access_token_expire_minutes: int = Field(default=60 * 24, gt=0)
    jwt_algorithm: Literal["HS256"] = "HS256"

    def validate_keys(self) -> None:
        signing_key = self.secret_key.encode("utf-8")
        if (
            len(signing_key) < 32
            or self.secret_key != self.secret_key.strip()
            or self.secret_key == "change-me-to-a-long-random-string"
        ):
            raise RuntimeError("SECRET_KEY 必须是至少 32 字节的随机密钥")
        if sha256(signing_key).hexdigest() in {_PUBLISHED_SIGNING_KEY, _PUBLISHED_ENCRYPTION_KEY}:
            raise RuntimeError("SECRET_KEY 已进入过 Git 历史，请轮换后再启动")

        try:
            encryption_key = urlsafe_b64decode(self.encryption_key.encode("ascii"))
        except (Base64Error, UnicodeEncodeError):
            encryption_key = b""
        if len(encryption_key) != 32 or urlsafe_b64encode(encryption_key).decode("ascii") != self.encryption_key:
            raise RuntimeError("ENCRYPTION_KEY 必须是由 Fernet 生成的密钥")
        if sha256(self.encryption_key.encode("ascii")).hexdigest() == _PUBLISHED_ENCRYPTION_KEY:
            raise RuntimeError("ENCRYPTION_KEY 已进入过 Git 历史，请迁移并轮换后再启动")
        if self.secret_key == self.encryption_key:
            raise RuntimeError("SECRET_KEY 和 ENCRYPTION_KEY 必须分别生成")

    @property
    def cors_origin_list(self) -> list[str]:
        if not self.cors_origins.strip():
            # 默认覆盖本地开发与 Docker 访问来源；生产同源反代不依赖 CORS
            return [
                "http://localhost:5173",
                "http://127.0.0.1:5173",
                "http://localhost:8080",
                "http://127.0.0.1:8080",
            ]
        return [o.strip() for o in self.cors_origins.split(",") if o.strip()]


@lru_cache
def get_settings() -> Settings:
    return Settings()
