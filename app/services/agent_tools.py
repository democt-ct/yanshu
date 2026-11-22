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
import re
import time
import uuid
from collections.abc import Awaitable, Callable
from dataclasses import dataclass, field
from pathlib import Path
from typing import Any
from uuid import UUID

import httpx
from sqlalchemy.ext.asyncio import AsyncSession

from app.config import get_settings
from app.database import AsyncSessionLocal
from app.models.note import Note
from app.services import kg_service
from app.services.document_service import list_documents
from app.services.external_auth_service import SOURCE_XMOL, load_storage_state
from app.services.rag_service import retrieve_context, retrieve_full_document
from app.services.search_service import search_academic

logger = logging.getLogger(__name__)

# 单条文本字段的输出截断，避免把整段 chunk 塞进模型上下文。
MAX_TEXT_CHARS = 800
MAX_ABSTRACT_CHARS = 300
DEFAULT_TOOL_TIMEOUT = 45.0

# run_code：沙箱外层超时略高于沙箱内超时上限（30s），留传输余量
RUN_CODE_TOOL_TIMEOUT = 60.0
MAX_CODE_CHARS = 60000
# 产物文件名安全规则：允许 Unicode 字母数字（模型给中文产物起名是常态），
# 拒绝路径分隔符/Windows 非法字符/控制字符。2026-11-19 前只认 ASCII，
# 中文名产物（如"目标检测技术综述.pptx"）在登记入口被静默丢弃，
# 消息里永远不出现下载卡——用户实测 PPT 任务暴露。
SAFE_ARTIFACT_NAME = re.compile(r"^[\w.\-()（）\[\]【】 ]{1,150}$", re.UNICODE)
# run_id（登记 URL 中的目录段）：系统生成的 12 位 hex，不放宽
RUN_ID_RE = re.compile(r"^[0-9a-f]{12}$")


def is_safe_artifact_filename(name: str) -> bool:
    """产物文件名安全判定（登记/下载共用）：允许中文等 Unicode 文件名。

    首字符必须是字母数字（挡住纯标点/空格开头），".." 路径穿越显式拒绝。
    """
    return (
        bool(name)
        and bool(SAFE_ARTIFACT_NAME.match(name))
        and name[0].isalnum()
        and ".." not in name
    )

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
_doc_cache: dict[tuple[str, int], tuple[float, dict[str, Any]]] = {}

# ---------------------------------------------------------------------------
# 聊天 Agent（PLAN 模块 C）：系统提示词 + 工具白名单
# ---------------------------------------------------------------------------

# 与评测 /agent/run 共用的系统提示词（原 routers/agent.py 定义，迁移到工具层统一维护）
AGENT_SYSTEM_PROMPT = (
    "你是实验室知识管理系统的文献研究助手。可调用工具检索本地知识库、"
    "联网搜索学术论文、精读库内文献全文、做计算和保存笔记。\n"
    "工作原则：先检索再回答；证据不足就说明不足，不要编造；引用来源；"
    "涉及具体文献细节（方法/实验/数据）时优先精读原文而不是只看摘要。\n"
    "任务有总时长与 Token 预算：预算见底会被要求直接作答，请高效推进、"
    "不要重复调用相同工具；用户随时可以手动停止任务。"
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
    "先用 load_skill 加载对应技能（工具说明里有完整清单与触发时机），按技能方法论执行；"
    "技能是经过打磨的专家工作流，优先于你自己拟的草稿方案——不要凭记忆套固定页数、"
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
    "spawn_subagent",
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
    "spawn_subagent",
]

# 子智能体（ZCode 式派活，2026-11-19）：只读工具 + 各自独立会话，天然无冲突。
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


def _clip(text: Any, limit: int) -> str:
    value = str(text or "").strip()
    return value if len(value) <= limit else value[:limit] + "…"


