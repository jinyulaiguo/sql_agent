"""Agent 结构化 Trace-Span 链路追踪与异步脱敏落盘模块

核心设计：
1. 四级 ID 串联：session_id -> trace_id -> span_id / parent_span_id -> step；
2. 对齐 OpenTelemetry GenAI 关键属性命名（gen_ai.request.model / gen_ai.usage.* 等）；
3. 先截断后脱敏（Key 遮蔽 + 文本 PII 正则），耗时控制在微秒级；
4. 有界队列（maxsize=2000）+ 单常驻后台线程异步写盘至 logs/traces_YYYY-MM-DD.jsonl，
   队列满载时直接丢弃并计数，绝不阻塞 Agent 主循环或撑爆内存。
"""

from __future__ import annotations

from contextlib import contextmanager
from contextvars import ContextVar, Token
from datetime import datetime
from enum import Enum
import json
from pathlib import Path
import queue
import re
import threading
import time
from typing import Any, Iterator
import uuid

from pydantic import BaseModel, Field

from agent.budget import get_current_trace_id

_DEFAULT_MAX_PAYLOAD_CHARS = 8000

_SENSITIVE_KEYS = frozenset(
    {
        "password",
        "passwd",
        "secret",
        "secret_key",
        "api_key",
        "apikey",
        "token",
        "access_token",
        "refresh_token",
        "authorization",
        "cookie",
        "id_card",
        "bank_card",
    }
)

_PHONE_RE = re.compile(r"(?<!\d)(1[3-9]\d)\d{4}(\d{4})(?!\d)")
_EMAIL_RE = re.compile(r"([A-Za-z0-9._%+-])[A-Za-z0-9._%+-]*@([A-Za-z0-9.-]+\.[A-Za-z]{2,})")
_ID_CARD_RE = re.compile(r"(?<!\d)([1-9]\d{3})\d{10}(\d{3}[\dXx])(?!\d)")
_SK_SECRET_RE = re.compile(r"\bsk-[A-Za-z0-9_-]{8,}\b")
_BEARER_RE = re.compile(r"(Bearer\s+)[A-Za-z0-9._~+/=-]{8,}", re.IGNORECASE)


class SpanType(str, Enum):
    WORKFLOW = "workflow"
    AGENT_PLAN = "agent_plan"
    RAG = "rag"
    LLM = "llm"
    TOOL = "tool"


class TraceSpan(BaseModel):
    """单节点结构化追踪记录（扁平外层信封 + OTel GenAI 对齐 attributes）。"""

    session_id: str = ""
    trace_id: str = ""
    span_id: str
    parent_span_id: str | None = None
    span_type: SpanType
    name: str
    step: int | None = None
    start_time: str
    end_time: str
    duration_ms: float
    status: str = "ok"
    error: str | None = None
    attributes: dict[str, Any] = Field(default_factory=dict)
    feedback: str | None = None
    tags: list[str] = Field(default_factory=list)


def _truncate_str(text: str, max_chars: int) -> str:
    if max_chars > 0 and len(text) > max_chars:
        return text[:max_chars] + f"... [truncated {len(text) - max_chars} chars]"
    return text


def mask_pii_text(text: str, max_chars: int = _DEFAULT_MAX_PAYLOAD_CHARS) -> str:
    """先截断再执行轻量 PII 与密钥正则遮蔽，防止超长文本引发性能抖动。"""
    if not text:
        return text
    clipped = _truncate_str(text, max_chars)
    masked = _BEARER_RE.sub(r"\1***REDACTED***", clipped)
    masked = _SK_SECRET_RE.sub("sk-***REDACTED***", masked)
    masked = _EMAIL_RE.sub(r"\1***@\2", masked)
    masked = _PHONE_RE.sub(r"\1****\2", masked)
    masked = _ID_CARD_RE.sub(r"\1**********\2", masked)
    return masked


