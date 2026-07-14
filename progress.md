# 推荐质量改进：进度

- 已初始化文件化任务记录，准备追踪现有推荐链路。
- 已完成链路排查，确认问题来自缓存未区分请求、用户主题未参与过滤/打分、候选随机抽样。
- 已实现主题优先检索/过滤/打分、请求级缓存隔离、稳定排序及列表质量信号，并补充对应单元测试。
- 验证中发现首版中文套话正则可零长度匹配，导致在每个字符间插入空格；已改为至少匹配一个套话词的重复模式。
- 本机和容器均缺少测试/静态检查工具；容器的代码挂载为只读，`compileall` 无法写入 `__pycache__`。
- 冒烟用例还确认了“医学图像分类”会命中通用词 `medical/image`；已将当次细分主题改为全部关键词均须命中，防止宽泛方向词绕过主题约束。
- Docker 冒烟验证通过：用户主题检索词构造、主题硬过滤、应用导入和推荐列表模板解析均正常；`git diff --check` 通过。
- 已将 pytest、pytest-asyncio、ruff 安装并固化到 Docker 开发镜像；推荐相关测试 70 项通过，ruff 检查通过。
- 聊天流式推荐也已同步输出主题匹配与质量依据；修改后推荐测试 70 项与 ruff 再次通过。
- 已开始统一学术搜索实现：确认搜索路由、顶刊路由、RAG 联网检索和网页来源的可用边界。
- 已完成统一服务、公开来源适配、旧顶刊接口兼容、页面筛选和聊天检索接入；正在重建镜像运行新增测试。
- 最终验证完成：统一搜索、顶刊搜索、RAG 与原搜索测试共 90 项通过；ruff 与模板解析通过，app 和 Celery 服务已重启并健康运行。
## 2026-07-13 navigation-driven retrieval implementation

- Replaced navigation-site-as-source behavior with a registry of downstream academic sources and capability modes.
- Added source state, restricted-source continuation links, match reasons, dynamic source checkboxes, and AI empty-result retrieval guidance.
- Validation: focused search, recommendation, and RAG suite passed (86 tests); Ruff passed.

## 2026-07-13 conversational recommendation repair

- Added domain query expansion and safer topic keywords for metal/industrial/surface defect detection recommendations.
- Recommendation chat now uses recent user context for follow-up prompts such as "继续推荐这个方向".
- Fixed unified academic search sorting when publication dates are missing.
- Validation: focused recommendation/chat/search/RAG suite passed (106 tests); live search for "金属表面缺陷检测" returned 3 paper titles.