def summarize_item(item: Any) -> dict[str, Any]:
    """把 DocumentChunk / WikiPage 序列化为紧凑 dict。"""
    module = type(item).__module__
    name = type(item).__name__
    if name == "DocumentChunk" or "document_chunk" in module:
        meta = getattr(item, "chunk_metadata", None) or {}
        payload = {
            "type": "chunk",
            "document_id": str(getattr(item, "document_id", "") or ""),
            "doc_title": _clip(meta.get("doc_title"), 200) or "(untitled)",
            "chunk_index": getattr(item, "chunk_index", None),
            "content": _clip(getattr(item, "content", ""), MAX_TEXT_CHARS),
        }
        # 向量通道附带的相关性（retrieve_chunks 挂在对象上，关键词通道没有）：
        # 引用构造按它过滤弱相关命中，模型也能据此判断"这条到底值不值得信"
        similarity = getattr(item, "similarity", None)
        if similarity is not None:
            with contextlib.suppress(TypeError, ValueError):
                payload["score"] = round(float(similarity), 3)
        return payload
    if name == "WikiPage" or "wiki_page" in module:
        return {
            "type": "wiki",
            "title": getattr(item, "title", ""),
            "slug": getattr(item, "slug", ""),
            "content": _clip(getattr(item, "content", ""), MAX_TEXT_CHARS),
        }
    return {"type": "unknown", "summary": _clip(item, MAX_TEXT_CHARS)}


def summarize_paper(paper: dict[str, Any]) -> dict[str, Any]:
    """把学术搜索结果精简为标题/年份/来源/摘要/链接（带分区与影响因子）。"""
    return {
        "title": _clip(paper.get("title"), 200),
        "year": paper.get("year"),
        "venue": paper.get("venue") or paper.get("source"),
        "cas_zone": paper.get("cas_zone"),
        "jcr_quartile": paper.get("jcr_quartile"),
        "impact_factor": paper.get("impact_factor"),
        "abstract": _clip(paper.get("abstract"), MAX_ABSTRACT_CHARS),
        "url": paper.get("url"),
    }


# ---------------------------------------------------------------------------
# 工具实现
# ---------------------------------------------------------------------------


# ---------------------------------------------------------------------------
# 多 query 检索（P0-2）
# ---------------------------------------------------------------------------
# 一次工具调用可以带多条检索词：「换 7 个说法搜 7 次」是循环的主因，而 DSH 的
# web_search 就是 queries 数组（去重 → 并发 → 轮询合并 → 按上限截断）。三个
# 检索工具按同样的形状改造：同一批词只执行一次、结果合并去重、条数按工具的
# limit 截断，模型不需要靠多轮试错来"凑"结果。
MAX_QUERIES_PER_CALL: dict[str, int] = {
    "search_knowledge": 5,
    "search_web_papers": 3,
    "search_web": 5,
}


def merge_query_terms(
    query: Any, queries: Any, *, cap: int, min_chars: int = 1
) -> list[str]:
    """把 `query` / `queries` 合成去重后的检索词（保序、单条≤500 字）。

    完全相同的词（忽略大小写与首尾空白）只保留第一次出现；短于 min_chars 的
    词丢弃（网页搜索要求 ≥2 字，本地/学术检索保留 1 字以兼容既有行为）。
    上限由工具自己声明。
    """
    raw: list[str] = []
    if isinstance(queries, (list, tuple)):
        raw.extend(str(item) for item in queries)
    if query:
        raw.append(str(query))
    merged: list[str] = []
    seen: set[str] = set()
    for item in raw:
        text = item.strip()[:500]
        key = text.casefold()
        if not text or len(text) < min_chars or key in seen:
            continue
        seen.add(key)
        merged.append(text)
    return merged[:cap]


def round_robin_merge(
    groups: list[list[Any]], *, limit: int, key_fn: Callable[[Any], str]
) -> list[Any]:
    """按轮询合并多组结果（各来源第一条优先，再第二轮），按 key 去重。

    轮询而非拼接：多关键词检索时每个词都该有机会进前几条，否则第一个词就把
    名额占满，等于没搜其他词。
    """
    merged: list[Any] = []
    seen: set[str] = set()
    index = 0
    while len(merged) < limit and any(index < len(group) for group in groups):
        for group in groups:
            if index >= len(group):
                continue
            item = group[index]
            key = key_fn(item)
            if key and key in seen:
                continue
            if key:
                seen.add(key)
            merged.append(item)
            if len(merged) >= limit:
                break
        index += 1
    return merged


