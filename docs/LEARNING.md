# 项目学习笔记

> 记录本项目中的技术概念、设计思路、问题排查与解决方案，便于复盘和写进简历。

---

## 目录

1. [架构设计思路](#架构设计思路)
2. [核心函数与技术概念](#核心函数与技术概念)
3. [问题排查与解决方案](#问题排查与解决方案)
4. [可延伸学习方向](#可延伸学习方向)

---

## 架构设计思路

### 为什么用 FastAPI + Jinja2 + HTMX？

- **FastAPI**：异步、类型安全、自动生成 OpenAPI 文档，适合 IO 密集型应用（数据库、外部 API）。
- **Jinja2**：服务端渲染，首屏快，SEO 友好，减少前端构建复杂度。
- **HTMX**：在 HTML 属性中实现局部更新（AJAX/SSE），不需要大型前端框架即可实现现代交互。
- **Bootstrap 5 + Alpine.js**：快速 UI + 轻量响应式。

### 为什么选择 SSE 而不是 WebSocket 做 AI 流式输出？

- SSE 基于 HTTP，兼容性好，自动重连，适合**单向**服务端推送（Server → Client）。
- AI 问答场景只需要服务端逐字推送给客户端，不需要客户端频繁回传，SSE 更简单。
- WebSocket 适合双向高频通信（如在线协作、游戏），在这里属于过度设计。

### 为什么把业务逻辑下沉到 `app/services/`？

- **单一职责**：router 只处理 HTTP 协议相关事务（参数、响应、状态码）。
- **可测试性**：service 函数不依赖 HTTP 上下文，便于单元测试。
- **可复用性**：同一业务逻辑可被 router、Celery 任务、CLI 脚本复用。

---

## 核心函数与技术概念

### AI 聊天：Markdown 实时渲染（Block 级增量渲染）

**涉及文件**：`app/static/js/chat.js`、`app/static/js/library_insights.js`、`app/templates/chat/chat.html`

**核心思路**：

SSE 每收到一个 token，文本可能不完整。如果把整个文本直接丢给 `marked.parse()`，不完整的 Markdown 标记（如 `## 标题` 还没等到换行）会被误解析为块级元素，导致标题吞正文、列表错乱、代码块未闭合后全变 code。

**解决方案**：按最后一个 `\n\n` 将文本拆成两个区域：

| 区域                                           | 处理方式                                              | 原因                                               |
| ---------------------------------------------- | ----------------------------------------------------- | -------------------------------------------------- |
| **已完成块**（最后一个 `\n\n` 之前）   | `fixHeadingBodySplit` + `marked.parse()` 完整解析 | 已用双换行分隔的 Markdown 块是完整的，可以安全解析 |
| **当前编辑块**（最后一个 `\n\n` 之后） | `renderInlinePreview()` 仅渲染加粗/斜体/行内代码    | 正在流式输入中，不触发`#` `-` `>` `          |

**代码块特殊处理**：通过计数字符串中 `` ``` `` 的出现次数判断是否在未闭合的代码块内。若未闭合（奇数次），从最后一个 `` ``` `` 行开始到文本末尾全部按 `<pre><code>` 渲染，不解析 Markdown。

**新增函数职责**：

| 函数                          | 职责                                                             |
| ----------------------------- | ---------------------------------------------------------------- |
| `hasUnclosedFence(text)`    | 统计 ``` 出现次数，奇数 → 代码块未闭合                          |
| `findFenceStart(text)`      | 定位未闭合代码块的起始行号                                       |
| `renderInlinePreview(text)` | HTML 转义 + 仅转换**加粗** / *斜体* / `行内代码`       |
| `fixHeadingBodySplit(text)` | 修正已完成块中`## 标题。正文` 粘连（含无空格和有空格两种格式） |
| `renderBlocks(text)`        | 拆分成已完成块+当前编辑块，分别渲染后拼接                        |
| `renderMarkdown(text)`      | 入口：代码块检测 → 分发给 renderBlocks 或代码模式               |

**与旧方案的关键差异**：

| 维度       | 旧方案                                                                            | 新方案                                             |
| ---------- | --------------------------------------------------------------------------------- | -------------------------------------------------- |
| 渲染触发   | 每 token 全文`marked.parse()`                                                   | 每 token 只解析已完成块，编辑块仅内联预览          |
| 预处理     | `fixMarkdownBlock` 9 步正则修补 + `splitListItems` + `processMarkdownFixes` | 仅`fixHeadingBodySplit` 对已完成块做标题粘连修正 |
| 代码块保护 | `processMarkdownFixes` 按 ``` 分段跳过                                          | 未闭合检测 → 尾部按`<pre><code>` 渲染           |
| 代码量     | ~178 行                                                                           | ~130 行                                            |
| 块级误解析 | 常见（标题吞正文、列表错乱）                                                      | 消除（编辑块不触发任何块级标记）                   |

**学到的点**：流式 Markdown 渲染的核心难点不是"如何解析 Markdown"，而是**区分哪些内容已经完整、哪些还在编辑中**。用 `\n\n` 作为完整性信号简单有效——Markdown 规范中块级元素之间本就要求空行分隔。

---

### RAG 检索：`retrieve_context()` 与查询改写

**涉及文件**：`app/services/rag_service.py`、`app/config.py`、`app/routers/chat.py`

**核心流程**：

```text
用户提问
  → embed_text(query) 生成向量
  → retrieve_chunks() 向量检索本地文献
  → retrieve_wiki_pages() 向量检索 Wiki
  → （可选）rewrite_query_for_rag() 生成多个检索变体
  → 合并、去重、返回 (local_items, web_papers)
```

**为什么查询改写默认关闭？**

- 改写需要额外一次 LLM 调用，增加延迟和成本。
- 简单问题不需要改写，反而可能引入歧义。
- 复杂/跨语言问题开启后，可以提升召回率。

**学到的点**：功能开关是工程化中控制成本和风险的重要手段。

---

### 学术搜索：`rank_papers_diverse()` 与论文分层

**涉及文件**：`app/services/search_service.py`、`app/constants.py`

**核心思路**：

- 以 OpenAlex 为主源，用多种排序策略（引用数、相关度、发表时间）获取候选，提升多样性。
- 把论文分成三层：
  - `顶刊/顶会`：venue 匹配 `TOP_VENUES` 白名单
  - `高引用`：`cited_by_count >= 100`，作为 SCI 一二区 / 高影响力代理
  - `其他`：普通论文
- 每层内随机打乱，再轮询抽取，保证高价值论文露出且每次结果不同。

**为什么不用单一排序？**

- 单一排序（如只按引用数）会导致结果固化，用户每次搜到同样的几篇论文。
- 分层 + 随机 + 多策略可以兼顾质量、相关性和多样性。

**学到的点**：搜索排序不只是“谁更相关”，还要考虑**多样性**和**用户可感知价值**。

---

## 问题排查与解决方案

### 1. AI 聊天实时渲染字体不一致

**现象**：AI 回复字体和用户输入字体不同，刷新后变正确。

**根因**：

- 实时消息和历史消息的 DOM 结构不一致。
- 实时消息用了 `.msg-content > .content > p`。
- 历史消息直接是 `.msg-content > p`。
- CSS 中 `.msg-content` 的 `font-family` 被 `inherit` 覆盖，导致子元素没继承到中文字体。

**解决**：

- 去掉 `.content` 包装层，统一为 `.msg-content`。
- `.msg-content` 显式指定中文字体，子元素 `font-family: inherit`。

**学到的点**：实时渲染和历史渲染必须保持 DOM 结构一致，CSS 继承要显式控制。

---

### 2. 登录报 500：数据库连接失败

**现象**：登录时提示服务失败，查看日志是 `socket.gaierror: [Errno 11001] getaddrinfo failed`。

**根因**：PostgreSQL 数据库没有启动，FastAPI 在需要查询用户时才尝试连接数据库。

**解决**：

- 启动 Docker Compose 完整栈。
- 停止冲突的 Windows 原生 uvicorn，避免端口占用。

**学到的点**：服务启动成功不代表所有依赖都健康，真正的数据库连接发生在第一次请求时。

---

### 3. 顶刊顶会搜索 500：OpenAlex 返回 null 字段

**现象**：顶刊顶会搜索直接 500。

**根因**：OpenAlex 响应中 `primary_location.source`、`authorships[].author`、`open_access` 可能为 `null`，代码用 `dict.get("key", {}).get(...)` 链式调用时会崩溃。

**解决**：改为防御式取值：`(obj.get("key") or {}).get(...)`。

**学到的点**：外部 API 的响应结构不能信任，任何嵌套对象都可能是 `null`。

---

### 4. 联网学术搜索总是返回同样结果

**现象**：每次搜同样的词，结果几乎不变。

**根因**：

- 只用一个数据源（arXiv）。
- 只按一种方式排序。
- 没有去重和随机化。

**解决**：

- 引入 OpenAlex 多策略搜索。
- 论文分层后组内随机打乱。
- 轮询抽取，保证多样性。

**学到的点**：搜索结果质量不仅取决于数据源，还取决于**排序策略**和**去重/随机化**。

---

### 5. OpenAlex / Semantic Scholar 429 限流

**现象**：搜索结果为空，日志显示 429 Too Many Requests。

**根因**：公开学术 API 有速率限制，短时间内多次请求会触发。

**解决**：

- 多策略请求改为串行 + 间隔 0.5s。
- 单请求增加 3 次重试，遇到 429 延迟后重试。

**学到的点**：免费 API 必须考虑**速率限制**和**降级策略**。

---

### 6. 静态文件修改后浏览器没变化

**现象**：改了 `chat.js`，页面行为没变。

**根因**：浏览器缓存了旧版本 `chat.js?v=9`。

**解决**：在 `chat.html` 中升级版本号 `chat.js?v=12`，强制刷新。

**学到的点**：前端静态文件必须做**缓存 busting**。

---

### 8. SSE token 换行符丢失

**现象**：AI 流式回答 Markdown 格式全部失效，所有内容渲染成一行，没有段落、标题、列表。

**根因**：SSE 协议以 `\n` 作为字段行结束符，以 `\n\n` 作为事件结束符。`yield f"data: {token}\n\n"` 中，若 token 本身包含 `\n`（如 LLM 输出段落换行时），整个 SSE 行格式被破坏：

```
# token = "hello\nworld" 发送字节流：
data: hello        ← 字段值仅 "hello"
world              ← 无效字段，SSE 解析器忽略
                   ← 事件结束
```

客户端 `event.data = "hello"`，`"world"` 永远丢失。

**解决**：用 `json.dumps` 编码 token，将 `\n` 转义为 `\\n`：

```python
# chat.py
yield f"data: {json.dumps(token, ensure_ascii=False)}\n\n"
```

```javascript
// chat.js — 在控制消息分支之后
var token;
try { token = JSON.parse(event.data); }
catch (_) { token = event.data; }   // 兜底
answerText += token;
```

控制消息（`[DONE]`、`[ERROR]`、`[CITATIONS]`）作为裸字符串发送（不 JSON 编码），因为它们不含换行符，且要在 `JSON.parse` 分支之前匹配。

**学到的点**：SSE 不是任意二进制通道，data 字段必须是单行文本。含换行的内容必须转义（JSON / base64 / percent-encode 均可）再发送。

---

### 7. SSE 流式 Markdown 块级误解析（标题吞正文、列表错乱、代码块扩散）

**现象**：AI 流式回答中，标题和正文被渲染成同一个 `<h2>`、列表项错乱、代码块未闭合导致后续全部变成 `<code>`、h1/h2 视觉上无法区分。

**根因**：

- 旧方案每收到一个 SSE token 就对全文调用 `marked.parse()`，不完整的 Markdown 标记被提前解析为块级元素。例如 `## 核心结论。这是正文` 在还没输出到 `\n\n` 之前就被全量丢给 marked，整个文本变成 `<h2>`。
- 尝试用大量正则修补（`fixMarkdownBlock` 9 步骤、`splitListItems`、`processMarkdownFixes`）但正则永远滞后于 LLM 输出变体，且修补和 marked 解析互相干扰。
- CSS 中 h1-h3 字号/粗细差距极小（h1 1.15rem vs h2 1.05rem），视觉层级模糊。

**解决**：

- 重构为 **Block 级增量渲染**：按最后一个 `\n\n` 拆分文本，已完成块走 marked 完整解析，当前编辑块仅走 `renderInlinePreview`（HTML 转义 + 加粗/斜体/行内代码），不触发 `# - > |` 等块级标记。
- 新增代码块感知：统计 ``` 出现次数，奇数 → 未闭合 → 尾部按 `<pre><code>` 渲染。
- CSS：h1-h6 逐级递增字号/粗细（h1 1.25rem/700, h2 1.1rem/600, …, h6 0.8rem/600 + 灰色）。

**学到的点**：流式 Markdown 渲染的关键不是修补不规范的 Markdown，而是**不在不完整的文本上做块级解析**。`\n\n` 是 Markdown 规范中的自然块边界，用它作为「完整性」信号，比正则修补可靠得多。

---

### AI 聊天：SSE 流的真正暂停/停止

**涉及文件**：`app/routers/chat.py`、`app/services/rag_service.py`、`app/static/js/chat.js`

**核心思路**：

SSE 是单向推送协议，前端 `EventSource.close()` 只能让客户端停止接收，后端生成器会继续执行直到 LLM 流结束，并可能在 `finally` 中保存未完成的助手消息。

**解决方案**：

1. 前端生成唯一 `request_id`，通过 SSE URL 传给服务端。
2. 服务端维护 `_active_stop_events: dict[str, asyncio.Event]`。
3. 新增 `POST /chat/conversations/{id}/stop?request_id=...` 端点，用户点击停止时触发对应事件。
4. `stream_answer()` / `retrieve_context()` 在 IO 等待点检查 `stop_event.is_set()`，生成器循环内检查 `request.is_disconnected()`。
5. 停止后跳出循环，`finally` 中不再保存未完成的助手消息。

**学到的点**：

- `EventSource.close()` 不等于取消服务端任务，必须引入显式的跨请求取消机制。
- 用 `request_id` 而非 `conversation_id` 作为取消键，避免多标签页同时请求时互相误杀。
- 生成器退出时务必清理 `_active_stop_events`，防止内存泄漏。

---

### 异步服务中的 HTTP Client 复用

**涉及文件**：`app/services/http_client.py`、`app/main.py`、`app/services/rag_service.py`、`app/services/embedding_service.py`、`app/services/search_service.py`、`app/services/intent_service.py`

**核心思路**：

每次外部 API 调用都新建 `httpx.AsyncClient` 会导致重复 TCP/TLS 握手，显著增加首 token 延迟。应保持连接池复用。

**解决方案**：

1. 新增 `app/services/http_client.py`，提供 `get_async_client()` / `close_async_client()`。
2. 按事件循环 ID 缓存 client，避免跨 loop 复用导致异常。
3. FastAPI `lifespan` 在启动时预热、关闭时统一 `aclose()`。
4. 所有服务统一调用 `get_async_client()` 发送请求。

**注意点**：

- Celery worker 每个任务可能运行在独立事件循环，`get_async_client()` 的 loop 检测机制可自动为新 loop 创建 client。
- HTTP/2 需要安装 `h2` 包；默认关闭，避免未安装依赖的环境直接崩溃。
- 连接池参数（`max_connections`、`max_keepalive_connections`）应通过配置暴露，避免高并发下资源耗尽。

**学到的点**：IO 密集型应用中，**连接复用**是降低延迟最基础也最有效的优化之一。

---

### OpenAlex 精确查询与摘要回填

**涉及文件**：`app/services/search_service.py`、`app/constants.py`

**核心思路**：

OpenAlex 默认 `search=keyword` + `cited_by_count:desc` 是全文模糊匹配，容易召回主题不相关但高引用的论文；且 `abstract_inverted_index` 对很多作品缺失。

**解决方案**：

1. 默认排序改为 `relevance_score:desc`，关键词查询使用 `default.search:"term" AND ...` 精确组合。
2. 增加 `filter=type:article`，排除 dataset/book 等噪声。
3. 对 OpenAlex 缺失摘要的论文，按标题调用 Semantic Scholar 搜索回填摘要（仅回填前 N 篇，控制成本）。
4. 扩展 `VENUE_ALIASES` 覆盖 TPAMI/TIP/TNNLS/TKDE/TMI/MedIA 等常见缩写，提高 venue 匹配准确率。
5. 关键词过滤 `min_match_count` 从 1 提升到 2，进一步剔除弱相关结果。

**学到的点**：

- 学术搜索的「准确性」不只是数据源问题，更是**查询语法、排序策略、过滤条件**的组合问题。
- 外部 API 返回字段经常缺失，必须设计**回补机制**（fallback 到另一个 API 或本地知识），避免前端展示空白。

---

### 推荐意图识别与顶刊顶会严格过滤

**涉及文件**：`app/services/intent_service.py`、`app/routers/chat.py`、`app/services/recommendation_service.py`、`app/services/search_service.py`

**核心思路**：

用户说"给我推荐几篇顶刊顶会论文"时，系统原先把这句话当作普通学术问题走 RAG/LLM，没有真正调用推荐服务；推荐服务也只提取英文关键词，中文标题无法产生有效查询。

**解决方案**：

1. 新增 `is_recommendation_request()`，命中"推荐""顶刊顶会""相关论文"等模式即判定为推荐请求。
2. 聊天入口命中推荐意图后，直接调用 `get_recommended_papers(strict=True)` 并返回推荐列表，不再走 LLM。
3. `_extract_keywords()` 同时提取英文词和中文词（`[一-鿿]{2,}`），并过滤中英文停用词。
4. 推荐搜索改为 `asyncio.gather` 并发，用 `Semaphore(2)` 控制外部 API 并发量防 429。
5. `strict=True` 时严格过滤 `TOP_VENUES` 白名单，非顶刊顶会论文不进入结果；空结果不写入 24h 缓存，避免用户反复看到"暂无推荐"。

**学到的点**：

- 同一入口（聊天）承载多种任务时，需要在**意图层做分流**，而不是全部交给同一个 LLM pipeline。
- 推荐系统的关键词提取必须**覆盖用户实际使用的语言**（中英文），否则中文用户上传中文文献后无法生成有效查询。
- 缓存策略要考虑"空结果"和"失败结果"：空结果缓存会掩盖后续修复，应短缓存或不缓存。

---

## 可延伸学习方向
- **Celery 异步任务**：文献解析、Wiki 生成、质量分析等耗时任务异步化。
- **FastAPI 依赖注入**：`Depends(get_db)`、`Depends(get_current_user)` 的设计。
- **Alembic 数据库迁移**：模型变更后如何安全迁移。
- **Prompt Engineering**：SYSTEM_PROMPT 如何影响 LLM 输出格式。
- **Markdown 解析器原理**：marked.js、CommonMark、GFM 规范。
- **流式 Markdown 解析器设计模式**：Block 级增量渲染、Buffer 缓冲策略、状态机方法。
- **API 速率限制与重试策略**：指数退避、令牌桶、降级。

---

### 学术检索：严格主题匹配与可解释摘要

**问题**：外部学术 API 的“相关性”只能基于其通用索引；将高引用、最新与相关性结果直接混合，再在筛空时回退全部候选，会让“金属表面缺陷检测”变成泛目标检测论文。中文自然语言直接匹配英文标题/摘要也会失效。

**处理原则**：

1. 研究方向用于领域与期刊质量边界，用户的具体主题必须单独参与 API 查询和本地严格匹配。
2. 对可识别的中文专业短语使用受控中英文学术词表，而非为每次检索调用 LLM；未知短语保留原词，避免模型改写漂移和额外费用。
3. 候选论文必须完整命中至少一组具体主题术语；结果不足时返回较少但相关的结果并提示细化关键词，不能用不相关论文凑满数量。
4. “创新点”不能由系统凭标题臆测。可先从原始摘要中抽取包含 `we propose`、`we introduce`、`novel` 等表述的句子，明确标为“摘要要点”；若要中文 AI 解读，应设计为用户按需触发。

**学习点**：学术搜索的质量目标应优先是精确率与可解释性，而不是固定返回条数。把来源摘要、提取规则和 AI 生成的解读明确区分，能降低用户误把系统概括当作论文原始结论的风险。

### AI 问答：多模式 RAG 的降级一致性原则

**涉及文件**：`app/services/rag_service.py`、`app/routers/chat.py`

**问题**：

`stream_answer()` 有4种 `mode`（default / deep_reading / survey / writing），各自对 `context_section` 是否为空的处理不一致：

- `deep_reading`：用 `if context_section:` 条件——没资料时静默回退到普通问答，用户不知道为什么得不到结构化精读
- `survey` / `writing`：无条件进入，把"未检索到相关文献"字符串填入 prompt，LLM 会基于专业知识生成内容（可接受）

**处理原则**：

精读（deep_reading）与综述/写作的降级策略应有意区分：

| mode | 无 context 时行为 | 理由 |
|------|-------------------|------|
| `deep_reading` | 直接 yield 提示，不调 LLM | 精读依赖原文内容，没有内容无法分析，告知用户上传文献比用通用知识回答更诚实 |
| `survey` | 调 LLM，基于专业知识生成综述 | 综述可以不依赖具体文献，LLM 本身有足够的领域知识 |
| `writing` | 调 LLM，基于专业知识辅助写作 | 写作辅助（润色/翻译）可以在没有参考文献时完成 |

**学到的点**：不同 RAG 模式对"无上下文"的正确响应不同——不要用统一策略一刀切。关键问题是：*这个模式在没有检索结果时还能有效工作吗？* 不能就提示用户，能就让 LLM 用专业知识补充。

---

### 对话记忆压缩：早期消息的覆盖范围

**涉及文件**：`app/routers/chat.py`，`_compress_old_messages()`

**问题**：

`_compress_old_messages(old_messages[-12:])` 只压缩末尾12条，对于长对话（30+ 轮），早期关键上下文（如"我在研究医学图像分割"、"针对BRATS数据集"）被彻底丢弃，没有进入 LLM 摘要。

**修复方案**：

移除 `[-12:]` 截断，改用字符预算控制：把所有早期消息每条限200-400字符后拼接，总长超过 6000 字符时截断并标注 `[早期对话已截断]`。

**学到的点**：对话记忆压缩的目的是*保留关键信息*，不是减少消息数量。硬截断末尾N条等于扔掉了最重要的早期背景。正确的做法是先把所有内容纳入（每条截短），再用总字符预算做全局限制。

---

## 更新约定

### AI 流式输出的推理隔离与断线重试一致性

**问题**：部分兼容 OpenAI 协议的模型会在 `reasoning_content` 中返回内部推理；若把该字段当成正文转发，会泄露不应展示的内容。SSE 断线后若持久化部分回答，而前端又带着原问题自动重试，会在后续会话上下文中留下残片或重复问题。

**处理原则**：

1. 仅将 `delta.content` 视为可展示、可持久化的回答；`reasoning_content` 一律忽略。
2. 自动断线或生成异常时不保存部分回答，让重试只复用已保存的用户问题。
3. 只有服务端确认收到用户的显式停止信号时，才保存部分回答，并加上“生成已停止”标记。

**学习点**：流式可靠性不仅是连接能否恢复，还包括持久化状态能否与重试语义一致。应区分“用户主动取消”“客户端断线”和“服务端生成失败”三种结束原因。

### RAG 的“检索资料”不等于精确引用

**问题**：若系统把全部检索命中直接显示为“引用来源”，用户会自然认为回答中的每个结论都由这些资料逐条支撑；实际上当前模型没有返回来源使用记录。

**处理原则**：在未实现逐段来源标注前，将该区域称为“本次检索资料”，准确传达它是回答生成时提供的候选上下文。要实现精确引用，需要模型输出受约束的来源编号，并在服务端验证编号属于本次检索集合。

### 多查询 RAG 的结果融合与上下文预算

**问题**：查询改写会产生多个候选排序；直接拼接各排序结果会把弱相关资料成倍带入上下文，降低答案聚焦度并挤占模型窗口。

**处理原则**：用倒数排名融合（RRF）奖励在多个查询中都靠前的资料，再限制最终条目数与字符预算。Wiki 向量检索必须采用相似度阈值；通用网页搜索只在学术来源不足时补位。

- 每次新需求涉及新概念或解决方案时，补充到对应分类下。
- 不写流水账，只记录**有复用价值的知识点**和**可写进简历的问题解决案例**。
# 推荐系统：将用户当前意图作为排序约束

推荐系统不能只把用户当前提问当成一个“附加搜索词”。若缓存键只有用户 ID，或后续过滤/排序只依赖长期画像（研究方向、历史文献），不同细分主题会相互污染，表现为推荐跑题且结果不稳定。

本项目的处理原则：

- 带具体当次主题的请求应与默认推荐缓存隔离；没有可区分的缓存键时，不读写该通用缓存。
- 当前主题应同时进入候选检索、相关性过滤和排序；研究方向只用于召回补充，不能绕开当前主题约束。
- 对“推荐几篇论文”等意图套话先清理，再构造检索词，避免它们污染学术搜索。
- 结果列表应直接给出可验证的质量信号（主题匹配、发表渠道/等级、引用、年份），不要只显示难以理解的内部综合分。

# 混合学术检索的来源隔离

学术搜索应将“稳定元数据源”和“公开网页来源”分层：OpenAlex、Semantic Scholar 等 API 用于标题、摘要、年份和引用量等可核验字段；导航站、镜像站和需要登录的学术平台只能作为最佳努力召回与继续检索入口。每个来源必须独立超时、失败隔离，并在日志中保留诊断信息，不能因为一个站点的登录页、验证码或超时阻断整次搜索。

网页来源返回的候选在进入结果页前需要和 API 结果按 DOI、题名、首作者和年份合并。排序仍应以用户主题贴合度为第一优先级，再比较顶刊顶会、年份和引用量，避免来源数量掩盖相关性。
## 2026-07-13 Academic retrieval source boundaries

- Navigation portals are not paper metadata sources: `ac.ruanmao.net` and `yanweb.top` remain public continuation links, not stable title/abstract feeds.
- X-MOL public detail pages can verify or enrich a known paper's metadata and abstract, but anonymous advanced search redirects to login.
- Semantic Scholar may return 429 for anonymous traffic. Ignore a non-ASCII configured key so it cannot cause HTTP header encoding failures; production should use a valid key and retain OpenAlex fallback.
## 2026-07-13 导航站与学术检索

- 导航站只解决“从哪里搜”，不能作为论文元数据源。系统应把下游站点按自动检索、详情核验、受限跳转分层处理。
- 对登录、验证码、付费或反爬页面，生成带检索词的来源直达链接，不保存账号、不绕过限制；对公开来源失败采用独立日志和降级。
- 主题匹配必须落在题名或摘要。期刊会议、年份与引用量只用于通过主题门槛后的排序，不能替代细分主题相关性。

## 2026-07-13 中文推荐意图与检索扩展

- 中文推荐问题不能直接把整句或长中文片段当作唯一主题词。像“当前的金属表面缺陷检测”应先剥离请求套话，再扩展为可被英文论文库理解的核心词和同义检索短语。
- 推荐链路的主题过滤要区分“用户原词”和“同义扩展词”：短英文主题可以要求全部命中，中英混合主题应要求足够多信号命中，否则会把精确英文论文误判为不相关。
- 对话式推荐需要读取历史，但只应在“继续、这个方向、类似”等依赖前文的追问中合并最近用户问题；新主题请求不能被旧历史污染。
- 排序字段来自外部源时必须归一化空值，例如 `published_date` 可能为 `None`，不能直接与字符串一起排序。

## 2026-07-14 SSE 断开检测边界

- 在 FastAPI/Starlette 的 `StreamingResponse` 中，不要在每个 token 前主动轮询 `request.is_disconnected()` 来决定是否继续输出。该检查在浏览器 EventSource、代理或测试环境下可能误判，造成首 token 前中断。
- 流式生成应优先依赖 ASGI 在真实断开时取消生成器；业务层只处理显式停止信号和生成异常。
- 如果日志显示 LLM 接口 200、但没有 assistant 消息保存且前端无输出，应优先排查流式中断条件，而不是先怀疑模型或检索源。
- Redis 停止信号如果同时承担“请求归属注册”和“停止标记”两种职责，检查函数必须读取结构化字段，例如 `stopped:true`；不能只用 key 是否存在判断停止，否则注册动作本身就会终止生成。

## 2026-07-14 意图识别口语化规则

- 默认不检索策略下，规则层要覆盖高频口语检索表达，例如“有没有相关的文献”。这类句子不应依赖 LLM 二次判断，否则多一个助词就会落入灰色地带。
- 推荐/顶刊/顶会可以在聊天入口走专门推荐路径，但通用意图函数也应返回“需要知识”，方便文献库洞察等其它入口复用同一判断。
## 双轨学术检索与 venue 分级

当聚合型 API 的召回、venue 字段或覆盖范围不能满足检索需求时，应将两类体验明确区分：

- **结构化检索**：只展示可核验、可收藏、可做质量分析的系统内论文对象。
- **外部跳转检索**：只生成数据库官方查询 URL，由用户在 DBLP、Crossref、Google Scholar、知网等来源继续搜索；不将跳转页伪装成系统检索结果，也不绕过登录或权限限制。

顶刊/顶会不是 OpenAlex 的原生权威字段。分级应维护项目白名单与别名映射，先移除论文集前缀、年份和标点，再做精确别名或独立缩写匹配，并向用户展示命中的标准 venue。不要使用宽松子串匹配，否则会将 `Pattern Recognition Letters` 等相近刊名误标为 `Pattern Recognition`。

## 2026-07-14 AI 问答的双轨联网上下文

“联网搜索”在对话助手中至少有两种不同含义，不能混用：

- **普通网页资料**：用于当前版本、新闻政策、产品信息、工具用法和常规知识补充。字段应是 `title/url/snippet/source/published_at`，回答中只能称为网页资料或联网资料。
- **学术论文证据**：用于论文推荐、相关文献、相关研究和顶刊顶会请求。字段应包含题名、作者、年份、摘要、DOI、venue、来源链接等，回答中才能作为论文证据叙述。

实现上应先做 route decision，再决定检索器，而不是让一个 `include_web` 参数直接进入论文检索。否则用户打开“联网搜索”后，普通知识问题会被 OpenAlex 等论文 API 限制住；反过来，论文推荐又可能被普通网页噪声污染。

推荐的边界：

1. 寒暄/闲聊不检索。
2. 常规知识问答在联网开关开启时查普通网页，不搜论文。
3. “最新/当前/版本/政策/新闻”等实时问题优先查普通网页。
4. “论文/文献/相关研究/推荐/顶刊顶会”才走学术检索。

---

### 精读模式：向量检索与全文分析的根本矛盾

**涉及文件**：`app/services/rag_service.py`（`retrieve_full_document`）、`app/routers/chat.py`

**问题**：

精读分析需要 LLM 看到完整的5章结构（方法/创新为重点），但 RAG 向量检索每篇文档最多返回 `max_chunks_per_doc=3` 个相似分块。三个随机碎片根本无法支撑”充分展开第3章方法创新”的要求。这是设计上的根本矛盾：向量检索为”跨多篇文献找相关段落”设计，精读为”看完一篇论文所有内容”设计。

**解决方案**：

精读时绕过向量检索，调用 `retrieve_full_document()` 重新解析原文件：
- PDF/TXT：直接使用 `parsed.text` 全文
- DOCX：利用 `heading` 结构插入章节标记，如 `[第3章 Method]`
- 12000 字符上限（约5000 token），可覆盖大多数论文全文
- 通过 `deep_reading_context` 参数传给 `stream_answer()`，跳过向量检索结果

**学到的点**：同一个”文档检索”需求在不同场景下含义完全不同。跨文献 Q&A 需要语义相关的碎片；精读单篇需要按章节顺序的完整全文。两者不能共用同一个检索路径，必须在意图层分叉。

---

### 临时文档（对话上传）与正式文档的处理分级

**涉及文件**：`app/tasks/document_tasks.py`、`app/routers/chat.py`

**问题**：

AI 问答区上传的临时文档（`is_temporary=True`）和文献库上传的正式文档走完全相同的 Celery 流水线（解析→分块→embedding→Wiki），但临时文档仅用于单次精读分析，分块和 embedding 的结果根本不会被使用。浪费计算资源，还让用户等待不必要的”处理中”时间。

**处理原则**：

| 类型 | 处理逻辑 | 原因 |
|---|---|---|
| 临时文档（对话上传） | 上传即 `status=completed`，不分块，不 embedding，不生成 Wiki | 精读时由 `retrieve_full_document()` 重解析，结果不持久化 |
| 正式文档（文献库上传） | 完整流水线：分块→embedding→Wiki | 支持跨文献向量检索、推荐、Wiki 知识图谱 |

**实现**：`chat.py` 上传端点直接 `document.status = “completed”; await db.commit()`，不调用 `process_document.delay()`。

**学到的点**：不同生命周期的资源应该有不同的处理路径。把”一次性分析用的临时文件”和”长期存储用的文献库文件”送到同一条处理流水线，是过度设计。精读依赖重解析原文，与 embedding 无关，因此 embedding 对临时文档毫无价值。

---

### pgvector 向量维度不匹配问题

**涉及文件**：`alembic/versions/f9c3d2e1a4b5_fix_wiki_pages_embedding_dimension_to_1024.py`

**现象**：

文献上传处理卡在”处理中”，Celery 日志报 `expected 1536 dimensions, not 1024`，任务重试3次（每次等10秒）后失败。

**根因**：

切换 embedding 模型（从 OpenAI text-embedding-3-small 1536维 → DashScope text-embedding-v4 1024维）时，迁移 `b8ae1e4fbf6a` 只修改了 `document_chunks.embedding`，遗漏了 `wiki_pages.embedding`，它仍是 `vector(1536)`。

**学到的点**：换 embedding 模型时必须检查所有含向量列的表，不止是最常用的那个。在迁移里应一次性修改所有相关列。同时，Celery 任务的”重试后最终标记失败”机制会让文献长时间停在”处理中”，而不是立刻报错，容易让问题被掩盖。

---

### SSE 前端状态管理：`sendBtn.disabled` 的生命周期

**涉及文件**：`app/static/js/chat.js`

**问题**：

`ensureConversation()` 函数在内部将 `sendBtn.disabled = true`（正在创建会话），但只在 catch 块里重置为 `false`。正常成功路径不重置。

这个函数被两处调用：
1. 表单提交时（正常 — `finishStream()` 最终会重置按钮）
2. 文件上传前（问题 — 上传成功后没有任何地方重置按钮）

结果：上传文件成功后，发送按钮永久禁用，用户无法发送消息。

**修复**：在上传成功的回调里显式重置：
```js
sendBtn.disabled = false;
sendBtn.textContent = '↑';
sendBtn.title = '发送';
sendBtn.setAttribute('aria-label', '发送');
sendBtn.classList.remove('chat-stop-btn');
```

**学到的点**：共享 UI 状态（如按钮的 disabled 状态）在多个调用路径共用同一个函数时，必须在每个出口都明确恢复状态，不能依赖”某个其他流程最终会恢复”的隐式假设。按钮状态机的每个状态变更都应有对应的恢复点，且最好封装成成对的 enable/disable 函数。
5. prompt 中必须区分“联网网页资料”和“联网论文证据”，避免模型把网页伪装成论文引用。
