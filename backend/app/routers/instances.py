from __future__ import annotations

import asyncio
import csv
import io
import json
import logging
import re
import zipfile
from datetime import datetime, timezone
from threading import Lock

from fastapi import APIRouter, Depends, HTTPException, Query
from fastapi.responses import Response
from pydantic import BaseModel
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
    InstanceOut,
    InstanceSettingsUpdate,
    InstanceTraffic,
    OperationResult,
)
from app.security import decrypt_secret, encrypt_secret
from app.services import lightsail as ls
from app.services.traffic import (
    NoCredentialsError,
    effective_auto_stop,
    effective_limit_gb,
    get_setting,
    get_user_aws_keys_and_cred,
    traffic_for_instance,
)

logger = logging.getLogger(__name__)
router = APIRouter(prefix="/instances", tags=["instances"])

_op_locks: dict[str, Lock] = {}
_op_locks_guard = Lock()


def _lock_for(user_id: int, credential_id: int, region: str, name: str) -> Lock:
    key = f"{user_id}:{credential_id}:{region}:{name}"
    with _op_locks_guard:
        if key not in _op_locks:
            _op_locks[key] = Lock()
        return _op_locks[key]


def _keys(user: User, credential_id: int | None = None):
    try:
        return get_user_aws_keys_and_cred(user, credential_id)
    except NoCredentialsError as exc:
        raise HTTPException(status_code=400, detail=str(exc)) from exc
    except RuntimeError as exc:
        raise HTTPException(status_code=400, detail=str(exc)) from exc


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
    setting = get_setting(db, user.id, region, name, credential_id)
    traffic = traffic_for_instance(db, user, region, name, credential_id) or {}
    limit = effective_limit_gb(user, setting)
    if traffic.get("limit_gb") is None:
        traffic["limit_gb"] = limit
        traffic["over_limit"] = limit is not None and traffic.get("total_gb", 0) > limit
    saved_password: str | None = None
    if setting and setting.password_enc:
        try:
            saved_password = decrypt_secret(setting.password_enc)
        except Exception:  # noqa: BLE001
            saved_password = None
    return InstanceOut(
        name=name,
        region=region,
        availability_zone=raw.get("availability_zone"),
        state=raw.get("state") or "unknown",
        public_ip=raw.get("public_ip"),
        private_ip=raw.get("private_ip"),
        username=raw.get("username"),
        password=saved_password,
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
    )


