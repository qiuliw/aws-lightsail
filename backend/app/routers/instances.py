from __future__ import annotations

import asyncio
import csv
import io
import json
import logging
import re
import time
import unicodedata
import zipfile
from collections.abc import Awaitable, Callable
from datetime import datetime, timezone
from typing import Literal
from uuid import uuid4

from fastapi import APIRouter, BackgroundTasks, Depends, Header, HTTPException, Query
from fastapi.responses import Response
from pydantic import BaseModel, Field, SecretStr
from sqlalchemy.exc import IntegrityError
from sqlalchemy.orm import Session

from app.database import get_db
from app.deps import get_current_user
from app.models import InstanceSetting, OperationLog, User
from app.schemas import (
    BatchCreateInstanceItem,
    BatchCreateInstanceResponse,
    ChangeIpResponse,
    CreateInstanceResponse,
    InstanceBatchCreate,
    InstanceCreate,
    InstanceLimitUpdate,
    InstanceOut,
    InstanceSettingsUpdate,
    InstanceTraffic,
    OperationResult,
    WritableInstanceTags,
)
from app.security import decrypt_secret, encrypt_secret, verify_password
from app.services import lightsail as ls
from app.services.ssh_password import change_instance_ssh_password
from app.services.aws_identity import account_id_from_instance_arn, get_aws_account_id
from app.services.instance_operations import lock_for_instance
from app.services.provisioning import (
    BatchJobResponse,
    BatchJobRetryRequest,
    InstanceCreateJob,
    active_jobs,
    job_response,
)
from app.services.traffic import (
    NoCredentialsError,
    delete_current_traffic,
    effective_auto_stop,
    get_or_create_setting,
    get_setting,
    get_user_aws_keys_and_cred,
    traffic_for_instance,
)

logger = logging.getLogger(__name__)
router = APIRouter(prefix="/instances", tags=["instances"])

def _keys(user: User, credential_id: int | None = None):
    try:
        return get_user_aws_keys_and_cred(user, credential_id)
    except NoCredentialsError as exc:
        raise HTTPException(status_code=400, detail=str(exc)) from exc
    except RuntimeError as exc:
        raise HTTPException(status_code=400, detail=str(exc)) from exc


def _operation_error(exc: ls.LightsailError) -> HTTPException:
    if isinstance(exc, ls.LightsailOperationPending):
        return HTTPException(
            status_code=409, detail=exc.message, headers={"X-Instance-Operation-State": "unknown"}
        )
    status = {"InstanceIdentityChanged": 409, "NotFoundException": 404}.get(exc.code, 400)
    return HTTPException(status_code=status, detail=exc.message)


def _operation_status(exc: ls.LightsailError) -> str:
    return "unknown" if isinstance(exc, ls.LightsailOperationPending) else "error"


async def _finish_aws_mutation(fn, *args, **kwargs):
    # Cancellation of a request cannot cancel the AWS SDK call running in a thread.
    task = asyncio.create_task(asyncio.to_thread(fn, *args, **kwargs))
    try:
        return await asyncio.shield(task)
    except asyncio.CancelledError:
        try:
            await task
        except Exception:  # noqa: BLE001
            pass
        raise


def _log(
    db: Session,
    user_id: int,
    action: str,
    region: str | None,
    target: str | None,
    status: str,
    message: str | None = None,
) -> None:
    db.add(
        OperationLog(
            user_id=user_id,
            action=action,
            region=region,
            target=target,
            status=status,
            message=message,
        )
    )


def _to_out(
    db: Session,
    user: User,
    raw: dict,
    credential_id: int,
    account_label: str | None,
) -> InstanceOut:
    region = raw["region"]
    name = raw["name"]
    arn = raw.get("arn")
    setting = get_setting(db, user.id, arn)
    traffic = traffic_for_instance(db, user, arn)
    return InstanceOut(
        name=name,
        region=region,
        arn=arn,
        availability_zone=raw.get("availability_zone"),
        state=raw.get("state") or "unknown",
        public_ip=raw.get("public_ip"),
        private_ip=raw.get("private_ip"),
        username=raw.get("username"),
        ssh_key_name=raw.get("ssh_key_name"),
        blueprint_id=raw.get("blueprint_id"),
        blueprint_name=raw.get("blueprint_name"),
        bundle_id=raw.get("bundle_id"),
        is_static_ip=bool(raw.get("is_static_ip")),
        static_ip_name=raw.get("static_ip_name"),
        created_at=raw.get("created_at"),
        traffic=InstanceTraffic(**traffic) if traffic else None,
        monthly_limit_gb=setting.monthly_limit_gb if setting else None,
        auto_stop_on_limit=effective_auto_stop(user, setting),
        note=setting.note if setting else None,
        credential_id=credential_id,
        account_label=account_label,
        tags=[
            {"key": tag["key"], "value": tag.get("value") or ""}
            for tag in (raw.get("tags") or [])
            if tag.get("key")
        ],
    )


_INSTANCE_CACHE_TTL_SECONDS = 180.0
_INSTANCE_CACHE: dict[
    tuple[int, int | None],
    tuple[float, list[tuple[int, str | None, dict]], list[str]],
] = {}


def _invalidate_instance_cache(user_id: int) -> None:
    for key in [k for k in _INSTANCE_CACHE if k[0] == user_id]:
        _INSTANCE_CACHE.pop(key, None)


def _update_cached_instance(user_id: int, cred_id: int, label: str | None, raw: dict) -> None:
    arn = raw.get("arn")
    region = raw.get("region")
    name = raw.get("name")
    for key, (ts, items, errors) in list(_INSTANCE_CACHE.items()):
        if key[0] != user_id:
            continue
        if key[1] is not None and key[1] != cred_id:
            continue
        replaced = False
        updated: list[tuple[int, str | None, dict]] = []
        for item_cred_id, item_label, item_raw in items:
            same = (arn and item_raw.get("arn") == arn) or (
                item_cred_id == cred_id
                and item_raw.get("region") == region
                and item_raw.get("name") == name
            )
            if same:
                updated.append((cred_id, label, dict(raw)))
                replaced = True
            else:
                updated.append((item_cred_id, item_label, item_raw))
        if replaced:
            _INSTANCE_CACHE[key] = (ts, updated, errors)


