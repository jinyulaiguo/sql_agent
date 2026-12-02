"""对话流式接口路由"""

from datetime import datetime
import json
import uuid

from fastapi import APIRouter, Depends, HTTPException
from fastapi.responses import StreamingResponse
from loguru import logger

from agent.base_agent import get_agent
from agent.budget import BudgetPolicy, BudgetTracker, bind_budget_tracker
from agent.tracing import SpanType, bind_trace_session_id, start_span
from config.settings import get_settings
from db.message_log_store import message_log_store
from db.models import User
from db.session_store import session_store
from schemas.api import ChatRequest
from security.auth import get_current_user
from security.context import (
    ActiveResultMeta,
    bind_incoming_active_result,
    bind_incoming_pending_intent,
    bind_user_context,
    build_user_context_from_user,
    get_pending_intent_action,
    get_recorded_active_result,
)
from services.session_service import (
    SessionOwnershipError,
    acheck_session_ownership,
    aensure_session_metadata,
    aload_session_history_for_user,
    aupdate_session_cache_and_touch,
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

    if request.session_id:
        try:
            await acheck_session_ownership(session_id, current_user.id)
        except SessionOwnershipError:
            raise HTTPException(status_code=403, detail="无权访问该会话")

    # 发送消息前非阻塞判断会话锁：若上一条请求尚未处理完成，直接拦截
    lock_token = await session_store.aacquire_session_lock(session_id, ttl_seconds=60)
    if lock_token is None:
        raise HTTPException(
            status_code=409,
            detail="当前会话上一条请求尚未处理完成，请等待回复结束后再发送",
        )

    history = None
    active_result = None
    pending_intent = None
    try:
        if request.session_id:
            history = await aload_session_history_for_user(session_id, current_user.id)
            if history:
                logger.info(f"加载会话历史 [{session_id}]，共 {len(history)} 条消息")
            raw_meta = await session_store.aget_result_meta(session_id)
            active_result = ActiveResultMeta.from_dict(raw_meta)
            if active_result is not None and active_result.is_expired(
                get_settings().history_result_ttl_seconds
            ):
                logger.info(f"历史结果缓存已超过有效时效，跳过 Branch B [{session_id}]")
                active_result = None
            pending_intent = await session_store.aget_pending_intent(session_id)
    except Exception:
        await session_store.arelease_session_lock(session_id, lock_token)
        raise

    user_ctx = build_user_context_from_user(current_user)
    tracker = BudgetTracker(policy=BudgetPolicy.from_settings(get_settings()))

    async def stream_generator():
        with (
            bind_user_context(user_ctx),
            bind_incoming_active_result(active_result),
            bind_incoming_pending_intent(pending_intent),
            bind_budget_tracker(tracker),
            bind_trace_session_id(session_id),
            start_span(
                SpanType.WORKFLOW,
                "chat_request",
                attributes={
                    "user_id": current_user.id,
                    "role": user_ctx.role,
                    "user_query": request.message,
                },
            ) as root_span,
        ):
            try:
                yield f'data: {{"event": "session", "data": "{session_id}"}}\n\n'

                # 实时沉淀会话元数据与本轮用户输入，即使后续异常中断也不丢进度
                try:
                    await aensure_session_metadata(session_id, current_user.id, request.message)
                    await message_log_store.aappend_message(
                        session_id, {"role": "user", "content": request.message}
                    )
                except Exception as e:
                    logger.error(f"初始化会话元数据或追加用户消息失败 [{session_id}]: {e}")

                messages = None
                try:
                    async for chunk_str in get_agent().stream_run(request.message, history=history):
                        try:
                            chunk_data = json.loads(chunk_str)
                            event_name = chunk_data.get("event")
                            if event_name == "message_append":
                                msg_payload = chunk_data.get("data")
                                if isinstance(msg_payload, dict):
                                    await message_log_store.aappend_message(session_id, msg_payload)
                                continue
                            if event_name == "final_messages":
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
                    await aupdate_session_cache_and_touch(
                        session_id=session_id,
                        user_id=current_user.id,
                        first_message=request.message,
                        messages=messages,
                    )
                new_result_meta = get_recorded_active_result()
                if new_result_meta is not None:
                    await session_store.aset_result_meta(
                        session_id, new_result_meta.to_dict()
                    )
                pending_action = get_pending_intent_action()
                if pending_action is not None:
                    act, payload = pending_action
                    if act == "set" and payload is not None:
                        await session_store.aset_pending_intent(session_id, payload)
                    elif act == "clear":
                        await session_store.aclear_pending_intent(session_id)

                summary = tracker.to_summary_dict()
                root_span.set_attributes(
                    {
                        "total_tokens": summary["total_tokens"],
                        "llm_calls": summary["llm_calls"],
                        "tool_calls": summary["tool_calls"],
                        "exceeded_dimension": summary["exceeded_dimension"],
                    }
                )
                logger.info(
                    f"TRACE_SUMMARY | trace_id={summary['trace_id']} session_id={session_id} "
                    f"elapsed_ms={summary['elapsed_ms']} iterations={summary['iterations']} "
                    f"llm_calls={summary['llm_calls']} tool_calls={summary['tool_calls']} "
                    f"total_tokens={summary['total_tokens']} cost_usd={summary['estimated_cost_usd']} "
                    f"exceeded={summary['exceeded_dimension']}"
                )
                done_payload = {
                    "event": "done",
                    "ts": datetime.now().isoformat(timespec="seconds"),
                    "trace_id": summary["trace_id"],
                    "usage": summary,
                }
                yield f"data: {json.dumps(done_payload, ensure_ascii=False)}\n\n"
            finally:
                await session_store.arelease_session_lock(session_id, lock_token)

    return StreamingResponse(stream_generator(), media_type="text/event-stream")
