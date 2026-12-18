"""Alembic 迁移环境配置。"""

import asyncio
from logging.config import fileConfig

from sqlalchemy import pool
from sqlalchemy.engine import Connection
from sqlalchemy.ext.asyncio import async_engine_from_config

from alembic import context
from app.config import get_settings
from app.database import Base

# 导入所有模型，确保 Alembic 能检测到表结构变更
from app.models.agent_runtime import AgentCheckpoint, AgentRun, AgentRunMessage  # noqa: F401
from app.models.artifact import Artifact  # noqa: F401
from app.models.base import BaseModel  # noqa: F401
from app.models.blackboard import BlackboardEntry  # noqa: F401
from app.models.bookmark import PaperBookmark  # noqa: F401
from app.models.conversation import Conversation  # noqa: F401
from app.models.custom_tool import CustomTool, McpServer  # noqa: F401
from app.models.document import Document  # noqa: F401
from app.models.document_chunk import DocumentChunk  # noqa: F401
from app.models.document_share import DocumentShare  # noqa: F401
from app.models.external_auth import UserExternalAuth  # noqa: F401
from app.models.journal import JournalProfile  # noqa: F401
from app.models.knowledge_graph import KgEdge, KgNode, UserProfile  # noqa: F401
from app.models.knowledge_library import KnowledgeLibrary  # noqa: F401
from app.models.message import Message  # noqa: F401
from app.models.note import Note  # noqa: F401
from app.models.recommendation import RecommendedPaper  # noqa: F401
from app.models.resource import Resource  # noqa: F401
from app.models.user import User  # noqa: F401
from app.models.wiki_link import WikiLink  # noqa: F401
from app.models.wiki_page import WikiPage  # noqa: F401
from app.models.workflow import WorkflowRun, WorkflowStep  # noqa: F401

settings = get_settings()

# Alembic Config 对象
config = context.config

# 覆盖 sqlalchemy.url 为环境变量中的数据库地址
config.set_main_option("sqlalchemy.url", settings.database_url)

# 配置日志
if config.config_file_name is not None:
    fileConfig(config.config_file_name)

# 元数据目标
target_metadata = Base.metadata


def run_migrations_offline() -> None:
    """离线模式运行迁移。"""
    url = config.get_main_option("sqlalchemy.url")
    context.configure(
        url=url,
        target_metadata=target_metadata,
        literal_binds=True,
        dialect_opts={"paramstyle": "named"},
    )

    with context.begin_transaction():
        context.run_migrations()


def do_run_migrations(connection: Connection) -> None:
    """在线模式执行迁移。"""
    context.configure(connection=connection, target_metadata=target_metadata)

    with context.begin_transaction():
        context.run_migrations()


async def run_async_migrations() -> None:
    """异步运行迁移。"""
    connectable = async_engine_from_config(
        config.get_section(config.config_ini_section, {}),
        prefix="sqlalchemy.",
        poolclass=pool.NullPool,
    )

    async with connectable.connect() as connection:
        await connection.run_sync(do_run_migrations)

    await connectable.dispose()


def run_migrations_online() -> None:
    """在线模式入口。"""
    asyncio.run(run_async_migrations())


if context.is_offline_mode():
    run_migrations_offline()
else:
    run_migrations_online()
