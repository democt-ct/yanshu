"""Agent 工具注册表 Schema 定义：与执行实现解耦，集中维护模型可见的工具说明与参数约束。"""

from __future__ import annotations

from collections.abc import Callable
from typing import Any

# 科研域技能清单（2026-12-10 起按场景隔离）：仅 research 域技能。
# 企业域技能清单见 ENTERPRISE_SKILL_LIST_HINT，两份清单互不掺和。
SKILL_LIST_HINT = (
    "- nature-academic-search（文献检索策略/引文核对/检索式）\n"
    "- nature-citation（引用格式与引文管理）\n"
    "- nature-figure（科研图表绘制）\n"
    "- nature-literature-pipeline（文献综述流水线）\n"
    "- nature-paper-card（论文要点卡片）\n"
    "- nature-paper2ppt（论文做PPT/文献汇报/组会PPT）\n"
    "- nature-polishing（润色/降重/语言润饰）\n"
    "- nature-reader（论文精读方法）\n"
    "- nature-ref-verifier（参考文献真实性验证）\n"
    "- nature-reviewer（审稿视角分析/找问题）\n"
    "- nature-statistics（统计方法与结果报告）\n"
    "- nature-writing（学术论文写作）"
)

# 企业核查域技能清单（仅 enterprise 域；触发时机写给企业核查模式）
ENTERPRISE_SKILL_LIST_HINT = (
    "- bid-disqualify-check（废标条款提取：★/▲ 强制条款、资格门槛、废标条件清单）\n"
    "- bid-param-diff（技术参数偏离比对：招标规格 vs 投标应答逐项对齐与风险分级）\n"
    "- bid-quote-verify（报价与工期沙箱验算：单价×数量、合税勾稽、限价比对、工期倒排）\n"
    "- contract-redline-audit（合同红线风控：预付款/质保期/违约金上限/验收付款周期）"
)


