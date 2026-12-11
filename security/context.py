"""不可变用户权限上下文（UserContext）与请求级 contextvars 透传

`UserContext` 仅在后端鉴权与工具执行链路内部流转，绝不暴露给 LLM Prompt 或 Tool Schema。
配合 `anyio.to_thread.run_sync`，上下文会自动安全继承到并发工具工作线程中。
"""

from __future__ import annotations

from contextlib import contextmanager
from contextvars import ContextVar, Token
from dataclasses import dataclass, field
from datetime import datetime
from types import MappingProxyType
from typing import Any, Iterator, Mapping


def _freeze_mapping(data: Mapping[str, Any] | None) -> Mapping[str, Any]:
    if not data:
        return MappingProxyType({})
    return MappingProxyType(dict(data))


@dataclass(frozen=True)
class UserContext:
    """不可变的当前请求用户身份与权限上下文"""

    user_id: int
    username: str
    role: str = "admin"
    attributes: Mapping[str, Any] = field(default_factory=lambda: MappingProxyType({}))
    allowed_tools: frozenset[str] | None = None  # 阶段二：动态工具裁剪预留

    def __post_init__(self) -> None:
        if not isinstance(self.attributes, MappingProxyType):
            object.__setattr__(self, "attributes", _freeze_mapping(self.attributes))


_user_context_var: ContextVar[UserContext | None] = ContextVar(
    "current_user_context", default=None
)


def get_current_user_context() -> UserContext | None:
    """获取当前协程/线程绑定的不可变 UserContext，未绑定则返回 None。"""
    return _user_context_var.get()


def set_current_user_context(ctx: UserContext | None) -> Token:
    """设置当前上下文中的 UserContext，返回用于重置的 Token。"""
    return _user_context_var.set(ctx)


def reset_current_user_context(token: Token) -> None:
    """恢复之前的 UserContext。"""
    _user_context_var.reset(token)


@contextmanager
def bind_user_context(ctx: UserContext | None) -> Iterator[UserContext | None]:
    """在作用域内绑定 UserContext，退出时自动恢复原上下文。"""
    token = set_current_user_context(ctx)
    try:
        yield ctx
    finally:
        reset_current_user_context(token)


@dataclass(frozen=True)
class ActiveResultMeta:
    """最近一次 SQL 查询结果的轻量元数据摘要（用于分支 B 与图表转绘复用）"""

    columns: tuple[str, ...]
    row_count: int
    is_truncated: bool
    preview_markdown: str = ""
    source_query: str = ""
    created_at: str = field(default_factory=lambda: datetime.now().isoformat(timespec="seconds"))
    rows: tuple[dict[str, Any], ...] = ()

    def is_expired(self, ttl_seconds: int, now: datetime | None = None) -> bool:
        """判断缓存结果是否已超过历史结果有效时效（ttl<=0 永不过期）。"""
        if ttl_seconds <= 0 or not self.created_at:
            return False
        try:
            created_dt = datetime.fromisoformat(self.created_at)
        except ValueError:
            return False
        ref_now = now or datetime.now()
        return (ref_now - created_dt).total_seconds() > ttl_seconds

    def to_dict(self) -> dict[str, Any]:
        return {
            "columns": list(self.columns),
            "row_count": self.row_count,
            "is_truncated": self.is_truncated,
            "preview_markdown": self.preview_markdown,
            "source_query": self.source_query,
            "created_at": self.created_at,
            "rows": list(self.rows),
        }

    @classmethod
    def from_dict(cls, data: Mapping[str, Any] | None) -> "ActiveResultMeta | None":
        if not data or not isinstance(data, Mapping):
            return None
        cols = tuple(str(c) for c in (data.get("columns") or []))
        if not cols:
            return None
        raw_rows = data.get("rows") or []
        return cls(
            columns=cols,
            row_count=int(data.get("row_count", 0)),
            is_truncated=bool(data.get("is_truncated", False)),
            preview_markdown=str(data.get("preview_markdown", "")),
            source_query=str(data.get("source_query", "")),
            created_at=str(data.get("created_at") or ""),
            rows=tuple(raw_rows) if isinstance(raw_rows, (list, tuple)) else (),
        )


_active_result_var: ContextVar[ActiveResultMeta | None] = ContextVar(
    "current_active_result_meta", default=None
)
_incoming_active_result_var: ContextVar[ActiveResultMeta | None] = ContextVar(
    "incoming_active_result_meta", default=None
)


def record_active_result(meta: ActiveResultMeta | None) -> None:
    """记录本轮执行过程中产生的最新查询结果元数据。"""
    _active_result_var.set(meta)


def get_recorded_active_result() -> ActiveResultMeta | None:
    """读取当前上下文中记录的最新查询结果元数据。"""
    return _active_result_var.get()


@contextmanager
def bind_incoming_active_result(
    meta: ActiveResultMeta | None,
) -> Iterator[ActiveResultMeta | None]:
    """在请求作用域内绑定上一轮查询结果摘要，供意图路由隐式读取。"""
    token = _incoming_active_result_var.set(meta)
    try:
        yield meta
    finally:
        _incoming_active_result_var.reset(token)


def get_incoming_active_result() -> ActiveResultMeta | None:
    """读取当前请求绑定的上一轮查询结果摘要。"""
    return _incoming_active_result_var.get()


_incoming_pending_intent_var: ContextVar[dict[str, Any] | None] = ContextVar(
    "incoming_pending_intent", default=None
)
_pending_intent_action_var: ContextVar[tuple[str, dict[str, Any] | None] | None] = ContextVar(
    "pending_intent_action", default=None
)