def _patch_cached_instance(user_id: int, instance_arn: str, patch: dict) -> None:
    for key, (ts, items, errors) in list(_INSTANCE_CACHE.items()):
        if key[0] != user_id:
            continue
        changed = False
        updated: list[tuple[int, str | None, dict]] = []
        for item_cred_id, item_label, item_raw in items:
            if item_raw.get("arn") == instance_arn:
                merged = dict(item_raw)
                merged.update(patch)
                updated.append((item_cred_id, item_label, merged))
                changed = True
            else:
                updated.append((item_cred_id, item_label, item_raw))
        if changed:
            _INSTANCE_CACHE[key] = (ts, updated, errors)


def _remove_cached_instance(user_id: int, instance_arn: str) -> None:
    for key, (ts, items, errors) in list(_INSTANCE_CACHE.items()):
        if key[0] != user_id:
            continue
        filtered = [entry for entry in items if entry[2].get("arn") != instance_arn]
        if len(filtered) != len(items):
            _INSTANCE_CACHE[key] = (ts, filtered, errors)


@router.get("", response_model=list[InstanceOut])
async def list_instances(
    response: Response,
    credential_id: int | None = Query(None, description="仅扫描指定凭证；空=全部凭证"),
    refresh: bool = Query(False, description="是否跳过缓存强制扫描 AWS"),
    user: User = Depends(get_current_user),
    db: Session = Depends(get_db),
) -> list[InstanceOut]:
    if not user.credentials:
        raise HTTPException(status_code=400, detail="请先绑定 AWS 凭证")

    creds = list(user.credentials)
    if credential_id is not None:
        creds = [c for c in creds if c.id == credential_id]
        if not creds:
            raise HTTPException(status_code=404, detail="凭证不存在")
    creds.sort(key=lambda cred: (not cred.is_default, cred.id))

    cache_key = (user.id, credential_id)
    cached = None if refresh else _INSTANCE_CACHE.get(cache_key)
    if cached and (time.monotonic() - cached[0]) < _INSTANCE_CACHE_TTL_SECONDS:
        _, raw_items, errors = cached
        response.headers["X-Instance-Cache"] = "HIT"
    else:
        sem = asyncio.Semaphore(16)
        raw_items = []
        errors = []

        async def fetch_for_cred(cred) -> tuple[list[tuple[int, str | None, dict]], list[str]]:
            local_items: list[tuple[int, str | None, dict]] = []
            local_errors: list[str] = []
            try:
                ak, sk, _ = get_user_aws_keys_and_cred(user, cred.id)
                regions = await asyncio.to_thread(ls.get_regions, ak, sk)
            except (NoCredentialsError, RuntimeError, ls.LightsailError) as exc:
                msg = getattr(exc, "message", str(exc))
                return [], [f"凭证#{cred.id}: {msg}"]
            except Exception as exc:  # noqa: BLE001
                return [], [f"凭证#{cred.id}: {exc}"]

            async def fetch_region(region_name: str) -> tuple[str, list[dict] | str]:
                async with sem:
                    try:
                        items = await asyncio.to_thread(
                            ls.list_instances_in_region, ak, sk, region_name
                        )
                        return region_name, items
                    except ls.LightsailError as exc:
                        if ls.is_ignorable_region_scan_error(exc):
                            return region_name, []
                        return region_name, exc.message
                    except Exception:  # noqa: BLE001
                        logger.exception("扫描凭证 #%s 的区域 %s 失败", cred.id, region_name)
                        return region_name, "区域扫描失败，请稍后刷新"

            results = await asyncio.gather(*[fetch_region(r["name"]) for r in regions])
            for region_name, payload in results:
                if isinstance(payload, str):
                    local_errors.append(f"凭证#{cred.id}/{region_name}: {payload}")
                    continue
                for raw in payload:
                    arn = raw.get("arn")
                    account_id = account_id_from_instance_arn(arn)
                    if cred.aws_account_id and cred.aws_account_id != account_id:
                        local_errors.append(f"凭证#{cred.id}/{region_name}: 无法确认实例所属账户")
                        continue
                    local_items.append((cred.id, cred.account_label, raw))
            return local_items, local_errors

        gathered = await asyncio.gather(*[fetch_for_cred(c) for c in creds])
        for items, errs in gathered:
            raw_items.extend(items)
            errors.extend(errs)
        if raw_items or not errors:
            _INSTANCE_CACHE[cache_key] = (time.monotonic(), raw_items, errors)
        response.headers["X-Instance-Cache"] = "MISS"

    # SQLAlchemy Session 非并发安全：统一在主协程组装输出
    instances = []
    seen_arns = set()
    for cred_id, label, raw in raw_items:
        arn = raw.get("arn")
        if arn and arn in seen_arns:
            continue
        if arn:
            seen_arns.add(arn)
        instances.append(_to_out(db, user, raw, cred_id, label))
    instances.sort(key=lambda x: (x.region, x.name, x.credential_id or 0))
    if not instances and errors:
        raise HTTPException(status_code=400, detail="获取实例失败: " + "; ".join(errors[:8]))
    if errors:
        response.headers["X-Instance-Scan-Errors"] = str(len(errors))
    return instances


class BatchActionTarget(BaseModel):
    credential_id: int | None = None
    region: str = Field(min_length=1, max_length=32)
    name: str = Field(min_length=1, max_length=128)
    instance_arn: str = Field(min_length=1, max_length=512)


class BatchActionRequest(BaseModel):
    action: str  # "start" | "stop" | "reboot" | "change-ip" | "delete"
    targets: list[BatchActionTarget] = Field(max_length=500)


class BatchActionResultItem(BaseModel):
    credential_id: int | None = None
    region: str
    name: str
    instance_arn: str
    status: str  # "success" | "error" | "unknown"
    message: str
    old_ip: str | None = None
    new_ip: str | None = None
    warning: str | None = None


class BatchActionResponse(BaseModel):
    action: str
    total: int
    succeeded: int
    failed: int
    items: list[BatchActionResultItem]


