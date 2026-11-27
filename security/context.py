"""不可变用户权限上下文（UserContext）与请求级 contextvars 透传

`UserContext` 仅在后端鉴权与工具执行链路内部流转，绝不暴露给 LLM Prompt 或 Tool Schema。
配合 `anyio.to_thread.run_sync`，上下文会自动安全继承到并发工具工作线程中。
"""

from __future__ import annotations

from contextlib import contextmanager
from contextvars import ContextVar, Token
from dataclasses import dataclass, field
from types import MappingProxyType
from typing import Any, Iterator, Mapping


def _freeze_mapping(data: Mapping[str, Any] | None) -> Mapping[str, Any]:
    if not data:
        return MappingProxyType({})
    return MappingProxyType(dict(data))


@dataclass(frozen=True)
class UserContext:
    """不可变的当前请求用户身份与权限上下文"""

    user_id: int
    username: str
    role: str = "admin"
    attributes: Mapping[str, Any] = field(default_factory=lambda: MappingProxyType({}))
    allowed_tools: frozenset[str] | None = None  # 阶段二：动态工具裁剪预留

    def __post_init__(self) -> None:
        if not isinstance(self.attributes, MappingProxyType):
            object.__setattr__(self, "attributes", _freeze_mapping(self.attributes))


_user_context_var: ContextVar[UserContext | None] = ContextVar(
    "current_user_context", default=None
)


def get_current_user_context() -> UserContext | None:
    """获取当前协程/线程绑定的不可变 UserContext，未绑定则返回 None。"""
    return _user_context_var.get()


def set_current_user_context(ctx: UserContext | None) -> Token:
    """设置当前上下文中的 UserContext，返回用于重置的 Token。"""
    return _user_context_var.set(ctx)


def reset_current_user_context(token: Token) -> None:
    """恢复之前的 UserContext。"""
    _user_context_var.reset(token)


@contextmanager
def bind_user_context(ctx: UserContext | None) -> Iterator[UserContext | None]:
    """在作用域内绑定 UserContext，退出时自动恢复原上下文。"""
    token = set_current_user_context(ctx)
    try:
        yield ctx
    finally:
        reset_current_user_context(token)


def build_user_context_from_user(user: Any) -> UserContext:
    """从 ORM User 对象抽取纯内存不可变 UserContext，避免流式阶段触发 Detached 访问。"""
    attrs = getattr(user, "attributes", None)
    return UserContext(
        user_id=int(user.id),
        username=str(user.username),
        role=str(getattr(user, "role", None) or "admin"),
        attributes=_freeze_mapping(attrs if isinstance(attrs, Mapping) else None),
    )
