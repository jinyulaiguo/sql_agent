"""Agent 工具函数模块

定义 LLM 通过 function calling 调用的工具函数。
每个工具函数是底层模块（db、rag、security）的薄封装。
"""

from typing import List, Optional
from agent.contracts import ChartArtifact
from agent.tracing import get_current_trace_session_id
from config.settings import get_settings
from db.message_log_store import message_log_store
from db.schema_extractor import get_schema_extractor
from db.executor import execute_query
from rag.retriever import get_retriever
from schemas.schemas import TableSchema
from security.context import get_current_chart_collector, get_current_dataset_registry
from security.permissions import get_current_policy
from security.sql_validator import PROTECTED_TABLES
from loguru import logger


def list_tables_tool(filter_query: str = None, top_k: int = 5) -> List[str]:
    """
    【核心侦查工具】列出数据库中的表名，用于模糊发现和语义定位。
    当你完全不清楚数据库里有什么表，或者需要将模糊的业务词汇映射到实际表名时使用。
    
    注意：
    - 此工具仅返回表名列表，不包含数据量、记录数或任何统计信息。
    - 如果用户的问题涉及“数据量”、“记录数”、“最多/最少”等量化指标，**严禁使用此工具获取结果**，你应该自主编写 SQL 查询（如查询 `information_schema` 或具体表的 `COUNT(*)`）。
    - 传 filter_query: 根据业务问题语义进行 RAG 检索，返回语义最相关的几张表。
    - 不传 filter_query: 返回数据库内所有的表名。

    Args:
        filter_query: 可选。用于检索的用户问题关键词或业务术语。留空则返回所有表。
        top_k: 可选。使用检索时返回的表名数量上限（默认 5），仅代表展示数量，不代表某种排序权重。

    Returns:
        List[str]: 相关表名列表
    """
    try:
        policy = get_current_policy()
        allowed_tables = policy.allowed_tables if policy is not None else None

        if filter_query:
            logger.info(f"使用 RAG 检索相关表: '{filter_query}', top_k={top_k}")
            relevant_tables = get_retriever().retrieve_related_schemas(
                filter_query, n_results=top_k, allowed_tables=allowed_tables
            )
            relevant_tables = [
                t for t in relevant_tables if t.lower() not in PROTECTED_TABLES
            ]
            if policy is not None:
                relevant_tables = policy.filter_tables(relevant_tables)
            if relevant_tables:
                return relevant_tables
            logger.warning("RAG 未返回结果，回退到显示当前用户有权访问的表。")

        all_tables = get_schema_extractor().get_all_table_names()
        if policy is not None:
            return policy.filter_tables(all_tables)

        # 无权限上下文时（离线兼容），返回全部非受保护表名
        logger.info("未提供检索词，返回数据库全部业务表名")
        return [t for t in all_tables if t.lower() not in PROTECTED_TABLES]
    except Exception as e:
        logger.error(f"list_tables_tool 错误: {e}")
        return []


def get_schema_tool(table_names: List[str]) -> str:
    """
    【防御性编程必需工具】获取指定表的详细结构信息（Schema）。
    在你准备动手写 SQL 之前，**必须**使用此工具确认表的字段名、数据类型以及可能的外键关联。
    如果上次执行 SQL 报了“字段不存在”的错误，你也应该再次调用此工具确认真正的字段名。
    该工具返回的内容包含 DDL 和有价值的中文注释，是你写出正确 SQL 的关键。

    Args:
        table_names: 需要确认结构的表名列表（如 ["Employee", "Customer"]）。

    Returns:
        str: 包含字段、类型、注释及外键定义的文本。
    """
    schemas_text = []
    policy = get_current_policy()
    try:
        for table in table_names:
            clean_table = table.strip("`")
            if clean_table.lower() in PROTECTED_TABLES:
                schemas_text.append(f"错误: 无权查看受保护的系统表 `{table}` 的结构。")
                continue
            if policy is not None and not policy.is_table_allowed(clean_table):
                schemas_text.append(f"错误: 无权查看表 `{table}` 的结构。")
                continue

            schema = get_schema_extractor().get_table_schema(clean_table)
            hidden_cols = policy.get_hidden_columns(clean_table) if policy is not None else frozenset()
            if hidden_cols:
                schema = TableSchema(
                    name=schema.name,
                    description=schema.description,
                    columns=[
                        col for col in schema.columns if col.name.lower() not in hidden_cols
                    ],
                )
            schemas_text.append(schema.to_text_representation())
        return "\n\n".join(schemas_text)
    except Exception as e:
        logger.error(f"get_schema_tool 错误: {e}")
        return f"获取 Schema 时出错: {e}"


def execute_sql_tool(sql_query: str) -> str:
    """
    【终极执行工具】执行你编写的 SELECT SQL 查询，并返回 Markdown 表格形式的数据结果。
    如果返回了报错信息（如 SQL 语法错误、未知字段等），请**不要马上放弃并回复用户**。
    你应该分析返回的错误信息，并在下一次思考中重新编写 SQL，或者使用 get_schema_tool 查阅结构后再次尝试。
    内部自动进行安全校验（sqlglot AST）和行数限制。

    Args:
        sql_query: 待执行的 SQL 查询

    Returns:
        str: Markdown 格式的结果或错误信息
    """
    logger.info(f"执行 SQL: {sql_query[:100]}...")
    return execute_query(sql_query)


