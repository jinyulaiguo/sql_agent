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


def test_runtime_parallel_tool_calls_preserve_order_and_speedup() -> None:
    """验证单轮多 tool_calls 使用 asyncio.gather 并发提速且严格保持返回顺序。"""
    import time

    class SlowEchoArgs(BaseModel):
        label: str
        delay: float

    def slow_echo(label: str, delay: float) -> str:
        time.sleep(delay)
        return f"DONE:{label}"

    registry = ToolRegistry()
    registry.register("slow_echo", "slow echo", SlowEchoArgs, slow_echo)

    turns = [
        # Turn 1: 第一个工具故意慢于第二个，验证并发耗时 < 串行和，且顺序仍按 call_1 -> call_2 -> call_3
        [
            _make_chunk(
                tool_calls=[
                    _make_tc_delta(0, tc_id="call_1", name="slow_echo", args='{"label": "first", "delay": 0.16}'),
                    _make_tc_delta(1, tc_id="call_2", name="slow_echo", args='{"label": "second", "delay": 0.05}'),
                    _make_tc_delta(2, tc_id="call_3", name="slow_echo", args='{"label": "third", "delay": 0.12}'),
                ]
            ),
        ],
        [
            _make_chunk(content="并发完成"),
        ],
    ]
    fake_client = SimpleNamespace(chat=SimpleNamespace(completions=FakeCompletions(turns)))
    runtime = AgentRuntime(
        client=fake_client,
        model="mock-model",
        tool_registry=registry,
        tool_concurrency_limit=5,
        tool_timeout_seconds=5.0,
    )

    messages = [{"role": "system", "content": "sys"}, {"role": "user", "content": "parallel"}]
    state = AgentState(messages=list(messages))

    async def _collect():
        t0 = time.perf_counter()
        events = [json.loads(raw) async for raw in runtime.stream_run(messages, state=state)]
        return events, time.perf_counter() - t0

    events, elapsed = asyncio.run(_collect())
    assert elapsed < 0.28, f"多工具未并发执行，耗时 {elapsed:.3f}s（串行需 >=0.33s）"

    tool_msgs = [m for m in state.messages if m.get("role") == "tool"]
    assert [(m["tool_call_id"], m["content"]) for m in tool_msgs] == [
        ("call_1", "DONE:first"),
        ("call_2", "DONE:second"),
        ("call_3", "DONE:third"),
    ]
    assert [e["data"] for e in events if e["event"] == "content"] == ["并发完成"]


def test_tool_registry_timeout_and_runtime_semaphore_limit() -> None:
    """验证 ToolRegistry 超时拦截及 AgentRuntime Semaphore 并发上限控制。"""
    import threading
    import time

    class SleepArgs(BaseModel):
        delay: float
        idx: int = 0

    def timeout_sleep(delay: float, idx: int = 0) -> str:
        time.sleep(delay)
        return f"ok:{idx}"

    active = 0
    max_active = 0
    lock = threading.Lock()

    def tracked_sleep(delay: float, idx: int = 0) -> str:
        nonlocal active, max_active
        with lock:
            active += 1
            max_active = max(max_active, active)
        try:
            time.sleep(delay)
            return f"ok:{idx}"
        finally:
            with lock:
                active -= 1

    registry = ToolRegistry()
    registry.register("timeout_sleep", "timeout sleep", SleepArgs, timeout_sleep)
    registry.register("tracked_sleep", "sleep", SleepArgs, tracked_sleep)

    # 1. 验证工具级超时拦截
    res, _, is_err = asyncio.run(
        registry.execute("timeout_sleep", '{"delay": 0.4}', timeout_seconds=0.05)
    )
    assert is_err is True
    assert "超时" in res

    # 2. 验证 Semaphore(2) 限制单轮 5 个 tool_calls 的最大同时活跃数 <= 2
    turns = [
        [
            _make_chunk(
                tool_calls=[
                    _make_tc_delta(
                        i,
                        tc_id=f"c_{i}",
                        name="tracked_sleep",
                        args=json.dumps({"delay": 0.08, "idx": i}),
                    )
                    for i in range(5)
                ]
            )
        ],
        [_make_chunk(content="限流完成")],
    ]
    fake_client = SimpleNamespace(chat=SimpleNamespace(completions=FakeCompletions(turns)))
    runtime = AgentRuntime(
        client=fake_client,
        model="mock-model",
        tool_registry=registry,
        tool_concurrency_limit=2,
        tool_timeout_seconds=5.0,
    )

    async def _run():
        events = [
            json.loads(raw)
            async for raw in runtime.stream_run([{"role": "user", "content": "limit"}])
        ]
        return events

    events = asyncio.run(_run())
    assert 1 <= max_active <= 2, f"Semaphore 限流失效，实测最大并发={max_active}"
    assert [e["data"] for e in events if e["event"] == "content"] == ["限流完成"]