async def _run_instance_batch(
    action: str,
    targets: list[BatchActionTarget],
    user: User,
    db: Session,
    operation: Callable[[str, str, int, BatchActionTarget], Awaitable[dict]],
    on_success: Callable[[BatchActionResultItem], None] | None = None,
) -> BatchActionResponse:
    sem = asyncio.Semaphore(5)
    seen_requests: set[tuple[int | None, str, str, str]] = set()
    seen_instances: set[tuple[str, str, str]] = set()
    locks = []

    async def run_one(target: BatchActionTarget) -> BatchActionResultItem | None:
        resource = (target.region, target.name, target.instance_arn)
        request_key = (target.credential_id, *resource)
        if request_key in seen_requests:
            return None
        seen_requests.add(request_key)
        base = target.model_dump()
        try:
            ak, sk, cred = _keys(user, target.credential_id)
            account_id = _target_account(cred.aws_account_id, target.instance_arn)
        except HTTPException as exc:
            return BatchActionResultItem(
                **base, status="error", message=str(exc.detail)
            )

        base["credential_id"] = cred.id
        if resource in seen_instances:
            return None
        seen_instances.add(resource)
        lock = lock_for_instance(user.id, cred.id, target.region, target.name, account_id)
        if not lock.acquire(blocking=False):
            return BatchActionResultItem(
                **base, status="error", message="该实例正在执行其他操作，请稍后"
            )

        locks.append(lock)
        try:
            async with sem:
                result = await operation(ak, sk, cred.id, target)
            return BatchActionResultItem(
                **base,
                status="success",
                message=result["message"],
                old_ip=result.get("old_ip"),
                new_ip=result.get("new_ip"),
                warning=result.get("warning"),
            )
        except ls.LightsailOperationPending as exc:
            return BatchActionResultItem(**base, status="unknown", message=exc.message)
        except ls.LightsailError as exc:
            return BatchActionResultItem(**base, status="error", message=exc.message)
        except Exception:  # noqa: BLE001
            logger.exception("批量实例操作 %s 失败：%s/%s", action, target.region, target.name)
            return BatchActionResultItem(**base, status="error", message="操作失败，请稍后重试")

    try:
        results = await asyncio.gather(*(run_one(target) for target in targets))
        items = [item for item in results if item is not None]
        for item in items:
            if item.status == "success" and on_success is not None:
                on_success(item)
            _log(
                db, user.id, f"batch_{action}", item.region, item.name, item.status,
                "，".join(filter(None, (item.message, item.warning))),
            )
        db.commit()
    finally:
        for lock in locks:
            lock.release()

    succeeded = sum(item.status == "success" for item in items)
    if succeeded > 0:
        _invalidate_instance_cache(user.id)
    return BatchActionResponse(
        action=action,
        total=len(items),
        succeeded=succeeded,
        failed=len(items) - succeeded,
        items=items,
    )


def _delete_instance_settings(
    db: Session, user_id: int, instance_arn: str
) -> None:
    setting = get_setting(db, user_id, instance_arn)
    if setting:
        db.delete(setting)
    delete_current_traffic(db, user_id, instance_arn)


@router.post("/batch-action", response_model=BatchActionResponse)
async def batch_instance_action(
    body: BatchActionRequest,
    user: User = Depends(get_current_user),
    db: Session = Depends(get_db),
) -> BatchActionResponse:
    simple_actions = {
        "start": (ls.start_instance, "开机请求已提交"),
        "stop": (ls.stop_instance, "关机请求已提交"),
        "reboot": (ls.reboot_instance, "重启请求已提交"),
    }
    if body.action not in {*simple_actions, "change-ip", "delete"}:
        raise HTTPException(status_code=400, detail=f"不支持的批量操作: {body.action}")
    if not body.targets:
        raise HTTPException(status_code=400, detail="请至少选择一台实例")

    # 同凭证、同区域按顺序换 IP，避免同时争抢静态 IP 配额。
    region_locks: dict[tuple[str, str], asyncio.Lock] = {}

    async def operate(ak: str, sk: str, cred_id: int, target: BatchActionTarget) -> dict:
        if body.action == "change-ip":
            key = (account_id_from_instance_arn(target.instance_arn) or str(cred_id), target.region)
            if key not in region_locks:
                region_locks[key] = asyncio.Lock()
            async with region_locks[key]:
                result = await _finish_aws_mutation(
                    ls.change_static_ip, ak, sk, target.region, target.name, expected_arn=target.instance_arn
                )
            return {**result, "message": result.get("message") or "已换 IP"}

        if body.action == "delete":
            result = await _finish_aws_mutation(
                ls.delete_instance_and_static_ips, ak, sk, target.region, target.name,
                expected_arn=target.instance_arn,
            )
            return {**result, "message": result.get("message") or "实例删除请求已提交"}

        fn, message = simple_actions[body.action]
        await _finish_aws_mutation(fn, ak, sk, target.region, target.name, expected_arn=target.instance_arn)
        return {"message": message}

    def clear_deleted(item: BatchActionResultItem) -> None:
        _delete_instance_settings(db, user.id, item.instance_arn)

    return await _run_instance_batch(
        body.action, body.targets, user, db, operate,
        clear_deleted if body.action == "delete" else None,
    )


class BatchSettingsRequest(InstanceLimitUpdate):
    targets: list[BatchActionTarget] = Field(min_length=1, max_length=500)


class BatchTagsRequest(BaseModel):
    targets: list[BatchActionTarget] = Field(min_length=1, max_length=500)
    tags: WritableInstanceTags = Field(min_length=1)


def _target_account(credential_account: str | None, instance_arn: str) -> str:
    account_id = account_id_from_instance_arn(instance_arn)
    if not account_id or (credential_account and credential_account != account_id):
        raise HTTPException(status_code=409, detail="实例与 AWS 账户不匹配，请刷新后重试")
    return account_id


def _apply_instance_limit(setting: InstanceSetting, body: InstanceLimitUpdate) -> None:
    if "monthly_limit_gb" in body.model_fields_set:
        setting.monthly_limit_gb = body.monthly_limit_gb
    if body.auto_stop_on_limit is not None:
        setting.auto_stop_on_limit = body.auto_stop_on_limit


