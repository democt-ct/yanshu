"""知识图谱服务测试：归一化/抽取解析/画像聚合/加权与查询扩展。"""

from types import SimpleNamespace

from app.services import kg_service


def _node(node_type, name, doc_count, doc_ids=None):
    return SimpleNamespace(
        type=node_type,
        name=name,
        doc_count=doc_count,
        doc_ids=doc_ids or [f"doc-{name}"],
    )


def test_normalize_name_strips_version_case_and_separators():
    assert kg_service.normalize_name("YOLOv8") == "yolo"
    assert kg_service.normalize_name("FasterNet") == "fasternet"
    assert kg_service.normalize_name("RT-DETR") == "rtdetr"
    assert kg_service.normalize_name("Swin Transformer") == "swintransformer"
    assert kg_service.normalize_name("  ") == ""


def test_parse_extraction_accepts_fenced_json_and_filters_bad_relations():
    text = """```json
    {
      "methods": ["FasterNet", {"name": "DtransFusion", "aliases": ["Dtrans"]}],
      "datasets": ["VisDrone"],
      "metrics": ["mAP"],
      "tasks": ["缺陷检测"],
      "conclusions": [],
      "relations": [
        {"src": "FasterNet", "dst": "VisDrone", "relation": "evaluated_on"},
        {"src": "FasterNet", "dst": "VisDrone", "relation": "made_up"},
        {"src": "FasterNet", "dst": "FasterNet", "relation": "uses"}
      ]
    }
    ```"""
    payload = kg_service.parse_extraction(text)
    assert [item["name"] for item in payload["methods"]] == ["FasterNet", "DtransFusion"]
    assert payload["methods"][1]["aliases"] == ["Dtrans"]
    assert payload["datasets"][0]["name"] == "VisDrone"
    # 非法关系与自环都被丢弃
    assert payload["relations"] == [
        {"src": "FasterNet", "dst": "VisDrone", "relation": "evaluated_on"}
    ]


def test_parse_extraction_rejects_non_json():
    try:
        kg_service.parse_extraction("抱歉，我无法抽取")
    except ValueError as exc:
        assert "JSON" in str(exc)
    else:  # pragma: no cover
        raise AssertionError("应当抛出 ValueError")


def test_aggregate_profile_counts_distinct_docs_and_orders_by_frequency():
    nodes = [
        _node("method", "FasterNet", 2, ["d1", "d2"]),
        _node("method", "ResNet", 1, ["d1"]),
        _node("dataset", "VisDrone", 2, ["d1", "d3"]),
        _node("metric", "mAP", 3, ["d1", "d2", "d3"]),
        _node("task", "缺陷检测", 3, ["d1", "d2", "d3"]),
        _node("conclusion", "轻量化有效", 1, ["d2"]),
    ]
    profile = kg_service.aggregate_profile(nodes)
    assert profile["doc_count"] == 3
    assert [item["name"] for item in profile["methods"]] == ["FasterNet", "ResNet"]
    assert profile["datasets"][0]["name"] == "VisDrone"
    assert "方法：FasterNet、ResNet" in profile["summary"]
    assert "数据集：VisDrone" in profile["summary"]


def test_profile_terms_and_prompt_text():
    profile = SimpleNamespace(
        methods=[{"name": "FasterNet"}, {"name": "ResNet"}],
        datasets=[{"name": "VisDrone"}],
        metrics=[{"name": "mAP"}],
        summary="方法：FasterNet、ResNet；数据集：VisDrone",
    )
    assert kg_service.profile_terms(profile) == ["FasterNet", "ResNet", "VisDrone", "mAP"]
    text = kg_service.profile_prompt_text(profile)
    assert text.startswith("用户研究画像")
    assert len(text) <= 200
    assert kg_service.profile_prompt_text(None) == ""


def test_boost_items_lifts_hits_at_most_three_places():
    items = [SimpleNamespace(content=f"普通内容 {index}") for index in range(6)]
    items[5] = SimpleNamespace(content="讲 FasterNet、VisDrone 与 mAP 的内容")
    boosted = kg_service.boost_items(items, ["FasterNet", "VisDrone", "mAP"])
    # 第 6 位命中 3 个术语 → 最多前移 3 位（落到第 4 位），不会直接霸占第一
    assert boosted[3] is items[5]
    assert boosted.index(items[5]) == 3
    assert kg_service.boost_items(items, []) is items


def test_boost_items_keeps_order_when_no_hits():
    items = [SimpleNamespace(content="甲"), SimpleNamespace(content="乙")]
    assert kg_service.boost_items(items, ["不存在"]) == items


def test_expand_query_only_for_generic_questions():
    terms = ["FasterNet", "VisDrone"]
    assert kg_service.expand_query("轻量化方法有哪些进展", terms) == (
        "轻量化方法有哪些进展 FasterNet VisDrone"
    )
    # 具体问题不扩展，避免把正确结果挤掉
    assert kg_service.expand_query("LGP-DETR 的 mAP 是多少", terms) == "LGP-DETR 的 mAP 是多少"
    # 已包含的术语不重复追加
    assert kg_service.expand_query("FasterNet 方法进展", terms) == "FasterNet 方法进展 VisDrone"


# ---------------------------------------------------------------------------
# 自动分域（用户确认制）：归类规则
# ---------------------------------------------------------------------------


def test_classify_domain_matches_by_entity_overlap():
    from app.services.domain_service import classify_domain

    domain_entities = {
        "缺陷检测": {"FasterNet", "VisDrone", "mAP", "缺陷检测"},
        "LLM智能体": {"ReAct", "工具调用", "智能体循环"},
    }
    score_domain, score = classify_domain(
        {"FasterNet", "VisDrone", "PCB数据集"}, domain_entities
    )
    assert score_domain == "缺陷检测" and score > 0.25
    # 两个域都不沾边 → 提议新域
    new_domain, new_score = classify_domain({"Transformer", "注意力"}, domain_entities)
    assert new_domain is None


def test_fallback_domain_name():
    from app.services.domain_service import fallback_domain_name

    assert fallback_domain_name(["FasterNet", "mAP"]) == "FasterNet"
    assert fallback_domain_name([]) == "未命名领域"
