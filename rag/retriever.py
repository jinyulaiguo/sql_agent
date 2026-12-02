"""RAG 语义检索模块

基于 ChromaDB 向量数据库，通过 Embedding 相似度检索与用户问题相关的表。
"""

from functools import lru_cache
import chromadb
from chromadb.utils import embedding_functions
from agent.tracing import SpanType, start_span
from config.settings import get_settings
from loguru import logger
from rank_bm25 import BM25Okapi
from security.permissions import SYSTEM_PROTECTED_TABLES
import jieba
import re


class SchemaRetriever:
    """Schema 混合检索器 (Vector + BM25)"""

    def __init__(self):
        settings = get_settings()
        self.client = chromadb.PersistentClient(path=settings.chroma_db_dir)
        self.embedding_fn = embedding_functions.SentenceTransformerEmbeddingFunction(
            model_name="BAAI/bge-base-zh-v1.5"
        )
        self.collection = self.client.get_or_create_collection(
            name="schema_collection",
            embedding_function=self.embedding_fn,
        )
        # 初始化 BM25 相关属性
        self.bm25 = None
        self.all_ids = []
        self.all_documents = []
        self._init_bm25()

    def _init_bm25(self):
        """从 ChromaDB 加载所有文档并初始化 BM25 索引"""
        try:
            # 获取所有存储的文档和 ID
            all_data = self.collection.get()
            if not all_data or not all_data["documents"]:
                logger.warning("ChromaDB 为空，跳过 BM25 初始化")
                return

            self.all_ids = all_data["ids"]
            self.all_documents = all_data["documents"]

            # 对所有文档进行分词
            tokenized_corpus = [self._tokenize(doc) for doc in self.all_documents]
            self.bm25 = BM25Okapi(tokenized_corpus)
            logger.info(f"BM25 索引初始化完成，包含 {len(self.all_ids)} 个文档")
        except Exception as e:
            logger.error(f"BM25 初始化失败: {e}")

    def _tokenize(self, text: str) -> list[str]:
        """针对数据库 Schema 的分词策略"""
        # 1. 处理驼峰命名和下划线命名 (e.g., CustomerId -> Customer Id, user_id -> user id)
        text = re.sub(r"([a-z])([A-Z])", r"\1 \2", text)
        text = text.replace("_", " ")
        # 2. 结合 jieba 分词（适应中文注释）
        words = jieba.lcut(text.lower())
        # 3. 过滤掉无用字符和单字符（防止噪音）
        return [w for w in words if w.strip() and len(w) > 1]

    def retrieve_related_schemas(
        self,
        query: str,
        n_results: int = 5,
        allowed_tables: set[str] | frozenset[str] | None = None,
    ) -> list[str]:
        """
        混合检索：Vector + BM25，使用 RRF (Reciprocal Rank Fusion) 融合。
        支持在 Vector 与 BM25 阶段前置过滤权限白名单（Pre-filtering），
        防止无权表占满 Top-K 导致过滤后召回为空。

        Args:
            query: 用户的自然语言查询
            n_results: 返回最终结果的数量
            allowed_tables: 允许访问的物理表名集合；None 表示仅排除系统保护表。

        Returns:
            list[str]: 相关表名列表
        """
        if allowed_tables is not None and len(allowed_tables) == 0:
            return []

        with start_span(
            SpanType.RAG,
            "schema_retrieve",
            attributes={
                "rag.query": query,
                "rag.top_k": n_results,
                "rag.has_allowed_filter": allowed_tables is not None,
            },
        ) as rag_span:
            allowed_lower = (
                {t.strip("`").lower() for t in allowed_tables}
                if allowed_tables is not None
                else None
            )

            def _is_permitted(table_id: str) -> bool:
                t_low = (table_id or "").strip("`").lower()
                if not t_low or t_low in SYSTEM_PROTECTED_TABLES:
                    return False
                if allowed_lower is not None:
                    return t_low in allowed_lower
                return True

            vector_ids: list[str] = []
            try:
                # 1. 向量检索 (Vector Search, 前置 metadata 过滤)
                if allowed_tables is not None:
                    permitted_list = sorted(
                        t for t in allowed_tables if t.strip("`").lower() not in SYSTEM_PROTECTED_TABLES
                    )
                    if not permitted_list:
                        rag_span.set_attribute("rag.hit_tables", [])
                        return []
                    where_filter = {"table_name": {"$in": permitted_list}}
                    vector_n = min(n_results * 2, len(permitted_list), 20)
                else:
                    where_filter = {"table_name": {"$nin": sorted(SYSTEM_PROTECTED_TABLES)}}
                    vector_n = min(n_results * 2, 20)

                vector_res = self.collection.query(
                    query_texts=[query],
                    n_results=max(1, vector_n),
                    where=where_filter,
                )
                raw_vector_ids = vector_res["ids"][0] if vector_res and vector_res["ids"] else []
                vector_ids = [tid for tid in raw_vector_ids if _is_permitted(tid)]

                # 2. 关键词检索 (BM25, 融合前前置过滤)
                bm25_ids = []
                if self.bm25:
                    tokenized_query = self._tokenize(query)
                    scores = self.bm25.get_scores(tokenized_query)
                    candidate_indices = [
                        i for i, tid in enumerate(self.all_ids) if _is_permitted(tid)
                    ]
                    top_n_indices = sorted(
                        candidate_indices, key=lambda i: scores[i], reverse=True
                    )[: min(n_results * 2, 20)]
                    bm25_ids = [self.all_ids[i] for i in top_n_indices if scores[i] > 0]

                # 3. RRF 融合 (Reciprocal Rank Fusion)
                rrf_map = {}
                k = 60

                for rank, table_id in enumerate(vector_ids):
                    rrf_map[table_id] = rrf_map.get(table_id, 0) + 1.0 / (k + rank + 1)

                for rank, table_id in enumerate(bm25_ids):
                    rrf_map[table_id] = rrf_map.get(table_id, 0) + 1.0 / (k + rank + 1)

                if not rrf_map:
                    rag_span.set_attributes(
                        {"rag.vector_count": len(vector_ids), "rag.bm25_count": len(bm25_ids), "rag.hit_tables": []}
                    )
                    return []

                sorted_results = sorted(rrf_map.items(), key=lambda x: x[1], reverse=True)
                final_ids = [x[0] for x in sorted_results[:n_results]]

                rag_span.set_attributes(
                    {
                        "rag.vector_count": len(vector_ids),
                        "rag.bm25_count": len(bm25_ids),
                        "rag.hit_tables": final_ids,
                    }
                )
                logger.info(
                    f"RAG 混合检索命中 (Vector={len(vector_ids)}, BM25={len(bm25_ids)}) -> Final: {final_ids}"
                )
                return final_ids

            except Exception as e:
                rag_span.mark_error(e)
                logger.error(f"RAG 混合检索错误: {e}")
                return [tid for tid in vector_ids if _is_permitted(tid)][:n_results]


@lru_cache()
def get_retriever() -> SchemaRetriever:
    """惰性获取 SchemaRetriever 单例，避免 import 阶段加载 Embedding 模型与 ChromaDB。"""
    return SchemaRetriever()


def __getattr__(name: str):
    if name == "retriever":
        return get_retriever()
    raise AttributeError(f"module {__name__!r} has no attribute {name!r}")