@contextmanager
def bind_incoming_pending_intent(
    pending: dict[str, Any] | None,
) -> Iterator[dict[str, Any] | None]:
    """在请求作用域内绑定上一轮挂起的待确认 IntentSpec 快照。"""
    token = _incoming_pending_intent_var.set(pending)
    action_token = _pending_intent_action_var.set(None)
    try:
        yield pending
    finally:
        _pending_intent_action_var.reset(action_token)
        _incoming_pending_intent_var.reset(token)


def get_incoming_pending_intent() -> dict[str, Any] | None:
    """读取当前请求绑定的上一轮挂起 IntentSpec。"""
    return _incoming_pending_intent_var.get()


def record_pending_intent(pending: dict[str, Any]) -> None:
    """标记本轮需要挂起保存待确认 IntentSpec。"""
    _pending_intent_action_var.set(("set", pending))


def clear_pending_intent() -> None:
    """标记本轮需清除此前挂起的待确认 IntentSpec。"""
    _pending_intent_action_var.set(("clear", None))


def get_pending_intent_action() -> tuple[str, dict[str, Any] | None] | None:
    """读取本轮对挂起 IntentSpec 的持久化动作（set / clear / None）。"""
    return _pending_intent_action_var.get()


class DatasetRegistry:
    """请求级结构化数据集容器（支持多 SQL 与沙箱结果共存，避免单值覆盖）。"""

    def __init__(self) -> None:
        self._datasets: dict[str, dict[str, Any]] = {}
        self._sql_counter = 0
        self._py_counter = 0

    def register(
        self,
        *,
        source: str = "sql",
        sql: str = "",
        columns: list[str],
        masked_columns: list[str],
        rows: list[dict[str, Any]],
        row_count: int,
        is_truncated: bool,
        dataset_id: str | None = None,
    ) -> dict[str, Any]:
        if not dataset_id:
            if source == "python_sandbox":
                self._py_counter += 1
                dataset_id = f"py_{self._py_counter}"
            else:
                self._sql_counter += 1
                dataset_id = f"df_{self._sql_counter}"

        payload = {
            "dataset_id": dataset_id,
            "source": source,
            "sql": sql,
            "columns": list(columns),
            "masked_columns": list(masked_columns),
            "rows": list(rows),
            "row_count": int(row_count),
            "is_truncated": bool(is_truncated),
        }
        self._datasets[dataset_id] = payload
        return payload

    def get(self, dataset_id: str) -> dict[str, Any] | None:
        return self._datasets.get(dataset_id)

    def all(self) -> dict[str, dict[str, Any]]:
        return dict(self._datasets)


class ChartCollector:
    """请求级图表资产收集器（用于工具产出后实时推 SSE 并持久化）。"""

    def __init__(self) -> None:
        self._charts: list[dict[str, Any]] = []
        self._emitted_count: int = 0

    def add(self, chart: dict[str, Any]) -> None:
        self._charts.append(chart)

    def drain_new(self) -> list[dict[str, Any]]:
        if self._emitted_count >= len(self._charts):
            return []
        new_items = self._charts[self._emitted_count :]
        self._emitted_count = len(self._charts)
        return list(new_items)

    def all(self) -> list[dict[str, Any]]:
        return list(self._charts)


class ExportCollector:
    """请求级 CSV 导出元数据收集器（用于 >20 行结果自动下发 csv_export 事件）。"""

    def __init__(self) -> None:
        self._exports: list[dict[str, Any]] = []
        self._emitted_count: int = 0

    def add(self, export_meta: dict[str, Any]) -> None:
        self._exports.append(export_meta)

    def drain_new(self) -> list[dict[str, Any]]:
        if self._emitted_count >= len(self._exports):
            return []
        new_items = self._exports[self._emitted_count :]
        self._emitted_count = len(self._exports)
        return list(new_items)

    def all(self) -> list[dict[str, Any]]:
        return list(self._exports)


_dataset_registry_var: ContextVar[DatasetRegistry | None] = ContextVar(
    "current_dataset_registry", default=None
)
_chart_collector_var: ContextVar[ChartCollector | None] = ContextVar(
    "current_chart_collector", default=None
)
_export_collector_var: ContextVar[ExportCollector | None] = ContextVar(
    "current_export_collector", default=None
)


@contextmanager
def bind_execution_artifacts(
    registry: DatasetRegistry | None = None,
    collector: ChartCollector | None = None,
    export_collector: ExportCollector | None = None,
) -> Iterator[tuple[DatasetRegistry, ChartCollector]]:
    """在请求/Loop 2 作用域内绑定多数据集容器、图表收集器与 CSV 导出收集器。"""
    reg = registry if registry is not None else DatasetRegistry()
    col = collector if collector is not None else ChartCollector()
    exp = export_collector if export_collector is not None else ExportCollector()
    t1 = _dataset_registry_var.set(reg)
    t2 = _chart_collector_var.set(col)
    t3 = _export_collector_var.set(exp)
    try:
        yield reg, col
    finally:
        _export_collector_var.reset(t3)
        _chart_collector_var.reset(t2)
        _dataset_registry_var.reset(t1)


def get_current_dataset_registry() -> DatasetRegistry | None:
    return _dataset_registry_var.get()


def get_current_chart_collector() -> ChartCollector | None:
    return _chart_collector_var.get()


def get_current_export_collector() -> ExportCollector | None:
    return _export_collector_var.get()


def build_user_context_from_user(user: Any) -> UserContext:
    """从 ORM User 对象抽取纯内存不可变 UserContext，避免流式阶段触发 Detached 访问。"""
    attrs = getattr(user, "attributes", None)
    return UserContext(
        user_id=int(user.id),
        username=str(user.username),
        role=str(getattr(user, "role", None) or "admin"),
        attributes=_freeze_mapping(attrs if isinstance(attrs, Mapping) else None),
    )
