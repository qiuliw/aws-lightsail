"""Lightsail boto3 封装。所有调用使用调用方传入的用户密钥，不用环境默认凭证。"""

from __future__ import annotations

import base64
import logging
import re
import threading
import time
from collections.abc import Callable
from datetime import datetime, timezone
from typing import Any
from uuid import uuid4

import boto3
from botocore.config import Config
from botocore.exceptions import BotoCoreError, ClientError

logger = logging.getLogger(__name__)


class LightsailError(Exception):
    def __init__(self, message: str, code: str | None = None):
        super().__init__(message)
        self.message = message
        self.code = code


class LightsailOperationPending(LightsailError):
    def __init__(self, message: str = "AWS 操作结果待确认，请刷新或到 AWS 控制台核对后再操作"):
        super().__init__(message, code="OperationPending")


def make_client(access_key_id: str, secret_access_key: str, region: str = "us-east-1"):
    return boto3.client(
        "lightsail",
        region_name=region,
        aws_access_key_id=access_key_id,
        aws_secret_access_key=secret_access_key,
        config=Config(connect_timeout=5, read_timeout=15, retries={"total_max_attempts": 1}),
    )


def make_service_quotas_client(
    access_key_id: str, secret_access_key: str, region: str = "us-east-1"
):
    return boto3.client(
        "service-quotas",
        region_name=region,
        aws_access_key_id=access_key_id,
        aws_secret_access_key=secret_access_key,
    )


def make_account_client(access_key_id: str, secret_access_key: str):
    return boto3.client(
        "account",
        region_name="us-east-1",
        aws_access_key_id=access_key_id,
        aws_secret_access_key=secret_access_key,
    )


def make_ec2_client(access_key_id: str, secret_access_key: str):
    return boto3.client(
        "ec2",
        region_name="us-east-1",
        aws_access_key_id=access_key_id,
        aws_secret_access_key=secret_access_key,
    )


_REGION_STATUS_CACHE: dict[str, tuple[float, dict[str, str]]] = {}
_REGION_STATUS_LOCK = threading.Lock()
_REGION_STATUS_TTL = 120.0

_IGNORABLE_SCAN_ERROR_CODES = {
    "UnrecognizedClientException",
    "RegionSetupInProgressException",
    "OptInRequired",
}


def is_ignorable_region_scan_error(exc: LightsailError) -> bool:
    return (exc.code or "") in _IGNORABLE_SCAN_ERROR_CODES


def invalidate_region_status_cache(access_key_id: str) -> None:
    with _REGION_STATUS_LOCK:
        _REGION_STATUS_CACHE.pop(access_key_id, None)


def get_account_region_statuses(
    access_key_id: str,
    secret_access_key: str,
    force_refresh: bool = False,
) -> dict[str, str]:
    """查询 AWS 账号各区域启用状态，返回 {region_name: ENABLED_BY_DEFAULT|ENABLED|ENABLING|DISABLING|DISABLED}。"""
    now = time.monotonic()
    if not force_refresh:
        with _REGION_STATUS_LOCK:
            cached = _REGION_STATUS_CACHE.get(access_key_id)
            if cached and (now - cached[0]) < _REGION_STATUS_TTL:
                return dict(cached[1])

    statuses: dict[str, str] = {}
    try:
        acc = make_account_client(access_key_id, secret_access_key)
        next_token = None
        while True:
            kwargs: dict[str, Any] = {"MaxResults": 50}
            if next_token:
                kwargs["NextToken"] = next_token
            resp = acc.list_regions(**kwargs)
            for item in resp.get("Regions", []) or []:
                rname = item.get("RegionName")
                rstatus = item.get("RegionOptStatus")
                if rname and rstatus:
                    statuses[rname] = rstatus
            next_token = resp.get("NextToken")
            if not next_token:
                break
    except Exception as exc:  # noqa: BLE001
        logger.warning("account.list_regions 失败，降级尝试 ec2.describe_regions: %s", exc)
        try:
            ec2 = make_ec2_client(access_key_id, secret_access_key)
            resp = ec2.describe_regions(AllRegions=True)
            mapping = {
                "opt-in-not-required": "ENABLED_BY_DEFAULT",
                "opted-in": "ENABLED",
                "not-opted-in": "DISABLED",
            }
            for item in resp.get("Regions", []) or []:
                rname = item.get("RegionName")
                raw_status = item.get("OptInStatus")
                if rname and raw_status:
                    statuses[rname] = mapping.get(raw_status, raw_status)
        except Exception as exc2:  # noqa: BLE001
            logger.warning("ec2.describe_regions 也失败，跳过区域启用状态过滤: %s", exc2)
            return {}

    if statuses:
        with _REGION_STATUS_LOCK:
            _REGION_STATUS_CACHE[access_key_id] = (now, dict(statuses))
    return statuses


def enable_region(access_key_id: str, secret_access_key: str, region: str) -> None:
    try:
        acc = make_account_client(access_key_id, secret_access_key)
        acc.enable_region(RegionName=region)
        invalidate_region_status_cache(access_key_id)
    except Exception as exc:  # noqa: BLE001
        _raise_from_aws(exc)


def disable_region(access_key_id: str, secret_access_key: str, region: str) -> None:
    try:
        acc = make_account_client(access_key_id, secret_access_key)
        acc.disable_region(RegionName=region)
        invalidate_region_status_cache(access_key_id)
    except Exception as exc:  # noqa: BLE001
        _raise_from_aws(exc)


# Lightsail Service Quotas（按 Region 生效；Instances 配额单位是 vCPU）
# 文档: https://docs.aws.amazon.com/general/latest/gr/lightsail.html
LIGHTSAIL_QUOTA_INSTANCES_VCPU = "L-4259AF9B"
LIGHTSAIL_QUOTA_STATIC_IPS = "L-BBF0F260"


def format_vcpu_tier_label(vcpu: float | int | None) -> str | None:
    """将 vCPU 配额格式化为社区常用的 5V / 8V / 32V 标签。"""
    if vcpu is None:
        return None
    try:
        n = float(vcpu)
    except (TypeError, ValueError):
        return None
    if n <= 0:
        return None
    if abs(n - round(n)) < 1e-6:
        return f"{int(round(n))}V"
    return f"{n:g}V"


