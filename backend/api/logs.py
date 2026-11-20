from datetime import datetime
from typing import Annotated, Any

from fastapi import APIRouter, Depends, Path
from pydantic import BaseModel

from ..db import HomeFitDB
from .dependencies import PROFILE_ID, get_db


router = APIRouter(prefix="/api/logs", tags=["실행 로그"])
SessionPath = Annotated[str, Path(min_length=1, max_length=80, pattern=r"^[a-zA-Z0-9_-]+$")]


class ExecutionEvent(BaseModel):
    id: int | None = None
    session_id: str
    execution_id: str
    sequence: int
    event_type: str
    stage: str | None
    tool: str | None
    data: dict[str, Any]
    elapsed_ms: int | None
    occurred_at: datetime


class LogSession(BaseModel):
    session_id: str
    event_count: int
    updated_at: datetime


class LogDeletion(BaseModel):
    deleted_count: int


@router.get("", response_model=list[LogSession])
def list_logs(db: Annotated[HomeFitDB, Depends(get_db)]):
    return db.list_log_sessions(PROFILE_ID)


@router.get("/{session_id}", response_model=list[ExecutionEvent])
def get_logs(session_id: SessionPath, db: Annotated[HomeFitDB, Depends(get_db)]):
    return db.get_logs(PROFILE_ID, session_id)


@router.delete("/{session_id}", response_model=LogDeletion)
def delete_logs(session_id: SessionPath, db: Annotated[HomeFitDB, Depends(get_db)]):
    return {"deleted_count": db.delete_logs(PROFILE_ID, session_id)}
