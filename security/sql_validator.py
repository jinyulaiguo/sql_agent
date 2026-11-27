"""SQL 安全校验模块

使用 sqlglot 将 SQL 解析为 AST，实施严格的安全准入检查。
仅允许单条只读查询，拦截写操作、多语句堆叠及敏感系统表访问。
"""

import sqlglot
from loguru import logger
from sqlglot import exp

from exceptions import SQLValidationError

# 暂行静态屏蔽的敏感表与系统库（后续将升级为独立用户权限模块动态下发）
PROTECTED_TABLES = frozenset({"users", "chat_sessions", "chat_messages"})
PROTECTED_SCHEMAS = frozenset({"information_schema", "mysql", "performance_schema", "sys"})


def validate_sql(sql_query: str) -> None:
    """
    校验 SQL 是否为安全的单条只读查询。
    支持 SELECT, UNION, WITH (CTE), SHOW, DESCRIBE, EXPLAIN。
    拦截多语句堆叠、所有写操作及受保护的认证/会话/系统表。
    """
    if not sql_query or not sql_query.strip():
        raise SQLValidationError("SQL 不能为空。")

    try:
        parsed_list = sqlglot.parse(sql_query, read="mysql")
        # 过滤末尾多余分号产生的 None 空语句（如 "SELECT 1;;"）
        statements = [stmt for stmt in parsed_list if stmt is not None]
        if not statements:
            raise SQLValidationError("无法解析 SQL。")
        if len(statements) > 1:
            raise SQLValidationError("出于安全考虑，禁止一次执行多条 SQL 语句。")
        parsed = statements[0]
    except sqlglot.errors.ParseError as e:
        logger.warning(f"SQL 语法解析失败: {e}")
        raise SQLValidationError(f"SQL 语法错误: {e}。请检查 SQL 拼写。")

    # 1. 顶层语句白名单
    allowed_types = (
        exp.Select,
        exp.Union,
        exp.Show,
        exp.Describe,
        exp.Query,
    )

    if not isinstance(parsed, allowed_types):
        logger.warning(f"由于操作类型 {type(parsed)} 被拦截: {sql_query[:50]}...")
        raise SQLValidationError(
            "为确保安全，只允许执行只读查询（SELECT, UNION, WITH 等）。"
            "禁止数据修改或结构定义操作。"
        )

    # 2. 全树扫描黑名单 (防止嵌套或绕过)
    forbidden_types = (
        exp.Insert,
        exp.Update,
        exp.Delete,
        exp.Drop,
        exp.Alter,
        exp.Create,
        exp.Set,
        exp.Command,
    )

    for node in parsed.find_all(forbidden_types):
        logger.warning(f"检测到非法操作节点 {type(node)}: {sql_query[:50]}...")
        raise SQLValidationError(f"检测到非法操作: {type(node).__name__}，出于安全原因已被拦截。")

    # 3. 敏感系统表与系统库拦截
    for table_node in parsed.find_all(exp.Table):
        table_name = (table_node.name or "").strip("`").lower()
        schema_name = (table_node.db or "").strip("`").lower()
        if schema_name in PROTECTED_SCHEMAS:
            logger.warning(f"拦截系统库访问: {schema_name}.{table_name}")
            raise SQLValidationError(f"无权访问系统数据库: {schema_name}")
        if table_name in PROTECTED_TABLES:
            logger.warning(f"拦截敏感表访问: {table_name}")
            raise SQLValidationError(f"无权访问受保护的系统表: {table_name}")

    logger.debug(f"SQL 安全校验通过: {sql_query[:80]}...")


def ensure_select_limit(sql_query: str, default_limit: int = 50) -> str:
    """
    若顶层为 SELECT / UNION 且未显式指定 LIMIT，则通过 AST 自动注入 LIMIT，
    防止全表扫描导致内存溢出。
    """
    try:
        parsed_list = [s for s in sqlglot.parse(sql_query, read="mysql") if s is not None]
        if len(parsed_list) != 1:
            return sql_query
        stmt = parsed_list[0]
        if isinstance(stmt, (exp.Select, exp.Union)) and stmt.args.get("limit") is None:
            stmt = stmt.limit(default_limit)
            return stmt.sql(dialect="mysql")
    except Exception as e:
        logger.debug(f"自动注入 LIMIT 跳过: {e}")
    return sql_query
