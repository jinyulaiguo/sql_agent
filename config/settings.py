from pydantic import model_validator
from pydantic_settings import BaseSettings, SettingsConfigDict
from functools import lru_cache
from typing import Optional

DEFAULT_SECRET_KEY = "60e9095699478f79f6f69f8999a0956d9876543210abcdef"


class Settings(BaseSettings):
    app_env: str = "development"
    # DeepSeek / OpenAI / LiteLLM API Configuration
    llm_api_key: Optional[str] = None
    llm_base_url: Optional[str] = None
    deepseek_api_key: Optional[str] = None
    deepseek_base_url: str = "https://api.deepseek.com"
    model_name: str = "deepseek-chat"
    enable_intent_router: bool = True
    intent_model: Optional[str] = None
    intent_timeout_seconds: float = 12.0
    log_level: str = "INFO"

    # Logging & Observability Configuration
    log_to_file: bool = True
    log_dir: str = "logs"
    log_rotation: str = "00:00"
    log_retention: str = "30 days"
    audit_retention: str = "90 days"
    log_compression: str = "zip"
    log_json: bool = False
    trace_max_payload_chars: int = 8000

    # 6-Dimension Budget Policy Configuration
    budget_max_iterations: int = 8
    budget_tool_concurrency_limit: int = 5
    budget_max_context_tokens: int = 16000
    budget_max_total_tokens: int = 32000
    budget_max_tool_calls: int = 12
    budget_max_wall_time_seconds: float = 60.0
    budget_max_cost_usd: float = 0.2

    # LLM 单次输出 Token 上限（<= 0 表示请求时不传 max_tokens，交给模型/网关决定全量输出上限）
    llm_max_tokens: int = 0

    @property
    def effective_intent_model(self) -> str:
        return self.intent_model or self.model_name

    @property
    def effective_llm_api_key(self) -> str:
        return self.llm_api_key or self.deepseek_api_key or ""

    @property
    def effective_llm_base_url(self) -> str:
        return self.llm_base_url or self.deepseek_base_url

    # MySQL Configuration
    mysql_host: str = "localhost"
    mysql_port: int = 3306
    mysql_user: str = "rag_user"
    mysql_password: str
    mysql_db: str = "sql_rag_db"

    # ChromaDB Configuration
    chroma_db_dir: str = "data/chromadb_store"
    sessions_dir: str = "data/sessions"

    # Redis Configuration
    redis_url: str = "redis://localhost:6379/0"
    session_ttl: int = 1800  # 会话过期时间（秒），默认 30 分钟
    history_result_ttl_seconds: int = 1800  # 历史查询结果有效时效（秒），超时需重查（<=0 不限制）
    max_history_rounds: int = 5  # 最大保留对话轮数
    
    # Auth & JWT Configuration
    secret_key: str = DEFAULT_SECRET_KEY  # 生产环境必须通过环境变量覆写
    algorithm: str = "HS256"
    access_token_expire_minutes: int = 60 * 24 * 30  # 默认 30 天

    model_config = SettingsConfigDict(env_file=".env", env_file_encoding="utf-8", extra="ignore")

    @model_validator(mode="after")
    def _validate_production_secret(self) -> "Settings":
        if self.app_env.lower() == "production" and self.secret_key == DEFAULT_SECRET_KEY:
            raise ValueError("生产环境禁止使用默认 secret_key，请通过环境变量 SECRET_KEY 配置强密钥。")
        return self

    @property
    def database_url(self) -> str:
        return f"mysql+pymysql://{self.mysql_user}:{self.mysql_password}@{self.mysql_host}:{self.mysql_port}/{self.mysql_db}"

@lru_cache()
def get_settings():
    return Settings()
