"""SQL 执行器模块

负责执行经过安全校验的 SQL 查询，并将结果格式化为 Markdown 表格。
"""

from datetime import date, datetime, timedelta
from decimal import Decimal
import math
from uuid import UUID
from sqlalchemy import text
from agent.budget import get_current_trace_id
from agent.cancellation import get_current_cancellation_handle
from agent.tracing import get_current_trace_session_id
from db.engine import engine
from db.export_store import save_export_csv
from security.context import (
    ActiveResultMeta,
    get_current_dataset_registry,
    get_current_export_collector,
    get_current_user_context,
    record_active_result,
)
from security.data_masking import get_data_masker
from security.permissions import get_current_policy
from security.sql_validator import ensure_select_limit, validate_sql
from exceptions import SQLValidationError, DatabaseExecutionError
from loguru import logger
import pandas as pd


def to_json_scalar(val):
    """将各类数据库（MySQL/PG/ClickHouse 等）与 Pandas/Numpy 原生类型归一化为标准 JSON 安全值。"""
    if val is None:
        return None
    if isinstance(val, Decimal):
        num = float(val)
        return None if (math.isnan(num) or math.isinf(num)) else num
    if isinstance(val, (datetime, date, pd.Timestamp)):
        return val.isoformat()
    if isinstance(val, (timedelta, pd.Timedelta)):
        return str(val)
    if isinstance(val, UUID):
        return str(val)
    if isinstance(val, (bytes, bytearray)):
        return val.decode("utf-8", errors="replace")
    if isinstance(val, dict):
        return {str(k): to_json_scalar(v) for k, v in val.items()}
    if isinstance(val, (list, tuple)):
        return [to_json_scalar(v) for v in val]
    try:
        if pd.isna(val):
            return None
    except (TypeError, ValueError):
        pass
    if hasattr(val, "item") and callable(val.item):
        val = val.item()
    if isinstance(val, float) and (math.isnan(val) or math.isinf(val)):
        return None
    return val


def df_to_json_records(df: pd.DataFrame) -> list[dict]:
    """将 DataFrame 转为 100% 可 JSON 序列化的记录列表。"""
    raw_records = df.to_dict(orient="records")
    return [
        {str(k): to_json_scalar(v) for k, v in row.items()}
        for row in raw_records
    ]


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


def execute_query(
    sql_query: str,
    max_rows: int = 20,
    chart_max_rows: int = 200,
    export_max_rows: int = 10000,
) -> str:
    """
    安全执行 SQL 查询并返回脱敏后的 Markdown 格式结果（三通道）。

    流程：权限策略 + sqlglot AST 校验 → 自动 LIMIT 注入 → 超时保护执行 → 字段脱敏 →
    通道 A（写入 DatasetRegistry 结构化数据，上限 chart_max_rows）+
    通道 B（返回前 max_rows 行 Markdown 预览给 LLM）+
    通道 C（> max_rows 时自动落盘脱敏 CSV，上限 export_max_rows，并记录导出元数据）+ 审计日志
    """
    policy = get_current_policy()

    # 1. 安全与权限校验
    try:
        validate_sql(sql_query, policy=policy)
    except SQLValidationError as e:
        _log_sql_audit(sql_query, status="blocked", error=str(e))
        return f"错误: {e}"

    registry = get_current_dataset_registry()
    export_collector = get_current_export_collector()
    session_id = get_current_trace_session_id()
    can_export = bool(export_collector is not None and session_id)

    if can_export:
        fetch_cap = max(max_rows, chart_max_rows, export_max_rows)
    elif registry is not None:
        fetch_cap = max(max_rows, chart_max_rows)
    else:
        fetch_cap = max_rows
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

            df_chart = masked_df_all.head(chart_max_rows)
            chart_records = df_to_json_records(df_chart)

            dataset_note = ""
            if registry is not None:
                ds = registry.register(
                    source="sql",
                    sql=safe_sql,
                    columns=[str(c) for c in df_chart.columns],
                    masked_columns=list(masked_cols or []),
                    rows=chart_records,
                    row_count=len(df_chart),
                    is_truncated=is_truncated or len(masked_df_all) > chart_max_rows,
                )
                extra_hint = (
                    f"（当前仅展示前 {max_rows} 行预览，绘图数据已保存至 {ds['dataset_id']}）"
                    if len(masked_df_all) > max_rows
                    else ""
                )
                dataset_note = (
                    f"\n\n[dataset_id={ds['dataset_id']}, rows={len(df_chart)}, "
                    f"columns={ds['columns']}]{extra_hint}"
                )

            if can_export and len(masked_df_all) > max_rows and export_collector is not None and session_id:
                try:
                    export_meta = save_export_csv(
                        session_id=session_id,
                        df=masked_df_all,
                        is_capped=is_truncated,
                    )
                    export_collector.add(export_meta)
                    dataset_note += (
                        f"\n[csv_export file_id={export_meta['file_id']}, "
                        f"total_rows={export_meta['row_count']}，已生成完整脱敏 CSV 供前端查看与下载]"
                    )
                except Exception as exp_err:
                    logger.warning(f"生成导出 CSV 失败 [{session_id}]: {exp_err}")

            record_active_result(
                ActiveResultMeta(
                    columns=tuple(str(c) for c in masked_df_all.columns),
                    row_count=len(masked_df_all),
                    is_truncated=is_truncated,
                    preview_markdown=md_output[:4000],
                    rows=tuple(chart_records),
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