@router.post("/batch-settings", response_model=BatchActionResponse)
async def batch_update_settings(
    body: BatchSettingsRequest,
    user: User = Depends(get_current_user),
    db: Session = Depends(get_db),
) -> BatchActionResponse:
    if "monthly_limit_gb" not in body.model_fields_set and body.auto_stop_on_limit is None:
        raise HTTPException(status_code=400, detail="请选择要修改的限额或超限策略")

    async def verify(ak: str, sk: str, _: int, target: BatchActionTarget) -> dict:
        await asyncio.to_thread(
            ls.ensure_instance_exists, ak, sk, target.region, target.name, expected_arn=target.instance_arn
        )
        return {"message": "已保存限额策略"}

    def save(item: BatchActionResultItem) -> None:
        if item.credential_id is not None:
            setting = get_or_create_setting(db, user, item.credential_id, item.region, item.name, item.instance_arn)
            _apply_instance_limit(setting, body)

    return await _run_instance_batch("set-limit", body.targets, user, db, verify, save)


@router.post("/batch-tags", response_model=BatchActionResponse)
async def batch_tag_instances(
    body: BatchTagsRequest,
    user: User = Depends(get_current_user),
    db: Session = Depends(get_db),
) -> BatchActionResponse:
    tags = [tag.model_dump() for tag in body.tags]

    async def save(ak: str, sk: str, _: int, target: BatchActionTarget) -> dict:
        await _finish_aws_mutation(
            ls.tag_instance, ak, sk, target.region, target.name, tags, expected_arn=target.instance_arn
        )
        return {"message": "已保存标签"}

    return await _run_instance_batch("set-tags", body.targets, user, db, save)


class BatchPasswordRequest(BaseModel):
    targets: list[BatchActionTarget]
    password: str = Field(min_length=6, max_length=128)


@router.post("/batch-password")
async def batch_save_password(
    body: BatchPasswordRequest,
    user: User = Depends(get_current_user),
    db: Session = Depends(get_db),
) -> dict:
    """批量通过 Lightsail 默认 SSH 私钥远程修改所选 Linux 实例密码，并同步更新导出记录。"""
    if not body.targets:
        raise HTTPException(status_code=400, detail="请至少选择一台实例")
    pwd = body.password.strip()
    if len(pwd) < 6 or any(ch in pwd for ch in ("\r", "\n", "\x00")):
        raise HTTPException(status_code=400, detail="密码至少 6 位且不能包含换行符")
    enc = encrypt_secret(pwd)
    pem_cache: dict[tuple[int, str], str] = {}
    pem_lock = asyncio.Lock()

    async def change_one(ak: str, sk: str, cred_id: int, target: BatchActionTarget) -> dict:
        raw = await asyncio.to_thread(
            ls.get_instance, ak, sk, target.region, target.name, include_static_ips=False, expected_arn=target.instance_arn
        )
        blueprint_id = (raw.get("blueprint_id") or "").lower()
        if "windows" in blueprint_id or blueprint_id.startswith("win_"):
            raise ls.LightsailError("不支持修改 Windows 实例密码", code="UnsupportedPlatform")
        if raw.get("state") != "running":
            raise ls.LightsailError(f"实例当前状态为 {raw.get('state') or 'unknown'}，需先开机", code="InstanceNotRunning")
        public_ip = raw.get("public_ip")
        username = raw.get("username") or "ubuntu"
        if not public_ip:
            raise ls.LightsailError("实例没有公网 IP", code="NoPublicIP")

        cache_key = (cred_id, target.region)
        async with pem_lock:
            pem_text = pem_cache.get(cache_key)
            if pem_text is None:
                pem_text = await asyncio.to_thread(ls.get_default_key_pair_pem, ak, sk, target.region) or ""
                pem_cache[cache_key] = pem_text
        if not pem_text:
            raise ls.LightsailError(f"无法获取区域 {target.region} 的默认 SSH 私钥", code="MissingDefaultKey")

        await asyncio.to_thread(change_instance_ssh_password, public_ip, username, pem_text, pwd)
        return {"message": f"已修改 {username}@{public_ip} 的 SSH 密码"}

    def save(item: BatchActionResultItem) -> None:
        if item.credential_id is not None:
            setting = get_or_create_setting(db, user, item.credential_id, item.region, item.name, item.instance_arn)
            setting.password_enc = enc

    result = await _run_instance_batch("set-password", body.targets, user, db, change_one, save)
    message = f"已为 {result.succeeded} 台实例修改 SSH 密码"
    if result.failed:
        message += f"，{result.failed} 台失败"
    return {**result.model_dump(), "updated": result.succeeded, "message": message}


class ExportInstanceTarget(BaseModel):
    credential_id: int
    region: str
    name: str
    instance_arn: str = Field(min_length=1, max_length=512)


class ExportInstancesRequest(BaseModel):
    targets: list[ExportInstanceTarget] = Field(min_length=1, max_length=500)
    format: Literal["zip", "json", "csv", "txt"] = "zip"
    include_secrets: bool = False
    password: SecretStr | None = None


def _csv_cell(value):
    if isinstance(value, str) and value:
        normalized = unicodedata.normalize("NFKC", value).lstrip()
        if value.startswith(("\r", "\n", "\t")) or normalized.startswith(("=", "+", "-", "@")):
            return "'" + value
    return value


def _export_csv(rows: list[dict]) -> str:
    output = io.StringIO()
    writer = csv.writer(output)
    writer.writerow([
        "名称", "分组", "地区", "公网IP", "SSH端口", "SSH用户", "SSH密码", "可用区",
        "状态", "是否静态IP", "私网IP", "密钥名称", "私钥文件路径", "系统镜像", "套餐",
        "当月流量(GB)", "月流量限额(GB)", "备注", "创建时间",
    ])
    for row in rows:
        traffic = row.get("traffic") or {}
        blueprint_id = row.get("blueprint_id") or ""
        writer.writerow(_csv_cell(value) for value in (
            row["name"], row.get("account_label") or f"#{row['credential_id']}", row["region"],
            row.get("public_ip"), "" if blueprint_id.startswith("windows") else 22,
            row.get("username"), row["password"], row.get("availability_zone"), row["state"],
            "是" if row["is_static_ip"] else "否", row.get("private_ip"), row.get("ssh_key_name"),
            row["ssh_key_file"], row.get("blueprint_name") or blueprint_id, row.get("bundle_id"),
            traffic.get("total_gb"), traffic.get("limit_gb"), row.get("note"), row.get("created_at"),
        ))
    return "\ufeff" + output.getvalue()


