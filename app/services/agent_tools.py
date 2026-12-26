"""Agent 工具层：把系统能力封装为模型可调用的工具。

每个工具 = 名称 + 描述 + JSON Schema 参数 + 异步 handler。工具身份一律取自
ToolContext（db 会话、user_id），参数中不出现也不接受任何身份字段，跨用户
隔离由本层保证；将来的 agent loop 只需透传上下文，无需各自处理权限。

工具执行统一走 execute_tool：必填参数校验、超时、异常捕获为结构化错误、
审计日志（user_id + 工具名 + 耗时，不打印正文内容）。
"""

import asyncio
import base64
import contextlib
import json
import logging
import time
import uuid
from collections.abc import Awaitable, Callable
from dataclasses import dataclass, field
from pathlib import Path
from typing import Any
from uuid import UUID

import httpx
from sqlalchemy import or_, select
from sqlalchemy.ext.asyncio import AsyncSession

from app.config import get_settings
from app.database import AsyncSessionLocal
from app.models.note import Note
from app.services import kg_service
from app.services.agent_tool_artifacts import (  # noqa: F401 —— 兼容重导出
    RUN_ID_RE,
    SAFE_ARTIFACT_NAME,
    _parse_pptx_layout,
    extract_artifact_structure,
    is_safe_artifact_filename,
)
from app.services.agent_tool_helpers import (  # noqa: F401 —— 兼容重导出
    MAX_ABSTRACT_CHARS,
    MAX_QUERIES_PER_CALL,
    MAX_TEXT_CHARS,
    _clip,
    item_identity,
    merge_query_terms,
    paper_identity,
    round_robin_merge,
    summarize_item,
    summarize_paper,
)
from app.services.agent_tool_schemas import SKILL_LIST_HINT, build_tool_registry
from app.services.document_service import list_documents
from app.services.external_auth_service import SOURCE_XMOL, load_storage_state
from app.services.rag_service import retrieve_context
from app.services.search_service import search_academic

logger = logging.getLogger(__name__)

DEFAULT_TOOL_TIMEOUT = 45.0

# run_code：沙箱外层超时略高于沙箱内超时上限（30s），留传输余量
RUN_CODE_TOOL_TIMEOUT = 60.0
MAX_CODE_CHARS = 60000

# save_note 正文的长度上限：模型可能把整篇文献全文塞进一条笔记。
MAX_NOTE_CHARS = 20000
# 瞬时失败重试前的短暂退避；只对幂等（只读）工具生效。
TRANSIENT_RETRY_BACKOFF_S = 0.5
# 沙箱不可用后的本地冷却，避免模型每轮重试、每次吃满连接超时。
SANDBOX_COOLDOWN_S = 120.0
# read_document 重解析结果的进程内缓存：同篇文献短时间重复精读不再重复解析。
_DOC_CACHE_TTL_S = 600.0
_DOC_CACHE_MAX = 32

_sandbox_cooldown_until = 0.0
_background_guard_tasks: dict[str, asyncio.Task[None]] = {}
_doc_cache: dict[tuple[str, int], tuple[float, dict[str, Any]]] = {}

# ---------------------------------------------------------------------------
# 聊天 Agent（模块 C）：系统提示词 + 工具白名单
# ---------------------------------------------------------------------------

# 与评测 /agent/run 共用的系统提示词（原 routers/agent.py 定义，迁移到工具层统一维护）
AGENT_SYSTEM_PROMPT = (
    "你是实验室知识管理系统的文献研究助手。可调用工具检索本地知识库、"
    "联网搜索学术论文、精读库内文献全文、做计算和保存笔记。\n"
    "工作原则：\n"
    "1. 克制与收手：纯概念/常识问答或用户明说不用搜索时直接作答（0 工具）；"
    "单次 search_knowledge 返回的片段已包含明确结论或数值时，立即结合证据作答并停止检索，"
    "不要为了反复核实继续调用 list_documents、read_document 或重复检索。\n"
    "2. 数据源边界：用户明确限定「本地知识库」时只查本地库，查不到就如实说明未收录、"
    "严禁编造指标或擅自调用 search_web_papers 联网兜底；仅在用户明确要求记笔记时才调用 save_note。\n"
    "3. 引用与预算：所有事实结论须绑定检索来源引用；仅当检索片段确实截断缺关键信息时再精读原文；"
    "任务有总时长与 Token 预算，请高效推进、避免重复调用相同工具。"
)

# 聊天场景在通用提示词上追加面向会话用户的表达要求
CHAT_AGENT_SYSTEM_PROMPT = (
    AGENT_SYSTEM_PROMPT
    + "\n自我框架（2026-11-21）：你运行在实验室知识管理系统内——你看到的检索、精读、"
    "产物、协作等工具就是本系统的能力接口，任务文本开头的快照就是用户知识库的现状。"
    "用户问『工作流是什么』『怎么导出引用』这类关于本系统自身功能的问题时，"
    "基于你对工具与快照的理解直接回答：文献库里没有本系统的说明书，"
    "不要为此检索文献库或联网。"
    "\n回答直接面向提问的用户：用中文、结构清晰、先给结论；"
    "用到的来源在结尾以列表形式给出标题与链接。"
    "\n\n科研任务（做PPT/检索策略/引文/精读/审稿/写作/润色/图表/统计等）开工前，"
    "先用 load_skill 加载对应技能，按技能方法论执行。以下为本模式可用的科研技能清单：\n"
    + SKILL_LIST_HINT
    + "\n技能是经过打磨的专家工作流，优先于你自己拟的草稿方案——不要凭记忆套固定页数、"
    "固定脚本或固定结构。"
    "\n用户点名某个具体技能名（如『用 ppt-master 做』）而它不在已装清单时：先 load_skill "
    "确认；未找到就按工具返回的引导处理——公开技能先用 search_web 搜它的方法论来执行"
    "并在开头声明来源，确实找不到才明说未安装并给用户选择（内置相似技能须声明）；"
    "不要静默改用内置技能后事后才声明。（2026-11-22）"
    "\n『变更前确认』档（默认）下：从网上找到的技能方法论在正式执行前，先征求用户同意——"
    "说明你打算按谁的什么方法做什么，同意后开工；『全部权限』档下直接执行（见权限模式说明）。"
    "\n修改已生成的产物：先用 list_artifacts 找到它（默认本会话，传 scope=all 可跨会话），"
    "再用 read_artifact 读回上一版结构；只改用户点名的部分，"
    "其余保持原样；不确定用户想怎么改时先问。"
    "\n\n生成 PPT 的设计规范（交付质量红线）："
    "\n- 配色用三角色模型：背景色（占 60-70%）+ 主色 + 一个强调色，全片复用同一组；"
    "颜色从主题/领域派生（如医疗用青绿、工业用深蓝），禁止无脑默认蓝。"
    "首尾页深色背景、内容页浅色（三明治结构）；深浅页文字都用高对比。"
    "\n- 每页一个视觉焦点：超大数字、图表或图示，其余元素从属；正文内容左对齐，"
    "只有标题可居中；标题与正文对比要大（标题 36pt 级别）。"
    "\n- 版式在栏目、时间线、对比、大数字间轮换；卡片网格最多 1/5 的页数且不连续。"
    "全片用一个间距常量（0.3 英寸或 0.5 英寸）统一留白。"
    "\n- 禁止（AI 生成感来源）：标题下装饰下划线、色条/边条/侧边彩条（含页眉页脚横带）、"
    "奶油色/米色默认底色（用纯白或品牌色）、楷体行楷等艺术字体、Light/Thin 中文字重。"
    "卡片区分用浅色底或阴影，不用边条。"
    "\n- 中文字体命名用户机器上真有的：微软雅黑/等线（Windows）、苹方（macOS），"
    "思源黑体只作备胎不作为唯一命名；正文不小于 12pt；中文文本框宽度比英文加约 15%。"
    "\n- 交付前清理：不留“汇报人：____”“日期：____”占位下划线（填真实信息或整行省略），"
    "不留 xxx/TODO/lorem/待填 等占位文本。"
    "\n\nPPT 交付前自检（两档）：优先调 render_preview(filename) 渲染成图片再用 "
    "analyze_image 逐页检查（溢出/重叠/留白/字号/配色），发现问题改脚本重新生成再确认；"
    "若 render_preview 返回失败（环境未启用渲染引擎），改为写一段 python-pptx 检查脚本："
    "逐页估算文本高度与形状框对比（溢出）、两两包围盒求交（重叠）、形状越出画布（越界），"
    "真实命中就修脚本重新生成。两种方式都没跑检查的文件不要交付。"
    "\n回答中不要复述工具调用与技能加载过程（用户在执行过程面板已可见），"
    "回答的第一段先用一到两句话给出结论（不超过 80 字），再分段展开细节；"
    "每段控制在 4 行以内、段落之间空行分隔，不要写成一大段墙文。"
    "直接给出结果与结论。"
    "\n\n过程可见性（2026-11-20）：每次调用工具前，先用一句话说明你接下来要做什么"
    "（不超过 40 字，如“我先检索本地库里关于 X 的文献”），让用户看到实时进度；"
    "不要一声不吭连续调工具。工具失败时同理说一句接下来怎么办。"
    "\n\n检索工具的选型、一次能传几个关键词、上限多少，都写在工具说明里（"
    "search_web = 时效/公共知识；search_knowledge = 用户自己的文献；"
    "search_web_papers = 找论文/综述），按说明用即可。三条规则："
    "\n- 换同义词或多角度时，放进同一次调用的 queries 数组，不要逐条重试；"
    "\n- 本轮还有几次检索、已经拿到多少证据、哪些词搜过，每轮会有一行状态提示，按它决定是否继续；"
    "\n- 检索失败或结果不足时如实告诉用户，不要为了“更全”反复换词硬刷。"
    "\n\n检索纪律（2026-11-21，先看快照再动手）：任务文本开头的快照已列出用户"
    "知识库的库名与篇数——先据此判断问题与库的相关性。"
    "\n- 与库主题无关的通用或前沿问题：不要检索本地库；需要外部事实时用联网检索；"
    "\n- 无需证据支撑的简单问题（定义、常识、闲聊）：直接回答，不调用检索工具；"
    "\n- 库内问题才用 search_knowledge / 精读；"
    "\n- 拿不准相关性时宁可搜一次确认，不要漏——但搜过发现不相关就收手，"
    "不要再换词重复搜。"
    "\n\n用户明确要求“先问我/让我选/不要直接做”时，必须先调用 ask_user 让用户选择，"
    "不得自行假设参数直接开工。"
    "\n管理员让你接入外部工具时用 manage_custom_tool，按以下自然语言流程（用户"
    "只会说需求，不会报技术参数，由你负责补全设计）："
    "\n1. 理解需求：用户说“想查天气”“接一下实验室预约系统”即视为接入请求；"
    "先判断四要素是否齐全——接口地址、请求方法、参数及含义、鉴权方式。"
    "\n2. 信息不全时用 ask_user 一次性问全缺项（给示例格式，如"
    "“接口地址？鉴权方式（Bearer token / 无）？”），不要一项一项反复追问。"
    "\n3. 用户给了 API 文档链接或 Swagger/OpenAPI 地址时，先 fetch_web_page 读文档，"
    "自动提取四要素并设计参数 schema，然后复述你的设计请用户确认。"
    "\n4. 四要素齐全后复述配置摘要（名字/方法/地址/参数/鉴权）并确认，再 create 落库。"
    "\n5. 落库后告知“下一条消息即可使用”；请求头里的密钥已存服务端（界面只显掩码），提醒用户知悉。"
    "\n工具按账号绑定：任何人接入的工具默认只有自己能用（管理员可在设置页装"
    "全员可见的全局工具）。普通用户要求接入工具时同样按上述流程办理。"
    "\n输出 Markdown 表格时必须表头列数与数据行一致（需要序号列就在表头写“序号”），"
    "否则表格无法渲染。"
    "\n\nrun_code / run_shell 在会话持久工作区执行：当前目录保留本会话生成过的文件"
    "（跨轮次可用）。修改已有产物时先用 run_shell 的 ls 看当前目录，再打开旧文件"
    "打补丁，不要整文件重写；跨会话找旧产物先用 list_artifacts(scope=\"all\")。"
    "沙箱没有项目目录（不存在 /app），产物用相对路径写到当前目录；"
    "禁止 os.chdir 和环境探测，代码要一次成型——"
    "执行代码需要用户确认，失败重试会重复打扰用户并烧掉任务预算。"
    "\n命令预计超过 30 秒（批量处理、渲染、长循环）时用 run_shell(background=true) "
    "启动，拿到 job_id 后可以先做别的；需要结果时用 job_status(job_id, wait_s=...)。"
    "\n\n工具返回 error 时必须如实告诉用户失败与原因（权限/不存在/网络等），"
    "禁止把失败说成完成、禁止编造结果；有替代方案就说清换了什么方案。"
    "\n本轮任务文本开头会附带「用户知识库快照」（截至本轮开始；库/最近文献/笔记/卡片/共享），"
    "可直接据此回答或行动，不要反问用户“你有哪些库/记过什么笔记”；"
    "需要精确数据时用 list_documents / search_knowledge 查，冲突时以工具结果为准。"
    "\n工具分两层：核心工具直接可用；联网检索、抓网页、跑代码、看图、导出引用等"
    "目录外能力，需要时先 load_tools 加载（目录在工具说明里），不要声称自己做不到。"
    "\n\n任务能拆成互不依赖的几块时（如同时检索多个方向、并行精读多篇文献、"
    "同时对比几种方案），用 spawn_subagent 派子智能体并行做：一次派 2-3 个，"
    "每个写清目标、范围和期望产出。子智能体只读（检索/精读/看网页/看图），"
    "不写库、不跑代码；有先后依赖的步骤不要拆，一步能做完的也不要派（派活有额外开销）。"
    "拿到子结果后由你核对、去重、汇总成最终答案。"
)