def item_identity(item: Any) -> str:
    """本地检索结果的去重键：chunk 用「文献 id + 块号」，wiki 用 slug。"""
    module = type(item).__module__
    name = type(item).__name__
    if name == "DocumentChunk" or "document_chunk" in module:
        return f"chunk:{getattr(item, 'document_id', '')}:{getattr(item, 'chunk_index', '')}"
    if name == "WikiPage" or "wiki_page" in module:
        return f"wiki:{getattr(item, 'slug', '') or getattr(item, 'title', '')}"
    return f"other:{str(item)[:80]}"


def paper_identity(paper: dict[str, Any]) -> str:
    """学术结果的去重键：DOI / URL / 标题三选一（小写）。"""
    for key in ("doi", "url", "title"):
        value = str(paper.get(key) or "").strip().lower()
        if value:
            return f"{key}:{value}"
    return ""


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

    return {
        "query": terms[0],
        "queries": terms,
        "matches": [summarize_item(item) for item in merged[:top_k]],
        "web_paper_count": web_paper_count,
    }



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


async def _read_document(
    ctx: ToolContext,
    document_id: str,
    max_chars: int = 10000,
) -> dict[str, Any]:
    """精读一篇本地文献：重解析原文件返回全文（含章节结构）。

    向量检索只给得到零散分块，精读要看到完整的方法/实验章节——这是
    "检索 → 精读 → 综合"多步任务的关键一环。解析结果进程内缓存 10 分钟，
    同一篇短时间重复精读不再重复解析。
    """
    try:
        doc_uuid = UUID(str(document_id).strip())
    except ValueError as exc:
        raise ValueError(
            "document_id 格式无效（应为 UUID，可先用 list_documents / search_knowledge 获取）"
        ) from exc
    max_chars = max(2000, min(int(max_chars), 12000))
    now = time.monotonic()
    cache_key = (str(doc_uuid), max_chars)
    cached = _doc_cache.get(cache_key)
    if cached and now - cached[0] < _DOC_CACHE_TTL_S:
        return dict(cached[1])
    await _report(ctx, "正在解析文档全文…")
    formatted, title = await retrieve_full_document(
        ctx.db, [doc_uuid], ctx.user_id, max_chars=max_chars
    )
    if formatted is None:
        return {
            "found": False,
            "error": "未找到该文献（可能不属于你、尚未完成解析或文件已移除）",
        }
    payload = {
        "found": True,
        "document_id": str(doc_uuid),
        "title": title,
        "full_text": formatted,
        "chars": len(formatted),
        # retrieve_full_document 超预算时会带"[全文已截断]"标记；此处再显式
        # 告知模型，避免把截断全文当成完整证据。
        "truncated": len(formatted) >= max_chars - 64,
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


def _parse_pptx_layout(zf: Any, slide_names: list[str], max_pages: int) -> list[dict[str, Any]]:
    """解析每页形状布局（批次D，2026-11-20）：近似版式预览的数据源。

    零依赖：ElementTree 读 slide XML，位置从 xfrm（EMU）归一化为页面百分比。
    分类：text（有文字的形状）/ image（图片）/ table / chart（graphicFrame）/
    shape（无文字色块，提取填充色）。供前端 CSS 重排"页面长相"。
    """
    import xml.etree.ElementTree as ET

    ns_a = "{http://schemas.openxmlformats.org/drawingml/2006/main}"
    ns_p = "{http://schemas.openxmlformats.org/presentationml/2006/main}"

    # 幻灯片画布尺寸（EMU）：presentation.xml sldSz
    cx, cy = 12192000.0, 6858000.0  # 默认 16:9
    try:
        pres = ET.fromstring(zf.read("ppt/presentation.xml"))
        sld_sz = pres.find(f"{ns_p}sldSz")
        if sld_sz is not None:
            cx = float(sld_sz.get("cx") or cx)
            cy = float(sld_sz.get("cy") or cy)
    except Exception:  # noqa: BLE001 —— 尺寸读不到用默认
        pass

    def _pct(v: float, total: float) -> float:
        return round(v / total * 100.0, 1) if total else 0.0

    def _first_color(el: Any) -> str:
        for node in el.iter():
            if node.tag.endswith("}srgbClr"):
                val = node.get("val") or ""
                if val:
                    return f"#{val}"
        return ""

    layouts: list[dict[str, Any]] = []
    for name in slide_names[:max_pages]:
        blocks: list[dict[str, Any]] = []
        try:
            root = ET.fromstring(zf.read(name))
        except Exception:  # noqa: BLE001 —— 坏页跳过
            layouts.append({"page": len(layouts) + 1, "blocks": []})
            continue
        sp_tree = root.find(f"{ns_p}cSld/{ns_p}spTree")
        if sp_tree is None:
            layouts.append({"page": len(layouts) + 1, "blocks": []})
            continue
        for shape in list(sp_tree):
            tag = shape.tag.rsplit("}", 1)[-1]
            kind = None
            if tag == "sp":
                texts = [t.text.strip() for t in shape.iter(f"{ns_a}t") if t.text and t.text.strip()]
                kind = "text" if texts else "shape"
            elif tag == "pic":
                kind = "image"
            elif tag == "graphicFrame":
                gd = shape.find(f".//{ns_a}graphicData")
                uri = gd.get("uri") if gd is not None else ""
                kind = "chart" if "chart" in uri else "table"
            else:
                continue  # 组合形状/连接线等不入近似版式
            # graphicFrame 的 xfrm 在 p 命名空间；sp/pic 在 a 命名空间
            xfrm = shape.find(f".//{ns_p}xfrm") if tag == "graphicFrame" else shape.find(f".//{ns_a}xfrm")
            off = xfrm.find(f"{ns_a}off") if xfrm is not None else None
            ext = xfrm.find(f"{ns_a}ext") if xfrm is not None else None
            if off is None or ext is None:
                continue
            x = _pct(float(off.get("x") or 0), cx)
            y = _pct(float(off.get("y") or 0), cy)
            w = _pct(float(ext.get("cx") or 0), cx)
            h = _pct(float(ext.get("cy") or 0), cy)
            if w <= 0 or h <= 0 or w > 105 or h > 105:
                continue  # 离屏/无效形状不画
            block: dict[str, Any] = {"t": kind, "x": x, "y": y, "w": w, "h": h}
            if kind == "text":
                texts = [t.text.strip() for t in shape.iter(f"{ns_a}t") if t.text and t.text.strip()]
                block["text"] = " ".join(texts)[:60]
            if kind in ("text", "shape"):
                # 填充色对标题条/色块都有意义（前端重排用它着色）
                color = _first_color(shape.find(f"{ns_p}spPr") or shape)
                if color:
                    block["color"] = color
            blocks.append(block)
        layouts.append({"page": len(layouts) + 1, "blocks": blocks})
    return layouts


def extract_artifact_structure(path: Path, max_pages: int = 20) -> dict[str, Any]:
    """产物结构解析（预览面板/read_artifact 共用；零新依赖：pptx 即 zip+xml）。

    批次D（2026-11-20）：新增 layout（每页形状的百分比布局），供前端重排
    近似版式——比纯文字列表更接近页面真实长相。
    """
    suffix = path.suffix.lower()
    if suffix == ".pptx":
        import re as _re2
        import zipfile

        pages: list[dict[str, Any]] = []
        total = 0
        layout: list[dict[str, Any]] = []
        with zipfile.ZipFile(path) as zf:
            slide_names = [
                n for n in zf.namelist() if _re2.fullmatch(r"ppt/slides/slide\d+\.xml", n)
            ]
            total = len(slide_names)
            slide_names.sort(key=lambda n: int(_re2.search(r"(\d+)", n).group(1)))
            layout = _parse_pptx_layout(zf, slide_names, max_pages)
            for name in slide_names[:max_pages]:
                xml = zf.read(name).decode("utf-8", "ignore")
                texts = [t.strip() for t in _re2.findall(r"<a:t>([^<]*)</a:t>", xml) if t.strip()]
                pages.append(
                    {
                        "page": len(pages) + 1,
                        "title": texts[0] if texts else "(空页)",
                        "texts": texts[1:8],
                    }
                )
        return {
            "filename": path.name,
            "type": "pptx",
            "total_pages": total,
            "pages": pages,
            "layout": layout,
        }
    # 文本类产物：前 4000 字符预览
    text = path.read_text(encoding="utf-8", errors="ignore")[:4000]
    return {"filename": path.name, "type": suffix.lstrip("."), "preview": text}


async def _read_artifact(ctx: ToolContext, url: str) -> dict[str, Any]:
    """读回本人某次产物的结构（修改产物前先读旧版，PLAN 回路批次1）。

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


async def _run_code(ctx: ToolContext, code: str, timeout_s: int = 20) -> dict[str, Any]:
    """在隔离沙箱中执行 Python 代码（断网、限额、即弃；输出边跑边回传）。"""
    global _sandbox_cooldown_until
    settings = get_settings()
    if not settings.sandbox_token:
        raise RuntimeError("代码沙箱未配置（SANDBOX_TOKEN 为空），无法执行代码")
    if time.monotonic() < _sandbox_cooldown_until:
        raise RuntimeError("代码沙箱暂时不可用（近期连接失败），请稍后再试或改用其他工具")
    timeout_s = max(1, min(int(timeout_s), 30))
    await _report(ctx, f"已提交沙箱执行（上限 {timeout_s}s）…")
    try:
        data = await _sandbox_call(
            ctx,
            once_path="/execute",
            stream_path="/execute/stream",
            payload={
                "code": code,
                "timeout_s": timeout_s,
                "workspace": _sandbox_workspace(ctx),
            },
            timeout_s=timeout_s,
        )
    except httpx.HTTPError as exc:
        # 沙箱连不上：本地冷却，避免模型后续每轮重试都吃满连接超时。
        _sandbox_cooldown_until = time.monotonic() + SANDBOX_COOLDOWN_S
        logger.warning("agent_tool run_code sandbox_unreachable error=%s", exc)
        raise RuntimeError("代码沙箱服务不可达（连接失败），请勿立即重试") from exc
    return await _exec_result(ctx, data, timeout_s, "代码")


async def _run_shell(
    ctx: ToolContext, command: str, timeout_s: int = 20, background: bool = False
) -> dict[str, Any]:
    """在隔离沙箱执行 shell 命令（bash -lc）；background=true 立即返回 job_id。"""
    settings = get_settings()
    if not settings.sandbox_token:
        raise RuntimeError("代码沙箱未配置（SANDBOX_TOKEN 为空），无法执行命令")
    if background:
        await _report(ctx, "已提交后台执行…")
        try:
            data = await _sandbox_once(
                "/shell/background",
                {
                    "command": command,
                    "timeout_s": max(30, min(int(timeout_s), 1800)),
                    "workspace": _sandbox_workspace(ctx),
                },
                timeout_s=15,
            )
        except httpx.HTTPError as exc:
            logger.warning("agent_tool run_shell background error=%s", exc)
            raise RuntimeError("代码沙箱服务不可达（连接失败），请勿立即重试") from exc
        if not data.get("job_id"):
            raise RuntimeError("沙箱未返回 job_id（后台执行不可用）")
        return {
            "background": True,
            "job_id": str(data["job_id"]),
            "status": "running",
            "note": "命令已在后台执行；用 job_status(job_id, wait_s=...) 查看输出与产物",
        }
    timeout_s = max(1, min(int(timeout_s), 25))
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

    def _host_is_public(host: str) -> bool:
        try:
            infos = socket.getaddrinfo(host, None)
        except OSError:
            return False
        for info in infos:
            try:
                ip = ipaddress.ip_address(info[4][0])
            except ValueError:
                return False
            if not ip.is_global:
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
    """把一篇论文的元数据转成 BibTeX 与 GB/T 7714 引用文本（PLAN-PPT 批次4）。"""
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
    """加载技能路由器 + manifest.always_load 核心层（一次到位，减少多轮读）。

    所有技能通用：manifest 里 always_load 声明的核心文件随本次调用一起返回；
    片段/参考材料仍按需用 read_skill_file（支持 paths 批量）读取。
    """
    from app.services.skill_registry import get_skill_registry

    loaded = get_skill_registry().load_with_core(name)
    if not loaded.get("found"):
        # 未找到引导（2026-11-22）：点名未安装技能时别静默换内置——
        # 给模型已装清单与正确路径（上网搜方法论 / 明说未装让用户选）
        catalog = get_skill_registry().catalog()
        loaded["installed_skills"] = [c["name"] for c in catalog]
        loaded["hint"] = (
            f"技能 {name} 未安装。可选路径：① 若它可能公开存在（社区技能/开源方法论），"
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
        "skill": name,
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
    """读技能目录内的分片文件（渐进加载，单文件 ≤8k 字符）。

    支持 paths 一次读多个文件，减少"逐个读"的多轮往返；单文件失败不影响
    其余文件（逐项返回 error）。
    """
    from app.services.skill_registry import get_skill_registry

    registry = get_skill_registry()
    targets = [item for item in (paths or []) if item]
    if path:
        targets.insert(0, path)
    if not targets:
        return {"found": False, "error": "path 或 paths 不能为空"}
    if len(targets) == 1:
        return registry.read_file(name, targets[0])

    merged: list[dict[str, Any]] = []
    for item in targets:
        result = registry.read_file(name, item)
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
    return {"found": True, "skill": name, "files": merged, "count": len(merged)}



async def _spawn_subagent(
    ctx: ToolContext, task: str, title: str = ""
) -> dict[str, Any]:
    """派一个子智能体独立执行子任务（独立会话/独立预算/只读工具）。

    与主智能体同轮的其他 spawn_subagent 调用会并行执行（agent_loop 已按
    "每个工具独立数据库连接"调度）。子智能体不写库、不弹确认，所以互不冲突；
    写操作与沙箱执行仍留在主智能体。
    """
    from app.services.agent_loop import run_agent_loop  # 延迟导入：避免循环依赖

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
        result = await run_agent_loop(
            child_ctx,
            system_prompt=SUBAGENT_SYSTEM_PROMPT,
            user_message=task,
            tool_names=list(SUBAGENT_TOOLS),
            max_rounds=SUBAGENT_MAX_ROUNDS,
            total_budget_s=SUBAGENT_BUDGET_S,
            total_token_budget=SUBAGENT_TOKEN_BUDGET_EACH,
            on_step=_on_child_step,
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


TOOL_REGISTRY: dict[str, ToolSpec] = {
    "search_knowledge": ToolSpec(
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
        handler=_search_knowledge,
        required=[],
        timeout=20.0,
    ),
    "search_web_papers": ToolSpec(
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
        handler=_search_web_papers,
        required=[],
        timeout=30.0,
    ),
    "save_note": ToolSpec(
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
        handler=_save_note,
        required=["title"],
        timeout=20.0,
        idempotent=False,
    ),
    "list_documents": ToolSpec(
        name="list_documents",
        description="列出当前用户可见的文献库文档（id、标题、年份），用于了解库里有什么。",
        parameters={
            "type": "object",
            "properties": {
                "limit": {"type": "integer", "description": "返回条数，默认 50"}
            },
        },
        handler=_list_documents,
        timeout=15.0,
    ),
    "search_web": ToolSpec(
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
        handler=_search_web,
        timeout=20.0,
        idempotent=True,
    ),
    "read_document": ToolSpec(
        name="read_document",
        description=(
            "精读本地文献库中的一篇文献：返回重解析后的全文（含章节结构），"
            "默认约 1 万字符，超过预算会带 truncated=true 标记。"
            "先用 list_documents 或 search_knowledge 拿到 document_id 再调用。"
            "适合摘要不够、需要方法/实验/结论细节的场景。"
        ),
        parameters={
            "type": "object",
            "properties": {
                "document_id": {"type": "string", "description": "文献 ID（UUID）"},
                "max_chars": {
                    "type": "integer",
                    "description": "全文字符预算，默认 10000，最大 12000",
                },
            },
        },
        handler=_read_document,
        timeout=60.0,
        required=["document_id"],
    ),
    "run_code": ToolSpec(
        name="run_code",
        description=(
            "在隔离沙箱中执行 Python 代码（无网络访问，预装 pandas/numpy/matplotlib/python-pptx）。"
            "适用于统计、计算、生成图表与 PPT。"
            "沙箱是一次性隔离容器：与系统其他部分不共享文件系统（不存在 /app 等项目目录），"
            "代码在临时工作目录中执行，产物直接用相对路径写到当前目录即可被回收；"
            "禁止 os.chdir、禁止探测路径，否则该次执行作废。"
            "画图用 matplotlib 且不需要 plt.show()；生成 PPT 时直接 import pptx 写文件，"
            "不要先写探测环境的代码。"
        ),
        parameters={
            "type": "object",
            "properties": {
                "code": {"type": "string", "description": "完整 Python 脚本"},
                "timeout_s": {"type": "integer", "description": "执行超时秒数，默认 20，最大 30"},
            },
        },
        handler=_run_code,
        timeout=RUN_CODE_TOOL_TIMEOUT,
        required=["code"],
        idempotent=False,
    ),
    "run_shell": ToolSpec(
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
        handler=_run_shell,
        timeout=60.0,
        required=["command"],
        idempotent=False,
    ),
    "fetch_web_page": ToolSpec(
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
        handler=_fetch_web_page,
        timeout=30.0,
        required=["url"],
        idempotent=True,
    ),
    "analyze_image": ToolSpec(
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
        handler=_analyze_image,
        timeout=90.0,
    ),
    "export_citation": ToolSpec(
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
        handler=_export_citation,
        required=["title"],
        timeout=15.0,
    ),
    "read_artifact": ToolSpec(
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
        handler=_read_artifact,
        required=["url"],
        timeout=15.0,
    ),
    "render_preview": ToolSpec(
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
        handler=_render_preview,
        required=["filename"],
        timeout=160.0,
    ),
    "list_artifacts": ToolSpec(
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
        handler=_list_artifacts,
        timeout=15.0,
        idempotent=True,
    ),
    "job_status": ToolSpec(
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
        handler=_job_status,
        required=["job_id"],
        timeout=75.0,
        idempotent=True,
    ),
    "move_documents": ToolSpec(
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
        handler=_move_documents,
        required=["document_ids"],
        timeout=20.0,
        idempotent=True,
    ),
    "save_to_library": ToolSpec(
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
        handler=_save_to_library,
        required=["title"],
        timeout=20.0,
        idempotent=False,
    ),
    "ask_user": ToolSpec(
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
        handler=_ask_user,
        required=["question", "options"],
        timeout=190.0,
        idempotent=False,
    ),
    "spawn_subagent": ToolSpec(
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
        handler=_spawn_subagent,
        required=["task"],
        timeout=SUBAGENT_BUDGET_S + 15.0,
        idempotent=False,
    ),
    "load_tools": ToolSpec(
        name="load_tools",
        description=(
            "加载目录外工具的完整定义（参数 schema）。当前目录：\n"
            + tool_catalog_text()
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
        handler=_load_tools,
        required=["names"],
        timeout=20.0,
    ),
    "load_skill": ToolSpec(
        name="load_skill",
        description=(
            "加载一个科研技能：返回路由器 + manifest.always_load 声明的核心方法论"
            "（一次到位，不必再逐个读 core 文件）；参考材料/片段用 read_skill_file 按需补读。"
            "可用技能与触发时机：\n"
            + '- nature-academic-search（文献检索策略/引文核对/检索式）\n- nature-citation（引用格式与引文管理）\n- nature-figure（科研图表绘制）\n- nature-literature-pipeline（文献综述流水线）\n- nature-paper-card（论文要点卡片）\n- nature-paper2ppt（论文做PPT/文献汇报/组会PPT）\n- nature-polishing（润色/降重/语言润饰）\n- nature-reader（论文精读方法）\n- nature-ref-verifier（参考文献真实性验证）\n- nature-reviewer（审稿视角分析/找问题）\n- nature-statistics（统计方法与结果报告）\n- nature-writing（学术论文写作）'
            + "\n遇到上述任务时先 load_skill 对应技能，按其方法论执行；"
            "路由器里引用的分片文件用 read_skill_file 读取。"
        ),
        parameters={
            "type": "object",
            "properties": {
                "name": {"type": "string", "description": "技能名，如 nature-paper2ppt"},
            },
        },
        handler=_load_skill,
        required=["name"],
        timeout=20.0,
    ),
    "read_skill_file": ToolSpec(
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
        handler=_read_skill_file,
        required=["name"],
        timeout=20.0,
    ),
}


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