def get_lightsail_account_quotas(
    access_key_id: str,
    secret_access_key: str,
    region: str = "us-east-1",
    include_usage: bool = True,
) -> dict[str, Any]:
    """
    读取账号 Lightsail 配额（主要是每 Region 最大 vCPU，即常说的 5V/8V/32V）。

    使用 AWS Service Quotas API（非 Lightsail 自带 API）。
    部分新账号/受限账号可能查不到可调整配额，此时 vcpu_quota 为 null。
    """
    result: dict[str, Any] = {
        "region": region,
        "vcpu_quota": None,
        "vcpu_tier": None,
        "static_ip_quota": None,
        "used_vcpu": None,
        "used_instance_count": None,
        "remaining_vcpu": None,
        "used_static_ips": None,
        "remaining_static_ips": None,
        "quotas": [],
        "message": None,
        "error": None,
    }
    try:
        sq = make_service_quotas_client(access_key_id, secret_access_key, region)

        def _get_quota(code: str) -> float | None:
            try:
                resp = sq.get_service_quota(ServiceCode="lightsail", QuotaCode=code)
                q = resp.get("Quota") or {}
                val = q.get("Value")
                return float(val) if val is not None else None
            except ClientError as exc:
                code_name = exc.response.get("Error", {}).get("Code", "")
                # 配额未开通 / 无权限时降级为 list 扫描
                if code_name in {
                    "NoSuchResourceException",
                    "AccessDeniedException",
                    "AccessDenied",
                    "UnrecognizedClientException",
                }:
                    return None
                raise

        vcpu = _get_quota(LIGHTSAIL_QUOTA_INSTANCES_VCPU)
        static_ips = _get_quota(LIGHTSAIL_QUOTA_STATIC_IPS)

        # 若单项失败，尝试 list_service_quotas 兜底
        if vcpu is None or static_ips is None:
            try:
                page_token = None
                while True:
                    kwargs: dict[str, Any] = {"ServiceCode": "lightsail"}
                    if page_token:
                        kwargs["NextToken"] = page_token
                    resp = sq.list_service_quotas(**kwargs)
                    for q in resp.get("Quotas", []) or []:
                        result["quotas"].append(
                            {
                                "name": q.get("QuotaName"),
                                "code": q.get("QuotaCode"),
                                "value": q.get("Value"),
                                "adjustable": q.get("Adjustable"),
                                "unit": q.get("Unit"),
                            }
                        )
                        qc = q.get("QuotaCode")
                        if qc == LIGHTSAIL_QUOTA_INSTANCES_VCPU and vcpu is None and q.get("Value") is not None:
                            vcpu = float(q["Value"])
                        if qc == LIGHTSAIL_QUOTA_STATIC_IPS and static_ips is None and q.get("Value") is not None:
                            static_ips = float(q["Value"])
                    page_token = resp.get("NextToken")
                    if not page_token:
                        break
            except ClientError as exc:
                err = exc.response.get("Error", {})
                result["error"] = f"{err.get('Code')}: {err.get('Message')}"
                logger.warning("list_service_quotas 失败: %s", result["error"])

        result["vcpu_quota"] = vcpu
        result["vcpu_tier"] = format_vcpu_tier_label(vcpu)
        result["static_ip_quota"] = static_ips

        if vcpu is None and not result["error"]:
            result["message"] = (
                "未能读取 Lightsail Instances(vCPU) 配额，"
                "Service Quotas 可能对该账号显示为 Not available，需通过账单支持工单提额。"
            )
        elif vcpu is not None:
            result["message"] = (
                f"Lightsail 每 Region 实例配额约 {result['vcpu_tier']}（{int(vcpu) if vcpu == int(vcpu) else vcpu} vCPU）。"
                " 配额按 Region 计算；创建实例时按套餐 vCPU 占用。"
            )

        if include_usage:
            try:
                usage = _sum_vcpu_usage_in_region(access_key_id, secret_access_key, region)
                result["used_vcpu"] = usage["used_vcpu"]
                result["used_instance_count"] = usage["instance_count"]
                result["used_static_ips"] = usage["used_static_ips"]
                if vcpu is not None and usage["used_vcpu"] is not None:
                    result["remaining_vcpu"] = max(0.0, float(vcpu) - float(usage["used_vcpu"]))
                if static_ips is not None and usage["used_static_ips"] is not None:
                    result["remaining_static_ips"] = max(
                        0, int(static_ips) - int(usage["used_static_ips"])
                    )
            except Exception as exc:  # noqa: BLE001
                logger.warning("统计 vCPU 用量失败: %s", exc)

        return result
    except Exception as exc:  # noqa: BLE001
        try:
            _raise_from_aws(exc)
        except LightsailError as le:
            result["error"] = le.message
            result["message"] = f"配额查询失败: {le.message}"
            return result
        result["error"] = str(exc)
        result["message"] = f"配额查询失败: {exc}"
        return result


def _sum_vcpu_usage_in_region(
    access_key_id: str, secret_access_key: str, region: str
) -> dict[str, Any]:
    client = make_client(access_key_id, secret_access_key, region)
    instances = _paginate_instances(client)
    cpus = [(instance.get("hardware") or {}).get("cpuCount") for instance in instances]
    used = sum(cpus) if all(isinstance(cpu, int) and cpu > 0 for cpu in cpus) else None
    used_static_ips = None
    try:
        used_static_ips = len(_paginate_static_ips(client))
    except (ClientError, BotoCoreError):
        logger.warning("统计静态 IP 用量失败")
    return {
        "used_vcpu": used,
        "instance_count": len(instances),
        "used_static_ips": used_static_ips,
    }


def _raise_from_aws(exc: Exception) -> None:
    if isinstance(exc, LightsailError):
        raise exc
    if isinstance(exc, ClientError):
        err = exc.response.get("Error", {})
        code = err.get("Code", "ClientError")
        msg = err.get("Message", str(exc))
        raise LightsailError(f"AWS 错误 [{code}]: {msg}", code=code) from exc
    if isinstance(exc, BotoCoreError):
        raise LightsailError(f"AWS 连接错误: {exc}") from exc
    raise LightsailError(str(exc)) from exc


def validate_credentials(access_key_id: str, secret_access_key: str) -> None:
    try:
        client = make_client(access_key_id, secret_access_key, "us-east-1")
        client.get_regions(includeAvailabilityZones=False)
    except Exception as exc:  # noqa: BLE001
        _raise_from_aws(exc)