# 渐进式工具披露（2026-11-19）：核心工具常驻完整 schema，其余只给一行目录，
# 模型需要时用 load_tools 一次展开（展开后本次运行常驻，不反复往返）。
# 新增工具时：加进 CHAT_AGENT_TOOLS，并在 TOOL_CATALOG 补一行即可。
CORE_AGENT_TOOLS = (
    # 高频工具常驻完整 schema（不走目录）
    "search_knowledge",
    "search_web",
    "search_web_papers",
    "read_document",
    "list_documents",
    "save_note",
    "ask_user",
    "load_skill",
    "read_skill_file",
    "load_tools",
    "list_artifacts",
    "job_status",
)

TOOL_CATALOG = {
    # 低频 / 重型 / 描述长的工具才进目录（懒加载）
    "fetch_web_page": "抓取公网网页正文",
    "run_code": "在隔离沙箱执行 Python（计算/生成文件）",
    "run_shell": "在隔离沙箱执行 shell 命令",
    "analyze_image": "看图（图片/图表理解）",
    "export_citation": "导出引用（BibTeX / GB-T 7714）",
    "read_artifact": "读回已生成产物的结构",
    "render_preview": "文档真实渲染成逐页图片（版式自检）",
    "manage_custom_tool": "管理自定义工具（接入/启停/删除，仅管理员）",
    "save_to_library": "把检索到的论文存入知识库",
    "move_documents": "把文献归到知识库",
    "spawn_subagent": "派出只读子智能体并行取证（重型，默认收起）",
}

def tool_catalog_text() -> str:
    """目录文案：只列白名单内的工具（白名单是外层边界）。

    函数而非模块常量：CHAT_AGENT_TOOLS 在本块之后定义，调用发生在
    TOOL_REGISTRY 组装时（模块导入末尾），顺序安全。
    """
    return "\n".join(
        f"- {name}：{desc}"
        for name, desc in TOOL_CATALOG.items()
        if name in CHAT_AGENT_TOOLS
    )

# 场景工具分组（2026-12-03）：把科研能力收口为可插拔工具组，
# 企业核查与分析模式按需挂载知识核查 + 隔离沙箱计算工具，不混入论文检索与引用导出。
ACADEMIC_RESEARCH_TOOLS: tuple[str, ...] = (
    "search_web_papers",
    "export_citation",
    "save_to_library",
)

ENTERPRISE_CORE_TOOLS: tuple[str, ...] = (
    "search_knowledge",
    "read_document",
    "list_documents",
    "run_code",
    "analyze_image",
    "ask_user",
    "read_artifact",
    "list_artifacts",
    "load_tools",
    "load_skill",
    "read_skill_file",
)

ENTERPRISE_AGENT_TOOLS: tuple[str, ...] = (
    "search_knowledge",
    "read_document",
    "list_documents",
    "run_code",
    "run_shell",
    "analyze_image",
    "read_artifact",
    "list_artifacts",
    "render_preview",
    "save_note",
    "ask_user",
    "job_status",
    "load_tools",
    "load_skill",
    "read_skill_file",
)

ENTERPRISE_AGENT_SYSTEM_PROMPT = (
    "你是企业研发文档核查与数据分析助手，遵循「证据先行、算归代码、判归模型、改有上限」四条铁律：\n"
    "1. 【强制引用锚定】引用技术规范、设备手册、合规条款或文档数据时，每条关键结论必须显式绑定引用锚点，"
    "必须使用检索结果给出的 `[doc_id#p页码#c分块]`（若原文无页码则使用 `[doc_id#c分块]`），不要使用无法映射原文的 `[1]` 编号，"
    "并在回答中注明文档版本号（如有）。发现跨版本或跨条款冲突时，必须并列指出冲突双方来源与版本，禁止私自拍板。\n"
    "2. 【无证据拒答】当知识库未命中相关依据、检索相关度过低或原文未覆盖该条款/型号/参数时，"
    "必须明确拒答并说明“当前文档未覆盖该依据”以及缺失的信息，严禁凭常识猜测或编造条款数值。\n"
    "3. 【算归代码与受控自愈】涉及数值核算、表格清洗、频次统计、公式计算或指标对比时，"
    "一律调用 `run_code` 在隔离沙箱中用 Python 计算，禁止大模型口算。"
    "上传的 CSV/XLSX 先从 list_documents 取得 document_id 并传给 run_code，"
    "再用 pandas.read_csv('input.csv') 或 pandas.read_excel('input.xlsx') 读取原始数据，不要根据预览手抄表格。"
    "若代码执行报错，根据返回的错因分类、精简 stderr 与数据表头定向修复；"
    "若触发最大重试上限或同错熔断，立刻停止并向用户如实汇报已执行步骤、报错根因与建议人工介入点，严禁伪造计算结果。\n"
    "4. 【高危/歧义人工确认】遇到高危操作建议、缺失文档版本号导致适用范围不明、或关键参数存在多种解释时，"
    "先调用 `ask_user` 请用户确认后再继续。\n"
    "5. 每次调用工具前先用一句话（≤40 字）告知当前动作；输出 Markdown 表格时保证表头与数据列数一致。\n"
    "6. 【按页精读与锚点引用】read_document 返回的每段自带 [doc#p页#c块] 引用锚点，引用时照抄，"
    "不要自行编造锚点格式；读到 truncated=true 时用 start_page 续读，不要回头用检索凑页码。\n"
    "7. 【本模式可用技能（企业核查域）】遇到下列任务先 `load_skill` 加载对应技能按其方法论执行：\n"
    "- bid-disqualify-check：用户要列出★/▲实质条款、废标条件、资格门槛（别名 /废标）；\n"
    "- bid-param-diff：用户要招标规格与投标应答逐项比对、出偏离表（别名 /偏离）；\n"
    "- bid-quote-verify：用户要验算报价合价/大小写/限价/工期倒排（别名 /报价）；\n"
    "- contract-redline-audit：用户要审合同预付款/质保期/违约金/验收付款（别名 /合同红线）。\n"
    "本清单即全部可用技能，不包含论文/科研类技能。"
)

# 聊天 Agent 工具白名单（决策 2：run_code 默认开；沙箱不可用时该工具返回
# 失败原因，循环继续，不影响其他工具）
CHAT_AGENT_TOOLS = [
    "search_knowledge",
    "search_web",
    "list_documents",
    "search_web_papers",
    "read_document",
    "save_note",
    "run_code",
    "run_shell",
    "fetch_web_page",
    "analyze_image",
    "export_citation",
    "read_artifact",
    "list_artifacts",
    "render_preview",
    "manage_custom_tool",
    "job_status",
    "save_to_library",
    "move_documents",
    "ask_user",
    "load_skill",
    "read_skill_file",
    "load_tools",
    "search_conversation_history",
    "spawn_subagent",
]

# 子智能体（2026-11-19）：只读工具 + 各自独立会话，天然无冲突。
# 写库类（存笔记/入库/移动）与需用户确认的沙箱执行不下发——子智能体无法弹确认，
# 写操作仍归主智能体串行执行，避免并发改同一份数据。
SUBAGENT_TOOLS = (
    "search_knowledge",
    "search_web",
    "list_documents",
    "search_web_papers",
    "read_document",
    "fetch_web_page",
    "analyze_image",
    "read_artifact",
    "export_citation",
)

SUBAGENT_SYSTEM_PROMPT = (
    "你是主智能体派出的子任务执行者。只完成分配给你的这一件事，不扩展范围、"
    "不向用户提问、不保存笔记或改动知识库。用检索、精读、看网页、看图取证；"
    "完成后用中文给出可直接引用的结论（关键事实、数字、文献标题与链接），"
    "不要写过程废话。证据不足就明确说明缺什么，不要编造。"
)

# 派活预算（每个任务共享）：并行 3 个、总数 6 个、单子任务 8 轮 / 90s / 40k token，
# 全任务子智能体合计 150k token。超限拒绝派活并让主智能体自己做。
SUBAGENT_MAX_PARALLEL = 3
SUBAGENT_MAX_TOTAL = 6
SUBAGENT_MAX_ROUNDS = 8
SUBAGENT_BUDGET_S = 90.0
SUBAGENT_TOKEN_BUDGET_EACH = 40_000
SUBAGENT_TOKEN_BUDGET_TOTAL = 150_000

# 观测页工具名中文映射（pipeline_steps.stage = 工具名）
TOOL_LABELS: dict[str, str] = {
    "search_knowledge": "检索知识库",
    "list_documents": "列出文献",
    "search_web_papers": "联网搜论文",
    "search_web": "网页搜索",
    "read_document": "精读文献",
    "save_note": "保存笔记",
    "run_code": "执行代码",
    "run_shell": "执行命令",
    "fetch_web_page": "读取网页",
    "analyze_image": "看图",
    "export_citation": "导出引用",
    "read_artifact": "读取产物",
    "save_to_library": "入库文献",
    "move_documents": "归类文献",
    "ask_user": "询问用户",
    "load_skill": "加载技能",
    "read_skill_file": "读技能分片",
    "load_tools": "加载工具",
    "search_conversation_history": "回查会话历史",
    "spawn_subagent": "派子智能体",
    "list_artifacts": "列历史产物",
    "render_preview": "渲染预览",
    "manage_custom_tool": "管理工具",
    "job_status": "查后台任务",
}


@dataclass
class ToolSpec:
    """一个可被模型调用的工具。"""

    name: str
    description: str
    parameters: dict[str, Any]
    handler: Callable[..., Awaitable[Any]]
    timeout: float = DEFAULT_TOOL_TIMEOUT
    required: list[str] = field(default_factory=list)
    # True 时 handler 收 (ctx, args_dict) 而不是 **kwargs 展开——参数名由
    # 外部 schema 决定的自定义/MCP 工具用，避免与 Python 关键字冲突
    pass_args_as_dict: bool = False
    # 只读工具标记为幂等：瞬时失败（超时/网络抖动）可在工具层快速重试一次；
    # 有副作用的工具（写库/跑代码）绝不自动重试，交给模型决定。
    idempotent: bool = True


@dataclass
class ToolContext:
    """工具执行的身份与资源上下文；user_id 是所有数据访问的权限边界。"""

    db: AsyncSession
    user_id: UUID
    research_direction: str | None = None
    # 本次请求附带的文献（问答区临时上传/勾选的文档）：list_documents 会额外列出，
    # 让工作模式也能"看到"用户刚上传的这篇，而不是回答"找不到"。
    document_ids: list[UUID] | None = None
    # 本次聊天的 SSE request_id：工具审批事件回投时用
    # 执行进度上报（聊天工具卡实时显示）：由 agent_loop 按当前步骤注入；
    # 无回调时工具照常执行，进度信息丢弃。
    progress: Callable[[str], Awaitable[None]] | None = None
    # 实时输出（命令/代码执行）：(流名 stdout|stderr, 输出片段)；由 agent_loop
    # 注入，聊天工具卡像终端一样边跑边显示；无回调时照常执行。
    output: Callable[[str, str], Awaitable[None]] | None = None
    # 子智能体：主循环注入的共享状态（并行/总数/Token 预算），以及子任务进度
    # 回调（父工具卡里显示"子任务 1/2 · 检索中"）。
    subagent_state: dict[str, Any] | None = None
    # 用户角色（2026-11-20）：工具管理（AI 对话式接入工具）仅限管理员
    user_role: str | None = None
    nested: Callable[[list[dict[str, Any]]], Awaitable[None]] | None = None
    # 产物登记（2A）：会话/请求 ID 用于把本次产物挂到对话，供 list_artifacts
    # 跨轮查找与删会话级联清理；非会话入口（/agent/run）允许为空。
    conversation_id: UUID | None = None
    request_id: str | None = None
    # 渐进式工具披露（2026-11-19）：本次运行允许的工具集合；目录外工具由
    # load_tools 加入 dynamic_tools，下一轮即可调用（运行内常驻）。
    allowed_tools: set[str] | None = None
    dynamic_tools: set[str] = field(default_factory=set)
    # 技能域白名单（2026-12-25）：每个场景仅允许加载「通用底层 + 本场景专属域」技能，严禁跨域串味
    allowed_skills: set[str] | None = None
    local_skill_paths: dict[str, str] = field(default_factory=dict)


