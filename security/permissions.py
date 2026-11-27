"""统一权限策略引擎（Policy Engine）

阶段一：基于 MySQL 极简权限表（`table_assets` + `role_permissions`）解析用户的
业务域/表白名单与隐藏列策略，并始终硬性隔离系统表。
阶段二：可平滑扩展为带 Redis 缓存与 ABAC 行级规则注入的策略引擎。
"""

from __future__ import annotations

from abc import ABC, abstractmethod
from dataclasses import dataclass, field
from functools import lru_cache
from types import MappingProxyType
from typing import Callable, Iterable, Mapping

from loguru import logger
from sqlalchemy.orm import Session

from db.engine import SessionLocal
from db.models import RolePermission, TableAsset
from security.context import UserContext, get_current_user_context

SYSTEM_PROTECTED_TABLES = frozenset(
    {"users", "chat_sessions", "chat_messages", "table_assets", "role_permissions"}
)


@dataclass(frozen=True)
class PermissionPolicy:
    """解析后的用户生效权限策略（不可变）"""

    role: str
    allowed_tables: frozenset[str] = field(default_factory=frozenset)
    allowed_tables_lower: frozenset[str] = field(init=False)
    hidden_columns_by_table: Mapping[str, frozenset[str]] = field(
        default_factory=lambda: MappingProxyType({})
    )
    domain_tables: Mapping[str, frozenset[str]] = field(
        default_factory=lambda: MappingProxyType({})
    )
    # 阶段二预留：表名(小写) -> 行级过滤条件模板
    row_filters_by_table: Mapping[str, str] = field(
        default_factory=lambda: MappingProxyType({})
    )

    def __post_init__(self) -> None:
        normalized_tables = frozenset(
            t for t in self.allowed_tables if t.strip("`").lower() not in SYSTEM_PROTECTED_TABLES
        )
        object.__setattr__(self, "allowed_tables", normalized_tables)
        object.__setattr__(
            self,
            "allowed_tables_lower",
            frozenset(t.strip("`").lower() for t in normalized_tables),
        )
        normalized_hidden = {
            k.strip("`").lower(): frozenset(c.strip("`").lower() for c in cols)
            for k, cols in self.hidden_columns_by_table.items()
            if cols
        }
        object.__setattr__(
            self, "hidden_columns_by_table", MappingProxyType(normalized_hidden)
        )
        if not isinstance(self.domain_tables, MappingProxyType):
            object.__setattr__(
                self,
                "domain_tables",
                MappingProxyType(
                    {d: frozenset(ts) for d, ts in self.domain_tables.items() if ts}
                ),
            )
        if not isinstance(self.row_filters_by_table, MappingProxyType):
            object.__setattr__(
                self,
                "row_filters_by_table",
                MappingProxyType(dict(self.row_filters_by_table)),
            )

    def get_domain_summary(self) -> dict[str, list[str]]:
        """返回仅包含当前用户有权访问的业务域与表名摘要（防存在性泄漏）。"""
        if self.domain_tables:
            return {
                domain: sorted(tables)
                for domain, tables in sorted(self.domain_tables.items())
                if tables
            }
        if self.allowed_tables:
            return {"general": sorted(self.allowed_tables)}
        return {}

    def is_table_allowed(self, table_name: str) -> bool:
        clean = (table_name or "").strip("`").lower()
        if not clean or clean in SYSTEM_PROTECTED_TABLES:
            return False
        return clean in self.allowed_tables_lower

    def get_hidden_columns(self, table_name: str) -> frozenset[str]:
        clean = (table_name or "").strip("`").lower()
        return self.hidden_columns_by_table.get(clean, frozenset())

    def filter_tables(self, tables: Iterable[str]) -> list[str]:
        return [t for t in tables if self.is_table_allowed(t)]


class PolicyEngine(ABC):
    """权限策略引擎抽象基类"""

    @abstractmethod
    def get_policy(self, user_ctx: UserContext) -> PermissionPolicy:
        """根据 UserContext 解析生效权限策略。"""


class DatabasePolicyEngine(PolicyEngine):
    """阶段一：基于 table_assets + role_permissions 的数据库策略引擎"""

    def __init__(self, session_factory: Callable[[], Session] = SessionLocal):
        self._session_factory = session_factory

    def get_policy(self, user_ctx: UserContext) -> PermissionPolicy:
        role = (user_ctx.role or "").strip()
        if not role:
            return PermissionPolicy(role="")

        with self._session_factory() as db:
            assets = db.query(TableAsset).all()
            perms = (
                db.query(RolePermission)
                .filter(RolePermission.role == role)
                .all()
            )

        business_tables: dict[str, str] = {}
        domain_to_tables: dict[str, set[str]] = {}
        for asset in assets:
            t_name = asset.table_name
            t_lower = t_name.lower()
            if asset.table_type == "system" or t_lower in SYSTEM_PROTECTED_TABLES:
                continue
            business_tables[t_lower] = t_name
            domain_to_tables.setdefault(asset.domain, set()).add(t_lower)

        allowed_lower: set[str] = set()
        denied_lower: set[str] = set()
        hidden_cols: dict[str, set[str]] = {}

        for p in perms:
            res_type = (p.resource_type or "").lower()
            res_name = (p.resource_name or "").strip()
            effect = (p.effect or "allow").lower()

            matched_tables: set[str] = set()
            if res_type == "domain":
                if res_name == "*":
                    matched_tables = set(business_tables.keys())
                else:
                    matched_tables = set(domain_to_tables.get(res_name, set()))
            elif res_type == "table":
                res_lower = res_name.lower()
                if res_lower in business_tables:
                    matched_tables = {res_lower}

            if effect == "allow":
                allowed_lower.update(matched_tables)
                if p.hidden_columns and isinstance(p.hidden_columns, list):
                    for t_lower in matched_tables:
                        hidden_cols.setdefault(t_lower, set()).update(
                            str(c).strip("`").lower() for c in p.hidden_columns if c
                        )
            elif effect == "deny":
                denied_lower.update(matched_tables)

        final_lower = allowed_lower - denied_lower
        final_tables = frozenset(business_tables[t] for t in final_lower if t in business_tables)
        final_hidden = {
            t: frozenset(cols)
            for t, cols in hidden_cols.items()
            if t in final_lower and cols
        }
        final_domain_tables: dict[str, frozenset[str]] = {}
        for domain, t_set in domain_to_tables.items():
            matched = frozenset(
                business_tables[t] for t in (t_set & final_lower) if t in business_tables
            )
            if matched:
                final_domain_tables[domain] = matched

        return PermissionPolicy(
            role=role,
            allowed_tables=final_tables,
            hidden_columns_by_table=final_hidden,
            domain_tables=final_domain_tables,
        )


@lru_cache()
def get_policy_engine() -> DatabasePolicyEngine:
    """获取默认数据库策略引擎单例。"""
    return DatabasePolicyEngine()


def get_current_policy() -> PermissionPolicy | None:
    """
    若当前上下文绑定了 UserContext，则解析并返回其 PermissionPolicy；
    未绑定上下文时返回 None（供离线无状态单测向后兼容）。
    """
    user_ctx = get_current_user_context()
    if user_ctx is None:
        return None
    try:
        return get_policy_engine().get_policy(user_ctx)
    except Exception as e:
        logger.error(f"解析用户权限策略失败 (user_id={user_ctx.user_id}, role={user_ctx.role}): {e}")
        return PermissionPolicy(role=user_ctx.role)
