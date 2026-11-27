"""SQL 执行器模块

负责执行经过安全校验的 SQL 查询，并将结果格式化为 Markdown 表格。
"""

from sqlalchemy import text
from db.engine import engine
from security.sql_validator import ensure_select_limit, validate_sql
from exceptions import SQLValidationError, DatabaseExecutionError
from loguru import logger
import pandas as pd


def execute_query(sql_query: str, max_rows: int = 20) -> str:
    """
    安全执行 SQL 查询并返回 Markdown 格式结果。

    流程：sqlglot AST 校验 → 自动 LIMIT 注入 → 超时保护执行 → 截断 → Markdown 格式化
    """
    # 1. 安全校验
    try:
        validate_sql(sql_query)
    except SQLValidationError as e:
        return f"错误: {e}"

    safe_sql = ensure_select_limit(sql_query, default_limit=max(max_rows, 50))

    # 2. 执行查询（带 MySQL 语句级超时保护）
    try:
        with engine.connect() as connection:
            try:
                connection.execute(text("SET SESSION max_execution_time = 5000"))
            except Exception:
                pass
            result = connection.execute(text(safe_sql))
            rows = result.fetchmany(max_rows)

            if not rows:
                return "未找到结果。"

            df = pd.DataFrame(rows, columns=result.keys())
            return df.to_markdown(index=False)
    except Exception as e:
        logger.error(f"SQL 执行错误: {e}")
        return f"数据库错误: {str(e)}。请检查表名和字段名是否存在。"
