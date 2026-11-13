"""Workflow 注册表测试：斜杠/自然语言触发、命令剥离、菜单目录。"""

from app.services.workflow_registry import (
    match_workflow,
    resolve_workflow,
    strip_workflow_prefix,
    workflow_catalog,
)


class TestResolve:
    def test_slash_command_resolves(self):
        wf = resolve_workflow("精读")
        assert wf is not None
        assert wf.key == "deep_read_card"

    def test_unknown_command_none(self):
        assert resolve_workflow("不存在的命令") is None
        assert resolve_workflow(None) is None


class TestMatch:
    def test_natural_language_hits(self):
        wf = match_workflow("帮我精读这篇文献，重点看方法部分")
        assert wf is not None and wf.key == "deep_read_card"

    def test_slash_form_hits(self):
        assert match_workflow("/精读 这篇论文").key == "deep_read_card"
        assert match_workflow("/精读").key == "deep_read_card"

    def test_normal_query_not_hijacked(self):
        assert match_workflow("小目标检测有哪些主流方法？") is None
        assert match_workflow("") is None


class TestStrip:
    def test_strip_command_prefix(self):
        wf = resolve_workflow("精读")
        assert strip_workflow_prefix("/精读 这篇论文", wf) == "这篇论文"

    def test_plain_query_unchanged(self):
        wf = resolve_workflow("精读")
        assert strip_workflow_prefix("帮我精读这篇", wf) == "帮我精读这篇"


class TestCatalog:
    def test_catalog_shape(self):
        items = workflow_catalog()
        assert items and items[0]["name"] == "精读"
        assert items[0]["kind"] == "workflow"