def _export_text(rows: list[dict]) -> str:
    columns = ("name", "region", "public_ip", "username", "password", "ssh_key_file", "bundle_id", "note")
    return "\n".join(" | ".join(str(row.get(column) or "-") for column in columns) for row in rows)


@router.post("/export/bundle")
async def export_instances_bundle(
    body: ExportInstancesRequest,
    user: User = Depends(get_current_user),
    db: Session = Depends(get_db),
) -> Response:
    if body.include_secrets:
        password = body.password.get_secret_value() if body.password else ""
        if not password or not verify_password(password, user.password_hash):
            raise HTTPException(status_code=403, detail="当前账户密码有误")

    sem = asyncio.Semaphore(5)

    async def resolve(target: ExportInstanceTarget) -> tuple[dict, str, str, str | None]:
        ak, sk, cred = _keys(user, target.credential_id)
        async with sem:
            try:
                raw = await asyncio.to_thread(ls.get_instance, ak, sk, target.region, target.name)
            except ls.LightsailError as exc:
                raise HTTPException(status_code=409, detail=f"无法确认实例 {target.name}，请刷新列表") from exc
        if raw.get("arn") != target.instance_arn:
            raise HTTPException(status_code=409, detail=f"实例 {target.name} 已变更，请刷新列表")
        return raw, ak, sk, cred.account_label

    targets = list({
        (target.credential_id, target.region, target.name, target.instance_arn): target
        for target in body.targets
    }.values())
    resolved = await asyncio.gather(*(resolve(target) for target in targets))
    key_requests: dict[tuple[int, str], tuple[str, str]] = {}
    rows = []
    for target, (raw, ak, sk, label) in zip(targets, resolved):
        row = _to_out(db, user, raw, target.credential_id, label).model_dump(mode="json")
        row.update(password="", ssh_key_file="", ssh_private_key="")
        if body.include_secrets:
            setting = get_setting(db, user.id, target.instance_arn)
            if setting and setting.password_enc:
                row["password"] = decrypt_secret(setting.password_enc)
            if row["ssh_key_name"] == "LightsailDefaultKeyPair":
                key_requests[(target.credential_id, target.region)] = (ak, sk)
        rows.append(row)

    async def fetch_key(pair: tuple[int, str], keys: tuple[str, str]):
        async with sem:
            pem = await asyncio.to_thread(ls.get_default_key_pair_pem, *keys, pair[1])
        return pair, pem

    pem_map = dict(await asyncio.gather(*(fetch_key(pair, keys) for pair, keys in key_requests.items())))
    key_files = {}
    for row in rows:
        if row["ssh_key_name"] != "LightsailDefaultKeyPair":
            continue
        pair = (row["credential_id"], row["region"])
        pem = pem_map.get(pair)
        if pem:
            region_slug = re.sub(r"[^a-zA-Z0-9-]", "_", pair[1])
            key_path = f"keys/credential-{pair[0]}-{region_slug}.pem"
            row["ssh_key_file"] = key_path
            row["ssh_private_key"] = pem
            key_files[key_path] = pem

    if body.include_secrets:
        _log(db, user.id, "export_instance_secrets", None, None, "success", f"导出 {len(rows)} 台实例")
        db.commit()

    stamp = datetime.now(timezone.utc).strftime("%Y%m%d-%H%M%S")
    headers = {
        "Content-Disposition": f'attachment; filename="lightsail-servers-{stamp}.{body.format}"',
        "Cache-Control": "no-store",
        "X-Export-Missing-Keys": str(sum(not pem for pem in pem_map.values())),
    }
    if body.format == "csv":
        return Response(_export_csv(rows), media_type="text/csv", headers=headers)
    if body.format == "txt":
        return Response(_export_text(rows), media_type="text/plain", headers=headers)

    payload = json.dumps(rows, ensure_ascii=False, indent=2)
    if body.format == "json":
        return Response(payload, media_type="application/json", headers=headers)

    output = io.BytesIO()
    with zipfile.ZipFile(output, "w", compression=zipfile.ZIP_DEFLATED) as archive:
        archive.writestr("servers.csv", _export_csv(rows))
        archive.writestr("servers.txt", _export_text(rows))
        archive.writestr("servers.json", payload)
        for path, key in key_files.items():
            archive.writestr(path, key)
    return Response(output.getvalue(), media_type="application/zip", headers=headers)


async def _create_on_aws(
    ak: str, sk: str, body: InstanceCreate, name: str, *, on_created: Callable[[dict], None] | None = None
) -> dict:
    return await _finish_aws_mutation(
        ls.create_instance,
        ak,
        sk,
        body.region,
        name,
        body.blueprint_id,
        body.bundle_id,
        availability_zone=body.availability_zone,
        allocate_static_ip=body.allocate_static_ip,
        password=body.password,
        platform=body.platform,
        open_all_ports=body.open_all_ports,
        enable_ssh_password_auth=body.enable_ssh_password_auth,
        tags=[tag.model_dump() for tag in body.tags],
        on_created=on_created,
    )


def _save_created_settings(
    db: Session, user: User, credential_id: int, region: str, name: str,
    result: dict, account_id: str, password_enc: str | None,
) -> None:
    arn = result.get("arn")
    if account_id_from_instance_arn(arn) != account_id:
        raise ls.LightsailOperationPending("AWS 已受理创建，实例身份待确认")
    setting = get_or_create_setting(db, user, credential_id, region, name, arn)
    if password_enc is not None:
        setting.password_enc = password_enc


async def _get_creation_account(ak: str, sk: str, cached_account_id: str | None) -> str:
    if cached_account_id:
        return cached_account_id
    try:
        return await asyncio.to_thread(get_aws_account_id, ak, sk)
    except ls.LightsailError as exc:
        raise _operation_error(exc) from exc


