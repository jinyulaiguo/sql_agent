"""对话流式接口路由"""

import asyncio
from datetime import datetime
import json
import uuid

from fastapi import APIRouter, Depends, HTTPException, Request
from fastapi.responses import StreamingResponse
from loguru import logger

from agent.base_agent import get_agent
from agent.budget import BudgetPolicy, BudgetTracker, bind_budget_tracker
from agent.cancellation import (
    CancellationHandle,
    bind_cancellation_handle,
    get_cancellation_registry,
)
from agent.checkpoint import (
    bind_incoming_checkpoint,
    get_checkpoint_action,
    is_resume_phrase,
)
from agent.contracts import ExecutionCheckpoint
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


async def _run_shielded(coro, timeout_seconds: float = 5.0) -> None:
    """在外部 task.cancel() 反复触发时仍保证关键清理协程执行完毕。"""
    cleanup_task = asyncio.ensure_future(coro)
    deadline = asyncio.get_running_loop().time() + timeout_seconds
    while not cleanup_task.done():
        remaining = deadline - asyncio.get_running_loop().time()
        if remaining <= 0:
            logger.warning("屏蔽清理任务超时，停止等待")
            break
        try:
            await asyncio.wait_for(asyncio.shield(cleanup_task), timeout=remaining)
        except asyncio.CancelledError:
            continue
        except TimeoutError:
            logger.warning("屏蔽清理任务超时，停止等待")
            break
    if cleanup_task.done() and not cleanup_task.cancelled():
        exc = cleanup_task.exception()
        if exc is not None:
            raise exc


