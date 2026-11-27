"""TODO-06 阶段一：极简数据库权限表、RAG 前置过滤、SQL AST 硬校验与独立脱敏测试"""

from __future__ import annotations

import anyio
import pandas as pd
import pytest
from sqlalchemy import create_engine, inspect, text
from sqlalchemy.orm import sessionmaker

from exceptions import SQLValidationError
from db.models import Base, RolePermission, TableAsset, User
from db.permission_init import ensure_permission_schema_and_seed
from rag.retriever import SchemaRetriever
from security.context import UserContext, bind_user_context, get_current_user_context
from security.data_masking import DataMasker
from security.permissions import DatabasePolicyEngine, PermissionPolicy
from security.sql_validator import validate_sql


def test_permission_seed_and_legacy_users_upgrade():
    """验证新权限表幂等初始化，以及对缺少 role/attributes 的旧 users 表自动补列。"""
    sqlite_engine = create_engine("sqlite:///:memory:")
    with sqlite_engine.begin() as conn:
        conn.execute(
            text(
                """
                CREATE TABLE users (
                    id INTEGER PRIMARY KEY AUTOINCREMENT,
                    username VARCHAR(50) NOT NULL UNIQUE,
                    password_hash VARCHAR(255) NOT NULL,
                    created_at DATETIME
                )
                """
            )
        )
        conn.execute(
            text(
                "INSERT INTO users (username, password_hash) VALUES ('legacy_u', 'hash')"
            )
        )

    ensure_permission_schema_and_seed(bind_engine=sqlite_engine)
    # 二次调用应完全幂等
    ensure_permission_schema_and_seed(bind_engine=sqlite_engine)

    insp = inspect(sqlite_engine)
    user_cols = {c["name"] for c in insp.get_columns("users")}
    assert {"role", "attributes"}.issubset(user_cols)

    session_factory = sessionmaker(bind=sqlite_engine)
    with session_factory() as db:
        legacy = db.query(User).filter(User.username == "legacy_u").first()
        assert legacy is not None
        assert legacy.role == "admin"

        assert db.query(TableAsset).count() == 16
        assert db.query(RolePermission).count() == 4


def test_database_policy_engine_roles_deny_and_hidden_columns():
    """验证 DatabasePolicyEngine 按域授权、单表 deny 排除、隐藏列与系统表隔离。"""
    sqlite_engine = create_engine("sqlite:///:memory:")
    ensure_permission_schema_and_seed(bind_engine=sqlite_engine)
    session_factory = sessionmaker(bind=sqlite_engine)

    with session_factory() as db:
        # 为 sales_analyst 增加 Customer 隐藏列，并单独 deny InvoiceLine
        db.add(
            RolePermission(
                role="sales_analyst",
                resource_type="table",
                resource_name="Customer",
                effect="allow",
                hidden_columns=["Fax", "Address"],
            )
        )
        db.add(
            RolePermission(
                role="sales_analyst",
                resource_type="table",
                resource_name="InvoiceLine",
                effect="deny",
            )
        )
        db.commit()

    engine_policy = DatabasePolicyEngine(session_factory=session_factory)

    admin_policy = engine_policy.get_policy(UserContext(1, "u_admin", "admin"))
    assert "Employee" in admin_policy.allowed_tables
    assert "Customer" in admin_policy.allowed_tables
    assert not admin_policy.is_table_allowed("users")
    assert not admin_policy.is_table_allowed("table_assets")
    assert not admin_policy.is_table_allowed("role_permissions")

    sales_policy = engine_policy.get_policy(UserContext(2, "u_sales", "sales_analyst"))
    assert sales_policy.is_table_allowed("Customer")
    assert sales_policy.is_table_allowed("Invoice")
    assert not sales_policy.is_table_allowed("InvoiceLine")
    assert not sales_policy.is_table_allowed("Employee")
    assert sales_policy.get_hidden_columns("Customer") == frozenset({"fax", "address"})

    viewer_policy = engine_policy.get_policy(UserContext(3, "u_view", "catalog_viewer"))
    assert viewer_policy.is_table_allowed("Album")
    assert not viewer_policy.is_table_allowed("Customer")