async def _create_and_save(
    db: Session, user: User, credential_id: int, account_id: str,
    ak: str, sk: str, body: InstanceCreate, name: str, password_enc: str | None,
    on_saved: Callable[[dict], None] | None = None,
) -> dict:
    lock = lock_for_instance(user.id, credential_id, body.region, name, account_id)
    if not lock.acquire(blocking=False):
        raise ls.LightsailError("该实例正在执行其他操作，请稍后")

    loop = asyncio.get_running_loop()
    saved = False

    async def save_created(result: dict) -> None:
        nonlocal saved
        try:
            _save_created_settings(db, user, credential_id, body.region, name, result, account_id, password_enc)
            if on_saved is not None:
                on_saved(result)
            db.commit()
            saved = True
        except Exception:
            db.rollback()
            raise

    def save_from_worker(result: dict) -> None:
        asyncio.run_coroutine_threadsafe(save_created(result), loop).result()

    try:
        result = await _create_on_aws(ak, sk, body, name, on_created=save_from_worker)
        if not saved:
            await save_created(result)
        return result
    finally:
        lock.release()


@router.post("", response_model=CreateInstanceResponse)
async def create_instance(
    body: InstanceCreate,
    user: User = Depends(get_current_user),
    db: Session = Depends(get_db),
) -> CreateInstanceResponse:
    ak, sk, cred = _keys(user, body.credential_id)
    account_id = await _get_creation_account(ak, sk, cred.aws_account_id)
    password_enc = encrypt_secret(body.password) if body.password else None
    try:
        result = await _create_and_save(
            db, user, cred.id, account_id, ak, sk, body, body.instance_name, password_enc
        )
        message = result.get("message") or "已提交"
        _log(db, user.id, "create_instance", body.region, body.instance_name, "success", message)
        db.commit()
        _invalidate_instance_cache(user.id)
        return CreateInstanceResponse(
            name=body.instance_name,
            region=body.region,
            credential_id=cred.id,
            public_ip=result.get("public_ip"),
            static_ip_name=result.get("static_ip_name"),
            message=message,
        )
    except ls.LightsailError as exc:
        _log(db, user.id, "create_instance", body.region, body.instance_name, _operation_status(exc), exc.message)
        db.commit()
        raise _operation_error(exc) from exc


def _batch_create_names(body: InstanceBatchCreate) -> list[str]:
    if body.count == 1:
        return [body.instance_name]
    names = [f"{body.instance_name}-{body.start_index + i}" for i in range(body.count)]
    if len(names[-1]) > 64:
        raise HTTPException(status_code=400, detail="批量生成的实例名称过长，请缩短前缀")
    return names


async def _check_create_quota(ak: str, sk: str, body: InstanceCreate, count: int) -> None:
    if count <= 1:
        return
    try:
        quota, bundles = await asyncio.gather(
            asyncio.to_thread(ls.get_lightsail_account_quotas, ak, sk, body.region, True),
            asyncio.to_thread(ls.get_bundles, ak, sk, body.region),
        )
    except ls.LightsailError:
        return
    remaining = quota.get("remaining_vcpu")
    bundle = next((item for item in bundles if item.get("bundle_id") == body.bundle_id), {})
    cpus = bundle.get("cpu_count")
    if remaining is not None and cpus and count * cpus > remaining:
        raise HTTPException(
            status_code=400,
            detail=f"区域 {body.region} 的 vCPU 配额不足，当前套餐最多可开 {int(remaining // cpus)} 台",
        )


async def _prepare_batch_job(
    db: Session, user: User, body: InstanceCreate, names: list[str], request_id: str | None = None,
    expected_account: str | None = None,
) -> tuple[InstanceCreateJob, tuple[str, str] | None]:
    if request_id:
        existing = db.query(InstanceCreateJob).filter_by(user_id=user.id, request_id=request_id).one_or_none()
        if existing:
            return existing, None
    ak, sk, cred = _keys(user, body.credential_id)
    account_id = await _get_creation_account(ak, sk, cred.aws_account_id)
    if expected_account and account_id != expected_account:
        raise HTTPException(status_code=409, detail="AWS 账户已变化，请重新创建任务")
    await _check_create_quota(ak, sk, body, len(names))
    items = [
        BatchCreateInstanceItem(
            name=name, region=body.region, credential_id=cred.id, status="pending", message="等待提交"
        ).model_dump()
        for name in names
    ]
    options = body.model_dump(exclude={"password"})
    options["credential_id"] = cred.id
    job = InstanceCreateJob(
        id=uuid4().hex, user_id=user.id, account_id=account_id, credential_id=cred.id,
        request_id=request_id, config=options, items=items, status="running",
        needs_password=bool(body.password),
    )
    user_id = user.id
    db.add(job)
    try:
        db.commit()
    except IntegrityError:
        db.rollback()
        if request_id:
            existing = db.query(InstanceCreateJob).filter_by(user_id=user_id, request_id=request_id).one_or_none()
            if existing:
                return existing, None
        raise
    active_jobs.add(job.id)
    return job, (ak, sk)


def _update_job_item(job: InstanceCreateJob, index: int, **changes) -> None:
    items = list(job.items)
    items[index] = {**items[index], **changes}
    job.items = items


