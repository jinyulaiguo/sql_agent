from datetime import datetime
import uuid
from sqlalchemy import Column, String, Integer, DateTime, ForeignKey, Enum, Text, JSON
from sqlalchemy.orm import DeclarativeBase, relationship
from sqlalchemy.dialects.mysql import CHAR

class Base(DeclarativeBase):
    pass

class User(Base):
    __tablename__ = "users"

    id = Column(Integer, primary_key=True, autoincrement=True)
    username = Column(String(50), unique=True, nullable=False, index=True)
    password_hash = Column(String(255), nullable=False)
    role = Column(String(50), nullable=False, default="admin")
    attributes = Column(JSON, nullable=True)
    created_at = Column(DateTime, default=datetime.now)

    sessions = relationship("ChatSession", back_populates="user", cascade="all, delete-orphan")


class TableAsset(Base):
    """数据资产与业务域归属表"""

    __tablename__ = "table_assets"

    table_name = Column(String(100), primary_key=True)
    domain = Column(String(50), nullable=False, index=True, default="general")
    table_type = Column(String(20), nullable=False, default="business")  # business | system


class RolePermission(Base):
    """角色权限映射表（按业务域或单表授权/排除，支持列隐藏）"""

    __tablename__ = "role_permissions"

    id = Column(Integer, primary_key=True, autoincrement=True)
    role = Column(String(50), nullable=False, index=True)
    resource_type = Column(String(20), nullable=False)  # domain | table
    resource_name = Column(String(100), nullable=False)  # 域名、表名或 '*'
    effect = Column(String(10), nullable=False, default="allow")  # allow | deny
    hidden_columns = Column(JSON, nullable=True)

class ChatSession(Base):
    __tablename__ = "chat_sessions"

    # 使用 UUID 作为会话 ID，与现有逻辑匹配
    id = Column(String(36), primary_key=True, default=lambda: str(uuid.uuid4()))
    user_id = Column(Integer, ForeignKey("users.id"), nullable=False, index=True)
    title = Column(String(255), nullable=True)
    updated_at = Column(DateTime, default=datetime.now, onupdate=datetime.now)

    user = relationship("User", back_populates="sessions")
    messages = relationship("ChatMessage", back_populates="session", cascade="all, delete-orphan")

class ChatMessage(Base):
    __tablename__ = "chat_messages"

    id = Column(Integer, primary_key=True, autoincrement=True)
    session_id = Column(String(36), ForeignKey("chat_sessions.id"), nullable=False, index=True)
    role = Column(String(20), nullable=False)  # user, assistant, thought, plan, tool
    content = Column(Text, nullable=False)
    created_at = Column(DateTime, default=datetime.now)

    session = relationship("ChatSession", back_populates="messages")
