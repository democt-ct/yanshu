"""期刊分区模型（中科院分区升级版 + JCR）。

数据来源：中科院分区表 2025 升级版（大类/小类分区、Top 标记）与 JCR 2025
（影响因子、Q1-Q4），由 `app/management/import_journal_rankings.py` 导入。
只存每刊一行（按最新年度），用于推荐过滤与论文卡片展示。
"""

from sqlalchemy import Boolean, Float, Integer, String
from sqlalchemy.dialects.postgresql import JSONB
from sqlalchemy.orm import Mapped, mapped_column

from app.models.base import BaseModel


class JournalRanking(BaseModel):
    """期刊分区记录。"""

    __tablename__ = "journal_rankings"

    name: Mapped[str] = mapped_column(String(400), nullable=False, index=True)
    # 规范化刊名（小写、去标点、&→and）：论文 venue 匹配用
    name_norm: Mapped[str] = mapped_column(
        String(400), nullable=False, unique=True, index=True
    )
    issn: Mapped[str | None] = mapped_column(String(20), nullable=True, index=True)
    eissn: Mapped[str | None] = mapped_column(String(20), nullable=True)
    wos_index: Mapped[str | None] = mapped_column(String(20), nullable=True)

    category_major: Mapped[str | None] = mapped_column(String(100), nullable=True)
    # 中科院大类分区 1-4（升级版）
    cas_zone: Mapped[int | None] = mapped_column(Integer, nullable=True, index=True)
    cas_top: Mapped[bool] = mapped_column(Boolean, default=False, nullable=False)
    # 小类列表：[{"name": ..., "zone": 2, "rank": "21/140"}, ...]
    cas_minor: Mapped[list] = mapped_column(JSONB, default=list, nullable=False)

    # JCR 最佳分区（Q1-Q4）与影响因子
    jcr_quartile: Mapped[str | None] = mapped_column(String(5), nullable=True)
    impact_factor: Mapped[float | None] = mapped_column(Float, nullable=True)
    data_year: Mapped[int] = mapped_column(Integer, default=2025, nullable=False)

    def __repr__(self) -> str:
        return f"<JournalRanking {self.name} zone={self.cas_zone}>"
