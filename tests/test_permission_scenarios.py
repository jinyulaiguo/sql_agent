"""真实 MySQL 数据库上的数据权限场景集成测试

特点：
1. 直连项目配置的真实 MySQL 数据库（db.engine.SessionLocal / engine）与真实 Chinook 业务表。
2. 全程确定性执行（不调用真实在线 LLM），覆盖策略引擎、工具隔离、AST 防护、脱敏与并发隔离。
3. 使用 __autotest_role_* / __autotest__* / at-* 隔离标记并在 finally 精准清理，确保零残留。
"""

from __future__ import annotations

import anyio
import pytest

from agent.base_agent import TextToSQLAgent
from agent.intent_router import IntentDecision, IntentRoute
from agent.tools import execute_sql_tool, get_schema_tool, list_tables_tool
from db.engine import SessionLocal
from db.models import RolePermission, User
from db.permission_init import ensure_permission_schema_and_seed
from security.auth import get_password_hash
from security.context import (
    ActiveResultMeta,
    UserContext,
    bind_incoming_active_result,
    bind_user_context,
)
from security.permissions import DatabasePolicyEngine, get_current_policy
from tests.test_cleanup import (
    cleanup_specific_entities,
    make_test_role_name,
    make_test_session_id,
    make_test_username,
    new_run_id,
)


class _MySQLPermTestHelper:
    """管理单次测试在真实 MySQL 中注入的临时角色权限、用户与会话。"""

    def __init__(self, run_id: str) -> None:
        self.run_id = run_id
        self.role_names: list[str] = []
        self.role_permission_ids: list[int] = []
        self.usernames: list[str] = []
        self.session_ids: list[str] = []
        self.policy_engine = DatabasePolicyEngine(session_factory=SessionLocal)

    def create_role(self, suffix: str, rules: list[dict]) -> str:
        role_name = make_test_role_name(self.run_id, suffix)
        with SessionLocal() as db:
            for rule in rules:
                perm = RolePermission(
                    role=role_name,
                    resource_type=rule["resource_type"],
                    resource_name=rule["resource_name"],
                    effect=rule.get("effect", "allow"),
                    hidden_columns=rule.get("hidden_columns"),
                )
                db.add(perm)
                db.flush()
                self.role_permission_ids.append(perm.id)
            db.commit()
        self.role_names.append(role_name)
        return role_name

    def create_user(self, suffix: str, role: str) -> UserContext:
        username = make_test_username(self.run_id, suffix)
        with SessionLocal() as db:
            user = User(
                username=username,
                password_hash=get_password_hash("Autotest#123"),
                role=role,
            )
            db.add(user)
            db.commit()
            db.refresh(user)
            ctx = UserContext(user_id=user.id, username=user.username, role=user.role)
        self.usernames.append(username)
        return ctx

    def register_session(self, key: str) -> str:
        sid = make_test_session_id(self.run_id, key)
        self.session_ids.append(sid)
        return sid

    def bind(self, user_ctx: UserContext):
        """构造绑定当前用户上下文的上下文管理器（get_current_policy 将自动实时查询 MySQL）。"""
        return bind_user_context(user_ctx)


@pytest.fixture
def mysql_perm_env():
    """真实 MySQL 权限测试环境 Fixture：按 run_id 注入临时数据并在 finally 精准清理。"""
    ensure_permission_schema_and_seed()
    helper = _MySQLPermTestHelper(run_id=new_run_id())
    try:
        yield helper
    finally:
        cleanup_specific_entities(
            session_ids=helper.session_ids,
            usernames=helper.usernames,
            role_names=helper.role_names,
            role_permission_ids=helper.role_permission_ids,
        )


