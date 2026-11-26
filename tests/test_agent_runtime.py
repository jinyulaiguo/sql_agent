"""Layer 1: AgentRuntime 与 ToolRegistry 契约测试（Mock LLM，无外部依赖）"""

import asyncio
import json
from types import SimpleNamespace

from pydantic import BaseModel

from agent.runtime import AgentRuntime
from agent.state import AgentState
from agent.tool_registry import ToolRegistry


class EchoArgs(BaseModel):
    text: str


def _make_chunk(content=None, tool_calls=None):
    delta = SimpleNamespace(content=content, tool_calls=tool_calls)
    return SimpleNamespace(choices=[SimpleNamespace(delta=delta)])


def _make_tc_delta(index: int, tc_id: str | None = None, name: str | None = None, args: str | None = None):
    fn = SimpleNamespace(name=name, arguments=args)
    return SimpleNamespace(index=index, id=tc_id, function=fn)


class FakeCompletions:
    """按预设轮次产出流式 chunk 的 Mock LLM。"""

    def __init__(self, turns: list[list]) -> None:
        self._turns = turns
        self._idx = 0

    async def create(self, **kwargs):
        chunks = self._turns[self._idx]
        self._idx += 1

        async def _gen():
            for c in chunks:
                yield c

        return _gen()


def test_tool_registry_validation_and_execution() -> None:
    """验证 Pydantic 校验失败回传与正常执行返回契约。"""
    registry = ToolRegistry()
    registry.register("echo", "echo text", EchoArgs, lambda text: f"ECHO:{text}")

    # 1. 非法 JSON
    res, args, is_err = asyncio.run(registry.execute("echo", "{bad json"))
    assert is_err is True
    assert args == {}
    assert "JSON" in res or "参数" in res

    # 2. 缺少必填字段
    res, args, is_err = asyncio.run(registry.execute("echo", "{}"))
    assert is_err is True
    assert "text" in res

    # 3. 未知工具
    res, args, is_err = asyncio.run(registry.execute("missing_tool", "{}"))
    assert is_err is True
    assert "未注册" in res or "不存在" in res or "missing_tool" in res

    # 4. 正常调用
    res, args, is_err = asyncio.run(registry.execute("echo", '{"text": "hello"}'))
    assert is_err is False
    assert args == {"text": "hello"}
    assert res == "ECHO:hello"


def test_runtime_stream_tool_call_and_self_correction() -> None:
    """验证流式 Tool Call 分片聚合、错误自纠与 final_messages 事件完整性。"""
    registry = ToolRegistry()
    registry.register("echo", "echo text", EchoArgs, lambda text: f"ECHO:{text}")

    turns = [
        # Turn 1: 分片返回错误参数 -> 触发校验错误并回传给 LLM
        [
            _make_chunk(tool_calls=[_make_tc_delta(0, tc_id="call_1", name="echo", args='{"wrong"')]),
            _make_chunk(tool_calls=[_make_tc_delta(0, args=': 1}')]),
        ],
        # Turn 2: 自纠后传入正确参数
        [
            _make_chunk(tool_calls=[_make_tc_delta(0, tc_id="call_2", name="echo", args='{"text": "ok"}')]),
        ],
        # Turn 3: 输出最终文本答案
        [
            _make_chunk(content="最终"),
            _make_chunk(content="答案"),
        ],
    ]
    fake_client = SimpleNamespace(chat=SimpleNamespace(completions=FakeCompletions(turns)))
    runtime = AgentRuntime(client=fake_client, model="mock-model", tool_registry=registry, max_turns=5)

    messages = [{"role": "system", "content": "sys"}, {"role": "user", "content": "hi"}]
    state = AgentState(messages=list(messages))

    async def _collect():
        events = []
        async for raw in runtime.stream_run(messages, state=state):
            events.append(json.loads(raw))
        return events

    events = asyncio.run(_collect())
    event_types = [e["event"] for e in events]

    assert "tool" in event_types
    assert [e["data"] for e in events if e["event"] == "content"] == ["最终", "答案"]
    assert event_types[-1] == "final_messages"
    assert state.step_count == 3
    assert state.tool_call_history == [
        {"name": "echo", "arguments": {"wrong": 1}},
        {"name": "echo", "arguments": {"text": "ok"}},
    ]
    assert state.consecutive_errors == 0
