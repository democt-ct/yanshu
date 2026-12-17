// 聊天页面专用脚本
// 依赖：全局的 copyToClipboard、showToast、escapeHtml（由 app/static/js/app.js 提供）
// 以及 marked、DOMPurify、highlight.js（由 chat.html extra_head 提供）

document.addEventListener('DOMContentLoaded', function () {
    const form = document.getElementById('chat-form');
    const queryInput = document.getElementById('query');
    // 注意：会话切换走 HTMX 局部替换 #messages，节点会被换掉。
    // 这里用 let 并在 htmx:afterSwap 里重新取，避免流式内容继续写进已脱离文档的旧节点
    // （表现就是：页面消息区空白/不更新，但底部状态还在变）。
    let messages = document.getElementById('messages');
    const sendBtn = document.getElementById('send-btn');
    const chatContainer = document.getElementById('chat-container');
    const typingIndicator = document.getElementById('typing-indicator');
    const chatTheme = document.getElementById('chat-theme');
    const convList = document.getElementById('conv-list');
    const messagesArea = document.getElementById('chat-messages-area');
    const rightbar = document.getElementById('chat-rightbar');
    const rightbarToggle = document.getElementById('chat-rightbar-toggle');
    const rightbarExpandBtn = document.getElementById('rightbar-expand-btn');
    const rightbarList = document.getElementById('rightbar-list');
    const rightbarEmpty = document.getElementById('rightbar-empty');
    const stageStatus = document.getElementById('chat-stage-status');
    const stageText = document.getElementById('stage-text');
    const attachBtn = document.getElementById('attach-btn');
    const fileInput = document.getElementById('file-input');
    // 权限开关（2026-11-22）：变更前确认（默认，改你东西的动作先弹确认条）/ 全部权限；
    // 选择存本地，随每次提问以 confirm_gate 参数带给后端。快速问答/工作模式通用显示。
    const confirmGateBtn = document.getElementById('confirm-gate-btn');
    const confirmGateIcon = document.getElementById('confirm-gate-icon');
    const confirmGateLabel = document.getElementById('confirm-gate-label');
    var confirmGateOn = (localStorage.getItem('chatConfirmGate') || '1') !== '0';

    function syncConfirmGateUI() {
        if (!confirmGateBtn) return;
        if (confirmGateOn) {
            confirmGateLabel.textContent = '变更前确认';
            confirmGateIcon.className = 'bi bi-shield-check';
            confirmGateBtn.title = '当前：改你东西的动作先经你确认。点击切换为全部权限（不再询问）';
            confirmGateBtn.classList.remove('all-perms');
        } else {
            confirmGateLabel.textContent = '全部权限';
            confirmGateIcon.className = 'bi bi-unlock';
            confirmGateBtn.title = '当前：全部权限，动作直接执行不询问。点击切回变更前确认';
            confirmGateBtn.classList.add('all-perms');
        }
    }
    if (confirmGateBtn) {
        confirmGateBtn.addEventListener('click', function () {
            confirmGateOn = !confirmGateOn;
            try { localStorage.setItem('chatConfirmGate', confirmGateOn ? '1' : '0'); } catch (e) { /* 私密模式忽略 */ }
            syncConfirmGateUI();
            showToast(confirmGateOn
                ? '已切换：变更前确认（入库/归类/跑代码先问你）'
                : '已切换：全部权限（动作直接执行，不再询问）', 'info');
        });
        syncConfirmGateUI();
    }
    const uploadProgress = document.getElementById('upload-progress');
    const uploadProgressText = document.getElementById('upload-progress-text');
    const modeCapsule = document.getElementById('mode-capsule');
    const modeCapsuleBtn = document.getElementById('mode-capsule-btn');
    const modeCapsuleMenu = document.getElementById('mode-capsule-menu');
    const modeCapsuleLabel = document.getElementById('mode-capsule-label');
    const modeCapsuleIcon = document.getElementById('mode-capsule-icon');
    const modeOptions = document.querySelectorAll('.mode-option');
    let autoScrollEnabled = true;
    // 模式预设由服务端注入（window.__MODE_PRESETS，单一事实源在
    // app/services/mode_presets.py）；注入缺失时用内置两项兜底
    const MODE_PRESET_LIST = (Array.isArray(window.__MODE_PRESETS) && window.__MODE_PRESETS.length)
        ? window.__MODE_PRESETS
        : [
            { key: 'chat', label: '快速问答', icon: 'bi-lightning-charge', status: '当前模式：快速问答' },
            { key: 'agent', label: '工作模式', icon: 'bi-robot', status: '当前模式：工作模式（自主调用工具，逐步完成任务）' }
        ];
    const MODE_META = {};
    MODE_PRESET_LIST.forEach(function (p) {
        MODE_META[p.key] = {
            label: p.label,
            icon: p.icon,
            status: p.status,
            placeholder: p.placeholder || '输入你的问题或任务...',
        };
    });
    let chatMode = 'chat';
    // 模式选择被记住：localStorage 持久化，刷新/下次进入仍生效
    try {
        var savedMode = localStorage.getItem('chatMode');
        if (savedMode === 'deep') savedMode = 'agent';  // 旧版深度研究并入工作模式
        if (savedMode && MODE_META[savedMode]) chatMode = savedMode;
    } catch (e) { /* 隐私模式等场景下 localStorage 不可用，用默认值 */ }

    function syncModeUI() {
        var meta = MODE_META[chatMode] || MODE_META.chat;
        if (modeCapsuleLabel) modeCapsuleLabel.textContent = meta.label;
        if (modeCapsuleIcon) {
            modeCapsuleIcon.className = 'bi ' + meta.icon;
        }
        if (queryInput) {
            queryInput.placeholder = meta.placeholder || '输入你的问题或任务...';
        }
        modeOptions.forEach(function (btn) {
            btn.classList.toggle('active', btn.dataset.mode === chatMode);
        });
        // 底部状态条显示当前模式，确认切换已生效
        setStageStatus(meta.status, false);
    }

    function closeModeMenu() {
        if (modeCapsuleMenu) modeCapsuleMenu.hidden = true;
        if (modeCapsuleBtn) modeCapsuleBtn.setAttribute('aria-expanded', 'false');
    }

    if (modeCapsuleBtn) {
        modeCapsuleBtn.addEventListener('click', function (e) {
            e.stopPropagation();
            if (submitLocked()) return;
            var willOpen = modeCapsuleMenu.hidden;
            modeCapsuleMenu.hidden = !willOpen;
            modeCapsuleBtn.setAttribute('aria-expanded', willOpen ? 'true' : 'false');
        });
    }
    modeOptions.forEach(function (btn) {
        btn.addEventListener('click', function () {
            if (submitLocked()) return;
            chatMode = MODE_META[btn.dataset.mode] ? btn.dataset.mode : 'chat';
            try { localStorage.setItem('chatMode', chatMode); } catch (e) { /* 同上 */ }
            closeModeMenu();
            syncModeUI();
        });
    });
    // 点外部 / Esc 关闭弹层
    document.addEventListener('click', function (e) {
        if (modeCapsule && !modeCapsule.contains(e.target)) closeModeMenu();
    });
    document.addEventListener('keydown', function (e) {
        if (e.key === 'Escape') closeModeMenu();
    });
    function submitLocked() {
        return sendBtn && (sendBtn.disabled || sendBtn.classList.contains('chat-stop-btn'));
    }
    syncModeUI();

    // 连接超时：仅用于保护"建立连接后长时间没有任何数据"的情况。
    const CONNECTION_TIMEOUT_MS = 300000;   // 5分钟
    const FIRST_BYTE_TIMEOUT_MS = 360000;   // 6分钟

    // 对话历史面板收起/展开
    const chatConvPanel = document.getElementById('chat-conversations');
    const convCollapseBtn = document.getElementById('conv-collapse-btn');
    const convReopenBtn = document.getElementById('conv-reopen-btn');
    const chatLayout = document.querySelector('.chat-layout');
    // chatTheme 已在上方声明

    // 桌面端恢复用户上次的手动选择；移动端默认收起（≤768px 全宽面板会挤出
    // 输入区），但保留 #conv-reopen-btn 让用户随时把历史抽屉拉出来
    if (chatConvPanel) {
        if (window.innerWidth <= 768) {
            setConvPanelOpen(false);
        } else {
            var convCollapsedPref = false;
            try {
                convCollapsedPref = localStorage.getItem('convCollapsed') === '1';
            } catch (e) { /* 隐私模式 */ }
            setConvPanelOpen(!convCollapsedPref);
        }
    }

    // 会话侧栏：搜索过滤 + 重命名（双击标题 → 弹窗输入 → POST /rename）
    (function bindConvExtras() {
        var convHeader = document.querySelector('.conv-header');
        if (convHeader && !document.getElementById('conv-search')) {
            var search = document.createElement('input');
            search.type = 'search';
            search.id = 'conv-search';
            search.className = 'conv-search';
            search.placeholder = '搜索会话…';
            convHeader.parentNode.insertBefore(search, convHeader.nextSibling);
            search.addEventListener('input', function () {
                var kw = this.value.trim().toLowerCase();
                document.querySelectorAll('#conv-list .conv-item-wrapper').forEach(function (el) {
                    var text = (el.textContent || '').toLowerCase();
                    el.style.display = !kw || text.indexOf(kw) !== -1 ? '' : 'none';
                });
            });
        }
        var list = document.getElementById('conv-list');
        if (list && !list.dataset.renameBound) {
            list.dataset.renameBound = '1';
            list.addEventListener('dblclick', function (e) {
                var item = e.target.closest('.conv-item');
                if (!item) return;
                var convId = (item.getAttribute('href') || '').split('conversation_id=')[1];
                if (!convId) return;
                var current = (item.querySelector('.conv-title-text') || {}).textContent || '';
                var next = window.prompt('重命名会话：', current.trim());
                if (!next || !next.trim() || next.trim() === current.trim()) return;
                var body = new URLSearchParams();
                body.append('title', next.trim());
                fetch('/chat/conversations/' + convId + '/rename', {
                    method: 'POST',
                    headers: { 'Content-Type': 'application/x-www-form-urlencoded' },
                    body: body.toString(),
                }).then(function (resp) {
                    if (resp.ok) {
                        var span = item.querySelector('.conv-title-text');
                        if (span) span.textContent = next.trim();
                    } else if (window.showToast) {
                        window.showToast('重命名失败', 'error');
                    }
                });
            });
            // 移动端：点选历史会话后自动收起抽屉，把画面让给对话
            list.addEventListener('click', function (e) {
                if (!isMobileLayout()) return;
                if (e.target.closest('.conv-item')) collapseConvPanel();
            });
        }
    })();

    // 顶部"三根横线"= 全站导航收起/展开（app.js 统一绑定）；
    // 对话历史栏用自己头部的收起按钮 + 左边缘悬浮展开按钮（2026-11-15）。

    function isMobileLayout() {
        return window.innerWidth <= 768;
    }

    // 统一维护收起/展开状态：collapsed + sidebar-collapsed 决定面板可见性
    // （移动端由 CSS 把展开后的面板渲染成覆盖层）
    function setConvPanelOpen(open) {
        if (chatConvPanel) {
            chatConvPanel.classList.toggle('collapsed', !open);
            chatConvPanel.setAttribute('aria-hidden', open ? 'false' : 'true');
        }
        if (chatLayout) {
            chatLayout.classList.toggle('sidebar-collapsed', !open);
        }
        if (convReopenBtn) convReopenBtn.setAttribute('aria-expanded', open ? 'true' : 'false');
    }

    function collapseConvPanel() {
        setConvPanelOpen(false);
        // 移动端收起只是关抽屉，不覆盖桌面端记住的偏好
        if (!isMobileLayout()) {
            try { localStorage.setItem('convCollapsed', '1'); } catch (e) { /* 隐私模式 */ }
        }
    }
    function expandConvPanel() {
        setConvPanelOpen(true);
        if (!isMobileLayout()) {
            try { localStorage.setItem('convCollapsed', '0'); } catch (e) { /* 隐私模式 */ }
        }
    }
    if (convCollapseBtn) convCollapseBtn.addEventListener('click', collapseConvPanel);
    if (convReopenBtn) {
        convReopenBtn.addEventListener('click', function (e) {
            e.stopPropagation();
            expandConvPanel();
        });
    }
    // 移动端抽屉：Esc 关闭，和桌面端弹层习惯一致
    document.addEventListener('keydown', function (e) {
        if (e.key !== 'Escape' || !isMobileLayout()) return;
        if (chatConvPanel && !chatConvPanel.classList.contains('collapsed')) collapseConvPanel();
    });

    // 空会话居中态：没有消息时输入框垂直居中（ChatGPT 式），有消息恢复底部
    function syncChatEmptyState() {
        var main = document.querySelector('.chat-main');
        if (!main || !messages) return;
        var hasMsgs = messages.querySelectorAll('.chat-message').length > 0;
        main.classList.toggle('chat-empty', !hasMsgs);
    }

    // 右侧参考资料栏收起：收起后若仍有引用，边缘展开按钮要回来（否则关了就开不了）
    if (rightbar && rightbarToggle) {
        rightbarToggle.addEventListener('click', rightPanelClose);
    }

    // 右侧栏展开按钮
    if (rightbarExpandBtn) {
        rightbarExpandBtn.addEventListener('click', function () {
            rightPanelUserClosed = false;  // 用户主动打开：恢复后续自动弹出
            rightPanelOpen();
        });
    }

    // 有引用时显示展开按钮
    window.showRightbarExpand = function() {
        if (rightbarExpandBtn && rightbarList && rightbarList.children.length > 0) {
            rightbarExpandBtn.classList.add('visible');
        }
    };

    function isSafeUrl(url) {
        if (!url) return false;
        url = String(url).trim();
        if (url.charAt(0) === '/' && url.charAt(1) !== '/') return true;
        var lower = url.toLowerCase();
        return lower.indexOf('http://') === 0 || lower.indexOf('https://') === 0;
    }

    var PIPELINE_STAGE_LABELS = {
        intent: '意图判断',
        embed: '向量化',
        retrieve: '检索',
        general_web: '联网检索',
        llm_generate: '生成回答',
        llm_validate: '答案校验',
        persist: '保存消息'
    };

    // 当前流式回答的助手消息。必须声明在外层：renderTraceStep /
    // updateActiveTraceDetail 也在这一层，早前它在提交回调内部声明，
    // 这两个函数读它会直接抛 ReferenceError → 实时进度永远画不出来，
    // 只在结束时靠 [STEPS] 补一张最终时间线（用户实测："什么都没有显示"）。
    var assistant = null;
    // 流式增量渲染的节流定时器与稳定前缀缓存（提交回调读写，此处声明共享）
    var streamRenderTimer = null;
    var streamStable = { len: 0, html: '' };

    // 执行时间线（实时与最终态共用）：见 renderFinalPipelineSteps
    // —— 旧版 appendPipelineSteps（渲染到答案下方折叠面板）已由它取代，
    //    历史消息的折叠面板仍由服务端模板 messages.html 渲染。

    // 回答正文的挂载点：普通气泡，或智能体时间线容器（两者 DOM 结构不同，
    // 引用卡/产物卡/观测条要挂在这之后的同一位置）
    function chatBodyAnchor(msgDiv) {
        return msgDiv.querySelector('.msg-bubble') || msgDiv.querySelector('.msg-timeline');
    }

    // 依次追加到正文之后（保持 引用 → 产物 → 观测 的先后顺序）
    function insertAfterChatBody(msgDiv, block) {
        var anchor = chatBodyAnchor(msgDiv);
        if (!anchor) return false;
        block.classList.add('chat-body-extra');
        var tail = anchor;
        while (
            tail.nextElementSibling
            && tail.nextElementSibling.classList.contains('chat-body-extra')
        ) {
            tail = tail.nextElementSibling;
        }
        tail.parentNode.insertBefore(block, tail.nextSibling);
        return true;
    }

    function appendCitations(msgDiv, citations) {
        if (!citations || citations.length === 0) return;

        if (!chatBodyAnchor(msgDiv)) return;
        if (msgDiv.querySelector('.citation-block')) return;  // 防重复渲染

        var block = document.createElement('div');
        block.className = 'citation-block msg-sources';
        block.style.display = 'block';
        var label = document.createElement('span');
        label.className = 'src-label';
        label.textContent = '参考来源';
        block.appendChild(label);

        var ul = document.createElement('ul');
        ul.className = 'citation-list src-list';
        var TYPE_TAGS = { local: '本地文献', web: '联网论文', wiki: '知识卡片' };
        var MEMORY_KIND_LABELS = { personal: '个人文献', shared_reviewed: '已审知识库', retrieved_public: '公开抓取' };
        citations.forEach(function (c) {
            if (!c) return;
            var li = document.createElement('li');
            li.className = 'src-item';
            var no = document.createElement('span');
            no.className = 'src-no';
            no.textContent = (c.number != null ? c.number : '');
            li.appendChild(no);
            var url = c.url;
            if (url && isSafeUrl(url)) {
                var a = document.createElement('a');
                a.href = url;
                a.target = '_blank';
                a.rel = 'noopener';
                a.className = 'citation-link src-title';
                a.textContent = c.title || '';
                li.appendChild(a);
            } else {
                var span = document.createElement('span');
                span.className = 'src-title-plain';
                span.textContent = c.title || '';
                li.appendChild(span);
            }
            var tagText = TYPE_TAGS[c.type] || (c.memory_kind && MEMORY_KIND_LABELS[c.memory_kind]) || '';
            if (tagText) {
                var tag = document.createElement('span');
                tag.className = 'src-tag';
                tag.textContent = tagText;
                li.appendChild(tag);
            }
            ul.appendChild(li);
        });
        block.appendChild(ul);
        if (!insertAfterChatBody(msgDiv, block)) return;

        // 同步更新右侧参考资料栏（有引用才自动打开"参考资料"tab）
        renderRightbar(citations);
        rightPanelEnsureOpen('docs');
    }

    // 引用角标：回答里的 [n] → 可悬停 <sup>（标题来自引用列表；代码块内不处理）
    function linkifyCitationMarks(root, citations) {
        if (!root || !citations || !citations.length) return;
        var titleByNum = {};
        citations.forEach(function (c) {
            if (c && c.number != null) titleByNum[String(c.number)] = c.title || '';
        });
        var walker = document.createTreeWalker(root, NodeFilter.SHOW_TEXT, null);
        var targets = [];
        while (walker.nextNode()) {
            var node = walker.currentNode;
            if (!node.nodeValue || !/\[\d+\]/.test(node.nodeValue)) continue;
            var el = node.parentNode;
            if (!el || /^(PRE|CODE|A)$/.test(el.nodeName)) continue;
            targets.push(node);
        }
        targets.forEach(function (node) {
            var frag = document.createDocumentFragment();
            var last = 0;
            var re = /\[(\d+)\]/g;
            var m;
            while ((m = re.exec(node.nodeValue)) !== null) {
                if (m.index > last) {
                    frag.appendChild(document.createTextNode(node.nodeValue.slice(last, m.index)));
                }
                var sup = document.createElement('sup');
                sup.className = 'cite-ref';
                sup.textContent = m[1];
                if (titleByNum[m[1]]) sup.title = titleByNum[m[1]];
                frag.appendChild(sup);
                last = m.index + m[0].length;
            }
            if (last < node.nodeValue.length) {
                frag.appendChild(document.createTextNode(node.nodeValue.slice(last)));
            }
            node.parentNode.replaceChild(frag, node);
        });
    }

    // 表格容器：加横向滚动包裹（宽表不撑破气泡）
    function wrapTables(root) {
        if (!root) return;
        root.querySelectorAll('table').forEach(function (table) {
            if (table.parentNode && table.parentNode.classList && table.parentNode.classList.contains('table-wrap')) return;
            var wrap = document.createElement('div');
            wrap.className = 'table-wrap';
            table.parentNode.insertBefore(wrap, table);
            wrap.appendChild(table);
        });
    }

    // 产物下载卡（PPT/图表等 run_code 产物）：文件名+大小+下载链接，全部走 textContent 防注入
    function appendArtifactCards(msgDiv, artifacts, openPanel) {
        if (!msgDiv || !artifacts || !artifacts.length) return;
        if (!chatBodyAnchor(msgDiv)) return;
        var block = document.createElement('div');
        block.className = 'artifact-block';
        var label = document.createElement('strong');
        label.textContent = '产物下载';
        block.appendChild(label);
        var ul = document.createElement('ul');
        ul.className = 'artifact-list';
        artifacts.forEach(function (a) {
            if (!a || !a.url || !isSafeUrl(a.url)) return;
            var li = document.createElement('li');
            var a2 = document.createElement('a');
            a2.href = a.url;
            a2.rel = 'noopener';
            a2.className = 'artifact-link';
            a2.textContent = a.filename || '下载';
            // 点击文件名 → 右侧预览面板（下载入口在面板内），IDE 式
            a2.addEventListener('click', function (e) {
                e.preventDefault();
                openArtifactViewer(a.url, a.filename || '产物');
            });
            li.appendChild(a2);
            var kb = (a.size_bytes || 0) / 1024;
            var size = document.createElement('span');
            size.className = 'artifact-size text-muted';
            size.textContent = kb < 1024 ? ' ' + kb.toFixed(0) + ' KB' : ' ' + (kb / 1024).toFixed(1) + ' MB';
            li.appendChild(size);
            ul.appendChild(li);
        });
        block.appendChild(ul);
        if (!insertAfterChatBody(msgDiv, block)) return;
        if (openPanel !== false) rightPanelEnsureOpen('artifacts');
    }

    // 右侧产物预览（2026-11-19 升级）：核心是"页面真实长相"——沙箱 soffice
    // 渲染逐页缩略图，点开全屏看大图（←/→ 翻页、Esc 关闭）；文字结构作为
    // 补充与回退。此前只有文字卡片，看不出版式效果。
    var RENDERABLE_ARTIFACT_EXTS = { pptx: 1, docx: 1, xlsx: 1, pdf: 1 };

    function openArtifactViewer(url, filename) {
        var body = document.getElementById('artifact-viewer-body');
        if (!body) return;
        rightPanelEnsureOpen('artifacts');
        body.innerHTML = '<div class="artifact-viewer-loading">正在加载预览…</div>';
        fetch(url + '/preview').then(function (r) {
            if (!r.ok) throw new Error('HTTP ' + r.status);
            return r.json();
        }).then(function (data) {
            body.innerHTML = '';
            var dl = document.createElement('a');
            dl.href = url;
            dl.className = 'artifact-viewer-download';
            dl.textContent = '下载原文件';
            dl.setAttribute('download', filename);
            body.appendChild(dl);

            var ext = (String(filename || '').split('.').pop() || '').toLowerCase();
            if (RENDERABLE_ARTIFACT_EXTS[ext]) {
                var thumbsBlock = document.createElement('div');
                thumbsBlock.className = 'artifact-thumbs-block';
                var tTitle = document.createElement('div');
                tTitle.className = 'artifact-thumbs-title';
                tTitle.textContent = '页面预览';
                var tMeta = document.createElement('div');
                tMeta.className = 'artifact-thumbs-meta';
                tMeta.textContent = '正在渲染页面预览（首次约 10-30 秒）…';
                var grid = document.createElement('div');
                grid.className = 'artifact-thumbs';
                thumbsBlock.appendChild(tTitle);
                thumbsBlock.appendChild(tMeta);
                thumbsBlock.appendChild(grid);
                body.appendChild(thumbsBlock);
                loadArtifactThumbnails(url, tMeta, grid, filename);
            }

            if (data.type === 'pptx' && data.layout && data.layout.length) {
                // 批次D（2026-11-20）：形状级解析 → CSS 重排近似版式
                var lvMeta = document.createElement('div');
                lvMeta.className = 'artifact-viewer-meta';
                lvMeta.textContent = '近似版式 · ' + data.layout.length + ' 页（按形状位置重排）';
                body.appendChild(lvMeta);
                data.layout.forEach(function (pg) {
                    var page = document.createElement('div');
                    page.className = 'layout-page';
                    var num = document.createElement('span');
                    num.className = 'layout-page-num';
                    num.textContent = 'P' + pg.page;
                    page.appendChild(num);
                    (pg.blocks || []).forEach(function (b) {
                        var blk = document.createElement('div');
                        blk.className = 'layout-block ' + b.t;
                        blk.style.left = b.x + '%';
                        blk.style.top = b.y + '%';
                        blk.style.width = b.w + '%';
                        blk.style.height = b.h + '%';
                        if (b.color) blk.style.background = b.color;
                        if (b.t === 'image') blk.textContent = '图';
                        else if (b.t === 'table') blk.textContent = '表格';
                        else if (b.t === 'chart') blk.textContent = '图表';
                        else if (b.text) { blk.textContent = b.text; blk.title = b.text; }
                        page.appendChild(blk);
                    });
                    body.appendChild(page);
                });
            }
            if (data.type === 'pptx' && data.pages) {
                var head = document.createElement('div');
                head.className = 'artifact-viewer-meta';
                head.textContent = '结构概要 · 共 ' + (data.total_pages || data.pages.length) + ' 页';
                body.appendChild(head);
                data.pages.forEach(function (pg) {
                    var card = document.createElement('div');
                    card.className = 'slide-card';
                    var num = document.createElement('div');
                    num.className = 'slide-card-num';
                    num.textContent = '第 ' + pg.page + ' 页';
                    card.appendChild(num);
                    var t = document.createElement('div');
                    t.className = 'slide-card-title';
                    t.textContent = pg.title || '(无标题)';
                    card.appendChild(t);
                    if (pg.texts && pg.texts.length) {
                        var ul = document.createElement('ul');
                        pg.texts.forEach(function (line) {
                            var li = document.createElement('li');
                            li.textContent = line;
                            ul.appendChild(li);
                        });
                        card.appendChild(ul);
                    }
                    body.appendChild(card);
                });
            } else {
                var pre = document.createElement('pre');
                pre.className = 'artifact-viewer-pre';
                pre.textContent = data.preview || '(无预览内容)';
                body.appendChild(pre);
            }
        }).catch(function (e) {
            body.innerHTML = '<div class="artifact-viewer-loading">预览加载失败：' + e.message + '</div>';
        });
    }

    // 拉取/触发逐页缩略图；失败只在提示行说明，不影响文字结构
    function loadArtifactThumbnails(url, metaEl, gridEl, filename) {
        fetch(url + '/thumbs').then(function (r) {
            return r.json().then(function (d) { return { ok: r.ok, data: d }; });
        }).then(function (res) {
            var data = res.data || {};
            if (!res.ok || !data.ok) {
                metaEl.textContent = '页面预览暂不可用：' + (data.error || '渲染失败');
                return;
            }
            var urls = (data.urls || []).map(function (u) { return u.url; });
            if (!urls.length) {
                metaEl.textContent = '页面预览为空';
                return;
            }
            metaEl.textContent = '共 ' + (data.total_pages || urls.length) + ' 页 · 点击图片看大图（←/→ 翻页）';
            urls.forEach(function (u, i) {
                var wrap = document.createElement('div');
                wrap.className = 'artifact-thumb';
                var img = document.createElement('img');
                img.loading = 'lazy';
                img.src = u;
                img.alt = '第 ' + (i + 1) + ' 页';
                var num = document.createElement('span');
                num.className = 'artifact-thumb-num';
                num.textContent = 'P' + (i + 1);
                wrap.appendChild(img);
                wrap.appendChild(num);
                wrap.addEventListener('click', function () {
                    openArtifactLightbox(urls, i);
                });
                gridEl.appendChild(wrap);
            });
        }).catch(function (e) {
            metaEl.textContent = '页面预览加载失败：' + e.message;
        });
    }

    var artifactLightboxState = null;

    function openArtifactLightbox(urls, index) {
        closeArtifactLightbox();
        var state = { urls: urls, index: index };
        var box = document.createElement('div');
        box.className = 'artifact-lightbox';
        var img = document.createElement('img');
        var pageInfo = document.createElement('div');
        pageInfo.className = 'artifact-lightbox-page';

        function render() {
            img.src = state.urls[state.index];
            pageInfo.textContent = '第 ' + (state.index + 1) + ' / ' + state.urls.length + ' 页';
        }
        var btnClose = document.createElement('button');
        btnClose.type = 'button';
        btnClose.className = 'artifact-lightbox-close';
        btnClose.textContent = '×';
        btnClose.addEventListener('click', closeArtifactLightbox);
        var btnPrev = document.createElement('button');
        btnPrev.type = 'button';
        btnPrev.className = 'artifact-lightbox-prev';
        btnPrev.textContent = '‹';
        btnPrev.addEventListener('click', function () {
            state.index = (state.index - 1 + state.urls.length) % state.urls.length;
            render();
        });
        var btnNext = document.createElement('button');
        btnNext.type = 'button';
        btnNext.className = 'artifact-lightbox-next';
        btnNext.textContent = '›';
        btnNext.addEventListener('click', function () {
            state.index = (state.index + 1) % state.urls.length;
            render();
        });
        box.addEventListener('click', function (e) {
            if (e.target === box) closeArtifactLightbox();
        });
        state.onKey = function (e) {
            if (e.key === 'Escape') closeArtifactLightbox();
            else if (e.key === 'ArrowLeft') btnPrev.click();
            else if (e.key === 'ArrowRight') btnNext.click();
        };
        document.addEventListener('keydown', state.onKey);

        box.appendChild(img);
        box.appendChild(pageInfo);
        box.appendChild(btnClose);
        box.appendChild(btnPrev);
        box.appendChild(btnNext);
        document.body.appendChild(box);
        state.box = box;
        artifactLightboxState = state;
        render();
    }

    function closeArtifactLightbox() {
        var state = artifactLightboxState;
        if (!state) return;
        document.removeEventListener('keydown', state.onKey);
        if (state.box && state.box.parentNode) state.box.parentNode.removeChild(state.box);
        artifactLightboxState = null;
    }

    // ===== 右侧「文件」tab（2026-11-19）：会话工作区文件列表 + 点击预览 =====
    var workspaceFilesLoaded = false;
    var WORKSPACE_TEXT_EXTS = { md: 1, txt: 1, py: 1, json: 1, csv: 1, log: 1, html: 1, css: 1, js: 1, yaml: 1, yml: 1, toml: 1, xml: 1, tex: 1, bib: 1 };
    var WORKSPACE_IMAGE_EXTS = { png: 1, jpg: 1, jpeg: 1, gif: 1, webp: 1 };
    var WORKSPACE_DOC_EXTS = { pptx: 1, docx: 1, xlsx: 1, pdf: 1 };

    function _fmtBytes(n) {
        n = Number(n || 0);
        if (n < 1024) return n + ' B';
        if (n < 1024 * 1024) return (n / 1024).toFixed(0) + ' KB';
        return (n / 1024 / 1024).toFixed(1) + ' MB';
    }

    function _fmtTime(ts) {
        try {
            var d = new Date(Number(ts) * 1000);
            return d.getHours().toString().padStart(2, '0') + ':' + d.getMinutes().toString().padStart(2, '0');
        } catch (e) { return ''; }
    }

    function loadWorkspaceFiles(force) {
        var list = document.getElementById('files-list');
        var empty = document.getElementById('files-empty');
        if (!list) return;
        if (workspaceFilesLoaded && !force) return;
        var cid = getConversationId();
        if (!cid) {
            if (empty) {
                empty.hidden = false;
                empty.querySelector('.rightbar-empty-title').textContent = '还没有会话';
                empty.querySelector('.rightbar-empty-hint').textContent = '新建对话并在工作模式生成文件后，这里会列出会话工作区的全部文件。';
            }
            return;
        }
        list.querySelectorAll('.file-row, .file-thumbs').forEach(function (el) { el.remove(); });
        if (empty) empty.hidden = true;
        var loading = document.createElement('div');
        loading.className = 'artifact-viewer-loading';
        loading.textContent = '正在读取工作区文件…';
        list.appendChild(loading);
        fetch('/chat/conversations/' + encodeURIComponent(cid) + '/workspace-files', {
            credentials: 'same-origin'
        }).then(function (r) { return r.json(); }).then(function (data) {
            loading.remove();
            workspaceFilesLoaded = true;
            var files = (data && data.files) || [];
            if (!files.length) {
                if (empty) empty.hidden = false;
                return;
            }
            files.forEach(function (f) { list.appendChild(renderWorkspaceFileRow(f, cid)); });
        }).catch(function (e) {
            loading.textContent = '读取失败：' + e.message;
        });
    }

    function renderWorkspaceFileRow(f, cid) {
        var ext = String(f.ext || '').toLowerCase();
        var row = document.createElement('div');
        row.className = 'file-row';
        var icon = document.createElement('span');
        icon.className = 'file-icon';
        icon.textContent = WORKSPACE_DOC_EXTS[ext] ? '📄' : (WORKSPACE_IMAGE_EXTS[ext] ? '🖼' : '📝');
        var name = document.createElement('button');
        name.type = 'button';
        name.className = 'file-name';
        name.textContent = f.name;
        var meta = document.createElement('span');
        meta.className = 'file-meta';
        meta.textContent = _fmtBytes(f.size_bytes) + (f.mtime ? ' · ' + _fmtTime(f.mtime) : '');
        row.appendChild(icon);
        row.appendChild(name);
        row.appendChild(meta);
        name.addEventListener('click', function () { previewWorkspaceFile(f, cid, row); });
        return row;
    }

    function previewWorkspaceFile(f, cid, row) {
        var ext = String(f.ext || '').toLowerCase();
        var base = '/chat/conversations/' + encodeURIComponent(cid);
        if (WORKSPACE_TEXT_EXTS[ext]) {
            openReading({ title: f.name, text: '加载中…' });
            fetch(base + '/workspace-file?name=' + encodeURIComponent(f.name), { credentials: 'same-origin' })
                .then(function (r) { return r.json(); })
                .then(function (d) {
                    if (!d || !d.ok) throw new Error((d && d.error) || '读取失败');
                    openReading({ title: f.name + (d.truncated ? '（已截断）' : ''), text: d.text || '' });
                })
                .catch(function (e) { openReading({ title: f.name, text: '读取失败：' + e.message }); });
            return;
        }
        if (WORKSPACE_IMAGE_EXTS[ext]) {
            fetch(base + '/workspace-file?name=' + encodeURIComponent(f.name), { credentials: 'same-origin' })
                .then(function (r) { return r.json(); })
                .then(function (d) {
                    if (!d || !d.ok) throw new Error((d && d.error) || '读取失败');
                    var mime = ext === 'jpg' || ext === 'jpeg' ? 'jpeg' : ext;
                    openReading({ title: f.name, image_b64: d.b64 || '', image_mime: mime });
                })
                .catch(function (e) { openReading({ title: f.name, text: '图片加载失败：' + e.message }); });
            return;
        }
        if (WORKSPACE_DOC_EXTS[ext]) {
            // 文档：在该行下方展开真实渲染缩略图（IDE 式），再点图看大图
            var existing = row.nextElementSibling;
            if (existing && existing.classList && existing.classList.contains('file-thumbs')) {
                existing.remove();
                return;
            }
            var box = document.createElement('div');
            box.className = 'file-thumbs';
            box.innerHTML = '<div class="artifact-thumbs-meta">正在渲染页面预览（首次约 10-30 秒）…</div><div class="artifact-thumbs"></div>';
            row.parentNode.insertBefore(box, row.nextSibling);
            var meta = box.querySelector('.artifact-thumbs-meta');
            var grid = box.querySelector('.artifact-thumbs');
            fetch(base + '/workspace-thumbs?name=' + encodeURIComponent(f.name), { credentials: 'same-origin' })
                .then(function (r) { return r.json(); })
                .then(function (d) {
                    if (!d || !d.ok) throw new Error((d && d.error) || '渲染失败');
                    var urls = (d.urls || []).map(function (u) { return u.url; });
                    meta.textContent = '共 ' + (d.total_pages || urls.length) + ' 页 · 点击图片看大图（←/→ 翻页）';
                    urls.forEach(function (u, i) {
                        var wrap = document.createElement('div');
                        wrap.className = 'artifact-thumb';
                        var img = document.createElement('img');
                        img.loading = 'lazy';
                        img.src = u;
                        img.alt = '第 ' + (i + 1) + ' 页';
                        var num = document.createElement('span');
                        num.className = 'artifact-thumb-num';
                        num.textContent = 'P' + (i + 1);
                        wrap.appendChild(img);
                        wrap.appendChild(num);
                        wrap.addEventListener('click', function () { openArtifactLightbox(urls, i); });
                        grid.appendChild(wrap);
                    });
                })
                .catch(function (e) { meta.textContent = '页面预览暂不可用：' + e.message; });
            return;
        }
        openReading({ title: f.name, text: '该类型不支持内嵌预览。' });
    }

    // 文件 tab 刷新按钮
    var filesRefreshBtn = document.getElementById('files-refresh');
    if (filesRefreshBtn) {
        filesRefreshBtn.addEventListener('click', function () {
            workspaceFilesLoaded = false;
            loadWorkspaceFiles(true);
        });
    }


    /**
     * 回答完成后，在消息气泡下方渲染问答观测指标条：
     * 耗时、检索命中数、缓存/校验徽标与"查看观测"按钮（点击打开观测弹窗；全部走 textContent，防 XSS）。
     */
    function appendRunMetrics(msgDiv, run) {
        if (!chatBodyAnchor(msgDiv) || !run) return;
        var bar = document.createElement('div');
        bar.className = 'qa-run-bar text-muted small mt-1';
        var parts = [];
        if (run.total_ms != null) parts.push('耗时 ' + (run.total_ms / 1000).toFixed(1) + 's');
        parts.push('检索 ' + (run.chunks_count || 0) + '/' + (run.wiki_count || 0) + '/' + (run.web_papers_count || 0));
        if (run.cache_hit) parts.push('缓存命中');
        if (run.status === 'stopped') parts.push('已停止');
        if (run.status === 'failed' || run.status === 'retrieval_failed') parts.push('失败');
        if (run.validation_passed === true) parts.push('校验通过');
        else if (run.validation_passed === false) parts.push('校验未通过');
        bar.textContent = parts.join(' · ') + ' ';        if (run.run_id) {
            var openBtn = document.createElement('button');
            openBtn.type = 'button';
            openBtn.className = 'qa-run-open-btn btn btn-link btn-sm p-0 ms-1 align-baseline';
            openBtn.textContent = '查看观测';
            openBtn.addEventListener('click', function () {
                window.openQaRunModal(run.run_id);
            });
            bar.appendChild(openBtn);

            // 反馈按钮：写入 qa_runs，驱动质量闭环
            var group = document.createElement('span');
            group.className = 'qa-feedback-group ms-2 align-baseline';
            ['helpful', 'unhelpful'].forEach(function (fb) {
                var fbBtn = document.createElement('button');
                fbBtn.type = 'button';
                fbBtn.className = 'qa-feedback-btn btn btn-link btn-sm p-0 me-1';
                fbBtn.setAttribute('data-run-id', run.run_id);
                fbBtn.setAttribute('data-feedback', fb);
                fbBtn.title = fb === 'helpful' ? '有帮助' : '没帮助';
                fbBtn.innerHTML = fb === 'helpful' ? '<i class="bi bi-hand-thumbs-up"></i>' : '<i class="bi bi-hand-thumbs-down"></i>';
                group.appendChild(fbBtn);
            });
            bar.appendChild(group);
        }
        insertAfterChatBody(msgDiv, bar);
    }
    // ===== 问答观测弹窗：小弹窗展示单次回答的完整运行记录 =====
    var qaRunModalEl = document.getElementById('qa-run-modal');
    var qaRunModalBody = document.getElementById('qa-run-modal-body');
    var qaRunModal = qaRunModalEl ? new bootstrap.Modal(qaRunModalEl) : null;

    function qaRunFieldRow(label, value) {
        var row = document.createElement('div');
        row.className = 'qa-run-row';
        var dt = document.createElement('span');
        dt.className = 'qa-run-label text-muted';
        dt.textContent = label;
        var dd = document.createElement('span');
        dd.className = 'qa-run-value';
        dd.textContent = (value === null || value === undefined || value === '') ? '-' : String(value);
        if (dd.textContent === '-') dd.classList.add('text-muted');
        row.appendChild(dt);
        row.appendChild(dd);
        return row;
    }

    function qaRunSection(title) {
        var section = document.createElement('div');
        section.className = 'qa-run-section';
        var head = document.createElement('div');
        head.className = 'qa-run-section-title';
        head.textContent = title;
        section.appendChild(head);
        return section;
    }

    function renderQaRunDetail(run) {
        qaRunModalBody.innerHTML = '';

        // 完整问题
        var querySec = qaRunSection('完整问题');
        var queryDiv = document.createElement('div');
        queryDiv.className = 'qa-run-query';
        queryDiv.textContent = run.query || '-';
        querySec.appendChild(queryDiv);
        qaRunModalBody.appendChild(querySec);

        // 基本信息
        var infoSec = qaRunSection('基本信息');
        infoSec.appendChild(qaRunFieldRow('时间', run.created_at));
        infoSec.appendChild(qaRunFieldRow('状态', run.status_label));
        infoSec.appendChild(qaRunFieldRow('研究方向', run.direction_label));
        infoSec.appendChild(qaRunFieldRow('意图分类', run.intent_category));
        infoSec.appendChild(qaRunFieldRow('回答模式', run.answer_mode));
        infoSec.appendChild(qaRunFieldRow('联网搜索', run.include_web ? '开启' : '关闭'));
        infoSec.appendChild(qaRunFieldRow('缓存命中', run.cache_hit ? '是' : '否'));
        infoSec.appendChild(qaRunFieldRow('无上下文', run.no_context ? '是' : '否'));
        infoSec.appendChild(qaRunFieldRow('request_id', run.request_id));
        qaRunModalBody.appendChild(infoSec);

        // 耗时与命中
        var perfSec = qaRunSection('耗时与命中');
        perfSec.appendChild(qaRunFieldRow('检索耗时', run.retrieve_ms != null ? run.retrieve_ms + ' ms' : null));
        perfSec.appendChild(qaRunFieldRow('首 token 耗时', run.first_token_ms != null ? run.first_token_ms + ' ms' : null));
        perfSec.appendChild(qaRunFieldRow('总耗时', run.total_ms != null ? run.total_ms + ' ms' : null));
        perfSec.appendChild(qaRunFieldRow('分块命中', run.chunks_count || 0));
        perfSec.appendChild(qaRunFieldRow('知识卡片命中', run.wiki_count || 0));
        perfSec.appendChild(qaRunFieldRow('论文命中', run.web_papers_count || 0));
        perfSec.appendChild(qaRunFieldRow('网页命中', run.general_web_count || 0));
        if (run.prompt_tokens != null || run.completion_tokens != null) {
            perfSec.appendChild(qaRunFieldRow('Token 用量', (run.prompt_tokens || 0) + ' / ' + (run.completion_tokens || 0)));
        }
        qaRunModalBody.appendChild(perfSec);

        // 实际使用的资料
        var ctxSec = qaRunSection('本次回答使用的资料（' + (run.context_titles ? run.context_titles.length : 0) + ' 条）');
        if (run.context_titles && run.context_titles.length > 0) {
            var ctxList = document.createElement('ul');
            ctxList.className = 'qa-run-list mb-0';
            run.context_titles.forEach(function (title) {
                var li = document.createElement('li');
                li.textContent = title;
                ctxList.appendChild(li);
            });
            ctxSec.appendChild(ctxList);
        } else {
            var ctxEmpty = document.createElement('p');
            ctxEmpty.className = 'text-muted small mb-0';
            ctxEmpty.textContent = '未使用检索资料（或无命中）。';
            ctxSec.appendChild(ctxEmpty);
        }
        qaRunModalBody.appendChild(ctxSec);

        // 生成后校验
        var valSec = qaRunSection('生成后校验');
        if (run.validation_passed === true) {
            var okP = document.createElement('p');
            okP.className = 'text-success small mb-0';
            okP.textContent = '✓ 校验通过';
            valSec.appendChild(okP);
        } else if (run.validation_passed === false) {
            var badP = document.createElement('p');
            badP.className = 'text-danger small mb-1';
            badP.textContent = '✗ 校验未通过，发现 ' + (run.validation_issues ? run.validation_issues.length : 0) + ' 个问题：';
            valSec.appendChild(badP);
            var issueList = document.createElement('ul');
            issueList.className = 'qa-run-list mb-0';
            (run.validation_issues || []).forEach(function (issue) {
                var li = document.createElement('li');
                li.textContent = issue;
                issueList.appendChild(li);
            });
            valSec.appendChild(issueList);
        } else {
            var naP = document.createElement('p');
            naP.className = 'text-muted small mb-0';
            naP.textContent = '本次未执行校验（无检索上下文、已停止或校验开关关闭）。';
            valSec.appendChild(naP);
        }
        qaRunModalBody.appendChild(valSec);

        // 错误信息
        if (run.error) {
            var errSec = qaRunSection('错误信息');
            var errDiv = document.createElement('div');
            errDiv.className = 'qa-run-error';
            errDiv.textContent = run.error;
            errSec.appendChild(errDiv);
            qaRunModalBody.appendChild(errSec);
        }
    }

    function openQaRunModalByUrl(url) {
        if (!qaRunModal || !qaRunModalBody) return;
        qaRunModalBody.innerHTML = '';
        var loading = document.createElement('div');
        loading.className = 'qa-run-loading text-center text-muted py-4';
        loading.innerHTML = '<span class="spinner-border spinner-border-sm me-2" role="status"></span>正在加载观测数据…';
        qaRunModalBody.appendChild(loading);
        qaRunModal.show();
        fetch(url, { headers: { 'Accept': 'application/json' } })
            .then(function (resp) {
                if (!resp.ok) throw new Error('HTTP ' + resp.status);
                return resp.json();
            })
            .then(function (run) {
                renderQaRunDetail(run);
            })
            .catch(function () {
                qaRunModalBody.innerHTML = '';
                var errBox = document.createElement('div');
                errBox.className = 'alert alert-danger small mb-0';
                errBox.textContent = '观测数据加载失败，请稍后重试。';
                qaRunModalBody.appendChild(errBox);
            });
    }

    window.openQaRunModal = function (runId) {
        openQaRunModalByUrl('/qa-runs/' + encodeURIComponent(runId) + '/json');
    };
    window.openQaRunModalByRequest = function (requestId) {
        openQaRunModalByUrl('/qa-runs/by-request/' + encodeURIComponent(requestId) + '/json');
    };

    // 历史消息里的"查看观测"按钮（消息区可能经 HTMX 局部刷新，用事件委托）
    document.addEventListener('click', function (e) {
        var target = e.target;
        var btn = target && target.closest ? target.closest('.qa-run-open-btn') : null;
        if (btn && btn.dataset && btn.dataset.requestId) {
            window.openQaRunModalByRequest(btn.dataset.requestId);
        }
    });

    // "存知识库"按钮（事件委托：实时/历史统一走 from-message 接口）
    document.addEventListener('click', function (e) {
        var btn = e.target && e.target.closest ? e.target.closest('.qa-wiki-save-btn') : null;
        if (!btn || btn.disabled || !btn.dataset.messageId) return;
        var mid = btn.dataset.messageId;
        btn.disabled = true;
        btn.textContent = '保存中…';
        fetch('/wiki/analysis/from-message', {
            method: 'POST',
            headers: { 'Content-Type': 'application/json' },
            body: JSON.stringify({ message_id: mid })
        }).then(function (r) {
            if (!r.ok) return r.json().then(function (d) { throw new Error(d.detail || r.status); });
            return r.json();
        }).then(function (d) {
            btn.textContent = '已存卡片';
            var link = document.createElement('a');
            link.href = d.url || ('/wiki/pages/' + d.slug);
            link.className = 'btn btn-link btn-sm p-0 ms-1';
            link.textContent = '查看';
            btn.parentNode.appendChild(link);
        }).catch(function (err) {
            btn.disabled = false;
            btn.textContent = '保存失败，重试';
            console.error('存入知识卡片失败:', err);
        });
    });

    // 回答反馈 👍/👎（事件委托：实时消息带 run_id，历史消息按 request_id 解析）
    document.addEventListener('click', function (e) {
        var btn = e.target && e.target.closest ? e.target.closest('.qa-feedback-btn') : null;
        if (!btn || btn.disabled) return;
        var feedback = btn.dataset.feedback;
        var runId = btn.dataset.runId;
        var reqId = btn.dataset.requestId;
        var group = btn.closest('.qa-feedback-group');

        function renderDone(text) {
            if (group) group.innerHTML = '<span class="text-muted small">已记录反馈：' + text + '</span>';
        }
        function send(rid) {
            fetch('/qa-runs/' + encodeURIComponent(rid) + '/feedback', {
                method: 'POST',
                headers: { 'Content-Type': 'application/json' },
                body: JSON.stringify({ feedback: feedback })
            }).then(function (r) {
                if (!r.ok) throw 0;
                renderDone(feedback === 'helpful' ? '有帮助' : '没帮助');
            }).catch(function () {
                renderDone('反馈失败，请稍后再试');
            });
        }
        if (runId) { send(runId); return; }
        if (reqId) {
            fetch('/qa-runs/by-request/' + encodeURIComponent(reqId) + '/json')
                .then(function (r) { return r.ok ? r.json() : Promise.reject(0); })
                .then(function (d) {
                    if (!d.id) throw 0;
                    send(d.id);
                })
                .catch(function () { renderDone('反馈暂不可用'); });
        }
    });

    /**
     * 精读分析完成后，在消息气泡下方渲染"保存到 Wiki"按钮。
     * 点击后调用 /wiki/analysis/from-message，成功则按钮变为"已保存 · 查看"链接。
     */
    function appendSaveToWikiButton(msgDiv, messageId, title) {
        var bubble = msgDiv.querySelector('.msg-bubble');
        if (!bubble) return;
        // 防重复：同一条消息只加一个按钮
        if (msgDiv.querySelector('.wiki-save-btn-block')) return;

        var block = document.createElement('div');
        block.className = 'wiki-save-btn-block mt-2';

        var btn = document.createElement('button');
        btn.type = 'button';
        btn.className = 'btn btn-sm btn-outline-success';
        btn.innerHTML = '<i class="bi bi-journal-plus me-1"></i>保存为知识卡片';
        btn.onclick = async function () {
            btn.disabled = true;
            btn.innerHTML = '<span class="spinner-border spinner-border-sm me-1"></span>保存中…';
            try {
                var resp = await fetch('/wiki/analysis/from-message', {
                    method: 'POST',
                    headers: { 'Content-Type': 'application/json' },
                    body: JSON.stringify({ message_id: messageId })
                });
                if (resp.ok) {
                    var data = await resp.json();
                    btn.className = 'btn btn-sm btn-success';
                    btn.innerHTML = '<i class="bi bi-check-circle me-1"></i>已保存 · <a href="' + escapeHtml(data.url) + '" target="_blank" class="text-white">前往查看</a>';
                } else {
                    var err = await resp.json().catch(function(){return {};});
                    btn.disabled = false;
                    btn.innerHTML = '<i class="bi bi-journal-plus me-1"></i>保存失败：' + escapeHtml(err.detail || '请重试');
                    btn.className = 'btn btn-sm btn-outline-danger';
                }
            } catch (e) {
                btn.disabled = false;
                btn.innerHTML = '<i class="bi bi-journal-plus me-1"></i>网络错误，请重试';
                btn.className = 'btn btn-sm btn-outline-danger';
            }
        };
        block.appendChild(btn);
        bubble.parentNode.insertBefore(block, bubble.nextSibling);
    }

    // ===== 右侧面板（参考资料 + 产物 两个 tab，统一开合）=====
    var rightPanelUserClosed = false;  // 用户手动收起后，本次会话不再自动弹

    function rightPanelTab(name) {
        document.querySelectorAll('.rightbar-tab').forEach(function (tab) {
            tab.classList.toggle('active', tab.dataset.tab === name);
        });
        var docsPane = document.getElementById('rightbar-pane-docs');
        var artPane = document.getElementById('rightbar-pane-artifacts');
        var filesPane = document.getElementById('rightbar-pane-files');
        var readPane = document.getElementById('rightbar-pane-reading');
        if (docsPane) docsPane.hidden = name !== 'docs';
        if (artPane) artPane.hidden = name !== 'artifacts';
        if (filesPane) filesPane.hidden = name !== 'files';
        if (readPane) readPane.hidden = name !== 'reading';
        // 阅读态给更宽的画布；窄列表态保持 280px
        if (rightbar) rightbar.classList.toggle('reading', name === 'reading');
        if (name === 'files') loadWorkspaceFiles();
    }

    function rightPanelOpen() {
        if (!rightbar) return;
        rightbar.classList.add('expanded');
        if (rightbarExpandBtn) rightbarExpandBtn.classList.remove('visible');
    }

    function rightPanelClose() {
        if (!rightbar) return;
        rightbar.classList.remove('expanded');
        rightPanelUserClosed = true;
        if (rightbarList && rightbarList.children.length > 0 && rightbarExpandBtn) {
            rightbarExpandBtn.classList.add('visible');
        }
    }

    // 事件驱动的自动打开：有引用/产物才开；桌面自动弹一次，手机只亮边缘提示
    function rightPanelEnsureOpen(tab) {
        rightPanelTab(tab);
        if (rightPanelUserClosed) {
            if (rightbarExpandBtn && window.innerWidth <= 768) rightbarExpandBtn.classList.add('visible');
            return;
        }
        if (window.innerWidth <= 768) {
            if (rightbarExpandBtn) rightbarExpandBtn.classList.add('visible');
            return;
        }
        rightPanelOpen();
    }

    // ===== 阅读格（2C）：点文献/网页在右侧打开，聊天不跳走 =====
    var readingViewer = document.getElementById('reading-viewer');
    var readingEmpty = document.getElementById('reading-empty');
    var readingTitle = document.getElementById('reading-title');
    var readingLink = document.getElementById('reading-link');
    var readingBody = document.getElementById('reading-body');

    function openReading(info) {
        if (!readingViewer || !readingBody) return;
        var title = String(info.title || '阅读');
        if (readingTitle) readingTitle.textContent = title;
        if (readingLink) {
            if (info.url) {
                readingLink.href = info.url;
                readingLink.hidden = false;
            } else {
                readingLink.hidden = true;
                readingLink.removeAttribute('href');
            }
        }
        if (readingEmpty) readingEmpty.hidden = true;
        readingViewer.hidden = false;
        readingBody.innerHTML = '<div class="artifact-viewer-loading">加载中…</div>';
        rightPanelTab('reading');
        rightPanelOpen();
        if (info.document_id) {
            // 复用文献分块片段（服务端已做权限校验），避免另造一套正文接口
            fetch('/documents/' + encodeURIComponent(info.document_id) + '/chunks', {
                credentials: 'same-origin'
            }).then(function (resp) {
                if (!resp.ok) throw new Error('HTTP ' + resp.status);
                return resp.text();
            }).then(function (html) {
                readingBody.innerHTML = html;
            }).catch(function () {
                readingBody.textContent = '正文加载失败：可能尚未解析完成或无权访问。';
            });
        } else if (info.text) {
            var pre = document.createElement('pre');
            pre.className = 'reading-text';
            pre.textContent = String(info.text);
            readingBody.innerHTML = '';
            readingBody.appendChild(pre);
        } else if (info.image_b64) {
            // 工作区图片文件（右侧「文件」tab 点击）：base64 直接内嵌显示
            var img = document.createElement('img');
            img.className = 'reading-image';
            img.src = 'data:image/' + (info.image_mime || 'png') + ';base64,' + info.image_b64;
            img.alt = title;
            readingBody.innerHTML = '';
            readingBody.appendChild(img);
        } else {
            readingBody.textContent = '没有可显示的正文，点击“原文”查看来源。';
        }
    }
    window.__openReading = openReading;

    // 拖动调宽（只作用于阅读态；宽度记在本地）
    var rightbarResizer = document.getElementById('rightbar-resizer');
    if (rightbarResizer && rightbar) {
        var storedWidth = 0;
        try {
            storedWidth = parseInt(localStorage.getItem('rightbarReadingWidth') || '0', 10);
        } catch (e) { /* 隐私模式下忽略 */ }
        if (storedWidth >= 320 && storedWidth <= 760) {
            document.documentElement.style.setProperty(
                '--rightbar-reading-width', storedWidth + 'px'
            );
        }
        rightbarResizer.addEventListener('mousedown', function (ev) {
            ev.preventDefault();
            var startX = ev.clientX;
            var startW = rightbar.getBoundingClientRect().width;
            function onMove(e) {
                var w = Math.max(300, Math.min(760, startW + (startX - e.clientX)));
                document.documentElement.style.setProperty(
                    '--rightbar-reading-width', w + 'px'
                );
            }
            function onUp() {
                document.removeEventListener('mousemove', onMove);
                document.removeEventListener('mouseup', onUp);
                document.body.classList.remove('rightbar-resizing');
                try {
                    localStorage.setItem(
                        'rightbarReadingWidth',
                        String(Math.round(rightbar.getBoundingClientRect().width))
                    );
                } catch (e) { /* ignore */ }
            }
            document.body.classList.add('rightbar-resizing');
            document.addEventListener('mousemove', onMove);
            document.addEventListener('mouseup', onUp);
        });
    }

    document.querySelectorAll('.rightbar-tab').forEach(function (tab) {
        tab.addEventListener('click', function () {
            rightPanelTab(tab.dataset.tab);
            rightPanelOpen();
        });
    });

    function renderRightbar(citations) {
        if (!rightbarList || !rightbarEmpty) return;
        if (!citations || citations.length === 0) {
            rightbarList.innerHTML = '';
            rightbarEmpty.style.display = 'flex';
            return;
        }
        rightbarEmpty.style.display = 'none';
        rightbarList.innerHTML = '';
        citations.forEach(function (c) {
            if (!c) return;
            var url = c.url;
            var displayText = '[' + (c.number || '') + '] ' + (c.title || '');
            var container = document.createElement('div');
            container.className = 'rightbar-item';

            var titleDiv = document.createElement('div');
            titleDiv.className = 'rightbar-item-title';
            titleDiv.textContent = displayText;

            var metaDiv = document.createElement('div');
            metaDiv.className = 'rightbar-item-meta';
            var meta = c.type === 'local' ? '本地文献' : (c.type === 'wiki' ? '知识卡片' : '联网论文');
            if (c.document_id) {
                meta += ' · 点击阅读';
            } else if (url && isSafeUrl(url)) {
                meta += ' · 点击查看原文';
            }
            metaDiv.textContent = meta;

            if (c.document_id) {
                // 本地文献：右侧阅读格打开正文，聊天不跳走（2C）
                container.className = 'rightbar-item rightbar-item-read';
                container.appendChild(titleDiv);
                container.appendChild(metaDiv);
                container.addEventListener('click', function () {
                    openReading({title: c.title, document_id: c.document_id});
                });
                rightbarList.appendChild(container);
            } else if (url && isSafeUrl(url)) {
                var a = document.createElement('a');
                a.href = url;
                a.target = '_blank';
                a.rel = 'noopener';
                a.className = 'rightbar-item';
                a.appendChild(titleDiv);
                a.appendChild(metaDiv);
                rightbarList.appendChild(a);
            } else {
                container.appendChild(titleDiv);
                container.appendChild(metaDiv);
                rightbarList.appendChild(container);
            }
        });
        // 有引用时显示展开按钮
        if (window.showRightbarExpand) window.showRightbarExpand();
    }

    // 历史消息的引用按模板结构读取：.src-no 编号、.src-title/.src-title-plain 标题、
    // .src-tag 类型标签；只有结构缺失（旧版字符串引用）时才退回整段文本解析。
    var CITATION_TYPE_BY_TAG = {
        '本地文献': 'local',
        '个人文献': 'local',
        '已审知识库': 'wiki',
        '联网论文': 'web',
        '公开抓取': 'web',
        '知识卡片': 'wiki'
    };

    function parseCitationsFromMsg(msgDiv) {
        var citations = [];
        msgDiv.querySelectorAll('.citation-list li').forEach(function (li) {
            var noEl = li.querySelector('.src-no');
            var titleEl = li.querySelector('.src-title, .src-title-plain');
            var tagEl = li.querySelector('.src-tag');
            var link = li.querySelector('.src-title') || li.querySelector('a');
            var number = noEl ? noEl.textContent.trim() : '';
            var title = titleEl ? titleEl.textContent.trim() : '';
            var tagText = tagEl ? tagEl.textContent.trim() : '';

            if (!titleEl) {
                // 兼容旧版/异常结构：整行文本形如 "[1] 标题 类型标签"
                var text = li.textContent.trim();
                var match = text.match(/^\[(\d+)\]\s*(.*)$/);
                if (!number) number = match ? match[1] : '';
                title = match ? match[2] : text;
                if (tagText && title.slice(-tagText.length) === tagText) {
                    title = title.slice(0, -tagText.length).trim();
                }
            }

            var url = link ? link.getAttribute('href') : null;
            var type = CITATION_TYPE_BY_TAG[tagText] || '';
            if (!type && url) {
                if (url.indexOf('/wiki/') === 0) type = 'wiki';
                else if (url.indexOf('/documents/') === 0) type = 'local';
                else type = 'web';
            }
            if (!type) type = 'local';
            citations.push({ number: number, title: title, url: url, type: type });
        });
        return citations;
    }

    // 每个研究/问答阶段的展开详情（点击行查看）
    function buildResearchStepBody(info) {
        if (info.phase === 'retrieving' && info.queries && info.queries.length) {
            return '检索查询：' + info.queries.join(' · ');
        }
        if (info.phase === 'retrieved' && info.stats) {
            var s = info.stats;
            var text = '证据构成：本地 ' + (s.local_documents || 0) + ' 篇 · 知识卡片 ' +
                (s.wiki_pages || 0) + ' 张 · 公开论文 ' + (s.public_abstracts || 0) +
                ' 篇 · 题录 ' + (s.public_metadata_only || 0) + ' 篇 · 网页 ' +
                (s.web_pages || 0) + ' 条 · 证据 ' + (s.chars || 0) + ' 字符';
            if (info.sources && info.sources.length) {
                var sourceText = info.sources.map(function (item) {
                    var label = item.source || 'source';
                    if (item.query) label += '「' + String(item.query).slice(0, 20) + '」';
                    label += '：' + (item.status || '—');
                    if (item.result_count != null) label += '(' + item.result_count + ')';
                    return label;
                }).join(' · ');
                text += '；来源：' + sourceText;
            }
            return text;
        }
        if (info.phase === 'writing') {
            return '正在基于已收集的证据生成综述正文（流式输出）…';
        }
        if (info.phase === 'screening') {
            return '硬过滤（年份/期刊级别）+ 批量语义匹配，一次调用判全部候选…';
        }
        if (info.phase === 'screened' && info.stats) {
            var ss = info.stats;
            var text = '候选 ' + (ss.input || 0) + ' → 可判 ' + (ss.candidates || 0)
                + ' → 精选 ' + (ss.matched || 0) + ' 篇';
            if (info.fallback) text += '（LLM 暂不可用，按年份回退）';
            return text;
        }
        if (info.phase === 'planning') {
            return '正在分析主题，生成多路互补的检索查询（本地知识库 + 学术搜索 + 网页检索）。';
        }
        if (info.phase === 'planned' && info.params) {
            // 深度研究本次生效的筛选参数（问句解析结果，模块 B 回显）
            var pp = info.params;
            if (!pp.paper_intent) {
                return '非文献调研：跳过学术检索与文献筛选，只走本地知识库 + 通用网页。';
            }
            var rangeText = { '2y': '近 2 年', '5y': '近 5 年', all: '全部年份' }[pp.time_range] || pp.time_range;
            var parts = [
                '精选 ' + (pp.limit || 5) + ' 篇',
                rangeText,
                pp.screen_mode === 'dataset' ? '数据集调研' : '主题综述',
            ];
            if (pp.top_venues_only) parts.push('仅顶刊顶会');
            return '本次筛选参数：' + parts.join(' · ');
        }
        if (info.phase === 'intent' && info.meta) {
            var m = info.meta;
            var parts = [
                '问题类型：' + (m.question_type || m.category || '—'),
                '回答模式：' + (m.answer_mode || '—'),
            ];
            var channels = [];
            if (m.use_local_docs) channels.push('本地文献');
            if (m.use_wiki) channels.push('知识卡片');
            if (m.use_academic_search) channels.push('学术搜索');
            if (m.use_general_web) channels.push('网页');
            if (m.use_full_document) channels.push('全文精读');
            if (channels.length) parts.push('启用检索：' + channels.join(' · '));
            return parts.join('；');
        }
        if (info.phase === 'retrieval' && info.meta) {
            var meta = info.meta;
            var stats = [
                '本地 ' + (meta.chunks_count || 0) + ' 块',
                '知识卡片 ' + (meta.wiki_count || 0) + ' 张',
                '联网论文 ' + (meta.web_papers_count || 0) + ' 篇',
                '网页 ' + (meta.general_web_count || 0) + ' 条',
            ];
            if (meta.retrieve_ms != null) stats.push('检索耗时 ' + meta.retrieve_ms + 'ms');
            if (meta.embedding_degraded) stats.push('语义检索已降级为关键词');
            var text = stats.join(' · ');
            if (meta.titles && meta.titles.length) {
                text += '；命中：' + meta.titles.slice(0, 5).join(' · ');
            }
            return text;
        }
        if (info.phase === 'recommendation' && info.meta) {
            // 推荐筛选漏斗：每一步流失多少篇，展开即可看到为什么没推荐出来
            var rf = info.meta.funnel || {};
            var rparts = [
                '候选 ' + (rf.search_results || 0) + ' 篇',
                '期刊/会议过滤后 ' + (rf.after_venue_filter || 0) + ' 篇',
                '相关性过滤后 ' + (rf.after_relevance || 0) + ' 篇',
            ];
            if (rf.after_zone_filter != null) {
                rparts.push('一二区过滤后 ' + (rf.after_zone_filter || 0) + ' 篇');
            }
            rparts.push('最终入选 ' + (info.meta.selected || 0) + ' 篇');
            if (info.meta.empty_reason) {
                rparts.push('空结果原因：' + info.meta.empty_reason);
            }
            return rparts.join(' · ');
        }
        if (info.phase === 'generation') {
            var gm = info.meta || {};
            return '模型：' + (gm.model || '—') + '；模式：' + (gm.answer_mode || '—');
        }
        if (info.phase === 'agent' && info.meta) {
            // 智能体工具行：参数摘要/结果数/轮次（耗时已上摘要行）
            var am = info.meta;
            var bits = [];
            if (am.args_summary) bits.push('参数：' + am.args_summary);
            if (am.result_count != null) bits.push('结果 ' + am.result_count + ' 条');
            if (am.round) bits.push('第 ' + am.round + ' 轮');
            return bits.join(' · ');
        }
        return '';
    }

    // 统一的步骤渲染：深度研究阶段与快速问答链路共用。
    // 同一「阶段」重复上报时原地更新该行，而不是堆叠新行——后端现在会在
    // 长耗时环节开始前先发一条 running、结束时再发结果，去重后就是
    // 「一行从进行中变成已完成」，这正是用户要的实时感。
    var TRACE_STEP_STATUS_CLASS = {
        running: 'active',
        ok: 'done',
        failed: 'failed',
        degraded: 'degraded',
        timeout: 'failed'
    };

    function _traceStepKey(info) {
        return (info.phase || '') + '|' + (info.step || info.phase || '');
    }

    // 直播轨迹容器：一行摘要 + 默认收起的明细（IDE 式，避免一墙工具卡片）
    function ensureLiveTraj(runId) {
        var box = messages.querySelector('.chat-live-traj[data-run="' + runId + '"]');
        if (!box) {
            box = document.createElement('div');
            box.className = 'chat-live-traj';
            box.dataset.run = runId;
            var summary = document.createElement('div');
            summary.className = 'live-traj-summary';
            summary.textContent = '轨迹 · 0 步';
            summary.addEventListener('click', function () {
                var body = box.querySelector('.live-traj-body');
                if (!body) return;
                body.hidden = !body.hidden;
                box.classList.toggle('open', !body.hidden);
            });
            var body = document.createElement('div');
            body.className = 'live-traj-body';
            // 执行中默认展开：用户要实时看到"AI 在干什么"（2026-11-16 反馈）
            body.hidden = false;
            box.classList.add('open');
            box.appendChild(summary);
            box.appendChild(body);
            messages.appendChild(box);
        }
        return box.querySelector('.live-traj-body');
    }

    function updateLiveTrajSummary(row, info) {
        var box = row.closest('.chat-live-traj');
        if (!box) return;
        var summary = box.querySelector('.live-traj-summary');
        var count = box.querySelectorAll('.chat-research-step').length;
        var stepKey = String(info.step || '');
        var needsAction =
            stepKey.indexOf('confirm:') === 0 || stepKey.indexOf('ask:') === 0;
        var label = (info.meta && info.meta.tool)
            ? info.meta.tool
            : (info.detail || '');
        if (info.status === 'running') {
            summary.textContent = '轨迹 · ' + count + ' 步 · 正在执行 ' + label;
            if (needsAction) {
                var body = box.querySelector('.live-traj-body');
                if (body) {
                    body.hidden = false;
                    box.classList.add('open');
                }
            }
        } else {
            summary.textContent = '轨迹 · ' + count + ' 步';
        }
    }

    function renderTraceStep(info) {
        // 智能体模式：走时间线（工具卡按发生顺序插在叙述之间）
        if ((info.phase || '') === 'agent') {
            // 工作流桥接（F3）：记住本轮 run id，停止键联动取消后台运行
            if (info.meta && info.meta.workflow_run_id) {
                window.activeFlowRunId = String(info.meta.workflow_run_id);
            }
            tlRenderToolCard(info);
            return;
        }
        // 以下为快速问答/深度研究的步骤行（气泡内）
        var isAgent = false;
        var container;
        var runId = window.activeRequestId || 'cur';
        {
            if (!assistant) assistant = appendAssistantMessage();
            var bubble = assistant.msgDiv.querySelector('.msg-bubble');
            var statusBox = bubble.querySelector('.chat-research-status');
            if (!statusBox) {
                statusBox = document.createElement('div');
                statusBox.className = 'chat-research-status';
                bubble.prepend(statusBox);
            }
            container = statusBox;
        }
        // 用户要求不使用 emoji：阶段前缀一律去掉，靠文字与状态符表达
        var phasePrefix = '';

        var key = _traceStepKey(info);
        var row = container.querySelector(
            '[data-step-key="' + key + '"][data-run="' + runId + '"]'
        );
        if (!row) {
            row = document.createElement('details');
            // 类名不能漏：CSS 与"进行中→完成"收尾选择器都依赖 chat-research-step
            row.className = 'chat-research-step' + (isAgent ? ' agent-step-msg' : '');
            row.dataset.stepKey = key;
            row.dataset.phase = info.phase || '';
            row.dataset.run = runId;
            var summary = document.createElement('summary');
            row.appendChild(summary);
            // 快速问答轨迹也装正文（2026-11-14 用户反馈"意图/检索行点开没内容"）：
            // meta 早已随事件下发，此前只给深度研究/智能体渲染，展开自然是空的
            if (
                ['planning', 'planned', 'retrieving', 'retrieved', 'writing', 'intent', 'retrieval', 'recommendation'].indexOf(info.phase || '') !== -1 ||
                isAgent
            ) {
                var body = document.createElement('div');
                body.className = 'chat-research-step-body';
                row.appendChild(body);
            }
            container.appendChild(row);
        }
        // 状态按事件真实取值：失败/降级用醒目样式，不再一律标成"完成"
        var statusClass = TRACE_STEP_STATUS_CLASS[info.status] || 'active';
        row.classList.remove('active', 'done', 'failed', 'degraded');
        row.classList.add(statusClass);
        var rowSummary = row.querySelector('summary');
        var text = phasePrefix + (info.detail || '处理中…');
        if (isAgent && info.meta && info.meta.ms != null) {
            text += ' · ' + (info.meta.ms >= 1000
                ? (Math.round(info.meta.ms / 100) / 10) + 's'
                : info.meta.ms + 'ms');
        }
        // 智能体步骤用左侧状态点表达状态，文本里去掉 ✔/✕/△，界面更干净
        if (isAgent) {
            text = text.replace(/^[✔✕△]\s*/, '');
            if (info.meta && info.meta.tool) row.dataset.tool = String(info.meta.tool);
        } else if (statusClass === 'done' && text.indexOf('✔') !== 0) {
            text = '✔ ' + text;
        } else if (statusClass === 'failed' && text.indexOf('✕') !== 0) {
            text = '✕ ' + text;
        } else if (statusClass === 'degraded' && text.indexOf('△') !== 0) {
            text = '△ ' + text;
        }
        rowSummary.textContent = text;
        var rowBody = row.querySelector('.chat-research-step-body');
        if (rowBody) rowBody.textContent = buildResearchStepBody(info);
        // 确认交互行（PPT 批次2）：run_code 执行前渲染 [允许执行][拒绝]；
        // 后续同键状态帧（ok/failed）到达时移除按钮
        if (isAgent) {
            updateLiveTrajSummary(row, info);
        }
        var stepKey = String(info.step || '');
        if (stepKey.indexOf('ask:') === 0) {
            if (info.status === 'running' && info.meta && info.meta.options) {
                row.setAttribute('open', '');
                renderAskOptions(row, info);
            } else {
                var oldOpts = row.querySelector('.confirm-buttons');
                if (oldOpts) oldOpts.remove();
            }
        }
        if (stepKey.indexOf('confirm:') === 0) {
            if (info.status === 'running') {
                row.setAttribute('open', '');
                renderConfirmButtons(row, info);
            } else {
                var oldBtns = row.querySelector('.confirm-buttons');
                if (oldBtns) oldBtns.remove();
            }
        }
        // 新一步开始 = 之前的进行中行收尾（仅收尾 running 行，失败行保持原样）
        // 新一步开始 = 之前的进行中行收尾（快速/深度模式收尾气泡内行；agent 模式收尾本 run 的行）
        var closeScope = isAgent
            ? document.querySelectorAll('#messages .chat-live-traj .chat-research-step.active')
            : statusBox.querySelectorAll('.chat-research-step.active');
        closeScope.forEach(function (el) {
            if (el !== row) {
                el.classList.remove('active');
                el.classList.add('done');
            }
        });
        if (autoScrollEnabled) scrollToBottom();
    }

    // ask_user 选项行：问题 + 2-4 个选项按钮 → POST /ask（回路批次4）
    function renderAskOptions(row, info) {
        if (row.querySelector('.confirm-buttons')) return;
        var meta = info.meta || {};
        var seq = meta.idx != null ? meta.idx : 0;
        var box = document.createElement('div');
        box.className = 'confirm-buttons ask-buttons';
        var q = document.createElement('span');
        q.className = 'confirm-tip';
        q.textContent = info.detail || '';
        box.appendChild(q);
        var optBox = document.createElement('div');
        optBox.className = 'ask-options';
        (meta.options || []).forEach(function (opt, i) {
            var btn = document.createElement('button');
            btn.type = 'button';
            btn.className = 'ask-option';
            var idx0 = document.createElement('span');
            idx0.className = 'ask-idx';
            idx0.textContent = (i + 1) + '.';
            var lab0 = document.createElement('span');
            lab0.className = 'ask-label';
            lab0.textContent = opt;
            btn.appendChild(idx0);
            btn.appendChild(lab0);
            btn.addEventListener('click', function () {
                var convId = getConversationId();
                var reqId = window.activeRequestId || window.lastRequestId;
                if (!convId || !reqId) {
                    tip.textContent = '连接已结束，请重新提问后再确认';
                    box.querySelectorAll('.confirm-btn').forEach(function (b) { b.disabled = true; });
                    return;
                }
                optBox.querySelectorAll('button').forEach(function (b) { b.disabled = true; });
                fetch(
                    '/chat/conversations/' + convId + '/ask?request_id='
                    + encodeURIComponent(reqId) + '&seq=' + seq
                    + '&choice=' + encodeURIComponent(opt),
                    { method: 'POST' }
                ).then(function (resp) {
                    if (resp.ok) {
                        q.textContent = '已选择：' + opt;
                    } else {
                        q.textContent = '提交失败（可能已超时）';
                        optBox.querySelectorAll('button').forEach(function (b) { b.disabled = false; });
                    }
                }).catch(function () {
                    q.textContent = '网络错误，请重试';
                    optBox.querySelectorAll('button').forEach(function (b) { b.disabled = false; });
                });
            });
            optBox.appendChild(btn);
        });
        box.appendChild(optBox);
        row.appendChild(box);
    }

    // 输入框上方的常驻确认条：不依赖时间线折叠卡，等待用户操作时始终可见
    function hideConfirmBanner() {
        var banner = document.getElementById('chat-confirm-banner');
        if (banner) banner.hidden = true;
    }
    function showConfirmBanner(kind, info) {
        var banner = document.getElementById('chat-confirm-banner');
        var textEl = document.getElementById('chat-confirm-text');
        var actionsEl = document.getElementById('chat-confirm-actions');
        if (!banner || !textEl || !actionsEl) return;
        var meta = info.meta || {};
        var seq = meta.idx != null ? meta.idx : 0;
        var convId = getConversationId();
        var reqId = window.activeRequestId || window.lastRequestId;
        banner.classList.toggle('ask-mode', kind !== 'confirm');
        actionsEl.classList.toggle('ask-options', kind !== 'confirm');
        textEl.textContent = kind === 'confirm'
            ? ('需要你确认执行：' + (meta.args_summary || '在沙箱执行代码'))
            : (info.detail || '请选择下一步');
        actionsEl.textContent = '';
        function addBtn(label, cls, handler) {
            var btn = document.createElement('button');
            btn.type = 'button';
            btn.className = 'confirm-btn ' + cls;
            btn.textContent = label;
            btn.addEventListener('click', function () {
                if (!convId || !reqId) {
                    textEl.textContent = '连接已结束，请重新提问后再操作';
                    return;
                }
                actionsEl.querySelectorAll('button').forEach(function (b) { b.disabled = true; });
                handler(convId, reqId, seq).then(function (ok) {
                    if (ok) {
                        banner.hidden = true;
                    } else {
                        textEl.textContent = '操作失败（任务可能已结束或超时），请重新提问';
                    }
                });
            });
            actionsEl.appendChild(btn);
        }
        if (kind === 'confirm') {
            addBtn('允许执行', 'confirm-allow', function (cid, rid, sq) {
                return fetch('/chat/conversations/' + cid + '/confirm?request_id='
                    + encodeURIComponent(rid) + '&seq=' + sq + '&allow=true',
                    { method: 'POST' }).then(function (r) { return r.ok; })
                    .catch(function () { return false; });
            });
            addBtn('拒绝', 'confirm-deny', function (cid, rid, sq) {
                return fetch('/chat/conversations/' + cid + '/confirm?request_id='
                    + encodeURIComponent(rid) + '&seq=' + sq + '&allow=false',
                    { method: 'POST' }).then(function (r) { return r.ok; })
                    .catch(function () { return false; });
            });
        } else {
            // ask 选项（2026-11-20 重做）：不复用危险确认的黄条/绿实心按钮，
            // 改为产品主色描边的选项列表（序号 + 左对齐 + hover/选中态）
            banner.classList.add('ask-mode');
            actionsEl.classList.add('ask-options');
            (meta.options || []).forEach(function (opt, i) {
                var btn = document.createElement('button');
                btn.type = 'button';
                btn.className = 'ask-option';
                var idx = document.createElement('span');
                idx.className = 'ask-idx';
                idx.textContent = (i + 1) + '.';
                var label = document.createElement('span');
                label.className = 'ask-label';
                label.textContent = opt;
                btn.appendChild(idx);
                btn.appendChild(label);
                btn.addEventListener('click', function () {
                    if (!convId || !reqId) {
                        textEl.textContent = '连接已结束，请重新提问后再选择';
                        return;
                    }
                    actionsEl.querySelectorAll('button').forEach(function (b) { b.disabled = true; });
                    btn.classList.add('selected');
                    fetch('/chat/conversations/' + convId + '/ask?request_id='
                        + encodeURIComponent(reqId) + '&seq=' + seq
                        + '&choice=' + encodeURIComponent(opt),
                        { method: 'POST' }).then(function (r) {
                            if (r.ok) {
                                banner.hidden = true;
                            } else {
                                textEl.textContent = '提交失败（可能已超时），请重新提问';
                            }
                        }).catch(function () {
                            textEl.textContent = '网络错误，请重试';
                            actionsEl.querySelectorAll('button').forEach(function (b) { b.disabled = false; });
                        });
                });
                actionsEl.appendChild(btn);
            });
        }
        banner.hidden = false;
    }

    // 确认按钮行：允许/拒绝 → POST 确认接口；按钮置灰防重复点击
    function renderConfirmButtons(row, info) {
        if (row.querySelector('.confirm-buttons')) return;
        var meta = info.meta || {};
        var seq = meta.idx != null ? meta.idx : 0;
        var box = document.createElement('div');
        box.className = 'confirm-buttons';
        var tip = document.createElement('span');
        tip.className = 'confirm-tip';
        tip.textContent = meta.args_summary ? '将执行：' + meta.args_summary : '即将在沙箱执行代码';
        box.appendChild(tip);
        [['允许执行', true, 'confirm-allow'], ['拒绝', false, 'confirm-deny']].forEach(function (pair) {
            var btn = document.createElement('button');
            btn.type = 'button';
            btn.className = 'confirm-btn ' + pair[2];
            btn.textContent = pair[0];
            btn.addEventListener('click', function () {
                var convId = getConversationId();
                var reqId = window.activeRequestId || window.lastRequestId;
                if (!convId || !reqId) {
                    // 这里的作用域里只有 tip/box（q/optBox 属于 ask 选项分支，引用会抛 ReferenceError）
                    tip.textContent = '连接已结束，请重新提问后再执行';
                    box.querySelectorAll('.confirm-btn').forEach(function (b) { b.disabled = true; });
                    return;
                }
                box.querySelectorAll('.confirm-btn').forEach(function (b) { b.disabled = true; });
                fetch(
                    '/chat/conversations/' + convId + '/confirm?request_id='
                    + encodeURIComponent(reqId) + '&seq=' + seq + '&allow=' + pair[1],
                    { method: 'POST' }
                ).then(function (resp) {
                    if (resp.ok) {
                        tip.textContent = pair[1] ? '已允许，正在执行…' : '已拒绝';
                    } else {
                        tip.textContent = '任务可能已结束或超时，请重新提问';
                        box.querySelectorAll('.confirm-btn').forEach(function (b) { b.disabled = true; });
                    }
                }).catch(function () {
                    tip.textContent = '网络错误，请重试';
                    box.querySelectorAll('.confirm-btn').forEach(function (b) { b.disabled = false; });
                });
            });
            box.appendChild(btn);
        });
        row.appendChild(box);
    }

    // [STATUS] 事件接入：更新当前进行中那一行的文字（那十几秒等待期最缺的反馈）
    function updateActiveTraceDetail(text) {
        if (!assistant || !text) return;
        var active = assistant.msgDiv.querySelector('.chat-research-step.active');
        if (!active) return;
        var summary = active.querySelector('summary');
        if (!summary) return;
        if (!active.dataset.prefix) {
            // 记住这一行的原始前缀（图标+首个说明），后续状态文字覆盖而非叠加
            active.dataset.prefix = (summary.textContent || '').replace(/^(✔|✕|△)\s*/, '');
        }
        summary.textContent = active.dataset.prefix + ' · ' + text;
    }

    // 收尾：不做二次加工——把流式期间的原始行原样收进「执行过程」折叠面板，
    // 默认收起；逐步的详细结果（模型/命中标题/校验问题等）在观测页查看。
    // 收尾：不做二次加工——把流式期间的原始行原样收进「执行过程」折叠面板，
    // 默认收起；逐步的详细结果（模型/命中标题/校验问题等）在观测页查看。
    // 兼容缓存命中路径（无 [STEPS] 事件）：总耗时回退用 [RUN] 里的数据。
    function renderFinalPipelineSteps(msgDiv, payload, run) {
        if (!msgDiv) return;
        var bubble = msgDiv.querySelector('.msg-bubble');
        if (!bubble) return;
        var statusBox = bubble.querySelector('.chat-research-status');
        if (!statusBox || !statusBox.querySelector('.chat-research-step')) return;
        if (statusBox.querySelector('.pipeline-steps-panel')) return;  // 防重复渲染

        var totalMs = (payload && payload.total_ms != null) ? payload.total_ms
            : (run && run.total_ms != null) ? run.total_ms : null;
        var stepCount = (payload && payload.steps.length) ? payload.steps.length : 0;
        var summaryText = '轨迹';
        if (stepCount) summaryText += ' · ' + stepCount + ' 步';
        if (totalMs != null) {
            summaryText += totalMs < 1000
                ? ' · ' + totalMs + ' ms'
                : ' · ' + (Math.round(totalMs / 100) / 10) + ' 秒';
        }

        var panel = document.createElement('details');
        panel.className = 'pipeline-steps-panel';
        var summary = document.createElement('summary');
        summary.textContent = summaryText;
        panel.appendChild(summary);
        // 流式期间的原始行原样移入（是什么就保留什么）；
        // 行收拢成单行（思考面板式），失败/降级行保持展开一眼可见
        while (statusBox.firstChild) panel.appendChild(statusBox.firstChild);
        panel.querySelectorAll('details.chat-research-step').forEach(function (row) {
            if (!row.classList.contains('failed') && !row.classList.contains('degraded')) {
                row.removeAttribute('open');
            }
        });
        // 保持在回答上方（与执行中位置一致，2026-11-16 用户明确要求）：
        // statusBox 本身 prepend 在气泡顶部，收尾原地收起为一行
        statusBox.appendChild(panel);
    }

    // 工作模式收尾：把散在消息流顶层的实时步骤行折叠成一条「轨迹」，
    // 默认收起（IDE 式），点开看每步；历史消息由模板自带折叠。
    function collapseAgentTrace(msgDiv, runInfo) {
        var rows = Array.prototype.slice.call(
            document.querySelectorAll('#messages .chat-live-traj .chat-research-step')
        );
        if (!rows.length) {
            rows = Array.prototype.slice.call(
                document.querySelectorAll('#messages > .chat-research-step')
            );
        }
        if (!rows.length) return;
        var panel = document.createElement('details');
        panel.className = 'msg-traj';
        var summary = document.createElement('summary');
        var totalMs = (runInfo && runInfo.total_ms != null) ? runInfo.total_ms : null;
        var text = '轨迹 · ' + rows.length + ' 步';
        if (totalMs != null) {
            text += ' · ' + (Math.round(totalMs / 100) / 10) + ' 秒';
        }
        summary.textContent = text;
        panel.appendChild(summary);
        rows.forEach(function (row) {
            row.removeAttribute('open');
            row.classList.remove('agent-step-msg');
            panel.appendChild(row);
        });
        var liveBox = document.querySelector('#messages .chat-live-traj');
        if (liveBox) liveBox.remove();
        // 收尾时保持在**答案上方**（与执行中位置一致，2026-11-16 用户明确要求）：
        // 收起成一行后原地显示，不再跳到回答下方
        if (msgDiv && msgDiv.parentNode) {
            msgDiv.parentNode.insertBefore(panel, msgDiv);
        } else {
            messages.appendChild(panel);
        }
    }

    // 测试钩子：供容器内 Playwright 验证渲染管线（不影响正常使用）
    window.__renderMarkdown = renderMarkdown;

    function isNearBottom() {
        return messagesArea.scrollHeight - messagesArea.scrollTop - messagesArea.clientHeight <= 50;
    }

    messagesArea.addEventListener('scroll', function () {
        autoScrollEnabled = isNearBottom();
    });

    queryInput.addEventListener('input', function () {
        this.style.height = 'auto';
        this.style.height = Math.min(this.scrollHeight, 140) + 'px';
        // 用户手动改字了：之前的「重生成/模式切换」跳过用户气泡的标记作废，
        // 否则这次提问既不会显示气泡、也不会落库（刷新后消息消失）。
        window.skipUserMessageOnce = false;
    });

    // ===== 斜杠命令菜单（IDE 式）：输入 / 弹出快捷命令与技能选择 =====
    var slashMenu = document.createElement('div');
    slashMenu.className = 'slash-menu';
    slashMenu.hidden = true;
    document.body.appendChild(slashMenu);
    var slashState = { open: false, items: [], active: 0, catalog: null, workflows: null, flows: null };

    function slashBuildItems(filter) {
        var items = MODE_PRESET_LIST.map(function (p) {
            return { type: 'cmd', label: '切换到' + p.label, value: p.key };
        });
        (slashState.workflows || []).forEach(function (w) {
            items.push({
                type: 'workflow',
                name: w.name,
                label: w.label || '工作流',
                value: w.name,
            });
        });
        // DAG 流程（F3 桥接）：工作模式里可选工作流/多智能体，选中插入 /命令
        if (chatMode === 'agent') {
            (slashState.flows || []).forEach(function (f) {
                items.push({
                    type: 'flow',
                    name: f.name,
                    label: f.title || f.label || '流程',
                    value: f.name,
                });
            });
        }
        (slashState.catalog || []).forEach(function (c) {
            items.push({
                type: 'skill',
                name: c.name,
                label: c.label || '科研技能',
                value: '请先 load_skill 加载 ' + c.name + ' 技能，按其方法论完成下面的任务：',
            });
        });
        if (!filter) return items;
        return items.filter(function (it) {
            return (it.label + ' ' + (it.name || '')).toLowerCase().indexOf(filter) !== -1;
        });
    }

    function slashShow() {
        var filter = queryInput.value.slice(1).trim().toLowerCase();
        if (slashState.catalog === null || slashState.workflows === null) {
            fetch('/chat/skills').then(function (r) { return r.json(); }).then(function (data) {
                slashState.catalog = data.skills || [];
                slashState.workflows = data.workflows || [];
                slashState.flows = data.flows || [];
                if (slashState.open) slashRender(filter);
            }).catch(function () { slashState.catalog = []; slashState.workflows = []; slashState.flows = []; });
        }
        slashState.open = true;
        slashRender(filter);
        var rect = queryInput.getBoundingClientRect();
        slashMenu.style.left = Math.max(8, rect.left) + 'px';
        slashMenu.style.bottom = (window.innerHeight - rect.top + 8) + 'px';
    }

    function slashRender(filter) {
        slashState.items = slashBuildItems(filter);
        slashState.active = 0;
        slashMenu.innerHTML = '';
        if (!slashState.items.length) {
            slashMenu.innerHTML = '<div class="slash-empty">没有匹配的命令/技能</div>';
        }
        slashState.items.forEach(function (it, i) {
            var item = document.createElement('div');
            item.className = 'slash-item' + (i === slashState.active ? ' active' : '');
            var icon = document.createElement('i');
            icon.className = it.type === 'cmd' ? 'bi bi-shuffle' : (it.type === 'workflow' ? 'bi bi-diagram-3' : (it.type === 'flow' ? 'bi bi-diagram-2' : 'bi bi-lightbulb'));
            item.appendChild(icon);
            var txt = document.createElement('span');
            txt.className = 'slash-item-label';
            txt.textContent = it.type === 'cmd' ? it.label : it.name + ' · ' + it.label;
            item.appendChild(txt);
            item.addEventListener('click', function () { slashPick(i); });
            slashMenu.appendChild(item);
        });
        slashMenu.hidden = false;
        // 过滤结果变化后回到顶部，保证第一项可见（配合上下键滚动跟随）
        slashMenu.scrollTop = 0;
    }

    function slashPick(i) {
        var it = slashState.items[i];
        if (!it) return;
        slashHide();
        if (it.type === 'cmd') {
            // 生成中不允许切换模式：正在收的流仍按旧模式跑，切换只会让界面与
            // 实际行为不一致（模式胶囊同样受 submitLocked 保护）
            if (window.activeEventSource || window.preSSEActive) {
                if (typeof showToast === 'function') showToast('生成中不能切换模式，请先停止', 'info');
                return;
            }
            chatMode = it.value;
            try { localStorage.setItem('chatMode', chatMode); } catch (e) { /* 同上 */ }
            syncModeUI();
            queryInput.focus();
            return;
        }
        queryInput.value = '/' + it.name + ' ';
        queryInput.focus();
        queryInput.dispatchEvent(new Event('input'));
    }

    function slashHide() {
        slashState.open = false;
        slashMenu.hidden = true;
    }

    function slashHandleKey(e) {
        if (!slashState.open) return false;
        if (e.key === 'ArrowDown' || e.key === 'ArrowUp') {
            e.preventDefault();
            var delta = e.key === 'ArrowDown' ? 1 : -1;
            slashState.active = (slashState.active + delta + slashState.items.length) % slashState.items.length;
            var rows = slashMenu.querySelectorAll('.slash-item');
            rows.forEach(function (el, i) {
                el.classList.toggle('active', i === slashState.active);
            });
            // 选中项跟随滚动：列表超过 max-height 时，高亮项要滚进可视区
            // （2026-11-15 用户反馈：上下键切换了但列表不动，看不到选中项）
            var activeEl = rows[slashState.active];
            if (activeEl && activeEl.scrollIntoView) {
                activeEl.scrollIntoView({ block: 'nearest' });
            }
            return true;
        }
        if (e.key === 'Enter' || e.key === 'Tab') {
            e.preventDefault();
            slashPick(slashState.active);
            return true;
        }
        if (e.key === 'Escape') {
            e.preventDefault();
            slashHide();
            return true;
        }
        return false;
    }

    document.addEventListener('click', function (e) {
        if (slashState.open && !slashMenu.contains(e.target) && e.target !== queryInput) {
            slashHide();
        }
    });


    queryInput.addEventListener('keydown', function (e) {
        if (e.isComposing) return;
        if (slashHandleKey(e)) return;  // 斜杠菜单打开时，方向键/回车/Esc 由菜单接管
        if (e.key === 'Enter' && !e.shiftKey) {
            e.preventDefault();
            slashHide();
            form.dispatchEvent(new Event('submit'));
        }
    });
    queryInput.addEventListener('input', function () {
        var v = queryInput.value;
        // 只在"正在敲技能名"时弹菜单：/ 开头、未换行、且 / 后没有空格
        // （选中技能后插入 "/name "，敲空格即进入任务描述，菜单自然收起）
        if (
            v.charAt(0) === '/' &&
            v.indexOf('\n') === -1 &&
            v.indexOf(' ') === -1 &&
            v.length <= 40
        ) {
            slashShow();
        } else if (slashState.open) {
            slashHide();
        }
    });

    // 程序化滚动必须是"瞬时"的：.chat-messages-area 带 CSS scroll-behavior:smooth，
    // 直接改 scrollTop 会平滑滚动，滚动监听在动画中途读到"不在底部"就会把
    // 自动滚动关掉。临时切 auto，赋值后恢复原值。
    function scrollToBottom() {
        if (!messagesArea) return;
        var prevBehavior = messagesArea.style.scrollBehavior;
        messagesArea.style.scrollBehavior = 'auto';
        messagesArea.scrollTop = messagesArea.scrollHeight;
        messagesArea.style.scrollBehavior = prevBehavior;
    }

    // 打开会话/刷新时定位到最新消息。
    // 刷新时浏览器会恢复上次滚动位置（常在顶部），这里关掉恢复；并在布局
    // 稳定期（字体/图表/公式渲染让高度变化）持续贴底，用户一滚动就停手。
    if ('scrollRestoration' in history) history.scrollRestoration = 'manual';
    var _pinUntil = 0;
    function _pinBottom(force) {
        if (!messagesArea) return;
        if (!force && Date.now() > _pinUntil) return;
        messagesArea.scrollTop = messagesArea.scrollHeight;
    }
    function pinToLatestOnLoad() {
        _pinUntil = Date.now() + 1500;
        _pinBottom(true);
        requestAnimationFrame(function () { _pinBottom(true); });
        setTimeout(function () { _pinBottom(true); }, 120);
        setTimeout(function () { _pinBottom(true); }, 600);
    }
    ['wheel', 'touchstart', 'keydown'].forEach(function (name) {
        window.addEventListener(name, function () { _pinUntil = 0; }, { passive: true });
    });
    window.addEventListener('load', pinToLatestOnLoad);
    if (document.fonts && document.fonts.ready) {
        document.fonts.ready.then(function () { _pinBottom(false); });
    }
    if (window.ResizeObserver && messages) {
        var _pinObserver = new ResizeObserver(function () { _pinBottom(false); });
        _pinObserver.observe(messages);
        setTimeout(function () { _pinObserver.disconnect(); }, 1800);
    }
    pinToLatestOnLoad();

    function getConversationId() {
        return chatTheme.getAttribute('data-conversation-id') ||
               new URLSearchParams(window.location.search).get('conversation_id');
    }

    // 知识图谱等入口的预填问题（?q=）：只填入输入框不自动发送，避免意外消耗额度
    var prefillQuery = new URLSearchParams(window.location.search).get('q');
    if (prefillQuery) {
        var queryBox = document.getElementById('query');
        if (queryBox) {
            queryBox.value = prefillQuery.slice(0, 2000);
            queryBox.focus();
        }
    }

    function setConversationId(id) {
        if (!id) return;
        chatTheme.setAttribute('data-conversation-id', id);
        var url = new URL(window.location.href);
        url.searchParams.set('conversation_id', id);
        window.history.replaceState({}, '', url.toString());
    }

    function updateActiveConversation(id) {
        if (!convList) return;
        convList.querySelectorAll('.conv-item').forEach(function (item) {
            var href = item.getAttribute('href') || '';
            item.classList.toggle('active', href.indexOf('conversation_id=' + id) !== -1);
        });
    }

    function updateWelcomeState() {
        if (messages.children.length > 0) {
            chatTheme.classList.add('has-messages');
        syncChatEmptyState();
            syncChatEmptyState();
        }
    }

    function wireCopyButton(msgDiv) {
        var copyBtn = msgDiv.querySelector('.copy-btn');
        if (copyBtn) {
            copyBtn.addEventListener('click', function () {
                var contentEl = msgDiv.querySelector('.msg-content');
                copyQuietly(getMessageCopyText(contentEl), copyBtn);
            });
        }
    }

    function copyQuietly(text, button) {
        if (!text) return;

        function markCopied() {
            button.classList.add('copy-success');
            button.setAttribute('aria-label', '复制成功');
            window.setTimeout(function () {
                button.classList.remove('copy-success');
                button.setAttribute('aria-label', '复制');
            }, 900);
        }

        function fallbackCopy() {
            var textarea = document.createElement('textarea');
            textarea.value = text;
            textarea.style.position = 'fixed';
            textarea.style.opacity = '0';
            document.body.appendChild(textarea);
            textarea.select();
            try {
                document.execCommand('copy');
                markCopied();
            } catch (_) {
                showToast('复制失败，请手动复制', 'error');
            }
            document.body.removeChild(textarea);
        }

        if (!navigator.clipboard) {
            fallbackCopy();
            return;
        }
        navigator.clipboard.writeText(text).then(markCopied).catch(fallbackCopy);
    }

    /**
     * 提取消息文本用于复制：保留段落/列表/代码块换行（innerText 自带块级换行），
     * 只把连续空行归一成一个空行，避免粘贴后出现大段空白。
     */
    function getMessageCopyText(contentEl) {
        if (!contentEl) return '';
        var text = contentEl.innerText || contentEl.textContent || '';
        return text
            .replace(/\r\n?/g, '\n')
            .replace(/[ \t]+\n/g, '\n')
            .replace(/\n{3,}/g, '\n\n')
            .trim();
    }

    /**
     * 提取消息文本用于回填提问框：所有空白压成单个空格（旧行为，避免多行提问）。
     */
    function getMessageCollapsedText(contentEl) {
        if (!contentEl) return '';
        var text = contentEl.innerText || contentEl.textContent || '';
        return text.replace(/\s+/g, ' ').trim();
    }

    // 结论先行（P3）：给回答的首个段落加引导样式；首个元素不是段落时不动
    function markLeadParagraph(root) {
        if (!root) return;
        var first = root.firstElementChild;
        while (first && !(first.textContent || '').trim()) first = first.nextElementSibling;
        if (!first || first.tagName !== 'P') return;
        var text = (first.textContent || '').trim();
        if (text && text.length <= 80) first.classList.add('answer-lead');
    }

    // AgentLens 执行轨迹（阶段 4.1）：[RUN] 带 agentlens_trace_id 时显示右上角按钮，
    // 点击从右侧滑出抽屉内嵌 AgentLens 详情页（?embed=1 隐藏平台侧边栏）。
    // 服务端地址可配：页面里提前设 window.__AGENTLENS_PUBLIC_URL 即可覆盖默认值。
    var AGENTLENS_PUBLIC_URL = window.__AGENTLENS_PUBLIC_URL || 'http://127.0.0.1:8800';
    var lastAgentlensTraceId = null;

    function showAgentlensTrace(traceId) {
        if (!traceId) return;
        lastAgentlensTraceId = String(traceId);
        var btn = document.getElementById('agentlens-trace-btn');
        if (btn) btn.hidden = false;
    }

    function resetAgentlensTrace() {
        lastAgentlensTraceId = null;
        closeAgentlensDrawer();
    }

    function openAgentlensDrawer() {
        var drawer = document.getElementById('agentlens-drawer');
        var frame = document.getElementById('agentlens-trace-frame');
        if (!drawer || !frame) return;
        if (lastAgentlensTraceId) {
            frame.src = AGENTLENS_PUBLIC_URL + '/traces/'
                + encodeURIComponent(lastAgentlensTraceId) + '?embed=1';
        } else {
            // 无本轮轨迹（如刷新或浏览历史会话）时直接打开 yanshu 的历史轨迹列表
            frame.src = AGENTLENS_PUBLIC_URL + '/traces?project=yanshu&embed=1';
        }
        drawer.hidden = false;
    }

    function closeAgentlensDrawer() {
        var drawer = document.getElementById('agentlens-drawer');
        if (!drawer) return;
        drawer.hidden = true;
        var frame = document.getElementById('agentlens-trace-frame');
        if (frame) frame.src = 'about:blank';
    }

    (function bindAgentlensDrawer() {
        var btn = document.getElementById('agentlens-trace-btn');
        if (btn) btn.addEventListener('click', openAgentlensDrawer);
        var closeBtn = document.getElementById('agentlens-drawer-close');
        if (closeBtn) closeBtn.addEventListener('click', closeAgentlensDrawer);
        document.addEventListener('keydown', function (e) {
            if (e.key === 'Escape') closeAgentlensDrawer();
        });
    })();

    // 安全交付与执行体检卡（2026-12-04）：在回答下方渲染确定性核查/自愈徽章，
    // 点击 [doc#p#c] 锚点直接在右侧阅读栏定位原文片段（AI-Native 可核验交互）。
    function formatShortDocTitle(title, maxLen) {
        var t = String(title || '').replace(/\.(pdf|docx?|xlsx?|csv|txt)$/i, '').trim();
        if (!t) return '';
        var limit = maxLen || 10;
        return t.length > limit ? (t.slice(0, limit) + '…') : t;
    }

    function buildAnchorLabel(key, info, multiDoc) {
        var pageText = info && info.page_num ? ('第' + info.page_num + '页') : '';
        if (!pageText) {
            var pm = String(key || '').match(/#p(\d+)/i);
            if (pm) pageText = '第' + pm[1] + '页';
        }
        var chunkMatch = String(key || '').match(/#c(\d+)/i);
        var fallback = pageText || (chunkMatch ? ('片段' + chunkMatch[1]) : '原文');
        if (multiDoc && info && info.doc_title) {
            var shortName = formatShortDocTitle(info.doc_title, 10);
            return shortName ? (shortName + ' · ' + fallback) : fallback;
        }
        return fallback;
    }

    function openAnchorReading(key, info) {
        var titleParts = [(info && info.doc_title) || key];
        if (info && info.version) titleParts.push(info.version);
        if (info && info.page_num) titleParts.push('第' + info.page_num + '页');
        openReading({
            title: titleParts.join(' · '),
            text: (info && info.content) || '暂无片段正文',
            document_id: (info && info.document_id) || undefined,
        });
    }

    // 把正文里裸露的 [doc_id#p页#c块]（含反引号包裹的）美化成可点击小胶囊（2026-12-11）
    function linkifyInlineAnchors(scopeEl, anchors) {
        if (!scopeEl || !anchors || typeof anchors !== 'object') return;
        var keys = Object.keys(anchors);
        if (!keys.length) return;
        var docSet = {};
        keys.forEach(function (k) {
            var d = (anchors[k] && (anchors[k].document_id || anchors[k].doc_title)) || k.split('#')[0];
            docSet[d] = true;
        });
        var multiDoc = Object.keys(docSet).length > 1;
        var anchorPattern = /\[([a-f0-9]{6,12}#(?:p\d+#)?c\d+)\]/gi;
        var exactCodePattern = /^\[?([a-f0-9]{6,12}#(?:p\d+#)?c\d+)\]?$/i;

        function makePill(rawKey) {
            var key = String(rawKey || '');
            var info = anchors[key] || anchors[key.toLowerCase()];
            if (!info) return null;
            var btn = document.createElement('button');
            btn.type = 'button';
            btn.className = 'inline-anchor-pill';
            btn.textContent = buildAnchorLabel(key, info, multiDoc);
            btn.title = (info.doc_title || '查看原文片段')
                + (info.page_num ? (' · 第' + info.page_num + '页') : '')
                + (info.version ? (' · ' + info.version) : '')
                + '  [' + key + ']';
            btn.addEventListener('click', function (e) {
                e.preventDefault();
                e.stopPropagation();
                openAnchorReading(key, info);
            });
            return btn;
        }

        // 1) 先处理反引号包裹的 `[doc#p#c]`（marked 渲染为 <code>，跳过 <pre> 代码块）
        var codes = Array.prototype.slice.call(scopeEl.querySelectorAll('code'));
        codes.forEach(function (codeEl) {
            if (codeEl.closest('pre, .delivery-audit-card')) return;
            var txt = (codeEl.textContent || '').trim();
            var m = txt.match(exactCodePattern);
            if (!m) return;
            var pill = makePill(m[1]);
            if (pill && codeEl.parentNode) {
                codeEl.parentNode.replaceChild(pill, codeEl);
            }
        });

        // 2) 再处理普通文本节点里的 [doc#p#c]
        var walker = document.createTreeWalker(scopeEl, NodeFilter.SHOW_TEXT, null);
        var textNodes = [];
        var node;
        while ((node = walker.nextNode())) {
            if (!node.nodeValue || node.nodeValue.indexOf('#') === -1) continue;
            var parent = node.parentElement;
            if (!parent || parent.closest('pre, code, button, .delivery-audit-card')) continue;
            if (anchorPattern.test(node.nodeValue)) {
                textNodes.push(node);
            }
            anchorPattern.lastIndex = 0;
        }
        textNodes.forEach(function (tn) {
            var text = tn.nodeValue || '';
            anchorPattern.lastIndex = 0;
            var frag = document.createDocumentFragment();
            var lastIdx = 0;
            var matched = false;
            var m;
            while ((m = anchorPattern.exec(text)) !== null) {
                var pill = makePill(m[1]);
                if (!pill) continue;
                matched = true;
                if (m.index > lastIdx) {
                    frag.appendChild(document.createTextNode(text.slice(lastIdx, m.index)));
                }
                frag.appendChild(pill);
                lastIdx = m.index + m[0].length;
            }
            if (!matched) return;
            if (lastIdx < text.length) {
                frag.appendChild(document.createTextNode(text.slice(lastIdx)));
            }
            if (tn.parentNode) {
                tn.parentNode.replaceChild(frag, tn);
            }
        });
    }

    function renderDeliveryAuditCard(card, hostEl) {
        if (!card || !hostEl) return;
        var hasCit = !!card.citation;
        var hasSb = !!card.sandbox;
        var anchors = card.anchors && typeof card.anchors === 'object' ? card.anchors : {};
        var anchorKeys = Object.keys(anchors);
        if (!hasCit && !hasSb && !anchorKeys.length) return;

        // 同步美化当前消息正文里的行内 [doc#p#c] 锚点为可点击胶囊
        var msgScope = hostEl.closest('.chat-message, .message-content, .agent-timeline') || hostEl;
        linkifyInlineAnchors(msgScope, anchors);

        // 默认折叠（<details>），仅展示一行精简摘要，点击再展开徽章与溯源清单
        var box = document.createElement('details');
        box.className = 'delivery-audit-card';

        var summaryParts = [];
        var summaryEl = document.createElement('summary');
        summaryEl.className = 'delivery-audit-summary';

        var bodyWrap = document.createElement('div');
        bodyWrap.className = 'delivery-audit-body';

        var badgesRow = document.createElement('div');
        badgesRow.className = 'delivery-audit-badges';

        function addChip(text, tone, onClick, title) {
            var el = document.createElement(onClick ? 'button' : 'span');
            if (onClick) {
                el.type = 'button';
                el.addEventListener('click', onClick);
            }
            el.className = 'audit-chip audit-chip-' + (tone || 'neutral') + (onClick ? ' audit-chip-clickable' : '');
            el.textContent = text;
            if (title) el.title = title;
            badgesRow.appendChild(el);
        }

        if (hasCit) {
            var cit = card.citation;
            var openCitDetail = function () {
                var lines = [
                    '核查结论：' + (cit.should_abstain ? '触发无证据拒答保护' : (cit.passed ? '通过' : '存在核查告警')),
                    '引用锚点数：' + ((cit.cited_anchors || []).length),
                ];
                if (cit.ungrounded_anchors && cit.ungrounded_anchors.length) {
                    lines.push('未溯源锚点：' + cit.ungrounded_anchors.join(', '));
                }
                if (cit.version_conflicts && cit.version_conflicts.length) {
                    lines.push('跨版本冲突：' + cit.version_conflicts.map(function (c) {
                        return '《' + c.doc_title + '》(' + (c.versions || []).join(' / ') + ')';
                    }).join('；'));
                }
                if (cit.warnings && cit.warnings.length) {
                    lines.push('\n告警明细：\n- ' + cit.warnings.join('\n- '));
                }
                openReading({ title: '引用与合规核查详情', text: lines.join('\n') });
            };
            if (cit.should_abstain) {
                addChip('⛔ 触发无证据拒答保护', 'warn', openCitDetail, '点击查看核查详情');
                summaryParts.push('⛔ 无证据拒答保护');
            } else if (cit.passed) {
                var cnt = (cit.cited_anchors || []).length;
                var okLabel = cnt > 0 ? ('✓ 引用核查通过（' + cnt + ' 处）') : '✓ 引用核查通过';
                addChip(okLabel, 'ok', openCitDetail, '点击查看核查详情');
                summaryParts.push(okLabel);
            } else {
                addChip('⚠ 引用核查告警', 'warn', openCitDetail, '点击查看核查告警详情');
                summaryParts.push('⚠ 引用核查告警');
            }
            if (cit.version_conflicts && cit.version_conflicts.length) {
                addChip('⚠ 检测到跨版本冲突（' + cit.version_conflicts.length + '）', 'danger', openCitDetail, '点击查看冲突版本');
                summaryParts.push('⚠ 版本冲突(' + cit.version_conflicts.length + ')');
            }
        }

        if (hasSb) {
            var sb = card.sandbox;
            var openSbDetail = function () {
                var lines = [
                    '总执行次数：' + (sb.attempts || 0),
                    '最终结果：' + (sb.circuit_broken ? '触发硬性熔断' : (sb.passed ? (sb.recovered ? '自愈通过' : '一次通过 (Pass@1)') : '执行失败')),
                    '修复步数：' + (sb.repair_steps || 0),
                ];
                if (sb.breaker_reason) lines.push('熔断原因：' + sb.breaker_reason);
                if (sb.error_categories && sb.error_categories.length) {
                    lines.push('错因分类：' + sb.error_categories.join('、'));
                }
                if (sb.history && sb.history.length) {
                    lines.push('\n逐轮执行与诊断记录：');
                    sb.history.forEach(function (h) {
                        lines.push('--- 第 ' + h.attempt + ' 次（' + (h.status || '-') + '）---');
                        if (h.error_category) lines.push('错因分类：' + h.error_category);
                        if (h.stderr_summary) lines.push('精简报错：' + h.stderr_summary);
                        if (h.repair_hint) lines.push('修复建议：' + h.repair_hint);
                        if (h.stdout_preview) lines.push('输出预览：' + h.stdout_preview);
                    });
                } else {
                    lines.push('\n（该条为升级前保存的历史记录，完整每步输入输出可点击右下角「🔍 执行轨迹」查看）');
                }
                openReading({ title: '沙箱执行与自愈诊断详情', text: lines.join('\n') });
            };
            if (sb.circuit_broken) {
                addChip('⛔ 沙箱触发硬熔断（' + (sb.breaker_reason || 'circuit_broken') + '）', 'danger', openSbDetail, '点击查看熔断与错因诊断');
                summaryParts.push('⛔ 沙箱熔断');
            } else if (sb.recovered) {
                addChip('⚡ 沙箱自愈通过（修复 ' + (sb.repair_steps || 1) + ' 次）', 'ok', openSbDetail, '点击查看逐轮报错与自愈过程');
                summaryParts.push('⚡ 沙箱自愈通过');
            } else if (sb.passed) {
                addChip('✓ 沙箱一次通过（Pass@1）', 'ok', openSbDetail, '点击查看沙箱执行详情');
                summaryParts.push('✓ 沙箱通过');
            } else {
                addChip('⚠ 沙箱执行未通过（尝试 ' + (sb.attempts || 1) + ' 次）', 'warn', openSbDetail, '点击查看沙箱报错详情');
                summaryParts.push('⚠ 沙箱未通过');
            }
        }

        if (badgesRow.childNodes.length) {
            bodyWrap.appendChild(badgesRow);
        }

        // 优先只展示正文实际引用到的锚点，并去掉 8 位哈希，改为「文档短名 · 第N页」
        var citedList = (hasCit && Array.isArray(card.citation.cited_anchors))
            ? card.citation.cited_anchors.map(function (k) {
                return String(k || '').replace(/^\[|\]$/g, '');
            }).filter(function (k) { return !!anchors[k]; })
            : [];
        var displayKeys = citedList.length ? citedList : anchorKeys;
        if (displayKeys.length) {
            var anchorRow = document.createElement('div');
            anchorRow.className = 'delivery-audit-anchors';
            var label = document.createElement('span');
            label.className = 'audit-anchor-label';
            label.textContent = '溯源原文：';
            anchorRow.appendChild(label);
            displayKeys.slice(0, 8).forEach(function (key) {
                var info = anchors[key] || {};
                var btn = document.createElement('button');
                btn.type = 'button';
                btn.className = 'audit-anchor-btn';
                btn.textContent = buildAnchorLabel(key, info, true);
                btn.title = (info.doc_title || '查看原文片段')
                    + (info.page_num ? (' · 第' + info.page_num + '页') : '')
                    + (info.version ? (' · ' + info.version) : '')
                    + '  [' + key + ']';
                btn.addEventListener('click', function () {
                    openAnchorReading(key, info);
                });
                anchorRow.appendChild(btn);
            });
            bodyWrap.appendChild(anchorRow);
        }

        var sumText = document.createElement('span');
        sumText.className = 'delivery-audit-summary-text';
        sumText.textContent = summaryParts.length ? summaryParts.join(' · ') : ('核查与溯源（' + displayKeys.length + ' 处）');
        var sumHint = document.createElement('span');
        sumHint.className = 'delivery-audit-summary-hint';
        sumHint.textContent = '详情';
        summaryEl.appendChild(sumText);
        summaryEl.appendChild(sumHint);

        box.appendChild(summaryEl);
        box.appendChild(bodyWrap);
        hostEl.appendChild(box);
    }

    // 刷新页面回显历史消息里的体检卡与溯源锚点（2026-12-04）
    (function hydrateHistoryDeliveryCards() {
        document.querySelectorAll('.history-delivery-card-slot[data-delivery-card]').forEach(function (slot) {
            try {
                var card = JSON.parse(slot.getAttribute('data-delivery-card') || '');
                if (card) renderDeliveryAuditCard(card, slot);
            } catch (_) { /* 忽略畸形历史数据 */ }
        });
    })();

    // 上下文用量徽章（2026-11-16）：[RUN] 里带 context_note 时展示；
    // 问答=历史估算（含是否已压缩），Agent=本轮累计 token/轮数。
    // 2026-11-22 抽成函数：[RUN] 帧一到就更新（此前等 [DONE]，停止/异常轮徽章会缺）
    function updateCtxBadge(run) {
        var ctxBadgeEl = document.getElementById('ctx-badge');
        var ctxRowEl = document.getElementById('chat-ctx-row');
        var ctxDetailEl = document.getElementById('ctx-detail');
        if (!ctxBadgeEl || !ctxRowEl || !run || !run.context_note) return;
        ctxBadgeEl.textContent = run.context_note;
        ctxRowEl.hidden = false;
        if (!ctxDetailEl) return;
        var ctxLines = [];
        if (run.context_tokens) {
            ctxLines.push('上下文估算：≈' + Math.round(run.context_tokens) + ' token');
        }
        if (run.system_prompt_tokens) {
            ctxLines.push('系统提示：≈' + Math.round(run.system_prompt_tokens) + ' token');
        }
        if (run.tool_schema_tokens) {
            ctxLines.push('工具定义：≈' + Math.round(run.tool_schema_tokens) + ' token（随请求另发）');
        }
        if (run.history_tokens) {
            ctxLines.push('历史与检索：≈' + Math.round(run.history_tokens) + ' token');
        }
        if (run.rounds) ctxLines.push('工具轮数：' + run.rounds);
        if (run.prompt_tokens || run.completion_tokens) {
            ctxLines.push('本轮用量：输入 ' + (run.prompt_tokens || 0)
                + ' / 输出 ' + (run.completion_tokens || 0));
        }
        var ctxHits = [];
        if (run.chunks_count) ctxHits.push('分块 ' + run.chunks_count);
        if (run.wiki_count) ctxHits.push('卡片 ' + run.wiki_count);
        if (run.web_papers_count) ctxHits.push('论文 ' + run.web_papers_count);
        if (ctxHits.length) ctxLines.push('命中：' + ctxHits.join(' · '));
        if (run.total_ms) {
            ctxLines.push('耗时：' + (run.total_ms / 1000).toFixed(1) + 's');
        }
        ctxDetailEl.innerHTML = ctxLines.map(function (line) {
            return '<div>' + escapeHtml(line) + '</div>';
        }).join('');
        ctxDetailEl.hidden = true;
        ctxBadgeEl.setAttribute('aria-expanded', 'false');
    }

    function renderHistory() {
        messages.querySelectorAll('.chat-message').forEach(function (msg) {
            if (msg.dataset.rendered === 'true') return;
            msg.dataset.rendered = 'true';
            var contentEl = msg.querySelector('.msg-content');
            if (!contentEl) return;
            var role = contentEl.getAttribute('data-role');
            var rawText = contentEl.textContent;
            if (role === 'assistant') {
                // 末尾补空行：否则最后一个块会被当作流式预览块，不解析 Markdown（链接会露原文）
                contentEl.innerHTML = renderMarkdown(rawText + '\n\n');
                highlightCode(msg);
                renderMathIn(contentEl);
                markLeadParagraph(contentEl);
                // 历史消息里的产物卡（meta.artifacts 由模板写入 data-artifacts）
                if (msg.dataset.artifacts) {
                    try {
                        var arts = JSON.parse(msg.dataset.artifacts);
                        if (arts && arts.length) appendArtifactCards(msg, arts, false);
                    } catch (e) { /* 数据异常时忽略，不影响正文渲染 */ }
                }
            }
            if (msg.dataset.draft === 'true' && contentEl) {
                // 增量落库残留草稿（2026-11-20）：进程被杀时这里的轨迹就是
                // 用户能找回的全部内容——明确标注未完成，提示可重发继续。
                contentEl.textContent =
                    '（上次执行未完成——进程被重启中断，下方保留了已完成步骤的轨迹；重新发送任务可继续。）';
            }
            wireCopyButton(msg);
        });
        // 历史工作模式时间线（2026-11-20）：与实时一致的 msg-timeline 渲染，
        // 取代旧版收起的 msg-traj 折叠行——刷新前后看到同一个东西。
        // render 数据塞 data-tool-render 走下方统一填充管线。
        messages.querySelectorAll('.history-timeline[data-trace-steps]').forEach(function (tl) {
            if (tl.dataset.built === 'true') return;
            tl.dataset.built = 'true';
            var steps = [];
            try { steps = JSON.parse(tl.getAttribute('data-trace-steps')); } catch (e) { steps = []; }
            steps.forEach(function (st) {
                if (st && st.kind === 'prose') {
                    // 过程叙述行（2026-11-20）：历史里与工具行穿插展示
                    var proseEl = document.createElement('div');
                    proseEl.className = 'tl-prose';
                    proseEl.textContent = st.prose || '';
                    tl.appendChild(proseEl);
                    return;
                }
                var row = document.createElement('details');
                row.className = 'tl-tool';
                row.innerHTML =
                    '<summary>' +
                        '<span class="tl-dot' + (st.ok === false ? ' fail' : '') + '"></span>' +
                        '<span class="tl-name"></span>' +
                        '<span class="tl-args"></span>' +
                        '<span class="tl-meta"></span>' +
                    '</summary>' +
                    '<div class="tl-body traj-body"></div>';
                row.querySelector('.tl-name').textContent = st.tool || '';
                row.querySelector('.tl-args').textContent = st.args_summary || '';
                var metas = [];
                if (st.ms != null && st.ms !== '') {
                    metas.push(st.ms < 1000 ? st.ms + 'ms' : (st.ms / 1000).toFixed(1) + 's');
                }
                if (st.result_count != null) metas.push(st.result_count + ' 条');
                row.querySelector('.tl-meta').textContent = metas.join(' · ');
                var body = row.querySelector('.tl-body');
                if (st.render) {
                    row.setAttribute('data-tool-render', JSON.stringify(st.render));
                } else if (st.output) {
                    var term = document.createElement('pre');
                    term.className = 'traj-term';
                    term.textContent = st.output;
                    body.appendChild(term);
                } else if (st.preview) {
                    var prev = document.createElement('pre');
                    prev.className = 'traj-preview';
                    prev.textContent = st.preview;
                    body.appendChild(prev);
                }
                tl.appendChild(row);
            });
            // 2026-11-20：默认折叠成一行（"执行轨迹 · N 步 · X 秒"）——
            // 15 行铺开会把回答推得太靠下，刷新后视口停在正文、轨迹滚出屏幕，
            // 体感"轨迹没了"。点开才展开时间线。
            var wrap = document.createElement('details');
            wrap.className = 'history-trajectory';
            var sum = document.createElement('summary');
            var totalMs = parseInt(tl.getAttribute('data-total-ms') || "", 10);
            sum.textContent = '执行轨迹 · ' + steps.length + ' 步'
                + (isNaN(totalMs) ? '' : ' · ' + (Math.round(totalMs / 100) / 10) + ' 秒');
            wrap.appendChild(sum);
            tl.parentNode.insertBefore(wrap, tl);
            wrap.appendChild(tl);
            // 2026-11-20：不要消息下方的轨迹入口按钮——
            // 轨迹只保留在正文上方（折叠行）与正文内穿插。
        });
        // 历史工具卡：用服务端定型数据填展开区（与实时同一份 render payload）
        messages.querySelectorAll('[data-tool-render]').forEach(function (el) {
            if (el.dataset.renderReady === 'true') return;
            el.dataset.renderReady = 'true';
            var render = null;
            try {
                render = JSON.parse(el.getAttribute('data-tool-render'));
            } catch (e) {
                return;
            }
            var body = el.querySelector('.traj-body');
            if (body) renderToolRenderInto(body, render);
        });
        updateWelcomeState();

        // 历史引用联动右栏（2026-11-21）：引用块挂了 data-citations（完整 JSON 含
        // document_id）——点击任意一轮的"参考来源"，右栏切换显示那一轮并可点开阅读；
        // 页面加载默认显示最后一轮的来源。旧消息没有 data 属性时退回 DOM 反解析。
        var assistantMsgs = messages.querySelectorAll('.chat-message.assistant-msg');
        messages.querySelectorAll('.citation-block[data-citations]').forEach(function (block) {
            if (block.dataset.citationsReady === 'true') return;
            block.dataset.citationsReady = 'true';
            var summary = block.querySelector('.src-label');
            if (summary) {
                summary.classList.add('src-label-link');
                summary.title = '点击在右侧查看该轮来源';
                summary.addEventListener('click', function () {
                    var parsed = null;
                    try {
                        parsed = JSON.parse(block.getAttribute('data-citations'));
                    } catch (e) { /* 旧数据损坏时退回反解析 */ }
                    renderRightbar(parsed && parsed.length ? parsed : parseCitationsFromMsg(block.closest('.chat-message')));
                });
            }
        });
        if (assistantMsgs.length > 0) {
            var lastAssistant = assistantMsgs[assistantMsgs.length - 1];
            var lastBlock = lastAssistant.querySelector('.citation-block[data-citations]');
            var lastCitations = null;
            if (lastBlock) {
                try { lastCitations = JSON.parse(lastBlock.getAttribute('data-citations')); } catch (e) { lastCitations = null; }
            }
            renderRightbar(
                lastCitations && lastCitations.length
                    ? lastCitations
                    : parseCitationsFromMsg(lastAssistant)
            );
        }
    }

    function renderAttachmentChips(attachments) {
        if (!attachments || !attachments.length) return '';
        var chips = attachments.map(function (att) {
            var name = escapeHtml(att.file_name || att.fileName || '文献');
            return '<span class="msg-attachment-chip">' +
                '<i class="bi bi-file-earmark-text"></i>' +
                '<span class="msg-attachment-name">' + name + '</span>' +
            '</span>';
        }).join('');
        return '<div class="msg-attachments">' + chips + '</div>';
    }

    function appendUserMessage(text, attachments) {
        var msgId = 'user-msg-' + Date.now();
        var div = document.createElement('div');
        div.className = 'chat-message';
        div.id = msgId;
        div.innerHTML =
            '<div class="chat-message-row user">' +
                '<div class="chat-message-inner">' +
                    renderAttachmentChips(attachments) +
                    '<div class="msg-bubble">' +
                        '<div class="msg-content" data-role="user">' + escapeHtml(text) + '</div>' +
                    '</div>' +
                    '<div class="msg-actions">' +
                        '<button type="button" class="copy-btn">复制</button>' +
                    '</div>' +
                '</div>' +
            '</div>';
        messages.appendChild(div);

        wireCopyButton(div);

        scrollToBottom();
    }

    function appendAssistantMessage() {
        var div = document.createElement('div');
        div.className = 'chat-message assistant-msg';
        // 不使用 .content 包装层，直接用 .msg-content 作为渲染目标，
        // 与 renderHistory 保持完全一致的 DOM 结构
        div.innerHTML =
            '<div class="chat-message-row assistant">' +
                '<div class="chat-message-inner">' +
                    '<div class="msg-role">AI</div>' +
                    '<div class="msg-bubble">' +
                        '<div class="msg-content" data-role="assistant"></div>' +
                    '</div>' +
                    '<div class="msg-actions">' +
                        '<button type="button" class="copy-answer-btn">复制</button>' +
                        '<button type="button" class="regenerate-btn">重新生成</button>' +
                        '<button type="button" class="qa-wiki-save-btn btn btn-link btn-sm p-0 text-muted" disabled title="等回答生成后可存入知识库">存知识库</button>' +
                    '</div>' +
                '</div>' +
            '</div>';
        messages.appendChild(div);

        var contentEl = div.querySelector('.msg-content');

        div.querySelector('.copy-answer-btn').addEventListener('click', function () {
            if (contentEl) copyQuietly(getMessageCopyText(contentEl), this);
        });

        div.querySelector('.regenerate-btn').addEventListener('click', function () {
            var userMsgs = messages.querySelectorAll('.chat-message-row.user .msg-content');
            if (userMsgs.length > 0) {
                var last = userMsgs[userMsgs.length - 1];
                queryInput.value = getMessageCollapsedText(last);
                queryInput.style.height = 'auto';
                queryInput.style.height = Math.min(queryInput.scrollHeight, 140) + 'px';
                // 重新生成：旧回答从界面移除、数据库标记废弃，且不重复保存用户提问
                window.skipUserMessageOnce = true;
                window.regenerateOnce = true;
                if (div.parentNode) div.remove();
                form.dispatchEvent(new Event('submit'));
            }
        });

        scrollToBottom();
        return { content: contentEl, msgDiv: div };
    }

    // ===== 智能体时间线（2026-11-17）：工具调用与模型中途叙述按真实顺序穿插 =====
    // 旧渲染把工具行统一塞进回答上方一个「轨迹盒子」，模型中途说的话又和最终
    // 答案糊在同一块里。这里改成时间线：来一段文字开一个新块，来一次工具调用插
    // 一张一行高的工具卡（点开看结果摘要），位置就是它发生的时刻。
    var agentTimeline = null;
    var tlRenderTimer = null;

    var TL_TOOL_LABELS = {
        search_knowledge: '检索本地文献',
        search_web_papers: '学术搜索',
        save_note: '记笔记',
        list_documents: '文献清单',
        read_document: '读文献',
        run_code: '运行代码',
        run_shell: '执行命令',
        fetch_web_page: '读网页',
        analyze_image: '看图',
        export_citation: '导出引用',
        read_artifact: '读产物',
        save_to_library: '存文库',
        ask_user: '询问你',
        load_skill: '加载技能',
        read_skill_file: '读技能文件',
        spawn_subagent: '派子智能体',
        list_artifacts: '列历史产物',
        job_status: '查后台任务'
    };

    function tlToolLabel(name) {
        return TL_TOOL_LABELS[name] || String(name || '工具');
    }

    function tlFormatMs(ms) {
        if (ms == null) return '';
        return ms >= 1000 ? (Math.round(ms / 100) / 10) + 's' : ms + 'ms';
    }

    // 每秒刷新"执行中"卡片的计时：让界面在没有任何事件时也在动
    var tlTickTimer = null;

    function tlStopTicker() {
        if (!tlTickTimer) return;
        clearInterval(tlTickTimer);
        tlTickTimer = null;
    }

    // 没有仍在执行的卡片/思考行时停表，避免空转（本轮结束、页面切走后不再跑）
    function tlStopTickerIfIdle() {
        if (document.querySelector('#messages .tl-tool.running, #messages .tl-thinking')) return;
        tlStopTicker();
    }

    function tlEnsureTicker() {
        if (tlTickTimer) return;
        tlTickTimer = setInterval(function () {
            var now = Date.now();
            // 收尾/中断后可能没有 running 行，此时让计时器自行退出；
            // 新一轮开始时 tlEnsureTicker 会重新拉起。
            if (!document.querySelector('#messages .tl-tool.running, #messages .tl-thinking:not(.done)')) {
                tlStopTicker();
                return;
            }
            document.querySelectorAll('#messages .tl-tool.running').forEach(function (row) {
                var start = parseInt(row.dataset.start || '0', 10);
                if (!start) return;
                var meta = row.querySelector('.tl-meta');
                if (meta) {
                    var secs = Math.max(0, Math.round((now - start) / 1000));
                    // 有工具内部进度时跟在计时后面，别把进度覆盖掉
                    meta.textContent = '执行中 · ' + secs + 's' +
                        (row.dataset.progress ? ' · ' + row.dataset.progress : '');
                }
            });
            document.querySelectorAll('#messages .tl-thinking:not(.done)').forEach(function (row) {
                var start = parseInt(row.dataset.start || '0', 10);
                var timeEl = row.querySelector('.tl-think-time');
                if (timeEl && start) {
                    timeEl.textContent = Math.max(0, Math.round((now - start) / 1000)) + 's';
                }
            });
        }, 1000);
    }

    // 每一轮模型思考各占一行（思考 → 工具 → 思考 → 工具，按真实顺序排列）
    function tlShowThinking(label) {
        var tl = ensureAgentTimeline();
        tlFinishThinking();  // 上一段思考先收尾
        var row = document.createElement('div');
        row.className = 'tl-thinking';
        row.dataset.start = String(Date.now());
        row.innerHTML =
            '<div class="tl-think-head">' +
                '<span class="tl-think-dot"></span>' +
                '<span class="tl-think-text"></span>' +
                '<span class="tl-think-time">0s</span>' +
            '</div>' +
            '<pre class="tl-think-body" hidden></pre>';
        tl.root.appendChild(row);
        row.querySelector('.tl-think-text').textContent = label || '正在思考下一步';
        row.addEventListener('click', function (e) {
            if (e.target && e.target.closest && e.target.closest('.tl-think-body')) return;
            var body = row.querySelector('.tl-think-body');
            if (body) body.hidden = !body.hidden;
        });
        tl.currentThinking = row;
        tl.currentText = null;
        tlEnsureTicker();
        if (autoScrollEnabled) scrollToBottom();
    }

    // 思考内容流式追加：末尾保留一段，避免 DOM 无限增长
    function tlAppendThinking(delta, chars) {
        if (!delta) return;
        var tl = ensureAgentTimeline();
        if (!tl || !tl.root) return;
        var row = tl.currentThinking;
        if (!row) { tlShowThinking('思考中'); row = tl.currentThinking; }
        if (!row) return;
        var body = row.querySelector('.tl-think-body');
        if (!body) return;
        body.textContent += delta;
        if (body.textContent.length > 8000) {
            body.textContent = body.textContent.slice(-6000);
        }
        if (!body.hidden) body.scrollTop = body.scrollHeight;
        var total = chars || body.textContent.length;
        var label = row.querySelector('.tl-think-text');
        if (label) label.textContent = '思考中 · ' + total + ' 字';
        var stage = document.getElementById('stage-text');
        if (stage) stage.textContent = '思考中 · ' + total + ' 字';
        if (autoScrollEnabled) scrollToBottom();
    }
    // 回答开始：思考行收成可点击展开的"思考完成"
    function tlFinishThinking() {
        if (!agentTimeline) return;
        var row = agentTimeline.currentThinking;
        if (!row) return;
        var body = row.querySelector('.tl-think-body');
        var chars = body ? body.textContent.length : 0;
        row.classList.add('done');
        var label = row.querySelector('.tl-think-text');
        if (label) label.textContent = chars ? ('思考完成 · ' + chars + ' 字') : '思考完成';
        if (body) body.hidden = true;
        var time = row.querySelector('.tl-think-time');
        if (time) time.textContent = '';
        agentTimeline.currentThinking = null;
    }

    function tlHideThinking() {
        tlFinishThinking();
    }

    function ensureAgentTimeline() {
        if (agentTimeline) return agentTimeline;
        var prevAssistant = assistant;
        var div = document.createElement('div');
        div.className = 'chat-message assistant-msg';
        div.innerHTML =
            '<div class="chat-message-row assistant">' +
                '<div class="chat-message-inner">' +
                    '<div class="msg-role">AI</div>' +
                    '<div class="msg-timeline"></div>' +
                    '<div class="msg-actions">' +
                        '<button type="button" class="copy-answer-btn">复制</button>' +
                        '<button type="button" class="regenerate-btn">重新生成</button>' +
                        '<button type="button" class="qa-wiki-save-btn btn btn-link btn-sm p-0 text-muted" disabled title="等回答生成后可存入知识库">存知识库</button>' +
                    '</div>' +
                '</div>' +
            '</div>';
        messages.appendChild(div);
        var root = div.querySelector('.msg-timeline');
        // 复制只取最后一段文字（最终答案），中途叙述不算答案
        div.querySelector('.copy-answer-btn').addEventListener('click', function () {
            var textBlocks = root.querySelectorAll('.tl-text');
            var last = textBlocks.length ? textBlocks[textBlocks.length - 1] : null;
            var text = last ? (last.dataset.raw || '') : '';
            copyQuietly(text.trim() || root.textContent.trim(), this);
        });
        div.querySelector('.regenerate-btn').addEventListener('click', function () {
            var userMsgs = messages.querySelectorAll('.chat-message-row.user .msg-content');
            if (userMsgs.length > 0) {
                var lastMsg = userMsgs[userMsgs.length - 1];
                queryInput.value = getMessageCollapsedText(lastMsg);
                queryInput.style.height = 'auto';
                queryInput.style.height = Math.min(queryInput.scrollHeight, 140) + 'px';
                // 重新生成：旧回答从界面移除、数据库标记废弃，且不重复保存用户提问
                window.skipUserMessageOnce = true;
                window.regenerateOnce = true;
                if (div.parentNode) div.remove();
                form.dispatchEvent(new Event('submit'));
            }
        });
        agentTimeline = { msgDiv: div, root: root, currentText: null, currentThinking: null, tools: {} };
        tlEnsureTicker();
        // 自动升级场景：快速问答已经开了一个气泡（装着意图/检索步骤行），
        // 把它的步骤行搬进时间线，避免留下一个空气泡；已有正文则保留原气泡。
        if (prevAssistant && prevAssistant.msgDiv && prevAssistant.msgDiv !== div) {
            var prevDiv = prevAssistant.msgDiv;
            var prevText = (prevDiv.querySelector('.msg-content') || {}).textContent || '';
            var prevStatus = prevDiv.querySelector('.chat-research-status');
            if (prevStatus && prevStatus.querySelector('.chat-research-step')) {
                while (prevStatus.firstChild) root.appendChild(prevStatus.firstChild);
            }
            if (!prevText.trim()) prevDiv.remove();
        }
        // 复用既有逻辑（[MSG_ID] 解锁存知识库、引用卡/产物卡挂载点）
        assistant = { msgDiv: div, content: root };
        return agentTimeline;
    }

    // 当前文本块：模型每说完一段（被一次工具调用打断）就换新块
    function tlOpenTextBlock() {
        var tl = ensureAgentTimeline();
        if (tl.currentText) return tl.currentText;
        var el = document.createElement('div');
        el.className = 'msg-content tl-text';
        el.dataset.raw = '';
        tl.root.appendChild(el);
        tl.currentText = { el: el, raw: '', stableLen: 0, stableHtml: '' };
        return tl.currentText;
    }

    // 单块增量渲染：只重算「未完成尾部」，已完成段落解析一次缓存
    function tlRenderBlock(block) {
        var text = block.raw;
        var fenceIdx = hasUnclosedFence(text) ? findFenceStart(text) : -1;
        var boundary = text.lastIndexOf('\n\n', fenceIdx >= 0 ? fenceIdx : text.length);
        var stableLen = boundary === -1 ? 0 : boundary + 2;
        if (stableLen < block.stableLen) {
            block.stableLen = 0;
            block.stableHtml = '';
        }
        if (stableLen > block.stableLen) {
            block.stableHtml += renderBlocks(text.slice(block.stableLen, stableLen));
            block.stableLen = stableLen;
        }
        var tail = text.slice(block.stableLen);
        var tailHtml = '';
        if (tail.trim()) {
            if (fenceIdx >= 0 && block.stableLen >= fenceIdx) {
                tailHtml = '<pre><code>' + escapeHtml(tail) + '</code></pre>';
            } else {
                tailHtml = '<p class="streaming-pending">' + renderInlinePreview(tail) + '</p>';
            }
        }
        block.el.innerHTML = wrapCodeBlocks(block.stableHtml + tailHtml);
    }

    function tlScheduleRender() {
        if (tlRenderTimer) return;
        tlRenderTimer = setTimeout(function () {
            tlRenderTimer = null;
            if (!agentTimeline || !agentTimeline.currentText) return;
            tlRenderBlock(agentTimeline.currentText);
            if (autoScrollEnabled) scrollToBottom();
        }, 120);
    }

    // 工具结果定型渲染（1A）：实时卡与历史轨迹共用同一份服务端 render 结构。
    // 只认 type + 约定字段，不再各自猜 JSON；未知类型退化为纯文本。
    function renderToolRenderInto(box, render) {
        box.textContent = '';
        if (!render || !render.type) return;
        var type = render.type;
        if (type === 'error') {
            var err = document.createElement('div');
            err.className = 'tl-render-note tl-render-error';
            err.textContent = render.text || render.title || '执行失败';
            box.appendChild(err);
            return;
        }
        if (render.title) {
            var titleEl = document.createElement('div');
            titleEl.className = 'tl-render-title';
            titleEl.textContent = render.title;
            box.appendChild(titleEl);
        }
        var metaBits = [];
        if (render.exit_code != null) metaBits.push('退出码 ' + render.exit_code);
        if (render.meta) metaBits.push(String(render.meta));
        if (metaBits.length) {
            var metaEl = document.createElement('div');
            metaEl.className = 'tl-render-meta';
            metaEl.textContent = metaBits.join(' · ');
            box.appendChild(metaEl);
        }
        // 阅读锚点（2C）：文献类结果在右侧打开，聊天不跳走
        if (type === 'document' && render.document_id) {
            var readBtn = document.createElement('button');
            readBtn.type = 'button';
            readBtn.className = 'tl-render-read';
            readBtn.textContent = '在右侧阅读';
            readBtn.addEventListener('click', function () {
                openReading({
                    title: render.title,
                    document_id: render.document_id,
                    url: render.url || ''
                });
            });
            box.appendChild(readBtn);
        }
        if (type === 'artifact' && render.artifact_url) {
            var artBtn = document.createElement('button');
            artBtn.type = 'button';
            artBtn.className = 'tl-render-read';
            artBtn.textContent = '打开产物';
            artBtn.addEventListener('click', function () {
                openArtifactViewer(render.artifact_url, render.title || '产物');
            });
            box.appendChild(artBtn);
        }
        if (type === 'list' || type === 'artifact') {
            var list = document.createElement('div');
            list.className = 'tl-render-list';
            (render.items || []).forEach(function (item) {
                var rowEl = document.createElement(item.document_id || item.url ? 'a' : 'div');
                rowEl.className = 'tl-render-item';
                if (item.document_id) {
                    rowEl.href = '#';
                    rowEl.className += ' tl-render-item-read';
                    rowEl.addEventListener('click', function (e) {
                        e.preventDefault();
                        openReading({
                            title: item.title,
                            document_id: item.document_id,
                            url: item.url || ''
                        });
                    });
                } else if (item.url) {
                    rowEl.href = item.url;
                    rowEl.target = '_blank';
                    rowEl.rel = 'noopener noreferrer';
                }
                var head = document.createElement('div');
                head.className = 'tl-render-item-head';
                var nameEl = document.createElement('span');
                nameEl.className = 'tl-render-item-title';
                nameEl.textContent = item.title || '';
                head.appendChild(nameEl);
                if (item.badge) {
                    var badgeEl = document.createElement('span');
                    badgeEl.className = 'tl-render-badge';
                    badgeEl.textContent = item.badge;
                    head.appendChild(badgeEl);
                }
                if (item.meta) {
                    var itemMetaEl = document.createElement('span');
                    itemMetaEl.className = 'tl-render-item-meta';
                    itemMetaEl.textContent = item.meta;
                    head.appendChild(itemMetaEl);
                }
                rowEl.appendChild(head);
                if (item.detail) {
                    var detailEl = document.createElement('div');
                    detailEl.className = 'tl-render-item-detail';
                    detailEl.textContent = item.detail;
                    rowEl.appendChild(detailEl);
                }
                list.appendChild(rowEl);
            });
            if (list.children.length) box.appendChild(list);
            if (render.empty) {
                var emptyEl = document.createElement('div');
                emptyEl.className = 'tl-render-note';
                emptyEl.textContent = render.empty;
                box.appendChild(emptyEl);
            }
        } else if (type === 'gallery' && (render.items || []).some(function (it) { return it.image_url; })) {
            // render_preview：渲染页缩略图直接在工具卡里看，点开大图
            var galUrls = (render.items || []).map(function (it) { return it.image_url; }).filter(Boolean);
            var gal = document.createElement('div');
            gal.className = 'tl-render-gallery';
            var galIdx = 0;
            (render.items || []).forEach(function (item) {
                if (!item.image_url) return;
                var idx = galIdx++;
                var wrap = document.createElement('div');
                wrap.className = 'tl-render-thumb';
                var img = document.createElement('img');
                img.loading = 'lazy';
                img.src = item.image_url;
                img.alt = item.title || '';
                var label = document.createElement('div');
                label.className = 'tl-render-thumb-label';
                label.textContent = item.title || '';
                wrap.appendChild(img);
                wrap.appendChild(label);
                wrap.addEventListener('click', function () {
                    openArtifactLightbox(galUrls, idx);
                });
                gal.appendChild(wrap);
            });
            box.appendChild(gal);
        } else if (render.terminal) {
            var term = document.createElement('pre');
            term.className = 'tl-term';
            term.textContent = render.terminal;
            box.appendChild(term);
            requestAnimationFrame(function () { term.scrollTop = term.scrollHeight; });
        } else if (render.text) {
            var textEl = document.createElement('pre');
            textEl.className = 'tl-render-text';
            textEl.textContent = render.text;
            box.appendChild(textEl);
        }
        if (render.url) {
            var linkEl = document.createElement('a');
            linkEl.className = 'tl-render-link';
            linkEl.href = render.url;
            linkEl.target = '_blank';
            linkEl.rel = 'noopener noreferrer';
            linkEl.textContent = render.url;
            box.appendChild(linkEl);
        }
        if (render.note) {
            var noteEl = document.createElement('div');
            noteEl.className = 'tl-render-note';
            noteEl.textContent = render.note;
            box.appendChild(noteEl);
        }
        (render.artifacts || []).forEach(function (art) {
            if (!art || !art.url) return;
            var artEl = document.createElement('a');
            artEl.className = 'tl-render-artifact';
            artEl.href = art.url;
            artEl.target = '_blank';
            artEl.rel = 'noopener noreferrer';
            artEl.textContent = art.filename || '产物';
            box.appendChild(artEl);
        });
    }

    // 工具卡：一行高，展开看结果摘要；confirm/ask 交互行原地带按钮
    function tlRenderToolCard(info) {
        var meta = info.meta || {};
        var status = info.status || 'running';
        var stepKey = String(info.step || ('tool:' + (meta.idx || '')));
        if (stepKey === 'mode') {
            // 默认的"智能体模式"提示不必占行；切换/轻工具等专门说明才显示
            var modeDetail = String(info.detail || '');
            if (modeDetail && modeDetail.indexOf('智能体模式') !== 0) {
                tlNote(escapeHtml(modeDetail), 'agent-step:mode');
            }
            return;
        }
        var tl = ensureAgentTimeline();
        var isAsk = stepKey.indexOf('ask:') === 0;
        var isConfirm = stepKey.indexOf('confirm:') === 0;
        if (stepKey.indexOf('round:') === 0) {
            // 新一轮 LLM 调用（2026-11-20）：思考**延续**上一段——工具调用才是
            // 分段边界。此前每轮强制重开思考行，技能调用前后思考被切成碎段，
            // 观感是"思考过程是断的"。没有进行中的思考行时才新建。
            if (!agentTimeline || !agentTimeline.currentThinking) {
                tlShowThinking('思考中');
            }
            return;
        }
        if (stepKey.indexOf('prose:') === 0) {
            // 过程叙述（2026-11-21 修复重复渲染）：[PROSE] 帧已进时间线文本块，
            // 这条 trace 帧只为历史落库保留（meta.trace → 刷新后 .tl-prose），
            // 实时路径不能再渲染一遍灰字，否则同一句话出两次。
            return;
        }
        if (stepKey.indexOf('tool:') !== 0 && !isAsk && !isConfirm) {
            // 非工具帧（工作流 / 澄清 / 自检 / 自动升级）：一行灰字说明
            tlNote(escapeHtml(info.detail || ''), 'agent-step:' + stepKey);
            return;
        }
        var row = tl.tools[stepKey];
        if (!row) {
            row = document.createElement('details');
            row.className = 'tl-tool';
            row.dataset.stepKey = stepKey;
            row.innerHTML =
                '<summary>' +
                    '<span class="tl-dot"></span>' +
                    '<span class="tl-name"></span>' +
                    '<span class="tl-tool-code"></span>' +
                    '<span class="tl-args"></span>' +
                    '<span class="tl-meta"></span>' +
                '</summary>' +
                '<div class="tl-body"></div>';
            tl.root.appendChild(row);
            tl.tools[stepKey] = row;
            // 计时起点用服务端步骤开始时间：首帧晚到也显示真实已耗时
            row.dataset.start = String(meta.started_at || Date.now());
            tlFinishThinking();
            // 工具之后模型再说话 = 新段落
            tl.currentText = null;
        }
        var statusClass = status === 'running'
            ? 'running'
            : (status === 'ok' ? 'ok' : (status === 'degraded' ? 'degraded' : 'failed'));
        row.className = 'tl-tool ' + statusClass;
        if (status === 'running') tlEnsureTicker();
        row.querySelector('.tl-name').textContent = isAsk
            ? '询问你'
            : (isConfirm ? '需要你确认' : tlToolLabel(meta.tool));
        var toolCodeEl = row.querySelector('.tl-tool-code');
        if (toolCodeEl) {
            var rawToolName = (!isAsk && !isConfirm && meta.tool) ? String(meta.tool) : '';
            toolCodeEl.textContent = rawToolName;
            toolCodeEl.hidden = !rawToolName;
        }
        if ((isAsk || isConfirm) && status === 'running') {
            // 等待用户操作时：卡片滚到视野中间、底部状态条明示、输入框上方弹操作条
            try { row.scrollIntoView({ block: 'center' }); } catch (e) { /* ignore */ }
            setStageStatus(isConfirm ? '需要你确认执行' : '请选择下一步', true);
            showConfirmBanner(isConfirm ? 'confirm' : 'ask', info);
        } else if (isAsk || isConfirm) {
            hideConfirmBanner();
        }
        var args = String(isAsk || isConfirm ? (info.detail || '') : (meta.args_summary || '')).trim();
        row.querySelector('.tl-args').textContent = args;
        var metaBits = [];
        var progressText = String(meta.progress || '').trim();
        if (status === 'running') {
            metaBits.push('执行中 · 0s');  // 计时器每秒刷新
            // 工具内部进度（联网检索/跑代码等）跟着计时一起显示，卡片收起也看得到
            if (progressText) metaBits.push(progressText);
            row.dataset.progress = progressText;
        } else {
            delete row.dataset.start;
            delete row.dataset.progress;
        }
        if (meta.ms != null) metaBits.push(tlFormatMs(meta.ms));
        if (meta.result_count != null) metaBits.push(meta.result_count + ' 条');
        row.querySelector('.tl-meta').textContent = metaBits.join(' · ');

        var body = row.querySelector('.tl-body');
        var preview = String(meta.result_preview || '').trim();
        var outputTail = String(meta.output_tail || '');
        var childList = meta.children || [];
        var render = meta.render || null;
        // 终端区每次整块重建：先记住用户是否在跟底部、滚到了哪，
        // 重建后原位恢复，避免"用户往上翻历史输出，下一帧被拽回底部"。
        var oldTerm = body.querySelector('.tl-term');
        var termFollow = oldTerm ? oldTerm.dataset.follow !== '0' : true;
        var termScroll = oldTerm ? oldTerm.scrollTop : 0;
        var oldRawIo = body.querySelector('.tl-raw-io');
        var rawIoWasOpen = !!(oldRawIo && oldRawIo.hasAttribute('open'));
        body.textContent = '';
        body.className = 'tl-body';
        if (render) {
            // 服务端定型（1A）：按 render.type 套模板，不再自己猜 JSON
            renderToolRenderInto(body, render);
        } else {
            // 旧消息/执行中：沿用文本摘要 + 实时终端回退路径
            if (preview) {
                var previewText = preview;
                if (outputTail.trim()) {
                    var firstBreak = preview.indexOf('\n');
                    previewText = firstBreak >= 0 ? preview.slice(0, firstBreak) : preview;
                }
                var pre = document.createElement('pre');
                pre.className = 'tl-preview';
                pre.textContent = previewText;
                body.appendChild(pre);
            }
            if (outputTail.trim()) {
                var term = document.createElement('pre');
                term.className = 'tl-term';
                term.textContent = outputTail;
                term.dataset.follow = termFollow ? '1' : '0';
                body.appendChild(term);
                term.addEventListener('scroll', function () {
                    var nearBottom = term.scrollHeight - term.scrollTop - term.clientHeight < 24;
                    term.dataset.follow = nearBottom ? '1' : '0';
                });
                if (termFollow) {
                    requestAnimationFrame(function () {
                        term.scrollTop = term.scrollHeight;
                    });
                } else {
                    term.scrollTop = termScroll;
                }
            } else if (!preview && !childList.length && !isAsk && !isConfirm) {
                if (status === 'running' && progressText) {
                    // 展开后看到当前阶段，而不是一句干等
                    var prog = document.createElement('div');
                    prog.className = 'tl-progress';
                    prog.textContent = progressText;
                    body.appendChild(prog);
                } else {
                    body.className = 'tl-body tl-body-empty';
                    body.textContent = status === 'running' ? '正在执行…' : '这一步没有输出摘要';
                }
            }
        }
        // 真实输入输出透明检视（Input / Output）：不美化、不黑盒，按需展开查看原始载荷
        var rawArgsText = String(meta.raw_args || '').trim();
        var rawOutText = String(meta.raw_output || '').trim();
        if (!isAsk && !isConfirm && (rawArgsText || rawOutText)) {
            if (body.classList.contains('tl-body-empty')) {
                body.className = 'tl-body';
                body.textContent = '';
            }
            var rawBox = document.createElement('details');
            rawBox.className = 'tl-raw-io';
            if (rawIoWasOpen) rawBox.setAttribute('open', '');
            var rawSum = document.createElement('summary');
            rawSum.textContent = '查看真实输入 / 返回';
            rawBox.appendChild(rawSum);
            var rawGrid = document.createElement('div');
            rawGrid.className = 'tl-raw-io-grid';
            if (rawArgsText) {
                var inSec = document.createElement('div');
                inSec.className = 'tl-raw-io-sec';
                var inLbl = document.createElement('div');
                inLbl.className = 'tl-raw-io-label';
                inLbl.textContent = 'Input（真实入参）';
                var inPre = document.createElement('pre');
                inPre.className = 'tl-raw-io-pre';
                inPre.textContent = rawArgsText;
                inSec.appendChild(inLbl);
                inSec.appendChild(inPre);
                rawGrid.appendChild(inSec);
            }
            if (rawOutText) {
                var outSec = document.createElement('div');
                outSec.className = 'tl-raw-io-sec';
                var outLbl = document.createElement('div');
                outLbl.className = 'tl-raw-io-label';
                outLbl.textContent = 'Output（真实返回）';
                var outPre = document.createElement('pre');
                outPre.className = 'tl-raw-io-pre';
                outPre.textContent = rawOutText;
                outSec.appendChild(outLbl);
                outSec.appendChild(outPre);
                rawGrid.appendChild(outSec);
            }
            rawBox.appendChild(rawGrid);
            body.appendChild(rawBox);
        }
        // 子智能体：父卡里按子任务逐行显示状态/当前工具/步数
        if (childList.length) {
            var childBox = document.createElement('div');
            childBox.className = 'tl-children';
            childList.forEach(function (child) {
                var childRow = document.createElement('div');
                childRow.className = 'tl-child ' + (
                    child.status === 'ok'
                        ? 'ok'
                        : (child.status === 'failed' ? 'failed' : 'running')
                );
                var dot = document.createElement('span');
                dot.className = 'tl-child-dot';
                var nameEl = document.createElement('span');
                nameEl.className = 'tl-child-title';
                nameEl.textContent = child.title || '子任务';
                var metaEl = document.createElement('span');
                metaEl.className = 'tl-child-meta';
                var bits = [];
                if (child.tool) bits.push(tlToolLabel(child.tool));
                if (child.steps) bits.push(child.steps + ' 步');
                if (child.ms) bits.push(tlFormatMs(child.ms));
                metaEl.textContent = bits.join(' · ');
                childRow.appendChild(dot);
                childRow.appendChild(nameEl);
                childRow.appendChild(metaEl);
                childBox.appendChild(childRow);
            });
            body.appendChild(childBox);
        }
        // 交互行：默认展开并挂按钮；状态收尾时移除按钮（与旧轨迹一致）
        if (isConfirm) {
            if (status === 'running') {
                row.setAttribute('open', '');
                renderConfirmButtons(row, info);
            } else {
                var oldBtn = row.querySelector('.confirm-buttons');
                if (oldBtn) oldBtn.remove();
            }
        }
        if (isAsk) {
            if (status === 'running') {
                row.setAttribute('open', '');
                renderAskOptions(row, info);
            } else {
                var oldOpts = row.querySelector('.confirm-buttons');
                if (oldOpts) oldOpts.remove();
            }
        }
        if (status === 'failed' || status === 'degraded') row.setAttribute('open', '');
        if (autoScrollEnabled) scrollToBottom();
    }

    // 收尾：所有文字块做一次完整 Markdown/公式/高亮渲染，引用角标再挂上
    function tlFinalize(citations) {
        if (!agentTimeline) return;
        tlFinishThinking();
        tlStopTicker();
        // ③ 检索卡收尾折叠（2026-11-20 用户反馈）：检索/工具结果卡收尾后
        // 一律折叠成摘要行（点开才看条目），失败/降级行保持展开可查。
        agentTimeline.root.querySelectorAll('.tl-tool').forEach(function (row) {
            if (!row.classList.contains('failed') && !row.classList.contains('degraded')) {
                row.removeAttribute('open');
            }
        });
        if (tlRenderTimer) {
            clearTimeout(tlRenderTimer);
            tlRenderTimer = null;
        }
        agentTimeline.root.querySelectorAll('.tl-text').forEach(function (el) {
            var raw = el.dataset.raw || '';
            if (!raw.trim()) {
                el.remove();
                return;
            }
            el.innerHTML = renderMarkdown(raw + '\n\n');
            wrapTables(el);
            renderMathIn(el);
        });
        agentTimeline.root.querySelectorAll('.tl-tool.running').forEach(function (row) {
            row.classList.remove('running');
            var meta = row.querySelector('.tl-meta');
            if (window.stopRequested) {
                row.classList.add('degraded');
                if (meta) meta.textContent = '已停止';
            } else {
                row.classList.add('ok');
                if (meta && meta.textContent.indexOf('执行中') === 0) {
                    meta.textContent = meta.textContent.replace(/^执行中( · )?/, '');
                }
            }
        });
        highlightCode(agentTimeline.msgDiv);
        if (citations && citations.length) {
            agentTimeline.root.querySelectorAll('.tl-text').forEach(function (el) {
                linkifyCitationMarks(el, citations);
            });
        }
        agentTimeline.currentText = null;
    }

    // 异常收尾（超时/断线/[ERROR]）：把仍在"执行中"的工具卡标成失败并写明原因，
    // 移除思考行，停掉计时器。与 tlFinalize 的区别是绝不把 running 行当成功收尾。
    function tlAbort(reason) {
        var label = reason || '已中断';
        document.querySelectorAll('#messages .tl-tool.running').forEach(function (row) {
            row.classList.remove('running');
            row.classList.add('failed');
            delete row.dataset.start;
            delete row.dataset.progress;
            var meta = row.querySelector('.tl-meta');
            if (meta) {
                // 去掉"执行中 · 12s"计时，保留工具进度等其余信息
                var extra = String(meta.textContent || '')
                    .replace(/^执行中( · \d+s)?/, '')
                    .replace(/^ · /, '')
                    .trim();
                meta.textContent = label + (extra ? ' · ' + extra : '');
            }
            // 交互行（确认/询问）已失效，移除按钮避免继续点击
            var btns = row.querySelector('.confirm-buttons');
            if (btns) btns.remove();
        });
        document.querySelectorAll('#messages .tl-thinking').forEach(function (row) {
            row.remove();
        });
        if (agentTimeline) agentTimeline.currentText = null;
        tlStopTicker();
    }

    // 时间线里的提示行（澄清/中断/错误/工作流说明）
    function tlNote(html, key) {
        var tl = ensureAgentTimeline();
        tlHideThinking();
        var box = key ? tl.root.querySelector('[data-note-key="' + key + '"]') : null;
        if (!box) {
            box = document.createElement('div');
            box.className = 'tl-note';
            if (key) box.dataset.noteKey = key;
            tl.root.appendChild(box);
        }
        box.innerHTML = html;
        tl.currentText = null;
    }

    function showTyping() {
        typingIndicator.style.display = 'block';
        scrollToBottom();
    }

    function hideTyping() {
        typingIndicator.style.display = 'none';
    }

    function setStageStatus(text, active) {
        if (!stageStatus || !stageText) return;
        stageText.textContent = text;
        stageStatus.classList.toggle('active', !!active);
    }

    function wrapCodeBlocks(html) {
        var temp = document.createElement('div');
        temp.innerHTML = html;
        temp.querySelectorAll('pre code').forEach(function (block) {
            var pre = block.parentElement;
            // 避免重复包装已经处理过的代码块
            if (pre && pre.parentElement && pre.parentElement.classList.contains('code-block-wrapper')) {
                return;
            }
            var wrapper = document.createElement('div');
            wrapper.className = 'code-block-wrapper';
            var copyBtn = document.createElement('button');
            copyBtn.className = 'copy-code-btn';
            copyBtn.textContent = '复制';
            copyBtn.addEventListener('click', function () {
                copyQuietly(block.textContent, copyBtn);
            });
            pre.parentNode.insertBefore(wrapper, pre);
            wrapper.appendChild(copyBtn);
            wrapper.appendChild(pre);
        });
        return temp.innerHTML;
    }

    function highlightCode(el) {
        el.querySelectorAll('pre code:not(.hljs)').forEach(function (b) { hljs.highlightElement(b); });
    }

    // ================================================================
    // 流式 Markdown 渲染器（Block 级增量 + 代码块感知）
    //
    // 核心策略：
    //   1. 检测未闭合的代码块（```）→ 尾部内容按代码处理
    //   2. 按最后一个 \n\n 拆分文本 → 已完成块 + 当前编辑块
    //   3. 已完成块 → 标题修正 + 完整 Markdown 解析（marked.js）
    //   4. 当前编辑块 → 仅内联预览（加粗、斜体、行内代码），不触发块级元素
    //
    // 这样可以彻底避免：
    //   - "## 标题" 在空行到达前被渲染成 <h2>
    //   - 列表标记 "- item" 在未完成时被解析为 <li>
    //   - 代码块未闭合导致后续内容全部变为 <code>
    //   - 表格、引用等块级元素在流式输出中的错乱
    // ================================================================

    /**
     * 检测文本中是否有未闭合的代码块（``` 出现奇数次）。
     */
    function hasUnclosedFence(text) {
        var count = 0;
        var lines = text.split('\n');
        for (var i = 0; i < lines.length; i++) {
            if (lines[i].trim().startsWith('```')) count++;
        }
        return count % 2 === 1;
    }

    /**
     * 找到最后一个未闭合 ``` 所在的行号，无则返回 -1。
     */
    function findFenceStart(text) {
        var lines = text.split('\n');
        var start = -1;
        for (var i = 0; i < lines.length; i++) {
            if (lines[i].trim().startsWith('```')) {
                start = (start === -1) ? i : -1;
            }
        }
        return start;
    }

    /**
     * 内联预览渲染器 — 仅转换加粗、斜体、行内代码，其余全部 HTML 转义。
     * 用于「当前编辑块」，避免 # - > | 等块级标记被误解析。
     */
    function renderInlinePreview(text) {
        var html = escapeHtml(text);
        html = html.replace(/\*\*([^*\n]+?)\*\*/g, '<strong>$1</strong>');
        html = html.replace(/\*([^*\n]+?)\*/g, '<em>$1</em>');
        html = html.replace(/`([^`\n]+?)`/g, '<code>$1</code>');
        return html;
    }

    /**
     * 修正已完成块中的「标题+正文」粘连问题。
     * "## 标题。正文" → "## 标题。\n\n正文"
     */
    function fixHeadingBodySplit(text) {
        // 逐行处理：表格行必须原样保留——"| # | 标题 |" 里的 "#" 会被下面的
        // 行内标题正则误判成 Markdown 标题，把整张表拆成 <h1>（实测 bug）。
        return text.split('\n').map(function (line) {
            if (/^\s*\|/.test(line)) return line;

            // 0. 确保 ## 标记在行首 —— 处理 LLM 把 ## 嵌在段落中间的情况
            //    "方法。## 架构" → "方法。\n## 架构"
            //    [^\n#] 避免匹配行首已有的 ## 和 "###" 等三级以上标题
            line = line.replace(/([^\n#])(#{1,6}\s)/g, '$1\n$2');

            // 1. 无空格格式 + 句末标点：##标题。正文
            //    编号守卫："2.2"/"2." 这类编号的点号不是句号，含编号前缀的标题不拆
            line = line.replace(/^(#{1,6})(?!\d+(?:\.\d+)*\.?\s)([^#\s][^。！？.!?]*[。！？.!?])(.+)$/, '$1 $2\n\n$3');
            // 2. 有空格格式 + 句末标点：## 标题。正文（LLM 最常见输出）
            line = line.replace(/^(#{1,6}\s)(?!\d+(?:\.\d+)*\.?\s)([^。！？.!?\n]+[。！？.!?])([^\n]+)$/, '$1$2\n\n$3');

            // 3. 有空格格式 + 句中停顿标点（，、；：）：## 核心结论，正文...
            line = line.replace(/^(#{1,6}\s)([^\n]{4,30}?)([，、；：])([^\n]+)$/, '$1$2$3\n\n$4');
            // 4. 无空格格式 + 句中停顿标点
            line = line.replace(/^(#{1,6})([^#\s][^\n]{3,29}?)([，、；：])([^\n]+)$/, '$1 $2$3\n\n$4');
            return line;
        }).join('\n');
    }

    // 表格列数纠偏：模型偶尔写出"表头 2 列、分隔行/数据行 3 列"的坏表，
    // GFM 会整块不解析（前端显示成原始竖线）。按分隔行宽度补齐/截断即可渲染。
    function normalizeMarkdownTables(text) {
        var lines = text.split('\n');
        var i = 0;
        while (i < lines.length) {
            if (!/^\s*\|.*\|\s*$/.test(lines[i])) { i++; continue; }
            var start = i;
            var block = [];
            while (i < lines.length && /^\s*\|.*\|\s*$/.test(lines[i])) {
                block.push(lines[i]);
                i++;
            }
            if (block.length < 3 || !/^\s*\|?\s*:?-{2,}/.test(block[1])) continue;
            var width = splitTableRow(block[1]).length;
            if (!width) continue;
            var header = splitTableRow(block[0]);
            var body = block.slice(2).map(splitTableRow);
            // 表头少一列且数据首列全是数字 → 补"序号"列（本次实测案例）
            if (header.length === width - 1 && body.length && body.every(function (cells) {
                return /^\d+$/.test((cells[0] || '').trim());
            })) {
                header = ['序号'].concat(header);
            }
            block[0] = rebuildTableRow(header, width);
            for (var r = 2; r < block.length; r++) {
                block[r] = rebuildTableRow(splitTableRow(block[r]), width);
            }
            for (var k = 0; k < block.length; k++) lines[start + k] = block[k];
        }
        return lines.join('\n');
    }

    function splitTableRow(line) {
        var t = line.trim();
        if (t.charAt(0) === '|') t = t.slice(1);
        if (t.charAt(t.length - 1) === '|') t = t.slice(0, -1);
        return t.split('|').map(function (cell) { return cell.trim(); });
    }

    function rebuildTableRow(cells, width) {
        var out = cells.slice(0, width);
        while (out.length < width) out.push('');
        return '| ' + out.join(' | ') + ' |';
    }

    /**
     * 数学公式保护：marked 会把 \[ \( 等反斜杠序列当作转义吃掉
     * （\[ x \] 输出成 "[ x ]"），KaTeX 就再也找不到定界符。
     * 先把公式段摘成占位符，Markdown/DOMPurify 之后再还原为原文，
     * 最后由 renderMathIn() 调 KaTeX 渲染。
     */
    var mathStore = [];

    function extractMathSegments(text) {
        mathStore = [];
        return text.replace(/(\$\$[\s\S]+?\$\$|\\\[[\s\S]+?\\\]|\\\([\s\S]+?\\\))/g, function (m) {
            mathStore.push(m);
            return '@@MATH' + (mathStore.length - 1) + '@@';
        });
    }

    function restoreMathSegments(html) {
        return html.replace(/@@MATH(\d+)@@/g, function (_, i) {
            return mathStore[+i] !== undefined ? mathStore[+i] : '';
        });
    }

    /**
     * KaTeX 渲染：仅在最终渲染（流结束/历史加载）调用，流式中间帧跳过
     * （每 token 全量渲染太贵）。KaTeX 脚本为 defer 加载，未就绪时挂一次
     * load 后重试。渲染失败只记调试信息，不影响正文展示。
     */
    function renderMathIn(el) {
        if (!el || typeof window.renderMathInElement !== 'function') {
            if (el && document.readyState !== 'complete') {
                window.addEventListener('load', function () { renderMathIn(el); }, { once: true });
            }
            return;
        }
        try {
            window.renderMathInElement(el, {
                delimiters: [
                    { left: '$$', right: '$$', display: true },
                    { left: '\\[', right: '\\]', display: true },
                    { left: '\\(', right: '\\)', display: false }
                ],
                throwOnError: false
            });
        } catch (e) {
            console.debug('公式渲染失败（不影响正文）:', e);
        }
    }

    /**
     * 渲染已完成块 + 当前编辑块的组合。
     * @param {string} text - 完整文本（已排除未闭合代码块的情况）
     * @returns {string} HTML
     */
    function renderBlocks(text) {
        var lastSplit = text.lastIndexOf('\n\n');

        if (lastSplit === -1) {
            // 无已完成块：全部内容作为当前编辑块，仅内联预览
            return '<p class="streaming-pending">' + renderInlinePreview(text) + '</p>';
        }

        var completePart = text.substring(0, lastSplit);
        var pendingPart = text.substring(lastSplit + 2);
        var result = '';

        // 已完成块 → 完整 Markdown 解析
        if (completePart.trim()) {
            completePart = normalizeMarkdownTables(completePart);
            completePart = fixHeadingBodySplit(completePart);
            completePart = extractMathSegments(completePart);
            var html = marked.parse(completePart, { breaks: true, gfm: true });
            html = DOMPurify.sanitize(html);
            html = restoreMathSegments(html);
            result += html;
        }

        // 当前编辑块 → 仅内联预览
        if (pendingPart.trim()) {
            result += '<p class="streaming-pending">' + renderInlinePreview(pendingPart) + '</p>';
        }

        return wrapCodeBlocks(result);
    }

    /**
     * 流式安全的 Markdown → HTML 渲染入口。
     *
     * 与旧版的关键差异：
     *   - 不再每 token 全文走 marked.parse（避免块级误解析）。
     *   - 未闭合代码块检测，防止后续内容被吞进 <code>。
     *   - 最后一个 \n\n 之后的内容只做内联预览，不作为块级 Markdown。
     */
    function renderMarkdown(text) {
        // 清理模型输出的 "AI" 前缀
        text = text.replace(/^AI\s*\n?/, '');

        if (!text.trim()) return '';

        // ---- 代码块感知：未闭合时补一个闭合围栏照常解析 ----
        // （旧做法把围栏后的全部正文塞进 <pre>，整篇答案变成横向滚动的代码框）
        if (hasUnclosedFence(text)) {
            text = text + '\n```';
        }

        // ---- 正常流程：已完成块（Markdown） + 当前编辑块（内联预览） ----
        return renderBlocks(text);
    }

    async function ensureConversation(query) {
        var conversationId = getConversationId();
        if (conversationId) return conversationId;

        sendBtn.disabled = true;
        sendBtn.textContent = '...';
        try {
            var response = await fetch('/chat/conversations', {
                method: 'POST',
                headers: { 'Content-Type': 'application/x-www-form-urlencoded' },
                body: ''  // 标题不传：首轮回答后由后端自动生成短标题（P4）
            });
            if (!response.ok) throw new Error('创建会话失败');
            var finalUrl = response.url;
            var url = new URL(finalUrl, window.location.origin);
            conversationId = url.searchParams.get('conversation_id');
            if (!conversationId) throw new Error('未获取到会话 ID');
            setConversationId(conversationId);
            return conversationId;
        } catch (err) {
            sendBtn.disabled = false;
            sendBtn.textContent = '↑';
            showToast('创建会话失败，请重试', 'error');
            throw err;
        }
    }

    // 聊天布局高度跟随真实导航栏高度（此前写死 56px，导航栏变高会在底部留白）
    function syncChatHeightVar() {
        var nav = document.querySelector('.navbar');
        var h = nav ? nav.getBoundingClientRect().height : 56;
        document.documentElement.style.setProperty('--chat-header-h', Math.round(h) + 'px');
    }
    syncChatHeightVar();
    window.addEventListener('resize', syncChatHeightVar);

    // 上下文徽章：点击展开/收起明细
    (function () {
        var badge = document.getElementById('ctx-badge');
        var detail = document.getElementById('ctx-detail');
        if (!badge || !detail) return;
        badge.addEventListener('click', function () {
            var willShow = detail.hidden;
            detail.hidden = !willShow;
            badge.setAttribute('aria-expanded', willShow ? 'true' : 'false');
        });
    })();

    function closeActiveEventSource() {
        if (window.activeEventSource) {
            try { window.activeEventSource.close(); } catch (e) { /* ignore */ }
            window.activeEventSource = null;
        }
    }

    // P4：回答结束后触发一次自动短标题（幂等，非首轮后端秒回现状），同步侧栏
    // 注意：必须显式传提问字符串——模块作用域的 query 会被 id="query" 的全局元素遮蔽
    function scheduleTitleRefresh(queryText) {
        var cid = getConversationId();
        if (!cid || !queryText) return;
        setTimeout(function () {
            fetch(
                '/chat/conversations/' + cid + '/auto-title?query='
                    + encodeURIComponent(String(queryText).slice(0, 1000)),
                { method: 'POST' }
            )
                .then(function (r) { return r.ok ? r.json() : null; })
                .then(function (data) {
                    if (!data || !data.title || data.title === '新对话') return;
                    var item = document.querySelector('.conv-item.active .conv-title-text');
                    if (item) item.textContent = data.title;
                })
                .catch(function () { /* 标题同步失败不影响使用 */ });
        }, 1500);
    }

    // 使用 pagehide 替代 beforeunload，避免 Permissions Policy violation
    window.addEventListener('pagehide', closeActiveEventSource);

    form.addEventListener('submit', async function (e) {
        e.preventDefault();

        var timeoutId = null;
        var retryTimeoutId = null;

        // 若当前正在生成（流式或检索阶段），点击发送按钮视为停止
        if (window.activeEventSource || window.preSSEActive) {
            window.preSSEActive = false;
            window.stopRequested = true;
            var activeRequestId = window.activeRequestId || window.lastRequestId;
            var activeConversationId = getConversationId();
            if (activeRequestId && activeConversationId) {
                sendBtn.disabled = true;
                setStageStatus('正在停止生成...', true);
                if (window.activeFlowRunId) {
                    // 工作流轮次（F3）：停止键同时取消后台 run，别让它白烧预算
                    fetch('/workflows/runs/' + window.activeFlowRunId + '/cancel', { method: 'POST' })
                        .catch(function () { /* 运行详情页可手动取消 */ });
                }
                fetch('/chat/conversations/' + activeConversationId + '/stop?request_id=' + encodeURIComponent(activeRequestId), {
                    method: 'POST'
                }).then(function (resp) {
                    if (resp.status === 404) showToast('任务已结束', 'info');
                }).catch(function (err) {
                    console.warn('停止请求失败:', err);
                }).finally(function () {
                    closeActiveEventSource();
                    // 时间线里的"执行中"卡片收尾为"已停止"，别让它一直转圈
                    if (agentTimeline) tlFinalize(null);
                    finishStream();
                });
            } else {
                closeActiveEventSource();
                if (agentTimeline) tlFinalize(null);
                finishStream();
            }
            return;
        }

        var query = queryInput.value.trim();
        if (!query) return;

        // 新一轮提问重置上一轮的轨迹按钮，避免切到快速问答后仍残留旧轨迹入口
        resetAgentlensTrace();

        // 立即标记检索阶段为活跃，并切换按钮为"停止"状态
        window.preSSEActive = true;
        sendBtn.disabled = false;
        sendBtn.textContent = '■';
        sendBtn.title = '停止生成';
        sendBtn.setAttribute('aria-label', '停止生成');
        sendBtn.classList.add('chat-stop-btn');

        var conversationId;
        try {
            conversationId = await ensureConversation(query);
        } catch (err) {
            window.preSSEActive = false;
            finishStream();
            return;
        }

        // 检索阶段若用户已点停止，直接退出
        if (!window.preSSEActive) {
            hideTyping();
            setStageStatus('准备就绪', false);
            return;
        }

        closeActiveEventSource();

        chatTheme.classList.add('has-messages');
        syncChatEmptyState();
        var submitAttachments = (window.attachedDocumentIds && window.attachedDocumentIds.length)
            ? window.attachedDocumentIds.map(function (id) {
                return { document_id: id, file_name: window.attachedDocumentName || '文献' };
            })
            : null;
        // 升级建议触发的继续：用户消息上一轮已由服务端保存（skip_user_message=true），
        // 这里不再重复画一个本地用户气泡，避免同一条提问出现两次。
        if (!window.skipUserMessageOnce) {
            appendUserMessage(query, submitAttachments);
        }
        queryInput.value = '';
        queryInput.style.height = 'auto';

        assistant = null;   // 复用外层共享变量（renderTraceStep 也要读）
        agentTimeline = null;  // 新一轮重新开始时间线
        var answerText = '';
        hideConfirmBanner();
        // 新问题开始：隐藏上一轮的上下文徽章与明细，等 [RUN] 带新值
        var _ctxRow = document.getElementById('chat-ctx-row');
        if (_ctxRow) _ctxRow.hidden = true;
        var _ctxDetail = document.getElementById('ctx-detail');
        if (_ctxDetail) _ctxDetail.hidden = true;
        resetStreamRenderCache();
        // 工作模式：时间线立刻建好（必须在上面的 agentTimeline=null 之后，否则会被
        // 覆盖成第二个气泡）；模型首帧可能要等十几秒，这段空白会让用户以为"轨迹没了"。
        if (chatMode === 'agent') {
            try {
                tlShowThinking('正在思考…');
            } catch (e) {
                console.warn('timeline init failed', e);
                showTyping();
            }
        } else {
            showTyping();
        }
        var pendingCitations = [];
        var pendingSuggestion = null;
        var pendingRun = null;
        var pendingPipeline = null;
        var pendingArtifacts = null;
        lastEventSeq = 0;
        var clarifyRendered = false;
        var hasReceivedData = false;
        var errorHandled = false;
        var retryCount = 0;
        var lastEventSeq = 0;  // 断线续传游标（SSE id: 帧序号）
        var MAX_RETRIES = 2;

        // 流式渲染节流 + 增量渲染：全篇每 tick 重跑 marked+DOMPurify 是 O(n²)，
        // 长回答越写越卡。主流做法（ChatGPT 类）：已完成的段落解析一次就缓存，
        // 每个 tick 只重渲染仍在变化的尾部；代码高亮/公式只在 [DONE] 收尾做一次。
        function resetStreamRenderCache() {
            streamStable.len = 0;
            streamStable.html = '';
        }
        function renderStreamMarkdown(text) {
            // 稳定前缀边界：最后一个空行之后的内容仍在"编辑中"会继续变化；
            // 若存在未闭合代码围栏，围栏起点之后整段按代码处理，前缀截到围栏前
            var fenceIdx = hasUnclosedFence(text) ? findFenceStart(text) : -1;
            var boundary = text.lastIndexOf('\n\n', fenceIdx >= 0 ? fenceIdx : text.length);
            var stableLen = boundary === -1 ? 0 : boundary + 2;
            if (stableLen < streamStable.len) {
                // 异常收缩（理论上不会发生，仅追加写入）：回退全量重算
                resetStreamRenderCache();
            }
            if (stableLen > streamStable.len) {
                // 新完成的段落解析一次并缓存（切点位于空行后，独立成块解析一致）
                streamStable.html += renderBlocks(text.slice(streamStable.len, stableLen));
                streamStable.len = stableLen;
            }
            var tail = text.slice(streamStable.len);
            var tailHtml = '';
            if (tail.trim()) {
                if (fenceIdx >= 0 && streamStable.len >= fenceIdx) {
                    // 未闭合代码围栏的尾部：按纯代码预览
                    tailHtml = '<pre><code>' + escapeHtml(tail) + '</code></pre>';
                } else {
                    tailHtml = '<p class="streaming-pending">' + renderInlinePreview(tail) + '</p>';
                }
            }
            return wrapCodeBlocks(streamStable.html + tailHtml);
        }
        function scheduleStreamRender() {
            if (streamRenderTimer) return;
            streamRenderTimer = setTimeout(function () {
                streamRenderTimer = null;
                if (!assistant) return;
                assistant.content.innerHTML = renderStreamMarkdown(answerText);
                if (autoScrollEnabled) scrollToBottom();
            }, 120);
        }
        function cancelStreamRender() {
            if (streamRenderTimer) {
                clearTimeout(streamRenderTimer);
                streamRenderTimer = null;
            }
        }

        // 升级建议按钮：用户点了才切工作模式，并带上同一问题与上下文
        // （skip_user_message=true：用户消息已在上一轮保存，不重复落库）
        function appendSwitchSuggestion(msgDiv, queryText, data) {
            var wrap = document.createElement('div');
            wrap.className = 'mt-2 suggest-switch';
            var btn = document.createElement('button');
            btn.type = 'button';
            btn.className = 'btn btn-sm btn-outline-primary';
            btn.innerHTML = '<i class="bi bi-robot me-1"></i>需要我动手完成？切换到工作模式继续'
                + (data && data.reason ? '（' + escapeHtml(data.reason) + '）' : '');
            btn.addEventListener('click', function () {
                wrap.remove();
                if (submitLocked()) return;
                chatMode = 'agent';
                try { localStorage.setItem('chatMode', 'agent'); } catch (e) { /* ignore */ }
                closeModeMenu();
                syncModeUI();
                queryInput.value = queryText || '';
                queryInput.style.height = 'auto';
                window.skipUserMessageOnce = true;
                if (typeof form.requestSubmit === 'function') form.requestSubmit();
                else form.dispatchEvent(new Event('submit', { cancelable: true }));
            });
            wrap.appendChild(btn);
            msgDiv.appendChild(wrap);
            if (autoScrollEnabled) scrollToBottom();
        }

        function resetTimeout(isFirstByte) {
            if (timeoutId) clearTimeout(timeoutId);
            // 只要收到过数据，就不再因为耗时久而断开；
            // 首次字节等待时间可以更长，避免 RAG 检索 + LLM 首 token 慢导致误超时。
            var threshold = (isFirstByte && !hasReceivedData) ? FIRST_BYTE_TIMEOUT_MS : CONNECTION_TIMEOUT_MS;
            timeoutId = setTimeout(function () {
                if (!window.activeEventSource) return;
                // 已经收到过数据时不主动断开，仅更新提示
                if (hasReceivedData) {
                    setStageStatus('生成时间较长，仍在继续...', true);
                    // 继续等待，每 120s 刷新一次提示
                    resetTimeout(false);
                    return;
                }
                window.activeEventSource.close();
                tlAbort('已中断');
                finishStream();
                var timeoutHtml = '<span class="chat-error">响应时间较长，请检查网络或稍后重试。复杂问题需要检索文献，可能需要更长时间。</span>';
                if (agentTimeline || chatMode === 'agent') {
                    tlNote(timeoutHtml);
                } else {
                    if (!assistant) assistant = appendAssistantMessage();
                    assistant.content.innerHTML = timeoutHtml;
                }
                scrollToBottom();
            }, threshold);
        }

        function clearConnectionTimeout() {
            if (timeoutId) {
                clearTimeout(timeoutId);
                timeoutId = null;
            }
        }

        function finishStream() {
            cancelStreamRender();
            clearConnectionTimeout();
            if (retryTimeoutId) {
                clearTimeout(retryTimeoutId);
                retryTimeoutId = null;
            }
            sendBtn.disabled = false;
            sendBtn.textContent = '↑';
            sendBtn.title = '发送';
            sendBtn.setAttribute('aria-label', '发送');
            sendBtn.classList.remove('chat-stop-btn');
            hideTyping();
            // 空时间线清理（2026-11-20）：工作模式在发送时先建了时间线占位，
            // 若整轮没有任何工具行/文本块（连接失败、被立即拒绝），把空气泡删掉，
            // 不留下一个只有"思考完成"的空壳。
            if (
                agentTimeline &&
                agentTimeline.root &&
                !agentTimeline.root.querySelector('.tl-tool, .tl-text, .tl-prose')
            ) {
                if (agentTimeline.msgDiv && agentTimeline.msgDiv.parentNode) {
                    agentTimeline.msgDiv.remove();
                }
                if (assistant && assistant.msgDiv === agentTimeline.msgDiv) assistant = null;
                agentTimeline = null;
            }
            setStageStatus('准备就绪', false);
            // 上下文用量徽章（2026-11-16）：[RUN] 里带 context_note 时展示；
            // 问答=历史估算（含是否已压缩），Agent=本轮累计 token/轮数
            updateCtxBadge(pendingRun);
            window.activeEventSource = null;
            window.activeRequestId = null;
            window.activeFlowRunId = null;
            window.stopRequested = false;
            window.preSSEActive = false;
            tlStopTickerIfIdle();
            scheduleTitleRefresh(query);
        }

        // 联网恒开（界面已无联网开关）：include_web 参数保留，兼容后端与旧客户端
        var includeWeb = 'true';
        // 斜杠技能："/nature-paper2ppt 任务…" → 技能名单独带参；
        // 输入原文照常发送与展示（聊天记录一致），服务端剥离前缀并给模型注入技能提示
        var skillParam = '';
        var slashMatch = String(query).match(/^\/([A-Za-z0-9._-\u4e00-\u9fff]+)\s+[\s\S]+$/);
        if (slashMatch) {
            skillParam = '&skill=' + encodeURIComponent(slashMatch[1]);
        }
        // 生成唯一请求 ID，用于服务端停止生成
        var requestId = (crypto && crypto.randomUUID) ? crypto.randomUUID() : ('req-' + Date.now() + '-' + Math.random().toString(36).slice(2));
        // 停止兜底：即使 SSE 连接已断，仍能停掉后台任务
        window.lastRequestId = requestId;

        function createEventSource(url, currentRequestId) {
            window.preSSEActive = false; // SSE 接管，清除检索阶段标志
            var evtSource = new EventSource(url);
            window.activeEventSource = evtSource;
            window.activeRequestId = currentRequestId;
            // 按钮已在提交时切为停止状态，此处仅确保一致性
            sendBtn.disabled = false;
            sendBtn.textContent = '■';
            sendBtn.title = '停止生成';
            sendBtn.setAttribute('aria-label', '停止生成');
            sendBtn.classList.add('chat-stop-btn');
            resetTimeout(true);

            evtSource.onmessage = function (event) {
                hasReceivedData = true;
                resetTimeout(false);
                if (event.lastEventId) {
                    var _seq = parseInt(event.lastEventId, 10);
                    if (!isNaN(_seq)) lastEventSeq = _seq;
                }
                if (event.data === '[DONE]') {
                    tlFinishThinking();
                    // 取消尚未执行的节流渲染，避免收尾后又被旧内容覆盖
                    cancelStreamRender();
                    if (agentTimeline) {
                        // 时间线收尾：各文字块完整渲染 + 引用角标（不再折叠成轨迹）
                        tlFinalize(pendingCitations);
                        if (pendingRun && pendingRun.delivery_card && agentTimeline.root) {
                            renderDeliveryAuditCard(pendingRun.delivery_card, agentTimeline.root);
                        }
                    } else if (assistant && !(clarifyRendered && !answerText)) {
                        // 流结束后再完整渲染一次，确保最终格式正确；
                        // 澄清气泡场景（answerText 为空）保留气泡，仅补运行指标
                        assistant.content.innerHTML = renderMarkdown(answerText + '\n\n');
                        if (pendingRun && pendingRun.delivery_card) {
                            renderDeliveryAuditCard(pendingRun.delivery_card, assistant.content);
                        }
                        linkifyCitationMarks(assistant.content, pendingCitations);
                        wrapTables(assistant.content);
                        highlightCode(assistant.msgDiv);
                        renderMathIn(assistant.content);
                        markLeadParagraph(assistant.content);
                    }
                    if (assistant) {
                        var researchBox = assistant.msgDiv.querySelector('.chat-research-status');
                        if (researchBox && researchBox.querySelector('.chat-research-step')) {
                            // 收尾只把仍在"进行中"的行标为完成：失败/降级的行保持原样，
                            // 不再无条件全标完成（此前会把失败伪装成成功）
                            researchBox.querySelectorAll('.chat-research-step.active').forEach(function (el) {
                                el.classList.remove('active');
                                el.classList.add('done');
                                var s = el.querySelector('summary');
                                if (s && s.textContent && s.textContent.indexOf('✔') !== 0) {
                                    s.textContent = '✔ ' + s.textContent;
                                }
                            });
                            // 原始行原样收进默认收起的「执行过程」面板；逐步详情在观测页
                            renderFinalPipelineSteps(assistant.msgDiv, pendingPipeline, pendingRun);
                        }
                        if (!agentTimeline) {
                            collapseAgentTrace(assistant.msgDiv, pendingRun);
                        }
                        if (pendingCitations.length > 0) {
                            appendCitations(assistant.msgDiv, pendingCitations);
                        }
                        if (pendingArtifacts && pendingArtifacts.length > 0) {
                            appendArtifactCards(assistant.msgDiv, pendingArtifacts);
                        }
                        if (pendingRun) {
                            appendRunMetrics(assistant.msgDiv, pendingRun);
                        }
                    }
                    if (pendingSuggestion && assistant) {
                        appendSwitchSuggestion(assistant.msgDiv, query, pendingSuggestion);
                        pendingSuggestion = null;
                    }
                    finishStream();
                    evtSource.close();
                    // 收尾渲染会改变高度（引用卡/产物卡/公式），最后再定位一次，
                    // 否则用户停在回答中途看不到结尾
                    if (autoScrollEnabled) scrollToBottom();
                    return;
                }
                if (event.data.startsWith('[CLARIFY]')) {
                    // 策略层判定指代不明：渲染澄清气泡，等待 [RUN]/[DONE] 收尾
                    var clarifyText;
                    try {
                        clarifyText = JSON.parse(event.data.substring(10));
                    } catch (e) {
                        clarifyText = event.data.substring(10);
                    }
                    clarifyRendered = true;
                    hideTyping();
                    var clarifyHtml =
                        '<div class="chat-clarify"><i class="bi bi-patch-question me-2"></i>'
                        + escapeHtml(clarifyText)
                        + '</div>';
                    if (agentTimeline || chatMode === 'agent') {
                        tlNote(clarifyHtml);
                    } else {
                        if (!assistant) assistant = appendAssistantMessage();
                        assistant.content.innerHTML = clarifyHtml;
                    }
                    scrollToBottom();
                    return;
                }
                if (event.data.startsWith('[ERROR]')) {
                    // 错误不是成功收尾：running 卡标"已中断"，不能走 tlFinalize 的 ok 分支
                    tlAbort('已中断');
                    finishStream();
                    evtSource.close();
                    var errorHtml = '<span class="chat-error">' + escapeHtml(event.data.substring(7)) + '</span>';
                    if (agentTimeline || chatMode === 'agent') {
                        tlNote(errorHtml);
                    } else {
                        if (!assistant) assistant = appendAssistantMessage();
                        assistant.content.innerHTML = errorHtml;
                    }
                    scrollToBottom();
                    return;
                }
                if (event.data.startsWith('[RUN]')) {
                    try {
                        pendingRun = JSON.parse(event.data.substring(5));
                    } catch (e) {
                        console.error('解析运行指标失败:', e);
                        pendingRun = null;
                    }
                    // 指标一到就刷徽章（2026-11-22）：此前等 [DONE]，停止/异常轮徽章缺失
                    updateCtxBadge(pendingRun);
                    // AgentLens 执行轨迹 id（阶段 4.1）：到达即显示右上角按钮；
                    // 快速问答/工作流路径无此字段，按钮保持隐藏
                    if (pendingRun && pendingRun.agentlens_trace_id) {
                        showAgentlensTrace(pendingRun.agentlens_trace_id);
                    }
                    return;
                }
                if (event.data.startsWith('[STEPS]')) {
                    try {
                        pendingPipeline = JSON.parse(event.data.substring(7));
                    } catch (e) {
                        console.error('解析执行时间线失败:', e);
                        pendingPipeline = null;
                    }
                    return;
                }
                if (event.data.startsWith('[CITATIONS]')) {
                    hasReceivedData = true;
                    try {
                        pendingCitations = JSON.parse(event.data.substring(11));
                    } catch (e) {
                        console.error('解析引用失败:', e);
                        pendingCitations = [];
                    }
                    return;
                }
                if (event.data.startsWith('[ARTIFACTS]')) {
                    try {
                        pendingArtifacts = JSON.parse(event.data.substring('[ARTIFACTS]'.length).trim());
                    } catch (_) {
                        pendingArtifacts = null;
                    }
                    return;
                }
                if (event.data.startsWith('[MSG_ID]')) {
                    try {
                        var mid = JSON.parse(event.data.substring(9)).message_id;
                        if (assistant && mid) {
                            var saveBtn = assistant.msgDiv.querySelector('.qa-wiki-save-btn');
                            if (saveBtn) {
                                saveBtn.disabled = false;
                                saveBtn.setAttribute('data-message-id', mid);
                            }
                        }
                    } catch (e) {
                        console.error('解析 MSG_ID 失败:', e);
                    }
                    return;
                }
                if (event.data.startsWith('[ANALYSIS_DONE]')) {
                    try {
                        var analysisInfo = JSON.parse(event.data.substring(15));
                        if (assistant && analysisInfo.message_id) {
                            appendSaveToWikiButton(assistant.msgDiv, analysisInfo.message_id, analysisInfo.title || '精读分析');
                        }
                    } catch (e) {
                        console.error('解析 ANALYSIS_DONE 失败:', e);
                    }
                    return;
                }
                if (event.data.startsWith('[START]')) {
                    // 服务端保活/开始事件，无需额外处理
                    return;
                }
                if (event.data.startsWith('[TRACE]')) {
                    // 统一链路事件：快速问答的意图/检索/生成，或深度研究阶段
                    var tracePayload = {};
                    try {
                        tracePayload = JSON.parse(event.data.slice('[TRACE]'.length).trim());
                    } catch (_) {
                        tracePayload = {};
                    }
                    setStageStatus(tracePayload.detail || '处理中…', true);
                    hideTyping();
                    renderTraceStep(tracePayload);
                    return;
                }
                if (event.data.startsWith('[RESEARCH]')) {
                    // 深度研究阶段事件（兼容旧协议；新前端优先收到 [TRACE]）
                    var researchPayload = {};
                    try {
                        researchPayload = JSON.parse(event.data.slice('[RESEARCH]'.length).trim());
                    } catch (_) {
                        researchPayload = {};
                    }
                    setStageStatus(researchPayload.detail || '深度研究中…', true);
                    hideTyping();
                    renderTraceStep(researchPayload);
                    return;
                }
                if (event.data.startsWith('[STATUS]')) {
                    // 保留服务端心跳，避免首字节超时；同时把文字刷进当前
                    // 进行中那一行、底部状态条与时间线——长等待期用户就是靠它知道还在干活。
                    var statusText = event.data.substring(8).trim();
                    updateActiveTraceDetail(statusText);
                    if (statusText) setStageStatus(statusText, true);
                    if (statusText.indexOf('思考中') >= 0) tlShowThinking(statusText);
                    return;
                }
                if (event.data.startsWith('[PROSE]')) {
                    // 过程叙述（2026-11-20）：模型调工具前的说明文字，进时间线文本块。
                    // 整段包 try：这条新链路出任何异常都不能影响后续工具帧的渲染
                    // （踩过一次语法错误把整个 chat.js 打断的坑）。
                    try {
                        var proseText = '';
                        try {
                            proseText = JSON.parse(event.data.slice('[PROSE]'.length).trim());
                        } catch (_) {
                            proseText = event.data.slice('[PROSE]'.length).trim();
                        }
                        if (proseText) {
                            tlHideThinking();
                            var proseBlock = tlOpenTextBlock();
                            proseBlock.raw += proseText + '\n\n';
                            proseBlock.el.dataset.raw = proseBlock.raw;
                            tlScheduleRender();
                        }
                    } catch (e) {
                        console.warn('[PROSE] render failed', e);
                    }
                    return;
                }
                if (event.data.startsWith('[THINK]')) {
                    var thinkPayload = null;
                    try {
                        thinkPayload = JSON.parse(event.data.slice('[THINK]'.length).trim());
                    } catch (_) { thinkPayload = null; }
                    if (thinkPayload && thinkPayload.delta) {
                        tlAppendThinking(thinkPayload.delta, thinkPayload.chars);
                    }
                    return;
                }
                if (event.data.startsWith('[SUGGEST]')) {
                    // 升级建议：不自动切模式，收下原因，回答结束后渲染切换按钮
                    try {
                        pendingSuggestion = JSON.parse(event.data.slice('[SUGGEST]'.length).trim());
                    } catch (_) {
                        pendingSuggestion = null;
                    }
                    return;
                }
                setStageStatus('AI 正在生成回答...', true);
                hideTyping();
                // 服务端用 JSON.stringify 编码 token，此处解码以还原换行符等特殊字符
                var token;
                try {
                    token = JSON.parse(event.data);
                } catch (_) {
                    token = event.data; // 兜底：解码失败则按原文使用
                }
                tlHideThinking();
                answerText += token;
                // 智能体：写进时间线的当前文字块（工具卡之后另起一段）
                if (agentTimeline || chatMode === 'agent') {
                    tlHideThinking();
                    var tlBlock = tlOpenTextBlock();
                    tlBlock.raw += token;
                    tlBlock.el.dataset.raw = tlBlock.raw;
                    tlScheduleRender();
                    return;
                }
                if (!assistant) assistant = appendAssistantMessage();
                // 节流渲染（见 scheduleStreamRender 注释）：不再每个 token 全量重排
                scheduleStreamRender();
            };

            evtSource.onerror = function (err) {
                if (errorHandled) return;
                errorHandled = true;
                console.error('SSE error:', err);
                var wasStopped = window.stopRequested;
                if (!wasStopped && retryCount < MAX_RETRIES) {
                    retryCount++;
                    closeActiveEventSource();
                    clearConnectionTimeout();
                    errorHandled = false;
                    if (lastEventSeq > 0) {
                        // 断线续传（批次D）：从已收到的最后事件续播，保留已渲染内容
                        setStageStatus('连接中断，正在续传…', true);
                        retryTimeoutId = setTimeout(function () {
                            retryTimeoutId = null;
                            var resumeUrl = '/chat/conversations/' + conversationId
                                + '/stream/resume?request_id=' + encodeURIComponent(requestId)
                                + '&last_event_id=' + lastEventSeq;
                            createEventSource(resumeUrl, requestId);
                        }, 800);
                        return;
                    }
                    // 兜底（从未收到事件）：旧整段重试路径
                    if (assistant && assistant.msgDiv) {
                        assistant.msgDiv.remove();
                        assistant = null;
                    }
                    agentTimeline = null;
                    answerText = '';
                    resetStreamRenderCache();
                    pendingCitations = [];
                    clarifyRendered = false;
                    hasReceivedData = false;
                    window.stopRequested = false;
                    setStageStatus('连接中断，正在重试...', true);
                    retryTimeoutId = setTimeout(function () {
                        retryTimeoutId = null;
                        var retryRequestId = (crypto && crypto.randomUUID) ? crypto.randomUUID() : ('req-' + Date.now() + '-' + Math.random().toString(36).slice(2));
                        var retryUrl = '/chat/conversations/' + conversationId + '/stream?query=' + encodeURIComponent(query) + '&include_web=' + includeWeb + '&request_id=' + encodeURIComponent(retryRequestId) + '&skip_user_message=true' + '&mode=' + chatMode + '&trace=1' + '&confirm_gate=' + (confirmGateOn ? '1' : '0') + skillParam;
                        retryUrl = appendDocumentIdParams(retryUrl);
                        createEventSource(retryUrl, retryRequestId);
                    }, Math.min(2000 * retryCount, 6000));
                    return;
                }
                finishStream();
                evtSource.close();
                if (wasStopped) return; // 用户主动停止，不显示错误提示
                // 断线/重试失败：在跑的卡片标失败，别让它们继续转圈或变绿
                tlAbort('已中断');
                if (agentTimeline || chatMode === 'agent') {
                    tlNote(hasReceivedData
                        ? '<div class="chat-warning mt-2">连接中断，回答可能不完整</div>'
                        : '<span class="chat-error">连接出错，请稍后重试。</span>');
                } else if (!hasReceivedData) {
                    if (!assistant) assistant = appendAssistantMessage();
                    assistant.content.innerHTML = '<span class="chat-error">连接出错，请稍后重试。</span>';
                } else {
                    if (assistant) assistant.content.innerHTML += '<div class="chat-warning mt-2">连接中断，回答可能不完整</div>';
                }
                scrollToBottom();
            };
        }

        var skipParam = window.skipUserMessageOnce ? '&skip_user_message=true' : '';
        window.skipUserMessageOnce = false;
        // 重新生成：后端先把上一条回答标记废弃，再生成新答案
        var regenerateParam = window.regenerateOnce ? '&regenerate=1' : '';
        window.regenerateOnce = false;
        var initialUrl = '/chat/conversations/' + conversationId + '/stream?query=' + encodeURIComponent(query) + '&include_web=' + includeWeb + '&request_id=' + encodeURIComponent(requestId) + '&mode=' + chatMode + '&trace=1' + '&confirm_gate=' + (confirmGateOn ? '1' : '0') + skillParam + skipParam + regenerateParam;
        // 若问答区绑定了临时文档，附上 document_ids 参数，让后端精准检索这篇文献
        initialUrl = appendDocumentIdParams(initialUrl);

        // 若在创建会话/检索阶段用户已点停止，不再发起 SSE
        if (!window.preSSEActive) {
            finishStream();
            return;
        }

        createEventSource(initialUrl, requestId);
    });

    // 快捷问题：点击后作为用户输入填入输入框，聚焦并把光标移到末尾，
    // 由用户确认后再发送（不自动提交，便于先编辑）。
    function fillQuickQuestion(question) {
        if (!queryInput || !question) return;
        queryInput.value = question;
        queryInput.style.height = 'auto';
        queryInput.style.height = Math.min(queryInput.scrollHeight, 140) + 'px';
        queryInput.focus();
        var len = queryInput.value.length;
        try { queryInput.setSelectionRange(len, len); } catch (e) { /* ignore */ }
    }

    // 事件委托：欢迎区可能随会话切换重新渲染，用委托保证按钮始终可点。
    document.addEventListener('click', function (e) {
        var card = e.target.closest('.quick-question-card');
        if (!card) return;
        e.preventDefault();
        fillQuickQuestion(card.getAttribute('data-question'));
    });

    // 向后兼容：保留全局函数入口
    window.sendQuickQuestion = fillQuickQuestion;

    // 初始化渲染服务端下发的历史消息
    renderHistory();
    syncChatEmptyState();

    // 删除会话按钮（事件委托，兼容 HTMX 动态刷新）
    if (convList) {
        convList.addEventListener('click', function (e) {
            var deleteBtn = e.target.closest('.conv-delete-btn');
            if (!deleteBtn) return;
            e.preventDefault();
            e.stopPropagation();

            var convId = deleteBtn.getAttribute('data-conversation-id');
            if (!convId) return;

            fetch('/chat/conversations/' + convId, { method: 'DELETE', redirect: 'manual' })
                .then(function (response) {
                    // redirect: 'manual' 下浏览器返回 opaqueredirect，状态码不可读
                    if (response.type === 'opaqueredirect' || response.ok || response.status === 204) {
                        window.location.href = '/chat';
                    } else {
                        showToast('删除失败，请重试', 'error');
                    }
                })
                .catch(function () {
                    showToast('删除失败，请检查网络', 'error');
                });
        });
    }

    // 切换会话前：如果旧会话还在生成，先停掉再换。
    // 会话切换是局部替换 #messages，不断流的话旧回答会继续写进新会话画面，
    // 停止按钮也会拿着旧 request_id 打到新会话上（404）。beforeRequest 时
    // conversation_id 还没换，正好拿旧值调停止接口。
    document.body.addEventListener('htmx:beforeRequest', function (e) {
        if (!e.detail.target || e.detail.target.id !== 'messages') return;
        if (!window.activeEventSource && !window.preSSEActive) return;
        var reqId = window.activeRequestId || window.lastRequestId;
        var oldConvId = getConversationId();
        if (reqId && oldConvId) {
            fetch('/chat/conversations/' + oldConvId + '/stop?request_id=' + encodeURIComponent(reqId), { method: 'POST' })
                .catch(function (err) { console.warn('切换会话时停止请求失败:', err); });
        }
        // finishStream 是 submit 处理器内部的函数，这里拿不到；就地做等价的收尾：
        // 关流 → "执行中"卡标成已停止 → 按钮复位 → 隐藏打字指示。
        window.preSSEActive = false;
        window.stopRequested = true;
        closeActiveEventSource();
        if (agentTimeline) tlFinalize(null);
        window.stopRequested = false;
        sendBtn.disabled = false;
        sendBtn.textContent = '↑';
        sendBtn.title = '发送';
        sendBtn.setAttribute('aria-label', '发送');
        sendBtn.classList.remove('chat-stop-btn');
        hideTyping();
        setStageStatus('准备就绪', false);
        // 上一轮的上下文徽章属于旧会话，换页后不再显示
        var ctxRow = document.getElementById('chat-ctx-row');
        if (ctxRow) ctxRow.hidden = true;
    });

    // HTMX 加载会话消息后重新渲染并同步状态（切对话仅断开前端订阅，不中止后台运行）
    document.body.addEventListener('htmx:afterSwap', function (e) {
        if (e.detail.target.id === 'messages') {
            if (window.activeEventSource) {
                try { window.activeEventSource.close(); } catch (err) { /* ignore */ }
                window.activeEventSource = null;
            }
            window.activeRequestId = null;
            window.activeFlowRunId = null;
            window.preSSEActive = false;
            window.stopRequested = false;
            if (sendBtn) {
                sendBtn.disabled = false;
                sendBtn.textContent = '↑';
                sendBtn.title = '发送';
                sendBtn.setAttribute('aria-label', '发送');
                sendBtn.classList.remove('chat-stop-btn');
            }
            hideTyping();
            setStageStatus('准备就绪', false);
            // 节点已被替换：重新绑定，否则后续流式渲染/追加都会写进旧节点（界面看着空白）
            messages = document.getElementById('messages');
            assistant = null;
            agentTimeline = null;
            renderHistory();
            var id = new URLSearchParams(window.location.search).get('conversation_id');
            if (id) {
                chatTheme.setAttribute('data-conversation-id', id);
                updateActiveConversation(id);
            }
            if (typeof syncActiveRuns === 'function') {
                syncActiveRuns(true);
            }
        }
    });

    // ── 文件上传功能（临时文档绑定当前对话） ────────────────────────────────────
    var attachedDocBadge = document.getElementById('attached-doc-badge');
    var attachedDocName  = document.getElementById('attached-doc-name');
    var attachedDocStatus= document.getElementById('attached-doc-status');
    var attachedDocRemove= document.getElementById('attached-doc-remove');

    function showAttachedBadge(fileName, docStatus) {
        if (!attachedDocBadge) return;
        // 多附件时显示计数（document_ids 数组天然支持多篇，逐个拼 URL 参数）
        var ids = window.attachedDocumentIds || [];
        var label = ids.length > 1
            ? (ids.length + ' 篇附件（' + fileName + ' 等）')
            : fileName;
        if (attachedDocName) attachedDocName.textContent = label;
        updateAttachedStatus(docStatus);
        attachedDocBadge.style.display = 'flex';
    }
    function hideAttachedBadge() {
        if (attachedDocBadge) attachedDocBadge.style.display = 'none';
        window.attachedDocumentId = null;
        window.attachedDocumentIds = [];
        window.attachedDocumentName = null;
        if (window._attachedDocPollTimer) { clearInterval(window._attachedDocPollTimer); window._attachedDocPollTimer = null; }
    }

    // 请求里带上会话绑定的全部附件（问答区上传的临时文献）
    function appendDocumentIdParams(url) {
        var ids = window.attachedDocumentIds || [];
        for (var i = 0; i < ids.length; i++) {
            url += '&document_ids=' + encodeURIComponent(ids[i]);
        }
        return url;
    }

    // 附件随会话落库：服务端把 id+标题放进 data-attached-docs，页面加载时回填徽章，
    // 刷新/换会话后追问仍能带上这批文献（删除会话时后端会级联清理）
    (function hydrateAttachedDocs() {
        var raw = chatTheme.getAttribute('data-attached-docs');
        if (!raw) return;
        try {
            var docs = JSON.parse(raw);
            if (!Array.isArray(docs) || !docs.length) return;
            window.attachedDocumentIds = docs.map(function (d) { return d.id; });
            window.attachedDocumentId = docs[docs.length - 1].id;
            window.attachedDocumentName = docs.length === 1
                ? docs[0].title
                : docs.length + ' 篇文献';
            showAttachedBadge(window.attachedDocumentName, 'completed');
        } catch (e) { /* 数据异常不影响页面 */ }
    })();
    function updateAttachedStatus(docStatus) {
        if (!attachedDocStatus) return;
        if (docStatus === 'completed') {
            attachedDocStatus.textContent = '已就绪 ✓';
            attachedDocStatus.className = 'attached-doc-status ready';
        } else if (docStatus === 'failed') {
            attachedDocStatus.textContent = '处理失败';
            attachedDocStatus.className = 'attached-doc-status failed';
        } else {
            attachedDocStatus.textContent = '处理中…';
            attachedDocStatus.className = 'attached-doc-status pending';
        }
    }
    function startPollDocStatus(documentId) {
        if (window._attachedDocPollTimer) clearInterval(window._attachedDocPollTimer);
        window._attachedDocPollTimer = setInterval(async function () {
            try {
                var r = await fetch('/documents/' + documentId + '/status', {
                    headers: { 'HX-Request': 'false' }
                });
                if (!r.ok) return;
                var html = await r.text();
                // 从 status fragment 里解析 data-status 属性
                var tmp = document.createElement('div');
                tmp.innerHTML = html;
                var statusEl = tmp.querySelector('[data-status]');
                var s = statusEl ? statusEl.getAttribute('data-status') : '';
                if (s === 'completed' || s === 'failed') {
                    clearInterval(window._attachedDocPollTimer);
                    window._attachedDocPollTimer = null;
                    updateAttachedStatus(s);
                    if (s === 'failed') showToast('文献处理失败，无法用于分析', 'error');
                }
            } catch (_) {}
        }, 3000);
    }

    if (attachedDocRemove) {
        attachedDocRemove.addEventListener('click', function () {
            hideAttachedBadge();
        });
    }

    // 桌面拖拽 + 多文件上传（2026-11-21）：点 📎 与拖进输入区走同一条上传管线
    async function uploadChatFiles(fileList) {
        var files = Array.prototype.slice.call(fileList || []);
        if (!files.length) return;
        var MAX_MB = 50;
        files = files.filter(function (file) {
            if (file.size > MAX_MB * 1024 * 1024) {
                showToast(file.name + ' 超过 ' + MAX_MB + 'MB 限制，已跳过', 'error');
                return false;
            }
            return true;
        });
        if (!files.length) return;

        // 确保有会话（上传前需要 conversation_id）
        var convId;
        try {
            convId = await ensureConversation(files[0].name);
        } catch (_) {
            return; // ensureConversation 内部已 showToast
        }

        attachBtn.disabled = true;
        if (uploadProgress) uploadProgress.classList.add('visible');

        for (var i = 0; i < files.length; i++) {
            var file = files[i];
            if (uploadProgressText) {
                uploadProgressText.textContent = '正在上传 ' + file.name
                    + (files.length > 1 ? '（' + (i + 1) + '/' + files.length + '）' : '') + '…';
            }
            var formData = new FormData();
            formData.append('file', file);
            try {
                var resp = await fetch('/chat/conversations/' + convId + '/upload', {
                    method: 'POST',
                    body: formData,
                });
                if (!resp.ok) {
                    var errText = '';
                    try { var errJson = await resp.json(); errText = errJson.detail || ''; } catch (_) {}
                    showToast('「' + file.name + '」上传失败：' + (errText || resp.status), 'error');
                    continue;
                }
                var data = await resp.json();
                window.attachedDocumentIds = window.attachedDocumentIds || [];
                if (window.attachedDocumentIds.indexOf(data.document_id) < 0) {
                    window.attachedDocumentIds.push(data.document_id);
                }
                window.attachedDocumentId = data.document_id;
                window.attachedDocumentName = data.file_name;
                showAttachedBadge(data.file_name, data.status);
                if (data.status !== 'completed' && data.status !== 'failed') {
                    startPollDocStatus(data.document_id);
                }
                showToast('「' + data.file_name + '」上传成功，可以提问了', 'success');
            } catch (err) {
                showToast('「' + file.name + '」上传失败：' + err.message, 'error');
            }
        }

        // 上传后恢复发送按钮（ensureConversation 内部曾将其禁用）
        attachBtn.disabled = false;
        if (uploadProgress) uploadProgress.classList.remove('visible');
        sendBtn.disabled = false;
        sendBtn.textContent = '↑';
        sendBtn.title = '发送';
        sendBtn.setAttribute('aria-label', '发送');
        sendBtn.classList.remove('chat-stop-btn');
    }

    if (attachBtn && fileInput) {
        attachBtn.addEventListener('click', function () {
            fileInput.click();
        });

        fileInput.addEventListener('change', function () {
            if (!this.files || !this.files.length) return;
            var files = this.files;
            this.value = ''; // 重置，允许重复选同一文件
            uploadChatFiles(files);
        });
    }

    // 拖拽：文件拖进输入区即上传（drop 事件从 dataTransfer 拿 File 列表）
    var chatInputArea = document.querySelector('.chat-input-area');
    if (chatInputArea) {
        ['dragenter', 'dragover'].forEach(function (evt) {
            chatInputArea.addEventListener(evt, function (e) {
                e.preventDefault();
                e.stopPropagation();
                chatInputArea.classList.add('drag-over');
            });
        });
        chatInputArea.addEventListener('dragleave', function (e) {
            // 只在真正离开输入区（进入子元素不算）时取消高亮
            if (e.relatedTarget && chatInputArea.contains(e.relatedTarget)) return;
            chatInputArea.classList.remove('drag-over');
        });
        chatInputArea.addEventListener('drop', function (e) {
            e.preventDefault();
            e.stopPropagation();
            chatInputArea.classList.remove('drag-over');
            if (e.dataTransfer && e.dataTransfer.files && e.dataTransfer.files.length) {
                uploadChatFiles(e.dataTransfer.files);
            }
        });
    }
    // 兜底：拖到输入区以外的地方松手时，别让浏览器直接打开文件
    ['dragover', 'drop'].forEach(function (evt) {
        window.addEventListener(evt, function (e) {
            if (e.target && e.target.closest && e.target.closest('.chat-input-area')) return;
            e.preventDefault();
        });
    });

    // ── 多会话后台并行状态同步与切回自动续接 ────────────────────────────────
    var activeRunsPollTimer = null;

    function updateSidebarRunningDots(runs) {
        var runningMap = {};
        (runs || []).forEach(function (r) {
            if (r && r.conversation_id) runningMap[String(r.conversation_id)] = r;
        });
        document.querySelectorAll('#conv-list .conv-item').forEach(function (item) {
            var href = item.getAttribute('href') || '';
            var m = href.match(/conversation_id=([0-9a-fA-F-]+)/);
            var cid = m ? m[1] : '';
            var dot = item.querySelector('.conv-running-dot');
            if (cid && runningMap[cid]) {
                if (!dot) {
                    dot = document.createElement('span');
                    dot.className = 'conv-running-dot';
                    dot.title = '后台运行中';
                    item.insertBefore(dot, item.firstChild);
                }
            } else if (dot) {
                dot.remove();
            }
        });
        return runningMap;
    }

    function attachBackgroundRun(conversationId, requestId) {
        if (!conversationId || !requestId || window.activeEventSource) return;
        var resumeUrl = '/chat/conversations/' + encodeURIComponent(conversationId)
            + '/stream/resume?request_id=' + encodeURIComponent(requestId)
            + '&last_event_id=0';
        var evtSource = new EventSource(resumeUrl);
        window.activeEventSource = evtSource;
        window.activeRequestId = requestId;
        window.lastRequestId = requestId;
        if (sendBtn) {
            sendBtn.disabled = false;
            sendBtn.textContent = '■';
            sendBtn.title = '停止生成';
            sendBtn.setAttribute('aria-label', '停止生成');
            sendBtn.classList.add('chat-stop-btn');
        }
        setStageStatus('已恢复后台任务流式输出…', true);
        var resumedRaw = '';
        var resumedRun = null;

        function finishResumed() {
            try { evtSource.close(); } catch (e) { /* ignore */ }
            if (window.activeEventSource === evtSource) {
                window.activeEventSource = null;
                window.activeRequestId = null;
            }
            if (sendBtn) {
                sendBtn.disabled = false;
                sendBtn.textContent = '↑';
                sendBtn.title = '发送';
                sendBtn.setAttribute('aria-label', '发送');
                sendBtn.classList.remove('chat-stop-btn');
            }
            hideTyping();
            setStageStatus('准备就绪', false);
            tlStopTickerIfIdle();
            syncActiveRuns(false);
        }

        evtSource.onmessage = function (event) {
            var data = event.data || '';
            if (data === '[DONE]') {
                if (resumedRaw && assistant && assistant.content) {
                    assistant.content.innerHTML = renderMarkdown(resumedRaw);
                    if (typeof renderMathInElement === 'function') {
                        try { renderMathInElement(assistant.content); } catch (e) { /* ignore */ }
                    }
                }
                if (resumedRun && resumedRun.agentlens_trace_id) {
                    showAgentlensTrace(resumedRun.agentlens_trace_id);
                }
                finishResumed();
                return;
            }
            if (data.startsWith('[ERROR]')) {
                finishResumed();
                return;
            }
            if (data.startsWith('[TRACE]')) {
                try { renderTraceStep(JSON.parse(data.substring(7))); } catch (e) { /* ignore */ }
                return;
            }
            if (data.startsWith('[PROSE]')) {
                try { tlAppendProse(JSON.parse(data.substring(7))); } catch (e) { /* ignore */ }
                return;
            }
            if (data.startsWith('[THINK]')) {
                try { tlAppendThinking(JSON.parse(data.substring(7))); } catch (e) { /* ignore */ }
                return;
            }
            if (data.startsWith('[RUN]')) {
                try { resumedRun = JSON.parse(data.substring(5)); } catch (e) { /* ignore */ }
                return;
            }
            if (
                data.startsWith('[CITATIONS]') ||
                data.startsWith('[ARTIFACTS]') ||
                data.startsWith('[MSG_ID]') ||
                data.startsWith('[STEPS]') ||
                data.startsWith('[PROGRESS]')
            ) {
                return;
            }
            var chunkText = data;
            try { chunkText = JSON.parse(data); } catch (e) { /* plain text fallback */ }
            if (typeof chunkText === 'string' && chunkText) {
                resumedRaw += chunkText;
                if (!assistant) assistant = appendAssistantMessage();
                if (assistant && assistant.content) {
                    assistant.content.innerHTML = renderMarkdown(resumedRaw);
                }
                if (autoScrollEnabled) scrollToBottom();
            }
        };
        evtSource.onerror = function () {
            finishResumed();
        };
    }

    function syncActiveRuns(autoAttach) {
        fetch('/chat/conversations/active-runs', { credentials: 'same-origin' })
            .then(function (resp) { return resp.ok ? resp.json() : null; })
            .then(function (data) {
                if (!data || !Array.isArray(data.runs)) return;
                var map = updateSidebarRunningDots(data.runs);
                var currentCid = chatTheme ? (chatTheme.getAttribute('data-conversation-id') || '') : '';
                if (autoAttach && currentCid && map[currentCid] && !window.activeEventSource) {
                    attachBackgroundRun(currentCid, map[currentCid].request_id);
                }
                if (data.runs.length > 0 && !activeRunsPollTimer) {
                    activeRunsPollTimer = setInterval(function () {
                        syncActiveRuns(false);
                    }, 4000);
                } else if (data.runs.length === 0 && activeRunsPollTimer) {
                    clearInterval(activeRunsPollTimer);
                    activeRunsPollTimer = null;
                }
            })
            .catch(function () { /* 静默忽略网络抖动 */ });
    }

    syncActiveRuns(true);
});