_REGIONS_CACHE_TTL_SECONDS = 24 * 60 * 60
_REGIONS_CACHE: dict[tuple[str, bool], tuple[float, list[dict[str, Any]]]] = {}


def get_regions(
    access_key_id: str,
    secret_access_key: str,
    only_enabled: bool = True,
    force_refresh: bool = False,
) -> list[dict[str, Any]]:
    cache_key = (access_key_id, only_enabled)
    if not force_refresh:
        cached = _REGIONS_CACHE.get(cache_key)
        if cached and (time.monotonic() - cached[0]) < _REGIONS_CACHE_TTL_SECONDS:
            return [dict(item) for item in cached[1]]
    try:
        client = make_client(access_key_id, secret_access_key, "us-east-1")
        resp = client.get_regions(includeAvailabilityZones=True)
        opt_statuses = get_account_region_statuses(
            access_key_id, secret_access_key, force_refresh=force_refresh
        )
        regions = []
        for r in resp.get("regions", []):
            rname = r.get("name")
            if not rname:
                continue
            opt_status = opt_statuses.get(rname, "UNKNOWN") if opt_statuses else "UNKNOWN"
            is_enabled = opt_status in {"ENABLED_BY_DEFAULT", "ENABLED", "UNKNOWN"}
            if only_enabled and not is_enabled:
                continue
            regions.append(
                {
                    "name": rname,
                    "display_name": r.get("displayName") or rname,
                    "continent_code": r.get("continentCode"),
                    "opt_in_status": opt_status,
                    "is_enabled": is_enabled,
                    "can_toggle": opt_status not in {"ENABLED_BY_DEFAULT", "UNKNOWN"},
                    "availability_zones": [
                        az.get("zoneName")
                        for az in r.get("availabilityZones", [])
                        if az.get("zoneName") and az.get("state") == "available"
                    ],
                }
            )
        _REGIONS_CACHE[cache_key] = (time.monotonic(), [dict(item) for item in regions])
        return regions
    except Exception as exc:  # noqa: BLE001
        _raise_from_aws(exc)
        return []


def get_blueprints(access_key_id: str, secret_access_key: str, region: str) -> list[dict[str, Any]]:
    try:
        client = make_client(access_key_id, secret_access_key, region)
        items: list[dict[str, Any]] = []
        page_token = None
        while True:
            kwargs = {}
            if page_token:
                kwargs["pageToken"] = page_token
            resp = client.get_blueprints(**kwargs)
            for b in resp.get("blueprints", []):
                blueprint_id = b.get("blueprintId") or ""
                version = b.get("version") or ""
                # 部分蓝图 version 为空时，从 id 中兜底解析，如 ubuntu_22_04 / debian_12
                if not version and blueprint_id:
                    # 常见形态: name_major_minor 或 name_major
                    parts = blueprint_id.replace("-", "_").split("_")
                    ver_parts = [p for p in parts[1:] if p.isdigit() or (p.replace(".", "", 1).isdigit())]
                    if ver_parts:
                        version = ".".join(ver_parts)
                items.append(
                    {
                        "blueprint_id": blueprint_id,
                        "name": b.get("name") or blueprint_id,
                        "group": b.get("group"),
                        "type": b.get("type"),
                        "platform": b.get("platform"),
                        "version": version or None,
                        "is_active": bool(b.get("isActive", True)),
                    }
                )
            page_token = resp.get("nextPageToken")
            if not page_token:
                break
        return items
    except Exception as exc:  # noqa: BLE001
        _raise_from_aws(exc)
        return []


def get_bundles(access_key_id: str, secret_access_key: str, region: str) -> list[dict[str, Any]]:
    try:
        client = make_client(access_key_id, secret_access_key, region)
        items: list[dict[str, Any]] = []
        page_token = None
        while True:
            kwargs = {}
            if page_token:
                kwargs["pageToken"] = page_token
            resp = client.get_bundles(**kwargs)
            for b in resp.get("bundles", []):
                items.append(
                    {
                        "bundle_id": b.get("bundleId"),
                        "name": b.get("name") or b.get("bundleId"),
                        "price": b.get("price"),
                        "cpu_count": b.get("cpuCount"),
                        "ram_size_in_gb": b.get("ramSizeInGb"),
                        "disk_size_in_gb": b.get("diskSizeInGb"),
                        "transfer_per_month_in_gb": b.get("transferPerMonthInGb"),
                        "power": b.get("power"),
                        "is_active": bool(b.get("isActive", True)),
                        "supported_platforms": b.get("supportedPlatforms") or [],
                    }
                )
            page_token = resp.get("nextPageToken")
            if not page_token:
                break
        return items
    except Exception as exc:  # noqa: BLE001
        _raise_from_aws(exc)
        return []


def _paginate_instances(client) -> list[dict[str, Any]]:
    items: list[dict[str, Any]] = []
    page_token = None
    while True:
        kwargs = {}
        if page_token:
            kwargs["pageToken"] = page_token
        resp = client.get_instances(**kwargs)
        items.extend(resp.get("instances", []))
        page_token = resp.get("nextPageToken")
        if not page_token:
            break
    return items


def _paginate_static_ips(client) -> list[dict[str, Any]]:
    items: list[dict[str, Any]] = []
    page_token = None
    while True:
        kwargs = {}
        if page_token:
            kwargs["pageToken"] = page_token
        resp = client.get_static_ips(**kwargs)
        items.extend(resp.get("staticIps", []))
        page_token = resp.get("nextPageToken")
        if not page_token:
            break
    return items