def sanitize_trace_value(
    value: Any,
    max_chars: int = _DEFAULT_MAX_PAYLOAD_CHARS,
    _depth: int = 0,
) -> Any:
    """递归对 Span attributes 执行敏感 Key 遮蔽、文本 PII 脱敏与深度/长度裁剪。"""
    if _depth > 6:
        return "<max_depth_truncated>"
    if value is None or isinstance(value, (bool, int, float)):
        return value
    if isinstance(value, str):
        return mask_pii_text(value, max_chars=max_chars)
    if isinstance(value, dict):
        cleaned: dict[str, Any] = {}
        for k, v in value.items():
            key_str = str(k)
            if key_str.lower() in _SENSITIVE_KEYS:
                cleaned[key_str] = "***REDACTED***"
            else:
                cleaned[key_str] = sanitize_trace_value(v, max_chars=max_chars, _depth=_depth + 1)
        return cleaned
    if isinstance(value, (list, tuple, set, frozenset)):
        items = list(value)
        clipped_items = items[:50]
        res = [sanitize_trace_value(item, max_chars=max_chars, _depth=_depth + 1) for item in clipped_items]
        if len(items) > 50:
            res.append(f"... [{len(items) - 50} more items]")
        return res
    return mask_pii_text(str(value), max_chars=max_chars)


class AsyncTraceExporter:
    """有界队列（maxsize）+ 单常驻后台线程的 JSONL Trace 异步写入器。"""

    def __init__(
        self,
        log_dir: str | Path = "logs",
        max_queue_size: int = 2000,
        enabled: bool = True,
    ) -> None:
        self.log_dir = Path(log_dir)
        self.max_queue_size = max(10, max_queue_size)
        self.enabled = enabled
        self._queue: queue.Queue[str | None] = queue.Queue(maxsize=self.max_queue_size)
        self._worker: threading.Thread | None = None
        self._lock = threading.Lock()
        self.dropped_count: int = 0
        self.written_count: int = 0

    def _ensure_worker(self) -> None:
        if self._worker is not None and self._worker.is_alive():
            return
        with self._lock:
            if self._worker is not None and self._worker.is_alive():
                return
            self.log_dir.mkdir(parents=True, exist_ok=True)
            self._worker = threading.Thread(
                target=self._run_writer,
                name="trace-jsonl-writer",
                daemon=True,
            )
            self._worker.start()

    def _run_writer(self) -> None:
        while True:
            item = self._queue.get()
            try:
                if item is None:
                    return
                date_str = datetime.now().strftime("%Y-%m-%d")
                target_file = self.log_dir / f"traces_{date_str}.jsonl"
                target_file.parent.mkdir(parents=True, exist_ok=True)
                with target_file.open("a", encoding="utf-8") as f:
                    f.write(item + "\n")
                self.written_count += 1
            except Exception:
                # 观测写入异常绝不影响业务主链路
                pass
            finally:
                self._queue.task_done()

    def emit(self, span: TraceSpan) -> bool:
        """非阻塞投递单条 Span 至有界队列；队列满时直接丢弃并计数。"""
        if not self.enabled:
            return False
        self._ensure_worker()
        payload = json.dumps(span.model_dump(exclude_none=True), ensure_ascii=False)
        try:
            self._queue.put_nowait(payload)
            return True
        except queue.Full:
            self.dropped_count += 1
            return False

    def flush(self, timeout: float = 2.0) -> None:
        """等待当前队列中的 Span 写盘（用于测试断言或停机前刷盘）。"""
        deadline = time.monotonic() + max(0.1, timeout)
        while not self._queue.empty() and time.monotonic() < deadline:
            time.sleep(0.01)

    def shutdown(self, timeout: float = 3.0) -> None:
        """投递哨兵信号并回收后台写盘线程。"""
        worker = self._worker
        if worker is None or not worker.is_alive():
            return
        try:
            self._queue.put(None, timeout=1.0)
        except queue.Full:
            pass
        worker.join(timeout=timeout)
        self._worker = None


_trace_session_id_var: ContextVar[str] = ContextVar("trace_session_id", default="")
_span_stack_var: ContextVar[tuple[str, ...]] = ContextVar("trace_span_stack", default=())

_exporter_lock = threading.Lock()
_default_exporter: AsyncTraceExporter | None = None


def configure_trace_exporter(
    log_dir: str | Path = "logs",
    enabled: bool = True,
    max_queue_size: int = 2000,
) -> AsyncTraceExporter:
    """配置全局 Trace 异步写入器（先安全回收旧实例）。"""
    global _default_exporter
    with _exporter_lock:
        if _default_exporter is not None:
            _default_exporter.shutdown(timeout=2.0)
        _default_exporter = AsyncTraceExporter(
            log_dir=log_dir,
            max_queue_size=max_queue_size,
            enabled=enabled,
        )
        return _default_exporter


