"""历史会话管理与导出数据路由"""

from fastapi import APIRouter, Depends, HTTPException, Query
from fastapi.responses import FileResponse
from sqlalchemy.orm import Session

from db.engine import get_db
from db.export_store import get_export_csv_path, read_export_csv_page
from db.models import User
from security.auth import get_current_user
from services.session_service import (
    SessionOwnershipError,
    acheck_session_ownership,
    get_user_session_detail,
    list_user_sessions,
)

router = APIRouter(prefix="/api/v1/sessions", tags=["sessions"])


@router.get("")
def get_sessions(
    current_user: User = Depends(get_current_user),
    db: Session = Depends(get_db),
):
    """获取当前用户的会话列表"""
    return list_user_sessions(db, current_user.id)


@router.get("/{session_id}")
def get_session_detail(
    session_id: str,
    current_user: User = Depends(get_current_user),
    db: Session = Depends(get_db),
):
    """获取指定会话的完整历史记录"""
    detail = get_user_session_detail(db, session_id, current_user.id)
    if not detail:
        raise HTTPException(status_code=404, detail="会话不存在")
    return detail


@router.get("/{session_id}/exports/{file_id}/preview")
async def preview_export_csv(
    session_id: str,
    file_id: str,
    page: int = Query(default=1, ge=1),
    page_size: int = Query(default=20, ge=1, le=100),
    current_user: User = Depends(get_current_user),
):
    """分页在线预览已导出的脱敏 CSV 数据。"""
    try:
        await acheck_session_ownership(session_id, current_user.id)
    except SessionOwnershipError:
        raise HTTPException(status_code=403, detail="无权访问该会话导出数据")

    try:
        data = read_export_csv_page(
            session_id=session_id,
            file_id=file_id,
            page=page,
            page_size=page_size,
        )
    except ValueError as exc:
        raise HTTPException(status_code=400, detail=str(exc))
    if data is None:
        raise HTTPException(status_code=404, detail="导出文件不存在或已过期")
    return data


@router.get("/{session_id}/exports/{file_id}/download")
async def download_export_csv(
    session_id: str,
    file_id: str,
    current_user: User = Depends(get_current_user),
):
    """下载已导出的脱敏 CSV 文件。"""
    try:
        await acheck_session_ownership(session_id, current_user.id)
    except SessionOwnershipError:
        raise HTTPException(status_code=403, detail="无权下载该会话导出文件")

    try:
        path = get_export_csv_path(session_id=session_id, file_id=file_id)
    except ValueError as exc:
        raise HTTPException(status_code=400, detail=str(exc))
    if path is None:
        raise HTTPException(status_code=404, detail="导出文件不存在或已过期")
    return FileResponse(
        path=path,
        media_type="text/csv; charset=utf-8",
        filename=f"query_export_{file_id}.csv",
    )
