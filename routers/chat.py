"""对话流式接口路由"""

import json
import uuid

from fastapi import APIRouter, Depends, HTTPException
from fastapi.responses import StreamingResponse
from loguru import logger

from agent.base_agent import agent
from db.models import User
from schemas.api import ChatRequest
from security.auth import get_current_user
from services.session_service import (
    SessionOwnershipError,
    aload_session_history_for_user,
    apersist_session_messages,
)

router = APIRouter(tags=["chat"])


@router.post("/api/chat")
async def chat_endpoint(
    request: ChatRequest,
    current_user: User = Depends(get_current_user),
):
    """
    接收用户消息并开始 SSE 流式返回 Agent 回答。
    支持多轮对话：首次不传 session_id（新建会话），追问时带上 session_id。
    """
    if not request.message:
        raise HTTPException(status_code=400, detail="消息不能为空")

    session_id = request.session_id or str(uuid.uuid4())

    history = None
    if request.session_id:
        try:
            history = await aload_session_history_for_user(session_id, current_user.id)
        except SessionOwnershipError:
            raise HTTPException(status_code=403, detail="无权访问该会话")
        if history:
            logger.info(f"加载会话历史 [{session_id}]，共 {len(history)} 条消息")

    async def stream_generator():
        yield f'data: {{"event": "session", "data": "{session_id}"}}\n\n'

        messages = None
        try:
            async for chunk_str in agent.stream_run(request.message, history=history):
                try:
                    chunk_data = json.loads(chunk_str)
                    if chunk_data.get("event") == "final_messages":
                        messages = chunk_data.get("data")
                        continue
                except Exception:
                    pass
                yield f"data: {chunk_str}\n\n"
        except StopAsyncIteration:
            pass
        except Exception as e:
            logger.error(f"流式分发过程中发生错误: {e}")
            yield 'data: {"event": "error", "data": "系统内部错误"}\n\n'

        if messages:
            await apersist_session_messages(
                session_id=session_id,
                user_id=current_user.id,
                first_message=request.message,
                messages=messages,
            )

        yield 'data: {"event": "done"}\n\n'

    return StreamingResponse(stream_generator(), media_type="text/event-stream")
