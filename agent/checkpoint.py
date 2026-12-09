"""Loop 2 断点续跑（Execution Checkpoint）工具与上下文传递模块

提供：
1. is_resume_phrase：识别用户输入是否为明确“继续执行”指令；
2. repair_checkpoint_messages：修补中断时刻残缺的悬空 tool_calls，确保 OpenAI 配对合法；
3. ContextVar 绑定：在路由层与 Agent/Loop 2 之间传递待恢复快照与最新检查点动作（set/clear）。
"""

from __future__ import annotations

from contextlib import contextmanager
from contextvars import ContextVar
import copy
import re
from typing import Any, Iterator, Literal

from agent.contracts import BreakpointType, ExecutionCheckpoint


_RESUME_PHRASE_RE = re.compile(
    r"^(继续|继续执行|继续查|继续查询|接着跑|接着查|接着做|接着分析|恢复执行|resume|continue)[!！?？。.，,\s]*$",
    re.IGNORECASE,
)


def is_resume_phrase(message: str) -> bool:
    """判断用户输入是否为明确的断点续跑指令。"""
    clean = (message or "").strip()
    return bool(clean and _RESUME_PHRASE_RE.match(clean))


def repair_checkpoint_messages(checkpoint: ExecutionCheckpoint) -> list[dict[str, Any]]:
    """
    修补中断快照中的悬空 tool_calls（已完成的工具保留结果，被中断的工具补齐状态观测）。

    保证返回的消息序列满足 OpenAI/LiteLLM 接口对 tool_call_id 严格配对的要求，
    并引导模型在保留已完成步骤的基础上继续推进。
    """
    msgs = copy.deepcopy(checkpoint.active_messages or [])
    if not msgs:
        return msgs

    # 找到最后一个包含 tool_calls 的 assistant 消息
    last_tc_idx = -1
    for idx in range(len(msgs) - 1, -1, -1):
        m = msgs[idx]
        if m.get("role") == "assistant" and m.get("tool_calls"):
            last_tc_idx = idx
            break

    if last_tc_idx != -1:
        tool_calls = msgs[last_tc_idx].get("tool_calls") or []
        answered_ids = {
            m.get("tool_call_id")
            for m in msgs[last_tc_idx + 1 :]
            if m.get("role") == "tool" and m.get("tool_call_id")
        }
        for tc in tool_calls:
            tc_id = tc.get("id")
            if tc_id and tc_id not in answered_ids:
                fn_name = (tc.get("function") or {}).get("name") or "unknown_tool"
                msgs.append(
                    {
                        "role": "tool",
                        "tool_call_id": tc_id,
                        "name": fn_name,
                        "content": (
                            f"系统提示：工具 `{fn_name}` 在上一次任务中断"
                            f"（{checkpoint.breakpoint_type.value}）时未能执行完成。"
                            "已完成的工具结果已保留在上下文中，请决定是否重新调用该工具或直接基于已有进展继续。"
                        ),
                    }
                )

    # 追加一条清晰的续跑引导，确保最后一条消息合法推进下一轮推理
    reason_hint = {
        BreakpointType.USER_CANCELLED: "用户此前暂停了生成，现在要求继续完成刚才的查询任务。",
        BreakpointType.TIMEOUT: "上一次执行因超时中断，请基于已有进度继续完成（如 SQL 较慢请先精简或加条件）。",
        BreakpointType.BUDGET_EXCEEDED: "上一次执行因触及单次预算上限暂停，已为你续期配额，请基于已有进度继续完成。",
        BreakpointType.EXECUTION_ERROR: "上一次执行中途受阻，请基于已有进度继续完成。",
    }.get(checkpoint.breakpoint_type, "请基于已有进度继续完成任务。")

    msgs.append(
        {
            "role": "user",
            "content": f"[断点续跑] {reason_hint} 请不要重复执行已经成功获取结果的步骤，直接接着完成后续分析与回答。",
        }
    )
    return msgs


_incoming_checkpoint_var: ContextVar[ExecutionCheckpoint | None] = ContextVar(
    "incoming_execution_checkpoint", default=None
)
# ("set", checkpoint_dict) | ("clear", None) | None
_checkpoint_action_var: ContextVar[tuple[Literal["set", "clear"], dict[str, Any] | None] | None] = (
    ContextVar("execution_checkpoint_action", default=None)
)


@contextmanager
def bind_incoming_checkpoint(
    checkpoint: ExecutionCheckpoint | None,
) -> Iterator[ExecutionCheckpoint | None]:
    """在请求级上下文中绑定待恢复检查点及动作记录器。"""
    tok_in = _incoming_checkpoint_var.set(checkpoint)
    tok_act = _checkpoint_action_var.set(None)
    try:
        yield checkpoint
    finally:
        _incoming_checkpoint_var.reset(tok_in)
        _checkpoint_action_var.reset(tok_act)


def get_incoming_checkpoint() -> ExecutionCheckpoint | None:
    return _incoming_checkpoint_var.get()


def record_checkpoint_save(checkpoint: ExecutionCheckpoint) -> None:
    _checkpoint_action_var.set(("set", checkpoint.model_dump()))


def record_checkpoint_clear() -> None:
    _checkpoint_action_var.set(("clear", None))


def get_checkpoint_action() -> tuple[Literal["set", "clear"], dict[str, Any] | None] | None:
    return _checkpoint_action_var.get()
