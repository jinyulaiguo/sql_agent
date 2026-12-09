"""Outer Workflow 与双 Loop 交互数据契约定义

明确区分：
1. WorkflowNode：外层状态机骨架节点；
2. IntentSpec：Loop 1（Intent Resolution Loop）产出给 Loop 2 的只读意图契约；
3. QueryExecutionState / ExecutionOutcome：Loop 2（Query Execution Loop）运行期状态与标准结果契约。
"""

from __future__ import annotations

import time
from enum import Enum
from typing import Any, Literal
import uuid

from pydantic import BaseModel, Field


class WorkflowNode(str, Enum):
    """Outer Workflow 状态机节点"""

    INIT_AND_FAST_GATE = "INIT_AND_FAST_GATE"
    PREWARM_AND_ROUTE = "PREWARM_AND_ROUTE"
    INTENT_LOOP = "INTENT_LOOP"
    WAIT_USER_CONFIRM = "WAIT_USER_CONFIRM"
    EXECUTION_LOOP = "EXECUTION_LOOP"
    REPROCESS_OUT = "REPROCESS_OUT"
    FORMAT_OUTPUT = "FORMAT_OUTPUT"
    TERMINAL_OUT = "TERMINAL_OUT"
    END = "END"


class ExecutionStatus(str, Enum):
    """Loop 2 结束状态码，交由 Outer Workflow 裁决后续跃迁"""

    SUCCEEDED = "SUCCEEDED"
    SCHEMA_NOT_FOUND = "SCHEMA_NOT_FOUND"
    UNSUPPORTED_METRIC = "UNSUPPORTED_METRIC"
    PERMISSION_DENIED = "PERMISSION_DENIED"
    AMBIGUOUS_REQUIREMENT = "AMBIGUOUS_REQUIREMENT"
    SQL_GENERATION_FAILED = "SQL_GENERATION_FAILED"
    EXECUTION_FAILED = "EXECUTION_FAILED"
    TIMEOUT = "TIMEOUT"
    CANCELLED = "CANCELLED"


class ExecutionStep(str, Enum):
    """Loop 2 内部执行步状态"""

    SCHEMA_RETRIEVE = "SCHEMA_RETRIEVE"
    QUERY_PLAN = "QUERY_PLAN"
    SQL_GENERATE = "SQL_GENERATE"
    SQL_VALIDATE = "SQL_VALIDATE"
    SQL_EXECUTE = "SQL_EXECUTE"
    RESULT_VALIDATE = "RESULT_VALIDATE"
    ERROR_DIAGNOSE = "ERROR_DIAGNOSE"


class ExecutionErrorType(str, Enum):
    """Loop 2 错误诊断分类"""

    TABLE_NOT_FOUND = "TABLE_NOT_FOUND"
    COLUMN_NOT_FOUND = "COLUMN_NOT_FOUND"
    JOIN_ERROR = "JOIN_ERROR"
    SQL_SYNTAX_ERROR = "SQL_SYNTAX_ERROR"
    METRIC_LOGIC_ERROR = "METRIC_LOGIC_ERROR"
    EMPTY_RESULT = "EMPTY_RESULT"
    QUERY_TIMEOUT = "QUERY_TIMEOUT"
    PERMISSION_ERROR = "PERMISSION_ERROR"
    UNKNOWN_ERROR = "UNKNOWN_ERROR"


class IntentSpec(BaseModel):
    """Loop 1 与 Loop 2 之间的结构化意图契约（冻结业务口径）"""

    original_question: str
    rewritten_query: str = ""
    rag_query: str = ""
    task_mode: Literal["single_query", "report"] = "single_query"
    metrics: list[str] = Field(default_factory=list)
    dimensions: list[str] = Field(default_factory=list)
    filters: list[dict[str, Any]] = Field(default_factory=list)
    time_range: dict[str, Any] | None = None
    business_definitions: list[dict[str, Any]] = Field(default_factory=list)
    schema_candidates: list[str] = Field(default_factory=list)
    confirmed: bool = False
    confirmation_source: Literal[
        "auto_clear", "auto_default_scope", "user_confirmed", "pending", "fallback"
    ] = "pending"
    assumed_scope: str = ""
    clarify_options: list[str] = Field(default_factory=list)
    revision_count: int = 0
    reason_code: str = ""


class QueryExecutionState(BaseModel):
    """Loop 2 内部运行状态"""

    intent: IntentSpec
    current_step: ExecutionStep = ExecutionStep.SCHEMA_RETRIEVE
    retrieved_schema: dict[str, str] = Field(default_factory=dict)
    fetched_tables: list[str] = Field(default_factory=list)
    query_plan: str = ""
    generated_sql: str = ""
    validation_errors: list[str] = Field(default_factory=list)
    execution_result: str = ""
    row_count: int = 0
    retry_history: list[dict[str, Any]] = Field(default_factory=list)
    iteration: int = 0
    max_iterations: int = 8
    empty_result_retried: bool = False
    timeout_retried: bool = False
    last_error_signature: str = ""
    same_error_count: int = 0
    max_same_error_repeat: int = 2
    status: ExecutionStatus | None = None


class ExecutionOutcome(BaseModel):
    """Loop 2 输出给 Outer Workflow 的标准执行结果契约"""

    status: ExecutionStatus
    final_sql: str = ""
    result_markdown: str = ""
    row_count: int = 0
    error_detail: str = ""
    trace_summary: list[dict[str, Any]] = Field(default_factory=list)
    messages: list[dict[str, Any]] = Field(default_factory=list)


class BreakpointType(str, Enum):
    """断点续跑的中断原因分类"""

    USER_CANCELLED = "USER_CANCELLED"
    TIMEOUT = "TIMEOUT"
    BUDGET_EXCEEDED = "BUDGET_EXCEEDED"
    EXECUTION_ERROR = "EXECUTION_ERROR"


class ExecutionCheckpoint(BaseModel):
    """Loop 2 执行检查点快照（用于长流程中断后的精确断点续跑）"""

    run_id: str = Field(default_factory=lambda: uuid.uuid4().hex[:12])
    breakpoint_type: BreakpointType = BreakpointType.EXECUTION_ERROR
    workflow_node: WorkflowNode = WorkflowNode.EXECUTION_LOOP
    intent_spec: IntentSpec
    execution_state: QueryExecutionState
    active_messages: list[dict[str, Any]] = Field(default_factory=list)
    created_at: float = Field(default_factory=time.time)

    def is_expired(self, ttl_seconds: int) -> bool:
        """检查断点快照是否已超过有效时效。"""
        if ttl_seconds <= 0:
            return False
        return (time.time() - self.created_at) > ttl_seconds