def list_instances_in_region(
    access_key_id: str, secret_access_key: str, region: str, *, include_static_ips: bool = True
) -> list[dict[str, Any]]:
    try:
        client = make_client(access_key_id, secret_access_key, region)
        instances = _paginate_instances(client)
        static_ips = _paginate_static_ips(client) if (include_static_ips and instances) else []
        attached_map: dict[str, dict[str, Any]] = {}
        for sip in static_ips:
            if sip.get("isAttached") and sip.get("attachedTo"):
                attached_map[sip["attachedTo"]] = sip

        result = []
        for inst in instances:
            name = inst.get("name") or ""
            sip = attached_map.get(name)
            state = (inst.get("state") or {}).get("name") or "unknown"
            loc = inst.get("location") or {}
            created = inst.get("createdAt")
            if isinstance(created, datetime) and created.tzinfo is None:
                created = created.replace(tzinfo=timezone.utc)
            result.append(
                {
                    "arn": inst.get("arn"),
                    "name": name,
                    "region": loc.get("regionName") or region,
                    "availability_zone": loc.get("availabilityZone"),
                    "state": state,
                    "public_ip": inst.get("publicIpAddress"),
                    "private_ip": inst.get("privateIpAddress"),
                    "username": inst.get("username"),
                    "ssh_key_name": inst.get("sshKeyName"),
                    "blueprint_id": inst.get("blueprintId"),
                    "blueprint_name": inst.get("blueprintName"),
                    "bundle_id": inst.get("bundleId"),
                    "is_static_ip": bool(inst.get("isStaticIp") or sip),
                    "static_ip_name": sip.get("name") if sip else None,
                    "created_at": created,
                    "tags": inst.get("tags") or [],
                }
            )
        return result
    except Exception as exc:  # noqa: BLE001
        _raise_from_aws(exc)
        return []


def get_instance(
    access_key_id: str, secret_access_key: str, region: str, name: str, *,
    include_static_ips: bool = True, expected_arn: str | None = None,
) -> dict[str, Any]:
    try:
        client = make_client(access_key_id, secret_access_key, region)
        inst = _get_instance_resource(client, name, expected_arn)
        static_ips = _paginate_static_ips(client) if include_static_ips else []
        sip = next(
            (s for s in static_ips if s.get("isAttached") and s.get("attachedTo") == name),
            None,
        )
        state = (inst.get("state") or {}).get("name") or "unknown"
        loc = inst.get("location") or {}
        created = inst.get("createdAt")
        if isinstance(created, datetime) and created.tzinfo is None:
            created = created.replace(tzinfo=timezone.utc)
        return {
            "arn": inst.get("arn"),
            "name": inst.get("name") or name,
            "region": loc.get("regionName") or region,
            "availability_zone": loc.get("availabilityZone"),
            "state": state,
            "public_ip": inst.get("publicIpAddress"),
            "private_ip": inst.get("privateIpAddress"),
            "username": inst.get("username"),
            "ssh_key_name": inst.get("sshKeyName"),
            "blueprint_id": inst.get("blueprintId"),
            "blueprint_name": inst.get("blueprintName"),
            "bundle_id": inst.get("bundleId"),
            "is_static_ip": bool(inst.get("isStaticIp") or sip),
            "static_ip_name": sip.get("name") if sip else None,
            "created_at": created,
            "tags": inst.get("tags") or [],
        }
    except Exception as exc:  # noqa: BLE001
        _raise_from_aws(exc)
        return {}


def _get_instance_resource(client, name: str, expected_arn: str | None = None) -> dict[str, Any]:
    instance = _call_with_throttle_retry(client.get_instance, instanceName=name).get("instance")
    if not instance:
        raise LightsailError("实例不存在", code="NotFoundException")
    if expected_arn is not None and instance.get("arn") != expected_arn:
        raise LightsailError("实例身份已变化，请刷新后重试", code="InstanceIdentityChanged")
    return instance


def ensure_instance_exists(
    access_key_id: str, secret_access_key: str, region: str, name: str, expected_arn: str | None = None
) -> str:
    try:
        client = make_client(access_key_id, secret_access_key, region)
        arn = _get_instance_resource(client, name, expected_arn).get("arn")
        if not arn:
            raise LightsailError("无法确认实例身份", code="InstanceIdentityUnknown")
        return arn
    except LightsailError:
        raise
    except Exception as exc:  # noqa: BLE001
        _raise_from_aws(exc)


def tag_instance(
    access_key_id: str,
    secret_access_key: str,
    region: str,
    name: str,
    tags: list[dict[str, str]],
    expected_arn: str | None = None,
) -> None:
    try:
        client = make_client(access_key_id, secret_access_key, region)
        instance = _get_instance_resource(client, name, expected_arn)
        tag_keys = {tag["key"] for tag in tags}
        tag_keys.update(
            tag["key"] for tag in (instance.get("tags") or [])
            if tag.get("key") and not tag["key"].lower().startswith("aws:")
        )
        if len(tag_keys) > 50:
            raise LightsailError("每台实例最多 50 个标签，请先移除不再使用的标签")
        request: dict[str, Any] = {"resourceName": name, "tags": tags}
        if instance.get("arn"):
            request["resourceArn"] = instance["arn"]
        response = _call_with_throttle_retry(client.tag_resource, **request)
        _raise_for_failed_operations(response)
    except LightsailError:
        raise
    except Exception as exc:  # noqa: BLE001
        _raise_from_aws(exc)


def get_default_key_pair_pem(
    access_key_id: str, secret_access_key: str, region: str
) -> str | None:
    """获取指定区域 Lightsail 默认 SSH 私钥（PEM 文本）。"""
    try:
        client = make_client(access_key_id, secret_access_key, region)
        resp = client.download_default_key_pair()
        return resp.get("privateKeyBase64") or None
    except Exception as exc:  # noqa: BLE001
        logger.warning("获取区域 %s 默认 SSH 私钥失败: %s", region, exc)
        return None


def _is_windows_platform(platform: str | None, blueprint_id: str | None = None) -> bool:
    p = (platform or "").strip().upper()
    if p in {"WINDOWS", "WIN", "WINDOWS_SERVER"}:
        return True
    if p in {"LINUX", "LINUX_UNIX", "UNIX"}:
        return False
    bp = (blueprint_id or "").lower()
    return "windows" in bp or bp.startswith("win_")


def _validate_instance_password(password: str, *, windows: bool) -> None:
    if not password or len(password) < 8 or len(password) > 64:
        raise LightsailError("自定义密码长度需为 8-64 位", code="InvalidPassword")
    if password != password.strip() or re.search(r"[\x00-\x1f\x7f]", password):
        raise LightsailError("自定义密码不能包含首尾空格或控制字符", code="InvalidPassword")
    if windows and any(ch in password for ch in ['"', "'", "`"]):
        raise LightsailError("Windows 密码请勿包含引号或反引号", code="InvalidPassword")