def read_history_tool_result_tool(tool_call_id: str, offset: int = 0) -> str:
    """
    从当前会话的全量 JSONL 记录中，按 tool_call_id 按需读取历史工具执行的完整结果。
    仅在历史工作记忆 <working_memory_tools> 表明此前执行成功（status=ok）且未过期时使用。
    若结果已超过有效时效，系统将拒绝返回旧数据并提示你重新执行 SQL 查询。

    Args:
        tool_call_id: 历史工作记忆中记录的 tool_call_id（如 'call_abc123'）
        offset: 可选，字符偏移量（当全量结果超长被分段时用于续读）

    Returns:
        str: 历史工具结果分片，或过期重查提示
    """
    session_id = get_current_trace_session_id()
    if not session_id:
        return "错误: 当前未绑定会话上下文，无法读取历史工具结果，请直接执行 SQL 查询。"

    ttl_seconds = get_settings().history_result_ttl_seconds
    res = message_log_store.get_tool_result(
        session_id=session_id,
        tool_call_id=(tool_call_id or "").strip(),
        offset=offset,
        max_chars=8000,
        ttl_seconds=ttl_seconds,
    )
    if not res.get("found"):
        return f"错误: 在当前会话历史中未找到 tool_call_id={tool_call_id!r} 的执行记录。"

    if res.get("expired"):
        age_min = round(float(res.get("age_seconds", 0.0)) / 60.0, 1)
        ttl_min = round(ttl_seconds / 60.0, 1)
        ref_args = res.get("arguments") or ""
        return (
            f"提示: 该历史查询结果已超过有效时效（已过去 {age_min} 分钟，有效上限 {ttl_min} 分钟），"
            f"历史数据可能已过期，请使用 execute_sql_tool 重新查询最新数据。"
            + (f"\n历史参考工具={res.get('tool_name')}，参考参数={ref_args}" if ref_args else "")
        )

    content = res.get("content") or ""
    next_offset = res.get("next_offset")
    total_chars = res.get("total_chars", len(content))
    header = (
        f"[历史工具结果 tool_call_id={res['tool_call_id']} | 工具={res.get('tool_name')} "
        f"| 总长度={total_chars} 字符 | offset={res.get('offset', 0)}]"
    )
    footer = (
        f"\n\n... [尚有后续内容，可传入 offset={next_offset} 继续读取]"
        if next_offset is not None
        else ""
    )
    return f"{header}\n{content}{footer}"


def emit_chart_tool(
    dataset_id: str,
    chart_type: str,
    title: str,
    x_field: str,
    y_fields: List[str],
    series_field: Optional[str] = None,
) -> str:
    """
    【可视化图表绑定工具】将已查出的数据集（dataset_id）绑定为前端可视化图表。
    你只需要决策图表类型和字段映射，真实数据由系统直接从安全数据集容器提取推送给前端，严禁手工拼写数据。

    Args:
        dataset_id: 数据集标识（如 'df_1'），来自 execute_sql_tool 返回的 [dataset_id=...]
        chart_type: 图表类型，仅支持 'bar' | 'line' | 'pie' | 'scatter'
        title: 图表标题
        x_field: X 轴或分类维度列名
        y_fields: Y 轴数值指标列名列表（至少 1 个）
        series_field: 可选，多系列分组列名
    """
    registry = get_current_dataset_registry()
    if registry is None:
        return "错误: 当前执行上下文未启用数据集容器，无法生成图表。"

    ds = registry.get((dataset_id or "").strip())
    if ds is None:
        available = list(registry.all().keys())
        return f"错误: 未找到数据集 '{dataset_id}'。当前可用数据集: {available}"

    norm_type = (chart_type or "").strip().lower()
    if norm_type not in ("bar", "line", "pie", "scatter"):
        return f"错误: 不支持的图表类型 '{chart_type}'，仅支持 bar / line / pie / scatter。"

    cols = set(ds.get("columns") or [])
    masked_cols = {c.lower() for c in (ds.get("masked_columns") or [])}

    if x_field not in cols:
        return f"错误: X 轴字段 '{x_field}' 不在数据集 {dataset_id} 的列 {sorted(cols)} 中。"
    if x_field.lower() in masked_cols:
        return f"错误: 字段 '{x_field}' 属于敏感脱敏字段，禁止作为图表分组维度。"

    if not y_fields:
        return "错误: y_fields 不能为空，至少指定 1 个数值指标列。"
    missing_y = [y for y in y_fields if y not in cols]
    if missing_y:
        return f"错误: Y 轴字段 {missing_y} 不在数据集 {dataset_id} 的列 {sorted(cols)} 中。"

    if series_field:
        if series_field not in cols:
            return f"错误: 分组字段 '{series_field}' 不在数据集 {dataset_id} 的列 {sorted(cols)} 中。"
        if series_field.lower() in masked_cols:
            return f"错误: 字段 '{series_field}' 属于敏感脱敏字段，禁止作为图表分组维度。"

    rows = ds.get("rows") or []
    if not rows:
        return f"错误: 数据集 {dataset_id} 为空，无法绘制图表。"

    artifact = ChartArtifact(
        title=title.strip() or "数据分析图表",
        chart_type=norm_type,  # type: ignore[arg-type]
        dataset_id=ds["dataset_id"],
        x_field=x_field,
        y_fields=list(y_fields),
        series_field=series_field or None,
        data=rows,
    )
    collector = get_current_chart_collector()
    if collector is not None:
        collector.add(artifact.model_dump())

    return (
        f"图表已生成并推送前端: chart_id={artifact.chart_id}, type={artifact.chart_type}, "
        f"title={artifact.title!r}, x={artifact.x_field}, y={artifact.y_fields}, "
        f"data_points={len(rows)}。"
    )
