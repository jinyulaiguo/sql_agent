"""权限表初始化与默认种子数据

负责确保 `users` 表兼容扩展列（role、attributes），创建 `table_assets` 与
`role_permissions` 表，并幂等写入默认业务域资产分组与角色权限策略。
"""

from __future__ import annotations

from loguru import logger
from sqlalchemy import inspect, text
from sqlalchemy.orm import Session

from db.engine import engine as default_engine
from db.models import Base, RolePermission, TableAsset

DEFAULT_TABLE_ASSETS: list[tuple[str, str, str]] = [
    # catalog_domain
    ("Album", "catalog_domain", "business"),
    ("Artist", "catalog_domain", "business"),
    ("Genre", "catalog_domain", "business"),
    ("MediaType", "catalog_domain", "business"),
    ("Track", "catalog_domain", "business"),
    ("Playlist", "catalog_domain", "business"),
    ("PlaylistTrack", "catalog_domain", "business"),
    # sales_domain
    ("Customer", "sales_domain", "business"),
    ("Invoice", "sales_domain", "business"),
    ("InvoiceLine", "sales_domain", "business"),
    # hr_domain
    ("Employee", "hr_domain", "business"),
    # system tables (永远禁止 Text-to-SQL 与业务 RAG 检索)
    ("users", "system", "system"),
    ("chat_sessions", "system", "system"),
    ("chat_messages", "system", "system"),
    ("table_assets", "system", "system"),
    ("role_permissions", "system", "system"),
]

DEFAULT_ROLE_PERMISSIONS: list[dict] = [
    {
        "role": "admin",
        "resource_type": "domain",
        "resource_name": "*",
        "effect": "allow",
        "hidden_columns": None,
    },
    {
        "role": "sales_analyst",
        "resource_type": "domain",
        "resource_name": "catalog_domain",
        "effect": "allow",
        "hidden_columns": None,
    },
    {
        "role": "sales_analyst",
        "resource_type": "domain",
        "resource_name": "sales_domain",
        "effect": "allow",
        "hidden_columns": None,
    },
    {
        "role": "catalog_viewer",
        "resource_type": "domain",
        "resource_name": "catalog_domain",
        "effect": "allow",
        "hidden_columns": None,
    },
]


def _ensure_users_extension_columns(target_engine) -> None:
    """兼容已有 users 表：若缺少 role / attributes 列则自动补齐。"""
    insp = inspect(target_engine)
    if not insp.has_table("users"):
        return

    existing_cols = {col["name"].lower() for col in insp.get_columns("users")}
    with target_engine.begin() as conn:
        if "role" not in existing_cols:
            conn.execute(
                text(
                    "ALTER TABLE users ADD COLUMN role VARCHAR(50) NOT NULL DEFAULT 'admin'"
                )
            )
            logger.info("已为旧表 users 自动补充 role 列")
        if "attributes" not in existing_cols:
            conn.execute(text("ALTER TABLE users ADD COLUMN attributes JSON NULL"))
            logger.info("已为旧表 users 自动补充 attributes 列")


def ensure_permission_schema_and_seed(bind_engine=None) -> None:
    """幂等初始化权限相关表结构与默认资产/角色种子数据。"""
    target_engine = bind_engine or default_engine
    Base.metadata.create_all(bind=target_engine)
    _ensure_users_extension_columns(target_engine)

    with Session(target_engine) as db:
        existing_assets = {
            row.table_name: row for row in db.query(TableAsset).all()
        }
        added_assets = 0
        for table_name, domain, table_type in DEFAULT_TABLE_ASSETS:
            if table_name not in existing_assets:
                db.add(
                    TableAsset(
                        table_name=table_name,
                        domain=domain,
                        table_type=table_type,
                    )
                )
                added_assets += 1

        if db.query(RolePermission).count() == 0:
            for item in DEFAULT_ROLE_PERMISSIONS:
                db.add(RolePermission(**item))
            logger.info(
                f"已初始化默认角色权限策略 {len(DEFAULT_ROLE_PERMISSIONS)} 条"
            )

        if added_assets:
            logger.info(f"已补充数据资产表记录 {added_assets} 条")
        db.commit()