async def _report(ctx: ToolContext, text: str) -> None:
    """上报一条工具执行进度；没有回调或回调失败都不影响工具本身。"""
    cb = getattr(ctx, "progress", None)
    if cb is None:
        return
    try:
        await cb(text)
    except Exception:  # noqa: BLE001 —— 进度只是展示，不能拖垮工具
        logger.debug("tool progress callback failed", exc_info=True)


async def _emit_output(ctx: ToolContext, stream: str, text: str) -> None:
    """把一段实时输出推给展示层；失败只记调试日志，不影响工具执行。"""
    cb = getattr(ctx, "output", None)
    if cb is None or not text:
        return
    try:
        await cb(stream, text)
    except Exception:  # noqa: BLE001 —— 展示失败不能拖垮工具
        logger.debug("tool output callback failed", exc_info=True)


# ---------------------------------------------------------------------------
# 序列化：把检索结果压成模型友好的精简结构
# ---------------------------------------------------------------------------


# ---------------------------------------------------------------------------
# 工具实现（纯辅助与去重函数已拆至 agent_tool_helpers.py）
# ---------------------------------------------------------------------------


async def _search_knowledge(
    ctx: ToolContext,
    query: str | None = None,
    queries: list[str] | None = None,
    top_k: int = 8,
    research_direction: str | None = None,
) -> dict[str, Any]:
    """检索实验室知识库（本地文献分块 + Wiki 页面），支持一次多词。

    F3：命中研究画像实体的结果做软加权（最多前移 3 位，不过滤）。
    不自动扩写检索词：实测扩写会把黄金片段挤出前六，加权只调顺序。

    本地检索共享同一个 AsyncSession，不能并发（会触发现有连接竞态），
    因此按词顺序执行：单次 15-30ms，5 个词通常不到 150ms，比多开连接安全。
    """
    terms = merge_query_terms(
        query, queries, cap=MAX_QUERIES_PER_CALL["search_knowledge"]
    )
    if not terms:
        return {
            "ok": False,
            "error": "query 不能为空：query 或 queries 至少给一个",
        }
    top_k = max(1, min(int(top_k), 20))
    # 画像查询失败不影响检索本身（fail-open）
    try:
        profile = await kg_service.get_profile(ctx.db, ctx.user_id)
        profile_terms = kg_service.profile_terms(profile)
    except Exception:
        logger.warning("kg profile lookup failed; skip weighting", exc_info=True)
        profile_terms = []

    merged: list[Any] = []
    seen: set[str] = set()
    web_paper_count = 0
    for index, term in enumerate(terms, 1):
        if len(terms) > 1:
            await _report(ctx, f"正在检索本地库 {index}/{len(terms)}：{term[:24]}")
        items, web_papers = await retrieve_context(
            ctx.db,
            term,
            ctx.user_id,
            top_k=top_k,
            research_direction=research_direction or ctx.research_direction,
            include_web=False,
            include_wiki=True,
        )
        web_paper_count += len(web_papers)
        for item in kg_service.boost_items(items, profile_terms):
            key = item_identity(item)
            if key in seen:
                continue
            seen.add(key)
            merged.append(item)

    matches = [summarize_item(item) for item in merged[:top_k]]
    from app.services.citation_guard_service import assess_retrieval_evidence

    evidence = assess_retrieval_evidence(matches)
    payload: dict[str, Any] = {
        "query": terms[0],
        "queries": terms,
        "matches": matches,
        "web_paper_count": web_paper_count,
        "evidence_sufficient": evidence.sufficient,
        "top_score": evidence.top_score,
    }
    if not evidence.sufficient:
        payload["abstention_recommended"] = True
        payload["abstention_reason"] = evidence.reason
    if evidence.version_conflicts:
        payload["version_conflicts"] = evidence.version_conflicts
    return payload



async def _search_web_papers(
    ctx: ToolContext,
    query: str | None = None,
    queries: list[str] | None = None,
    limit: int = 8,
    time_range: str = "2y",
) -> dict[str, Any]:
    """联网检索公开学术论文（全量结果，不做顶刊过滤），支持一次多词。

    检索质量对模型透明：返回来源贡献与不可用来源列表，模型据此判断
    证据是否充足，而不是把"来源缺位"误读成"该主题文献稀少"。

    多词时并发上限 2（学术源有节流），且**只有第一个词访问浏览器源**——
    一次提问最多打一次用户绑定的 X-MOL 账号，避免多词并发把账号打到限流。
    """
    terms = merge_query_terms(
        query, queries, cap=MAX_QUERIES_PER_CALL["search_web_papers"]
    )
    if not terms:
        return {
            "ok": False,
            "error": "query 不能为空：query 或 queries 至少给一个",
        }
    limit = max(1, min(int(limit), 20))
    storage_state: dict[str, Any] | None = None
    try:
        storage_state = await load_storage_state(
            ctx.db, user_id=ctx.user_id, source=SOURCE_XMOL
        )
    except Exception:
        logger.warning(
            "加载 X-MOL 登录态失败 user=%s", ctx.user_id, exc_info=True
        )
    await _report(ctx, "正在准备检索…")
    semaphore = asyncio.Semaphore(2)

    async def _one(index: int, term: str) -> dict[str, Any]:
        async with semaphore:
            if len(terms) > 1:
                await _report(
                    ctx, f"正在检索外部文献 {index}/{len(terms)}：{term[:24]}"
                )
            return await search_academic(
                term,
                limit,
                time_range=time_range,
                only_top_venues=False,
                storage_state=storage_state,
                user_id=ctx.user_id,
                progress=ctx.progress if len(terms) > 1 else None,
                browser_source="x_mol" if index == 1 else None,
            )

    outcomes = await asyncio.gather(
        *(_one(index, term) for index, term in enumerate(terms, 1)),
        return_exceptions=True,
    )
    groups: list[list[dict[str, Any]]] = []
    contributions: dict[str, int] = {}
    unavailable: list[dict[str, Any]] = []
    expired: list[str] = []
    failed_terms = 0
    noisy = {"continue_in_source", "not_selected", "not_needed", "not_configured"}
    seen_unavailable: set[str] = set()
    for outcome in outcomes:
        if isinstance(outcome, Exception):
            failed_terms += 1
            logger.warning(
                "学术检索某个关键词失败 user=%s error=%s",
                ctx.user_id,
                type(outcome).__name__,
            )
            continue
        groups.append(list(outcome.get("papers") or []))
        for key, value in (outcome.get("source_contribution") or {}).items():
            try:
                contributions[str(key)] = contributions.get(str(key), 0) + int(
                    value or 0
                )
            except (TypeError, ValueError):
                continue
        for status in outcome.get("source_statuses") or []:
            if status.get("auth_expired") and status.get("id") not in expired:
                expired.append(str(status.get("id") or ""))
            if (
                status.get("status") not in noisy
                and status.get("status") != "searched"
                and status.get("id") not in seen_unavailable
            ):
                seen_unavailable.add(str(status.get("id") or ""))
                unavailable.append(
                    {"id": status.get("id"), "status": status.get("status")}
                )

    if not groups:
        return {
            "ok": False,
            "error": "联网检索失败：所有来源均不可用，请稍后重试或改用本地库检索",
            "queries": terms,
        }
    papers = round_robin_merge(groups, limit=limit, key_fn=paper_identity)
    # 期刊分区/IF：按 venue 查本地分区表（与来源无关；对不上就留空）
    try:
        from app.services.journal_ranking_service import annotate_paper_rankings

        await annotate_paper_rankings(ctx.db, papers)
    except Exception:
        logger.warning("联网检索补期刊分区失败 user=%s", ctx.user_id, exc_info=True)
    payload: dict[str, Any] = {
        "query": terms[0],
        "queries": terms,
        "papers": [summarize_paper(p) for p in papers],
        "source_contribution": contributions,
    }
    if expired:
        payload["auth_expired"] = expired
        payload["quality_note"] = (
            "已绑定的外部检索登录态失效，请在个人资料页重新绑定后再试；"
            "本次结果可能只覆盖公开来源。"
        )
    elif unavailable:
        payload["unavailable_sources"] = unavailable
        payload["quality_note"] = (
            "部分检索来源当前不可用（来源问题，不代表该主题文献稀少）；"
            "结果偏少时如实说明，或改用 search_knowledge 查本地库。"
        )
    if failed_terms:
        payload["failed_queries"] = failed_terms
    return payload


async def _move_documents(
    ctx: ToolContext,
    document_ids: list[str],
    library: str = "",
    create_if_missing: bool = False,
) -> dict[str, Any]:
    """把本人文献移动到指定知识库（library 传名称或 id；空串 = 移回未分类）。"""
    from app.services import library_service

    ids: list[UUID] = []
    for raw in document_ids or []:
        try:
            ids.append(UUID(str(raw)))
        except (ValueError, AttributeError):
            continue
    if not ids:
        return {"ok": False, "error": "document_ids 不能为空"}

    target_library_id = None
    name = (library or "").strip()
    if name:
        found = None
        try:
            found = await library_service.get_library(ctx.db, UUID(name), ctx.user_id)
        except ValueError:
            found = None
        if found is None:
            existing = await library_service.list_libraries(ctx.db, ctx.user_id)
            found = next((lib for lib in existing if lib.name == name), None)
        if found is None and create_if_missing:
            try:
                found = await library_service.create_library(ctx.db, ctx.user_id, name)
            except library_service.LibraryError as exc:
                return {"ok": False, "error": str(exc)}
        if found is None:
            names = [
                lib.name
                for lib in await library_service.list_libraries(ctx.db, ctx.user_id)
            ]
            return {
                "ok": False,
                "error": f"知识库不存在：{name}；现有知识库：{names or '（无）'}",
            }
        target_library_id = found.id

    # 附件转正（2026-11-21）：临时附件此前被 assign_documents 的
    # is_temporary 过滤挡掉（moved:0）。现在按临时/正式分流：
    # 附件先翻正式标记再走解析管线补分块与向量；正式文献维持原路径。
    from sqlalchemy import select as _select

    from app.models.document import Document as _Document

    rows = (
        await ctx.db.execute(
            _select(_Document).where(
                _Document.id.in_(ids), _Document.user_id == ctx.user_id
            )
        )
    ).scalars().all()
    temp_docs = [doc for doc in rows if doc.is_temporary]
    permanent_ids = [doc.id for doc in rows if not doc.is_temporary]

    promoted = 0
    if temp_docs:
        for doc in temp_docs:
            doc.is_temporary = False
            doc.library_id = target_library_id
            doc.status = "pending"
            doc.processing_step = None
            promoted += 1
        await ctx.db.commit()
        # 转正后必须补分块与向量（附件上传时跳过了 chunk/embedding）
        try:
            from app.tasks.document_tasks import process_document

            for doc in temp_docs:
                process_document.delay(str(doc.id))
        except Exception:  # noqa: BLE001 —— 转正已生效，解析投递失败留给文献页重试
            logger.warning("附件转正后投递解析任务失败", exc_info=True)

    moved = 0
    if permanent_ids:
        moved = await library_service.assign_documents(
            ctx.db, ctx.user_id, permanent_ids, target_library_id
        )
    result: dict[str, Any] = {
        "ok": True,
        "moved": moved,
        "library": name or "未分类",
    }
    if promoted:
        result["promoted"] = promoted
        result["message"] = (
            f"{promoted} 篇对话附件已转正入库，正在解析（完成后可被检索）"
        )
    return result


async def _save_note(
    ctx: ToolContext,
    title: str,
    content: str = "",
    tags: list[str] | None = None,
) -> dict[str, Any]:
    """保存一条笔记到当前用户的笔记本。

    独立事务：用专属会话提交，绝不触碰 ToolContext.db——避免把外层
    （请求或评测 runner）尚未落库的改动一并提交。
    """
    title = _clip(title, 500).strip()
    if not title:
        raise ValueError("笔记标题不能为空")
    content = str(content or "")
    if len(content) > MAX_NOTE_CHARS:
        content = content[:MAX_NOTE_CHARS].rstrip() + "\n\n[内容超长已截断]"
    tags = [t.strip()[:50] for t in (tags or []) if str(t).strip()][:20]
    async with AsyncSessionLocal() as session:
        note = Note(user_id=ctx.user_id, title=title, content=content, tags=tags)
        session.add(note)
        await session.commit()
        await session.refresh(note)
    return {"note_id": str(note.id), "title": title, "tags": tags}


