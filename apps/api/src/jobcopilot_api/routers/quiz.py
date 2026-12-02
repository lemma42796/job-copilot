"""旧练习记录的只读入口。"""
from typing import Literal

from fastapi import APIRouter, Query

from jobcopilot_api.infra.auth import CurrentUserId
from jobcopilot_api.infra.db import get_sessionmaker
from jobcopilot_api.schemas.quiz import QuizSessionDetailOut, QuizSessionListOut
from jobcopilot_api.services import answer_service

router = APIRouter(tags=["quiz"], prefix="/quiz")


@router.get("/sessions", summary="查询最近答题会话")
async def list_sessions(
    user_id: CurrentUserId,
    status_filter: Literal["in_progress", "submitted", "abandoned"] | None = Query(
        default=None, alias="status"
    ),
    cursor: int | None = None,
    limit: int = Query(default=20, ge=1, le=100),
) -> QuizSessionListOut:
    async with get_sessionmaker()() as session:
        return await answer_service.list_sessions(
            session,
            status=status_filter,
            cursor=cursor,
            limit=limit,
            user_id=user_id,
        )


@router.get("/sessions/{session_id}", summary="查询答题会话详情")
async def get_session(
    session_id: int, user_id: CurrentUserId
) -> QuizSessionDetailOut:
    async with get_sessionmaker()() as session:
        return await answer_service.get_session_detail(
            session, session_id, user_id=user_id
        )
