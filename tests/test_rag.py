"""Layer 1: RAG 表召回黄金回归测试"""

import pytest

from rag.retriever import retriever

RAG_GOLDEN_CASES = [
    ("查询所有的客户", {"Customer"}),
    ("Show me all albums by AC/DC", {"Album", "Artist"}),
    ("谁是销售冠军？", {"Employee", "Invoice"}),
    ("统计每种流派的歌曲数量", {"Genre", "Track"}),
    ("列出购买金额最高的 3 位客户", {"Customer", "Invoice"}),
]


@pytest.mark.parametrize("query,expected_any_tables", RAG_GOLDEN_CASES)
def test_rag_table_recall_hit_at_3(query: str, expected_any_tables: set[str]) -> None:
    """Top-3 召回结果必须至少命中一个核心期望表。"""
    results = retriever.retrieve_related_schemas(query, n_results=3)
    assert isinstance(results, list)
    assert len(results) > 0, f"RAG 未召回任何表: {query}"
    assert set(results) & expected_any_tables, (
        f"召回未命中期望表 | query={query} | got={results} | expected_any={expected_any_tables}"
    )
