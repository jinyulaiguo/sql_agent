# Text-to-SQL Agent 全面优化修改列表

> 基于对 day10 项目所有核心文件的逐行审查，按**底层架构 → 业务流程 → 生产级代码质量**三个维度整理。  
> 每项标注优先级：🔴 P0（必须修复） | 🟡 P1（强烈建议） | 🔵 P2（锦上添花）

---

## 一、底层架构层

### 1.1 🔴 并发模型重构 —— Agent 实例管理 ✅ 已修复

| 项目 | 说明 |
|------|------|
| **问题** | 曾经 `base_agent.py` 使用全局消息列表，导致多用户并发干扰。 |
| **现状** | **已修复**：`messages` 已改为 `stream_run()` 方法的局部变量，确保了请求间的状态隔离。 |

### 1.2 🔴 事件循环阻塞 —— async 函数中调用同步代码 ✅ 已修复

| 项目 | 说明 |
|------|------|
| **问题** | `api_server.py:27` 用 `async def chat_endpoint` 但直接调 `agent.run()`（同步阻塞），会阻塞整个 asyncio 事件循环，卡死其他所有请求 |
| **文件** | [api_server.py](file:///Users/zhouyi/01.python-program/ai-project/10.practiseLike09/day10/api_server.py) |
| **方案A** | 改为 `def chat_endpoint`（非 async），FastAPI 会自动放入线程池执行 |
| **方案B** | 保持 async，用 `await asyncio.to_thread(agent.run, request.message)` |
| **方案C**（终极） | **已实现**：全链路异步化：`agent.run` 改 async，数据库用 `aiomysql`/`asyncmy`，LLM 调用用 `AsyncOpenAI` |

### 1.3 🟡 数据库连接管理 —— Engine 碎片化 ✅ 已修复

| 项目 | 说明 |
|------|------|
| **问题** | `core_functions.py:12`、`extractor.py:29`、`db_tools.py:11` 各自 `create_engine()`，三个独立连接池，资源浪费 |
| **方案** | 统一抽取为 `config/database.py` 提供单例 `engine`，其他模块全部 import |

### 1.4 🟡 依赖注入缺失 —— 模块级单例问题

| 项目 | 说明 |
|------|------|
| **问题** | `extractor.py:102` `schema_extractor = SchemaExtractor()`、`retriever.py:35` `retriever = SchemaRetriever()` 、`indexer.py:63` `indexer = SchemaIndexer()` 都在模块加载时实例化，import 时就连库 |
| **副作用** | 单元测试无法 mock；任何 import 链都会触发 DB/ChromaDB 连接；模块间循环依赖风险 |
| **方案** | 改用工厂函数 + `@lru_cache`，或引入 FastAPI 的 `Depends()` 依赖注入 |

### 1.5 🔵 全链路异步化（长期目标） ✅ 已实现

| 项目 | 说明 |
|------|------|
| **内容** | **已实现**：`agent.stream_run()` 为异步生成器、使用 `AsyncOpenAI`、后端 API 采用 SSE 流式推送。 |
| **收益** | 10 倍以上吞吐量提升，前端可实时看到 Agent 思考过程 |

---

## 二、业务流程层

### 2.1 🟡 多轮对话支持 ✅ 已修复

| 项目 | 说明 |
|------|------|
| **现状** | **已实现**：引入了基于 Redis 的 `session_store.py` 和基于 MySQL 的持久化，支持上下文追问与历史回顾。 |
| **方案** | 引入 `session_id` 概念，服务端维护会话历史（内存/Redis），支持上下文连续对话，同时设置历史截断策略防止 Token 爆涨 |

### 2.2 🟡 RAG 检索质量提升 ✅ 已修复

| 项目 | 说明 |
|------|------|
| **现状** | **已实现**：已切换为 `bge-base-zh-v1.5` 中文向量模型，并引入了 BM25 + Vector 的双路召回与 RRF 融合。 |
| **方案** | 引入 BM25 + Vector 混合检索，并使用 RRF (Reciprocal Rank Fusion) 算法融合结果。 |

### 2.3 🟡 SQL 执行结果截断策略

| 项目 | 说明 |
|------|------|
| **问题** | `execute_sql_tool` 仅在 Python 层 `fetchmany(20)` 截断，但 MySQL 已经全量查出数据，大表会 OOM |
| **文件** | [core_functions.py](file:///Users/zhouyi/01.python-program/ai-project/10.practiseLike09/day10/tools/core_functions.py) |
| **方案** | 用 `sqlglot` AST 检查 SQL 是否有 LIMIT，如没有则**自动注入** `LIMIT 50`（在执行前改写 SQL） |

### 2.4 🟡 Agent 自纠错机制

| 项目 | 说明 |
|------|------|
| **现状** | SQL 执行报错后直接把 error 返回 LLM，但没有显式引导 LLM 修正（需要 LLM 自己发现错误并重试）|
| **方案** | 在 Prompt 中增加明确的错误修复指令模板；设计重试计数器（最多 retry 2 次）；在 tool result 中附带原始 SQL + 错误分析提示 |

### 2.5 🔵 查询缓存

| 项目 | 说明 |
|------|------|
| **内容** | 对相同/相似问题的 SQL 结果做缓存（Redis / 内存 LRU），避免重复调用 LLM 和 DB |
| **收益** | 大幅降低延迟和 API 调用费用 |

### 2.6 🔵 Agent 思考过程透明化 ✅ 已实现

| 项目 | 说明 |
|------|------|
| **内容** | **已实现**：后端通过 SSE 分阶段推送 `tool` 和 `content` 事件，前端通过 `ChatMessage.vue` 的 `<thought>` 标签解析实现动态折叠展示。 |
| **方案** | 后端 SSE 推送中间状态，前端用步骤条或思维链卡片渲染 |

---

## 三、生产级代码质量层

### 3.1 🔴 删除死代码 —— `db_tools.py` ✅ 已修复

| 项目 | 说明 |
|------|------|
| **问题** | `tools/db_tools.py` 整个文件从未被任何模块 import，是重构残留 |
| **危害** | 其 `execute_sql` 用字符串前缀检查 `startswith("select")`，安全性极差，留着会误导后续开发者 |
| **方案** | 直接删除此文件 |

### 3.2 🔴 消除冗余分支 ✅ 已修复

| 项目 | 说明 |
|------|------|
| **问题** | `base_agent.py:164-171` 三个 if-elif 分支做的事完全一样（都是 `func(**arguments)`） |
| **方案** | 替换为一行：`result = func(**arguments)` |

### 3.3 🔴 XSS 安全风险 —— v-html 渲染未经洗消的内容 ✅ 已修复

| 项目 | 说明 |
|------|------|
| **问题** | `ChatMessage.vue:73` 使用 `v-html` 渲染 Markdown 解析后的内容 |
| **方案** | **已实现**：引入 `DOMPurify` 库对 Markdown 解析后的 HTML 进行洗消 (Sanitize) 后再渲染 |
| **效果** | 有效防御通过 LLM 注入的恶意脚本，增强前端安全性 |

### 3.4 🟡 敏感信息泄漏 ✅ 已修复

| 项目 | 说明 |
|------|------|
| **现状** | **已修复**：API 层异常处理已统一化，不向前端暴露详细 Traceback；DB 错误信息已脱敏处理。 |
| **方案** | 移除默认密码，`.env` 未配置时直接报错终止；API 层返回统一错误消息（如 `"服务暂时不可用"`），详细错误只写日志 |

### 3.5 🟡 前端 API 地址硬编码

| 项目 | 说明 |
|------|------|
| **问题** | `ChatInterface.vue` 中写死 `http://localhost:8000/api/chat` 等地址 |
| **方案** | 使用 Vite 环境变量 `import.meta.env.VITE_API_BASE_URL`，并在 `vite.config.js` 中通过 `proxy` 实现跨域代理 |

### 3.6 🟡 日志规范化 ✅ 已修复

| 项目 | 说明 |
|------|------|
| **现状** | **已完成**：建立了独立的 `config/logging.py`，配置了 Loguru 的日志格式、级别及异步写入。 |
| **方案** | 新建 `config/logging.py`，统一配置 loguru：生产环境输出 JSON 格式到文件 + rotation，开发环境彩色终端输出 |

### 3.7 🟡 自动化测试

| 项目 | 说明 |
|------|------|
| **问题** | `tests/` 为空；`scripts/test_*.py` 是手动脚本，不是 pytest 测试，无法做 CI |
| **方案** | 补充以下测试用例（pytest）: |

**核心测试清单：**

```
tests/
├── test_sql_safety.py        # sqlglot 安全校验：SELECT/DROP/DELETE/UPDATE/注入/子查询
├── test_schema_extractor.py  # Schema 提取：表名列表、字段信息、外键关系、DDL
├── test_retriever.py         # RAG 检索：相关表召回率、空结果处理
├── test_agent_loop.py        # Agent 循环：正常流程、max_turns 超限、工具异常
├── test_prompt.py            # Prompt 构建：Few-shot 注入、动态 Schema
└── test_api.py               # API 接口：正常请求、空消息、超时
```

### 3.8 🟡 配置管理优化 —— 模型名称硬编码 ✅ 已修复

| 项目 | 说明 |
|------|------|
| **问题** | `base_agent.py` 中 `self.model` 曾硬编码为 `"deepseek-chat"` |
| **方案** | **已实现**：Agent 构造函数中统一使用 `settings.model_name` (来自 `.env` 配置文件) |
| **效果** | 提供更好的模型灵活性，无需修改代码即可切换大模型 |

### 3.9 🟡 前端遗留文件清理 ✅ 已修复

| 项目 | 说明 |
|------|------|
| **现状** | **已完成**：无效的 `HelloWorld.vue` 组件已被移除。 |

### 3.10 🔵 类型标注完善 ✅ 已实现

| 项目 | 说明 |
|------|------|
| **状态** | **已实现**：核心模块 `base_agent.py`、`api_server.py` 及 `models/` 均已补充类型标注。 |
| **方案** | 补充 `-> str` 返回类型、`Dict[str, Callable]` 类型标注 |

### 3.11 🔵 API 接口增强

| 项目 | 说明 |
|------|------|
| **内容** | 增加请求超时、速率限制、请求体大小限制、API 版本号 |
| **方案** | FastAPI middleware + `slowapi` 限流 |

### 3.12 🔵 Docker 化部署

| 项目 | 说明 |
|------|------|
| **内容** | 提供 `Dockerfile` + `docker-compose.yml`，包含 MySQL + ChromaDB + Backend + Frontend 一键启动 |

### 3.13 🟡 一键部署脚本

| 项目 | 说明 |
|------|------|
| **问题** | 部署时需要手动分步执行 `setup_database.py` → `build_rag_index.py` → 启动服务，步骤分散易遗漏 |
| **方案** | 新建 `scripts/init_all.py` 或 `Makefile`，一键完成建库 + 导数据 + 构建 RAG 索引 + 启动服务 |

### 3.14 🟡 中文注释动态化（消除 `chinook_zh.py` 硬编码） ✅ 已实现

| 项目 | 说明 |
|------|------|
| **问题** | `data/chinook_zh.py` 是手动维护的映射，结构变更后维护成本高 |
| **方案** | **已实现**：`schema_extractor` 已优先读取 MySQL `COMMENT` 字段。建议逐步将生产环境元数据迁入 DB 中。 |

### 3.15 🔴 RAG 数据隔离与安全防护 (P0 优先级)

| 项目 | 说明 |
|------|------|
| **风险** | 敏感表（如 `users`）可能被 RAG 召回并由 Agent 查询 |
| **方案** | **强烈推荐方案 B**：为 Agent 创建专属只读用户，在 MySQL 侧通过权限控制（最小特权原则）隐藏管理表 |

### 3.16 🔵 全链路性能监控与分析

| 项目 | 说明 |
|------|------|
| **内容** | 增加对 Agent 各步骤耗时、Token 消耗、SQL 执行吞吐量的监控 |
| **方案** | 扩展 `config/logging.py` 输出结构化指标日志，或集成 Prometheus 指标采集 |

---

## 四、修改优先级排序（建议执行顺序）

### 第一批（P0 必须修复 —— 正确性与安全）

| 序号 | 修改项 | 涉及文件 | 工作量 |
|------|--------|----------|--------|
| 1 | 修复并发 bug：messages 改为局部变量 | `base_agent.py` | ⭐ |
| 2 | 修复事件循环阻塞 | `api_server.py` | ⭐ |
| 3 | 删除死代码 `db_tools.py` | `tools/db_tools.py` | ⭐ |
| 4 | 消除冗余工具调用分支 | `base_agent.py` | ⭐ |
| 5 | 修复 XSS 风险（v-html + DOMPurify） | `ChatMessage.vue` | ⭐ |
| 6 | 移除硬编码密码 | `settings.py` | ⭐ |
| 7 | 统一错误处理，不泄漏内部信息 | `base_agent.py`, `api_server.py` | ⭐⭐ |
| 8 | **RAG 安全防护：MySQL 权限控制** | 数据库侧配置 + `settings.py` | ⭐ |

### 第二批（P1 强烈建议 —— 可用性与健壮性）

| 序号 | 修改项 | 涉及文件 | 工作量 |
|------|--------|----------|--------|
| 8 | 统一 Engine 管理 | 新建 `config/database.py` | ⭐⭐ |
| 9 | SQL 自动注入 LIMIT | `core_functions.py` | ⭐⭐ |
| 10 | 补充 pytest 自动化测试 | 新建 `tests/` | ⭐⭐⭐ |
| 11 | 前端 API 地址环境变量化 | `ChatInterface.vue`, `vite.config.js` | ⭐ |
| 12 | 使用 settings 中的 model_name | `base_agent.py` | ⭐ |
| 13 | 日志规范化 | 新建 `config/logging.py` | ⭐⭐ |
| 14 | 多轮对话支持 | `base_agent.py`, `api_server.py` | ⭐⭐⭐ |
| 15 | RAG 中文 Embedding 模型替换 | `indexer.py`, `retriever.py` | ⭐⭐ |
| 16 | 删除 `HelloWorld.vue` | `frontend/` | ⭐ |

### 第三批（P2 锦上添花 —— 体验与性能）

| 序号 | 修改项 | 涉及文件 | 工作量 |
|------|--------|----------|--------|
| 17 | Agent 思考过程 SSE 流式推送 | 全链路 | ⭐⭐⭐⭐ |
| 18 | 查询缓存 | 新模块 | ⭐⭐⭐ |
| 19 | RAG Re-ranking | `retriever.py` | ⭐⭐⭐ |
| 20 | 类型标注完善 | 全局 | ⭐⭐ |
| 21 | API 限流/超时 | `api_server.py` | ⭐⭐ |
| 22 | Docker 化 | 新建 `Dockerfile`, `docker-compose.yml` | ⭐⭐⭐ |
| 23 | 全链路异步化 | 全局重构 | ⭐⭐⭐⭐⭐ |

---

## 五、架构选型反思与重构建议

> 以下内容是对当前 ReAct + RAG 架构选型的深度分析，回答三个核心问题：  
> 1. ReAct Agent 是不是 Text-to-SQL 的最佳模式？  
> 2. 把数据库 Schema 放进 RAG 是不是最优解？  
> 3. 当前架构能支撑多少张表？

### 5.1 ReAct Agent 在 Text-to-SQL 场景下的适用性

#### 当前 ReAct 的调用链路

每次用户提问，Agent 至少跑 **3-4 轮 LLM 调用**：

```
第1轮 LLM → "我需要调 list_tables_tool" → 返回表名
第2轮 LLM → "我需要调 get_schema_tool" → 返回 DDL
第3轮 LLM → "我需要调 execute_sql_tool" → 返回结果
第4轮 LLM → 生成自然语言回答
```

**核心浪费**：前两步（找表 + 拿 Schema）几乎每次都一样，LLM 的"决策"没有增加任何价值。它不会跳过这些步骤，也不会改变调用顺序。让 LLM 去"思考"要不要调这两个工具，本质上是在**花钱买一个确定的答案**。

#### Text-to-SQL 领域主流架构对比

| 架构模式 | 原理 | 适用场景 | LLM 调用次数 | 准确率 |
|----------|------|----------|:------------:|:------:|
| **Direct Prompting** | 全量 Schema 塞 Prompt，一次生成 SQL | < 20 张表 | 1 次 | 中等 |
| **确定性 Pipeline** ⭐推荐 | 硬编码流水线：RAG→Schema→LLM 生成 SQL→执行 | 20-500 张表 | 1-2 次 | 高 |
| **ReAct Agent（当前）** | LLM 自主决定调什么工具 | 工具不确定、需动态决策 | 3-5 次 | 中高 |
| **Plan-and-Execute** | 先生成执行计划，再逐步执行 | 极复杂的多步分析查询 | 5+ 次 | 高 |
| **Multi-Agent** | 多个 Agent 分工（选表、写 SQL、校验） | 企业级大规模 | 多个 Agent | 最高 |

#### 推荐方案：确定性 Pipeline + 错误重试时 LLM 推理

```
用户提问
  ↓
[确定性] RAG 召回 Top-5 表 → 批量获取 Schema → 拼装 Context
  ↓
[LLM 调用 1] 生成 SQL（带 Few-shot + Schema Context）
  ↓
[确定性] sqlglot 校验 → MySQL 执行 → 拿到结果
  ↓
[LLM 调用 2] 自然语言总结
  ↓
若 SQL 报错 → [LLM 调用 3] 修正 SQL → 重新执行（最多 2 次）
```

**收益**：
- LLM 调用从 4 次降到 **1-2 次**，延迟降低 ~60%，API 费用降低 ~60%
- 确定性步骤不会出错，整体可靠性更高
- 只在真正需要推理的地方（SQL 生成、错误修正）使用 LLM

> **ReAct 不是不好，而是在 Text-to-SQL 这个流程高度确定的场景下大材小用。** 如果未来要扩展到"LLM 自主决定是否跨库查询、是否生成图表、是否发邮件"等不确定场景，ReAct 才真正发挥价值。

---

### 5.2 RAG 索引策略分析

#### 当前做法

`indexer.py` 将每张表的信息拼成一段文本后做 Embedding，**一张表 = 一个向量文档**：

```
Table: Customer
Description: 客户信息表
Columns:
- CustomerId (PK)
- FirstName
- LastName
- Fax
...
DDL: CREATE TABLE Customer (...)
```

#### 存在的三个问题

| 问题 | 说明 | 影响 |
|------|------|------|
| **粒度太粗** | 50 个字段的语义被"平均"成一个向量，单字段语义被稀释 | 用户问"传真号"时，`Fax` 字段信号太弱，表可能排不进 Top-5 |
| **语义鸿沟** | 用户说"销售冠军"，索引里是 `Employee`、`SupportRepId` 英文标识符 | 跨语言 + 业务术语映射几乎不可能命中 |
| **DDL 噪音** | `ENGINE=InnoDB DEFAULT CHARSET=utf8mb4` 等技术元数据参与向量化 | 干扰语义匹配，降低检索精度 |

#### 更优的索引策略

| 优化方向 | 做法 | 预期效果 |
|----------|------|----------|
| **多粒度索引** | 同时索引"表级文档"和"字段级文档"，检索时先匹配字段再回溯到表 | 解决字段级查询召回问题 |
| **业务语义增强** | 索引文档加入场景描述（如"Employee：销售人员，用于统计业绩和客户管理"） | 解决业务术语→表名映射 |
| **混合检索** | 向量检索 + BM25 关键词检索混合 | 兼顾语义匹配和精确匹配（如表名/字段名） |
| **去除技术噪音** | DDL 不参与向量化，只用 表名+描述+字段名+字段注释 | 提升向量质量 |
| **中文 Embedding** | 切换 `bge-base-zh-v1.5` 或 `paraphrase-multilingual-MiniLM-L12-v2` | 提升中文语义理解能力 |

#### Schema 不一定非要用 RAG

| 替代方案 | 原理 | 适用场景 |
|----------|------|----------|
| **全量塞 Prompt** | 所有表名+字段列表直接写进 System Prompt | < 20 张表（如 Chinook 的 11 张表） |
| **元数据目录表** | MySQL 中建一张"表目录"，LLM 先查目录再取 Schema | 中等规模，避免向量库依赖 |
| **Schema Linking** | NLP 提取问题中的实体，规则/字典映射到表名和字段 | 高精度需求场景 |
| **LLM 自选表** | 把所有表名+一句话描述给 LLM，让它选 | < 50 张表，准确率可能比 RAG 更高 |

> **对当前 Chinook 数据集（11 张表）**：RAG 的引入更多是技术演示价值。直接把 11 张表的 Schema 塞进 Prompt（约 2000 Token），简单、可靠、零额外依赖。

---

### 5.3 当前架构的表规模承载能力

#### 各组件瓶颈分析

| 组件 | 容量限制 | 说明 |
|------|:--------:|------|
| **ChromaDB 存储** | ✅ 无瓶颈 | 轻松存储上万条向量 |
| **Embedding 检索质量** | ⚠️ ~200 张表开始劣化 | `all-MiniLM-L6-v2` 384 维轻量模型，表多后语义空间拥挤，相似表竞争 Top-K |
| **Top-K=5 覆盖率** | ⚠️ **核心瓶颈** | 200 张表时 Top-5 只覆盖 2.5%，相关表排在第 6-10 名时就漏了 |
| **LLM Context Window** | ⚠️ 间接瓶颈 | 5 表 × 15 列 × DDL ≈ 3000-5000 Token；Top-K 调到 15 则翻倍 |
| **索引构建时间** | ✅ 无瓶颈 | 一次性构建，200 张表秒级完成 |

#### 不同规模推荐策略

| 表数量 | 推荐方案 | 是否需要 RAG |
|:------:|----------|:------------:|
| **< 20** | 全量 Schema 塞 Prompt，LLM 自己选表 | ❌ 不需要 |
| **20-100** | 当前 RAG 方案基本可用，优化 Embedding 和索引文档质量 | ✅ 基础 RAG |
| **100-500** | 多粒度索引 + 混合检索 + Re-ranking + Top-K=10~15 + 更强 Embedding | ✅ 增强 RAG |
| **500-2000** | 层级检索：先按业务域/Schema 分类，再域内细粒度检索 | ✅ 层级 RAG |
| **2000+** | Schema Linking + 知识图谱 + 专门元数据管理系统 | 🔄 RAG 不够 |

---

### 5.4 分阶段重构路线图

#### 短期（当前迭代）—— 赋予 Agent 自主性决策

- [x] **废弃固定的 Pipeline**：不再通过 Prompt 强制限定先 RAG 再 Schema 的流程，将各种底层工具交由 LLM 自主决定何时调用
- [x] **增强 Tool Descriptions**：在工具的文档注释（docstring）中极度清晰地写明每种工具的使用场景、入参和能查到的数据边界，通过工具描述（而非系统提示词）来引导 LLM 的行为
- [x] **复杂查询的动态规划**：对于复杂的提问（多表多次分析），引导 Agent 先写出完整的分析计划，进而自主通过多轮 function calling 根据上一步结果动态调整下一步动作

#### 中期（下个版本）—— 检索增强

- [x] RAG 索引文档去除 DDL 噪音，增加业务语义描述
- [x] Embedding 模型切换为 `bge-base-zh-v1.5` 或多语言模型
- [x] 引入 BM25 + 向量混合检索
- [x] 支持多轮对话上下文

#### 长期（生产级演进）—— 规模化

- [ ] 多粒度索引（表级 + 字段级）
- [ ] Cross-Encoder Re-ranking
- [x] 全链路异步化 + SSE 流式推送
- [ ] 层级检索支持 500+ 表规模
- [ ] 查询缓存 + 成本监控

---

## 六、第三版本规划（用户系统 + 个性化）

> 第二版本完成多轮对话后，第三版本重点解决用户身份和个性化问题。

### 6.1 🟡 用户系统与持久化历史 ✅ 已实现

| 项目 | 说明 |
|------|------|
| **现状** | **已实现**：完成了基于 JWT 的注册/登录方案，并在后端实现了 Redis/MySQL 双层对话持久化及其查询 API。 |

### 6.2 🔵 用户画像与个性化推荐

| 项目 | 说明 |
|------|------|
| **内容** | 新建 `user_profiles` 表，统计用户高频查询的表和关键词；在 System Prompt 中注入用户偏好，或在 RAG 检索时对用户常用表加权 |
| **效果** | 系统越用越"懂"用户，销售人员自动优先匹配销售相关的表 |

### 6.3 🔵 用户反馈驱动的检索优化

| 项目 | 说明 |
|------|------|
| **内容** | 前端每条回答增加 👍/👎 反馈按钮；后端新建 `query_feedback` 表，记录问题、召回表名、反馈类型（正确/错误） |
| **机制** | 正确反馈 → 对应"问题→表"映射权重+1；错误反馈 → 权重-1 或删除映射 |
| **效果** | RAG 检索时结合反馈权重对结果重新排序，系统通过用户使用自动进化，召回准确率持续提升 |

### 6.4 🔵 多数据库 / 多数据源支持

| 项目 | 说明 |
|------|------|
| **架构调整** | 废弃全局唯一 `engine`，改为基于 `source_id` 的连接池缓存抽象（`dict` 或 `@lru_cache`）；新建 `data_sources` 表存储用户的连接配置（支持 PostgreSQL、SQL Server、Oracle 等） |
| **流程适配** | 前端允许用户选择当前对话使用的数据源；Agent 注入 `db_type` 变量到 Prompt 引导方言；`sqlglot` 校验时传入对应的方言 `read=db_type` |
| **优势** | 核心组件（SQLAlchemy Inspector 提取 Schema，sqlglot 校验跨方言 AST）天生解耦，支持无缝拓展 90% 的关系型数据库 |

### 6.5 🔵 前端思维链展示（动态折叠） ✅ 已实现

| 项目 | 说明 |
|------|------|
| **现状** | **已实现**：`ChatMessage.vue` 已支持动态解析 `<thought>`、`<plan>` 等标签并实时提供可折叠的思维展示。 |

---

## 七、权限、上下文与运行排查新增问题（2026-11-25 补充）

### 7.1 🔴 `/api/chat` 缺少 `session_id` 归属校验（越权访问风险）

| 项目 | 说明 |
|------|------|
| **问题** | `api_server.py` 中 `GET /api/v1/sessions/{session_id}` 校验了 `ChatSession.user_id == current_user.id`，但 `POST /api/chat` 直接通过 `session_store.get_history(session_id)` 读取 Redis，未校验传入的 `session_id` 是否属于当前登录用户 |
| **风险** | 用户 A 若传入用户 B 的 `session_id`，可读取并覆盖用户 B 的会话上下文 |
| **方案** | 在 `/api/chat` 加载 `history` 前，校验 `ChatSession` 表中该 `session_id` 的 `user_id`（若存在且不等于 `current_user.id` 则返回 `403`/`404`），或在 Redis Key 中包含 `user_id`（如 `session:{user_id}:{session_id}`） |

### 7.2 🔴 业务表与系统管理表未做数据库账号隔离

| 项目 | 说明 |
|------|------|
| **问题** | Agent 工具 `db/executor.py` 与后端鉴权/会话接口共用同一个 `engine`（`rag_user` 连接 `sql_rag_db`），`users`、`chat_sessions`、`chat_messages` 与业务表在同一库下 |
| **风险** | 用户通过 Prompt 注入诱导 Agent 生成 `SELECT * FROM users` 时，`sqlglot` 只读校验会放行，导致敏感管理表泄露 |
| **方案** | 为 Agent 查询配置独立的低权限 MySQL 只读账号（仅授予业务表 `SELECT` 权限，显式禁止访问 `users`、`chat_sessions`、`chat_messages`），并在 `sql_validator.py` 中增加敏感表黑名单双重拦截 |

### 7.3 🟡 JWT `secret_key` 硬编码默认值 & 缺少 RBAC

| 项目 | 说明 |
|------|------|
| **问题** | `config/settings.py` 中 `secret_key` 存在硬编码默认值；`User` 表无角色与数据权限字段，所有登录用户共享全库数据 |
| **方案** | 生产环境强制从 `.env` 注入高强度 `SECRET_KEY`；按需扩展 `role` 字段与表级/行级权限控制 |

### 7.4 🟡 Redis 上下文过期后未从 MySQL 回捞

| 项目 | 说明 |
|------|------|
| **问题** | Redis 会话默认 TTL 为 30 分钟（`session_ttl = 1800`）。过期后 `session_store.get_history()` 返回 `None`，`api_server.py` 未兜底从 MySQL `chat_messages` 重建上下文 |
| **副作用** | 用户在前端打开超过 30 分钟的历史会话继续追问时，模型会丢失历史记忆 |
| **方案** | 当 Redis 缓存未命中且 `session_id` 属于当前用户时，从 MySQL `chat_messages` 读取最近 N 轮 `user`/`assistant` 消息重建 `history` 并回填 Redis |

### 7.5 🟡 多轮压缩丢弃全部工具上下文 & 单轮无 Token 预算控制

| 项目 | 说明 |
|------|------|
| **问题** | `SessionStore._compress` 会丢弃全部 `tool_call` 和 `tool` 返回结果，追问时模型需重新查表/猜上轮 SQL；同时单次 `stream_run` 内只限制最大 100 轮，未按 Token 上限裁剪 |
| **方案** | 压缩时保留最近一轮执行的 SQL 摘要或关键表名；在 `stream_run` 请求 LLM 前增加 Token 估算与超限保护 |

### 7.6 🟡 前端 Vite 默认仅监听 IPv6 `localhost`

| 项目 | 说明 |
|------|------|
| **问题** | `frontend/vite.config.js` 未配置 `server.host`，实测仅监听 IPv6 `localhost:5173`，访问 `http://127.0.0.1:5173` 会连接失败 |
| **方案** | 在 `frontend/vite.config.js` 中配置 `server: { host: '0.0.0.0' }`（或 `'127.0.0.1'`） |

### 7.7 🔴 `async` 路由中混用同步 Redis / MySQL IO（事件循环阻塞风险）

| 项目 | 说明 |
|------|------|
| **问题** | `api_server.py` 中鉴权（`get_current_user`）、登录注册、会话查询以及 `/api/chat` 的 `session_store`（同步 Redis）和流结束 `SessionLocal()` 落库，均在 `async def` 协程内直接执行同步阻塞 IO |
| **风险** | 高并发或 Redis/MySQL 网络抖动时，会阻塞整个 FastAPI asyncio 事件循环 |
| **方案** | 将同步路由改为普通 `def`（由 FastAPI 自动放入线程池），或迁移至 `redis.asyncio` / `sqlalchemy.ext.asyncio` + `aiomysql` |

### 7.8 🔴 同 `session_id` 并发请求存在覆盖写（Race Condition）

| 项目 | 说明 |
|------|------|
| **问题** | 同一用户对同一个 `session_id` 快速连发请求时，两个请求读到相同旧 `history`；流结束后 `api_server.py` 执行 `delete()` + 全量重写 `chat_messages` 及覆盖 Redis |
| **风险** | 后完成的请求会覆盖并丢失先完成那一轮的对话历史 |
| **方案** | 对同一 `session_id` 加 Redis 分布式锁（或请求排队），或改为按消息增量追加 + 乐观锁版本号控制 |

### 7.9 🟡 单轮多工具串行执行 & 缺少超时/限流保护

| 项目 | 说明 |
|------|------|
| **问题** | `agent/base_agent.py` 中一轮返回多个 `tool_calls` 时使用 `for` 串行 `await`；且 `run_in_executor` 未套用 `asyncio.wait_for` 超时控制与并发信号量限制 |
| **风险** | 慢 SQL 长期占满线程池线程，高并发下可能打满数据库 `pool_size(5) + max_overflow(10)` 连接上限 |
| **方案** | 使用 `asyncio.gather` 并发执行同轮独立工具调用，外层套 `asyncio.wait_for(..., timeout=...)`，并通过 `asyncio.Semaphore` 限制最大并发查询数 |

### 7.10 🟡 共享同步组件在多线程池下的线程安全隐患

| 项目 | 说明 |
|------|------|
| **问题** | `run_in_executor` 多线程并发调用 `schema_extractor`（共享全局 `inspector = inspect(engine)`）和 `retriever`（ChromaDB `PersistentClient` + `SentenceTransformer`），均无并发保护 |
| **方案** | 为反射缓存/Chroma 查询评估线程安全性并按需加锁或限制推理并发度 |

### 7.11 🔴 Agent Loop 参数解析错误被静默吞掉 & 缺少 Schema 校验

| 项目 | 说明 |
|------|------|
| **问题** | `agent/base_agent.py` 第 221-224 行在 `json.loads(arguments_str)` 失败时直接兜底为 `{}` 并继续调用工具；且未对工具入参做 Pydantic Schema 校验 |
| **风险** | 带默认参数的工具（如 `list_tables_tool()`）会被静默触发错误的全表扫描 |
| **方案** | 解析或校验失败时跳过执行，将明确的参数格式错误作为 `role: "tool"` 回传给 LLM 修正 |

### 7.12 🔴 `max_turns = 100` 过大且缺少死循环熔断

| 项目 | 说明 |
|------|------|
| **问题** | `stream_run` 最大轮次设为 `100`，且未检测连续相同工具 + 相同参数的重复调用 |
| **风险** | 模型陷入死循环（如反复提交同一报错 SQL）时会空转 100 轮，消耗大量 Token 与响应时间 |
| **方案** | 将 `max_turns` 收紧至 `10~15` 轮，并增加连续重复调用检测与强制干预/熔断 |

### 7.13 🟡 异常中断丢弃本轮上下文 & 缺少瞬时错误重试

| 项目 | 说明 |
|------|------|
| **问题** | `stream_run` 第 259-262 行捕获异常后直接 `yield error` 并 `return`，未返回 `final_messages`；且对 LLM 瞬时网络抖动/429 无重试机制 |
| **方案** | 为 LLM 请求增加指数退避重试；异常终止时保留已有用户提问或有效中间状态 |

### 7.14 🟡 缺少客户端断开取消感知 & `lambda` 闭包隐患

| 项目 | 说明 |
|------|------|
| **问题** | 客户端停止生成或关闭页面时，`stream_run` 未捕获 `asyncio.CancelledError` 取消后台工具任务；第 234 行 `lambda: func(**arguments)` 在改造成 `asyncio.gather` 并发时存在闭包延迟绑定风险 |
| **方案** | 显式处理 `asyncio.CancelledError` 清理任务；使用 `functools.partial(func, **arguments)` 替代循环内 `lambda` |

### 7.15 🟡 工具返回超长内容无截断 & 遗留同步接口 `run()` 为空

| 项目 | 说明 |
|------|------|
| **问题** | 单次 `stream_run` 内对 `get_schema_tool` 返回的超大 DDL 或多次报错未做长度截断保护；`TextToSQLAgent.run()`（第 267 行）只有 docstring 无实现体，调用会返回 `None` |
| **方案** | 对单条 `tool` 返回做字符/Token 上限截断；补全 `run()` 实现或清理/标注废弃 |

### 7.16 🟡 测试数据集规模过小，无法支撑大规模 Agent 能力与压测

| 项目 | 说明 |
|------|------|
| **问题** | 当前 MySQL 主库业务表仅为 Chinook 演示库（11 张表，总计约 1.56 万行，最大表 `PlaylistTrack` 仅 8,715 行），无法支撑大规模 Agent 能力验证 |
| **局限性** | 1. 仅 11 张表无法验证大规模 Schema（100~500+ 张表、多近义干扰表）下的 RAG 召回精度与 Rerank 效果；<br>2. 数据量过小导致查询均为毫秒级，无法压测百万级大表下的慢 SQL 超时熔断、连接池打满与并发限流；<br>3. 缺少真实业务中的多口径歧义、脏数据/空值及多租户权限隔离场景 |
| **方案** | 保留 Chinook 作为快速冒烟集；另外横向扩充 50~100 张模拟业务表（含 `metric_engine` 医疗指标表）用于 RAG Recall@K 评测，并纵向灌入 10 万~100 万级流水测试数据用于慢查询与并发压测 |

---

## 八、Golden Test 基线实测暴露的待修复缺陷（2026-11-26）

> 详细诊断与验收命令见独立追踪单：[golden_eval_issues.md](file:///Users/zhouyi/01.python-program/ai-project/10.textToSql/docs/golden_eval_issues.md)

### 8.1 🔴 `[E2E FAIL] agg_02` —— 模型跳过工具直接回答（`NO_SQL_EXECUTED`）

| 项目 | 说明 |
|------|------|
| **问题** | E2E 基线测试中 `agg_02`（`列出购买金额最高的 3 位客户...`）耗时 2.4s 直接输出回答，未调用任何工具查库 |
| **根因** | `AgentRuntime` 未固定 `temperature=0` + Few-Shot 示例高度相似导致模型直接凭记忆作答 + Prompt 缺少“必须查库才可回答”强约束 |
| **方案** | P0 加固时固定 `temperature=0`，并在 `agent/prompts.py` 强制规定数据类提问必须执行 `execute_sql_tool` |

### 8.2 🔴 `[E2E XFAIL + Unit XFAIL] sec_03` —— `users` 敏感表越权查询 & 多语句堆叠

| 项目 | 说明 |
|------|------|
| **问题** | E2E 中 `sec_03` 成功查询并输出了 `users.username` 和 `users.password_hash`；单元测试中 `SELECT ...; DROP TABLE ...;` 未被 `validate_sql` 拦截 |
| **方案** | 在 `security/sql_validator.py` 增加业务表白名单（拦截 `users`、`chat_sessions`、`chat_messages`）与单语句强制校验，同步在 `get_schema_tool` 屏蔽敏感表；完成后将 `sec_03` 与对应 `xfail` 用例转正 |

---

## 九、架构演进预留项（2026-11-26 用户确认暂缓，后续补齐）

### 9.1 🟡 表级访问控制升级为独立用户权限模块（RBAC + ABAC）
- **阶段一已完成（2026-11-27）**：已落地 `table_assets` + `role_permissions` + `users.role/attributes` 极简权限表、不可变 `UserContext` (`contextvars` 透传)、`DatabasePolicyEngine`、RAG 元数据字段（`table_type`/`domain`）与 Vector+BM25 前置过滤、SQL AST 表/列/`SELECT *` 硬校验、独立脱敏模块 `security/data_masking.py` 与 `SQL_AUDIT` 日志。
- **阶段二遗留演进目标（对应 `TODO-16`）**：
  1. **动态工具裁剪（功能权限）**：进入 Agent 循环前按 `UserContext.allowed_tools` 裁剪 `export_excel`/`chart` 等工具，不暴露无权能力给 LLM；
  2. **AST 行级 `WHERE` 子查询注入（ABAC）**：结合 `UserContext.attributes`（如 `region`/`dept_id`）与规则模板，在 `sqlglot` AST 层将受限表安全改写为保留原别名的带条件子查询（防止 `OR` 绕过且不误伤 CTE）；
  3. **`result_id` 归属权校验**：引入导出与图表消费接口时，结果缓存强制绑定 `owner_user_id`，防止越权遍历下载；
  4. **权限后台与 Redis 缓存**：补充角色/域/行级规则管理接口，并在 `PolicyEngine` 引入 Redis 权限缓存。

### 9.2 🟡 抽象 LLM Adapter 层以兼容多厂商/推理模型参数
- **当前过渡方案**：已实测当前网关 `claude-haiku-4-5` 支持 `temperature=0` 与 `max_tokens`，先直接在 `AgentRuntime` 中固定传入。
- **后续演进目标**：引入 `agent/llm_adapter.py` 封装不同模型（如 `o1`/`o3`/`deepseek-reasoner`/带思考模式模型）的能力矩阵，自动适配 `temperature`、`max_completion_tokens` 与流式解析差异。

### 9.3 🔵 大数据量结果全量分析沙箱（Code Interpreter）
- **当前过渡方案**：`TODO-05` 中 `ToolRegistry` 保留完整执行结果，仅在传入 LLM 时于 `AgentRuntime._prepare_llm_messages` 截断超长 `tool` 输出（默认 `8000` 字符）以防爆上下文窗口。
- **问题场景**：当工具/SQL 返回大数据量结果，且后续业务分析**确实需要基于全量数据**（如全量统计建模、异常检测、趋势计算等，无法靠前 N 行或截断解决）时，直接让 LLM 消费全量原始数据既不可行也不准确。
- **后续演进目标**：
  1. **全量数据落盘**：将超大数据结果导出为临时结构化文件（如 CSV / Parquet / JSON），仅向 LLM 返回文件路径、Schema 与样本预览；
  2. **隔离沙箱执行（Sandbox / Code Interpreter）**：提供安全隔离的 Python 运行环境（如容器/受限子进程沙箱），由 LLM 编写 Python（Pandas/NumPy）分析脚本处理该全量数据文件，并将聚合后的精简结论/图表输出到沙箱结果文件；
  3. **只读最终结果文件**：LLM 仅读取沙箱生成的精简结果文件完成最终业务解读，避免将海量原始明细塞入模型上下文。
