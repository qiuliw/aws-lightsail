"""定时流量采集 + 可选超限自动关机。"""

from __future__ import annotations

import logging
from dataclasses import dataclass, field
from datetime import datetime, timezone
from threading import Lock

from apscheduler.schedulers.background import BackgroundScheduler
from sqlalchemy.exc import SQLAlchemyError
from sqlalchemy.orm import Session

from app.config import get_settings
from app.database import SessionLocal
from app.models import AwsCredential, OperationLog, User
from app.services import lightsail as ls
from app.services.aws_identity import account_id_from_instance_arn
from app.services.instance_operations import lock_for_instance
from app.services.traffic import (
    bytes_to_gb,
    current_year_month,
    effective_auto_stop,
    effective_limit_gb,
    get_credential,
    get_credential_keys,
    get_setting,
    is_over_limit,
    month_start_utc,
    upsert_traffic,
)

logger = logging.getLogger(__name__)

_scheduler: BackgroundScheduler | None = None


@dataclass
class TrafficSyncResult:
    updated: int = 0
    errors: list[str] = field(default_factory=list)


class TrafficSyncInProgress(Exception):
    pass


_syncing_users: set[int] = set()
_syncing_guard = Lock()


def _sync_instance(
    db: Session,
    user: User,
    credential_id: int,
    ak: str,
    sk: str,
    region: str,
    inst: dict,
    now: datetime,
    result: TrafficSyncResult,
) -> bool:
    name = inst["name"]
    arn = inst.get("arn")
    ym = current_year_month(now)
    target = f"凭证 #{credential_id} / {region} / {name}"
    account_id = account_id_from_instance_arn(arn)
    if not account_id:
        result.errors.append(f"{target} 无法确认实例身份")
        return False
    lock = lock_for_instance(user.id, credential_id, region, name, account_id)
    if not lock.acquire(blocking=False):
        result.errors.append(f"{target} 正在执行其他操作")
        return False

    try:
        start = month_start_utc(now)
        created_at = inst.get("created_at")
        if created_at and created_at > start:
            start = created_at
        if start >= now:
            return False

        inn = ls.get_metric_sum_bytes(ak, sk, region, name, "NetworkIn", start, now, 86400)
        out = ls.get_metric_sum_bytes(ak, sk, region, name, "NetworkOut", start, now, 86400)
        ls.ensure_instance_exists(ak, sk, region, name, expected_arn=arn)
        upsert_traffic(db, user.id, credential_id, region, name, ym, inn, out, instance_arn=arn)

        db.refresh(user, attribute_names=["monthly_limit_gb", "auto_stop_on_limit_default"])
        setting = get_setting(db, user.id, arn)
        limit = effective_limit_gb(user, setting)
        if (
            ym == current_year_month()
            and (inst.get("state") or "").lower() == "running"
            and effective_auto_stop(user, setting)
            and is_over_limit(inn + out, limit)
        ):
            stop_message = f"超限自动关机: {bytes_to_gb(inn + out)}GB / 限额 {limit}GB"
            stop_status = "success"
            try:
                ls.stop_instance(ak, sk, region, name, expected_arn=arn)
            except ls.LightsailError as exc:
                stop_status = "error"
                stop_message = exc.message
                result.errors.append(f"{target} 自动关机失败：{exc.message}")
            db.add(
                OperationLog(
                    user_id=user.id,
                    action="auto_stop_on_limit",
                    region=region,
                    target=name,
                    status=stop_status,
                    message=f"{stop_message} (credential=#{credential_id})",
                )
            )

        db.commit()
        result.updated += 1
        return True
    except ls.LightsailError as exc:
        db.rollback()
        result.errors.append(f"{target} 采集流量失败：{exc.message}")
        return False
    except SQLAlchemyError:
        db.rollback()
        logger.exception("无法记录流量：%s", target)
        result.errors.append(f"{target} 无法保存流量记录")
        return False
    finally:
        lock.release()