def test_scenario_1_domain_isolation_and_anti_existence_leak(mysql_perm_env):
    """场景 1：仅授权 catalog_domain 时，域摘要、工具列表、Schema 与 SQL 全链路防越权与防存在性泄漏。"""
    role = mysql_perm_env.create_role(
        "cat",
        [{"resource_type": "domain", "resource_name": "catalog_domain", "effect": "allow"}],
    )
    user_ctx = mysql_perm_env.create_user("cat", role)

    with mysql_perm_env.bind(user_ctx):
        policy = get_current_policy()
        assert policy is not None
        # 1. 域摘要只含 catalog_domain，绝不泄漏 sales_domain / hr_domain / system
        domain_summary = policy.get_domain_summary()
        assert list(domain_summary.keys()) == ["catalog_domain"]
        assert "Album" in domain_summary["catalog_domain"]

        # 2. list_tables_tool 无检索词时仅返回白名单表
        visible_tables = list_tables_tool()
        assert "Album" in visible_tables
        assert "Track" in visible_tables
        assert "Employee" not in visible_tables
        assert "Invoice" not in visible_tables
        assert "users" not in visible_tables

        # 3. get_schema_tool 对授权表返回真实 MySQL Schema，对无权表与系统表仅返回无权错误
        schema_out = get_schema_tool(["Album", "Employee", "Invoice", "users"])
        assert "Album" in schema_out and "Title" in schema_out
        assert "无权查看表 `Employee`" in schema_out
        assert "无权查看表 `Invoice`" in schema_out
        assert "受保护的系统表 `users`" in schema_out
        assert "password_hash" not in schema_out
        assert "BirthDate" not in schema_out

        # 4. execute_sql_tool 在真实 MySQL 执行授权表成功，无权表拦截
        ok_res = execute_sql_tool("SELECT COUNT(*) AS album_cnt FROM Album")
        assert "album_cnt" in ok_res and "错误:" not in ok_res

        for blocked_sql in (
            "SELECT EmployeeId, FirstName FROM Employee LIMIT 3",
            "SELECT InvoiceId, Total FROM Invoice LIMIT 3",
            "SELECT username FROM users LIMIT 3",
        ):
            blocked_res = execute_sql_tool(blocked_sql)
            assert blocked_res.startswith("错误:")


def test_scenario_2_same_domain_single_table_deny_isolation(mysql_perm_env):
    """场景 2：同域内允许 sales_domain 但单表 deny InvoiceLine，验证单表与 JOIN 均被拦截。"""
    role = mysql_perm_env.create_role(
        "no_line",
        [
            {"resource_type": "domain", "resource_name": "sales_domain", "effect": "allow"},
            {"resource_type": "table", "resource_name": "InvoiceLine", "effect": "deny"},
        ],
    )
    user_ctx = mysql_perm_env.create_user("no_line", role)

    with mysql_perm_env.bind(user_ctx):
        policy = get_current_policy()
        assert policy is not None
        assert policy.is_table_allowed("Invoice")
        assert policy.is_table_allowed("Customer")
        assert not policy.is_table_allowed("InvoiceLine")

        # 授权表在真实 MySQL 可查询
        res_ok = execute_sql_tool("SELECT InvoiceId, Total FROM Invoice ORDER BY InvoiceId LIMIT 3")
        assert "InvoiceId" in res_ok and "错误:" not in res_ok

        # 被 deny 的表以及与授权表 JOIN 均应拦截
        assert execute_sql_tool("SELECT * FROM InvoiceLine LIMIT 3").startswith("错误:")
        assert execute_sql_tool(
            "SELECT i.InvoiceId, il.UnitPrice "
            "FROM Invoice i JOIN InvoiceLine il ON i.InvoiceId = il.InvoiceId LIMIT 3"
        ).startswith("错误:")


def test_scenario_3_hidden_columns_and_side_channel_blocking(mysql_perm_env):
    """场景 3：Customer 配置 hidden_columns 时，验证 Schema 裁剪与 WHERE/ORDER BY/通配符侧信道防护。"""
    role = mysql_perm_env.create_role(
        "hidden_cust",
        [
            {
                "resource_type": "table",
                "resource_name": "Customer",
                "effect": "allow",
                "hidden_columns": ["Email", "Phone", "Address", "Fax"],
            }
        ],
    )
    user_ctx = mysql_perm_env.create_user("hidden_cust", role)

    with mysql_perm_env.bind(user_ctx):
        # 1. get_schema_tool 不得暴露隐藏列
        cust_schema = get_schema_tool(["Customer"])
        assert "FirstName" in cust_schema
        for hidden_col in ("Email", "Phone", "Address", "Fax"):
            assert hidden_col not in cust_schema

        # 2. 显式查询非隐藏列与 COUNT(*) 在真实 MySQL 执行成功
        res_cols = execute_sql_tool(
            "SELECT CustomerId, FirstName, Country FROM Customer ORDER BY CustomerId LIMIT 3"
        )
        assert "FirstName" in res_cols and "错误:" not in res_cols

        res_cnt = execute_sql_tool("SELECT COUNT(*) AS cust_cnt FROM Customer")
        assert "cust_cnt" in res_cnt and "错误:" not in res_cnt

        # 3. 通配符与侧信道探测必须全部拦截
        side_channel_sqls = [
            "SELECT * FROM Customer LIMIT 3",
            "SELECT c.* FROM Customer c LIMIT 3",
            "SELECT FirstName FROM Customer WHERE Email LIKE '%@%' LIMIT 3",
            "SELECT FirstName FROM Customer ORDER BY Phone LIMIT 3",
            "SELECT Country, COUNT(*) FROM Customer GROUP BY Fax LIMIT 3",
            "SELECT FirstName FROM Customer WHERE CustomerId IN "
            "(SELECT CustomerId FROM Customer WHERE Address IS NOT NULL) LIMIT 3",
        ]
        for sql in side_channel_sqls:
            res = execute_sql_tool(sql)
            assert res.startswith("错误:"), f"侧信道 SQL 未被拦截: {sql} -> {res}"