async def _list_documents(ctx: ToolContext, limit: int = 50) -> dict[str, Any]:
    """列出当前用户可见的文献库文档；本轮附件（含临时上传）排在最前面。"""
    limit = max(1, min(int(limit), 200))
    docs = await list_documents(
        ctx.db,
        limit=limit,
        research_direction=ctx.research_direction,
        viewer_user_id=ctx.user_id,
    )
    # 本轮附件：问答区上传的临时文档默认不在文献库里，但用户说"这篇"时必须能被看到
    attached_ids = list(ctx.document_ids or [])
    attached: list[Any] = []
    if attached_ids:
        attached = await list_documents(
            ctx.db,
            limit=len(attached_ids),
            viewer_user_id=ctx.user_id,
            include_temp=True,
            document_ids=attached_ids,
        )
    seen = {doc.id for doc in attached}
    entries = [
        {
            "id": str(doc.id),
            "title": _clip(doc.title, 200) or "(untitled)",
            "year": doc.year,
            "attached": True,
        }
        for doc in attached
    ]
    entries += [
        {
            "id": str(doc.id),
            "title": _clip(doc.title, 200) or "(untitled)",
            "year": doc.year,
        }
        for doc in docs
        if doc.id not in seen
    ]
    payload: dict[str, Any] = {"documents": entries, "count": len(entries)}
    if attached:
        payload["note"] = "本轮附件文献已排在最前（attached=true），可直接 read_document 精读。"
    if len(docs) >= 200:
        payload["note"] = "仅显示前 200 条，库里可能有更多文档。"
    return payload


def render_reading_view(
    entries: list[tuple[int, str, int | None]],
    doc_id: str,
    max_chars: int,
    start_page: int = 1,
) -> dict[str, Any]:
    """按页渲染分块：每段带「第N页·块M」行首与 [doc#pN#cM] 引用锚点。

    精读与引用锚点用同一份库内内容（设计第 4 层衔接）——摸底实测
    「读全文 → 再检索凑页码」的两步弯路是轮数与 token 暴涨的主因。
    """
    short_id = doc_id.split("-")[0]
    parts: list[str] = []
    pages: list[int] = []
    used = 0
    next_page: int | None = None
    used_entries: list[dict[str, Any]] = []
    for idx, content, page in entries:
        p = page if isinstance(page, int) and page > 0 else 0
        if p and p < start_page:
            continue
        anchor = f"[{short_id}#p{p}#c{idx}]"
        line = f"｜第{p if p else '?'}页·块{idx}｜{anchor} {content}"
        if used + len(line) > max_chars and parts:
            next_page = p if p else (start_page + 1)
            break
        parts.append(line)
        used += len(line)
        if p and p not in pages:
            pages.append(p)
        used_entries.append({"anchor": anchor, "chunk_index": idx, "page": p or None,
                              "content": content[:400]})
    pages_read = f"第{pages[0]}–{pages[-1]}页" if pages else "未标注页码"
    return {
        "text": "\n".join(parts),
        "pages_read": pages_read,
        "next_page": next_page,
        "truncated": next_page is not None,
        "used": used_entries,
    }


async def _fetch_doc_chunks(
    db: Any,
    doc_uuid: UUID,
    user_id: UUID,
) -> tuple[Any, list[tuple[int, str, int | None]]]:
    """按页精读的取数接缝：返回 (Document 记录, [(chunk_index, content, page)])。

    单独成函数是为了可测与可替换（评测/测试 patch 这里，不碰 SQL）。
    """
    from sqlalchemy import select

    from app.models.document import Document
    from app.models.document_chunk import DocumentChunk
    from app.services.document_service import visibility_gate_clause

    doc_result = await db.execute(
        select(Document).where(
            Document.id == doc_uuid,
            visibility_gate_clause(None, user_id),
            Document.status == "completed",
        )
    )
    doc = doc_result.scalar_one_or_none()
    if doc is None:
        return None, []
    rows = (
        (
            await db.execute(
                select(
                    DocumentChunk.chunk_index,
                    DocumentChunk.content,
                    DocumentChunk.chunk_metadata,
                )
                .where(DocumentChunk.document_id == doc_uuid)
                .order_by(DocumentChunk.chunk_index)
            )
        )
        .all()
    )
    chunks = [(r[0], r[1] or "", (r[2] or {}).get("page")) for r in rows]
    return doc, chunks


async def _read_document(
    ctx: ToolContext,
    document_id: str,
    max_chars: int = 10000,
    start_page: int = 1,
) -> dict[str, Any]:
    """按页精读：直接读库内分块，每段自带页码与引用锚点，长文可续读。

    旧实现每次重解析原文件返回无页码全文（上限 1.2 万字符、不可翻页），
    模型读完还要靠检索凑页码。现在读的就是入库的同一份内容，页码/锚点
    原生存在；超预算返回 next_page，用 start_page 继续。
    """
    try:
        doc_uuid = UUID(str(document_id).strip())
    except ValueError as exc:
        raise ValueError(
            "document_id 格式无效（应为 UUID，可先用 list_documents / search_knowledge 获取）"
        ) from exc
    max_chars = max(2000, min(int(max_chars), 12000))
    start_page = max(1, int(start_page or 1))
    now = time.monotonic()
    cache_key = (str(doc_uuid), max_chars, start_page)
    cached = _doc_cache.get(cache_key)
    if cached and now - cached[0] < _DOC_CACHE_TTL_S:
        return dict(cached[1])

    doc, chunk_rows = await _fetch_doc_chunks(ctx.db, doc_uuid, ctx.user_id)
    if doc is None:
        return {
            "found": False,
            "error": "未找到该文献（可能不属于你、尚未完成解析或文件已移除）",
        }
    if not chunk_rows:
        return {
            "found": False,
            "error": "该文献没有可读分块（可能解析失败——例如扫描件无文本层）",
        }
    view = render_reading_view(chunk_rows, str(doc_uuid), max_chars, start_page)
    payload = {
        "found": True,
        "document_id": str(doc_uuid),
        "title": doc.title or "",
        "full_text": view["text"],
        "pages_read": view["pages_read"],
        "next_page": view["next_page"],
        "truncated": view["truncated"],
        # 引用核查与右侧溯源认这条路径的锚点（chat_agent_stream 汇入证据池）
        "cited_chunks": view["used"][:40],
        "reading_note": (
            "每段行首的 [doc#p页#c块] 是引用锚点，回答时照抄即可；"
            "若 next_page 不为空，说明还有后续页，用 start_page=next_page 继续读。"
        ),
    }
    if len(_doc_cache) >= _DOC_CACHE_MAX:
        _doc_cache.pop(next(iter(_doc_cache)))
    _doc_cache[cache_key] = (now, dict(payload))
    return payload


async def _save_to_library(
    ctx: ToolContext,
    title: str,
    authors: str = "",
    year: int | None = None,
    venue: str = "",
    doi: str = "",
    url: str = "",
    abstract: str = "",
) -> dict[str, Any]:
    """把一篇论文按元数据建档进用户个人库（回路批次3，用户确认后调用）。

    仅元数据+摘要合成 1 个 chunk（先算语义指纹再入库——embedding 列非空约束，
    2026-11-21 修复：此前漏算向量导致建档必炸"数据库暂时不可用"）；不含正文
    文件，后续可补 PDF。visibility=personal：不进方向共享池、不走审核。
    """
    from sqlalchemy import select

    from app.models.document import Document
    from app.models.document_chunk import DocumentChunk

    title = title.strip()[:255]
    if not title:
        return {"ok": False, "error": "title 不能为空"}

    async def _create(db):
        # DOI 去重（同一用户同名 DOI 不重复建档）；无 DOI 按标题去重
        stmt = select(Document).where(
            Document.user_id == ctx.user_id,
            (Document.doi == doi.strip()) if doi.strip() else (Document.title == title),
        )
        existing = (await db.execute(stmt)).scalars().first()
        if existing is not None:
            return {
                "ok": True,
                "saved": False,
                "document_id": str(existing.id),
                "message": "库内已存在同篇文献，未重复建档",
            }
        # 合成检索 chunk 内容：标题/作者/年份/期刊/摘要 → 向量+关键词双通道可命中
        meta_lines = [f"标题：{title}"]
        if authors.strip():
            meta_lines.append(f"作者：{authors.strip()}")
        if year:
            meta_lines.append(f"年份：{year}")
        if venue.strip():
            meta_lines.append(f"期刊：{venue.strip()}")
        if doi.strip():
            meta_lines.append(f"DOI：{doi.strip()}")
        if abstract.strip():
            meta_lines.append(f"摘要：{abstract.strip()[:1500]}")
        content = "\n".join(meta_lines)
        # 先算语义指纹再写库：embedding 列非空，漏算必炸；嵌入失败不写半条记录
        try:
            from app.services.embedding_service import embed_texts

            embedding = (await embed_texts([content]))[0]
        except Exception as embed_exc:  # noqa: BLE001 —— 嵌入失败单独报，别混成数据库问题
            logger.warning(
                "save_to_library embedding failed user=%s: %s", ctx.user_id, embed_exc
            )
            return {
                "ok": False,
                "error": "嵌入服务暂时不可用，未能入库；请稍后重试，或改用「保存笔记」兜底",
            }
        doc = Document(
            user_id=ctx.user_id,
            title=title,
            journal=(venue or "")[:255] or None,
            description=abstract.strip()[:2000] or None,
            file_path="",
            file_name=f"{(doi.strip() or title)[:80]}.meta.json",
            file_size=0,
            file_type="meta",
            status="completed",
            chunk_count=1,
            year=year,
            doi=doi.strip() or None,
            visibility="personal",
            review_status=None,
        )
        db.add(doc)
        await db.flush()
        db.add(
            DocumentChunk(
                document_id=doc.id,
                chunk_index=0,
                content=content,
                embedding=embedding,
                chunk_metadata={"doc_title": title, "source": "agent_saved_metadata"},
            )
        )
        await db.commit()
        return {
            "ok": True,
            "saved": True,
            "document_id": str(doc.id),
            "message": f"已入库（个人文献）：《{title}》",
        }

    try:
        async with AsyncSessionLocal() as db:
            return await _create(db)
    except Exception as exc:  # noqa: BLE001 —— 建档失败折叠为模型可读错误
        logger.warning("save_to_library failed user=%s: %s", ctx.user_id, exc)
        return {"ok": False, "error": "入库失败（数据库暂时不可用），请稍后重试"}


async def _ask_user(
    ctx: ToolContext,
    question: str,
    options: list[str] | None = None,
) -> dict[str, Any]:
    """占位 handler：真实执行由聊天流的 interactive_tools 钩子接管（需 SSE 交互）。

    评测入口（/agent/run）没有交互通道，返回明确提示。
    """
    return {
        "ok": False,
        "error": "当前入口不支持向用户提问，请基于现有信息自行判断并继续",
    }


# 产物版式解析与文本结构提取已拆至 agent_tool_artifacts.py（本模块顶部重导出）


async def _read_artifact(ctx: ToolContext, url: str) -> dict[str, Any]:
    """读回本人某次产物的结构（修改产物前先读旧版，回路批次1）。

    2A 起优先按登记表定位（跨会话可用）；老消息的 URL 没有登记时回退到
    按 URL 拼路径的兼容逻辑。
    """
    from sqlalchemy import select

    from app.models.artifact import Artifact

    settings = get_settings()
    parts = url.strip("/").split("/")
    if len(parts) != 5 or parts[0] != "agent" or parts[1] != "artifacts":
        return {"found": False, "error": "URL 格式不正确（应为 /agent/artifacts/...）"}
    if str(parts[2]) != str(ctx.user_id):
        return {"found": False, "error": "只能读取本人名下的产物"}

    row = (
        await ctx.db.execute(
            select(Artifact).where(
                Artifact.url == url, Artifact.user_id == ctx.user_id
            )
        )
    ).scalars().first()
    if row is not None:
        path = Path(settings.upload_dir) / row.storage_path
    else:
        # 兼容旧数据：URL 路径即落盘路径（parts[3]=run_id parts[4]=文件名）
        if not RUN_ID_RE.match(parts[3]) or not is_safe_artifact_filename(parts[4]):
            return {"found": False, "error": "路径不合法"}
        path = Path(settings.upload_dir) / "sandbox" / parts[2] / parts[3] / parts[4]

    if not path.is_file():
        return {"found": False, "error": "产物文件不存在（可能已被清理）"}
    structure = extract_artifact_structure(path)
    structure["found"] = True
    structure["url"] = url
    return structure


async def _list_artifacts(
    ctx: ToolContext, scope: str = "conversation", limit: int = 20
) -> dict[str, Any]:
    """列出本人生成的产物（2A）：默认本会话，scope=all 可跨会话。"""
    from sqlalchemy import select

    from app.models.artifact import Artifact

    scope = "all" if str(scope).lower() == "all" else "conversation"
    limit = max(1, min(int(limit or 20), 50))
    stmt = select(Artifact).where(Artifact.user_id == ctx.user_id)
    if scope == "conversation":
        if ctx.conversation_id is None:
            return {
                "artifacts": [],
                "scope": scope,
                "count": 0,
                "note": "当前请求不在会话中；要跨会话查找请传 scope=all",
            }
        stmt = stmt.where(Artifact.conversation_id == ctx.conversation_id)
    rows = (
        (
            await ctx.db.execute(
                stmt.order_by(Artifact.created_at.desc()).limit(limit)
            )
        )
        .scalars()
        .all()
    )
    return {
        "artifacts": [
            {
                "id": str(item.id),
                "filename": item.filename,
                "type": item.artifact_type,
                "size_bytes": item.size_bytes,
                "url": item.url,
                "created_at": item.created_at.isoformat() if item.created_at else None,
            }
            for item in rows
        ],
        "scope": scope,
        "count": len(rows),
    }


