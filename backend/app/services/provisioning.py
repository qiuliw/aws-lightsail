from datetime import datetime
from typing import Literal

from pydantic import BaseModel, Field
from sqlalchemy import Boolean, DateTime, ForeignKey, Integer, JSON, String, UniqueConstraint
from sqlalchemy.orm import Mapped, mapped_column

from app.database import Base
from app.models import utcnow
from app.schemas import BatchCreateInstanceResponse


class InstanceCreateJob(Base):
    __tablename__ = "instance_create_jobs"
    __table_args__ = (UniqueConstraint("user_id", "request_id"),)

    id: Mapped[str] = mapped_column(String(32), primary_key=True)
    user_id: Mapped[int] = mapped_column(Integer, ForeignKey("users.id", ondelete="CASCADE"), index=True)
    credential_id: Mapped[int] = mapped_column(Integer)
    account_id: Mapped[str] = mapped_column(String(12))
    request_id: Mapped[str | None] = mapped_column(String(80), nullable=True)
    status: Mapped[str] = mapped_column(String(16))
    config: Mapped[dict] = mapped_column(JSON)
    items: Mapped[list[dict]] = mapped_column(JSON)
    needs_password: Mapped[bool] = mapped_column(Boolean)
    created_at: Mapped[datetime] = mapped_column(DateTime(timezone=True), default=utcnow)


class BatchJobResponse(BatchCreateInstanceResponse):
    job_id: str
    status: Literal["running", "completed", "interrupted"]
    needs_password: bool


class BatchJobRetryRequest(BaseModel):
    password: str | None = Field(default=None, min_length=8, max_length=64)


# One worker runs the scheduler and job queue. No cloud create request is replayed after a restart.
active_jobs: set[str] = set()


def job_response(job: InstanceCreateJob) -> BatchJobResponse:
    status = job.status
    interrupted = status == "running" and job.id not in active_jobs
    if interrupted:
        status = "interrupted"
    items = []
    for stored in job.items:
        item = dict(stored)
        if item["status"] == "running":
            if interrupted:
                item.update(status="unknown", message="任务中断，请先核对 AWS 实例列表")
            else:
                item["status"] = "pending"
        elif interrupted and item["status"] == "pending":
            item.update(status="error", message="任务中断，尚未提交 AWS")
        items.append(item)
    return BatchJobResponse(
        job_id=job.id,
        status=status,
        needs_password=job.needs_password,
        total=len(items),
        succeeded=sum(item["status"] == "success" for item in items),
        failed=sum(item["status"] in {"error", "unknown"} for item in items),
        items=items,
    )
