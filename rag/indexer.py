"""RAG 向量索引构建模块

将数据库 Schema 信息提取、文本化后，通过 Embedding 模型存入 ChromaDB。
"""

from functools import lru_cache
import os
import chromadb
from chromadb.utils import embedding_functions
from config.settings import get_settings
from db.engine import SessionLocal
from db.models import TableAsset
from db.schema_extractor import SchemaExtractor
from loguru import logger
from security.permissions import SYSTEM_PROTECTED_TABLES


class SchemaIndexer:
    """Schema 向量索引构建器"""

    def __init__(self):
        settings = get_settings()
        os.makedirs(settings.chroma_db_dir, exist_ok=True)

        self.client = chromadb.PersistentClient(path=settings.chroma_db_dir)
        self.embedding_fn = embedding_functions.SentenceTransformerEmbeddingFunction(
            model_name="BAAI/bge-base-zh-v1.5"
        )
        self.collection = self.client.get_or_create_collection(
            name="schema_collection",
            embedding_function=self.embedding_fn,
        )
        self.extractor = SchemaExtractor()

    def _load_table_assets_map(self) -> dict[str, tuple[str, str]]:
        """从 table_assets 表加载表名(小写) -> (domain, table_type) 映射。"""
        try:
            with SessionLocal() as db:
                rows = db.query(TableAsset).all()
                return {
                    row.table_name.lower(): (row.domain, row.table_type)
                    for row in rows
                }
        except Exception as e:
            logger.warning(f"加载 table_assets 失败，将使用默认元数据兜底: {e}")
            return {}

    def index_schemas(self):
        """提取所有表的 Schema 并索引到 ChromaDB（含权限元数据）"""
        schemas = self.extractor.extract_all_schemas()
        assets_map = self._load_table_assets_map()

        ids = []
        documents = []
        metadatas = []

        for schema in schemas:
            table_name = schema.name
            t_lower = table_name.lower()
            default_type = "system" if t_lower in SYSTEM_PROTECTED_TABLES else "business"
            default_domain = "system" if default_type == "system" else "general"
            domain, table_type = assets_map.get(t_lower, (default_domain, default_type))

            # 构建用于 Embedding 的富文本（不含 DDL 技术噪音）
            text_rep = f"Table: {table_name}\n"
            if schema.description:
                text_rep += f"Description: {schema.description}\n"

            text_rep += "Columns:\n"
            for col in schema.columns:
                desc = f" ({col.description})" if col.description else ""
                text_rep += f"- {col.name}{desc}\n"

            ids.append(table_name)
            documents.append(text_rep)
            metadatas.append(
                {
                    "table_name": table_name,
                    "table_type": table_type,
                    "domain": domain,
                }
            )

        if ids:
            logger.info(f"正在将 {len(ids)} 张表索引到 ChromaDB...")
            self.collection.upsert(
                ids=ids,
                documents=documents,
                metadatas=metadatas,
            )
            logger.info("索引构建完成。")
        else:
            logger.warning("未找到可索引的表。")


@lru_cache()
def get_indexer() -> SchemaIndexer:
    """惰性获取 SchemaIndexer 单例，避免 import 阶段加载 Embedding 模型。"""
    return SchemaIndexer()


def __getattr__(name: str):
    if name == "indexer":
        return get_indexer()
    raise AttributeError(f"module {__name__!r} has no attribute {name!r}")
