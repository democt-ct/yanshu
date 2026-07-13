"""调试当前推荐结果，追踪哪些不相关文章通过了过滤。"""

import asyncio
from uuid import UUID

from sqlalchemy import text

from app.database import AsyncSessionLocal
from app.services import search_service
from app.services.recommendation_service import (
    _DIRECTION_CORE_TERMS,
    _build_search_queries,
    _extract_keywords,
    _paper_matches_direction,
    get_recommended_papers,
)


async def main():
    user_id = UUID("83091903-4a94-43d0-be0e-4ada5f4569c3")
    research_direction = "object_detection"

    async with AsyncSessionLocal() as db:
        result = await db.execute(
            text("SELECT title FROM documents WHERE user_id = :uid AND title IS NOT NULL ORDER BY created_at DESC LIMIT 20"),
            {"uid": str(user_id)},
        )
        titles = [row[0] for row in result.all() if row[0]]
        print(f"用户上传文献标题：")
        for t in titles:
            print(f"  - {t}")

        queries = _build_search_queries(research_direction, titles, max_keywords=3)
        print(f"\n搜索查询：{queries}")

        keywords = []
        for title in titles:
            keywords.extend(_extract_keywords(title, max_keywords=5))
        keywords = list(dict.fromkeys(keywords))[:10]
        print(f"关键词：{keywords}")

        print("\n===== 逐个查询追踪 =====")
        all_papers = []
        for q in queries:
            print(f"\n查询：{q}")
            try:
                result = await search_service.search_top_papers(
                    q, research_direction, limit=10, prefer_recent=True
                )
                papers = result.get("papers", [])
                print(f"  返回 {len(papers)} 篇")
                for p in papers:
                    title = p.get("title", "")
                    match = _paper_matches_direction(p, research_direction, keywords, min_keyword_matches=2)
                    text_full = f"{title} {p.get('abstract', '')}".lower()
                    matched = [t for t in _DIRECTION_CORE_TERMS[research_direction] if t.lower() in text_full]
                    print(f"  - [{p.get('published_date')}] {title[:70]}...")
                    print(f"    期刊：{p.get('venue')} | match={match} | terms={matched}")
                all_papers.extend(papers)
            except Exception as e:
                print(f"  错误：{e}")

        print("\n===== 合并去重后 =====")
        seen_ids = set()
        unique_papers = []
        for p in all_papers:
            pid = p.get("paper_id", "")
            if pid and pid not in seen_ids:
                seen_ids.add(pid)
                unique_papers.append(p)

        for p in unique_papers:
            match = _paper_matches_direction(p, research_direction, keywords, min_keyword_matches=2)
            print(f"  - [{p.get('published_date')}] {p.get('title')[:70]}... | match={match}")

        print("\n===== 最终推荐结果 =====")
        recs = await get_recommended_papers(
            db, user_id, research_direction=research_direction, limit=10, prefer_recent=True, refresh=True
        )
        for r in recs:
            text_full = f"{r.title} {r.abstract or ''}".lower()
            terms = _DIRECTION_CORE_TERMS[research_direction]
            matched = [t for t in terms if t.lower() in text_full]
            print(f"  - [{r.published_date}] {r.title[:70]}... | score={r.overall_score} | terms={matched}")


if __name__ == "__main__":
    asyncio.run(main())
