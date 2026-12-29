from __future__ import annotations

from datetime import datetime, timezone

from sqlalchemy.orm import Session

from app.models import AwsCredential, InstanceSetting, TrafficUsage, User
from app.security import decrypt_secret


class NoCredentialsError(Exception):
    pass


def get_credential(user: User, credential_id: int | None = None) -> AwsCredential:
    if not user.credentials:
        raise NoCredentialsError("请先绑定 AWS 凭证")
    if credential_id is not None:
        for c in user.credentials:
            if c.id == credential_id:
                return c
        raise NoCredentialsError(f"凭证不存在: {credential_id}")
    cred = user.default_credential
    if not cred:
        raise NoCredentialsError("请先绑定 AWS 凭证")
    return cred


def get_credential_keys(cred: AwsCredential) -> tuple[str, str]:
    ak = decrypt_secret(cred.access_key_id_enc)
    sk = decrypt_secret(cred.secret_access_key_enc)
    return ak, sk


def get_user_aws_keys(user: User, credential_id: int | None = None) -> tuple[str, str]:
    """返回 (access_key, secret_key)。兼容旧调用；多 Key 时默认用 is_default。"""
    cred = get_credential(user, credential_id)
    return get_credential_keys(cred)


def get_user_aws_keys_and_cred(
    user: User, credential_id: int | None = None
) -> tuple[str, str, AwsCredential]:
    cred = get_credential(user, credential_id)
    ak, sk = get_credential_keys(cred)
    return ak, sk, cred


def bytes_to_gb(value: int | float) -> float:
    return round(float(value) / (1024 ** 3), 2)


def is_over_limit(total_bytes: int, limit_gb: float | None) -> bool:
    return limit_gb is not None and limit_gb >= 0 and total_bytes > limit_gb * 1024**3


def current_year_month(now: datetime | None = None) -> str:
    now = now or datetime.now(timezone.utc)
    return now.strftime("%Y-%m")


def month_start_utc(now: datetime | None = None) -> datetime:
    now = now or datetime.now(timezone.utc)
    return datetime(now.year, now.month, 1, tzinfo=timezone.utc)


def effective_limit_gb(user: User, setting: InstanceSetting | None) -> float | None:
    if setting is not None and setting.monthly_limit_gb is not None:
        return setting.monthly_limit_gb
    return user.monthly_limit_gb


def effective_auto_stop(user: User, setting: InstanceSetting | None) -> bool:
    return bool(
        setting is not None and setting.user_id == user.id
        and setting.instance_arn and setting.auto_stop_on_limit
    )


def get_setting(
    db: Session, user_id: int, instance_arn: str | None
) -> InstanceSetting | None:
    if not instance_arn:
        return None
    return db.query(InstanceSetting).filter(
        InstanceSetting.user_id == user_id,
        InstanceSetting.instance_arn == instance_arn,
    ).one_or_none()


def get_or_create_setting(
    db: Session, user: User, credential_id: int, region: str, name: str, instance_arn: str
) -> InstanceSetting:
    if not instance_arn:
        raise ValueError("实例身份无法确认")
    setting = get_setting(db, user.id, instance_arn)
    if setting is None:
        setting = InstanceSetting(
            user_id=user.id,
            credential_id=credential_id,
            region=region,
            instance_name=name,
            instance_arn=instance_arn,
            auto_stop_on_limit=bool(user.auto_stop_on_limit_default),
        )
        db.add(setting)
    return setting


def upsert_traffic(
    db: Session,
    user_id: int,
    credential_id: int,
    region: str,
    instance_name: str,
    year_month: str,
    network_in_bytes: int,
    network_out_bytes: int,
    *,
    instance_arn: str,
) -> TrafficUsage:
    if not instance_arn:
        raise ValueError("实例身份无法确认")
    row = (
        db.query(TrafficUsage)
        .filter(
            TrafficUsage.user_id == user_id,
            TrafficUsage.instance_arn == instance_arn,
            TrafficUsage.year_month == year_month,
        )
        .first()
    )
    now = datetime.now(timezone.utc)
    if row is None:
        row = TrafficUsage(
            user_id=user_id,
            credential_id=credential_id,
            region=region,
            instance_name=instance_name,
            instance_arn=instance_arn,
            year_month=year_month,
            network_in_bytes=network_in_bytes,
            network_out_bytes=network_out_bytes,
            last_synced_at=now,
        )
        db.add(row)
    else:
        # 全量覆盖，禁止增量累加
        row.credential_id = credential_id
        row.network_in_bytes = network_in_bytes
        row.network_out_bytes = network_out_bytes
        row.last_synced_at = now
        db.add(row)
    return row


