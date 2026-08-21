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
    app_name: str = Field(default="LabManagement", alias="APP_NAME")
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
    semantic_scholar_api_key: str | None = Field(default=None, alias="SEMANTIC_SCHOLAR_API_KEY")

    # 搜索缓存
    search_cache_enabled: bool = Field(default=True, alias="SEARCH_CACHE_ENABLED")
    search_cache_ttl_seconds: int = Field(default=3600, alias="SEARCH_CACHE_TTL_SECONDS")

    # 搜索请求/重试参数
    search_timeout_seconds: float = Field(default=30.0, alias="SEARCH_TIMEOUT_SECONDS")
    search_result_budget_seconds: float = Field(default=10.0, alias="SEARCH_RESULT_BUDGET_SECONDS")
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
    search_max_retries: int = Field(default=2, alias="SEARCH_MAX_RETRIES")
    search_retry_base_wait: float = Field(default=2.0, alias="SEARCH_RETRY_BASE_WAIT")
    search_retry_max_wait: float = Field(default=15.0, alias="SEARCH_RETRY_MAX_WAIT")

    # 浏览器学术检索：只用于公开页面的候选补充，不保存登录态或 Cookie。
    academic_browser_search_enabled: bool = Field(
        default=True, alias="ACADEMIC_BROWSER_SEARCH_ENABLED"
    )
    academic_browser_sources: str = Field(default="x_mol", alias="ACADEMIC_BROWSER_SOURCES")
    academic_browser_timeout_seconds: float = Field(
        default=8.0, alias="ACADEMIC_BROWSER_TIMEOUT_SECONDS"
    )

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
    rag_max_tokens: int = Field(default=2048, alias="RAG_MAX_TOKENS")
    # 精读模式专用：全文更长、输出更充分，需要比普通问答更大的预算
    rag_deep_reading_max_tokens: int = Field(default=4096, alias="RAG_DEEP_READING_MAX_TOKENS")
    rag_deep_reading_max_chars: int = Field(default=30000, alias="RAG_DEEP_READING_MAX_CHARS")
    rag_wiki_similarity_threshold: float = Field(
        default=0.35, alias="RAG_WIKI_SIMILARITY_THRESHOLD"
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
    # LLM 并发控制：精读上下文重（约普通问答 10 倍 token），单独限更小并发；
    # 信号量满时请求排队等待而非报错，保护 DeepSeek 调用与服务器资源。
    llm_deep_reading_concurrency: int = Field(default=4, alias="LLM_DEEP_READING_CONCURRENCY")
    llm_qa_concurrency: int = Field(default=8, alias="LLM_QA_CONCURRENCY")
    # 信号量等待超时（秒），超时后提示系统繁忙
    llm_semaphore_wait_timeout: float = Field(default=60.0, alias="LLM_SEMAPHORE_WAIT_TIMEOUT")
    # 普通知识问答结果缓存：同方向高重复率问题直接命中缓存，省一次 LLM 调用
    qa_cache_enabled: bool = Field(default=True, alias="QA_CACHE_ENABLED")
    qa_cache_ttl_seconds: int = Field(default=7200, alias="QA_CACHE_TTL_SECONDS")
    # 生成后校验：回答生成完毕后用一次轻量非流式 LLM 调用核对与检索资料的一致性
    qa_validation_enabled: bool = Field(default=True, alias="QA_VALIDATION_ENABLED")

    # 共享文献方向自动审核：标题+摘要 embedding 与方向画像的余弦相似度阈值。
    # ≥high 自动通过；<low 判不匹配（本人可强制确认）；中间地带交 LLM 判定。
    audit_enabled: bool = Field(default=True, alias="AUDIT_ENABLED")
    audit_sim_high: float = Field(default=0.62, alias="AUDIT_SIM_HIGH")
    audit_sim_low: float = Field(default=0.45, alias="AUDIT_SIM_LOW")
    audit_abstract_max_chars: int = Field(default=1500, alias="AUDIT_ABSTRACT_MAX_CHARS")

    # 视觉模型（个人库图片内容理解）：默认复用 embedding 的 SiliconFlow 接入
    vision_base_url: str | None = Field(default=None, alias="VISION_BASE_URL")
    vision_api_key: str | None = Field(default=None, alias="VISION_API_KEY")
    vision_model: str = Field(default="Qwen/Qwen2.5-VL-7B-Instruct", alias="VISION_MODEL")
    vision_max_image_mb: int = Field(default=10, alias="VISION_MAX_IMAGE_MB")

    # Wiki
    wiki_generation_enabled: bool = Field(default=True, alias="WIKI_GENERATION_ENABLED")
    wiki_max_entities_per_doc: int = Field(default=5, alias="WIKI_MAX_ENTITIES_PER_DOC")
    wiki_max_topics_per_doc: int = Field(default=3, alias="WIKI_MAX_TOPICS_PER_DOC")
    wiki_min_text_length: int = Field(default=100, alias="WIKI_MIN_TEXT_LENGTH")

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

    # 推荐链路 LLM 功能开关：仅保留聊天入口的意图分类（可选 1 次 LLM 调用）
    recommendation_llm_intent_detection_enabled: bool = Field(
        default=False, alias="RECOMMENDATION_LLM_INTENT_DETECTION_ENABLED"
    )
    recommendation_llm_timeout_seconds: float = Field(
        default=5.0, alias="RECOMMENDATION_LLM_TIMEOUT_SECONDS"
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

    # 上传
    upload_dir: str = Field(default="./uploads", alias="UPLOAD_DIR")
    max_upload_size_mb: int = Field(default=50, alias="MAX_UPLOAD_SIZE_MB")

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