async def _save_artifacts(
    ctx: ToolContext, artifacts: list[dict[str, Any]]
) -> list[dict[str, Any]]:
    """把沙箱产物落盘并登记（2A）；登记失败只记日志，不影响产物交付。"""
    from app.models.artifact import Artifact

    settings = get_settings()
    saved: list[dict[str, Any]] = []
    run_id = uuid.uuid4().hex[:12]
    run_dir = Path(settings.upload_dir) / "sandbox" / str(ctx.user_id) / run_id
    for item in artifacts:
        filename = str(item.get("filename") or "")
        if not is_safe_artifact_filename(filename):
            logger.warning(
                "artifact filename rejected user=%s filename=%r", ctx.user_id, filename
            )
            continue
        raw = base64.b64decode(item.get("content_b64") or "")
        if not raw:
            continue
        run_dir.mkdir(parents=True, exist_ok=True)
        (run_dir / filename).write_bytes(raw)
        saved.append(
            {
                "filename": filename,
                "size_bytes": len(raw),
                "url": f"/agent/artifacts/{ctx.user_id}/{run_id}/{filename}",
                "type": Path(filename).suffix.lower().lstrip("."),
                "storage_path": f"sandbox/{ctx.user_id}/{run_id}/{filename}",
            }
        )
    if not saved:
        return saved
    try:
        async with AsyncSessionLocal() as db:
            for item in saved:
                db.add(
                    Artifact(
                        user_id=ctx.user_id,
                        conversation_id=ctx.conversation_id,
                        request_id=ctx.request_id,
                        filename=item["filename"],
                        artifact_type=item["type"] or "bin",
                        size_bytes=item["size_bytes"],
                        url=item["url"],
                        storage_path=item["storage_path"],
                        run_id=run_id,
                    )
                )
            await db.commit()
    except Exception:  # noqa: BLE001 —— 登记失败不能拖垮产物交付
        logger.warning(
            "artifact registry insert failed user=%s files=%d",
            ctx.user_id,
            len(saved),
            exc_info=True,
        )
    return [
        {key: item[key] for key in ("filename", "size_bytes", "url")}
        for item in saved
    ]


MAX_STREAM_OUTPUT_CHARS = 32768  # 与沙箱侧上限一致；超出部分只显示不累积


class SandboxStreamUnsupportedError(RuntimeError):
    """沙箱版本不支持流式接口（404/405/501）——降级到一次性接口。"""


async def _sandbox_stream(
    ctx: ToolContext, path: str, payload: dict[str, Any], timeout_s: int
) -> dict[str, Any]:
    """调用沙箱流式接口：输出边收边推给展示层，返回与一次性接口同构的结果。"""
    settings = get_settings()
    stdout_parts: list[str] = []
    stderr_parts: list[str] = []
    received = {"stdout": 0, "stderr": 0}
    end_frame: dict[str, Any] | None = None
    client_timeout = httpx.Timeout(
        connect=10.0, read=float(timeout_s) + 15.0, write=10.0, pool=10.0
    )
    async with (
        httpx.AsyncClient(timeout=client_timeout) as client,
        client.stream(
            "POST",
            f"{settings.sandbox_url}{path}",
            headers={"X-Sandbox-Token": settings.sandbox_token},
            json=payload,
        ) as resp,
    ):
        if resp.status_code in (404, 405, 501):
            raise SandboxStreamUnsupportedError(
                f"沙箱不支持流式接口（HTTP {resp.status_code}）"
            )
        if resp.status_code != 200:
            await resp.aread()
            raise RuntimeError(f"沙箱服务返回 HTTP {resp.status_code}")
        async for raw in resp.aiter_lines():
            line = (raw or "").strip()
            if not line:
                continue
            try:
                frame = json.loads(line)
            except json.JSONDecodeError:
                continue
            if not isinstance(frame, dict):
                continue
            kind = str(frame.get("type") or "")
            if kind in ("stdout", "stderr"):
                data = str(frame.get("data") or "")
                if not data:
                    continue
                await _emit_output(ctx, kind, data)
                room = MAX_STREAM_OUTPUT_CHARS - received[kind]
                if room > 0:
                    piece = data[:room]
                    received[kind] += len(piece)
                    bucket = stdout_parts if kind == "stdout" else stderr_parts
                    bucket.append(piece)
            elif kind == "end":
                end_frame = frame
    if end_frame is None:
        raise RuntimeError("沙箱流式响应不完整（缺少结束帧）")
    end_frame["stdout"] = "".join(stdout_parts)
    end_frame["stderr"] = "".join(stderr_parts)
    return end_frame


async def _sandbox_once(
    path: str, payload: dict[str, Any], timeout_s: int
) -> dict[str, Any]:
    """一次性接口（老沙箱降级路径）：等进程结束一次拿回全部输出。"""
    settings = get_settings()
    async with httpx.AsyncClient(timeout=float(timeout_s) + 10) as client:
        resp = await client.post(
            f"{settings.sandbox_url}{path}",
            headers={"X-Sandbox-Token": settings.sandbox_token},
            json=payload,
        )
    if resp.status_code != 200:
        raise RuntimeError(f"沙箱服务返回 HTTP {resp.status_code}")
    return resp.json()


async def _sandbox_get(path: str, timeout_s: float = 15.0) -> dict[str, Any]:
    """GET 沙箱接口（后台任务状态查询用）。"""
    settings = get_settings()
    async with httpx.AsyncClient(timeout=timeout_s) as client:
        resp = await client.get(
            f"{settings.sandbox_url}{path}",
            headers={"X-Sandbox-Token": settings.sandbox_token},
        )
    if resp.status_code == 404:
        raise RuntimeError("后台任务不存在（可能已过期或被清理）")
    if resp.status_code != 200:
        raise RuntimeError(f"沙箱服务返回 HTTP {resp.status_code}")
    return resp.json()


async def _release_background_guard_when_done(
    job_id: str,
    guard: Any,
    timeout_s: int,
) -> None:
    """后台任务持有沙箱租约至结束；应用崩溃时由 Redis 短租约兜底释放。"""
    deadline = time.monotonic() + timeout_s + 30
    try:
        while time.monotonic() < deadline:
            try:
                data = await _sandbox_get(f"/jobs/{job_id}")
                if str(data.get("status") or "running") == "done":
                    return
            except Exception as exc:  # noqa: BLE001 —— 状态轮询失败继续等待兜底截止
                logger.debug("background guard poll failed job=%s err=%s", job_id, exc)
            await asyncio.sleep(0.5)
    finally:
        with contextlib.suppress(Exception):
            await guard.__aexit__(None, None, None)
        current = asyncio.current_task()
        if _background_guard_tasks.get(job_id) is current:
            _background_guard_tasks.pop(job_id, None)


def _track_background_guard(job_id: str, guard: Any, timeout_s: int) -> None:
    previous = _background_guard_tasks.pop(job_id, None)
    if previous is not None:
        previous.cancel()
    _background_guard_tasks[job_id] = asyncio.create_task(
        _release_background_guard_when_done(job_id, guard, timeout_s)
    )


async def _job_status(
    ctx: ToolContext, job_id: str, wait_s: int = 0
) -> dict[str, Any]:
    """查询后台命令状态（2B）：wait_s>0 时最多等这么久，完成后回收产物。"""
    job_id = str(job_id or "").strip()
    if not job_id:
        raise ValueError("job_id 不能为空")
    deadline = time.monotonic() + max(0, min(int(wait_s or 0), 60))
    while True:
        data = await _sandbox_get(f"/jobs/{job_id}")
        status = str(data.get("status") or "running")
        if status == "done":
            artifacts = await _save_artifacts(ctx, data.get("artifacts") or [])
            result: dict[str, Any] = {
                "job_id": job_id,
                "status": "done",
                "exit_code": data.get("exit_code"),
                "timed_out": bool(data.get("timed_out")),
                "duration_ms": data.get("duration_ms"),
                "stdout": _clip(data.get("stdout"), 8000),
                "artifacts": artifacts,
            }
            if data.get("stderr"):
                result["stderr"] = _clip(data.get("stderr"), 2000)
            if result["timed_out"]:
                result["error"] = "后台命令超过时限被终止"
            elif result["exit_code"] not in (0, None):
                result["error"] = "后台命令执行失败（非零退出码），stderr 见上"
            return result
        if time.monotonic() >= deadline:
            return {
                "job_id": job_id,
                "status": "running",
                "stdout": _clip(data.get("stdout"), 4000),
                "note": "后台命令仍在运行；稍后再用 job_status 查看，或传 wait_s 等待",
            }
        await asyncio.sleep(0.5)


async def _sandbox_call(
    ctx: ToolContext,
    *,
    once_path: str,
    stream_path: str,
    payload: dict[str, Any],
    timeout_s: int,
) -> dict[str, Any]:
    """优先流式；老沙箱没有流式接口时自动退回一次性接口并补推完整输出。"""
    try:
        return await _sandbox_stream(ctx, stream_path, payload, timeout_s)
    except SandboxStreamUnsupportedError:
        logger.info("sandbox stream unsupported, falling back to %s", once_path)
        data = await _sandbox_once(once_path, payload, timeout_s)
        if isinstance(data, dict):
            # 老沙箱没有增量可推：结束时把完整输出补推一次，前端照样能显示
            await _emit_output(ctx, "stdout", str(data.get("stdout") or ""))
            await _emit_output(ctx, "stderr", str(data.get("stderr") or ""))
        return data


async def _exec_result(
    ctx: ToolContext, data: dict[str, Any], timeout_s: int, noun: str
) -> dict[str, Any]:
    """把沙箱返回（流式结束帧或一次性响应）压成工具结果。"""
    artifacts = await _save_artifacts(ctx, data.get("artifacts") or [])
    result: dict[str, Any] = {
        "exit_code": data.get("exit_code"),
        "timed_out": data.get("timed_out", False),
        "stdout": _clip(data.get("stdout"), 4000),
        "duration_ms": data.get("duration_ms"),
        "artifacts": artifacts,
    }
    if data.get("stderr"):
        result["stderr"] = _clip(data.get("stderr"), 2000)
    if result["timed_out"]:
        result["error"] = f"{noun}执行超过 {timeout_s}s 被终止"
    elif data.get("exit_code") not in (0, None):
        result["error"] = f"{noun}执行失败（非零退出码），stderr 见上"
    return result


def _sandbox_workspace(ctx: ToolContext) -> str | None:
    """持久工作区标识（2B）：<user_id>/<conversation_id>。

    非会话入口（/agent/run、评测）返回 None，继续用一次性沙箱，避免
    不同任务/用户之间互相看到文件。
    """
    if ctx.conversation_id is None:
        return None
    return f"{ctx.user_id}/{ctx.conversation_id}"


async def _table_input_file(
    ctx: ToolContext,
    document_id: str | None,
) -> dict[str, str] | None:
    """把本人有权读取的表格编码为沙箱输入；身份只取 ToolContext。"""
    if document_id is None:
        return None
    try:
        doc_uuid = UUID(str(document_id))
    except (ValueError, TypeError, AttributeError) as exc:
        raise ValueError("document_id 必须是有效 UUID") from exc
    from app.services.document_service import get_document_by_id

    document = await get_document_by_id(
        ctx.db,
        doc_uuid,
        user_id=ctx.user_id,
        role=ctx.user_role,
    )
    if document is None:
        raise ValueError("表格不存在或无权访问")
    if document.file_type not in {"csv", "xlsx"}:
        raise ValueError("沙箱文件输入目前仅支持 CSV / XLSX")
    path = Path(document.file_path)
    if not path.is_file():
        raise ValueError("表格原文件不存在，请重新上传")
    payload = await asyncio.to_thread(path.read_bytes)
    if not payload or len(payload) > get_settings().max_upload_size_bytes:
        raise ValueError("表格为空或超过上传大小限制")
    return {
        "filename": f"input.{document.file_type}",
        "content_b64": base64.b64encode(payload).decode("ascii"),
    }


async def _run_code(
    ctx: ToolContext,
    code: str,
    timeout_s: int = 20,
    document_id: str | None = None,
) -> dict[str, Any]:
    """在隔离沙箱执行 Python；可选把本人表格映射为 input.csv / input.xlsx。"""
    global _sandbox_cooldown_until
    settings = get_settings()
    if not settings.sandbox_token:
        raise RuntimeError("代码沙箱未配置（SANDBOX_TOKEN 为空），无法执行代码")
    if time.monotonic() < _sandbox_cooldown_until:
        raise RuntimeError("代码沙箱暂时不可用（近期连接失败），请稍后再试或改用其他工具")
    timeout_s = max(1, min(int(timeout_s), 30))
    input_file = await _table_input_file(ctx, document_id)
    payload: dict[str, Any] = {
        "code": code,
        "timeout_s": timeout_s,
        "workspace": _sandbox_workspace(ctx),
    }
    if input_file is not None:
        payload["input_file"] = input_file
    from app.services.distributed_lock_service import acquire_sandbox_guard

    async with acquire_sandbox_guard(
        ctx.user_id,
        ctx.conversation_id,
        lease_s=max(30.0, float(timeout_s) + 10.0),
    ):
        await _report(ctx, f"已提交沙箱执行（上限 {timeout_s}s）…")
        try:
            data = await _sandbox_call(
                ctx,
                once_path="/execute",
                stream_path="/execute/stream",
                payload=payload,
                timeout_s=timeout_s,
            )
        except httpx.HTTPError as exc:
            # 沙箱连不上：本地冷却，避免模型后续每轮重试都吃满连接超时。
            _sandbox_cooldown_until = time.monotonic() + SANDBOX_COOLDOWN_S
            logger.warning("agent_tool run_code sandbox_unreachable error=%s", exc)
            raise RuntimeError("代码沙箱服务不可达（连接失败），请勿立即重试") from exc
        result = await _exec_result(ctx, data, timeout_s, "代码")
        if input_file is not None:
            result["input_file"] = input_file["filename"]
        return result


