"""手动触发推荐规则离线富化。"""

from app.tasks.recommendation_tasks import enrich_recommendation_rules


if __name__ == "__main__":
    result = enrich_recommendation_rules.delay()
    print("Enrichment task queued:", result.id)