@router.post("/api/chat")
async def chat_endpoint(
    request: ChatRequest,
    http_request: Request,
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
    incoming_checkpoint: ExecutionCheckpoint | None = None
    effective_message = request.message
    checkpoint_expired_notice = ""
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

            raw_cp = await session_store.aget_checkpoint(session_id)
            if raw_cp:
                try:
                    cp_obj = ExecutionCheckpoint.model_validate(raw_cp)
                    wants_resume = bool(request.resume) or is_resume_phrase(request.message)
                    if wants_resume:
                        if cp_obj.is_expired(get_settings().history_result_ttl_seconds):
                            await session_store.aclear_checkpoint(session_id)
                            checkpoint_expired_notice = (
                                "> **提示**：上次中断的查询结果已超过有效时效，正在为你重新发起查询。\n\n"
                            )
                            if is_resume_phrase(request.message) or request.resume:
                                effective_message = cp_obj.intent_spec.original_question
                            logger.info(f"断点快照已过期，转为重新查询 [{session_id}]")
                        else:
                            incoming_checkpoint = cp_obj
                            logger.info(
                                f"命中未过期断点快照 [{session_id}] run_id={cp_obj.run_id} "
                                f"iter={cp_obj.execution_state.iteration} type={cp_obj.breakpoint_type.value}"
                            )
                    else:
                        await session_store.aclear_checkpoint(session_id)
                except Exception as cp_err:
                    logger.warning(f"解析断点快照失败，已清理 [{session_id}]: {cp_err}")
                    await session_store.aclear_checkpoint(session_id)
    except Exception:
        await session_store.arelease_session_lock(session_id, lock_token)
        raise

    user_ctx = build_user_context_from_user(current_user)
    tracker = BudgetTracker(policy=BudgetPolicy.from_settings(get_settings()))
    cancel_handle = CancellationHandle()

    async def stream_generator():
        current_task = asyncio.current_task()
        registry = get_cancellation_registry()
        if current_task is not None:
            registry.register(session_id, current_user.id, current_task, cancel_handle)

        async def _watch_disconnect() -> None:
            if http_request is None:
                return
            try:
                while not cancel_handle.is_cancelled:
                    if await http_request.is_disconnected():
                        logger.warning(f"检测到客户端 HTTP 断连，触发人工终止 [{session_id}]")
                        cancel_handle.cancel()
                        if current_task is not None and not current_task.done():
                            current_task.cancel()
                        break
                    await asyncio.sleep(0.25)
            except asyncio.CancelledError:
                pass
            except Exception as exc:
                logger.debug(f"断连监听退出 [{session_id}]: {exc}")

        watcher_task = (
            asyncio.create_task(_watch_disconnect()) if http_request is not None else None
        )

        with (
            bind_user_context(user_ctx),
            bind_incoming_active_result(active_result),
            bind_incoming_pending_intent(pending_intent),
            bind_incoming_checkpoint(incoming_checkpoint),
            bind_budget_tracker(tracker),
            bind_cancellation_handle(cancel_handle),
            bind_trace_session_id(session_id),
            start_span(
                SpanType.WORKFLOW,
                "chat_request",
                attributes={
                    "user_id": current_user.id,
                    "role": user_ctx.role,
                    "user_query": request.message,
                    "output_level": request.output_level,
                },
            ) as root_span,
        ):
            termination_status = "completed"
            pending_assistant_text = ""
            pending_charts: list[dict] = []
            pending_exports: list[dict] = []
            pending_next_actions: list[dict] = []
            messages = None
            try:
                yield f'data: {{"event": "session", "data": "{session_id}"}}\n\n'
                if checkpoint_expired_notice:
                    yield f'data: {json.dumps({"event": "content", "data": checkpoint_expired_notice}, ensure_ascii=False)}\n\n'

                # 实时沉淀会话元数据与本轮用户输入，即使后续异常或人工取消也不丢进度
                try:
                    await aensure_session_metadata(session_id, current_user.id, request.message)
                    await message_log_store.aappend_message(
                        session_id, {"role": "user", "content": request.message}
                    )
                except Exception as e:
                    logger.error(f"初始化会话元数据或追加用户消息失败 [{session_id}]: {e}")

                try:
                    import inspect

                    agent = get_agent()
                    stream_kwargs = {"history": history}
                    try:
                        sig = inspect.signature(agent.stream_run)
                        if "output_level" in sig.parameters or any(
                            p.kind == inspect.Parameter.VAR_KEYWORD
                            for p in sig.parameters.values()
                        ):
                            stream_kwargs["output_level"] = request.output_level
                        if "action_type" in sig.parameters or any(
                            p.kind == inspect.Parameter.VAR_KEYWORD
                            for p in sig.parameters.values()
                        ):
                            stream_kwargs["action_type"] = request.action_type
                        if "action_payload" in sig.parameters or any(
                            p.kind == inspect.Parameter.VAR_KEYWORD
                            for p in sig.parameters.values()
                        ):
                            stream_kwargs["action_payload"] = request.action_payload
                    except (TypeError, ValueError):
                        pass

                    async for chunk_str in agent.stream_run(effective_message, **stream_kwargs):
                        if cancel_handle.is_cancelled:
                            raise asyncio.CancelledError("请求已被用户取消")
                        try:
                            chunk_data = json.loads(chunk_str)
                            event_name = chunk_data.get("event")
                            if event_name == "content":
                                pending_assistant_text += str(chunk_data.get("data") or "")
                            elif event_name == "chart" and isinstance(chunk_data.get("data"), dict):
                                pending_charts.append(chunk_data["data"])
                            elif event_name == "csv_export" and isinstance(chunk_data.get("data"), dict):
                                pending_exports.append(chunk_data["data"])
                            elif event_name == "next_actions" and isinstance(chunk_data.get("data"), list):
                                pending_next_actions = chunk_data["data"]
                            elif event_name == "discard_turn_content":
                                pending_assistant_text = ""
                            elif event_name == "error":
                                termination_status = "error"
                            elif event_name == "message_append":
                                msg_payload = chunk_data.get("data")
                                if isinstance(msg_payload, dict):
                                    if msg_payload.get("role") == "assistant":
                                        pending_assistant_text = ""
                                        if not msg_payload.get("tool_calls"):
                                            if pending_charts:
                                                msg_payload["charts"] = list(pending_charts)
                                                pending_charts.clear()
                                            if pending_exports:
                                                msg_payload["csv_exports"] = list(pending_exports)
                                                pending_exports.clear()
                                            if pending_next_actions:
                                                msg_payload["next_actions"] = list(pending_next_actions)
                                                pending_next_actions.clear()
                                    await message_log_store.aappend_message(session_id, msg_payload)
                                continue
                            elif event_name == "final_messages":
                                pending_assistant_text = ""
                                messages = chunk_data.get("data")
                                continue
                        except Exception:
                            pass
                        yield f"data: {chunk_str}\n\n"
                except StopAsyncIteration:
                    pass
                except asyncio.CancelledError:
                    termination_status = "cancelled"
                    cancel_handle.cancel()
                    logger.warning(f"对话流式生成被人工终止 [{session_id}]")
                except Exception as e:
                    termination_status = "error"
                    logger.error(f"流式分发过程中发生错误: {e}")
                    yield 'data: {"event": "error", "data": "系统内部错误"}\n\n'

                async def _finalize_session_state() -> None:
                    # 若人工取消时已有部分输出文本未落盘，补充 [已停止生成] 标记后持久化，保证上下文连贯
                    if termination_status == "cancelled" and pending_assistant_text.strip():
                        partial_msg = {
                            "role": "assistant",
                            "content": f"{pending_assistant_text}\n\n[已停止生成]",
                        }
                        try:
                            await message_log_store.aappend_message(session_id, partial_msg)
                        except Exception as e:
                            logger.warning(f"写入人工终止部分回复失败 [{session_id}]: {e}")

                    if messages:
                        await aupdate_session_cache_and_touch(
                            session_id=session_id,
                            user_id=current_user.id,
                            first_message=request.message,
                            messages=messages,
                        )
                    elif termination_status == "cancelled":
                        persisted = await message_log_store.aread_messages(session_id)
                        if persisted:
                            await aupdate_session_cache_and_touch(
                                session_id=session_id,
                                user_id=current_user.id,
                                first_message=request.message,
                                messages=persisted,
                            )

                    if termination_status != "cancelled":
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

                    cp_action = get_checkpoint_action()
                    if cp_action is not None:
                        cp_act, cp_payload = cp_action
                        if cp_act == "set" and cp_payload is not None:
                            await session_store.aset_checkpoint(session_id, cp_payload)
                        elif cp_act == "clear":
                            await session_store.aclear_checkpoint(session_id)

                await _run_shielded(_finalize_session_state())

                cp_action_after = get_checkpoint_action()
                resumable = bool(
                    cp_action_after is not None
                    and cp_action_after[0] == "set"
                    and cp_action_after[1] is not None
                )

                summary = tracker.to_summary_dict()
                root_span.set_attributes(
                    {
                        "total_tokens": summary["total_tokens"],
                        "llm_calls": summary["llm_calls"],
                        "tool_calls": summary["tool_calls"],
                        "exceeded_dimension": summary["exceeded_dimension"],
                        "termination_status": termination_status,
                        "resumable": resumable,
                    }
                )
                logger.info(
                    f"TRACE_SUMMARY | trace_id={summary['trace_id']} session_id={session_id} "
                    f"status={termination_status} resumable={resumable} elapsed_ms={summary['elapsed_ms']} "
                    f"iterations={summary['iterations']} llm_calls={summary['llm_calls']} "
                    f"tool_calls={summary['tool_calls']} total_tokens={summary['total_tokens']} "
                    f"cost_usd={summary['estimated_cost_usd']} exceeded={summary['exceeded_dimension']}"
                )

                client_disconnected = False
                if termination_status == "cancelled" and http_request is not None:
                    try:
                        client_disconnected = await http_request.is_disconnected()
                    except Exception:
                        client_disconnected = True

                if not client_disconnected:
                    if termination_status == "cancelled":
                        yield f'data: {json.dumps({"event": "cancelled", "data": "已停止生成", "resumable": resumable}, ensure_ascii=False)}\n\n'
                    done_payload = {
                        "event": "done",
                        "status": termination_status,
                        "resumable": resumable,
                        "ts": datetime.now().isoformat(timespec="seconds"),
                        "trace_id": summary["trace_id"],
                        "usage": summary,
                    }
                    yield f"data: {json.dumps(done_payload, ensure_ascii=False)}\n\n"
            finally:
                if watcher_task is not None and not watcher_task.done():
                    watcher_task.cancel()
                if current_task is not None:
                    registry.unregister(session_id, current_task)
                await _run_shielded(
                    session_store.arelease_session_lock(session_id, lock_token)
                )

    return StreamingResponse(stream_generator(), media_type="text/event-stream")


@router.post("/api/chat/{session_id}/cancel")
async def cancel_chat_endpoint(
    session_id: str,
    current_user: User = Depends(get_current_user),
):
    """显式取消指定会话正在运行的流式生成与 SQL 查询。"""
    try:
        await acheck_session_ownership(session_id, current_user.id)
    except SessionOwnershipError:
        raise HTTPException(status_code=403, detail="无权操作该会话")

    outcome = get_cancellation_registry().cancel_session(session_id, current_user.id)
    if outcome == "forbidden":
        raise HTTPException(status_code=403, detail="无权操作该会话")
    if outcome == "cancelled":
        return {"status": "cancelled", "session_id": session_id}
    return {"status": "idle", "session_id": session_id}