def test_runtime_truncates_tool_output_only_for_llm_preserving_full_audit() -> None:
    """验证仅在传给 LLM 时截断超长 tool 输出，state.messages 与 message_append 均保留完整内容。"""
    long_text = "X" * 600
    registry = ToolRegistry()
    registry.register("echo", "echo text", EchoArgs, lambda text: long_text)

    recorded_llm_inputs: list[list[dict]] = []

    class CapturingCompletions(FakeCompletions):
        async def create(self, **kwargs):
            recorded_llm_inputs.append(kwargs["messages"])
            return await super().create(**kwargs)

    turns = [
        [_make_chunk(tool_calls=[_make_tc_delta(0, tc_id="call_big", name="echo", args='{"text": "big"}')])],
        [_make_chunk(content="收到")],
    ]
    fake_client = SimpleNamespace(chat=SimpleNamespace(completions=CapturingCompletions(turns)))
    runtime = AgentRuntime(
        client=fake_client,
        model="mock-model",
        tool_registry=registry,
        max_tool_output_chars=200,
    )

    messages = [{"role": "system", "content": "sys"}, {"role": "user", "content": "big"}]
    state = AgentState(messages=list(messages))

    async def _collect():
        return [json.loads(raw) async for raw in runtime.stream_run(messages, state=state)]

    events = asyncio.run(_collect())

    # 1. 发给 LLM 的第二轮入参中 tool 内容已被截断
    second_turn_tool_msgs = [m for m in recorded_llm_inputs[1] if m.get("role") == "tool"]
    assert len(second_turn_tool_msgs) == 1
    llm_tool_content = second_turn_tool_msgs[0]["content"]
    assert "已截断为前 200 字符" in llm_tool_content
    assert len(llm_tool_content) < 350

    # 2. 内存状态与写入磁盘 JSONL 的 message_append 事件均保留完整 600 字符
    state_tool_msgs = [m for m in state.messages if m.get("role") == "tool"]
    assert state_tool_msgs[0]["content"] == long_text
    appended_tool_events = [
        e["data"] for e in events if e["event"] == "message_append" and e["data"].get("role") == "tool"
    ]
    assert appended_tool_events[0]["content"] == long_text


def test_lazy_module_imports_do_not_connect_db_or_load_embeddings() -> None:
    """验证隔离子进程中 import 核心模块时不会触发 MySQL inspect 或 ChromaDB/Embedding 加载。"""
    import subprocess
    import sys

    probe = """
import sqlalchemy, chromadb
def _forbid(*args, **kwargs):
    raise AssertionError("import 阶段禁止触发连库或加载向量库！")

sqlalchemy.inspect = _forbid
chromadb.PersistentClient = _forbid

import db.engine
import db.schema_extractor
import rag.retriever
import rag.indexer
import agent.tools
import agent.base_agent
import api_server
print("LAZY_IMPORT_OK")
"""
    proc = subprocess.run(
        [sys.executable, "-c", probe],
        capture_output=True,
        text=True,
        check=True,
    )
    assert "LAZY_IMPORT_OK" in proc.stdout