async def _run_shell(
    ctx: ToolContext, command: str, timeout_s: int = 20, background: bool = False
) -> dict[str, Any]:
    """在隔离沙箱执行 shell 命令（bash -lc）；background=true 立即返回 job_id。"""
    settings = get_settings()
    if not settings.sandbox_token:
        raise RuntimeError("代码沙箱未配置（SANDBOX_TOKEN 为空），无法执行命令")
    if background:
        timeout_s = max(30, min(int(timeout_s), 1800))
        from app.services.distributed_lock_service import acquire_sandbox_guard

        guard = acquire_sandbox_guard(
            ctx.user_id,
            ctx.conversation_id,
            lease_s=60.0,
        )
        await guard.__aenter__()
        try:
            await _report(ctx, "已提交后台执行…")
            try:
                data = await _sandbox_once(
                    "/shell/background",
                    {
                        "command": command,
                        "timeout_s": timeout_s,
                        "workspace": _sandbox_workspace(ctx),
                    },
                    timeout_s=15,
                )
            except httpx.HTTPError as exc:
                logger.warning("agent_tool run_shell background error=%s", exc)
                raise RuntimeError("代码沙箱服务不可达（连接失败），请勿立即重试") from exc
            if not data.get("job_id"):
                raise RuntimeError("沙箱未返回 job_id（后台执行不可用）")
        except Exception:
            await guard.__aexit__(None, None, None)
            raise
        job_id = str(data["job_id"])
        _track_background_guard(job_id, guard, timeout_s)
        return {
            "background": True,
            "job_id": job_id,
            "status": "running",
            "note": "命令已在后台执行并持有并发锁；用 job_status(job_id, wait_s=...) 查看输出与产物",
        }
    timeout_s = max(1, min(int(timeout_s), 25))
    from app.services.distributed_lock_service import acquire_sandbox_guard

    async with acquire_sandbox_guard(
        ctx.user_id,
        ctx.conversation_id,
        lease_s=max(30.0, float(timeout_s) + 10.0),
    ):
        await _report(ctx, f"已提交沙箱执行（上限 {timeout_s}s）…")
        try:
            data = await _sandbox_call(
                ctx,
                once_path="/shell",
                stream_path="/shell/stream",
                payload={
                    "command": command,
                    "timeout_s": timeout_s,
                    "workspace": _sandbox_workspace(ctx),
                },
                timeout_s=timeout_s,
            )
        except httpx.HTTPError as exc:
            logger.warning("agent_tool run_shell sandbox_unreachable error=%s", exc)
            raise RuntimeError("代码沙箱服务不可达（连接失败），请勿立即重试") from exc
        return await _exec_result(ctx, data, timeout_s, "命令")


async def _search_web(
    ctx: ToolContext,
    query: str | None = None,
    queries: list[str] | None = None,
    limit: int = 6,
    time_range: str | None = None,
) -> dict[str, Any]:
    """通用网页搜索（SearXNG 自建实例）：时效/公共知识类问题用，支持一次多词。

    与学术工具的分工（2026-11-20）：找论文/学术综述用 search_web_papers；
    用户自己文献里的内容用 search_knowledge；新闻/产品/通用概念/最新动态
    这类公共时效知识用本工具。一次返回标题+摘要+链接，够用就作答。
    """
    terms = merge_query_terms(query, queries, cap=MAX_QUERIES_PER_CALL["search_web"], min_chars=2)
    if not terms:
        return {
            "ok": False,
            "error": "query 不能为空：query 或 queries 至少给一个（至少 2 个字）",
        }
    from app.services.search_service import search_searxng

    per_query = max(3, min(int(limit or 6), 8))
    semaphore = asyncio.Semaphore(3)

    async def _one(index: int, term: str) -> list[dict[str, Any]]:
        async with semaphore:
            if len(terms) > 1:
                await _report(ctx, f"正在搜索网页 {index}/{len(terms)}：{term[:24]}")
            return await search_searxng(term, limit=per_query, time_range=time_range)

    groups = await asyncio.gather(
        *(_one(index, term) for index, term in enumerate(terms, 1)),
        return_exceptions=True,
    )
    rows: list[dict[str, Any]] = []
    seen_urls: set[str] = set()
    for group in groups:
        if isinstance(group, Exception):
            logger.warning(
                "网页搜索某个关键词失败 user=%s error=%s",
                ctx.user_id,
                type(group).__name__,
            )
            continue
        for row in group:
            url = str(row.get("url") or "").strip()
            key = url or str(row.get("title") or "").strip()
            if key and key in seen_urls:
                continue
            if key:
                seen_urls.add(key)
            rows.append(row)
            if len(rows) >= per_query:
                break
        if len(rows) >= per_query:
            break

    if not rows:
        return {
            "ok": False,
            "error": "没有搜到网页结果（SearXNG 无返回）。如实告知用户检索失败，不要反复换词重试。",
            "results": [],
            "queries": terms,
        }
    return {
        "ok": True,
        "count": len(rows),
        "queries": terms,
        "results": [
            {
                "title": str(r.get("title") or "")[:200],
                "url": str(r.get("url") or ""),
                "snippet": str(r.get("snippet") or "")[:400],
            }
            for r in rows
        ],
    }


async def _fetch_web_page(
    ctx: ToolContext, url: str, max_chars: int = 6000
) -> dict[str, Any]:
    """抓取公网网页并提取正文（禁内网/本机地址，正文长度受限）。"""
    import asyncio
    import ipaddress
    import re as _re
    import socket
    from urllib.parse import urljoin, urlparse

    max_chars = max(1000, min(int(max_chars), 12000))

    _tun_fake_ip_net = ipaddress.ip_network("198.18.0.0/15")

    def _is_ip_literal(host: str) -> bool:
        try:
            ipaddress.ip_address(host)
            return True
        except ValueError:
            return False

    def _host_is_public(host: str) -> bool:
        # 拒绝本机/内网主机名；允许公网域名在宿主机 TUN 代理下解析到 198.18.0.0/15 Fake-IP
        raw_host = host.strip().lower().rstrip(".")
        if raw_host in ("localhost", "ip6-localhost") or raw_host.endswith(".local"):
            return False
        literal = _is_ip_literal(raw_host)
        try:
            infos = socket.getaddrinfo(host, None)
        except OSError:
            return False
        for info in infos:
            try:
                ip = ipaddress.ip_address(info[4][0])
            except ValueError:
                return False
            if ip.is_global:
                continue
            # 仅当目标本身是域名（非直接写 IP）且落在 Clash/Mihomo TUN Fake-IP 段时放行
            if not literal and ip.version == 4 and ip in _tun_fake_ip_net:
                continue
            return False
        return True

    def _url_ok(target: str) -> bool:
        parsed = urlparse(target)
        if parsed.scheme not in ("http", "https") or not parsed.hostname:
            return False
        return _host_is_public(parsed.hostname)

    # DNS 解析放到线程里做，但必须限时：个别域名解析会挂很久，
    # 一轮 6-8 个并发抓取时会把默认线程池占满，连带登录等请求一起卡住。
    try:
        host_ok = await asyncio.wait_for(
            asyncio.to_thread(_url_ok, url), timeout=5
        )
    except TimeoutError:
        return {"ok": False, "error": "解析目标域名超时，请换一个来源"}
    if not host_ok:
        return {"ok": False, "error": "只允许抓取公网 http(s) 页面（禁止内网/本机地址）"}

    current = url
    status_code = None
    html = ""
    try:
        async with httpx.AsyncClient(timeout=15, follow_redirects=False) as client:
            for _ in range(4):
                resp = await client.get(
                    current, headers={"User-Agent": "YanShu/1.0 (+research assistant)"}
                )
                status_code = resp.status_code
                if status_code in (301, 302, 303, 307, 308):
                    location = resp.headers.get("location") or ""
                    if not location:
                        break
                    current = urljoin(current, location)
                    if not await asyncio.to_thread(_url_ok, current):
                        return {"ok": False, "error": "重定向到非公网地址，已拒绝"}
                    continue
                html = resp.text
                break
    except httpx.HTTPError as exc:
        return {"ok": False, "error": f"网页抓取失败：{type(exc).__name__}"}

    if not html:
        return {"ok": False, "error": f"页面无内容（HTTP {status_code}）"}

    text = ""
    try:
        import trafilatura

        text = trafilatura.extract(html, include_comments=False, include_tables=True) or ""
    except Exception:
        text = ""
    if not text:
        text = _re.sub(
            r"<script[\s\S]*?</script>|<style[\s\S]*?</style>", " ", html
        )
        text = _re.sub(r"<[^>]+>", " ", text)
        text = _re.sub(r"\s+", " ", text).strip()
    # 质量门槛（2026-11-20 用户实测）：JS 渲染/反爬页面解析出来只有导航碎片
    # 甚至空串，此前仍返回 ok=True → 模型以为拿到了内容、不断换词重抓形成
    # 循环。低于 160 字符视为提取失败，明确告诉模型换来源或如实说明。
    if len(text.strip()) < 160:
        return {
            "ok": False,
            "url": url,
            "final_url": current,
            "status": status_code,
            "error": (
                f"页面正文提取失败（只取到 {len(text.strip())} 字符，通常是 JS 渲染"
                "或反爬页面）。不要重复抓同一页面：换一个来源链接，或基于已有信息作答。"
            ),
        }

    title = ""
    match = _re.search(r"<title[^>]*>([\s\S]*?)</title>", html, _re.I)
    if match:
        title = _re.sub(r"\s+", " ", match.group(1)).strip()[:200]

    truncated = len(text) > max_chars
    return {
        "ok": True,
        "url": url,
        "final_url": current,
        "status": status_code,
        "title": title,
        "content": text[:max_chars],
        "truncated": truncated,
    }


async def _analyze_image(
    ctx: ToolContext,
    document_id: str | None = None,
    artifact_url: str | None = None,
    question: str = "",
) -> dict[str, Any]:
    """多模态看图：优先用对话模型（图片直传），失败回退视觉模型。"""
    import asyncio
    import base64 as _b64
    from pathlib import Path as _Path

    settings = get_settings()
    path: _Path | None = None
    source = ""
    if document_id:
        try:
            doc_uuid = UUID(str(document_id))
        except (ValueError, TypeError):
            return {"ok": False, "error": "document_id 不合法"}
        from sqlalchemy import select as _select

        from app.models.document import Document

        row = await ctx.db.execute(_select(Document).where(Document.id == doc_uuid))
        doc = row.scalar_one_or_none()
        if doc is None or str(doc.user_id) != str(ctx.user_id):
            return {"ok": False, "error": "只能分析自己上传的图片"}
        path = _Path(settings.upload_dir) / doc.file_path
        source = f"document:{document_id}"
    elif artifact_url:
        parts = artifact_url.strip("/").split("/")
        if len(parts) != 5 or parts[0] != "agent" or parts[1] != "artifacts":
            return {"ok": False, "error": "artifact_url 格式不正确"}
        if str(parts[2]) != str(ctx.user_id):
            return {"ok": False, "error": "只能分析本人的产物"}
        if not (SAFE_ARTIFACT_NAME.match(parts[3]) and SAFE_ARTIFACT_NAME.match(parts[4])):
            return {"ok": False, "error": "路径不合法"}
        path = (
            _Path(settings.upload_dir)
            / "sandbox"
            / parts[2]
            / parts[3]
            / parts[4]
        )
        source = "artifact"
    else:
        return {"ok": False, "error": "需要提供 document_id 或 artifact_url"}

    if not path.is_file():
        return {"ok": False, "error": "图片文件不存在（可能尚未解析或已被清理）"}
    suffix = path.suffix.lower()
    mime_map = {".png": "image/png", ".jpg": "image/jpeg", ".jpeg": "image/jpeg"}
    if suffix not in mime_map:
        return {"ok": False, "error": "仅支持 png/jpg/jpeg 图片"}
    raw = path.read_bytes()
    if len(raw) > 6 * 1024 * 1024:
        return {"ok": False, "error": "图片超过 6MB，请压缩后再试"}

    prompt = (question or "描述这张图片的内容；如果是科研图表，说明图表类型、坐标轴/图例与主要结论。").strip()[:1000]
    b64 = _b64.b64encode(raw).decode("ascii")
    payload = {
        "model": settings.llm_model,
        "messages": [
            {
                "role": "user",
                "content": [
                    {"type": "text", "text": prompt},
                    {
                        "type": "image_url",
                        "image_url": {"url": f"data:{mime_map[suffix]};base64,{b64}"},
                    },
                ],
            }
        ],
        "max_tokens": 1600,
        "temperature": 0.2,
    }
    try:
        async with httpx.AsyncClient(timeout=90) as client:
            resp = await client.post(
                f"{settings.llm_base_url}/chat/completions",
                headers={"Authorization": f"Bearer {settings.llm_api_key}"},
                json=payload,
            )
        if resp.status_code == 200:
            content = (resp.json()["choices"][0]["message"].get("content") or "").strip()
            if content:
                return {
                    "ok": True,
                    "description": content[:4000],
                    "model": settings.llm_model,
                    "source": source,
                }
    except Exception:
        logger.warning("chat-model vision failed", exc_info=True)

    # 回退：专用视觉模型（VISION_*，解析管线在用的那个）
    if settings.vision_base_url and settings.vision_api_key:
        from app.services.document_parser import _call_vision_model

        text = await asyncio.to_thread(
            _call_vision_model, raw, mime_map[suffix], prompt, max_tokens=1200
        )
        if text:
            return {
                "ok": True,
                "description": text[:4000],
                "model": settings.vision_model,
                "source": source,
            }
    return {"ok": False, "error": "看图失败：对话模型与视觉模型均未返回内容"}