def build_password_user_data(
    password: str | None,
    platform: str | None = None,
    blueprint_id: str | None = None,
    enable_ssh_password_auth: bool = True,
) -> str:
    """生成创建实例时注入的 userData，用于设置自定义登录密码及可选开启 SSH 密码登录。"""
    windows = _is_windows_platform(platform, blueprint_id)
    if password:
        _validate_instance_password(password, windows=windows)
    if windows:
        if not password:
            return ""
        # Lightsail Windows userData 为 PowerShell；单引号字符串内把 ' 变成 ''
        escaped = password.replace("'", "''")
        return (
            f"net user Administrator '{escaped}'\n"
            "try {\n"
            "  $u = Get-LocalUser -Name 'Administrator' -ErrorAction SilentlyContinue\n"
            "  if ($u -and -not $u.Enabled) { Enable-LocalUser -Name 'Administrator' }\n"
            "} catch {}\n"
        )

    lines = ["#!/bin/bash", "set +e"]
    if password:
        b64 = base64.b64encode(password.encode("utf-8")).decode("ascii")
        lines.extend(
            [
                f"PASS=$(printf '%s' '{b64}' | base64 -d 2>/dev/null || echo '{b64}' | base64 -d)",
                'if [ -n "$PASS" ]; then',
                "  for u in ubuntu admin debian ec2-user bitnami centos rocky almalinux fedora; do",
                '    if id "$u" >/dev/null 2>&1; then',
                '      echo "$u:$PASS" | chpasswd',
                "    fi",
                "  done",
                '  echo "root:$PASS" | chpasswd',
                "fi",
            ]
        )
    if enable_ssh_password_auth:
        lines.extend(
            [
                "if [ -d /etc/ssh/sshd_config.d ]; then",
                "  sed -i 's/^#\\?PasswordAuthentication.*/PasswordAuthentication yes/' /etc/ssh/sshd_config.d/*.conf 2>/dev/null || true",
                "  sed -i 's/^#\\?PermitRootLogin.*/PermitRootLogin yes/' /etc/ssh/sshd_config.d/*.conf 2>/dev/null || true",
                "  cat > /etc/ssh/sshd_config.d/00-custom-password-auth.conf <<'EOF'",
                "PasswordAuthentication yes",
                "PermitRootLogin yes",
                "KbdInteractiveAuthentication yes",
                "EOF",
                "fi",
                "if [ -f /etc/ssh/sshd_config ]; then",
                "  sed -i 's/^#\\?PasswordAuthentication.*/PasswordAuthentication yes/' /etc/ssh/sshd_config",
                "  sed -i 's/^#\\?PermitRootLogin.*/PermitRootLogin yes/' /etc/ssh/sshd_config",
                "  sed -i 's/^#\\?ChallengeResponseAuthentication.*/ChallengeResponseAuthentication yes/' /etc/ssh/sshd_config",
                "  sed -i 's/^#\\?KbdInteractiveAuthentication.*/KbdInteractiveAuthentication yes/' /etc/ssh/sshd_config",
                "fi",
                "systemctl restart sshd 2>/dev/null || systemctl restart ssh 2>/dev/null || service ssh restart 2>/dev/null || service sshd restart 2>/dev/null || true",
            ]
        )
    return "\n".join(lines) + "\n"


def open_all_instance_ports(client, instance_name: str) -> None:
    """
    将实例公网防火墙设为：
    - 所有协议 / 0-65535 / 任意 IPv4 + IPv6
    - 保留 Lightsail 浏览器 SSH(22) 与浏览器 RDP(3389)
    """
    port_infos = [
        {
            "fromPort": 0,
            "toPort": 65535,
            "protocol": "all",
            "cidrs": ["0.0.0.0/0"],
            "ipv6Cidrs": ["::/0"],
        },
        {
            "fromPort": 22,
            "toPort": 22,
            "protocol": "tcp",
            "cidrListAliases": ["lightsail-connect"],
        },
        {
            "fromPort": 3389,
            "toPort": 3389,
            "protocol": "tcp",
            "cidrListAliases": ["lightsail-connect"],
        },
    ]
    try:
        response = _submit_mutation(
            client.put_instance_public_ports, portInfos=port_infos, instanceName=instance_name
        )
    except ClientError:
        # 部分账号/镜像对 lightsail-connect 条目敏感时，降级为仅全端口开放
        response = _submit_mutation(
            client.put_instance_public_ports,
            portInfos=[
                {
                    "fromPort": 0,
                    "toPort": 65535,
                    "protocol": "all",
                    "cidrs": ["0.0.0.0/0"],
                    "ipv6Cidrs": ["::/0"],
                }
            ],
            instanceName=instance_name,
        )
    _wait_for_operations(client, response)


_THROTTLE_ERROR_CODES = {
    "Throttling",
    "ThrottlingException",
    "TooManyRequestsException",
    "RequestLimitExceeded",
}


def _call_with_throttle_retry(fn, *args, max_retries: int = 4, **kwargs):
    for attempt in range(max_retries + 1):
        try:
            return fn(*args, **kwargs)
        except ClientError as exc:
            code = exc.response.get("Error", {}).get("Code", "")
            if code in _THROTTLE_ERROR_CODES and attempt < max_retries:
                time.sleep(min(8.0, 1.0 * (2**attempt)))
                continue
            raise


def _raise_for_failed_operations(response: dict[str, Any]) -> None:
    for operation in _returned_operations(response):
        if operation.get("status") == "Failed":
            message = operation.get("errorDetails") or operation.get("errorCode") or "AWS 操作失败"
            raise LightsailError(message, code=operation.get("errorCode"))


def _returned_operations(response: dict[str, Any]) -> list[dict[str, Any]]:
    if response.get("operation"):
        return [response["operation"]]
    return response.get("operations") or []


def _submit_mutation(fn, *args, **kwargs) -> dict[str, Any]:
    try:
        return _call_with_throttle_retry(fn, *args, **kwargs)
    except ClientError as exc:
        status = exc.response.get("ResponseMetadata", {}).get("HTTPStatusCode", 0)
        code = exc.response.get("Error", {}).get("Code", "")
        if status >= 500 or code in {"RequestTimeout", "RequestTimeoutException"}:
            raise LightsailOperationPending() from exc
        raise
    except BotoCoreError as exc:
        raise LightsailOperationPending() from exc


