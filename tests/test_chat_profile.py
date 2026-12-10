"""跨会话对话画像：规则合并与提示渲染的单测。"""

from app.services.chat_profile_service import (
    _merge_list,
    merge_card_into_profile,
    render_profile_line,
)


def test_merge_card_creates_profile_from_empty():
    profile = merge_card_into_profile(
        None,
        {
            "topic": "PCB 缺陷检测",
            "methods": ["YOLOv8", "DETR"],
            "datasets": ["NEU-DET"],
            "open_questions": ["小目标漏检"],
            "summary": "讨论了 PCB 缺陷检测方法",
        },
    )
    assert profile["topics"] == ["PCB 缺陷检测"]
    # 2026-12-10 泛化：旧卡 methods/datasets 兜底并入 key_entities
    assert profile["key_entities"] == ["YOLOv8", "DETR", "NEU-DET"]
    assert "methods" not in profile
    assert profile["conversations_count"] == 1


def test_merge_dedupes_case_and_whitespace():
    profile = merge_card_into_profile(
        {"key_entities": ["YOLOv8", "yolov8"], "topics": [], "open_questions": []},
        {"key_entities": ["  YOLOv8 ", "DETR"], "topic": "检测"},
    )
    # 大小写/空白不同视为同一项
    assert profile["key_entities"] == ["YOLOv8", "DETR"]


def test_topics_keep_newest_first_and_capped():
    profile = {"topics": ["t1", "t2", "t3", "t4", "t5"], "conversations_count": 5}
    merged = merge_card_into_profile(profile, {"topic": "t6"})
    assert merged["topics"][0] == "t6"
    assert len(merged["topics"]) == 5
    # 列表按"新→旧"排列，溢出的应是最旧的 t5
    assert "t5" not in merged["topics"]
    assert "t1" in merged["topics"]


def test_merge_list_cap_keeps_newest():
    merged = _merge_list([f"m{i}" for i in range(30)], ["m30"], 30)
    assert len(merged) == 30
    assert "m0" not in merged and "m30" in merged


def test_render_profile_line_handles_empty_and_full():
    assert render_profile_line(None) == ""
    line = render_profile_line(
        {
            "topics": ["PCB 缺陷检测", "小目标检测"],
            "methods": ["YOLOv8", "DETR"],
            "datasets": ["NEU-DET"],
            "open_questions": ["漏检"],
        }
    )
    assert "常问主题" in line and "关注对象" in line
    assert len(line) <= 260