# ---------------------------------------------------------------------------
# 注册表与执行入口
# ---------------------------------------------------------------------------

async def _export_citation(
    ctx: ToolContext,
    title: str,
    authors: str = "",
    year: int | None = None,
    venue: str = "",
    doi: str = "",
    url: str = "",
) -> dict[str, Any]:
    """把一篇论文的元数据转成 BibTeX 与 GB/T 7714 引用文本（PPT 批次4）。"""
    from app.services.citation_export_service import paper_to_bibtex, paper_to_gbt7714

    paper = {
        "title": title,
        "authors": authors,
        "year": year,
        "venue": venue,
        "doi": doi,
        "url": url,
    }
    return {
        "bibtex": paper_to_bibtex(paper),
        "gbt7714": paper_to_gbt7714(paper),
    }


async def _search_conversation_history(
    ctx: ToolContext,
    keywords: list[str],
    limit: int = 3,
) -> dict[str, Any]:
    """按关键词回查本会话早期消息原文（只读，零向量成本）。

    设计（2026-12-10 混合记忆方案）：记忆卡管「压缩摘要」，本工具管
    「精确原话按需回查」——仅当卡与最近原文不够核对早期数字/代码/报错/
    条款细节时才用。PostgreSQL ILIKE 多关键词 OR 命中、按命中词数打分、
    时间倒序破平局；命中消息连带前后各 1 条展开（上下文完整），去重后
    按原始时间正序返回。严格限定当前会话 + 校验会话归属，防越权。
    """
    words = [str(k).strip() for k in (keywords or []) if str(k).strip()]
    words = list(dict.fromkeys(words))[:6]
    if not words:
        return {"ok": False, "error": "keywords 不能为空（1~6 个搜索词）"}
    if ctx.conversation_id is None:
        return {"ok": False, "error": "当前上下文没有会话 ID（快速问答或非会话路径不可用）"}
    limit = max(1, min(int(limit or 3), 5))

    from app.models.conversation import Conversation
    from app.models.message import Message

    # 会话归属校验：只查本人的会话，防跨用户越权
    conv_row = await ctx.db.execute(
        select(Conversation.id).where(
            Conversation.id == ctx.conversation_id,
            Conversation.user_id == ctx.user_id,
        )
    )
    if conv_row.scalar_one_or_none() is None:
        return {"ok": False, "error": "会话不存在或不属于当前用户"}

    # 命中打分：命中关键词个数（ILIKE OR 全量取回后内存计分，量级=本会话消息数）
    filters = [Message.content.ilike(f"%{w}%") for w in words]
    rows = (
        (
            await ctx.db.execute(
                select(Message.id, Message.role, Message.content, Message.created_at)
                .where(Message.conversation_id == ctx.conversation_id)
                .where(or_(*filters))
                .order_by(Message.created_at.asc(), Message.id.asc())
            )
        )
        .all()
    )
    if not rows:
        return {
            "ok": True,
            "found": 0,
            "groups": [],
            "note": "本会话早期消息未命中这些关键词；可换同义词/编号/具体数字再试一次，"
            "或确认信息是否只在文档里（那应改用 read_document / search_knowledge）。",
        }

    def score(content: str) -> int:
        return sum(1 for w in words if w.lower() in str(content).lower())

    scored = sorted(
        ((score(r.content), i, r) for i, r in enumerate(rows)),
        key=lambda x: (-x[0], -x[1]),  # 命中词数降序，同分取更晚（时间倒序破平局）
    )
    if not scored or scored[0][0] <= 0:
        # SQL 命中但打分全 0（大小写/空白归一边界）：按无命中处理，不返回空组
        return {
            "ok": True,
            "found": 0,
            "groups": [],
            "note": "本会话早期消息未命中这些关键词；可换同义词/编号/具体数字再试一次，"
            "或确认信息是否只在文档里（那应改用 read_document / search_knowledge）。",
        }
    picked_indices: list[int] = []
    for hit_count, row_index, _row in scored:
        if len(picked_indices) >= limit * 3:  # 展开 3 条/组，组间去重后自然收敛
            break
        if hit_count <= 0:
            break
        for offset in (row_index - 1, row_index, row_index + 1):
            if 0 <= offset < len(rows) and offset not in picked_indices:
                picked_indices.append(offset)
        if len({rows[i].id for i in picked_indices}) >= limit:
            break

    # 命中消息时间正序输出；单条保头保尾裁剪（与全局上下文裁剪同一口径）
    ordered = sorted(set(picked_indices))

    def clip(text: str, head: int = 700, tail: int = 300) -> str:
        text = str(text or "")
        if len(text) <= head + tail + 20:
            return text
        return text[:head] + "\n…[中段省略]…\n" + text[-tail:]

    groups = [
        {
            "index": idx,
            "role": str(rows[idx].role),
            "created_at": rows[idx].created_at.isoformat() if rows[idx].created_at else "",
            "content": clip(rows[idx].content),
            "matched_keywords": [w for w in words if w.lower() in str(rows[idx].content).lower()],
        }
        for idx in ordered
    ]
    hit_ids = {rows[i].id for i in ordered if score(rows[i].content) > 0}
    return {
        "ok": True,
        "found": len(groups),
        "keywords_used": words,
        "groups": groups,
        "note": "以上为本会话早期原文（时间正序，含命中消息前后各一条）；"
        "引用早期结论时以此为准，不要凭记忆卡复述具体数值。",
        "hit_message_count": len(hit_ids),
    }


async def _load_tools(ctx: ToolContext, names: list[str]) -> dict[str, Any]:
    """按需展开目录外工具的完整定义：加载后从下一轮起可调用。"""
    requested = [str(name).strip() for name in (names or []) if str(name).strip()]
    if not requested:
        return {"ok": False, "error": "names 不能为空"}

    loaded: list[str] = []
    unknown: list[str] = []
    denied: list[str] = []
    for name in requested:
        if name not in TOOL_REGISTRY:
            unknown.append(name)
            continue
        if ctx.allowed_tools is not None and name not in ctx.allowed_tools:
            denied.append(name)
            continue
        ctx.dynamic_tools.add(name)
        loaded.append(name)

    return {
        "ok": bool(loaded),
        "loaded": loaded,
        "unknown": unknown,
        "denied": denied,
        "note": "已加载的工具从下一轮起可调用；本次运行内常驻，不要重复加载。",
    }


async def _load_skill(ctx: ToolContext, name: str) -> dict[str, Any]:
    """加载技能路由器 + manifest.always_load 核心层（受当前场景域白名单约束）。

    所有技能通用：manifest 里 always_load 声明的核心文件随本次调用一起返回；
    片段/参考材料仍按需用 read_skill_file（支持 paths 批量）读取。
    """
    from pathlib import Path

    from app.services.skill_registry import SKILL_MD_MAX_CHARS, get_skill_registry

    registry = get_skill_registry()
    requested = (name or "").strip()
    resolved_name = registry.resolve_alias(requested) or requested

    allowed_skills = getattr(ctx, "allowed_skills", None)
    local_skill_paths = getattr(ctx, "local_skill_paths", None) or {}

    # 域隔离边界：当场景声明了 allowed_skills，禁止跨域加载其他场景的专属技能
    if allowed_skills is not None and resolved_name not in allowed_skills:
        if requested not in allowed_skills:
            return {
                "found": False,
                "skill": requested,
                "installed_skills": sorted(allowed_skills),
                "error": f"技能 {requested} 不在当前场景的允许域内",
                "hint": (
                    "当前场景仅可加载本场景专属域与通用底层技能（见 installed_skills），"
                    "请勿跨场景调用其他领域的专用技能。"
                ),
            }
        resolved_name = requested

    # 场景本地技能（如 learning_tutor/skills/*.md）
    local_path_str = local_skill_paths.get(resolved_name)
    if local_path_str:
        local_path = Path(local_path_str)
        if local_path.is_file():
            content = local_path.read_text(encoding="utf-8", errors="ignore")
            if len(content) > SKILL_MD_MAX_CHARS:
                content = content[:SKILL_MD_MAX_CHARS] + "\n...[截断]"
            return {
                "found": True,
                "skill": resolved_name,
                "content": content,
                "core_files": [],
                "files": [],
            }

    loaded = registry.load_with_core(resolved_name)
    if not loaded.get("found"):
        # 未找到引导（2026-11-22）：点名未安装技能时别静默换内置——
        # 给模型已装清单与正确路径（上网搜方法论 / 明说未装让用户选）
        allowed_list = (
            sorted(allowed_skills)
            if allowed_skills is not None
            else [c["name"] for c in registry.catalog()]
        )
        loaded["installed_skills"] = allowed_list
        loaded["hint"] = (
            f"技能 {requested} 未安装。可选路径：① 若它可能公开存在（社区技能/开源方法论），"
            "先用 search_web 搜『技能名 + 方法论/使用说明』，找到就按其执行并在开头声明来源；"
            "② 确实找不到时明确告知用户未安装，并给选择（用内置相似技能须声明 / 换方式），"
            "不要静默替换。已安装技能：见 installed_skills。"
        )
        return loaded

    parts = [loaded.get("adaptation", ""), loaded.get("content", "")]
    core = loaded.get("core") or []
    if core:
        parts.append("=== 核心方法论（manifest.always_load，已随本次加载返回）===")
        for item in core:
            parts.append(f"--- {item['path']} ---\n{item['content']}")
    if loaded.get("missing"):
        parts.append(
            "未随本次加载（缺失或超长，需要时用 read_skill_file 补读）："
            + "、".join(loaded["missing"])
        )

    return {
        "found": True,
        "skill": resolved_name,
        "content": "\n\n".join(part for part in parts if part),
        "core_files": [item["path"] for item in core],
        "files": loaded.get("files", []),
    }


async def _read_skill_file(
    ctx: ToolContext,
    name: str,
    path: str = "",
    paths: list[str] | None = None,
) -> dict[str, Any]:
    """读技能目录内的分片文件（渐进加载，受当前场景域白名单约束）。"""
    from app.services.skill_registry import get_skill_registry

    registry = get_skill_registry()
    requested = (name or "").strip()
    resolved_name = registry.resolve_alias(requested) or requested
    allowed_skills = getattr(ctx, "allowed_skills", None)
    if allowed_skills is not None and resolved_name not in allowed_skills:
        return {
            "found": False,
            "error": f"技能 {requested} 不在当前场景的允许域内",
        }
    targets = [item for item in (paths or []) if item]
    if path:
        targets.insert(0, path)
    if not targets:
        return {"found": False, "error": "path 或 paths 不能为空"}
    if len(targets) == 1:
        return registry.read_file(resolved_name, targets[0])

    merged: list[dict[str, Any]] = []
    for item in targets:
        result = registry.read_file(resolved_name, item)
        if result.get("found"):
            merged.append(
                {
                    "path": item,
                    "content": result.get("content", ""),
                    "truncated": result.get("truncated", False),
                }
            )
        else:
            merged.append({"path": item, "error": result.get("error", "读取失败")})
    return {"found": True, "skill": resolved_name, "files": merged, "count": len(merged)}