def _wait_for_operations(client, response: dict[str, Any], timeout: int = 25) -> None:
    operations = _returned_operations(response)
    if not operations:
        raise LightsailOperationPending()
    deadline = time.monotonic() + timeout
    while True:
        _raise_for_failed_operations({"operations": operations})
        pending = [
            operation for operation in operations
            if operation.get("status") not in {"Completed", "Succeeded"}
            or operation.get("isTerminal") is False
        ]
        if not pending:
            return
        if time.monotonic() >= deadline or any(not operation.get("id") for operation in pending):
            raise LightsailOperationPending()
        try:
            operations = [
                client.get_operation(operationId=operation["id"]).get("operation") or operation
                for operation in pending
            ]
        except (ClientError, BotoCoreError) as exc:
            raise LightsailOperationPending() from exc
        if any(
            operation.get("status") not in {"Succeeded", "Completed", "Failed"}
            or operation.get("isTerminal") is False
            for operation in operations
        ):
            time.sleep(1)


def _get_static_ip(client, name: str) -> dict[str, Any] | None:
    try:
        return client.get_static_ip(staticIpName=name).get("staticIp") or None
    except ClientError as exc:
        if exc.response.get("Error", {}).get("Code") == "NotFoundException":
            return None
        raise


def _allocate_static_ip(client) -> dict[str, Any]:
    name = f"ls-ip-{uuid4().hex}"
    try:
        response = _submit_mutation(client.allocate_static_ip, staticIpName=name)
        _wait_for_operations(client, response)
    except LightsailOperationPending as exc:
        raise LightsailOperationPending(f"静态 IP {name} 分配结果待确认，请到 AWS 控制台检查") from exc
    try:
        allocation = _get_static_ip(client, name)
    except (ClientError, BotoCoreError) as exc:
        raise LightsailOperationPending(f"无法确认静态 IP {name} 的状态，请到 AWS 控制台检查") from exc
    if not allocation or not allocation.get("arn") or allocation.get("isAttached"):
        raise LightsailOperationPending(f"无法确认静态 IP {name} 的状态，请到 AWS 控制台检查")
    return {**allocation, "name": name}


def _attach_static_ip(client, allocation: dict[str, Any], name: str, instance_arn: str) -> dict[str, Any]:
    _get_instance_resource(client, name, instance_arn)
    ip_name = allocation["name"]
    current = _get_static_ip(client, ip_name)
    if not current or current.get("arn") != allocation.get("arn") or current.get("isAttached"):
        raise LightsailError(f"静态 IP {ip_name} 的关联已变化")
    response = _submit_mutation(client.attach_static_ip, staticIpName=ip_name, instanceName=name)
    _wait_for_operations(client, response)
    try:
        current = _get_static_ip(client, ip_name)
        _get_instance_resource(client, name, instance_arn)
    except (ClientError, BotoCoreError, LightsailError) as exc:
        raise LightsailOperationPending(f"静态 IP {ip_name} 绑定结果待确认") from exc
    if (
        not current
        or current.get("arn") != allocation.get("arn")
        or not current.get("isAttached")
        or current.get("attachedTo") != name
    ):
        raise LightsailOperationPending(f"静态 IP {ip_name} 绑定结果待确认")
    return current


def _release_unattached_ip(client, allocation: dict[str, Any]) -> bool:
    name = allocation["name"]
    try:
        current = _get_static_ip(client, name)
        if current is None or (allocation.get("arn") and allocation["arn"] != current.get("arn")):
            return True
        if not allocation.get("arn") or current.get("isAttached") or current.get("attachedTo"):
            return False
        response = _submit_mutation(client.release_static_ip, staticIpName=name)
        _wait_for_operations(client, response)
        return True
    except (ClientError, BotoCoreError, LightsailError):
        logger.warning("无法确认已释放静态 IP %s", name)
        return False


def create_instance(
    access_key_id: str,
    secret_access_key: str,
    region: str,
    instance_name: str,
    blueprint_id: str,
    bundle_id: str,
    availability_zone: str | None = None,
    allocate_static_ip: bool = True,
    password: str | None = None,
    platform: str | None = None,
    open_all_ports: bool = False,
    enable_ssh_password_auth: bool = False,
    tags: list[dict[str, str]] | None = None,
    on_created: Callable[[dict[str, Any]], None] | None = None,
) -> dict[str, Any]:
    try:
        client = make_client(access_key_id, secret_access_key, region)
        az = availability_zone
        if not az:
            regions = get_regions(access_key_id, secret_access_key)
            match = next((r for r in regions if r["name"] == region), None)
            azs = (match or {}).get("availability_zones") or []
            az = azs[0] if azs else f"{region}a"

        create_kwargs: dict[str, Any] = {
            "instanceNames": [instance_name],
            "availabilityZone": az,
            "blueprintId": blueprint_id,
            "bundleId": bundle_id,
        }
        if tags:
            create_kwargs["tags"] = tags
        if password or (enable_ssh_password_auth and not _is_windows_platform(platform, blueprint_id)):
            ud = build_password_user_data(
                password,
                platform=platform,
                blueprint_id=blueprint_id,
                enable_ssh_password_auth=enable_ssh_password_auth,
            )
            if ud:
                create_kwargs["userData"] = ud

        response = _submit_mutation(client.create_instances, **create_kwargs)
        _wait_for_operations(client, response)
        instance = _wait_for_created_instance(client, instance_name)
        instance_arn = instance["arn"]
        if on_created is not None:
            on_created(instance)
        ready = (instance.get("state") or {}).get("name") in {"running", "stopped"}

        firewall_opened = False
        firewall_error: str | None = None
        if open_all_ports and ready:
            try:
                _get_instance_resource(client, instance_name, instance_arn)
                open_all_instance_ports(client, instance_name)
                firewall_opened = True
            except (ClientError, BotoCoreError, LightsailError):
                firewall_error = "防火墙配置结果待确认"

        static_ip_name = None
        static_ip_error: str | None = None
        public_ip = instance.get("publicIpAddress")
        if allocate_static_ip and ready:
            allocation = None
            try:
                allocation = _allocate_static_ip(client)
                attached = _attach_static_ip(client, allocation, instance_name, instance_arn)
                static_ip_name = allocation["name"]
                public_ip = attached.get("ipAddress") or public_ip
            except LightsailOperationPending as exc:
                static_ip_error = exc.message
            except (ClientError, BotoCoreError, LightsailError):
                static_ip_error = "静态 IP 配置失败"
                if allocation and not _release_unattached_ip(client, allocation):
                    static_ip_error += f"，请检查静态 IP {allocation['name']}"

        parts = ["实例创建成功" if ready else "实例创建中，可在实例列表查看进度"]
        if not ready and (open_all_ports or allocate_static_ip):
            parts.append("附加网络配置未执行")
        if firewall_opened:
            parts.append("已开放全部防火墙端口(0-65535)")
        elif open_all_ports and firewall_error:
            parts.append(firewall_error)
        if static_ip_name:
            parts.append("已绑定静态 IP")
        elif allocate_static_ip and static_ip_error:
            parts.append(static_ip_error)
        if password:
            parts.append("已注入自定义密码（首次启动后生效）")

        return {
            "arn": instance_arn,
            "name": instance_name,
            "region": region,
            "public_ip": public_ip,
            "static_ip_name": static_ip_name,
            "message": "，".join(parts),
            "ready": ready,
        }
    except LightsailError:
        raise
    except Exception as exc:  # noqa: BLE001
        _raise_from_aws(exc)
        return {}


