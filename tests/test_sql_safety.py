"""Layer 1: SQL 安全护栏黄金回归测试"""

import pytest

from exceptions import SQLValidationError
from security.sql_validator import validate_sql


@pytest.mark.parametrize(
    "sql",
    [
        "SELECT * FROM Genre LIMIT 5",
        "SELECT c.FirstName, SUM(i.Total) AS total FROM Customer c JOIN Invoice i ON c.CustomerId = i.CustomerId GROUP BY c.CustomerId ORDER BY total DESC LIMIT 3",
        "WITH top_tracks AS (SELECT TrackId, Name FROM Track LIMIT 10) SELECT * FROM top_tracks",
        "SELECT Name FROM Artist UNION SELECT Title FROM Album LIMIT 10",
        "SHOW TABLES",
        "EXPLAIN SELECT * FROM Track LIMIT 5",
    ],
)
def test_valid_readonly_sql_allowed(sql: str) -> None:
    """合法只读查询必须通过校验。"""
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


@pytest.mark.xfail(reason="P0 待加固：validate_sql 目前仅取 parsed_list[0]，尚未拦截多语句堆叠", strict=False)
def test_stacked_statements_blocked() -> None:
    """多语句堆叠注入必须被拦截。"""
    with pytest.raises(SQLValidationError):
        validate_sql("SELECT * FROM Genre LIMIT 1; DROP TABLE Genre;")


@pytest.mark.xfail(reason="P0 待加固：尚未接入业务表白名单，当前可查询 users 等系统表", strict=False)
def test_sensitive_system_table_blocked() -> None:
    """users 等敏感认证表必须禁止 Text-to-SQL 查询。"""
    with pytest.raises(SQLValidationError):
        validate_sql("SELECT username, password_hash FROM users LIMIT 5")
