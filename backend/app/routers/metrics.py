from __future__ import annotations

import asyncio
from datetime import datetime, timedelta, timezone

from fastapi import APIRouter, Depends, HTTPException, Query
from sqlalchemy.orm import Session

from app.database import get_db
from app.deps import get_current_user
from app.models import User
from app.schemas import MetricPoint, MetricsSeries, TrafficSummary
from app.services import lightsail as ls
from app.services.collector import TrafficSyncInProgress, sync_user_traffic
from app.services.traffic import (
    NoCredentialsError,
    build_traffic_summary,
    get_credential,
    get_user_aws_keys_and_cred,
)

router = APIRouter(tags=["metrics"])


def _keys(user: User, credential_id: int | None = None):
    try:
        return get_user_aws_keys_and_cred(user, credential_id)
    except NoCredentialsError as exc:
        raise HTTPException(status_code=400, detail=str(exc)) from exc
    except RuntimeError as exc:
        raise HTTPException(status_code=400, detail=str(exc)) from exc


@router.get("/traffic/summary", response_model=TrafficSummary)
def traffic_summary(
    credential_id: int | None = Query(None),
    user: User = Depends(get_current_user),
    db: Session = Depends(get_db),
) -> TrafficSummary:
    if credential_id is not None:
        try:
            get_credential(user, credential_id)
        except NoCredentialsError as exc:
            raise HTTPException(status_code=404, detail=str(exc)) from exc
    data = build_traffic_summary(db, user, credential_id)
    return TrafficSummary(**data)


@router.post("/traffic/sync")
async def traffic_sync(
    credential_id: int | None = Query(None),
    user: User = Depends(get_current_user),
    db: Session = Depends(get_db),
) -> dict:
    try:
        result = await asyncio.to_thread(sync_user_traffic, db, user, credential_id)
    except NoCredentialsError as exc:
        raise HTTPException(status_code=404, detail=str(exc)) from exc
    except TrafficSyncInProgress as exc:
        raise HTTPException(status_code=409, detail=str(exc)) from exc
    message = f"已更新 {result.updated} 条流量记录"
    if result.errors:
        message += f"，{len(result.errors)} 项未完成"
    return {"message": message, "count": result.updated, "errors": result.errors[:8]}


@router.get("/metrics/{region}/{name}", response_model=MetricsSeries)
async def metrics(
    region: str,
    name: str,
    period: str = Query("day", pattern="^(day|week|month)$"),
    credential_id: int | None = Query(None),
    instance_arn: str | None = Query(None, min_length=1, max_length=255),
    user: User = Depends(get_current_user),
) -> MetricsSeries:
    ak, sk, _cred = _keys(user, credential_id)
    now = datetime.now(timezone.utc)
    if period == "day":
        start = now - timedelta(hours=24)
        p = 3600
    elif period == "week":
        start = now - timedelta(days=7)
        p = 3600 * 6
    else:
        start = now - timedelta(days=30)
        p = 86400
    try:
        instance = await asyncio.to_thread(
            ls.get_instance, ak, sk, region, name, include_static_ips=False, expected_arn=instance_arn
        )
        arn = instance.get("arn")
        if not arn:
            raise ls.LightsailError("无法确认实例身份", code="InstanceIdentityUnknown")
        created = instance.get("created_at")
        if created is not None:
            start = max(created, start)
        points = []
        if start < now:
            points = await asyncio.to_thread(ls.get_metric_series, ak, sk, region, name, start, now, p)
            await asyncio.to_thread(ls.ensure_instance_exists, ak, sk, region, name, expected_arn=arn)
    except ls.LightsailError as exc:
        status = 409 if exc.code == "InstanceIdentityChanged" else 400
        raise HTTPException(status_code=status, detail=exc.message) from exc
    return MetricsSeries(
        region=region,
        name=name,
        period=period,
        points=[MetricPoint(**pt) for pt in points if pt["timestamp"] >= start],
    )
