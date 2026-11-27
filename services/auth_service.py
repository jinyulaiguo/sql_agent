"""用户认证服务模块

处理用户注册、密码校验与 JWT 签发等核心业务逻辑。
"""

from sqlalchemy.orm import Session

from db.models import User
from security.auth import create_access_token, get_password_hash, verify_password


class UsernameAlreadyExistsError(ValueError):
    """用户名已存在异常"""


class InvalidCredentialsError(ValueError):
    """用户名或密码错误异常"""


def register_user(
    db: Session,
    username: str,
    password: str,
    role: str = "admin",
    attributes: dict | None = None,
) -> User:
    """注册新用户；若用户名已存在则抛出 UsernameAlreadyExistsError。"""
    existing = db.query(User).filter(User.username == username).first()
    if existing:
        raise UsernameAlreadyExistsError("用户名已被占用")

    new_user = User(
        username=username,
        password_hash=get_password_hash(password),
        role=role,
        attributes=attributes,
    )
    db.add(new_user)
    db.commit()
    db.refresh(new_user)
    return new_user


def authenticate_user(db: Session, username: str, password: str) -> str:
    """校验用户名和密码并签发 JWT；失败则抛出 InvalidCredentialsError。"""
    user = db.query(User).filter(User.username == username).first()
    if not user or not verify_password(password, user.password_hash):
        raise InvalidCredentialsError("用户名或密码错误")

    return create_access_token(data={"sub": user.username, "user_id": user.id})
