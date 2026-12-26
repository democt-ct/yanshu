"""应用配置管理，统一通过 pydantic-settings 读取环境变量。"""

from functools import lru_cache

from pydantic import Field
from pydantic_settings import BaseSettings, SettingsConfigDict


class Settings(BaseSettings):
    """应用配置类。"""

    model_config = SettingsConfigDict(
        env_file=".env",
        env_file_encoding="utf-8",
        extra="ignore",
    )

    # 应用
    app_name: str = Field(default="研枢", alias="APP_NAME")
    app_environment: str = Field(default="development", alias="APP_ENV")
    secret_key: str = Field(default="change-me", alias="SECRET_KEY")
    debug: bool = Field(default=False, alias="DEBUG")
    log_level: str = Field(default="INFO", alias="LOG_LEVEL")
    cookie_secure: bool = Field(default=False, alias="COOKIE_SECURE")

    # 数据库
    database_url: str = Field(
        default="postgresql+asyncpg://lab:lab_password@127.0.0.1:5432/lab_management",
        alias="DATABASE_URL",
    )
    db_null_pool: bool = Field(default=False, alias="DB_NULL_POOL")

    # Redis
    redis_url: str = Field(default="redis://127.0.0.1:6379/0", alias="REDIS_URL")

    # LLM
    llm_base_url: str = Field(default="https://api.deepseek.com/v1", alias="LLM_BASE_URL")
    llm_api_key: str = Field(default="", alias="LLM_API_KEY")
    llm_model: str = Field(default="deepseek-chat", alias="LLM_MODEL")
    embedding_model: str = Field(default="text-embedding-3-small", alias="EMBEDDING_MODEL")
    embedding_dimension: int = Field(default=1024, alias="EMBEDDING_DIMENSION")
    embedding_base_url: str | None = Field(default=None, alias="EMBEDDING_BASE_URL")
    embedding_api_key: str | None = Field(default=None, alias="EMBEDDING_API_KEY")
    # dashscope = 阿里百炼原生 TextEmbedding API，openai = OpenAI 兼容接口
    embedding_provider: str = Field(default="auto", alias="EMBEDDING_PROVIDER")
    embedding_batch_size: int = Field(default=50, alias="EMBEDDING_BATCH_SIZE")
    # DashScope 单次最多 25 条文本
    embedding_dashscope_batch_max: int = Field(default=25, alias="EMBEDDING_DASHSCOPE_BATCH_MAX")

    # 学术搜索外部 API（建议配置 Key，可显著降低 429 限流）
    openalex_api_key: str | None = Field(default=None, alias="OPENALEX_API_KEY")
    # OpenAlex 礼貌池联系邮箱：填真实可联系邮箱比占位邮箱更符合其使用规范
    openalex_mailto: str = Field(default="admin@example.com", alias="OPENALEX_MAILTO")
    semantic_scholar_api_key: str | None = Field(default=None, alias="SEMANTIC_SCHOLAR_API_KEY")

    # 搜索缓存
    search_cache_enabled: bool = Field(default=True, alias="SEARCH_CACHE_ENABLED")
    search_cache_ttl_seconds: int = Field(default=3600, alias="SEARCH_CACHE_TTL_SECONDS")

    # 搜索请求/重试参数
    search_timeout_seconds: float = Field(default=30.0, alias="SEARCH_TIMEOUT_SECONDS")
    # 学术结构化检索的整页预算：结构化来源并行的硬截止。
    # 2026-11-15 由 6s 提到 10s：实测单源超时=预算-2=4s 对 OpenAlex 多策略
    # 检索过紧，反复超时还会触发 120s 软冷却，造成"结构化源集体不可用"。
    # asyncio.wait 在全部来源提前完成时立即返回，常规查询不会真的变慢。
    search_academic_budget_seconds: float = Field(
        default=10.0, alias="SEARCH_ACADEMIC_BUDGET_SECONDS"
    )
    search_source_cooldown_seconds: int = Field(default=300, alias="SEARCH_SOURCE_COOLDOWN_SECONDS")
    # 非限流失败（超时 / 网络错误 / HTTP 5xx）的软冷却：一次瞬态失败不该把
    # 该来源全局封禁 5 分钟；但也不能太短，否则对持续挂起的慢源（如本机到
    # dblp.org）会形成“重试-超时-重试”风暴，拖慢每次请求。
    search_source_soft_cooldown_seconds: int = Field(
        default=120, alias="SEARCH_SOURCE_SOFT_COOLDOWN_SECONDS"
    )
    # 限流（429）冷却下限：服务端 Retry-After 若很小也不能压到极短，避免 429 风暴。
    search_source_cooldown_min_seconds: int = Field(
        default=30, alias="SEARCH_SOURCE_COOLDOWN_MIN_SECONDS"
    )
    # 降级结果（任一来源 failed/cooldown）的缓存 TTL：缩短到 60s，来源恢复后
    # 能尽快重取新结果，杜绝“冷却恢复但缓存继续吐旧降级结果”。
    search_cache_degraded_ttl_seconds: int = Field(
        default=60, alias="SEARCH_CACHE_DEGRADED_TTL_SECONDS"
    )
    # 退避策略（阶段 2.1）：固定 1.5s、最多 2 次尝试（1 次重试），
    # 单源最坏白等 1.5s（原指数 2s+4s=6s）。服务端 Retry-After 仍优先尊重。
    search_max_retries: int = Field(default=1, alias="SEARCH_MAX_RETRIES")
    search_retry_base_wait: float = Field(default=1.5, alias="SEARCH_RETRY_BASE_WAIT")
    # 上游 Retry-After 上限：超过该值直接放弃本次来源，防止 OpenAlex 之类
    # 偶尔返回数小时等待时间把请求挂死。
    search_retry_max_wait: float = Field(default=5.0, alias="SEARCH_RETRY_MAX_WAIT")
    # 来源级跨请求节流：同一外部来源在全局（跨用户、跨请求）层面的并发上限
    # 与两次请求启动的最小间隔。单次搜索内部的信号量只约束本次请求，叠加
    # 多用户/多轮 Agent 循环的请求风暴由这里兜住。
    search_throttle_concurrency: int = Field(default=2, alias="SEARCH_THROTTLE_CONCURRENCY")
    search_throttle_min_interval_ms: int = Field(
        default=300, alias="SEARCH_THROTTLE_MIN_INTERVAL_MS"
    )
    # Semantic Scholar 无有效 API Key 时走匿名共享池，限流最凶：并发固定为 1，
    # 启动间隔单独放宽（毫秒）。
    semantic_scholar_throttle_interval_ms: int = Field(
        default=1000, alias="SEMANTIC_SCHOLAR_THROTTLE_INTERVAL_MS"
    )

    # 浏览器学术检索：只用于公开页面的候选补充，不保存登录态或 Cookie。
    academic_browser_search_enabled: bool = Field(
        default=True, alias="ACADEMIC_BROWSER_SEARCH_ENABLED"
    )
    academic_browser_sources: str = Field(
        default="x_mol,baidu_xueshu,google_scholar_mirror",
        alias="ACADEMIC_BROWSER_SOURCES",
    )
    academic_browser_timeout_seconds: float = Field(
        default=8.0, alias="ACADEMIC_BROWSER_TIMEOUT_SECONDS"
    )
    # 谷歌学术镜像站基址（如 https://scholar.example.com）；留空表示未启用镜像源。
    google_scholar_mirror_url: str = Field(default="", alias="GOOGLE_SCHOLAR_MIRROR_URL")

    # HTTP 客户端连接池
    http_http2_enabled: bool = Field(default=False, alias="HTTP_HTTP2_ENABLED")
    http_max_connections: int = Field(default=100, alias="HTTP_MAX_CONNECTIONS")
    http_max_keepalive_connections: int = Field(default=20, alias="HTTP_MAX_KEEPALIVE_CONNECTIONS")
    http_connect_timeout: float = Field(default=10.0, alias="HTTP_CONNECT_TIMEOUT")
    http_read_timeout: float = Field(default=300.0, alias="HTTP_READ_TIMEOUT")
    http_write_timeout: float = Field(default=60.0, alias="HTTP_WRITE_TIMEOUT")
    http_pool_timeout: float = Field(default=10.0, alias="HTTP_POOL_TIMEOUT")

    # RAG
    chunk_size: int = Field(default=300, alias="CHUNK_SIZE")
    chunk_overlap: int = Field(default=60, alias="CHUNK_OVERLAP")
    top_k: int = Field(default=8, alias="TOP_K")
    max_chunks_per_doc: int = Field(default=200, alias="MAX_CHUNKS_PER_DOC")
    rag_query_rewrite_enabled: bool = Field(default=False, alias="RAG_QUERY_REWRITE_ENABLED")
    rag_rewrite_variants: int = Field(default=3, alias="RAG_REWRITE_VARIANTS")
    rag_rewrite_temperature: float = Field(default=0.3, alias="RAG_REWRITE_TEMPERATURE")
    # 2048 会把 500~1000 字正文 + Markdown 格式开销的答案拦腰截断；
    # 4096 保证复杂技术问题能完整收尾。
    rag_max_tokens: int = Field(default=4096, alias="RAG_MAX_TOKENS")
    # 推理强度：low 防 reasoning_content 吞输出预算，medium 换取更深的专业回答。
    # 部署在非推理模型上时该参数会被服务端忽略（不支持时自动移除重试）。
    rag_reasoning_effort: str = Field(default="medium", alias="RAG_REASONING_EFFORT")
    # 精读模式专用：全文更长、输出更充分，需要比普通问答更大的预算
    rag_deep_reading_max_tokens: int = Field(default=4096, alias="RAG_DEEP_READING_MAX_TOKENS")
    rag_deep_reading_max_chars: int = Field(default=30000, alias="RAG_DEEP_READING_MAX_CHARS")
    rag_wiki_similarity_threshold: float = Field(
        default=0.35, alias="RAG_WIKI_SIMILARITY_THRESHOLD"
    )
    # 引用区相关性门槛（agent 工作模式）：search_knowledge 的 chunk 命中按向量
    # 相似度逐条过滤，低于此值不进参考来源——低分命中只是"查询足迹"（agent 顺路
    # 看一眼本地库），不是答案依据。默认 0.62 按实测校准：bge-m3 下跨域查询的
    # chunk 相似度 ≤0.604、同域相关 ≥0.620（2026-11-21 本库实测）；换 embedding
    # 模型需重新校准。0 或负数关闭过滤。关键词通道命中无分数，不受影响。
    rag_citation_similarity_threshold: float = Field(
        default=0.62, alias="RAG_CITATION_SIMILARITY_THRESHOLD"
    )
    rag_context_max_items: int = Field(default=6, alias="RAG_CONTEXT_MAX_ITEMS")
    rag_context_max_chars: int = Field(default=12000, alias="RAG_CONTEXT_MAX_CHARS")
    rag_context_chunk_max_chars: int = Field(default=1600, alias="RAG_CONTEXT_CHUNK_MAX_CHARS")
    # 混合检索：向量 + 关键词双通道，RRF 融合（v2 仅对向量候选 boost）。
    # 默认关闭：rerank 开启后关键词 boost 对排序净贡献为负（实测见 docs/LEARNING.md）
    rag_hybrid_keyword_enabled: bool = Field(default=False, alias="RAG_HYBRID_KEYWORD_ENABLED")
    rag_hybrid_keyword_candidates: int = Field(default=10, alias="RAG_HYBRID_KEYWORD_CANDIDATES")
    # Rerank 精排：向量检索取大候选池后交叉编码器精排，把排名靠后的黄金顶进上下文
    rag_rerank_enabled: bool = Field(default=True, alias="RAG_RERANK_ENABLED")
    rag_rerank_model: str = Field(default="BAAI/bge-reranker-v2-m3", alias="RAG_RERANK_MODEL")
    rag_rerank_candidates: int = Field(default=15, alias="RAG_RERANK_CANDIDATES")
    rag_rerank_top_n: int = Field(default=6, alias="RAG_RERANK_TOP_N")
    # Rerank 独立接入地址与密钥：embedding 切到本地模型（如 Ollama）后仍指向外部
    # rerank 服务；不填则回退 EMBEDDING_BASE_URL / EMBEDDING_API_KEY（旧部署兼容）
    rag_rerank_base_url: str | None = Field(default=None, alias="RAG_RERANK_BASE_URL")
    rag_rerank_api_key: str | None = Field(default=None, alias="RAG_RERANK_API_KEY")
    # 精排故障治理（P0）：连续失败/硬失败后进入冷却期，期间跳过外部调用直接走本地
    # 兜底，避免每次检索都白发一次必败请求。硬失败（401/402/403 = 密钥或余额问题）
    # 冷却更久；瞬时失败（超时/5xx/429）冷却更短。
    rag_rerank_transient_cooldown_s: float = Field(
        default=60.0, alias="RAG_RERANK_TRANSIENT_COOLDOWN_S"
    )
    rag_rerank_hard_cooldown_s: float = Field(
        default=600.0, alias="RAG_RERANK_HARD_COOLDOWN_S"
    )
    # 外部精排不可用时的本地兜底重排：词面匹配（缩写/型号/数字等精确词加权），
    # 只对含技术 token 的查询生效，避免把自然语言问题排乱。
    rag_local_rerank_enabled: bool = Field(
        default=True, alias="RAG_LOCAL_RERANK_ENABLED"
    )
    # LLM 并发控制：精读上下文重（约普通问答 10 倍 token），单独限更小并发；
    # 信号量满时请求排队等待而非报错，保护 DeepSeek 调用与服务器资源。
    llm_deep_reading_concurrency: int = Field(default=4, alias="LLM_DEEP_READING_CONCURRENCY")
    llm_qa_concurrency: int = Field(default=8, alias="LLM_QA_CONCURRENCY")
    # 信号量等待超时（秒），超时后提示系统繁忙
    llm_semaphore_wait_timeout: float = Field(default=60.0, alias="LLM_SEMAPHORE_WAIT_TIMEOUT")
    # 普通知识问答结果缓存：同方向高重复率问题直接命中缓存，省一次 LLM 调用
    qa_cache_enabled: bool = Field(default=True, alias="QA_CACHE_ENABLED")
    # 联网触发阈值（阶段 3.2）：本地证据的 top1 相关性分低于该值时自动联网补充。
    # 0 = 关闭（默认）。阈值不预设——先在真实问答上看分数分布，再由用户定。
    rag_web_trigger_score: float = Field(default=0.0, alias="RAG_WEB_TRIGGER_SCORE")
    # 流水线观测数据保留天数（超过即由 Celery 周期任务清理，§10-2）
    pipeline_retention_days: int = Field(default=30, alias="PIPELINE_RETENTION_DAYS")
    qa_cache_ttl_seconds: int = Field(default=7200, alias="QA_CACHE_TTL_SECONDS")
    # 意图 LLM 分类置信度低于该值时，knowledge 降级为附带本地文献检索的
    # literature/default，避免灰色问题静默变成无检索的自由回答。
    intent_confidence_threshold: float = Field(
        default=0.6, alias="INTENT_CONFIDENCE_THRESHOLD"
    )
    # 生成后校验：回答生成完毕后用一次轻量非流式 LLM 调用核对与检索资料的一致性
    qa_validation_enabled: bool = Field(default=True, alias="QA_VALIDATION_ENABLED")

    # 共享文献方向自动审核：标题+摘要 embedding 与方向画像的余弦相似度阈值。
    # ≥high 自动通过；<low 判不匹配（本人可强制确认）；中间地带交 LLM 判定。
    audit_enabled: bool = Field(default=True, alias="AUDIT_ENABLED")
    audit_sim_high: float = Field(default=0.62, alias="AUDIT_SIM_HIGH")
    audit_sim_low: float = Field(default=0.45, alias="AUDIT_SIM_LOW")
    audit_abstract_max_chars: int = Field(default=1500, alias="AUDIT_ABSTRACT_MAX_CHARS")

    # 视觉模型（图片内容理解 + 合规判定）：必须显式配置，不回退 embedding/LLM 配置
    vision_base_url: str | None = Field(default=None, alias="VISION_BASE_URL")
    vision_api_key: str | None = Field(default=None, alias="VISION_API_KEY")
    # SiliconFlow 实测可用（Qwen2.5-VL-7B 在该平台不可用）
    vision_model: str = Field(default="Qwen/Qwen3-VL-8B-Instruct", alias="VISION_MODEL")
    vision_max_image_mb: int = Field(default=10, alias="VISION_MAX_IMAGE_MB")

    # 内容安全：图片合规走视觉模型 safe 字段，文本走敏感词自动机
    content_safety_enabled: bool = Field(default=True, alias="CONTENT_SAFETY_ENABLED")
    content_safety_words_path: str = Field(
        default="app/data/sensitive_words.txt", alias="CONTENT_SAFETY_WORDS_PATH"
    )

    # PDF 解析后端：builtin（自研 PyMuPDF 版式理解）/ marker（pdf-struct sidecar 结构化增强）
    pdf_parse_backend: str = Field(default="builtin", alias="PDF_PARSE_BACKEND")
    pdf_struct_base_url: str = Field(default="http://pdf-struct:8001", alias="PDF_STRUCT_BASE_URL")
    pdf_struct_timeout_seconds: float = Field(
        default=180.0, alias="PDF_STRUCT_TIMEOUT_SECONDS"
    )

    # 文献元数据富化：DOI → Crossref 回填缺失的标题/期刊/年份/作者（失败软降级）
    metadata_enrichment_enabled: bool = Field(
        default=True, alias="METADATA_ENRICHMENT_ENABLED"
    )
    metadata_enrichment_timeout: float = Field(
        default=10.0, alias="METADATA_ENRICHMENT_TIMEOUT"
    )

    # Wiki
    wiki_generation_enabled: bool = Field(default=True, alias="WIKI_GENERATION_ENABLED")
    wiki_max_entities_per_doc: int = Field(default=5, alias="WIKI_MAX_ENTITIES_PER_DOC")
    wiki_max_topics_per_doc: int = Field(default=3, alias="WIKI_MAX_TOPICS_PER_DOC")
    wiki_min_text_length: int = Field(default=100, alias="WIKI_MIN_TEXT_LENGTH")
    # 超过该长度的文献走 map-reduce 分层分析（全文覆盖），否则单次调用
    wiki_mapreduce_min_chars: int = Field(default=8000, alias="WIKI_MAPREDUCE_MIN_CHARS")
    wiki_map_batch_chars: int = Field(default=6000, alias="WIKI_MAP_BATCH_CHARS")
    wiki_map_max_batches: int = Field(default=12, alias="WIKI_MAP_MAX_BATCHES")
    wiki_map_concurrency: int = Field(default=3, alias="WIKI_MAP_CONCURRENCY")
    # 质量门控：LLM 对分析结果整体评分，低于阈值的页面落 needs_review
    #（不进 RAG、列表标记，待教师确认转正）；LLM 不可用时 fail-open 不阻断。
    wiki_review_gate_enabled: bool = Field(default=True, alias="WIKI_REVIEW_GATE_ENABLED")
    wiki_review_score_threshold: float = Field(
        default=0.6, alias="WIKI_REVIEW_SCORE_THRESHOLD"
    )

    # 推荐
    recommendation_recent_years: int = Field(default=3, alias="RECOMMENDATION_RECENT_YEARS")
    recommendation_recent_years_strict: int = Field(
        default=2, alias="RECOMMENDATION_RECENT_YEARS_STRICT"
    )
    recommendation_recent_min_ratio: float = Field(
        default=0.6, alias="RECOMMENDATION_RECENT_MIN_RATIO"
    )
    recommendation_novelty_weight: float = Field(
        default=0.35, alias="RECOMMENDATION_NOVELTY_WEIGHT"
    )
    recommendation_venue_weight: float = Field(default=0.30, alias="RECOMMENDATION_VENUE_WEIGHT")
    recommendation_impact_weight: float = Field(default=0.20, alias="RECOMMENDATION_IMPACT_WEIGHT")
    recommendation_relevance_weight: float = Field(
        default=0.15, alias="RECOMMENDATION_RELEVANCE_WEIGHT"
    )
    recommendation_prefer_recent_novelty_boost: float = Field(
        default=0.25, alias="RECOMMENDATION_PREFER_RECENT_NOVELTY_BOOST"
    )
    recommendation_search_from_years: int = Field(
        default=5, alias="RECOMMENDATION_SEARCH_FROM_YEARS"
    )
    recommendation_pool_multiplier: int = Field(default=3, alias="RECOMMENDATION_POOL_MULTIPLIER")
    # 推荐的一二区策略（2026-11-15 决定）：开启 = 中科院大类 1-2 区/
    # 领域顶会优先展示，数量不足时用其余相关候选补位（每篇标注等级）；
    # 关闭 = 完全按相关性与质量评分排序。历史上曾为"只推一二区"，现已放宽。
    recommendation_q1q2_only: bool = Field(
        default=True, alias="RECOMMENDATION_Q1Q2_ONLY"
    )

    # 推荐链路 LLM 功能开关：仅保留聊天入口的意图分类（可选 1 次 LLM 调用）
    recommendation_llm_intent_detection_enabled: bool = Field(
        default=False, alias="RECOMMENDATION_LLM_INTENT_DETECTION_ENABLED"
    )
    recommendation_llm_timeout_seconds: float = Field(
        default=5.0, alias="RECOMMENDATION_LLM_TIMEOUT_SECONDS"
    )
    # 仅靠 LLM（规则未命中）判定推荐时的最低置信度；规则命中不受此限制。
    recommendation_llm_min_confidence: float = Field(
        default=0.7, alias="RECOMMENDATION_LLM_MIN_CONFIDENCE"
    )
    # 离线 LLM 富化开关：用于后台生成方向核心词/venue 别名，不影响在线延迟
    recommendation_offline_enrichment_enabled: bool = Field(
        default=False, alias="RECOMMENDATION_OFFLINE_ENRICHMENT_ENABLED"
    )
    recommendation_enrichment_timeout_seconds: float = Field(
        default=30.0, alias="RECOMMENDATION_ENRICHMENT_TIMEOUT_SECONDS"
    )

    # JWT
    jwt_secret: str = Field(default="change-me", alias="JWT_SECRET")
    jwt_algorithm: str = Field(default="HS256", alias="JWT_ALGORITHM")
    jwt_expire_minutes: int = Field(default=1440, alias="JWT_EXPIRE_MINUTES")
    # 登录/注册验证码豁免开关：仅供本地开发与自动化评测开启，生产必须为 false。
    login_captcha_disabled: bool = Field(default=False, alias="LOGIN_CAPTCHA_DISABLED")

    # 上传
    upload_dir: str = Field(default="./uploads", alias="UPLOAD_DIR")
    max_upload_size_mb: int = Field(default=50, alias="MAX_UPLOAD_SIZE_MB")

    # Agent 代码沙箱（compose 内 sandbox 服务，internal 网络隔离）
    sandbox_url: str = Field(default="http://sandbox:8001", alias="SANDBOX_URL")
    # 为空时 run_code 工具返回未配置错误（安全降级），不中断 agent 循环
    sandbox_token: str = Field(default="", alias="SANDBOX_TOKEN")

    # 聊天 Agent（模块 C）：聊天场景比评测（240s）收紧的执行预算，.env 可调
    # 轮数 6→8（2026-11-05 实测：技能/PPT 类任务 7/11 顶格 6 轮；时间预算不变）
    # 批次5（决定"轮次不应硬性受限"）：agent_max_rounds 只是防实现 bug 的
    # 安全天花板（正常任务靠墙钟/Token/循环检测止损），不是业务限制。
    agent_max_rounds: int = Field(default=100, alias="AGENT_MAX_ROUNDS")
    agent_total_budget_s: float = Field(default=300.0, alias="AGENT_TOTAL_BUDGET_S")
    # 工作模式（聊天页交互式）墙钟预算：控制用户最长等待；评测与 /agent/run
    # 等非交互入口仍使用 agent_total_budget_s。
    # 聊天页工作模式墙钟预算（秒）：0 = 不限制（2026-11-18 决定解除硬截断）
    agent_chat_budget_s: float = Field(default=0.0, alias="AGENT_CHAT_BUDGET_S")
    # 聊天页工作模式 token 预算：0 = 不限制（防空转靠轮次/无进展/重复调用拦截）
    agent_chat_token_budget: int = Field(default=0, alias="AGENT_CHAT_TOKEN_BUDGET")
    # 切走再回问答页：TTL 内自动接着最近一次会话聊（2026-11-22 决定 24h），
    # 超时才开空白新会话；侧边栏"新建对话"始终可用。0 = 关闭该行为。
    chat_last_conversation_ttl_h: int = Field(
        default=24, alias="CHAT_LAST_CONVERSATION_TTL_H"
    )
    # 预算见底前为"总结作答"预留的时间上限；实际取 min(该值, 预算*35%)，
    # 小预算任务自动缩小，避免第一轮就把工具全部收走。
    agent_summary_reserve_s: float = Field(default=75.0, alias="AGENT_SUMMARY_RESERVE_S")
    # 连续 N 轮检索均无新证据 → 收走检索工具，要求基于已有信息作答（防"瞎搜 5 分钟"）
    agent_no_progress_limit: int = Field(default=2, alias="AGENT_NO_PROGRESS_LIMIT")
    # 任务级检索次数池（P0-3）：一次问答内所有检索工具（本地/论文/网页）共享的
    # 总次数上限；0 = 不限制。用完一起收回，逼模型基于已有资料作答。
    agent_search_pool: int = Field(default=6, alias="AGENT_SEARCH_POOL")
    # 全循环 prompt+completion 合计上限：到量收工具只许作答，防单次任务烧穿
    agent_total_token_budget: int = Field(
        default=400_000, alias="AGENT_TOTAL_TOKEN_BUDGET"
    )
    # Runtime v2 单轨开关（保留字段用于 .env 平滑兼容，运行期已全面单轨走 Runtime v2）
    agent_runtime_v2_enabled: bool = Field(
        default=True, alias="AGENT_RUNTIME_V2_ENABLED"
    )
    # 升级建议：快速问答命中信号时提示「可切换工作模式」，由用户点按钮决定，
    # 不再自动切换（2026-11-18 决定：误判会拖慢简单问题）
    agent_escalate_suggest_enabled: bool = Field(
        default=True, alias="AGENT_ESCALATE_SUGGEST_ENABLED"
    )
    # 快速问答的轻工具通道：动作类小需求（导出引用/存笔记/读全文/列文献）
    # 在快速问答里直接做掉，不切模式、不弹确认
    quick_tools_enabled: bool = Field(default=True, alias="QUICK_TOOLS_ENABLED")
    # 重型工具（run_code）执行前用户确认的超时秒数：超时按拒绝处理（PPT 批次2）
    agent_confirm_timeout_s: float = Field(default=600.0, alias="AGENT_CONFIRM_TIMEOUT_S")
    # ask_user 等待用户选择的超时秒数：超时回喂"用户未响应"，模型自行继续（回路批次4）
    agent_ask_timeout_s: float = Field(default=600.0, alias="AGENT_ASK_TIMEOUT_S")
    # 每用户每日问答额度（滑动 24h 窗口）；0 = 不限制；管理员豁免
    user_daily_chat_limit: int = Field(default=200, alias="USER_DAILY_CHAT_LIMIT")
    # Runtime v2 每日配额限流（0 = 不限制，生产建议设如 100 / 500000）
    user_daily_max_requests: int = Field(default=0, alias="USER_DAILY_MAX_REQUESTS")
    user_daily_max_tokens: int = Field(default=0, alias="USER_DAILY_MAX_TOKENS")
    # 登录页「一键体验（测试号）」按钮：开启后登录页出现一键登录，仅映射
    # TEST_LOGIN_EMAIL 对应账号（凭据公开在 README，供面试/体验；不想要就不开）
    test_login_enabled: bool = Field(default=False, alias="TEST_LOGIN_ENABLED")
    test_login_email: str = Field(default="", alias="TEST_LOGIN_EMAIL")
    # 注册准入策略默认值（可在管理员设置页免重启覆盖）：
    # open = 开放自助注册；invite = 需邀请码注册（默认）；closed = 关闭公开注册（仅管理员开户）
    registration_mode: str = Field(default="invite", alias="REGISTRATION_MODE")
    # 可选静态邀请码列表（逗号分隔），便于首启/自动化环境无需进后台即可发码
    registration_invite_codes: str = Field(default="", alias="REGISTRATION_INVITE_CODES")
    # 模型档案轮询间隔（秒）：Web 进程每隔这么久把生效档案同步进配置单例；0 = 关闭轮询
    # （Celery 任务入口仍会显式同步；测试环境在 conftest 里设为 0）
    llm_profile_sync_interval_s: int = Field(
        default=15, alias="LLM_PROFILE_SYNC_INTERVAL_S"
    )

    @property
    def max_upload_size_bytes(self) -> int:
        """返回最大上传文件大小（字节）。"""
        return self.max_upload_size_mb * 1024 * 1024

    def validate_production_settings(self) -> None:
        """Reject known-insecure authentication settings in production."""
        if self.app_environment.lower() != "production":
            return

        insecure_values = {"", "change-me", "change-me-in-production"}
        invalid_fields = [
            field
            for field, value in {
                "SECRET_KEY": self.secret_key,
                "JWT_SECRET": self.jwt_secret,
            }.items()
            if value.strip().lower() in insecure_values
        ]
        if invalid_fields:
            names = ", ".join(invalid_fields)
            raise RuntimeError(f"Production requires secure values for: {names}")
        if not self.cookie_secure:
            raise RuntimeError("COOKIE_SECURE must be true in production.")


@lru_cache
def get_settings() -> Settings:
    """获取配置单例。"""
    return Settings()
