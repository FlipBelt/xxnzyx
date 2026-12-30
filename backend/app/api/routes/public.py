from fastapi import APIRouter, Depends, HTTPException, status
from sqlalchemy import select
from sqlalchemy.exc import IntegrityError
from sqlalchemy.orm import selectinload

from app.api.dependencies import DbSession, get_current_participant
from app.core.config import get_settings
from app.models import ChallengeScore, Participant, ParticipantIdentity, Registration
from app.schemas.activity import ParticipantAuthRequest, RegistrationCreate
from app.services.activity import (
    get_activity_by_slug,
    get_current_activity,
    leaderboard_entries,
    reward_for_score,
    serialize_activity,
)
from app.services.registrations import recent_registrations, recover_recent_registration
from app.services.security import create_access_token

router = APIRouter()


def normalize_phone(phone: str) -> str:
    return "".join(character for character in phone if character.isdigit())


def validate_channel(channel: str) -> None:
    if channel == "wechat" and get_settings().app_env not in {"development", "test"}:
        raise HTTPException(status_code=400, detail="微信身份授权尚未配置，请使用现场H5入口")


def registration_result(registration: Registration, *, existing: bool = False) -> dict[str, object]:
    return {
        "registration_id": registration.id,
        "status": registration.status,
        "access_token": create_access_token(f"participant:{registration.participant_id}", "participant"),
        "token_type": "bearer",
        "already_registered": existing,
    }


@router.get("/activity/current")
async def current_activity(session: DbSession) -> dict[str, object]:
    activity = await get_current_activity(session)
    return serialize_activity(activity)


@router.post("/participant/login")
async def participant_login(payload: ParticipantAuthRequest, session: DbSession) -> dict[str, object]:
    validate_channel(payload.channel)
    activity = await get_activity_by_slug(session, payload.activity_slug)
    phone = normalize_phone(payload.external_id)
    if payload.channel not in {"h5", "dingtalk"} or len(phone) != 11:
        raise HTTPException(status_code=400, detail="请通过H5填写完整报名资料恢复，或联系现场工作人员")
    registration = await recover_recent_registration(
        session, activity.id, payload.name.strip(), phone, payload.number_plate.strip(),
    )
    if registration is None:
        raise HTTPException(status_code=404, detail="最近7天内未找到匹配的报名资料，请重新报名")
    return registration_result(registration, existing=True)


@router.post("/registrations", status_code=status.HTTP_201_CREATED)
async def create_registration(payload: RegistrationCreate, session: DbSession) -> dict[str, object]:
    validate_channel(payload.channel)
    name, number_plate = payload.name.strip(), payload.number_plate.strip()
    phone = normalize_phone(payload.phone)
    external_id = payload.external_id.strip()
    if not name or not number_plate or len(phone) != 11:
        raise HTTPException(status_code=422, detail="请填写姓名、11位手机号和本场参赛号码牌")
    if payload.channel in {"h5", "dingtalk"}:
        if normalize_phone(external_id) != phone:
            raise HTTPException(status_code=422, detail="H5身份需与报名手机号一致")
        external_id = phone

    for attempt in range(2):
        try:
            activity = await get_activity_by_slug(session, payload.activity_slug, lock="write")
            identity = await session.scalar(
                select(ParticipantIdentity).where(
                    ParticipantIdentity.channel == payload.channel, ParticipantIdentity.external_id == external_id
                )
            )
            existing = await recover_recent_registration(
                session, activity.id, name, phone, number_plate,
                participant_id=identity.participant_id if identity is not None else None,
            )
            if existing is not None:
                return registration_result(existing, existing=True)
            if activity.status != "active":
                raise HTTPException(status_code=409, detail="活动当前不可报名")
            if identity is None:
                participant = Participant(name=name, phone=phone)
                session.add(participant)
                await session.flush()
                participant_id = participant.id
                session.add(ParticipantIdentity(participant_id=participant_id, channel=payload.channel, external_id=external_id))
            else:
                participant_id = identity.participant_id
            registration = Registration(
                activity_id=activity.id, participant_id=participant_id, name_snapshot=name,
                phone_snapshot=phone, number_plate=number_plate,
            )
            session.add(registration)
            await session.commit()
            await session.refresh(registration)
            return registration_result(registration)
        except IntegrityError:
            # 不同活动可能同时创建同一渠道身份；回滚后重新加锁并复用已保存的身份。
            await session.rollback()
            if attempt:
                raise HTTPException(status_code=409, detail="报名暂未保存，请稍后重试") from None
    raise RuntimeError("registration retry exhausted")


@router.get("/me")
async def get_me(session: DbSession, participant: Participant = Depends(get_current_participant)) -> dict[str, object]:
    activity = await get_current_activity(session)
    registration = await session.scalar(
        recent_registrations(activity.id)
        .where(Registration.participant_id == participant.id)
        .limit(1)
        .options(selectinload(Registration.score).selectinload(ChallengeScore.details))
    )
    if registration is None:
        return {"registered": False, "activity_slug": activity.slug}

    leaderboard = await leaderboard_entries(session, activity)
    score = registration.score
    rank_entry = next((item for item in leaderboard if item["registration_id"] == registration.id), None)
    reward = reward_for_score(score.total_score, activity.reward_tiers) if score else None
    official_rank = rank_entry["rank"] if rank_entry else None
    return {
        "registered": True,
        "registration_id": registration.id,
        "name": registration.name_snapshot,
        "number_plate": registration.number_plate,
        "status": registration.status,
        "score": score.total_score if score else None,
        # rank remains for older clients. The explicit fields let the mobile UI add a
        # separate, approved display strategy later without disguising the official rank.
        "rank": official_rank,
        "official_rank": official_rank,
        "display_rank": None,
        "display_title": reward.title if reward is not None else None,
        "reward": (
            {"title": reward.title, "prize_name": reward.prize_name} if reward is not None else None
        ),
        "draw_qualified": bool(score and score.total_score >= activity.draw_threshold),
        "details": [
            {
                "item_name": detail.item_name_snapshot,
                "points": detail.points_snapshot,
                "quantity": detail.quantity,
                "subtotal": detail.subtotal,
            }
            for detail in (score.details if score else [])
        ],
    }


@router.get("/leaderboard")
async def get_leaderboard(session: DbSession) -> dict[str, object]:
    activity = await get_current_activity(session)
    return {"activity": activity.title, "entries": await leaderboard_entries(session, activity)}