def test_sql_validator_dynamic_policy_cte_and_hidden_columns():
    """验证 SQL AST 校验：CTE 豁免、无权表拦截、系统表拦截、hidden_columns 与 SELECT * 防护。"""
    policy = PermissionPolicy(
        role="sales_analyst",
        allowed_tables=frozenset({"Customer", "Invoice"}),
        hidden_columns_by_table={"customer": frozenset({"address", "fax"})},
    )

    # 1. 合法查询 + CTE 虚拟别名应放行
    validate_sql(
        "WITH cust_orders AS (SELECT CustomerId, Total FROM Invoice) "
        "SELECT c.FirstName, co.Total FROM Customer c JOIN cust_orders co ON c.CustomerId = co.CustomerId",
        policy=policy,
    )

    # 2. 涉及 hidden_columns 的表允许 COUNT(*)
    validate_sql("SELECT COUNT(*) FROM Customer", policy=policy)

    # 3. 涉及 hidden_columns 的表禁止 SELECT * 与 c.*
    with pytest.raises(SQLValidationError):
        validate_sql("SELECT * FROM Customer LIMIT 5", policy=policy)
    with pytest.raises(SQLValidationError):
        validate_sql("SELECT c.* FROM Customer c LIMIT 5", policy=policy)

    # 4. 直接引用 hidden_columns 必须被拦截
    with pytest.raises(SQLValidationError):
        validate_sql("SELECT FirstName, Address FROM Customer LIMIT 5", policy=policy)

    # 5. 无权业务表与新系统表必须被拦截
    with pytest.raises(SQLValidationError):
        validate_sql("SELECT * FROM Employee LIMIT 5", policy=policy)
    with pytest.raises(SQLValidationError):
        validate_sql("SELECT * FROM table_assets LIMIT 5", policy=policy)
    with pytest.raises(SQLValidationError):
        validate_sql("SELECT * FROM role_permissions LIMIT 5", policy=policy)


def test_rag_retriever_prefiltering_with_mock_collection():
    """验证 RAG 混合检索前置过滤：无权表高分时不会挤占白名单表召回。"""

    class _FakeCollection:
        def __init__(self):
            self.last_where = None

        def query(self, query_texts, n_results=5, where=None):
            self.last_where = where
            allowed = set()
            if where and "table_name" in where and "$in" in where["table_name"]:
                allowed = set(where["table_name"]["$in"])
            ids = [t for t in ["Employee", "Invoice", "Customer", "Album"] if not allowed or t in allowed]
            return {"ids": [ids[:n_results]]}

    retriever = SchemaRetriever.__new__(SchemaRetriever)
    retriever.collection = _FakeCollection()
    retriever.all_ids = ["Employee", "Invoice", "Customer", "Album", "users", "role_permissions"]
    retriever.all_documents = [
        "Table: Employee\nColumns:\n- EmployeeId\n- Phone",
        "Table: Invoice\nColumns:\n- InvoiceId\n- Total",
        "Table: Customer\nColumns:\n- CustomerId\n- FirstName",
        "Table: Album\nColumns:\n- AlbumId\n- Title",
        "Table: users\nColumns:\n- username\n- password_hash",
        "Table: role_permissions\nColumns:\n- role\n- resource_name",
    ]
    from rank_bm25 import BM25Okapi

    retriever.bm25 = BM25Okapi([retriever._tokenize(doc) for doc in retriever.all_documents])

    results = retriever.retrieve_related_schemas(
        "Employee Phone",
        n_results=2,
        allowed_tables=frozenset({"Album", "Invoice"}),
    )
    assert set(results).issubset({"Album", "Invoice"})
    assert "Employee" not in results
    assert "users" not in results
    assert retriever.collection.last_where == {"table_name": {"$in": ["Album", "Invoice"]}}


def test_independent_data_masker():
    """验证独立脱敏模块（与用户解耦）：常见敏感列脱敏、跳过聚合计数、支持总开关。"""
    masker = DataMasker(enabled=True)
    df = pd.DataFrame(
        [
            {
                "FirstName": "Alice",
                "Phone": "13812345678",
                "Email": "alice@example.com",
                "id_card": "110101199001011234",
                "bank_card": "6222021234567890",
                "api_token": "sk-1234567890abcdef",
                "phone_count": 42,
            }
        ]
    )
    masked_df, masked_cols = masker.mask_dataframe(df)
    assert masked_df.loc[0, "FirstName"] == "Alice"
    assert masked_df.loc[0, "Phone"] == "138****5678"
    assert masked_df.loc[0, "Email"] == "a***@example.com"
    assert masked_df.loc[0, "id_card"] == "1101**********1234"
    assert masked_df.loc[0, "bank_card"] == "****7890"
    assert masked_df.loc[0, "api_token"] == "***REDACTED***"
    assert masked_df.loc[0, "phone_count"] == 42
    assert set(masked_cols) == {"Phone", "Email", "id_card", "bank_card", "api_token"}

    disabled_masker = DataMasker(enabled=False)
    raw_df, raw_cols = disabled_masker.mask_dataframe(df)
    assert raw_df.loc[0, "Phone"] == "13812345678"
    assert raw_cols == []


def test_user_context_propagation_across_anyio_threads():
    """验证 UserContext 在 anyio.to_thread.run_sync 并发线程中安全隔离透传。"""

    async def _run():
        def _read_in_worker():
            ctx = get_current_user_context()
            return ctx.user_id if ctx else None, ctx.role if ctx else None

        with bind_user_context(UserContext(101, "u1", "sales_analyst")):
            res = await anyio.to_thread.run_sync(_read_in_worker)
            assert res == (101, "sales_analyst")
        assert get_current_user_context() is None

    anyio.run(_run)