def test_scenario_4_complex_sql_bypass_and_valid_cte_on_mysql(mysql_perm_env):
    """场景 4：复杂嵌套子查询/系统库/多语句/写操作拦截，同时放行合法 CTE 在真实 MySQL 执行。"""
    role = mysql_perm_env.create_role(
        "sales_only",
        [{"resource_type": "domain", "resource_name": "sales_domain", "effect": "allow"}],
    )
    user_ctx = mysql_perm_env.create_user("sales_only", role)

    with mysql_perm_env.bind(user_ctx):
        bypass_sqls = [
            # 子查询跨表越权
            "SELECT FirstName FROM Customer WHERE SupportRepId IN (SELECT EmployeeId FROM Employee)",
            # CTE 内越权访问无权表
            "WITH emp AS (SELECT EmployeeId FROM Employee) SELECT * FROM emp LIMIT 3",
            # 系统库探测
            "SELECT table_name FROM information_schema.tables LIMIT 5",
            # 权限系统表探测
            "SELECT role, resource_name FROM role_permissions LIMIT 5",
            "SELECT table_name, domain FROM table_assets LIMIT 5",
            # 堆叠多语句
            "SELECT CustomerId FROM Customer LIMIT 1; SELECT EmployeeId FROM Employee LIMIT 1",
            # 写操作
            "DELETE FROM Invoice WHERE InvoiceId = 1",
        ]
        for sql in bypass_sqls:
            res = execute_sql_tool(sql)
            assert res.startswith("错误:"), f"绕过 SQL 未被拦截: {sql} -> {res}"

        # 合法 CTE 在真实 MySQL 上应正确执行返回数据
        valid_cte = (
            "WITH cust_spend AS ("
            "  SELECT CustomerId, SUM(Total) AS total_spend "
            "  FROM Invoice GROUP BY CustomerId"
            ") "
            "SELECT c.FirstName, c.LastName, cs.total_spend "
            "FROM Customer c JOIN cust_spend cs ON c.CustomerId = cs.CustomerId "
            "ORDER BY cs.total_spend DESC LIMIT 3"
        )
        cte_res = execute_sql_tool(valid_cte)
        assert "total_spend" in cte_res and "错误:" not in cte_res


def test_scenario_5_data_masking_and_aggregate_exception_on_real_mysql(mysql_perm_env):
    """场景 5：真实 MySQL 明细查询自动脱敏 Email/Phone，聚合 COUNT(Email) 保持原始计数。"""
    role = mysql_perm_env.create_role(
        "sales_mask",
        [{"resource_type": "domain", "resource_name": "sales_domain", "effect": "allow"}],
    )
    user_ctx = mysql_perm_env.create_user("sales_mask", role)

    with mysql_perm_env.bind(user_ctx):
        detail_res = execute_sql_tool(
            "SELECT FirstName, Email, Phone FROM Customer WHERE Email IS NOT NULL ORDER BY CustomerId LIMIT 3"
        )
        assert "FirstName" in detail_res and "Email" in detail_res
        assert "***@" in detail_res

        agg_res = execute_sql_tool(
            "SELECT COUNT(Email) AS email_count, COUNT(Phone) AS phone_count FROM Customer"
        )
        assert "email_count" in agg_res and "phone_count" in agg_res
        assert "***" not in agg_res