def get_trace_exporter() -> AsyncTraceExporter:
    global _default_exporter
    if _default_exporter is None:
        with _exporter_lock:
            if _default_exporter is None:
                # 未显式调用 configure_trace_exporter 前默认不写盘，防止离线单元测试污染 logs/
                _default_exporter = AsyncTraceExporter(enabled=False)
    return _default_exporter


def shutdown_tracing(timeout: float = 3.0) -> None:
    """优雅停机：刷盘并回收 Trace 后台写盘线程。"""
    global _default_exporter
    with _exporter_lock:
        if _default_exporter is not None:
            _default_exporter.shutdown(timeout=timeout)
            _default_exporter = None


@contextmanager
def bind_trace_session_id(session_id: str) -> Iterator[str]:
    token = _trace_session_id_var.set(session_id or "")
    try:
        yield session_id or ""
    finally:
        _trace_session_id_var.reset(token)


def get_current_trace_session_id() -> str:
    return _trace_session_id_var.get()


def get_current_span_id() -> str:
    stack = _span_stack_var.get()
    return stack[-1] if stack else ""


class SpanHandle:
    """允许在上下文块内动态补充属性、标记错误状态或 tags/feedback。"""

    def __init__(self, span_id: str, parent_span_id: str | None) -> None:
        self.span_id = span_id
        self.parent_span_id = parent_span_id
        self.attributes: dict[str, Any] = {}
        self.status: str = "ok"
        self.error: str | None = None
        self.tags: list[str] = []
        self.feedback: str | None = None

    def set_attribute(self, key: str, value: Any) -> None:
        self.attributes[key] = value

    def set_attributes(self, attrs: dict[str, Any]) -> None:
        self.attributes.update(attrs)

    def mark_error(self, error: Exception | str, status: str = "error") -> None:
        self.status = status
        self.error = str(error)


@contextmanager
def start_span(
    span_type: SpanType,
    name: str,
    *,
    step: int | None = None,
    attributes: dict[str, Any] | None = None,
    trace_id: str | None = None,
    session_id: str | None = None,
    parent_span_id: str | None = None,
    max_payload_chars: int = _DEFAULT_MAX_PAYLOAD_CHARS,
    exporter: AsyncTraceExporter | None = None,
) -> Iterator[SpanHandle]:
    """创建并自动维护父子关系（ContextVar 栈）的 Span 上下文管理器。"""
    stack = _span_stack_var.get()
    resolved_parent = parent_span_id if parent_span_id is not None else (stack[-1] if stack else None)
    span_id = uuid.uuid4().hex[:12]
    token: Token[tuple[str, ...]] = _span_stack_var.set(stack + (span_id,))

    handle = SpanHandle(span_id=span_id, parent_span_id=resolved_parent)
    if attributes:
        handle.set_attributes(attributes)

    start_iso = datetime.now().isoformat(timespec="milliseconds")
    t0 = time.perf_counter()
    try:
        yield handle
    except Exception as exc:
        if handle.status == "ok":
            handle.mark_error(exc)
        raise
    finally:
        duration_ms = round((time.perf_counter() - t0) * 1000, 2)
        end_iso = datetime.now().isoformat(timespec="milliseconds")
        _span_stack_var.reset(token)

        resolved_trace_id = (trace_id or "").strip() or get_current_trace_id()
        resolved_session_id = (session_id or "").strip() or get_current_trace_session_id()
        sanitized_attrs = sanitize_trace_value(handle.attributes, max_chars=max_payload_chars)
        sanitized_err = (
            mask_pii_text(handle.error, max_chars=1000) if handle.error else None
        )
        span = TraceSpan(
            session_id=resolved_session_id,
            trace_id=resolved_trace_id,
            span_id=span_id,
            parent_span_id=resolved_parent,
            span_type=span_type,
            name=name,
            step=step,
            start_time=start_iso,
            end_time=end_iso,
            duration_ms=duration_ms,
            status=handle.status,
            error=sanitized_err,
            attributes=sanitized_attrs if isinstance(sanitized_attrs, dict) else {},
            feedback=handle.feedback,
            tags=list(handle.tags),
        )
        target_exporter = exporter or get_trace_exporter()
        target_exporter.emit(span)
