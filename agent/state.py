"""Agent 运行时状态定义"""

from dataclasses import dataclass, field


@dataclass
class AgentState:
    """单次 Agent 执行的运行期状态。"""

    messages: list[dict] = field(default_factory=list)
    step_count: int = 0
    fetched_tables: set[str] = field(default_factory=set)
    tool_call_history: list[dict] = field(default_factory=list)
    consecutive_errors: int = 0

    def record_tool_call(self, name: str, arguments: dict, is_error: bool = False) -> None:
        """记录一次工具调用及错误连续次数。"""
        self.tool_call_history.append({"name": name, "arguments": arguments})
        if is_error:
            self.consecutive_errors += 1
        else:
            self.consecutive_errors = 0