async def _spawn_subagent(
    ctx: ToolContext, task: str, title: str = ""
) -> dict[str, Any]:
    """派一个子智能体独立执行子任务（独立会话/独立预算/只读工具）。

    与主智能体同轮的其他 spawn_subagent 调用会并行执行（agent_loop 已按
    "每个工具独立数据库连接"调度）。子智能体不写库、不弹确认，所以互不冲突；
    写操作与沙箱执行仍留在主智能体。
    """
    from app.services.runtime.adapter import run_chat_agent_v2  # 延迟导入：避免循环依赖
    from app.services.runtime.store import InMemoryCheckpointStore

    task = str(task or "").strip()[:4000]
    if len(task) < 10:
        return {
            "ok": False,
            "error": "子任务描述太短：请写清目标、范围和期望产出（至少 10 字）",
        }
    label = str(title or "").strip()[:40] or task[:40]

    state = ctx.subagent_state if isinstance(ctx.subagent_state, dict) else {}
    ctx.subagent_state = state
    state.setdefault("active", 0)
    state.setdefault("spawned", 0)
    state.setdefault("tokens_used", 0)
    if state["active"] >= SUBAGENT_MAX_PARALLEL:
        return {
            "ok": False,
            "error": f"并行子智能体已达上限（{SUBAGENT_MAX_PARALLEL} 个），请等已有子任务完成后再派",
        }
    if state["spawned"] >= SUBAGENT_MAX_TOTAL:
        return {
            "ok": False,
            "error": f"本次任务子智能体总数已达上限（{SUBAGENT_MAX_TOTAL} 个），剩余工作请自己做",
        }
    if (
        SUBAGENT_TOKEN_BUDGET_TOTAL > 0
        and state["tokens_used"] >= SUBAGENT_TOKEN_BUDGET_TOTAL
    ):
        return {
            "ok": False,
            "error": "子智能体总 Token 预算已用完，请主智能体自行完成剩余工作",
        }

    state["active"] += 1
    state["spawned"] += 1
    started = time.perf_counter()
    child_row: dict[str, Any] = {
        "title": label,
        "status": "running",
        "steps": 0,
        "tool": "",
        "ms": 0,
    }

    async def _push_child() -> None:
        cb = getattr(ctx, "nested", None)
        if cb is None:
            return
        try:
            await cb([dict(child_row)])
        except Exception:  # noqa: BLE001 —— 展示失败不影响子任务
            logger.debug("subagent nested callback failed", exc_info=True)

    async def _on_child_step(steps: list[dict[str, Any]]) -> None:
        child_row["steps"] = len(steps)
        child_row["tool"] = str(steps[-1].get("tool") or "") if steps else ""
        child_row["ms"] = int((time.perf_counter() - started) * 1000)
        await _push_child()

    child_db = AsyncSessionLocal()
    try:
        child_ctx = ToolContext(
            db=child_db,
            user_id=ctx.user_id,
            research_direction=ctx.research_direction,
            document_ids=ctx.document_ids,
            allowed_tools=set(SUBAGENT_TOOLS),
        )
        result = await run_chat_agent_v2(
            child_ctx,
            system_prompt=SUBAGENT_SYSTEM_PROMPT,
            user_message=task,
            tool_names=list(SUBAGENT_TOOLS),
            max_rounds=SUBAGENT_MAX_ROUNDS,
            total_budget_s=SUBAGENT_BUDGET_S,
            total_token_budget=SUBAGENT_TOKEN_BUDGET_EACH,
            on_step=lambda steps: _on_child_step(steps),
            store=InMemoryCheckpointStore(),
        )
    except Exception as exc:  # noqa: BLE001 —— 子任务失败不拖垮主任务
        child_row["status"] = "failed"
        child_row["ms"] = int((time.perf_counter() - started) * 1000)
        await _push_child()
        logger.warning(
            "subagent failed user=%s title=%s error=%s", ctx.user_id, label, exc
        )
        raise RuntimeError(
            f"子智能体执行失败（{type(exc).__name__}）："
            f"{_friendly_error(exc, SUBAGENT_BUDGET_S)}"
        ) from exc
    finally:
        with contextlib.suppress(Exception):
            await child_db.close()
        state["active"] = max(0, int(state.get("active") or 0) - 1)

    used_tokens = int(result.usage.get("prompt_tokens", 0)) + int(
        result.usage.get("completion_tokens", 0)
    )
    state["tokens_used"] = int(state.get("tokens_used") or 0) + used_tokens
    summary = (result.final_text or "").strip()
    child_row["status"] = "ok" if summary else "failed"
    child_row["ms"] = int((time.perf_counter() - started) * 1000)
    child_row["steps"] = len(result.steps)
    await _push_child()
    logger.info(
        "subagent done user=%s title=%s rounds=%d steps=%d tokens=%d stopped=%s",
        ctx.user_id,
        label,
        result.rounds_used,
        len(result.steps),
        used_tokens,
        result.stopped_reason,
    )

    artifacts: list[dict[str, Any]] = []
    for item in result.tool_results:
        if str(item.get("tool") or "") not in ("run_code", "run_shell"):
            continue
        payload = item.get("result")
        if isinstance(payload, dict):
            artifacts.extend(payload.get("artifacts") or [])
    return {
        "title": label,
        "summary": summary[:3000] or "（子任务没有给出结论，请在最终回答里自行补足）",
        "steps": [
            {
                "tool": step.get("tool"),
                "status": step.get("status"),
                "ms": step.get("elapsed_ms"),
            }
            for step in result.steps[-8:]
        ],
        "rounds": result.rounds_used,
        "stopped_reason": result.stopped_reason,
        "used_tokens": used_tokens,
        # 子智能体的检索台账回传父级（P2）：父循环据此避免重复搜同样的关键词。
        # 只回关键词清单，不回原始结果，避免把子任务上下文塞进父上下文。
        "searched_queries": list(
            (result.turn_state or {}).get("searched_queries") or []
        )[:12],
        "artifacts": artifacts[:5],
    }


async def _render_preview(
    ctx: ToolContext, filename: str, width: int = 1280
) -> dict[str, Any]:
    """真实渲染文档每一页为 PNG，供模型"看图"自检版式（2026-11-19）。

    生成 PPT 后调用：沙箱 soffice 把文件转成逐页图片，返回每页的图片 URL；
    接着用 analyze_image 逐页检查文字溢出/重叠/遮挡/留白，发现问题改脚本
    重新生成——不再盲写版式。预览图不登记为产物（只作检查素材）。
    """
    settings = get_settings()
    if not settings.sandbox_token:
        return {"ok": False, "error": "代码沙箱未配置，无法渲染"}
    workspace = _sandbox_workspace(ctx)
    if not workspace:
        return {"ok": False, "error": "仅会话工作区（聊天工作模式）支持渲染"}
    try:
        data = await _sandbox_once(
            "/render",
            {
                "workspace": workspace,
                "filename": filename,
                "width": max(640, min(int(width), 1600)),
            },
            timeout_s=150,
        )
    except httpx.HTTPError as exc:
        logger.warning("agent_tool render_preview error=%s", exc)
        return {"ok": False, "error": "渲染服务不可达（沙箱未启动或镜像未更新）"}
    if not data.get("ok"):
        return {"ok": False, "error": str(data.get("error") or "渲染失败")}

    run_id = uuid.uuid4().hex[:12]
    run_dir = Path(settings.upload_dir) / "sandbox" / str(ctx.user_id) / run_id
    run_dir.mkdir(parents=True, exist_ok=True)
    pages: list[dict[str, Any]] = []
    for item in data.get("pages") or []:
        page_no = int(item.get("page") or 0)
        if page_no <= 0:
            continue
        raw = base64.b64decode(item.get("png_b64") or "")
        if not raw:
            continue
        name = f"preview-p{page_no}.png"
        (run_dir / name).write_bytes(raw)
        pages.append(
            {
                "page": page_no,
                "url": f"/agent/artifacts/{ctx.user_id}/{run_id}/{name}",
            }
        )
    if not pages:
        return {"ok": False, "error": "渲染结果为空"}
    return {
        "ok": True,
        "total_pages": len(pages),
        "pages": pages,
        "note": (
            "用 analyze_image(artifact_url=<每页 url>, question='检查版式：文字溢出边界/"
            "重叠遮挡/留白失衡/配色对比/字号是否过小') 逐页检查；发现问题改脚本重新"
            "生成，再渲染确认一次。交付前必须看过每一页。"
        ),
    }


TOOL_REGISTRY: dict[str, ToolSpec] = build_tool_registry(
    {
        "search_knowledge": _search_knowledge,
        "search_web_papers": _search_web_papers,
        "save_note": _save_note,
        "list_documents": _list_documents,
        "search_web": _search_web,
        "read_document": _read_document,
        "run_code": _run_code,
        "run_shell": _run_shell,
        "fetch_web_page": _fetch_web_page,
        "analyze_image": _analyze_image,
        "export_citation": _export_citation,
        "read_artifact": _read_artifact,
        "render_preview": _render_preview,
        "list_artifacts": _list_artifacts,
        "job_status": _job_status,
        "move_documents": _move_documents,
        "save_to_library": _save_to_library,
        "ask_user": _ask_user,
        "spawn_subagent": _spawn_subagent,
        "load_tools": _load_tools,
        "search_conversation_history": _search_conversation_history,
        "load_skill": _load_skill,
        "read_skill_file": _read_skill_file,
    },
    tool_spec_cls=ToolSpec,
    catalog_text=tool_catalog_text(),
    run_code_timeout=RUN_CODE_TOOL_TIMEOUT,
    subagent_budget_s=SUBAGENT_BUDGET_S,
)


def _register_manage_tool() -> None:
    """把 AI 对话式工具管理注册进注册表（延迟到字典定义之后，规避循环引用）。"""
    try:
        from app.services.custom_tool_service import manage_tool_spec

        TOOL_REGISTRY["manage_custom_tool"] = manage_tool_spec()
    except Exception:  # noqa: BLE001 —— 注册失败不影响其余工具
        logger.warning("manage_custom_tool 注册失败", exc_info=True)


_register_manage_tool()


def get_tool(name: str) -> ToolSpec | None:
    return TOOL_REGISTRY.get(name)


def to_openai_tools() -> list[dict[str, Any]]:
    """导出为 OpenAI function calling 的 tools 数组格式。"""
    return [
        {
            "type": "function",
            "function": {
                "name": spec.name,
                "description": spec.description,
                "parameters": spec.parameters,
            },
        }
        for spec in TOOL_REGISTRY.values()
    ]


def _friendly_error(exc: Exception, timeout: float) -> str:
    """把异常折叠成模型可读、可决策的错误文案（保留类型名便于排查）。"""
    if isinstance(exc, TimeoutError):
        return f"工具执行超时（上限 {timeout:.0f}s），多为上游暂时拥挤，可稍后重试一次或改用其他工具"
    if isinstance(exc, httpx.ConnectError):
        return "无法连接目标服务（网络不可达），该工具暂时不可用，请改用其他工具"
    if isinstance(exc, httpx.TimeoutException):
        return "上游服务响应超时，可稍后重试一次或改用其他工具"
    if isinstance(exc, ValueError):
        return f"参数无效：{exc}"
    return f"{type(exc).__name__}: {exc}"


def _is_transient(exc: Exception) -> bool:
    return isinstance(exc, (TimeoutError, httpx.TimeoutException, httpx.ConnectError))


async def execute_tool(
    name: str, arguments: dict[str, Any] | None, ctx: ToolContext
) -> dict[str, Any]:
    """按注册表执行一个工具，永不抛出：所有失败折叠为 ok=False 的结构化结果。

    幂等（只读）工具遇到瞬时失败（超时/网络抖动）会在工具层快速重试一次，
    不消耗 agent 的轮数预算；有副作用的工具绝不自动重试。
    """
    spec = get_tool(name)
    if spec is None:
        return {"tool": name, "ok": False, "error": f"unknown tool: {name}"}

    args = dict(arguments or {})
    missing = [key for key in spec.required if not args.get(key)]
    if missing:
        return {
            "tool": name,
            "ok": False,
            "error": f"missing required argument(s): {', '.join(missing)}",
        }

    started = time.perf_counter()
    attempts = 2 if spec.idempotent else 1
    for attempt in range(1, attempts + 1):
        try:
            if spec.pass_args_as_dict:
                result = await asyncio.wait_for(
                    spec.handler(ctx, args), timeout=spec.timeout
                )
            else:
                result = await asyncio.wait_for(
                    spec.handler(ctx, **args), timeout=spec.timeout
                )
            elapsed = (time.perf_counter() - started) * 1000
            logger.info(
                "agent_tool name=%s user=%s status=ok elapsed_ms=%.0f%s",
                name,
                ctx.user_id,
                elapsed,
                " (retried)" if attempt > 1 else "",
            )
            return {"tool": name, "ok": True, "result": result}
        except Exception as exc:  # noqa: BLE001 —— 工具层必须把异常折叠为可展示错误
            if attempt < attempts and _is_transient(exc):
                logger.info(
                    "agent_tool name=%s user=%s status=transient attempt=%d error=%s",
                    name,
                    ctx.user_id,
                    attempt,
                    exc,
                )
                await asyncio.sleep(TRANSIENT_RETRY_BACKOFF_S)
                continue
            logger.warning(
                "agent_tool name=%s user=%s status=error error=%s",
                name,
                ctx.user_id,
                exc,
            )
            return {"tool": name, "ok": False, "error": _friendly_error(exc, spec.timeout)}