async def _run_batch_job(bind, job_id: str, keys: tuple[str, str], password: str | None) -> None:
    try:
        with Session(bind) as db:
            job = db.get(InstanceCreateJob, job_id)
            if job is None:
                return
            user = db.get(User, job.user_id)
            if user is None:
                return
            body = InstanceCreate.model_validate({**job.config, "password": password})
            password_enc = encrypt_secret(password) if password else None
            sem = asyncio.Semaphore(5)

            async def run_item(index: int, name: str) -> None:
                async with sem:
                    _update_job_item(job, index, status="running", message="正在提交")
                    db.commit()

                    def record_saved(_: dict) -> None:
                        _update_job_item(job, index, status="success", message="AWS 已创建实例，网络配置中")

                    try:
                        result = await _create_and_save(
                            db, user, job.credential_id, job.account_id, *keys, body, name, password_enc, record_saved
                        )
                        _update_job_item(
                            job, index, status="success", message=result.get("message") or "已创建",
                            public_ip=result.get("public_ip"), static_ip_name=result.get("static_ip_name"),
                        )
                    except ls.LightsailError as exc:
                        if job.items[index]["status"] == "success":
                            _update_job_item(job, index, message="实例已创建，附加设置待确认")
                        else:
                            _update_job_item(job, index, status=_operation_status(exc), message=exc.message)
                    except Exception:
                        db.rollback()
                        logger.exception("批量开通任务 %s 中实例 %s 的结果未确认", job_id, name)
                        if job.items[index]["status"] == "success":
                            _update_job_item(job, index, message="实例已创建，附加设置待确认")
                        else:
                            _update_job_item(job, index, status="unknown", message="任务未确认，请核对 AWS 实例列表")
                    item = job.items[index]
                    _log(db, job.user_id, "create_instance", body.region, name, item["status"], item["message"])
                    db.commit()

            await asyncio.gather(*(run_item(i, item["name"]) for i, item in enumerate(job.items)))
            job.status = "completed"
            db.commit()
    finally:
        active_jobs.discard(job_id)


def _get_owned_job(db: Session, user: User, job_id: str) -> InstanceCreateJob:
    job = db.query(InstanceCreateJob).filter_by(id=job_id, user_id=user.id).one_or_none()
    if job is None:
        raise HTTPException(status_code=404, detail="批量开通任务不存在")
    return job


@router.post("/batch-jobs", status_code=202, response_model=BatchJobResponse)
async def create_batch_job(
    body: InstanceBatchCreate,
    background: BackgroundTasks,
    request_id: str | None = Header(default=None, alias="Idempotency-Key", max_length=80),
    user: User = Depends(get_current_user),
    db: Session = Depends(get_db),
) -> BatchJobResponse:
    job, keys = await _prepare_batch_job(db, user, body, _batch_create_names(body), request_id)
    if keys is not None:
        background.add_task(_run_batch_job, db.get_bind(), job.id, keys, body.password)
    return job_response(job)


@router.get("/batch-jobs", response_model=list[BatchJobResponse])
def list_batch_jobs(
    user: User = Depends(get_current_user), db: Session = Depends(get_db)
) -> list[BatchJobResponse]:
    jobs = (db.query(InstanceCreateJob).filter_by(user_id=user.id)
            .order_by(InstanceCreateJob.created_at.desc()).limit(10).all())
    return [job_response(job) for job in jobs]


@router.get("/batch-jobs/{job_id}", response_model=BatchJobResponse)
def read_batch_job(job_id: str, user: User = Depends(get_current_user), db: Session = Depends(get_db)) -> BatchJobResponse:
    return job_response(_get_owned_job(db, user, job_id))


@router.post("/batch-jobs/{job_id}/retry", status_code=202, response_model=BatchJobResponse)
async def retry_batch_job(
    job_id: str,
    retry: BatchJobRetryRequest,
    background: BackgroundTasks,
    request_id: str | None = Header(default=None, alias="Idempotency-Key", max_length=80),
    user: User = Depends(get_current_user),
    db: Session = Depends(get_db),
) -> BatchJobResponse:
    original = _get_owned_job(db, user, job_id)
    status = job_response(original)
    failed_names = [item.name for item in status.items if item.status == "error"]
    if status.status == "running" or not failed_names:
        raise HTTPException(status_code=409, detail="没有可以重试的失败实例")
    if original.needs_password and not retry.password:
        raise HTTPException(status_code=400, detail="请重新输入本批次的登录密码")
    body = InstanceCreate.model_validate({**original.config, "password": retry.password})
    job, keys = await _prepare_batch_job(
        db, user, body, failed_names, request_id, expected_account=original.account_id,
    )
    if keys is not None:
        background.add_task(_run_batch_job, db.get_bind(), job.id, keys, body.password)
    return job_response(job)


@router.post("/batch", response_model=BatchCreateInstanceResponse)
async def batch_create_instances(
    body: InstanceBatchCreate,
    user: User = Depends(get_current_user),
    db: Session = Depends(get_db),
) -> BatchCreateInstanceResponse:
    job, keys = await _prepare_batch_job(db, user, body, _batch_create_names(body))
    if keys is not None:
        await _run_batch_job(db.get_bind(), job.id, keys, body.password)
    db.refresh(job)
    status = job_response(job)
    if status.succeeded > 0:
        _invalidate_instance_cache(user.id)
    return BatchCreateInstanceResponse(total=status.total, succeeded=status.succeeded, failed=status.failed, items=status.items)


@router.get("/{region}/{name}", response_model=InstanceOut)
async def get_instance(
    region: str,
    name: str,
    credential_id: int | None = Query(None),
    instance_arn: str | None = Query(default=None, max_length=512),
    user: User = Depends(get_current_user),
    db: Session = Depends(get_db),
) -> InstanceOut:
    ak, sk, cred = _keys(user, credential_id)
    if instance_arn:
        _target_account(cred.aws_account_id, instance_arn)
    try:
        raw = await asyncio.to_thread(ls.get_instance, ak, sk, region, name, expected_arn=instance_arn)
    except ls.LightsailError as exc:
        raise _operation_error(exc) from exc
    _update_cached_instance(user.id, cred.id, cred.account_label, raw)
    return _to_out(db, user, raw, cred.id, cred.account_label)


@router.post("/{region}/{name}/start", response_model=OperationResult)
async def start_instance(
    region: str,
    name: str,
    instance_arn: str = Query(min_length=1, max_length=512),
    credential_id: int | None = Query(None),
    user: User = Depends(get_current_user),
    db: Session = Depends(get_db),
) -> OperationResult:
    return await _simple_op(user, db, region, name, "start", ls.start_instance, credential_id, instance_arn)


@router.post("/{region}/{name}/stop", response_model=OperationResult)
async def stop_instance(
    region: str,
    name: str,
    instance_arn: str = Query(min_length=1, max_length=512),
    credential_id: int | None = Query(None),
    user: User = Depends(get_current_user),
    db: Session = Depends(get_db),
) -> OperationResult:
    return await _simple_op(user, db, region, name, "stop", ls.stop_instance, credential_id, instance_arn)


