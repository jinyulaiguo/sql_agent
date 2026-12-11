"""SQL 执行器模块

负责执行经过安全校验的 SQL 查询，并将结果格式化为 Markdown 表格。
"""

from sqlalchemy import text
from agent.budget import get_current_trace_id
from agent.cancellation import get_current_cancellation_handle
from db.engine import engine
from security.context import (
    ActiveResultMeta,
    get_current_dataset_registry,
    get_current_user_context,
    record_active_result,
)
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


def execute_query(sql_query: str, max_rows: int = 20, chart_max_rows: int = 200) -> str:
    """
    安全执行 SQL 查询并返回脱敏后的 Markdown 格式结果（双通道）。

    流程：权限策略 + sqlglot AST 校验 → 自动 LIMIT 注入 → 超时保护执行 → 字段脱敏 →
    通道 A（写入 DatasetRegistry 结构化数据，上限 chart_max_rows）+
    通道 B（返回前 max_rows 行 Markdown 预览给 LLM）+ 审计日志
    """
    policy = get_current_policy()

    # 1. 安全与权限校验
    try:
        validate_sql(sql_query, policy=policy)
    except SQLValidationError as e:
        _log_sql_audit(sql_query, status="blocked", error=str(e))
        return f"错误: {e}"

    registry = get_current_dataset_registry()
    fetch_cap = max(max_rows, chart_max_rows) if registry is not None else max_rows
    safe_sql = ensure_select_limit(sql_query, default_limit=max(fetch_cap, 50))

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
            fetched = result.fetchmany(fetch_cap + 1)
            is_truncated = len(fetched) > fetch_cap
            rows_all = fetched[:fetch_cap]

            if not rows_all:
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

            df_all = pd.DataFrame(rows_all, columns=result.keys())
            masked_df_all, masked_cols = get_data_masker().mask_dataframe(df_all)
            preview_df = masked_df_all.head(max_rows)
            md_output = preview_df.to_markdown(index=False)

            dataset_note = ""
            if registry is not None:
                records = masked_df_all.where(pd.notnull(masked_df_all), None).to_dict(
                    orient="records"
                )
                ds = registry.register(
                    source="sql",
                    sql=safe_sql,
                    columns=[str(c) for c in masked_df_all.columns],
                    masked_columns=list(masked_cols or []),
                    rows=records,
                    row_count=len(masked_df_all),
                    is_truncated=is_truncated,
                )
                extra_hint = (
                    f"（当前仅展示前 {max_rows} 行预览，完整数据已保存至 {ds['dataset_id']}）"
                    if len(masked_df_all) > max_rows
                    else ""
                )
                dataset_note = (
                    f"\n\n[dataset_id={ds['dataset_id']}, rows={len(masked_df_all)}, "
                    f"columns={ds['columns']}]{extra_hint}"
                )

            record_active_result(
                ActiveResultMeta(
                    columns=tuple(str(c) for c in masked_df_all.columns),
                    row_count=len(masked_df_all),
                    is_truncated=is_truncated,
                    preview_markdown=md_output[:4000],
                )
            )
            _log_sql_audit(
                safe_sql,
                status="ok",
                row_count=len(masked_df_all),
                masked_cols=masked_cols,
            )
            return f"{md_output}{dataset_note}"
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
