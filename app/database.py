"""数据库连接与会话管理。"""

from collections.abc import AsyncGenerator

from pgvector.asyncpg import register_vector
from sqlalchemy import event
from sqlalchemy.ext.asyncio import AsyncSession, async_sessionmaker, create_async_engine
from sqlalchemy.orm import declarative_base
from sqlalchemy.pool import NullPool

from app.config import get_settings

settings = get_settings()

# 创建异步引擎
# 使用 NullPool 禁用连接池，每次操作后关闭连接，避免 asyncpg 连接跨事件循环复用
engine = create_async_engine(
    settings.database_url,
    echo=settings.debug,
    future=True,
    poolclass=NullPool if settings.db_null_pool else None,  # 测试禁池，避免跨事件循环
    pool_pre_ping=True,
    pool_recycle=300,
)


@event.listens_for(engine.sync_engine, "connect")
def _register_vector(dbapi_conn, connection_record) -> None:
    """注册 pgvector 向量类型适配器。"""
    dbapi_conn.run_async(register_vector)


# 异步会话工厂
AsyncSessionLocal = async_sessionmaker(
    bind=engine,
    autocommit=False,
    autoflush=False,
    expire_on_commit=False,
    class_=AsyncSession,
)

# SQLAlchemy 声明基类
Base = declarative_base()


async def get_db() -> AsyncGenerator[AsyncSession, None]:
    """FastAPI 依赖：获取数据库会话。"""
    async with AsyncSessionLocal() as session:
        try:
            yield session
        finally:
            await session.close()


def create_fresh_engine():
    """创建全新的 NullPool 引擎（用于 Celery worker 每次任务时独立连接）。

    asyncpg 连接绑定创建它的事件循环；Celery worker 每个任务用
    asyncio.run/new_event_loop，不能复用模块级连接池，否则第二次执行会报
    “Event loop is closed / attached to a different loop”。
    """
    engine = create_async_engine(
        settings.database_url,
        echo=settings.debug,
        future=True,
        poolclass=NullPool,  # 禁用连接池，每次操作后关闭连接
    )

    @event.listens_for(engine.sync_engine, "connect")
    def _register_task_vector(dbapi_conn, connection_record) -> None:
        dbapi_conn.run_async(register_vector)

    return engine