def _sync_credential(
    db: Session, user: User, cred: AwsCredential, result: TrafficSyncResult, seen_instances: set[str]
) -> None:
    credential_id = cred.id
    try:
        ak, sk = get_credential_keys(cred)
    except Exception:  # noqa: BLE001
        logger.exception("凭证 #%s 解密失败", credential_id)
        result.errors.append(f"凭证 #{credential_id} 无法读取密钥")
        return

    try:
        regions = ls.get_regions(ak, sk)
    except ls.LightsailError as exc:
        result.errors.append(f"凭证 #{credential_id} 获取地区失败：{exc.message}")
        return

    now = datetime.now(timezone.utc)
    for region_info in regions:
        region = region_info["name"]
        try:
            instances = ls.list_instances_in_region(ak, sk, region, include_static_ips=False)
        except ls.LightsailError as exc:
            if not ls.is_ignorable_region_scan_error(exc):
                result.errors.append(f"凭证 #{credential_id} / {region} 获取实例失败：{exc.message}")
            continue
        for inst in instances:
            arn = inst.get("arn")
            if not inst.get("name") or arn in seen_instances:
                continue
            if cred.aws_account_id and account_id_from_instance_arn(arn) != cred.aws_account_id:
                result.errors.append(f"凭证 #{credential_id} / {region} 的实例不属于已确认账户")
                continue
            if _sync_instance(db, user, credential_id, ak, sk, region, inst, now, result):
                seen_instances.add(arn)


def sync_user_traffic(db: Session, user: User, credential_id: int | None = None) -> TrafficSyncResult:
    """同步指定凭证或用户全部凭证的当月流量。"""
    user_id = user.id
    with _syncing_guard:
        if user_id in _syncing_users:
            raise TrafficSyncInProgress("已有流量同步正在运行，请稍后刷新")
        _syncing_users.add(user_id)
    try:
        creds = (
            [get_credential(user, credential_id)]
            if credential_id is not None
            else list(user.credentials)
        )
        result = TrafficSyncResult()
        seen_instances: set[str] = set()
        for cred in creds:
            _sync_credential(db, user, cred, result, seen_instances)
        return result
    finally:
        with _syncing_guard:
            _syncing_users.remove(user_id)


def sync_all_users() -> None:
    db = SessionLocal()
    try:
        # 有任意凭证的用户
        user_ids = [r[0] for r in db.query(AwsCredential.user_id).distinct().all()]
        total = 0
        for user_id in user_ids:
            try:
                user = db.get(User, user_id)
                if user is None:
                    continue
                result = sync_user_traffic(db, user)
                total += result.updated
                if result.errors:
                    logger.warning(
                        "用户 #%s 有 %s 项流量同步未完成：%s",
                        user_id, len(result.errors), result.errors[:8],
                    )
            except TrafficSyncInProgress:
                continue
            except Exception:  # noqa: BLE001
                logger.exception("采集用户 #%s 流量异常", user_id)
                db.rollback()
        logger.info("流量采集完成，写入 %s 条记录", total)
    finally:
        db.close()


def start_scheduler() -> BackgroundScheduler:
    global _scheduler
    if _scheduler is not None:
        return _scheduler
    settings = get_settings()
    scheduler = BackgroundScheduler(timezone="UTC")
    scheduler.add_job(
        sync_all_users,
        "interval",
        minutes=max(5, int(settings.collect_interval_minutes or 60)),
        id="traffic_collector",
        replace_existing=True,
        max_instances=1,
        coalesce=True,
    )
    scheduler.start()
    _scheduler = scheduler
    logger.info(
        "流量采集调度已启动，间隔 %s 分钟",
        settings.collect_interval_minutes,
    )
    return scheduler


def stop_scheduler() -> None:
    global _scheduler
    if _scheduler is not None:
        _scheduler.shutdown(wait=False)
        _scheduler = None
