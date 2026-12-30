from datetime import UTC, datetime, timedelta

from fastapi import HTTPException
from sqlalchemy import Select, or_, select
from sqlalchemy.ext.asyncio import AsyncSession
from sqlalchemy.orm import selectinload

from app.models import ChallengeScore, Registration

REGISTRATION_WINDOW = timedelta(days=7)


def registration_cutoff() -> datetime:
    return datetime.now(UTC) - REGISTRATION_WINDOW


def recent_registrations(activity_id: int) -> Select[tuple[Registration]]:
    return (
        select(Registration)
        .where(Registration.activity_id == activity_id, Registration.created_at >= registration_cutoff())
        .order_by(Registration.created_at.desc(), Registration.id.desc())
    )


async def recover_recent_registration(
    session: AsyncSession, activity_id: int, name: str, phone: str, number_plate: str,
    *, participant_id: int | None = None,
) -> Registration | None:
    # 创建者先持有活动排他锁；窗口可过期，不能依赖永久唯一约束去重。
    conflicts = [Registration.phone_snapshot == phone, Registration.number_plate == number_plate]
    if participant_id is not None:
        conflicts.append(Registration.participant_id == participant_id)
    rows = (await session.scalars(
        recent_registrations(activity_id)
        .where(or_(*conflicts))
        .options(selectinload(Registration.score).selectinload(ChallengeScore.details))
    )).all()
    if not rows:
        return None
    if len(rows) == 1 and (rows[0].name_snapshot, rows[0].phone_snapshot, rows[0].number_plate) == (name, phone, number_plate):
        return rows[0]
    raise HTTPException(status_code=409, detail="报名资料与最近7天内的已有记录不一致，请联系现场工作人员核对")