@router.get("", response_model=list[InstanceOut])
async def list_instances(
    credential_id: int | None = Query(None, description="仅扫描指定凭证；空=全部凭证"),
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

    sem = asyncio.Semaphore(5)
    raw_items: list[tuple[int, str | None, dict]] = []
    errors: list[str] = []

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

        results = await asyncio.gather(*[fetch_region(r["name"]) for r in regions])
        for region_name, payload in results:
            if isinstance(payload, str):
                local_errors.append(f"凭证#{cred.id}/{region_name}: {payload}")
                continue
            for raw in payload:
                local_items.append((cred.id, cred.account_label, raw))
        return local_items, local_errors

    gathered = await asyncio.gather(*[fetch_for_cred(c) for c in creds])
    for items, errs in gathered:
        raw_items.extend(items)
        errors.extend(errs)

    # SQLAlchemy Session 非并发安全：统一在主协程组装输出
    instances = [
        _to_out(db, user, raw, cred_id, label) for cred_id, label, raw in raw_items
    ]
    instances.sort(key=lambda x: (x.region, x.name, x.credential_id or 0))
    if not instances and errors:
        raise HTTPException(status_code=400, detail="获取实例失败: " + "; ".join(errors[:8]))
    return instances


class BatchActionTarget(BaseModel):
    credential_id: int | None = None
    region: str
    name: str


class BatchActionRequest(BaseModel):
    action: str  # "start" | "stop" | "reboot" | "change-ip" | "delete"
    targets: list[BatchActionTarget]


class BatchActionResultItem(BaseModel):
    credential_id: int | None = None
    region: str
    name: str
    status: str  # "success" | "error"
    message: str
    old_ip: str | None = None
    new_ip: str | None = None


class BatchActionResponse(BaseModel):
    action: str
    total: int
    succeeded: int
    failed: int
    items: list[BatchActionResultItem]


@router.post("/batch-action", response_model=BatchActionResponse)
async def batch_instance_action(
    body: BatchActionRequest,
    user: User = Depends(get_current_user),
    db: Session = Depends(get_db),
) -> BatchActionResponse:
    valid_actions = {"start", "stop", "reboot", "change-ip", "delete"}
    if body.action not in valid_actions:
        raise HTTPException(status_code=400, detail=f"不支持的批量操作: {body.action}")
    if not body.targets:
        raise HTTPException(status_code=400, detail="请至少选择一台实例")

    sem = asyncio.Semaphore(5)
    # 换 IP 时按 (cred_id, region) 串行，避免满 5/5 静态 IP 配额时并发争抢
    region_locks: dict[tuple[int, str], asyncio.Lock] = {}

    def _region_lock(cred_id: int, region: str) -> asyncio.Lock:
        key = (cred_id, region)
        if key not in region_locks:
            region_locks[key] = asyncio.Lock()
        return region_locks[key]

    async def run_one(t: BatchActionTarget) -> tuple[BatchActionResultItem, int | None]:
        try:
            ak, sk, cred = _keys(user, t.credential_id)
        except HTTPException as exc:
            return (
                BatchActionResultItem(
                    credential_id=t.credential_id,
                    region=t.region,
                    name=t.name,
                    status="error",
                    message=str(exc.detail),
                ),
                None,
            )

        lock = _lock_for(user.id, cred.id, t.region, t.name)
        if not lock.acquire(blocking=False):
            return (
                BatchActionResultItem(
                    credential_id=cred.id,
                    region=t.region,
                    name=t.name,
                    status="error",
                    message="该实例正在执行其他操作，请稍后",
                ),
                cred.id,
            )

        try:
            if body.action == "change-ip":
                async with _region_lock(cred.id, t.region):
                    res = await asyncio.to_thread(ls.change_static_ip, ak, sk, t.region, t.name)
                return (
                    BatchActionResultItem(
                        credential_id=cred.id,
                        region=t.region,
                        name=t.name,
                        status="success",
                        message=res.get("message") or "已换 IP",
                        old_ip=res.get("old_ip"),
                        new_ip=res.get("new_ip"),
                    ),
                    cred.id,
                )

            async with sem:
                if body.action == "start":
                    await asyncio.to_thread(ls.start_instance, ak, sk, t.region, t.name)
                    msg = "开机请求已提交"
                elif body.action == "stop":
                    await asyncio.to_thread(ls.stop_instance, ak, sk, t.region, t.name)
                    msg = "关机请求已提交"
                elif body.action == "reboot":
                    await asyncio.to_thread(ls.reboot_instance, ak, sk, t.region, t.name)
                    msg = "重启请求已提交"
                else:
                    res = await asyncio.to_thread(
                        ls.delete_instance_and_static_ips, ak, sk, t.region, t.name
                    )
                    msg = res.get("message") or "已删除"
            return (
                BatchActionResultItem(
                    credential_id=cred.id,
                    region=t.region,
                    name=t.name,
                    status="success",
                    message=msg,
                ),
                cred.id,
            )
        except ls.LightsailError as exc:
            return (
                BatchActionResultItem(
                    credential_id=cred.id,
                    region=t.region,
                    name=t.name,
                    status="error",
                    message=exc.message,
                ),
                cred.id,
            )
        except Exception as exc:  # noqa: BLE001
            return (
                BatchActionResultItem(
                    credential_id=cred.id,
                    region=t.region,
                    name=t.name,
                    status="error",
                    message=str(exc),
                ),
                cred.id,
            )
        finally:
            lock.release()

    pairs = await asyncio.gather(*[run_one(t) for t in body.targets])
    items: list[BatchActionResultItem] = []
    succeeded = 0
    failed = 0
    for item, cred_id in pairs:
        items.append(item)
        if item.status == "success":
            succeeded += 1
            if body.action == "delete" and cred_id is not None:
                setting = get_setting(db, user.id, item.region, item.name, cred_id)
                if setting:
                    db.delete(setting)
            _log(
                db,
                user.id,
                f"batch_{body.action}",
                item.region,
                item.name,
                "success",
                item.message,
            )
        else:
            failed += 1
            _log(
                db,
                user.id,
                f"batch_{body.action}",
                item.region,
                item.name,
                "error",
                item.message,
            )
    db.commit()
    return BatchActionResponse(
        action=body.action,
        total=len(items),
        succeeded=succeeded,
        failed=failed,
        items=items,
    )


class BatchEnableSshPasswordRequest(BaseModel):
    targets: list[BatchActionTarget]
    password: str | None = None


@router.post("/batch-enable-ssh-password", response_model=BatchActionResponse)
async def batch_enable_ssh_password(
    body: BatchEnableSshPasswordRequest,
    user: User = Depends(get_current_user),
    db: Session = Depends(get_db),
) -> BatchActionResponse:
    """使用各区域默认 .pem 私钥，为选中的已有 Linux 实例显式开启 SSH 密码登录（并可选重置密码落库）。"""
    if not body.targets:
        raise HTTPException(status_code=400, detail="请至少选择一台实例")
    pwd = (body.password or "").strip() or None
    if pwd:
        try:
            ls._validate_instance_password(pwd, windows=False)
        except ls.LightsailError as exc:
            raise HTTPException(status_code=400, detail=exc.message) from exc

    # 先按唯一 (credential_id, region) 缓存默认私钥
    pairs: set[tuple[int | None, str]] = {(t.credential_id, t.region) for t in body.targets}
    pem_map: dict[tuple[int | None, str], str | None] = {}
    for cid, reg in pairs:
        try:
            ak, sk, _ = _keys(user, cid)
            pem_map[(cid, reg)] = await asyncio.to_thread(ls.get_default_key_pair_pem, ak, sk, reg)
        except Exception:  # noqa: BLE001
            pem_map[(cid, reg)] = None

    sem = asyncio.Semaphore(5)

    async def fix_one(t: BatchActionTarget) -> tuple[BatchActionResultItem, int | None]:
        try:
            ak, sk, cred = _keys(user, t.credential_id)
        except HTTPException as exc:
            return (
                BatchActionResultItem(
                    credential_id=t.credential_id,
                    region=t.region,
                    name=t.name,
                    status="error",
                    message=str(exc.detail),
                ),
                None,
            )
        pem = pem_map.get((t.credential_id, t.region))
        if not pem:
            return (
                BatchActionResultItem(
                    credential_id=cred.id,
                    region=t.region,
                    name=t.name,
                    status="error",
                    message="无法获取该区域的默认 SSH 私钥",
                ),
                cred.id,
            )
        async with sem:
            try:
                inst = await asyncio.to_thread(ls.get_instance, ak, sk, t.region, t.name)
                host = inst.get("public_ip")
                if not host:
                    return (
                        BatchActionResultItem(
                            credential_id=cred.id,
                            region=t.region,
                            name=t.name,
                            status="error",
                            message="实例没有公网 IPv4，无法 SSH 连接",
                        ),
                        cred.id,
                    )
                username = inst.get("username") or "ubuntu"
                msg = await asyncio.to_thread(
                    ls.enable_ssh_password_via_key, host, username, pem, pwd
                )
                return (
                    BatchActionResultItem(
                        credential_id=cred.id,
                        region=t.region,
                        name=t.name,
                        status="success",
                        message=msg,
                    ),
                    cred.id,
                )
            except ls.LightsailError as exc:
                return (
                    BatchActionResultItem(
                        credential_id=cred.id,
                        region=t.region,
                        name=t.name,
                        status="error",
                        message=exc.message,
                    ),
                    cred.id,
                )
            except Exception as exc:  # noqa: BLE001
                return (
                    BatchActionResultItem(
                        credential_id=cred.id,
                        region=t.region,
                        name=t.name,
                        status="error",
                        message=str(exc),
                    ),
                    cred.id,
                )

    results = await asyncio.gather(*[fix_one(t) for t in body.targets])
    items: list[BatchActionResultItem] = []
    succeeded = 0
    failed = 0
    for item, cred_id in results:
        items.append(item)
        if item.status == "success":
            succeeded += 1
            if pwd and cred_id is not None:
                setting = get_setting(db, user.id, item.region, item.name, cred_id)
                if setting is None:
                    db.add(
                        InstanceSetting(
                            user_id=user.id,
                            credential_id=cred_id,
                            region=item.region,
                            instance_name=item.name,
                            auto_stop_on_limit=bool(user.auto_stop_on_limit_default),
                            password_enc=encrypt_secret(pwd),
                        )
                    )
                else:
                    setting.password_enc = encrypt_secret(pwd)
                    db.add(setting)
            _log(db, user.id, "enable_ssh_password", item.region, item.name, "success", item.message)
        else:
            failed += 1
            _log(db, user.id, "enable_ssh_password", item.region, item.name, "error", item.message)
    db.commit()
    return BatchActionResponse(
        action="enable-ssh-password",
        total=len(items),
        succeeded=succeeded,
        failed=failed,
        items=items,
    )


class BatchPasswordRequest(BaseModel):
    targets: list[BatchActionTarget]
    password: str = ""


@router.post("/batch-password")
async def batch_save_password(
    body: BatchPasswordRequest,
    user: User = Depends(get_current_user),
    db: Session = Depends(get_db),
) -> dict:
    """批量补录/更新实例在面板数据库中加密保存的密码（用于后续批量导出）。"""
    if not body.targets:
        raise HTTPException(status_code=400, detail="请至少选择一台实例")
    pwd = (body.password or "").strip()
    enc = encrypt_secret(pwd) if pwd else None
    updated = 0
    for t in body.targets:
        _, _, cred = _keys(user, t.credential_id)
        setting = get_setting(db, user.id, t.region, t.name, cred.id)
        if setting is None:
            setting = InstanceSetting(
                user_id=user.id,
                credential_id=cred.id,
                region=t.region,
                instance_name=t.name,
                auto_stop_on_limit=bool(user.auto_stop_on_limit_default),
                password_enc=enc,
            )
            db.add(setting)
        else:
            setting.password_enc = enc
            db.add(setting)
        updated += 1
    db.commit()
    return {"updated": updated, "message": f"已为 {updated} 台实例保存密码记录"}


class ExportInstancesRequest(BaseModel):
    instances: list[InstanceOut]
    format: str = "zip"  # "zip" | "json"


def _safe_filename_part(s: str) -> str:
    return re.sub(r"[^a-zA-Z0-9._-]+", "_", s).strip("_") or "default"


@router.post("/export/bundle")
async def export_instances_bundle(
    body: ExportInstancesRequest,
    user: User = Depends(get_current_user),
    db: Session = Depends(get_db),
) -> Response:
    """批量导出服务器信息（含自定义密码与各区域 Lightsail 默认 SSH 私钥 .pem）。"""
    if not body.instances:
        raise HTTPException(status_code=400, detail="导出列表为空")

    # 收集唯一 (credential_id, region) 并并发拉取对应区域的默认 SSH 私钥
    pairs: set[tuple[int | None, str]] = {
        (inst.credential_id, inst.region) for inst in body.instances
    }
    sem = asyncio.Semaphore(5)

    async def fetch_key(cred_id: int | None, region: str) -> tuple[tuple[int | None, str], str | None]:
        async with sem:
            try:
                ak, sk, _ = _keys(user, cred_id)
                pem = await asyncio.to_thread(ls.get_default_key_pair_pem, ak, sk, region)
                return (cred_id, region), pem
            except Exception as exc:  # noqa: BLE001
                logger.warning("拉取私钥失败 cred=%s region=%s: %s", cred_id, region, exc)
                return (cred_id, region), None

    key_results = await asyncio.gather(*[fetch_key(cid, reg) for cid, reg in pairs])
    pem_map: dict[tuple[int | None, str], str | None] = dict(key_results)

    # 补充从 DB 解密密码（防止前端未带或最新密码已更新）
    enriched: list[dict] = []
    key_files: dict[str, str] = {}
    for inst in body.instances:
        pwd = inst.password
        if not pwd and inst.credential_id is not None:
            setting = get_setting(db, user.id, inst.region, inst.name, inst.credential_id)
            if setting and setting.password_enc:
                try:
                    pwd = decrypt_secret(setting.password_enc)
                except Exception:  # noqa: BLE001
                    pwd = None
        pem = pem_map.get((inst.credential_id, inst.region))
        acct_slug = _safe_filename_part(
            inst.account_label or (f"cred{inst.credential_id}" if inst.credential_id else "default")
        )
        key_rel = f"keys/{acct_slug}_{inst.region}_default.pem" if pem else ""
        if pem and key_rel not in key_files:
            key_files[key_rel] = pem

        row = inst.model_dump(mode="json")
        row["password"] = pwd or ""
        row["ssh_key_file"] = key_rel
        row["ssh_private_key"] = pem or ""
        enriched.append(row)

    stamp = datetime.now(timezone.utc).strftime("%Y%m%d-%H%M%S")
    if body.format == "json":
        payload = json.dumps(enriched, ensure_ascii=False, indent=2).encode("utf-8")
        return Response(
            content=payload,
            media_type="application/json; charset=utf-8",
            headers={
                "Content-Disposition": f'attachment; filename="lightsail-servers-{stamp}.json"'
            },
        )

    # 生成 ZIP：servers.csv + servers.txt + servers.json + keys/*.pem
    buf = io.BytesIO()
    with zipfile.ZipFile(buf, "w", compression=zipfile.ZIP_DEFLATED) as zf:
        # 1. servers.csv (UTF-8 BOM)
        csv_io = io.StringIO()
        writer = csv.writer(csv_io)
        writer.writerow(
            [
                "名称",
                "分组",
                "地区",
                "公网IP",
                "SSH端口",
                "SSH用户",
                "SSH密码",
                "可用区",
                "状态",
                "是否静态IP",
                "私网IP",
                "密钥名称",
                "私钥文件路径",
                "系统镜像",
                "套餐",
                "当月流量(GB)",
                "月流量限额(GB)",
                "备注",
                "创建时间",
            ]
        )
        for r in enriched:
            traffic = r.get("traffic") or {}
            writer.writerow(
                [
                    r.get("name", ""),
                    r.get("account_label") or (f"#{r.get('credential_id')}" if r.get("credential_id") else ""),
                    r.get("region", ""),
                    r.get("public_ip") or "",
                    22,
                    r.get("username") or "root",
                    r.get("password") or "",
                    r.get("availability_zone") or "",
                    r.get("state", ""),
                    "是" if r.get("is_static_ip") else "否",
                    r.get("private_ip") or "",
                    r.get("ssh_key_name") or "",
                    r.get("ssh_key_file") or "",
                    r.get("blueprint_name") or r.get("blueprint_id") or "",
                    r.get("bundle_id") or "",
                    traffic.get("total_gb", ""),
                    r.get("monthly_limit_gb") if r.get("monthly_limit_gb") is not None else "",
                    r.get("note") or "",
                    r.get("created_at") or "",
                ]
            )
        zf.writestr("servers.csv", "\ufeff" + csv_io.getvalue())

        # 2. servers.txt
        txt_lines = []
        for r in enriched:
            txt_lines.append(
                " | ".join(
                    [
                        r.get("name") or "-",
                        r.get("region") or "-",
                        r.get("public_ip") or "-",
                        r.get("username") or "-",
                        r.get("password") or "-",
                        r.get("ssh_key_file") or "-",
                        r.get("bundle_id") or "-",
                        r.get("note") or "",
                    ]
                )
            )
        zf.writestr("servers.txt", "\n".join(txt_lines) + "\n")

        # 3. servers.json (含完整私钥内容)
        zf.writestr("servers.json", json.dumps(enriched, ensure_ascii=False, indent=2))

        # 4. keys/*.pem
        for rel_path, pem_text in key_files.items():
            zf.writestr(rel_path, pem_text)

    return Response(
        content=buf.getvalue(),
        media_type="application/zip",
        headers={"Content-Disposition": f'attachment; filename="lightsail-servers-{stamp}.zip"'},
    )


@router.get("/{region}/{name}", response_model=InstanceOut)
async def get_instance(
    region: str,
    name: str,
    credential_id: int | None = Query(None),
    user: User = Depends(get_current_user),
    db: Session = Depends(get_db),
) -> InstanceOut:
    ak, sk, cred = _keys(user, credential_id)
    try:
        raw = await asyncio.to_thread(ls.get_instance, ak, sk, region, name)
    except ls.LightsailError as exc:
        raise HTTPException(status_code=400, detail=exc.message)
    return _to_out(db, user, raw, cred.id, cred.account_label)


@router.post("", response_model=CreateInstanceResponse)
async def create_instance(
    body: InstanceCreate,
    user: User = Depends(get_current_user),
    db: Session = Depends(get_db),
) -> CreateInstanceResponse:
    ak, sk, cred = _keys(user, body.credential_id)
    lock = _lock_for(user.id, cred.id, body.region, body.instance_name)
    if not lock.acquire(blocking=False):
        raise HTTPException(status_code=409, detail="该实例正在执行其他操作，请稍后")
    try:
        result = await asyncio.to_thread(
            ls.create_instance,
            ak,
            sk,
            body.region,
            body.instance_name,
            body.blueprint_id,
            body.bundle_id,
            body.availability_zone,
            body.allocate_static_ip,
            body.password,
            body.platform,
            body.open_all_ports,
            body.enable_ssh_password_auth,
        )
        # 写入默认设置（含用户级 auto_stop 默认与加密后的自定义密码）
        setting = get_setting(db, user.id, body.region, body.instance_name, cred.id)
        if setting is None:
            setting = InstanceSetting(
                user_id=user.id,
                credential_id=cred.id,
                region=body.region,
                instance_name=body.instance_name,
                auto_stop_on_limit=bool(user.auto_stop_on_limit_default),
                password_enc=encrypt_secret(body.password) if body.password else None,
            )
            db.add(setting)
        elif body.password:
            setting.password_enc = encrypt_secret(body.password)
            db.add(setting)
        _log(
            db,
            user.id,
            "create_instance",
            body.region,
            body.instance_name,
            "success",
            f"{result.get('message')} (credential=#{cred.id})",
        )
        db.commit()
        return CreateInstanceResponse(
            name=result["name"],
            region=result["region"],
            credential_id=cred.id,
            public_ip=result.get("public_ip"),
            static_ip_name=result.get("static_ip_name"),
            message=result.get("message") or "已提交",
        )
    except ls.LightsailError as exc:
        _log(db, user.id, "create_instance", body.region, body.instance_name, "error", exc.message)
        db.commit()
        raise HTTPException(status_code=400, detail=exc.message)
    finally:
        lock.release()


@router.post("/batch", response_model=BatchCreateInstanceResponse)
async def batch_create_instances(
    body: InstanceBatchCreate,
    user: User = Depends(get_current_user),
    db: Session = Depends(get_db),
) -> BatchCreateInstanceResponse:
    ak, sk, cred = _keys(user, body.credential_id)

    # 尽力按该区域实时 vCPU 配额做前置校验（若 Service Quotas 不可用则不拦截）
    if body.count > 1:
        try:
            q, bundles = await asyncio.gather(
                asyncio.to_thread(ls.get_lightsail_account_quotas, ak, sk, body.region, True),
                asyncio.to_thread(ls.get_bundles, ak, sk, body.region),
            )
            remaining_vcpu = q.get("remaining_vcpu")
            bundle_match = next(
                (b for b in bundles if b.get("bundle_id") == body.bundle_id), None
            )
            cpu_per_inst = (bundle_match or {}).get("cpu_count")
            if remaining_vcpu is not None and cpu_per_inst and cpu_per_inst > 0:
                max_by_quota = int(float(remaining_vcpu) // float(cpu_per_inst))
                needed_vcpu = body.count * cpu_per_inst
                if body.count > max_by_quota:
                    raise HTTPException(
                        status_code=400,
                        detail=(
                            f"超出区域 {body.region} 剩余配额：当前剩余约 {remaining_vcpu:g} vCPU，"
                            f"所选套餐每台需 {cpu_per_inst} vCPU（共需 {needed_vcpu} vCPU），"
                            f"最多可开 {max_by_quota} 台"
                        ),
                    )
        except HTTPException:
            raise
        except Exception:  # noqa: BLE001
            pass

    if body.count == 1:
        names = [body.instance_name]
    else:
        names = [f"{body.instance_name}-{body.start_index + i}" for i in range(body.count)]

    sem = asyncio.Semaphore(8)

    async def create_one(inst_name: str) -> BatchCreateInstanceItem:
        lock = _lock_for(user.id, cred.id, body.region, inst_name)
        if not lock.acquire(blocking=False):
            return BatchCreateInstanceItem(
                name=inst_name,
                region=body.region,
                credential_id=cred.id,
                status="error",
                message="该实例正在执行其他操作，请稍后",
            )
        try:
            async with sem:
                result = await asyncio.to_thread(
                    ls.create_instance,
                    ak,
                    sk,
                    body.region,
                    inst_name,
                    body.blueprint_id,
                    body.bundle_id,
                    body.availability_zone,
                    body.allocate_static_ip,
                    body.password,
                    body.platform,
                    body.open_all_ports,
                )
            return BatchCreateInstanceItem(
                name=result.get("name") or inst_name,
                region=result.get("region") or body.region,
                credential_id=cred.id,
                status="success",
                public_ip=result.get("public_ip"),
                static_ip_name=result.get("static_ip_name"),
                message=result.get("message") or "已提交",
            )
        except ls.LightsailError as exc:
            return BatchCreateInstanceItem(
                name=inst_name,
                region=body.region,
                credential_id=cred.id,
                status="error",
                message=exc.message,
            )
        except Exception as exc:  # noqa: BLE001
            return BatchCreateInstanceItem(
                name=inst_name,
                region=body.region,
                credential_id=cred.id,
                status="error",
                message=str(exc),
            )
        finally:
            lock.release()

    items = list(await asyncio.gather(*[create_one(n) for n in names]))
    succeeded = 0
    failed = 0
    for item in items:
        if item.status == "success":
            succeeded += 1
            setting = get_setting(db, user.id, item.region, item.name, cred.id)
            if setting is None:
                db.add(
                    InstanceSetting(
                        user_id=user.id,
                        credential_id=cred.id,
                        region=item.region,
                        instance_name=item.name,
                        auto_stop_on_limit=bool(user.auto_stop_on_limit_default),
                        password_enc=encrypt_secret(body.password) if body.password else None,
                    )
                )
            elif body.password:
                setting.password_enc = encrypt_secret(body.password)
                db.add(setting)
            _log(
                db,
                user.id,
                "create_instance",
                item.region,
                item.name,
                "success",
                f"{item.message} (batch, credential=#{cred.id})",
            )
        else:
            failed += 1
            _log(
                db,
                user.id,
                "create_instance",
                item.region,
                item.name,
                "error",
                f"{item.message} (batch)",
            )
    db.commit()
    return BatchCreateInstanceResponse(
        total=len(items),
        succeeded=succeeded,
        failed=failed,
        items=items,
    )


@router.post("/{region}/{name}/start", response_model=OperationResult)
async def start_instance(
    region: str,
    name: str,
    credential_id: int | None = Query(None),
    user: User = Depends(get_current_user),
    db: Session = Depends(get_db),
) -> OperationResult:
    return await _simple_op(user, db, region, name, "start", ls.start_instance, credential_id)


@router.post("/{region}/{name}/stop", response_model=OperationResult)
async def stop_instance(
    region: str,
    name: str,
    credential_id: int | None = Query(None),
    user: User = Depends(get_current_user),
    db: Session = Depends(get_db),
) -> OperationResult:
    return await _simple_op(user, db, region, name, "stop", ls.stop_instance, credential_id)


@router.post("/{region}/{name}/reboot", response_model=OperationResult)
async def reboot_instance(
    region: str,
    name: str,
    credential_id: int | None = Query(None),
    user: User = Depends(get_current_user),
    db: Session = Depends(get_db),
) -> OperationResult:
    return await _simple_op(user, db, region, name, "reboot", ls.reboot_instance, credential_id)


async def _simple_op(
    user: User,
    db: Session,
    region: str,
    name: str,
    action: str,
    fn,
    credential_id: int | None,
) -> OperationResult:
    ak, sk, cred = _keys(user, credential_id)
    lock = _lock_for(user.id, cred.id, region, name)
    if not lock.acquire(blocking=False):
        raise HTTPException(status_code=409, detail="该实例正在执行其他操作，请稍后")
    labels = {"start": "开机", "stop": "关机", "reboot": "重启"}
    try:
        await asyncio.to_thread(fn, ak, sk, region, name)
        msg = f"{labels.get(action, action)}请求已提交，状态稍后刷新"
        _log(db, user.id, action, region, name, "success", msg)
        db.commit()
        return OperationResult(message=msg, region=region, name=name)
    except ls.LightsailError as exc:
        _log(db, user.id, action, region, name, "error", exc.message)
        db.commit()
        raise HTTPException(status_code=400, detail=exc.message)
    finally:
        lock.release()


@router.post("/{region}/{name}/change-ip", response_model=ChangeIpResponse)
async def change_ip(
    region: str,
    name: str,
    credential_id: int | None = Query(None),
    user: User = Depends(get_current_user),
    db: Session = Depends(get_db),
) -> ChangeIpResponse:
    ak, sk, cred = _keys(user, credential_id)
    lock = _lock_for(user.id, cred.id, region, name)
    if not lock.acquire(blocking=False):
        raise HTTPException(status_code=409, detail="该实例正在执行其他操作，请稍后")
    try:
        result = await asyncio.to_thread(ls.change_static_ip, ak, sk, region, name)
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
        return ChangeIpResponse(**result)
    except ls.LightsailError as exc:
        status = 409 if exc.code == "Pending" else 400
        _log(db, user.id, "change_ip", region, name, "error", exc.message)
        db.commit()
        raise HTTPException(status_code=status, detail=exc.message)
    finally:
        lock.release()


@router.delete("/{region}/{name}", response_model=OperationResult)
async def delete_instance(
    region: str,
    name: str,
    credential_id: int | None = Query(None),
    user: User = Depends(get_current_user),
    db: Session = Depends(get_db),
) -> OperationResult:
    ak, sk, cred = _keys(user, credential_id)
    lock = _lock_for(user.id, cred.id, region, name)
    if not lock.acquire(blocking=False):
        raise HTTPException(status_code=409, detail="该实例正在执行其他操作，请稍后")
    try:
        result = await asyncio.to_thread(
            ls.delete_instance_and_static_ips, ak, sk, region, name
        )
        setting = get_setting(db, user.id, region, name, cred.id)
        if setting:
            db.delete(setting)
        _log(db, user.id, "delete_instance", region, name, "success", result.get("message"))
        db.commit()
        return OperationResult(message=result.get("message") or "已删除", region=region, name=name)
    except ls.LightsailError as exc:
        _log(db, user.id, "delete_instance", region, name, "error", exc.message)
        db.commit()
        raise HTTPException(status_code=400, detail=exc.message)
    finally:
        lock.release()


@router.patch("/{region}/{name}/settings", response_model=InstanceOut)
async def update_settings(
    region: str,
    name: str,
    body: InstanceSettingsUpdate,
    credential_id: int | None = Query(None),
    user: User = Depends(get_current_user),
    db: Session = Depends(get_db),
) -> InstanceOut:
    ak, sk, cred = _keys(user, credential_id)
    setting = get_setting(db, user.id, region, name, cred.id)
    if setting is None:
        setting = InstanceSetting(
            user_id=user.id,
            credential_id=cred.id,
            region=region,
            instance_name=name,
            auto_stop_on_limit=bool(user.auto_stop_on_limit_default),
        )
        db.add(setting)
    if "monthly_limit_gb" in body.model_fields_set:
        setting.monthly_limit_gb = body.monthly_limit_gb
    if "auto_stop_on_limit" in body.model_fields_set and body.auto_stop_on_limit is not None:
        setting.auto_stop_on_limit = bool(body.auto_stop_on_limit)
    if "note" in body.model_fields_set:
        setting.note = body.note
    if "password" in body.model_fields_set:
        pwd = (body.password or "").strip()
        setting.password_enc = encrypt_secret(pwd) if pwd else None
    db.add(setting)
    db.commit()

    try:
        raw = await asyncio.to_thread(ls.get_instance, ak, sk, region, name)
        return _to_out(db, user, raw, cred.id, cred.account_label)
    except ls.LightsailError:
        traffic = traffic_for_instance(db, user, region, name, cred.id)
        return InstanceOut(
            name=name,
            region=region,
            state="unknown",
            traffic=InstanceTraffic(**traffic) if traffic else None,
            monthly_limit_gb=setting.monthly_limit_gb,
            auto_stop_on_limit=bool(setting.auto_stop_on_limit),
            note=setting.note,
            credential_id=cred.id,
            account_label=cred.account_label,
        )
