"""历史会话管理路由"""

from fastapi import APIRouter, Depends, HTTPException
from sqlalchemy.orm import Session

from db.engine import get_db
from db.models import User
from security.auth import get_current_user
from services.session_service import get_user_session_detail, list_user_sessions

router = APIRouter(prefix="/api/v1/sessions", tags=["sessions"])


@router.get("")
async def get_sessions(
    current_user: User = Depends(get_current_user),
    db: Session = Depends(get_db),
):
    """获取当前用户的会话列表"""
    return list_user_sessions(db, current_user.id)


@router.get("/{session_id}")
async def get_session_detail(
    session_id: str,
    current_user: User = Depends(get_current_user),
    db: Session = Depends(get_db),
):
    """获取指定会话的完整历史记录"""
    detail = get_user_session_detail(db, session_id, current_user.id)
    if not detail:
        raise HTTPException(status_code=404, detail="会话不存在")
    return detail
