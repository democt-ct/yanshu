// 聊天页面专用脚本
// 依赖：全局的 copyToClipboard、showToast、escapeHtml（由 app/static/js/app.js 提供）
// 以及 marked、DOMPurify、highlight.js（由 chat.html extra_head 提供）

document.addEventListener('DOMContentLoaded', function () {
    const form = document.getElementById('chat-form');
    const queryInput = document.getElementById('query');
    const messages = document.getElementById('messages');
    const sendBtn = document.getElementById('send-btn');
    const chatContainer = document.getElementById('chat-container');
    const typingIndicator = document.getElementById('typing-indicator');
    const chatTheme = document.getElementById('chat-theme');
    const convList = document.getElementById('conv-list');
    const messagesArea = document.getElementById('chat-messages-area');
    const includeWebSwitch = document.getElementById('include-web-switch');
    const rightbar = document.getElementById('chat-rightbar');
    const rightbarToggle = document.getElementById('chat-rightbar-toggle');
    const rightbarExpandBtn = document.getElementById('rightbar-expand-btn');
    const rightbarList = document.getElementById('rightbar-list');
    const rightbarEmpty = document.getElementById('rightbar-empty');
    const stageStatus = document.getElementById('chat-stage-status');
    const stageText = document.getElementById('stage-text');
    const attachBtn = document.getElementById('attach-btn');
    const fileInput = document.getElementById('file-input');
    const uploadProgress = document.getElementById('upload-progress');
    const uploadProgressText = document.getElementById('upload-progress-text');
    const modeButtons = document.querySelectorAll('.chat-mode-btn');
    const modeHint = document.getElementById('chat-mode-hint');
    const webChip = document.getElementById('web-chip');
    let autoScrollEnabled = true;
    let chatMode = 'chat';  // chat 快速问答 / deep 深度研究

    // 模式切换：深度研究默认联网，联网开关置灰（后端忽略该开关）
    function syncModeUI() {
        modeButtons.forEach(function (btn) {
            btn.classList.toggle('active', btn.dataset.mode === chatMode);
        });
        const isDeep = chatMode === 'deep';
        if (modeHint) modeHint.classList.toggle('show', isDeep);
        if (includeWebSwitch) {
            includeWebSwitch.disabled = isDeep;
            if (isDeep) includeWebSwitch.checked = true;
        }
        if (webChip) webChip.classList.toggle('opacity-50', isDeep);
    }
    modeButtons.forEach(function (btn) {
        btn.addEventListener('click', function () {
            if (submitLocked()) return;
            chatMode = btn.dataset.mode === 'deep' ? 'deep' : 'chat';
            syncModeUI();
        });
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
    const convExpandBtn = document.getElementById('conv-expand-btn');
    // chatTheme 已在上方声明

    function collapseConvPanel() {
        if (chatConvPanel) chatConvPanel.classList.add('collapsed');
    }
    function expandConvPanel() {
        if (chatConvPanel) chatConvPanel.classList.remove('collapsed');
    }
    if (convCollapseBtn) convCollapseBtn.addEventListener('click', collapseConvPanel);
    if (convExpandBtn) convExpandBtn.addEventListener('click', expandConvPanel);

    // 右侧参考资料栏展开/收起
    if (rightbar && rightbarToggle) {
        rightbarToggle.addEventListener('click', function () {
            rightbar.classList.remove('expanded');
            rightbarExpandBtn.classList.remove('visible');
        });
    }

    // 右侧栏展开按钮
    if (rightbarExpandBtn) {
        rightbarExpandBtn.addEventListener('click', function () {
            rightbar.classList.add('expanded');
            rightbarExpandBtn.classList.remove('visible');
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

    function appendCitations(msgDiv, citations) {
        if (!citations || citations.length === 0) return;

        var bubble = msgDiv.querySelector('.msg-bubble');
        if (!bubble) return;

        var block = document.createElement('div');
        block.className = 'citation-block';
        block.style.display = 'block';
        var label = document.createElement('strong');
        label.textContent = '本次检索资料：';
        block.appendChild(label);

        var ul = document.createElement('ul');
        ul.className = 'citation-list';
        citations.forEach(function (c) {
            if (!c) return;
            var li = document.createElement('li');
            var displayText = '[' + (c.number || '') + '] ' + (c.title || '');
            var url = c.url;
            if (url && isSafeUrl(url)) {
                var a = document.createElement('a');
                a.href = url;
                a.target = '_blank';
                a.rel = 'noopener';
                a.className = 'citation-link';
                a.textContent = displayText;
                li.appendChild(a);
            } else {
                var span = document.createElement('span');
                span.textContent = displayText;
                li.appendChild(span);
            }
            ul.appendChild(li);
        });
        block.appendChild(ul);
        bubble.parentNode.insertBefore(block, bubble.nextSibling);

        // 同步更新右侧参考资料栏
        renderRightbar(citations);
    }

    /**
     * 回答完成后，在消息气泡下方渲染问答观测指标条：
     * 耗时、检索命中数、缓存/校验徽标与"查看观测"按钮（点击打开观测弹窗；全部走 textContent，防 XSS）。
     */
    function appendRunMetrics(msgDiv, run) {
        var bubble = msgDiv.querySelector('.msg-bubble');
        if (!bubble || !run) return;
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
        bar.textContent = parts.join(' · ') + ' ';
        if (run.run_id) {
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
                fbBtn.textContent = fb === 'helpful' ? '👍' : '👎';
                group.appendChild(fbBtn);
            });
            bar.appendChild(group);
        }
        bubble.parentNode.insertBefore(bar, bubble.nextSibling);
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
        perfSec.appendChild(qaRunFieldRow('Wiki 命中', run.wiki_count || 0));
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
            btn.textContent = '已存 Wiki';
            var link = document.createElement('a');
            link.href = d.url || ('/wiki/pages/' + d.slug);
            link.className = 'btn btn-link btn-sm p-0 ms-1';
            link.textContent = '查看';
            btn.parentNode.appendChild(link);
        }).catch(function (err) {
            btn.disabled = false;
            btn.textContent = '保存失败，重试';
            console.error('存入知识库失败:', err);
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
        btn.innerHTML = '<i class="bi bi-journal-plus me-1"></i>保存到 Wiki';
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
            var meta = c.type === 'local' ? '本地文献' : (c.type === 'wiki' ? '知识库' : '联网论文');
            metaDiv.textContent = meta + (url && isSafeUrl(url) ? ' · 点击查看原文' : '');

            if (url && isSafeUrl(url)) {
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

    function parseCitationsFromMsg(msgDiv) {
        var citations = [];
        msgDiv.querySelectorAll('.citation-list li').forEach(function (li) {
            var link = li.querySelector('a');
            var text = li.textContent.trim();
            var match = text.match(/^\[(\d+)\]\s*(.*)$/);
            var number = match ? match[1] : '';
            var title = match ? match[2] : text;
            var url = link ? link.getAttribute('href') : null;
            var type = 'local';
            if (url) {
                if (url.indexOf('/wiki/') === 0) type = 'wiki';
                else if (url.indexOf('/documents/') === 0) type = 'local';
                else type = 'web';
            }
            citations.push({ number: number, title: title, url: url, type: type });
        });
        return citations;
    }

    function isNearBottom() {
        return messagesArea.scrollHeight - messagesArea.scrollTop - messagesArea.clientHeight <= 50;
    }

    messagesArea.addEventListener('scroll', function () {
        autoScrollEnabled = isNearBottom();
    });

    queryInput.addEventListener('input', function () {
        this.style.height = 'auto';
        this.style.height = Math.min(this.scrollHeight, 140) + 'px';
    });

    queryInput.addEventListener('keydown', function (e) {
        if (e.isComposing) return;
        if (e.key === 'Enter' && !e.shiftKey) {
            e.preventDefault();
            form.dispatchEvent(new Event('submit'));
        }
    });

    function scrollToBottom() {
        messagesArea.scrollTop = messagesArea.scrollHeight;
    }

    function getConversationId() {
        return chatTheme.getAttribute('data-conversation-id') ||
               new URLSearchParams(window.location.search).get('conversation_id');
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
     * 提取消息文本用于复制：将 HTML 块级结构产生的换行/空行压缩为单个空格，
     * 避免粘贴到输入框后出现上下行或大量空白。
     */
    function getMessageCopyText(contentEl) {
        if (!contentEl) return '';
        var text = contentEl.innerText || contentEl.textContent || '';
        return text.replace(/\s+/g, ' ').trim();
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
                contentEl.innerHTML = renderMarkdown(rawText);
                highlightCode(msg);
            }
            wireCopyButton(msg);
        });
        updateWelcomeState();

        // 历史会话加载后，把最后一条 AI 回答的引用同步到右侧资料栏
        var assistantMsgs = messages.querySelectorAll('.chat-message.assistant-msg');
        if (assistantMsgs.length > 0) {
            var lastAssistant = assistantMsgs[assistantMsgs.length - 1];
            renderRightbar(parseCitationsFromMsg(lastAssistant));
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
                queryInput.value = last.textContent.trim();
                queryInput.style.height = 'auto';
                queryInput.style.height = Math.min(queryInput.scrollHeight, 140) + 'px';
                form.dispatchEvent(new Event('submit'));
            }
        });

        scrollToBottom();
        return { content: contentEl, msgDiv: div };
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
        // 0. 确保 ## 标记在行首 —— 处理 LLM 把 ## 嵌在段落中间的情况
        //    "方法。## 架构" → "方法。\n## 架构"
        //    [^\n#] 避免匹配行首已有的 ## 和 "###" 等三级以上标题
        text = text.replace(/([^\n#])(#{1,6}\s)/g, '$1\n$2');

        // 1. 无空格格式 + 句末标点：##标题。正文
        text = text.replace(/^(#{1,6})([^#\s][^。！？.!?]*[。！？.!?])(.+)$/gm, '$1 $2\n\n$3');
        // 2. 有空格格式 + 句末标点：## 标题。正文（LLM 最常见输出）
        text = text.replace(/^(#{1,6}\s)([^。！？.!?\n]+[。！？.!?])([^\n]+)$/gm, '$1$2\n\n$3');

        // 3. 有空格格式 + 句中停顿标点（，、；：）：## 核心结论，正文...
        //    {4,30}? 保证标题至少 4 字，且优先在第一个停顿标点处拆分
        text = text.replace(/^(#{1,6}\s)([^\n]{4,30}?)([，、；：])([^\n]+)$/gm, '$1$2$3\n\n$4');
        // 4. 无空格格式 + 句中停顿标点
        text = text.replace(/^(#{1,6})([^#\s][^\n]{3,29}?)([，、；：])([^\n]+)$/gm, '$1 $2$3\n\n$4');

        return text;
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
            completePart = fixHeadingBodySplit(completePart);
            var html = marked.parse(completePart, { breaks: true, gfm: true });
            html = DOMPurify.sanitize(html);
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

        // ---- 代码块感知：未闭合时，尾部按纯代码渲染 ----
        if (hasUnclosedFence(text)) {
            var fenceIdx = findFenceStart(text);
            if (fenceIdx >= 0) {
                var lines = text.split('\n');
                var beforeFence = lines.slice(0, fenceIdx).join('\n');
                var codeLines = lines.slice(fenceIdx).join('\n');

                var result = '';
                if (beforeFence.trim()) {
                    result += renderBlocks(beforeFence);
                }
                result += '<pre><code>' + escapeHtml(codeLines) + '</code></pre>';
                return wrapCodeBlocks(result);
            }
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
                body: 'title=' + encodeURIComponent(query.substring(0, 500))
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

    function closeActiveEventSource() {
        if (window.activeEventSource) {
            try { window.activeEventSource.close(); } catch (e) { /* ignore */ }
            window.activeEventSource = null;
        }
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
            var activeRequestId = window.activeRequestId;
            var activeConversationId = getConversationId();
            if (activeRequestId && activeConversationId) {
                sendBtn.disabled = true;
                setStageStatus('正在停止生成...', true);
                fetch('/chat/conversations/' + activeConversationId + '/stop?request_id=' + encodeURIComponent(activeRequestId), {
                    method: 'POST'
                }).catch(function (err) {
                    console.warn('停止请求失败:', err);
                }).finally(function () {
                    closeActiveEventSource();
                    finishStream();
                });
            } else {
                closeActiveEventSource();
                finishStream();
            }
            return;
        }

        var query = queryInput.value.trim();
        if (!query) return;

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
        var submitAttachments = window.attachedDocumentId
            ? [{ document_id: window.attachedDocumentId, file_name: window.attachedDocumentName || '文献' }]
            : null;
        appendUserMessage(query, submitAttachments);
        queryInput.value = '';
        queryInput.style.height = 'auto';
        showTyping();

        var assistant = null;
        var answerText = '';
        var pendingCitations = [];
        var pendingRun = null;
        var clarifyRendered = false;
        var hasReceivedData = false;
        var errorHandled = false;
        var retryCount = 0;
        var MAX_RETRIES = 2;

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
                finishStream();
                if (!assistant) assistant = appendAssistantMessage();
                assistant.content.innerHTML = '<span class="chat-error">响应时间较长，请检查网络或稍后重试。复杂问题需要检索文献，可能需要更长时间。</span>';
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
            setStageStatus('准备就绪', false);
            window.activeEventSource = null;
            window.activeRequestId = null;
            window.stopRequested = false;
            window.preSSEActive = false;
        }

        var includeWeb = includeWebSwitch && includeWebSwitch.checked ? 'true' : 'false';
        // 生成唯一请求 ID，用于服务端停止生成
        var requestId = (crypto && crypto.randomUUID) ? crypto.randomUUID() : ('req-' + Date.now() + '-' + Math.random().toString(36).slice(2));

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
                if (event.data === '[DONE]') {
                    // 流结束后再完整渲染一次，确保最终格式正确；
                    // 澄清气泡场景（answerText 为空）保留气泡，仅补运行指标
                    if (assistant && !(clarifyRendered && !answerText)) {
                        assistant.content.innerHTML = renderMarkdown(answerText + '\n\n');
                        highlightCode(assistant.msgDiv);
                    }
                    if (assistant) {
                        var researchDone = assistant.msgDiv.querySelector('.chat-research-status');
                        if (researchDone) researchDone.textContent = '✔ 研究完成';
                        if (pendingCitations.length > 0) {
                            appendCitations(assistant.msgDiv, pendingCitations);
                        }
                        if (pendingRun) {
                            appendRunMetrics(assistant.msgDiv, pendingRun);
                        }
                    }
                    finishStream();
                    evtSource.close();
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
                    if (!assistant) assistant = appendAssistantMessage();
                    assistant.content.innerHTML =
                        '<div class="chat-clarify"><i class="bi bi-patch-question me-2"></i>'
                        + escapeHtml(clarifyText)
                        + '</div>';
                    scrollToBottom();
                    return;
                }
                if (event.data.startsWith('[ERROR]')) {
                    finishStream();
                    evtSource.close();
                    if (!assistant) assistant = appendAssistantMessage();
                    assistant.content.innerHTML = '<span class="chat-error">' + escapeHtml(event.data.substring(7)) + '</span>';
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
                if (event.data.startsWith('[RESEARCH]')) {
                    // 深度研究阶段事件：规划 / 检索 / 已检索 / 撰写
                    var researchPayload = {};
                    try {
                        researchPayload = JSON.parse(event.data.slice('[RESEARCH]'.length).trim());
                    } catch (_) {
                        researchPayload = {};
                    }
                    var detail = researchPayload.detail || '深度研究中…';
                    setStageStatus(detail, true);
                    hideTyping();
                    if (!assistant) assistant = appendAssistantMessage();
                    var statusRow = assistant.msgDiv.querySelector('.chat-research-status');
                    if (!statusRow) {
                        statusRow = document.createElement('div');
                        statusRow.className = 'chat-research-status';
                        assistant.msgDiv.querySelector('.msg-bubble').prepend(statusRow);
                    }
                    var phasePrefix = {
                        planning: '🧭 ',
                        retrieving: '🔍 ',
                        retrieved: '📚 ',
                        writing: '✍️ ',
                    }[researchPayload.phase] || '🔎 ';
                    statusRow.textContent = phasePrefix + detail;
                    if (autoScrollEnabled) scrollToBottom();
                    return;
                }
                if (event.data.startsWith('[STATUS]')) {
                    // 保留服务端心跳，避免首字节超时；不展示检索内部阶段。
                    return;
                }
                setStageStatus('AI 正在生成回答...', true);
                hideTyping();
                if (!assistant) assistant = appendAssistantMessage();
                // 服务端用 JSON.stringify 编码 token，此处解码以还原换行符等特殊字符
                var token;
                try {
                    token = JSON.parse(event.data);
                } catch (_) {
                    token = event.data; // 兜底：解码失败则按原文使用
                }
                answerText += token;
                // 实时渲染 Markdown，保持格式跟随输出
                assistant.content.innerHTML = renderMarkdown(answerText);
                highlightCode(assistant.msgDiv);
                if (autoScrollEnabled) scrollToBottom();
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
                    // 移除可能不完整的助手消息，重试时重新生成
                    if (assistant && assistant.msgDiv) {
                        assistant.msgDiv.remove();
                        assistant = null;
                    }
                    answerText = '';
                    pendingCitations = [];
                    clarifyRendered = false;
                    hasReceivedData = false;
                    errorHandled = false;
                    window.stopRequested = false;
                    setStageStatus('连接中断，正在重试...', true);
                    retryTimeoutId = setTimeout(function () {
                        retryTimeoutId = null;
                        var retryRequestId = (crypto && crypto.randomUUID) ? crypto.randomUUID() : ('req-' + Date.now() + '-' + Math.random().toString(36).slice(2));
                        var retryUrl = '/chat/conversations/' + conversationId + '/stream?query=' + encodeURIComponent(query) + '&include_web=' + includeWeb + '&request_id=' + encodeURIComponent(retryRequestId) + '&skip_user_message=true' + '&mode=' + chatMode;
                        if (window.attachedDocumentId) {
                            retryUrl += '&document_ids=' + encodeURIComponent(window.attachedDocumentId);
                        }
                        createEventSource(retryUrl, retryRequestId);
                    }, Math.min(2000 * retryCount, 6000));
                    return;
                }
                finishStream();
                evtSource.close();
                if (wasStopped) return; // 用户主动停止，不显示错误提示
                if (!hasReceivedData) {
                    if (!assistant) assistant = appendAssistantMessage();
                    assistant.content.innerHTML = '<span class="chat-error">连接出错，请稍后重试。</span>';
                } else {
                    if (assistant) assistant.content.innerHTML += '<div class="chat-warning mt-2">连接中断，回答可能不完整</div>';
                }
                scrollToBottom();
            };
        }

        var initialUrl = '/chat/conversations/' + conversationId + '/stream?query=' + encodeURIComponent(query) + '&include_web=' + includeWeb + '&request_id=' + encodeURIComponent(requestId) + '&mode=' + chatMode;
        // 若问答区绑定了临时文档，附上 document_ids 参数，让后端精准检索这篇文献
        if (window.attachedDocumentId) {
            initialUrl += '&document_ids=' + encodeURIComponent(window.attachedDocumentId);
        }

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

    // HTMX 加载会话消息后重新渲染并同步状态
    document.body.addEventListener('htmx:afterSwap', function (e) {
        if (e.detail.target.id === 'messages') {
            renderHistory();
            var id = new URLSearchParams(window.location.search).get('conversation_id');
            if (id) {
                chatTheme.setAttribute('data-conversation-id', id);
                updateActiveConversation(id);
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
        if (attachedDocName) attachedDocName.textContent = fileName;
        updateAttachedStatus(docStatus);
        attachedDocBadge.style.display = 'flex';
    }
    function hideAttachedBadge() {
        if (attachedDocBadge) attachedDocBadge.style.display = 'none';
        window.attachedDocumentId = null;
        window.attachedDocumentName = null;
        if (window._attachedDocPollTimer) { clearInterval(window._attachedDocPollTimer); window._attachedDocPollTimer = null; }
    }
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

    if (attachBtn && fileInput) {
        attachBtn.addEventListener('click', function () {
            fileInput.click();
        });

        fileInput.addEventListener('change', async function () {
            if (!this.files || !this.files.length) return;
            var file = this.files[0];
            this.value = ''; // 重置，允许重复选同一文件

            var MAX_MB = 50;
            if (file.size > MAX_MB * 1024 * 1024) {
                showToast('文件大小超过 ' + MAX_MB + 'MB 限制', 'error');
                return;
            }

            // 确保有会话（上传前需要 conversation_id）
            var convId;
            try {
                convId = await ensureConversation(file.name);
            } catch (_) {
                return; // ensureConversation 内部已 showToast
            }

            // 显示上传进度
            attachBtn.disabled = true;
            if (uploadProgress) uploadProgress.classList.add('visible');
            if (uploadProgressText) uploadProgressText.textContent = '正在上传 ' + file.name + '…';

            var formData = new FormData();
            formData.append('file', file);

            try {
                // 上传到会话专属端点，返回 JSON {document_id, file_name, status}
                var resp = await fetch('/chat/conversations/' + convId + '/upload', {
                    method: 'POST',
                    body: formData,
                });

                if (resp.ok) {
                    var data = await resp.json();
                    window.attachedDocumentId = data.document_id;
                    window.attachedDocumentName = data.file_name;
                    showAttachedBadge(data.file_name, data.status);
                    // 上传成功后重置发送按钮（ensureConversation 内部将其禁用，需手动恢复）
                    sendBtn.disabled = false;
                    sendBtn.textContent = '↑';
                    sendBtn.title = '发送';
                    sendBtn.setAttribute('aria-label', '发送');
                    sendBtn.classList.remove('chat-stop-btn');
                    // 若后端已返回 completed 无需轮询；若仍是 pending 则轮询
                    if (data.status !== 'completed' && data.status !== 'failed') {
                        startPollDocStatus(data.document_id);
                    }
                    showToast('「' + data.file_name + '」上传成功，可以提问了', 'success');
                } else {
                    var errText = '';
                    try { var errJson = await resp.json(); errText = errJson.detail || ''; } catch (_) {}
                    showToast('上传失败：' + (errText || resp.status), 'error');
                }
            } catch (err) {
                showToast('上传失败：' + err.message, 'error');
            } finally {
                attachBtn.disabled = false;
                if (uploadProgress) uploadProgress.classList.remove('visible');
            }
        });
    }
});
