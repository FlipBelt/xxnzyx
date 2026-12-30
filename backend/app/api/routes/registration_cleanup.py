from __future__ import annotations

import json
from datetime import UTC, date, datetime, time, timedelta, timezone
from hashlib import sha256
from uuid import UUID

from fastapi import APIRouter, Depends, HTTPException
from pydantic import BaseModel, Field
from sqlalchemy import select
from sqlalchemy.orm import selectinload

from app.api.dependencies import DbSession, get_administrator
from app.models import AdminUser, AuditLog, ChallengeScore, DrawResult, Registration
from app.services.activity import get_current_activity
from app.services.scoring import score_version

router = APIRouter(prefix="/admin/registration-cleanup")
ONSITE_TZ = timezone(timedelta(hours=8))
CONFIRMATION = "清理历史号码牌"


class CleanupScope(BaseModel):
    activity_id: int = Field(gt=0)
    before_date: date
    number_plate: str = Field(default="", max_length=50)
    include_scored: bool = False


class CleanupRequest(CleanupScope):
    preview_version: str = Field(min_length=64, max_length=64)
    operation_id: UUID
    confirmation: str


def scope_data(payload: CleanupScope) -> dict:
    return {
        "activity_id": payload.activity_id,
        "before_date": payload.before_date.isoformat(),
        "number_plate": payload.number_plate.strip(),
        "include_scored": payload.include_scored,
    }


async def inspect_scope(session: DbSession, payload: CleanupScope, *, lock: bool = False) -> tuple[dict, list[Registration]]:
    if payload.before_date > datetime.now(ONSITE_TZ).date():
        raise HTTPException(status_code=422, detail="仅可清理今天之前的历史记录，日期以北京时间为准")
    cutoff = datetime.combine(payload.before_date, time.min, tzinfo=ONSITE_TZ).astimezone(UTC)
    query = (
        select(Registration)
        .where(
            Registration.activity_id == payload.activity_id,
            Registration.created_at < cutoff,
        )
        .options(selectinload(Registration.score).selectinload(ChallengeScore.details))
        .order_by(Registration.id)
    )
    if payload.number_plate.strip():
        query = query.where(Registration.number_plate == payload.number_plate.strip())
    if lock:
        query = query.with_for_update()
    rows = list((await session.scalars(query.limit(5001))).all())
    if len(rows) > 5000:
        raise HTTPException(status_code=422, detail="单次最多核对5000条，请缩小日期范围或指定号码牌")
    protected_ids = set(
        (
            await session.scalars(
                select(DrawResult.registration_id).where(
                    DrawResult.activity_id == payload.activity_id,
                )
            )
        ).all()
    )
    deletable = [row for row in rows if row.id not in protected_ids and (payload.include_scored or row.score is None)]
    versions = [(row.id, str(row.updated_at), score_version(row.score), row.id in protected_ids) for row in rows]
    snapshot = {"scope": scope_data(payload), "records": versions}
    preview = {
        **scope_data(payload),
        "matched_count": len(rows),
        "registration_count": len(deletable),
        "score_count": sum(row.score is not None for row in deletable),
        "protected_count": sum(row.id in protected_ids for row in rows),
        "retained_score_count": sum(row.score is not None and row.id not in protected_ids for row in rows)
        if not payload.include_scored
        else 0,
        "preview_version": sha256(json.dumps(snapshot, sort_keys=True).encode()).hexdigest(),
        "items": [
            {
                "id": row.id,
                "number_plate": row.number_plate,
                "registered_at": row.created_at.isoformat(),
                "score": row.score.total_score if row.score else None,
            }
            for row in deletable[:20]
        ],
    }
    return preview, deletable


@router.post("/preview")
async def preview_cleanup(payload: CleanupScope, session: DbSession, _: AdminUser = Depends(get_administrator)) -> dict:
    activity = await get_current_activity(session, lock="read")
    if activity.id != payload.activity_id:
        raise HTTPException(status_code=409, detail="活动已切换，请重新打开清理窗口")
    preview, _ = await inspect_scope(session, payload)
    return preview


@router.get("/{operation_id}")
async def cleanup_receipt(
    operation_id: UUID,
    activity_id: int,
    session: DbSession,
    admin: AdminUser = Depends(get_administrator),
) -> dict:
    receipt = await session.scalar(
        select(AuditLog.after_data).where(
            AuditLog.activity_id == activity_id,
            AuditLog.admin_user_id == admin.id,
            AuditLog.action == "registration.cleanup",
            AuditLog.entity_type == "registration_cleanup",
            AuditLog.entity_id == str(operation_id),
        )
    )
    return {"receipt": receipt}


@router.post("")
async def cleanup_registrations(payload: CleanupRequest, session: DbSession, admin: AdminUser = Depends(get_administrator)) -> dict:
    activity = await get_current_activity(session, lock="write")
    if activity.id != payload.activity_id:
        raise HTTPException(status_code=409, detail="活动已切换，请重新打开清理窗口")
    request_data = {**scope_data(payload), "preview_version": payload.preview_version}
    previous = await session.scalar(
        select(AuditLog).where(
            AuditLog.activity_id == activity.id,
            AuditLog.admin_user_id == admin.id,
            AuditLog.action == "registration.cleanup",
            AuditLog.entity_id == str(payload.operation_id),
        )
    )
    if previous is not None:
        if previous.before_data != request_data or payload.confirmation != CONFIRMATION:
            raise HTTPException(status_code=409, detail="本次操作编号已用于其他内容，请重新预览")
        return previous.after_data
    if payload.confirmation != CONFIRMATION:
        raise HTTPException(status_code=422, detail="请输入完整的清理确认文字")
    preview, rows = await inspect_scope(session, payload, lock=True)
    if preview["preview_version"] != payload.preview_version:
        raise HTTPException(status_code=409, detail="报名或成绩已变化，请重新预览后确认")
    if not rows:
        raise HTTPException(status_code=409, detail="没有符合条件的可清理记录，请调整范围")
    receipt = {
        "operation_id": str(payload.operation_id),
        "activity_id": activity.id,
        "deleted_count": len(rows),
        "deleted_score_count": preview["score_count"],
        "registration_ids": [row.id for row in rows],
        "completed_at": datetime.now(UTC).isoformat(),
    }
    for row in rows:
        await session.delete(row)
    session.add(
        AuditLog(
            activity_id=activity.id,
            admin_user_id=admin.id,
            action="registration.cleanup",
            entity_type="registration_cleanup",
            entity_id=str(payload.operation_id),
            before_data=request_data,
            after_data=receipt,
        )
    )
    await session.commit()
    return receipt