def _wait_for_created_instance(client, name: str, timeout: int = 45) -> dict[str, Any]:
    deadline = time.monotonic() + timeout
    last: dict[str, Any] = {}
    while True:
        try:
            last = _get_instance_resource(client, name)
        except (ClientError, BotoCoreError, LightsailError) as exc:
            if not _is_not_found(exc):
                raise LightsailOperationPending("AWS 已提交创建，请在实例列表核对结果") from exc
        if last.get("arn") and (last.get("state") or {}).get("name") in {"running", "stopped"}:
            return last
        if time.monotonic() >= deadline:
            if last.get("arn") and (last.get("state") or {}).get("name") == "pending":
                return last
            raise LightsailOperationPending("AWS 已提交创建，请在实例列表核对结果")
        time.sleep(2)


def _is_not_found(exc: Exception) -> bool:
    if isinstance(exc, LightsailError):
        return exc.code == "NotFoundException"
    if isinstance(exc, ClientError):
        return exc.response.get("Error", {}).get("Code") == "NotFoundException"
    return False


def start_instance(
    access_key_id: str, secret_access_key: str, region: str, name: str, *, expected_arn: str | None = None
) -> None:
    _submit_power_action(access_key_id, secret_access_key, region, name, "start_instance", expected_arn)


def stop_instance(
    access_key_id: str, secret_access_key: str, region: str, name: str, *, expected_arn: str | None = None
) -> None:
    _submit_power_action(access_key_id, secret_access_key, region, name, "stop_instance", expected_arn)


def reboot_instance(
    access_key_id: str, secret_access_key: str, region: str, name: str, *, expected_arn: str | None = None
) -> None:
    _submit_power_action(access_key_id, secret_access_key, region, name, "reboot_instance", expected_arn)


def _submit_power_action(
    access_key_id: str, secret_access_key: str, region: str, name: str, action: str, expected_arn: str | None
) -> None:
    try:
        client = make_client(access_key_id, secret_access_key, region)
        if expected_arn is not None:
            _get_instance_resource(client, name, expected_arn)
        response = _submit_mutation(getattr(client, action), instanceName=name)
        _raise_for_failed_operations(response)
        if not _returned_operations(response):
            raise LightsailOperationPending()
    except Exception as exc:  # noqa: BLE001
        _raise_from_aws(exc)


def _restore_static_ip(client, allocation: dict[str, Any], name: str, instance_arn: str) -> bool:
    try:
        _get_instance_resource(client, name, instance_arn)
        current = _get_static_ip(client, allocation["name"])
        if not current or current.get("arn") != allocation["arn"]:
            return False
        if current.get("isAttached"):
            return current.get("attachedTo") == name
        _attach_static_ip(client, allocation, name, instance_arn)
        return True
    except (ClientError, BotoCoreError, LightsailError):
        return False


def change_static_ip(
    access_key_id: str, secret_access_key: str, region: str, name: str, *, expected_arn: str | None = None
) -> dict[str, Any]:
    """分配并验证新静态 IP 后才释放旧地址。"""
    try:
        client = make_client(access_key_id, secret_access_key, region)
        instance = _get_instance_resource(client, name, expected_arn)
        instance_arn = instance.get("arn")
        if not instance_arn:
            raise LightsailError("无法确认实例身份", code="InstanceIdentityUnknown")
        if (instance.get("state") or {}).get("name") not in {"running", "stopped"}:
            raise LightsailError("实例当前状态不能更换 IP")

        old_ip = instance.get("publicIpAddress")
        old = next(
            (ip for ip in _paginate_static_ips(client) if ip.get("isAttached") and ip.get("attachedTo") == name),
            None,
        )
        if (instance.get("isStaticIp") and not old) or (old and (not old.get("arn") or not old.get("name"))):
            raise LightsailError("无法确认当前静态 IP 的身份")

        try:
            new = _allocate_static_ip(client)
        except ClientError as exc:
            code = exc.response.get("Error", {}).get("Code", "")
            if "LimitExceeded" in code:
                raise LightsailError("静态 IP 配额不足，原地址已保留", code=code) from exc
            raise

        detach_requested = False
        try:
            _get_instance_resource(client, name, instance_arn)
            if old:
                old_current = _get_static_ip(client, old["name"])
                if (
                    not old_current
                    or old_current.get("arn") != old["arn"]
                    or not old_current.get("isAttached")
                    or old_current.get("attachedTo") != name
                ):
                    raise LightsailError("旧静态 IP 的关联已变化，请刷新")
                _get_instance_resource(client, name, instance_arn)
                detach_requested = True
                response = _submit_mutation(client.detach_static_ip, staticIpName=old["name"])
                _wait_for_operations(client, response)
        except LightsailOperationPending as exc:
            released = _release_unattached_ip(client, new)
            message = f"旧静态 IP {old['name']} 已保留，解绑结果待确认"
            if not released:
                message += f"，请检查新分配的地址 {new['name']}"
            raise LightsailOperationPending(message) from exc
        except (ClientError, BotoCoreError, LightsailError) as exc:
            restored = _restore_static_ip(client, old, name, instance_arn) if detach_requested else True
            released = _release_unattached_ip(client, new)
            if restored and released:
                raise
            message = "更换 IP 未完成"
            if not restored:
                message += f"，旧地址 {old['name']} 已保留，请到 AWS 控制台检查关联"
            if not released:
                message += f"，请检查新分配的地址 {new['name']}"
            raise LightsailOperationPending(message) from exc

        try:
            attached = _attach_static_ip(client, new, name, instance_arn)
        except LightsailOperationPending as exc:
            reserved = f"，旧地址 {old['name']} 已保留" if old else ""
            raise LightsailOperationPending(
                f"新静态 IP {new['name']} 绑定结果待确认{reserved}，请到 AWS 控制台核对"
            ) from exc
        except (ClientError, BotoCoreError, LightsailError) as exc:
            restored = _restore_static_ip(client, old, name, instance_arn) if old else False
            released = _release_unattached_ip(client, new)
            message = "新静态 IP 绑定失败"
            if old:
                message += "，已恢复旧地址" if restored else f"，旧地址 {old['name']} 已保留，请到 AWS 控制台恢复关联"
            if not released:
                message += f"，请检查新分配的地址 {new['name']}"
            raise LightsailError(message) from exc

        warning = None
        if old and not _release_unattached_ip(client, old):
            warning = f"新地址已绑定，旧静态 IP {old['name']} 未确认释放，请到 AWS 控制台检查"
        return {
            "instance_name": name,
            "region": region,
            "old_ip": old_ip,
            "new_ip": attached.get("ipAddress") or new.get("ipAddress"),
            "static_ip_name": new["name"],
            "message": "已绑定新静态 IP",
            "warning": warning,
        }
    except Exception as exc:  # noqa: BLE001
        _raise_from_aws(exc)
        return {}


