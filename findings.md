# 推荐质量改进：发现

## 当前发现
- 聊天入口会传入 `user_hint`，但缓存只按用户 ID 读取；不同问题可复用同一批 24 小时候选，造成明显跑题。
- 当次用户语句只作为一个附加 OpenAlex 查询；相关性过滤与评分关键词只来自上传文献标题，且研究方向的宽泛核心词会直接放行候选。
- 缓存池通过 `_random_sample_from_pool` 打乱并抽样，削弱了排序的稳定性和可解释性。
- 推荐列表已有 venue、年份、引用和四类分数，但标签没有用用户能直接判断的“主题匹配/质量依据”语言呈现。

## 统一学术搜索
- 现有 `/search` 调用通用学术 API，`/search/top` 是独立的顶刊入口；两套页面和结果模板高度重复。
- 聊天检索已通过 `retrieve_web_papers` 限制为 3 篇联网论文，适合改为统一服务的消费者。
- `ac.ruanmao.net` 和 `yanweb.top` 是导航站；X-MOL 高级检索需要登录。它们只能按公开网页来源做最佳努力召回，并需提供继续检索链接。
## 2026-07-13 source validation follow-up

- `ac.ruanmao.net` and `yanweb.top` are navigation portals, not anonymous paper-metadata search services. They cannot provide a stable title/author/abstract result feed.
- X-MOL public individual paper pages expose title, DOI, authors, venue and abstract, but anonymous advanced paper search redirects to login. It can enrich or verify a known paper, not guarantee query recall.
- A live `search_academic("金属表面缺陷检测")` run produced five OpenAlex records with abstracts. Semantic Scholar logged an ASCII encoding failure for a Chinese request path and returned no records; diagnose and fix this before claiming hybrid recall.
- Next design: recommendation intent must retrieve a three-paper academic evidence set with progressive query broadening, never an empty local-library-only response. Precision search remains strict and may state that it has no exact match rather than silently broaden.

## 2026-07-14 双轨学术检索与 venue 识别

- 现有 `/search` 已同时执行 OpenAlex/arXiv 与少量公开网页补充，但界面只用一组来源复选框呈现，用户无法明确选择“查看系统整理结果”还是“前往权威数据库继续搜”。
- `search_academic()` 的 `only_top_venues` 直接依赖 `classify_paper_tier()`，而后者的 venue 匹配主要取决于字符串白名单。OpenAlex 的正式会议名、缩写、Proceedings 前缀及标点变体会造成漏标或误标。
- `constants.py` 已维护 `VENUE_ALIASES`，但统一搜索服务没有使用它。改动应复用这份离线可维护映射，并返回匹配到的标准 venue，避免把 OpenAlex 的字段当作权威分级。
- 外部跳转适合注册为显式搜索门户：DBLP、Google Scholar、Crossref、OpenAlex、arXiv、PubMed、Web of Science、CNKI、万方、X-MOL 与现有导航站。跳转链接只编码查询，不伪造 API 结果或绕过登录。
