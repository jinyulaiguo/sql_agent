"""Text-to-SQL Agent 自定义异常模块"""


class TextToSQLError(Exception):
    """Text-to-SQL Agent 基础异常"""
    pass


class SQLValidationError(TextToSQLError):
    """SQL 安全校验失败时抛出"""
    pass


class SchemaExtractionError(TextToSQLError):
    """Schema 提取失败时抛出"""
    pass


class DatabaseExecutionError(TextToSQLError):
    """数据库执行失败时抛出"""
    pass


class RAGRetrievalError(TextToSQLError):
    """RAG 检索失败时抛出"""
    pass


class BudgetExceededError(TextToSQLError):
    """请求级 6 维预算（Token/Tool/Time/Cost/Iteration/Concurrency）超限时抛出"""

    def __init__(self, dimension: str, message: str, trace_id: str = "") -> None:
        self.dimension = dimension
        self.trace_id = trace_id
        super().__init__(message)
