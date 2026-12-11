"""API 请求/响应数据模型"""

from typing import Any, Literal

from pydantic import BaseModel

OutputLevel = Literal["text", "chart", "report"]
ActionType = Literal[
    "default", "change_chart", "add_chart", "add_metric", "report_confirm"
]


class ChatRequest(BaseModel):
    """聊天请求体"""
    message: str
    session_id: str | None = None  # 首次为空（新会话），追问时带上
    resume: bool = False  # 为 True 时显式请求从最近一次未过期断点恢复执行
    output_level: OutputLevel = "text"  # 输出形态：text（文字）/ chart（图表）/ report（报告）
    action_type: ActionType = "default"  # STEP 07 交互动作类型
    action_payload: dict[str, Any] | None = None  # 交互动作附带参数（如勾选的 chart_ids）


class ChatResponse(BaseModel):
    """聊天响应体"""
    response: str
    session_id: str  # 返回会话 ID，前端下次带回来