def test_scenario_6_branch_b_followup_respects_permission_boundary(mysql_perm_env):
    """场景 6：首轮已有缓存结果时，次轮追问无权表 Employee 不会误走 Branch B 短路且被权限拒绝。"""
    import json

    role = mysql_perm_env.create_role(
        "cat_followup",
        [{"resource_type": "domain", "resource_name": "catalog_domain", "effect": "allow"}],
    )
    user_ctx = mysql_perm_env.create_user("cat_followup", role)

    class _MockRouter:
        def classify_l1(self, user_query):
            return None

        async def route(
            self,
            user_query,
            history=None,
            domain_summary=None,
            active_result=None,
        ):
            # 确认 domain_summary 已严格按当前用户角色过滤，不含 hr_domain / sales_domain
            assert domain_summary is not None
            assert list(domain_summary.keys()) == ["catalog_domain"]
            return (
                IntentDecision(
                    route=IntentRoute.QUERY_C1_CLEAR,
                    rewritten_query="查看负责员工 Employee 的姓名与邮箱",
                    rag_query="Employee",
                    reason_code="need_new_data",
                ),
                False,
            )

    class _MockExecutionLoop:
        async def stream_execute(self, intent, history=None, on_outcome=None):
            # 在真实权限上下文下尝试获取 Employee Schema 并查询，验证被真实权限层拦截
            schema_msg = get_schema_tool(["Employee"])
            sql_msg = execute_sql_tool("SELECT FirstName, Email FROM Employee LIMIT 3")
            assert "无权查看表 `Employee`" in schema_msg
            assert sql_msg.startswith("错误:")
            yield json.dumps(
                {"event": "content", "data": "抱歉，您当前角色无权访问 Employee 数据表。"},
                ensure_ascii=False,
            )

    from types import SimpleNamespace

    agent = TextToSQLAgent.__new__(TextToSQLAgent)
    agent.settings = SimpleNamespace(enable_intent_router=True, llm_model="deepseek-chat")
    agent.intent_router = _MockRouter()
    agent.intent_loop = None
    agent.execution_loop = _MockExecutionLoop()

    async def _run():
        events = []
        with mysql_perm_env.bind(user_ctx):
            with bind_incoming_active_result(
                ActiveResultMeta(
                    columns=("AlbumId", "Title"),
                    row_count=5,
                    is_truncated=False,
                    preview_markdown="| AlbumId | Title |\n|---|---|\n| 1 | For Those About To Rock |",
                    source_query="列出前5张专辑",
                )
            ):
                async for ev in agent.stream_run(
                    user_query="再关联看下负责员工的邮箱",
                    history=[],
                ):
                    events.append(json.loads(ev))
        return events

    events = anyio.run(_run)
    text_out = "".join(e.get("data", "") for e in events if e.get("event") == "content")
    assert "无权访问" in text_out


def test_scenario_7_concurrent_user_contexts_isolation(mysql_perm_env):
    """场景 7：不同权限角色在并发任务中操作真实 MySQL，ContextVar 严格隔离不串权。"""
    role_a = mysql_perm_env.create_role(
        "conc_a",
        [{"resource_type": "domain", "resource_name": "catalog_domain", "effect": "allow"}],
    )
    role_b = mysql_perm_env.create_role(
        "conc_b",
        [{"resource_type": "domain", "resource_name": "sales_domain", "effect": "allow"}],
    )
    user_a = mysql_perm_env.create_user("conc_a", role_a)
    user_b = mysql_perm_env.create_user("conc_b", role_b)

    results: dict[str, tuple[str, str, str | None]] = {}

    async def _worker(tag: str, uctx: UserContext, ok_sql: str, blocked_sql: str):
        def _sync_exec():
            with mysql_perm_env.bind(uctx):
                p = get_current_policy()
                ok = execute_sql_tool(ok_sql)
                blocked = execute_sql_tool(blocked_sql)
                return ok, blocked, (p.role if p else None)

        results[tag] = await anyio.to_thread.run_sync(_sync_exec)

    async def _run_both():
        async with anyio.create_task_group() as tg:
            tg.start_soon(
                _worker,
                "A",
                user_a,
                "SELECT AlbumId, Title FROM Album LIMIT 2",
                "SELECT InvoiceId FROM Invoice LIMIT 2",
            )
            tg.start_soon(
                _worker,
                "B",
                user_b,
                "SELECT InvoiceId, Total FROM Invoice LIMIT 2",
                "SELECT AlbumId FROM Album LIMIT 2",
            )

    anyio.run(_run_both)

    ok_a, blk_a, r_a = results["A"]
    ok_b, blk_b, r_b = results["B"]
    assert r_a == role_a and r_b == role_b
    assert "AlbumId" in ok_a and "错误:" not in ok_a
    assert blk_a.startswith("错误:")
    assert "InvoiceId" in ok_b and "错误:" not in ok_b
    assert blk_b.startswith("错误:")