def build_tool_registry(
    handlers: dict[str, Callable[..., Any]],
    *,
    tool_spec_cls: type[Any],
    catalog_text: str,
    run_code_timeout: float,
    subagent_budget_s: float,
) -> dict[str, Any]:
    """根据 handler 映射构造完整的 TOOL_REGISTRY。"""
    return {
        "search_knowledge": tool_spec_cls(
            name="search_knowledge",
            description=(
                "检索实验室私有知识库：本地文献全文分块与 Wiki 页面。"
                "回答论文内容、实验室沉淀知识相关问题时优先使用。"
                "一次可以在 queries 里传多个关键词（最多 5 个）：换同义词、多角度"
                "请放进同一次调用，本工具会去重后一起检索并合并结果；"
                "不要为换个说法而反复单独调用。"
                "chunk 命中带 score（与查询的向量相似度，0-1）：低分命中可能只是跨域弱相关，"
                "作答依据优先取高分项，低分项不要硬扯进答案。"
            ),
            parameters={
                "type": "object",
                "properties": {
                    "query": {"type": "string", "description": "单个检索问题或关键词（与 queries 二选一）"},
                    "queries": {
                        "type": "array",
                        "items": {"type": "string"},
                        "description": "一次检索多个关键词（最多 5 个，自动去重合并）",
                    },
                    "top_k": {
                        "type": "integer",
                        "description": "合并后的返回条数上限，默认 8，最大 20",
                    },
                    "research_direction": {
                        "type": "string",
                        "description": "限定研究方向（可选）；不填则用当前用户方向",
                    },
                },
            },
            handler=handlers["search_knowledge"],
            required=[],
            timeout=20.0,
        ),
        "search_web_papers": tool_spec_cls(
            name="search_web_papers",
            description=(
                "联网检索公开学术论文，返回全量结果（不做顶刊过滤）。"
                "返回值含来源贡献与不可用来源提示：来源不可用时结果偏少，"
                "不要把'检索结果少'直接当成'该主题文献稀少'。"
                "一次可以在 queries 里传多个检索词（最多 3 个，自动去重合并）；"
                "换同义词或多角度请一次传进来，不要逐条单独重试。"
            ),
            parameters={
                "type": "object",
                "properties": {
                    "query": {"type": "string", "description": "单个学术检索词（与 queries 二选一）"},
                    "queries": {
                        "type": "array",
                        "items": {"type": "string"},
                        "description": "一次检索多个学术关键词（最多 3 个，自动去重合并）",
                    },
                    "limit": {"type": "integer", "description": "合并后返回篇数，默认 8"},
                    "time_range": {
                        "type": "string",
                        "enum": ["all", "2y", "5y"],
                        "description": "时间范围：all=全部 / 2y=近2年（默认）/ 5y=近5年",
                    },
                },
            },
            handler=handlers["search_web_papers"],
            required=[],
            timeout=30.0,
        ),
        "save_note": tool_spec_cls(
            name="save_note",
            description="把要点保存为当前用户的一条笔记，供用户之后在笔记本中查看。",
            parameters={
                "type": "object",
                "properties": {
                    "title": {"type": "string", "description": "笔记标题（必填）"},
                    "content": {"type": "string", "description": "笔记正文，Markdown"},
                    "tags": {"type": "array", "items": {"type": "string"}},
                },
            },
            handler=handlers["save_note"],
            required=["title"],
            timeout=20.0,
            idempotent=False,
        ),
        "list_documents": tool_spec_cls(
            name="list_documents",
            description="列出当前用户可见的文献库文档（id、标题、年份），用于了解库里有什么。",
            parameters={
                "type": "object",
                "properties": {
                    "limit": {"type": "integer", "description": "返回条数，默认 50"}
                },
            },
            handler=handlers["list_documents"],
            timeout=15.0,
        ),
        "search_conversation_history": tool_spec_cls(
            name="search_conversation_history",
            description=(
                "回查本会话早期对话原文（只读）。仅当对话记忆卡与最近几轮原文"
                "不足以核对早期精确原话、数字、代码、报错或条款细节时才调用；"
                "记忆卡里已有的信息不要查。keywords 一次传 1~6 个词，"
                "同义词/编号/具体数字一起给可提高命中（如 [\"违约金\", \"上限\", \"1%\"]）。"
                "命中消息会连带前后各一条一起返回，按时间正序。"
            ),
            parameters={
                "type": "object",
                "properties": {
                    "keywords": {
                        "type": "array",
                        "items": {"type": "string"},
                        "description": "1~6 个搜索词（同义词/编号/数字）",
                    },
                    "limit": {
                        "type": "integer",
                        "description": "返回命中组数，默认 3，最大 5",
                    },
                },
            },
            handler=handlers["search_conversation_history"],
            timeout=15.0,
            idempotent=True,
        ),
        "search_web": tool_spec_cls(
            name="search_web",
            description=(
                "通用网页搜索（时效/公共知识首选）：新闻、产品、通用概念、最新动态、"
                "教程资料等外部信息。返回标题+摘要+链接，够用就作答。"
                "一次可以在 queries 里传多个搜索词（最多 5 个，自动去重合并）；"
                "换同义词请放进同一次调用，不要逐条重试。"
                "找论文/学术综述用 search_web_papers；用户自己文献内容用 search_knowledge。"
            ),
            parameters={
                "type": "object",
                "properties": {
                    "query": {"type": "string", "description": "单个搜索词（与 queries 二选一）"},
                    "queries": {
                        "type": "array",
                        "items": {"type": "string"},
                        "description": "一次搜索多个词（最多 5 个，自动去重合并）",
                    },
                    "limit": {"type": "integer", "description": "合并后结果条数 3-8，默认 6"},
                    "time_range": {
                        "type": "string",
                        "enum": ["day", "month", "year"],
                        "description": "时间过滤（可选）：只要最近一天/一月/一年",
                    },
                },
            },
            handler=handlers["search_web"],
            timeout=20.0,
            idempotent=True,
        ),
        "read_document": tool_spec_cls(
            name="read_document",
            description=(
                "按页精读本地文献库中的一篇文献：每段自带「第N页·块M」与引用锚点 [doc#pN#cM]，"
                "回答引用时直接照抄该锚点。超过预算时返回 next_page，"
                "用 start_page=next_page 继续读后续页，不要改用检索凑页码。"
                "先用 list_documents 或 search_knowledge 拿到 document_id 再调用。"
            ),
            parameters={
                "type": "object",
                "properties": {
                    "document_id": {"type": "string", "description": "文献 ID（UUID）"},
                    "max_chars": {
                        "type": "integer",
                        "description": "字符预算，默认 10000，最大 12000",
                    },
                    "start_page": {
                        "type": "integer",
                        "description": "从第几页开始读（续读时传上次返回的 next_page），默认 1",
                    },
                },
            },
            handler=handlers["read_document"],
            timeout=60.0,
            required=["document_id"],
        ),
        "run_code": tool_spec_cls(
            name="run_code",
            description=(
                "在隔离沙箱中执行 Python 代码（无网络访问，预装 pandas/numpy/matplotlib/python-pptx）。"
                "适用于统计、计算、生成图表与 PPT。表格计算时先 list_documents 获取 document_id，"
                "把 document_id 传给本工具，原始 CSV/XLSX 会以 input.csv / input.xlsx 出现在当前目录。"
                "沙箱与系统其他部分不共享文件系统（不存在 /app 等项目目录），"
                "代码在会话工作目录中执行，产物直接用相对路径写到当前目录即可被回收；"
                "禁止 os.chdir、禁止探测路径，否则该次执行作废。"
                "画图用 matplotlib 且不需要 plt.show()；生成 PPT 时直接 import pptx 写文件，"
                "不要先写探测环境的代码。"
            ),
            parameters={
                "type": "object",
                "properties": {
                    "code": {"type": "string", "description": "完整 Python 脚本"},
                    "document_id": {
                        "type": "string",
                        "description": "可选：本人 CSV/XLSX 文档 UUID；载入为当前目录 input.csv / input.xlsx",
                    },
                    "timeout_s": {"type": "integer", "description": "执行超时秒数，默认 20，最大 30"},
                },
            },
            handler=handlers["run_code"],
            timeout=run_code_timeout,
            required=["code"],
            idempotent=False,
        ),
        "run_shell": tool_spec_cls(
            name="run_shell",
            description=(
                "在隔离沙箱中执行 shell 命令（bash -lc；断网、只读文件系统、512MB 内存）。"
                "当前目录是会话持久工作区：本会话之前生成的文件都在，适合列目录/处理已有文件；"
                "生成的文件写到当前目录即可被回收为产物。"
                "命令可能超过 30s 时传 background=true：立即返回 job_id，主流程可继续，"
                "之后用 job_status 查看/等待结果。前台单次≤25s。"
                "无网络，不能安装软件；执行前需要用户确认。"
            ),
            parameters={
                "type": "object",
                "properties": {
                    "command": {"type": "string", "description": "完整 shell 命令"},
                    "timeout_s": {
                        "type": "integer",
                        "description": "执行超时秒数（前台默认 20 最大 25；后台默认 300 最大 1800）",
                    },
                    "background": {
                        "type": "boolean",
                        "description": "长命令后台执行（默认 false）",
                    },
                },
            },
            handler=handlers["run_shell"],
            timeout=60.0,
            required=["command"],
            idempotent=False,
        ),
        "fetch_web_page": tool_spec_cls(
            name="fetch_web_page",
            description=(
                "抓取一个公网网页并提取正文（仅 http/https，禁内网/本机地址，正文≤6000字）。"
                "用于阅读论文页面、项目主页、文档等；付费墙/登录页通常拿不到正文。"
            ),
            parameters={
                "type": "object",
                "properties": {
                    "url": {"type": "string", "description": "网页地址"},
                    "max_chars": {
                        "type": "integer",
                        "description": "正文最大字符数，默认 6000，最大 12000",
                    },
                },
            },
            handler=handlers["fetch_web_page"],
            timeout=30.0,
            required=["url"],
            idempotent=True,
        ),
        "analyze_image": tool_spec_cls(
            name="analyze_image",
            description=(
                "让多模态模型看图并回答：传入自己上传的图片 document_id 或图片产物 artifact_url，"
                "可指定 question（如“这张图的趋势是什么”“表格第三行是什么”）。"
                "适合实验图、截图、图表；PDF 正文请用 read_document。"
            ),
            parameters={
                "type": "object",
                "properties": {
                    "document_id": {"type": "string", "description": "图片型文献的 ID"},
                    "artifact_url": {"type": "string", "description": "图片产物的下载地址"},
                    "question": {"type": "string", "description": "想从图里了解什么"},
                },
            },
            handler=handlers["analyze_image"],
            timeout=90.0,
        ),
        "export_citation": tool_spec_cls(
            name="export_citation",
            description=(
                "把一篇论文的元数据转成可复制的引用文本：BibTeX 与 GB/T 7714（国标）。"
                "用户要引用格式/参考文献条目时使用；字段不全也能输出（自动降级简式）。"
            ),
            parameters={
                "type": "object",
                "properties": {
                    "title": {"type": "string", "description": "论文标题（必填）"},
                    "authors": {"type": "string", "description": "作者，逗号分隔"},
                    "year": {"type": "integer", "description": "发表年份"},
                    "venue": {"type": "string", "description": "期刊/会议名"},
                    "doi": {"type": "string", "description": "DOI"},
                    "url": {"type": "string", "description": "原文链接"},
                },
            },
            handler=handlers["export_citation"],
            required=["title"],
            timeout=15.0,
        ),
        "read_artifact": tool_spec_cls(
            name="read_artifact",
            description=(
                "读回你之前用 run_code 生成的产物结构（pptx 返回每页标题与要点；"
                "文本类返回开头内容）。用户要求修改产物时必须先读本工具核对旧版，"
                "只改用户点名的部分，不要凭记忆重做。传产物下载 URL。"
            ),
            parameters={
                "type": "object",
                "properties": {
                    "url": {"type": "string", "description": "产物 URL（artifact 卡片上的下载链接）"},
                },
            },
            handler=handlers["read_artifact"],
            required=["url"],
            timeout=15.0,
        ),
        "render_preview": tool_spec_cls(
            name="render_preview",
            description=(
                "把工作区里的文档（pptx/docx/xlsx/pdf）真实渲染成逐页图片，"
                "返回每页图片 URL。生成/修改 PPT 后必须调用它，再用 analyze_image "
                "逐页检查版式（文字溢出/重叠/留白/字号），确认无误再交付。"
            ),
            parameters={
                "type": "object",
                "properties": {
                    "filename": {
                        "type": "string",
                        "description": "工作区里的文件名（如 目标检测技术综述.pptx）",
                    },
                    "width": {
                        "type": "integer",
                        "description": "渲染宽度像素，默认 1280，范围 640-1600",
                    },
                },
            },
            handler=handlers["render_preview"],
            required=["filename"],
            timeout=160.0,
        ),
        "list_artifacts": tool_spec_cls(
            name="list_artifacts",
            description=(
                "列出本人生成的产物文件（PPT/Word/Excel/PDF/图片等）。默认只看当前会话；"
                "用户说“上次那个 PPT/之前生成的报告”时传 scope=all 跨会话查找，"
                "拿到 URL 后再用 read_artifact 读回结构进行修改。"
            ),
            parameters={
                "type": "object",
                "properties": {
                    "scope": {
                        "type": "string",
                        "enum": ["conversation", "all"],
                        "description": "conversation=本会话（默认）；all=跨会话",
                    },
                    "limit": {
                        "type": "integer",
                        "description": "最多返回条数，默认 20，最大 50",
                    },
                },
            },
            handler=handlers["list_artifacts"],
            timeout=15.0,
            idempotent=True,
        ),
        "job_status": tool_spec_cls(
            name="job_status",
            description=(
                "查看 run_shell(background=true) 启动的后台命令：运行中返回输出尾部，"
                "结束后返回退出码、输出与产物。wait_s>0 会等待最多这么多秒（上限 60），"
                "适合作答前等长命令跑完；仍在运行就先做别的，稍后再查。"
            ),
            parameters={
                "type": "object",
                "properties": {
                    "job_id": {"type": "string", "description": "后台任务 ID"},
                    "wait_s": {
                        "type": "integer",
                        "description": "最多等待秒数（默认 0，上限 60）",
                    },
                },
            },
            handler=handlers["job_status"],
            required=["job_id"],
            timeout=75.0,
            idempotent=True,
        ),
        "move_documents": tool_spec_cls(
            name="move_documents",
            description=(
                "把本人文献归到某个知识库，或从库里移出（library 传空串 = 移回未分类）。"
                "本轮对话上传的附件也能归类：会自动转正入库并解析（完成后可被检索）。"
                "只在用户明确要求整理/归类文献时调用；不要为了“看起来完成了”而调用。"
                "知识库名以本轮任务文本开头的「用户知识库快照」为准；库不存在且用户没要求新建时不要擅自建库。"
            ),
            parameters={
                "type": "object",
                "properties": {
                    "document_ids": {
                        "type": "array",
                        "items": {"type": "string"},
                        "description": "要移动的文献 id 列表（来自 list_documents/search_knowledge）",
                    },
                    "library": {
                        "type": "string",
                        "description": "目标知识库名称或 id；空串表示移回未分类",
                    },
                    "create_if_missing": {
                        "type": "boolean",
                        "description": "库不存在时是否新建（默认 false，用户明确要求时才传 true）",
                    },
                },
            },
            handler=handlers["move_documents"],
            required=["document_ids"],
            timeout=20.0,
            idempotent=True,
        ),
        "save_to_library": tool_spec_cls(
            name="save_to_library",
            description=(
                "把一篇论文按元数据建档进用户个人文献库（仅元数据+摘要，不含正文文件）。"
                "仅在用户明确同意入库后调用；DOI 相同或标题相同会自动去重。"
            ),
            parameters={
                "type": "object",
                "properties": {
                    "title": {"type": "string", "description": "论文标题（必填）"},
                    "authors": {"type": "string", "description": "作者，逗号分隔"},
                    "year": {"type": "integer", "description": "发表年份"},
                    "venue": {"type": "string", "description": "期刊/会议名"},
                    "doi": {"type": "string", "description": "DOI"},
                    "url": {"type": "string", "description": "原文链接"},
                    "abstract": {"type": "string", "description": "摘要（用于检索命中）"},
                },
            },
            handler=handlers["save_to_library"],
            required=["title"],
            timeout=20.0,
            idempotent=False,
        ),
        "ask_user": tool_spec_cls(
            name="ask_user",
            description=(
                "向用户提问并提供选项，等用户选择后继续。仅在答案会显著改变任务方向时使用"
                "（如综述范围、产物风格二选一），每个任务最多问 2 次；不要问常识问题。"
            ),
            parameters={
                "type": "object",
                "properties": {
                    "question": {"type": "string", "description": "问题（一句话）"},
                    "options": {
                        "type": "array",
                        "items": {"type": "string"},
                        "description": "2-4 个选项",
                    },
                },
            },
            handler=handlers["ask_user"],
            required=["question", "options"],
            timeout=190.0,
            idempotent=False,
        ),
        "spawn_subagent": tool_spec_cls(
            name="spawn_subagent",
            description=(
                "派一个子智能体独立执行只读子任务（检索/精读/看网页/看图）。"
                "同一轮里多次调用会并行执行；适合拆分互不依赖的调研块，例如"
                "“方向A的近年进展”“方向B的代表方法”“这三篇各自的方法与结论”。"
                "子任务之间必须有依赖的不要拆；一步能完成的不要派。"
                "子智能体不写库、不跑代码、不向用户提问；写操作与产物生成留在主智能体。"
            ),
            parameters={
                "type": "object",
                "properties": {
                    "title": {
                        "type": "string",
                        "description": "子任务短标题（≤20 字，显示在工具卡上）",
                    },
                    "task": {
                        "type": "string",
                        "description": (
                            "子任务说明：目标 + 范围 + 期望产出（要列出哪些事实/文献/数字）。"
                            "子智能体看不到当前对话，必须自包含。"
                        ),
                    },
                },
            },
            handler=handlers["spawn_subagent"],
            required=["task"],
            timeout=subagent_budget_s + 15.0,
            idempotent=False,
        ),
        "load_tools": tool_spec_cls(
            name="load_tools",
            description=(
                "加载目录外工具的完整定义（参数 schema）。当前目录：\n"
                + catalog_text
                + "\n需要其中某个工具时先调用 load_tools 传入工具名，下一轮即可调用；"
                "本次运行内已加载的不要重复加载。核心工具（本地检索/学术检索/精读/列文献/笔记/技能/提问）无需加载。"
            ),
            parameters={
                "type": "object",
                "properties": {
                    "names": {
                        "type": "array",
                        "items": {"type": "string"},
                        "description": "要加载的工具名列表",
                    },
                },
            },
            handler=handlers["load_tools"],
            required=["names"],
            timeout=20.0,
        ),
        "load_skill": tool_spec_cls(
            name="load_skill",
            description=(
                "加载一个技能：返回路由器 + manifest.always_load 声明的核心方法论"
                "（一次到位，不必再逐个读 core 文件）；参考材料/片段用 read_skill_file 按需补读。"
                "可用技能以当前模式的系统提示中列出的技能名为准（不同模式挂不同域的技能），"
                "传入未列出的名字会返回 available 清单。\n遇到清单中列出的任务时先 load_skill "
                "对应技能，按其方法论执行；"
                "路由器里引用的分片文件用 read_skill_file 读取。"
            ),
            parameters={
                "type": "object",
                "properties": {
                    "name": {
                        "type": "string",
                        "description": "技能名（以当前模式系统提示列出的清单为准）",
                    },
                },
            },
            handler=handlers["load_skill"],
            required=["name"],
            timeout=20.0,
        ),
        "read_skill_file": tool_spec_cls(
            name="read_skill_file",
            description=(
                "读取技能目录内的分片文件（manifest.yaml / core / 工作流片段）。"
                "先 load_skill 拿到文件清单，再按需读取；单文件最多 8k 字符。"
                "一次需要多个文件时用 paths 数组一次读完（比逐个读少好几轮往返，推荐）。"
            ),
            parameters={
                "type": "object",
                "properties": {
                    "name": {"type": "string", "description": "技能名"},
                    "path": {"type": "string", "description": "技能内相对路径，如 manifest.yaml"},
                    "paths": {
                        "type": "array",
                        "items": {"type": "string"},
                        "description": "一次读多个文件（可只传 paths，不传 path）",
                    },
                },
            },
            handler=handlers["read_skill_file"],
            required=["name"],
            timeout=20.0,
        ),
    }