@router.post("/{region}/{name}/reboot", response_model=OperationResult)
async def reboot_instance(
    region: str,
    name: str,
    instance_arn: str = Query(min_length=1, max_length=512),
    credential_id: int | None = Query(None),
    user: User = Depends(get_current_user),
    db: Session = Depends(get_db),
) -> OperationResult:
    return await _simple_op(user, db, region, name, "reboot", ls.reboot_instance, credential_id, instance_arn)


async def _simple_op(
    user: User,
    db: Session,
    region: str,
    name: str,
    action: str,
    fn,
    credential_id: int | None,
    instance_arn: str,
) -> OperationResult:
    ak, sk, cred = _keys(user, credential_id)
    account_id = _target_account(cred.aws_account_id, instance_arn)
    lock = lock_for_instance(user.id, cred.id, region, name, account_id)
    if not lock.acquire(blocking=False):
        raise HTTPException(status_code=409, detail="该实例正在执行其他操作，请稍后")
    labels = {"start": "开机", "stop": "关机", "reboot": "重启"}
    try:
        await _finish_aws_mutation(fn, ak, sk, region, name, expected_arn=instance_arn)
        msg = f"{labels.get(action, action)}请求已提交，状态稍后刷新"
        _log(db, user.id, action, region, name, "success", msg)
        db.commit()
        transient = {"start": "pending", "stop": "stopping", "reboot": "rebooting"}.get(action)
        if transient:
            _patch_cached_instance(user.id, instance_arn, {"state": transient})
        return OperationResult(message=msg, region=region, name=name)
    except ls.LightsailError as exc:
        _log(db, user.id, action, region, name, _operation_status(exc), exc.message)
        db.commit()
        raise _operation_error(exc) from exc
    finally:
        lock.release()


@router.post("/{region}/{name}/change-ip", response_model=ChangeIpResponse)
async def change_ip(
    region: str,
    name: str,
    instance_arn: str = Query(min_length=1, max_length=512),
    credential_id: int | None = Query(None),
    user: User = Depends(get_current_user),
    db: Session = Depends(get_db),
) -> ChangeIpResponse:
    ak, sk, cred = _keys(user, credential_id)
    account_id = _target_account(cred.aws_account_id, instance_arn)
    lock = lock_for_instance(user.id, cred.id, region, name, account_id)
    if not lock.acquire(blocking=False):
        raise HTTPException(status_code=409, detail="该实例正在执行其他操作，请稍后")
    try:
        result = await _finish_aws_mutation(ls.change_static_ip, ak, sk, region, name, expected_arn=instance_arn)
        _log(
            db,
            user.id,
            "change_ip",
            region,
            name,
            "success",
            f"{result.get('old_ip')} -> {result.get('new_ip')} (cred=#{cred.id})",
        )
        db.commit()
        if result.get("new_ip"):
            _patch_cached_instance(
                user.id,
                instance_arn,
                {"public_ip": result["new_ip"], "is_static_ip": True},
            )
        return ChangeIpResponse(**result)
    except ls.LightsailError as exc:
        _log(db, user.id, "change_ip", region, name, _operation_status(exc), exc.message)
        db.commit()
        raise _operation_error(exc) from exc
    finally:
        lock.release()


@router.delete("/{region}/{name}", response_model=OperationResult)
async def delete_instance(
    region: str,
    name: str,
    instance_arn: str = Query(min_length=1, max_length=512),
    credential_id: int | None = Query(None),
    user: User = Depends(get_current_user),
    db: Session = Depends(get_db),
) -> OperationResult:
    ak, sk, cred = _keys(user, credential_id)
    account_id = _target_account(cred.aws_account_id, instance_arn)
    lock = lock_for_instance(user.id, cred.id, region, name, account_id)
    if not lock.acquire(blocking=False):
        raise HTTPException(status_code=409, detail="该实例正在执行其他操作，请稍后")
    try:
        result = await _finish_aws_mutation(
            ls.delete_instance_and_static_ips, ak, sk, region, name, expected_arn=instance_arn
        )
        _delete_instance_settings(db, user.id, instance_arn)
        message = result.get("message") or "实例删除请求已提交"
        warning = result.get("warning")
        _log(
            db, user.id, "delete_instance", region, name, "success",
            "，".join(filter(None, (message, warning))),
        )
        db.commit()
        _remove_cached_instance(user.id, instance_arn)
        return OperationResult(message=message, region=region, name=name, warning=warning)
    except ls.LightsailError as exc:
        _log(db, user.id, "delete_instance", region, name, _operation_status(exc), exc.message)
        db.commit()
        raise _operation_error(exc) from exc
    finally:
        lock.release()


@router.patch("/{region}/{name}/settings", response_model=InstanceOut)
async def update_settings(
    region: str,
    name: str,
    body: InstanceSettingsUpdate,
    instance_arn: str = Query(min_length=1, max_length=512),
    credential_id: int | None = Query(None),
    user: User = Depends(get_current_user),
    db: Session = Depends(get_db),
) -> InstanceOut:
    ak, sk, cred = _keys(user, credential_id)
    account_id = _target_account(cred.aws_account_id, instance_arn)
    lock = lock_for_instance(user.id, cred.id, region, name, account_id)
    if not lock.acquire(blocking=False):
        raise HTTPException(status_code=409, detail="该实例正在执行其他操作，请稍后")
    try:
        raw = await asyncio.to_thread(
            ls.get_instance, ak, sk, region, name, include_static_ips=False, expected_arn=instance_arn
        )
        setting = get_or_create_setting(db, user, cred.id, region, name, instance_arn)
        _apply_instance_limit(setting, body)
        if "note" in body.model_fields_set:
            setting.note = body.note
        if "password" in body.model_fields_set:
            pwd = (body.password or "").strip()
            setting.password_enc = encrypt_secret(pwd) if pwd else None
        db.commit()
        return _to_out(db, user, raw, cred.id, cred.account_label)
    except ls.LightsailError as exc:
        raise _operation_error(exc) from exc
    finally:
        lock.release()