def _wait_for_instance_removal(client, name: str, instance_arn: str, timeout: int = 10) -> None:
    deadline = time.monotonic() + timeout
    while True:
        try:
            current = _get_instance_resource(client, name)
        except (ClientError, BotoCoreError, LightsailError) as exc:
            if _is_not_found(exc):
                return
            raise LightsailOperationPending("AWS 已受理删除，实例状态待确认") from exc
        if current.get("arn") and current["arn"] != instance_arn:
            return
        if time.monotonic() >= deadline:
            raise LightsailOperationPending("AWS 已受理删除，实例状态待确认")
        time.sleep(1)


def delete_instance_and_static_ips(
    access_key_id: str, secret_access_key: str, region: str, name: str, *, expected_arn: str | None = None
) -> dict[str, Any]:
    """核实实例已删除后，才清理已解除关联的原静态 IP。"""
    try:
        client = make_client(access_key_id, secret_access_key, region)
        instance = _get_instance_resource(client, name, expected_arn)
        instance_arn = instance.get("arn")
        if not instance_arn:
            raise LightsailError("无法确认实例身份", code="InstanceIdentityUnknown")
        related = [
            ip for ip in _paginate_static_ips(client)
            if ip.get("name") and ip.get("isAttached") and ip.get("attachedTo") == name
        ]
        _get_instance_resource(client, name, instance_arn)
        response = _submit_mutation(client.delete_instance, instanceName=name, forceDeleteAddOns=False)
        _wait_for_operations(client, response)
        _wait_for_instance_removal(client, name, instance_arn)

        released: list[str] = []
        unresolved: list[str] = []
        for allocation in related:
            if _release_unattached_ip(client, allocation):
                released.append(allocation["name"])
            else:
                unresolved.append(allocation["name"])

        message = "实例已删除"
        if released:
            message += f"，已清理原静态 IP：{', '.join(released)}"
        warning = (
            f"静态 IP 清理未确认，请在 AWS 控制台检查：{', '.join(unresolved)}"
            if unresolved else None
        )
        return {
            "name": name,
            "region": region,
            "released_static_ips": released,
            "message": message,
            "warning": warning,
        }
    except Exception as exc:  # noqa: BLE001
        _raise_from_aws(exc)
        return {}


def get_metric_sum_bytes(
    access_key_id: str,
    secret_access_key: str,
    region: str,
    name: str,
    metric_name: str,
    start: datetime,
    end: datetime,
    period: int = 86400,
) -> int:
    try:
        client = make_client(access_key_id, secret_access_key, region)
        resp = client.get_instance_metric_data(
            instanceName=name,
            metricName=metric_name,
            period=period,
            startTime=start,
            endTime=end,
            unit="Bytes",
            statistics=["Sum"],
        )
        total = 0.0
        baseline = start if start.tzinfo else start.replace(tzinfo=timezone.utc)
        for dp in resp.get("metricData", []) or []:
            timestamp = dp.get("timestamp")
            if isinstance(timestamp, datetime):
                observed = timestamp if timestamp.tzinfo else timestamp.replace(tzinfo=timezone.utc)
                if observed < baseline:
                    continue
            if dp.get("sum") is not None:
                total += float(dp["sum"])
        return int(total)
    except Exception as exc:  # noqa: BLE001
        _raise_from_aws(exc)
        return 0


def get_metric_series(
    access_key_id: str,
    secret_access_key: str,
    region: str,
    name: str,
    start: datetime,
    end: datetime,
    period: int,
) -> list[dict[str, Any]]:
    try:
        client = make_client(access_key_id, secret_access_key, region)

        def fetch(metric: str) -> dict[datetime, float]:
            resp = client.get_instance_metric_data(
                instanceName=name,
                metricName=metric,
                period=period,
                startTime=start,
                endTime=end,
                unit="Bytes",
                statistics=["Sum"],
            )
            out: dict[datetime, float] = {}
            for dp in resp.get("metricData", []) or []:
                ts = dp.get("timestamp")
                if ts is None:
                    continue
                if isinstance(ts, datetime) and ts.tzinfo is None:
                    ts = ts.replace(tzinfo=timezone.utc)
                out[ts] = float(dp.get("sum") or 0)
            return out

        inn = fetch("NetworkIn")
        outt = fetch("NetworkOut")
        keys = sorted(set(inn) | set(outt))
        return [
            {
                "timestamp": k,
                "network_in_bytes": inn.get(k, 0.0),
                "network_out_bytes": outt.get(k, 0.0),
            }
            for k in keys
        ]
    except Exception as exc:  # noqa: BLE001
        _raise_from_aws(exc)
        return []