def delete_current_traffic(db: Session, user_id: int, instance_arn: str) -> None:
    db.query(TrafficUsage).filter_by(
        user_id=user_id,
        instance_arn=instance_arn,
        year_month=current_year_month(),
    ).delete()


def build_traffic_summary(
    db: Session, user: User, credential_id: int | None = None
) -> dict:
    ym = current_year_month()
    q = db.query(TrafficUsage).filter(
        TrafficUsage.user_id == user.id,
        TrafficUsage.year_month == ym,
        TrafficUsage.instance_arn.is_not(None),
    )
    if credential_id is not None:
        q = q.filter(TrafficUsage.credential_id == credential_id)
    rows = q.all()

    settings = db.query(InstanceSetting).filter(InstanceSetting.user_id == user.id).all()
    setting_map = {s.instance_arn: s for s in settings if s.instance_arn}
    cred_label = {c.id: c.account_label for c in user.credentials}

    instances = []
    region_totals: dict[str, dict] = {}
    latest_synced_at = None

    for r in rows:
        setting = setting_map.get(r.instance_arn)
        limit = effective_limit_gb(user, setting)
        auto_stop = effective_auto_stop(user, setting)
        total_bytes = (r.network_in_bytes or 0) + (r.network_out_bytes or 0)
        total_gb = bytes_to_gb(total_bytes)
        over = is_over_limit(total_bytes, limit)
        synced_at = r.last_synced_at
        if synced_at is not None and synced_at.tzinfo is None:
            synced_at = synced_at.replace(tzinfo=timezone.utc)
        if synced_at is not None and (latest_synced_at is None or synced_at > latest_synced_at):
            latest_synced_at = synced_at
        instances.append(
            {
                "region": r.region,
                "name": r.instance_name,
                "arn": r.instance_arn,
                "credential_id": r.credential_id,
                "account_label": cred_label.get(r.credential_id),
                "in_gb": bytes_to_gb(r.network_in_bytes or 0),
                "out_gb": bytes_to_gb(r.network_out_bytes or 0),
                "total_gb": total_gb,
                "limit_gb": limit,
                "over_limit": over,
                "auto_stop_on_limit": auto_stop,
                "year_month": ym,
                "last_synced_at": synced_at,
            }
        )
        bucket = region_totals.setdefault(
            r.region, {"total_bytes": 0, "instance_count": 0}
        )
        bucket["total_bytes"] += total_bytes
        bucket["instance_count"] += 1

    by_region = [
        {"region": region, "total_gb": bytes_to_gb(bucket["total_bytes"]),
         "instance_count": bucket["instance_count"]}
        for region, bucket in sorted(region_totals.items())
    ]
    instances.sort(key=lambda x: (x["region"], x["name"], x.get("credential_id") or 0))
    return {
        "year_month": ym,
        "last_synced_at": latest_synced_at,
        "instances": instances,
        "by_region": by_region,
        "note": "流量基于 Lightsail NetworkIn/NetworkOut 指标估算，与账单可能存在差异",
    }


def traffic_for_instance(
    db: Session, user: User, instance_arn: str | None
) -> dict:
    ym = current_year_month()
    row = db.query(TrafficUsage).filter(
        TrafficUsage.user_id == user.id,
        TrafficUsage.instance_arn == instance_arn,
        TrafficUsage.year_month == ym,
    ).one_or_none() if instance_arn else None
    setting = get_setting(db, user.id, instance_arn)
    limit = effective_limit_gb(user, setting)
    if row is None:
        return {
            "in_gb": 0.0,
            "out_gb": 0.0,
            "total_gb": 0.0,
            "limit_gb": limit,
            "over_limit": False,
            "year_month": ym,
        }
    total = (row.network_in_bytes or 0) + (row.network_out_bytes or 0)
    total_gb = bytes_to_gb(total)
    return {
        "in_gb": bytes_to_gb(row.network_in_bytes or 0),
        "out_gb": bytes_to_gb(row.network_out_bytes or 0),
        "total_gb": total_gb,
        "limit_gb": limit,
        "over_limit": is_over_limit(total, limit),
        "year_month": ym,
    }
