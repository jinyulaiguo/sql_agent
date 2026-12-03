"""SQL 执行器模块

负责执行经过安全校验的 SQL 查询，并将结果格式化为 Markdown 表格。
"""

from sqlalchemy import text
from agent.budget import get_current_trace_id
from agent.cancellation import get_current_cancellation_handle
from db.engine import engine
from security.context import ActiveResultMeta, get_current_user_context, record_active_result
from security.data_masking import get_data_masker
from security.permissions import get_current_policy
from security.sql_validator import ensure_select_limit, validate_sql
from exceptions import SQLValidationError, DatabaseExecutionError
from loguru import logger
import pandas as pd


def _log_sql_audit(
    sql_query: str,
    status: str,
    row_count: int = 0,
    masked_cols: list[str] | None = None,
    error: str | None = None,
) -> None:
    """记录结构化 SQL 执行审计日志"""
    user_ctx = get_current_user_context()
    user_id = user_ctx.user_id if user_ctx else "anonymous"
    role = user_ctx.role if user_ctx else "none"
    trace_id = get_current_trace_id() or "-"
    compact_sql = " ".join((sql_query or "").split())[:300]
    logger.info(
        f"SQL_AUDIT | trace_id={trace_id} user_id={user_id} role={role} status={status} "
        f"rows={row_count} masked_cols={masked_cols or []} sql={compact_sql!r}"
        + (f" error={error!r}" if error else "")
    )


def execute_query(sql_query: str, max_rows: int = 20) -> str:
    """
    安全执行 SQL 查询并返回脱敏后的 Markdown 格式结果。

    流程：权限策略 + sqlglot AST 校验 → 自动 LIMIT 注入 → 超时保护执行 → 字段脱敏 → 审计日志 → Markdown
    """
    policy = get_current_policy()

    # 1. 安全与权限校验
    try:
        validate_sql(sql_query, policy=policy)
    except SQLValidationError as e:
        _log_sql_audit(sql_query, status="blocked", error=str(e))
        return f"错误: {e}"

    safe_sql = ensure_select_limit(sql_query, default_limit=max(max_rows, 50))

    # 2. 执行查询（带 MySQL 语句级超时保护 + CONNECTION_ID 取消登记）
    cancel_handle = get_current_cancellation_handle()
    if cancel_handle is not None and cancel_handle.is_cancelled:
        _log_sql_audit(safe_sql, status="cancelled")
        return "查询已被用户取消。"

    conn_id: int | None = None
    try:
        with engine.connect() as connection:
            if cancel_handle is not None:
                try:
                    raw_cid = connection.execute(text("SELECT CONNECTION_ID()")).scalar()
                    if raw_cid is not None:
                        conn_id = int(raw_cid)
                        cancel_handle.register_connection(conn_id)
                except Exception:
                    conn_id = None
            try:
                connection.execute(text("SET SESSION max_execution_time = 5000"))
            except Exception:
                pass
            result = connection.execute(text(safe_sql))
            fetched = result.fetchmany(max_rows + 1)
            is_truncated = len(fetched) > max_rows
            rows = fetched[:max_rows]

            if not rows:
                record_active_result(
                    ActiveResultMeta(
                        columns=tuple(str(k) for k in result.keys()),
                        row_count=0,
                        is_truncated=False,
                        preview_markdown="未找到结果。",
                    )
                )
                _log_sql_audit(safe_sql, status="ok", row_count=0)
                return "未找到结果。"

            df = pd.DataFrame(rows, columns=result.keys())
            masked_df, masked_cols = get_data_masker().mask_dataframe(df)
            md_output = masked_df.to_markdown(index=False)
            record_active_result(
                ActiveResultMeta(
                    columns=tuple(str(c) for c in masked_df.columns),
                    row_count=len(masked_df),
                    is_truncated=is_truncated,
                    preview_markdown=md_output[:4000],
                )
            )
            _log_sql_audit(
                safe_sql,
                status="ok",
                row_count=len(masked_df),
                masked_cols=masked_cols,
            )
            return md_output
    except Exception as e:
        if cancel_handle is not None and cancel_handle.is_cancelled:
            logger.warning(f"SQL 执行因用户取消而中断: {e}")
            _log_sql_audit(safe_sql, status="cancelled", error=str(e))
            return "查询已被用户取消。"
        logger.error(f"SQL 执行错误: {e}")
        _log_sql_audit(safe_sql, status="error", error=str(e))
        return f"数据库错误: {str(e)}。请检查表名和字段名是否存在。"
    finally:
        if cancel_handle is not None and conn_id is not None:
            cancel_handle.unregister_connection(conn_id)
