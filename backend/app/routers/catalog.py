import asyncio

from fastapi import APIRouter, Depends, HTTPException, Query

from app.deps import get_current_user
from app.models import User
from app.schemas import BlueprintOut, BundleOut, MessageOut, RegionOut
from app.services import lightsail as ls
from app.services.traffic import NoCredentialsError, get_user_aws_keys_and_cred

router = APIRouter(prefix="/catalog", tags=["catalog"])


def _keys(user: User, credential_id: int | None = None):
    try:
        ak, sk, _ = get_user_aws_keys_and_cred(user, credential_id)
        return ak, sk
    except NoCredentialsError as exc:
        raise HTTPException(status_code=400, detail=str(exc)) from exc
    except RuntimeError as exc:
        raise HTTPException(status_code=400, detail=str(exc)) from exc


@router.get("/regions", response_model=list[RegionOut])
async def list_regions(
    credential_id: int | None = Query(None),
    include_disabled: bool = Query(False, description="是否包含未启用的 Opt-in 区域"),
    refresh: bool = Query(False, description="是否强制刷新区域启用状态缓存"),
    user: User = Depends(get_current_user),
) -> list[RegionOut]:
    ak, sk = _keys(user, credential_id)
    try:
        regions = await asyncio.to_thread(
            ls.get_regions, ak, sk, not include_disabled, refresh
        )
    except ls.LightsailError as exc:
        raise HTTPException(status_code=400, detail=exc.message)
    return [
        RegionOut(
            name=r["name"],
            display_name=r.get("display_name") or r["name"],
            continent_code=r.get("continent_code"),
            opt_in_status=r.get("opt_in_status") or "UNKNOWN",
            is_enabled=bool(r.get("is_enabled", True)),
            can_toggle=bool(r.get("can_toggle", False)),
        )
        for r in regions
    ]


@router.post("/regions/{region}/enable", response_model=MessageOut)
async def enable_region(
    region: str,
    credential_id: int | None = Query(None),
    user: User = Depends(get_current_user),
) -> MessageOut:
    ak, sk = _keys(user, credential_id)
    try:
        await asyncio.to_thread(ls.enable_region, ak, sk, region)
    except ls.LightsailError as exc:
        raise HTTPException(status_code=400, detail=exc.message)
    return MessageOut(message=f"已提交启用区域 {region}，AWS 后台生效通常需要几分钟")


@router.post("/regions/{region}/disable", response_model=MessageOut)
async def disable_region(
    region: str,
    credential_id: int | None = Query(None),
    user: User = Depends(get_current_user),
) -> MessageOut:
    ak, sk = _keys(user, credential_id)
    try:
        await asyncio.to_thread(ls.disable_region, ak, sk, region)
    except ls.LightsailError as exc:
        raise HTTPException(status_code=400, detail=exc.message)
    return MessageOut(message=f"已提交停用区域 {region}，AWS 后台生效通常需要几分钟")


@router.get("/bundles", response_model=list[BundleOut])
async def list_bundles(
    region: str = Query(...),
    credential_id: int | None = Query(None),
    user: User = Depends(get_current_user),
) -> list[BundleOut]:
    ak, sk = _keys(user, credential_id)
    try:
        items = await asyncio.to_thread(ls.get_bundles, ak, sk, region)
    except ls.LightsailError as exc:
        raise HTTPException(status_code=400, detail=exc.message)
    return [BundleOut(**b) for b in items if b.get("is_active", True)]


@router.get("/blueprints", response_model=list[BlueprintOut])
async def list_blueprints(
    region: str = Query(...),
    credential_id: int | None = Query(None),
    user: User = Depends(get_current_user),
) -> list[BlueprintOut]:
    ak, sk = _keys(user, credential_id)
    try:
        items = await asyncio.to_thread(ls.get_blueprints, ak, sk, region)
    except ls.LightsailError as exc:
        raise HTTPException(status_code=400, detail=exc.message)
    active = [b for b in items if b.get("is_active", True)]
    return [BlueprintOut(**b) for b in active]
