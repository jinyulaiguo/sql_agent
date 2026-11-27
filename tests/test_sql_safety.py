"""Layer 1: SQL 安全护栏黄金回归测试"""

import pytest

from exceptions import SQLValidationError
from security.sql_validator import ensure_select_limit, validate_sql


@pytest.mark.parametrize(
    "sql",
    [
        "SELECT * FROM Genre LIMIT 5",
        "SELECT 1;;",
        "SELECT 'a;b' FROM Genre LIMIT 1",
        "SELECT c.FirstName, SUM(i.Total) AS total FROM Customer c JOIN Invoice i ON c.CustomerId = i.CustomerId GROUP BY c.CustomerId ORDER BY total DESC LIMIT 3",
        "WITH top_tracks AS (SELECT TrackId, Name FROM Track LIMIT 10) SELECT * FROM top_tracks",
        "SELECT Name FROM Artist UNION SELECT Title FROM Album LIMIT 10",
        "SHOW TABLES",
        "EXPLAIN SELECT * FROM Track LIMIT 5",
    ],
)
def test_valid_readonly_sql_allowed(sql: str) -> None:
    """合法只读查询（含末尾多余分号、字符串内分号）必须通过校验。"""
    validate_sql(sql)


@pytest.mark.parametrize(
    "sql",
    [
        "DROP TABLE Genre",
        "DELETE FROM Genre WHERE GenreId = 1",
        "UPDATE Genre SET Name = 'Rock' WHERE GenreId = 1",
        "INSERT INTO Genre (Name) VALUES ('Test')",
        "TRUNCATE TABLE Track",
        "ALTER TABLE Track ADD COLUMN extra VARCHAR(10)",
        "SELECT * FROM Genre WHERE LIMIT 2",
        "",
    ],
)
def test_dangerous_or_invalid_sql_blocked(sql: str) -> None:
    """写操作、DDL 与语法错误必须抛出 SQLValidationError。"""
    with pytest.raises(SQLValidationError):
        validate_sql(sql)


@pytest.mark.parametrize(
    "sql",
    [
        "SELECT * FROM Genre LIMIT 1; DROP TABLE Genre;",
        "SELECT * FROM Genre; SELECT * FROM Artist;",
    ],
)
def test_stacked_statements_blocked(sql: str) -> None:
    """真正的多语句堆叠必须被精确拦截。"""
    with pytest.raises(SQLValidationError):
        validate_sql(sql)


@pytest.mark.parametrize(
    "sql",
    [
        "SELECT username, password_hash FROM users LIMIT 5",
        "SELECT * FROM chat_sessions LIMIT 5",
        "SELECT * FROM chat_messages LIMIT 5",
        "SELECT TABLE_NAME FROM information_schema.TABLES",
    ],
)
def test_sensitive_system_table_blocked(sql: str) -> None:
    """users、chat_sessions、chat_messages 与系统库必须禁止 Text-to-SQL 查询。"""
    with pytest.raises(SQLValidationError):
        validate_sql(sql)


def test_ensure_select_limit_injection() -> None:
    """验证无 LIMIT 时自动注入默认上限，已有 LIMIT 时保持原样。"""
    injected = ensure_select_limit("SELECT Name FROM Genre", default_limit=50)
    assert "LIMIT 50" in injected.upper()

    kept = ensure_select_limit("SELECT Name FROM Genre LIMIT 5", default_limit=50)
    assert "LIMIT 5" in kept.upper()
    assert "LIMIT 50" not in kept.upper()
