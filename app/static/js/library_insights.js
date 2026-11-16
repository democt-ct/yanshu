// 文献库洞察问答专用脚本

document.addEventListener('DOMContentLoaded', function () {
    const form = document.getElementById('insights-form');
    const queryInput = document.getElementById('insights-query');
    const messages = document.getElementById('insights-messages');
    const welcome = document.getElementById('insights-welcome');
    const sendBtn = document.getElementById('insights-send-btn');

    const CONNECTION_TIMEOUT_MS = 60000;

    // 洞察会话 ID：URL → sessionStorage → 空。后端在首个 [CONV] 帧下发后持久化，
    // 刷新页面或从别处返回时仍能接上同一轮对话。
    function readConversationId() {
        try {
            var fromUrl = new URL(window.location.href).searchParams.get('conversation_id');
            if (fromUrl) return fromUrl;
        } catch (e) { /* ignore */ }
        try {
            return sessionStorage.getItem('insights_conversation_id');
        } catch (e) {
            return null;
        }
    }

    let conversationId = readConversationId();

    function rememberConversationId(id) {
        conversationId = id;
        try {
            sessionStorage.setItem('insights_conversation_id', id);
        } catch (e) { /* ignore */ }
        try {
            var url = new URL(window.location.href);
            url.searchParams.set('conversation_id', id);
            window.history.replaceState({}, '', url);
        } catch (e) { /* ignore */ }
    }

    function scrollToBottom() {
        messages.scrollTop = messages.scrollHeight;
    }

    function appendUserMessage(text) {
        var div = document.createElement('div');
        div.className = 'insights-message user';
        div.innerHTML =
            '<div class="msg-bubble">' +
                '<div class="msg-content">' + escapeHtml(text) + '</div>' +
            '</div>';
        messages.appendChild(div);
        scrollToBottom();
    }

    function appendAssistantMessage() {
        var div = document.createElement('div');
        div.className = 'insights-message assistant';
        div.innerHTML =
            '<div class="msg-role">AI</div>' +
            '<div class="msg-bubble">' +
                '<div class="msg-content">' +
                    '<div class="stream-status small text-muted d-none">' +
                        '<span class="spinner-border spinner-border-sm me-1"></span>' +
                        '<span class="stream-status-text"></span>' +
                    '</div>' +
                    '<span class="content"></span>' +
                '</div>' +
            '</div>';
        messages.appendChild(div);
        scrollToBottom();
        return div.querySelector('.content');
    }

    // 阶段提示（理解问题 / 检索 / 生成）：回答出现前的可见反馈
    function setStreamStatus(contentEl, text) {
        var box = contentEl.parentElement.querySelector('.stream-status');
        if (!box) return;
        box.classList.remove('d-none');
        box.querySelector('.stream-status-text').textContent = text;
        scrollToBottom();
    }

    function clearStreamStatus(contentEl) {
        var box = contentEl.parentElement.querySelector('.stream-status');
        if (box) box.classList.add('d-none');
    }

    // ================================================================
    // 流式 Markdown 渲染器（Block 级增量 + 代码块感知）
    // ================================================================

    function hasUnclosedFence(text) {
        var count = 0;
        var lines = text.split('\n');
        for (var i = 0; i < lines.length; i++) {
            if (lines[i].trim().startsWith('```')) count++;
        }
        return count % 2 === 1;
    }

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

    function renderInlinePreview(text) {
        var html = escapeHtml(text);
        html = html.replace(/\*\*(.+?)\*\*/g, '<strong>$1</strong>');
        html = html.replace(/\*(.+?)\*/g, '<em>$1</em>');
        html = html.replace(/`(.+?)`/g, '<code>$1</code>');
        return html;
    }

    function fixHeadingBodySplit(text) {
        text = text.replace(/([^\n#])(#{1,6}\s)/g, '$1\n$2');
        text = text.replace(/^(#{1,6})([^#\s][^。！？.!?]*[。！？.!?])(.+)$/gm, '$1 $2\n\n$3');
        text = text.replace(/^(#{1,6}\s)([^。！？.!?\n]+[。！？.!?])([^\n]+)$/gm, '$1$2\n\n$3');
        text = text.replace(/^(#{1,6}\s)([^\n]{4,30}?)([，、；：])([^\n]+)$/gm, '$1$2$3\n\n$4');
        text = text.replace(/^(#{1,6})([^#\s][^\n]{3,29}?)([，、；：])([^\n]+)$/gm, '$1 $2$3\n\n$4');
        return text;
    }

    function renderBlocks(text) {
        var lastSplit = text.lastIndexOf('\n\n');

        if (lastSplit === -1) {
            return '<p class="streaming-pending">' + renderInlinePreview(text) + '</p>';
        }

        var completePart = text.substring(0, lastSplit);
        var pendingPart = text.substring(lastSplit + 2);
        var result = '';

        if (completePart.trim()) {
            completePart = fixHeadingBodySplit(completePart);
            var html = marked.parse(completePart, { breaks: true, gfm: true });
            html = DOMPurify.sanitize(html);
            result += html;
        }

        if (pendingPart.trim()) {
            result += '<p class="streaming-pending">' + renderInlinePreview(pendingPart) + '</p>';
        }

        return result;
    }

    function renderMarkdown(text) {
        text = text.replace(/^AI\s*\n?/, '');
        if (!text.trim()) return '';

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
                return result;
            }
        }

        return renderBlocks(text);
    }

    function closeActiveEventSource() {
        if (window.insightsEventSource) {
            try { window.insightsEventSource.close(); } catch (e) { /* ignore */ }
            window.insightsEventSource = null;
        }
    }

    // 恢复会话历史：服务端输出原始文本，这里统一渲染为 Markdown
    var historySources = document.querySelectorAll('.history-source');
    historySources.forEach(function (el) {
        var target = el.parentElement.querySelector('.content');
        if (!target) return;
        target.innerHTML = renderMarkdown((el.textContent || '') + '\n\n');
    });
    if (historySources.length) {
        scrollToBottom();
    }

    // 使用 pagehide 替代 beforeunload，避免 Permissions Policy violation
    window.addEventListener('pagehide', closeActiveEventSource);

    // 开始新对话：清掉续接的会话并恢复欢迎区
    var newChatBtn = document.getElementById('insights-new-conversation');
    if (newChatBtn) {
        newChatBtn.addEventListener('click', function () {
            closeActiveEventSource();
            conversationId = null;
            try { sessionStorage.removeItem('insights_conversation_id'); } catch (e) { /* ignore */ }
            try {
                var url = new URL(window.location.href);
                url.searchParams.delete('conversation_id');
                window.history.replaceState({}, '', url);
            } catch (e) { /* ignore */ }
            Array.prototype.forEach.call(
                messages.querySelectorAll('.insights-message'),
                function (el) { el.remove(); }
            );
            if (welcome) {
                if (welcome.parentElement !== messages) messages.appendChild(welcome);
                welcome.style.display = '';
            }
            sendBtn.disabled = false;
            sendBtn.innerHTML = '<i class="bi bi-send"></i> 发送';
            queryInput.focus();
        });
    }

    form.addEventListener('submit', function (e) {
        e.preventDefault();
        var query = queryInput.value.trim();
        if (!query) return;

        closeActiveEventSource();

        if (welcome) {
            welcome.style.display = 'none';
        }

        appendUserMessage(query);
        queryInput.value = '';
        sendBtn.disabled = true;
        sendBtn.innerHTML = '<span class="spinner-border spinner-border-sm me-1"></span>思考中';

        var contentEl = null;
        var answerText = '';
        var hasReceivedData = false;
        var errorHandled = false;
        var timeoutId = null;

        function resetTimeout() {
            if (timeoutId) clearTimeout(timeoutId);
            timeoutId = setTimeout(function () {
                if (window.insightsEventSource) {
                    window.insightsEventSource.close();
                }
                sendBtn.disabled = false;
                sendBtn.innerHTML = '<i class="bi bi-send"></i> 发送';
                if (!contentEl) contentEl = appendAssistantMessage();
                contentEl.innerHTML = '<span class="text-danger">连接超时，请稍后重试。</span>';
                scrollToBottom();
                window.insightsEventSource = null;
            }, CONNECTION_TIMEOUT_MS);
        }

        function finishStream() {
            if (timeoutId) {
                clearTimeout(timeoutId);
                timeoutId = null;
            }
            sendBtn.disabled = false;
            sendBtn.innerHTML = '<i class="bi bi-send"></i> 发送';
            window.insightsEventSource = null;
        }

        var evtUrl = '/library/insights/stream?query=' + encodeURIComponent(query);
        if (conversationId) {
            evtUrl += '&conversation_id=' + encodeURIComponent(conversationId);
        }
        var evtSource = new EventSource(evtUrl);
        window.insightsEventSource = evtSource;
        resetTimeout();

        evtSource.onmessage = function (event) {
            resetTimeout();
            var data = event.data;
            if (data === '[DONE]') {
                // 流结束后用 \n\n 收尾，确保最后一段被识别为已完成块
                if (!contentEl) contentEl = appendAssistantMessage();
                clearStreamStatus(contentEl);
                contentEl.innerHTML = renderMarkdown(answerText + '\n\n');
                finishStream();
                evtSource.close();
                return;
            }
            if (data.startsWith('[ERROR]')) {
                finishStream();
                evtSource.close();
                if (!contentEl) contentEl = appendAssistantMessage();
                clearStreamStatus(contentEl);
                contentEl.innerHTML = '<span class="text-danger">' + escapeHtml(data.substring(7)) + '</span>';
                scrollToBottom();
                return;
            }
            // 控制帧：会话 ID / 阶段状态 / 质量提示 / 心跳
            if (data.startsWith('[CONV]')) {
                rememberConversationId(data.substring(6).trim());
                return;
            }
            if (data.startsWith('[STATUS]')) {
                if (!contentEl) contentEl = appendAssistantMessage();
                setStreamStatus(contentEl, data.substring(8).trim());
                return;
            }
            if (data.startsWith('[NOTICE]')) {
                if (!contentEl) contentEl = appendAssistantMessage();
                var notice = document.createElement('div');
                notice.className = 'text-warning-emphasis small mt-2';
                notice.textContent = '提示：' + data.substring(8).trim();
                contentEl.parentElement.appendChild(notice);
                return;
            }
            if (data.startsWith('[PING]')) {
                return;
            }
            hasReceivedData = true;
            if (!contentEl) contentEl = appendAssistantMessage();
            clearStreamStatus(contentEl);
            // 新服务端把 token 做 JSON 编码（避免换行截断）；兼容旧纯文本帧
            var token = data;
            if (data.charAt(0) === '"') {
                try {
                    var parsed = JSON.parse(data);
                    if (typeof parsed === 'string') token = parsed;
                } catch (e) { /* 旧服务端纯文本 token，按原样追加 */ }
            }
            answerText += token;
            contentEl.innerHTML = renderMarkdown(answerText);
            scrollToBottom();
        };

        evtSource.onerror = function (err) {
            if (errorHandled) return;
            errorHandled = true;
            console.error('SSE error:', err);
            finishStream();
            evtSource.close();
            if (!hasReceivedData) {
                if (!contentEl) contentEl = appendAssistantMessage();
                clearStreamStatus(contentEl);
                contentEl.innerHTML = '<span class="text-danger">连接出错，请稍后重试。</span>';
            } else if (contentEl) {
                // 已收到部分回答：明确告知不完整，避免用户把它当成完整答案
                clearStreamStatus(contentEl);
                var tip = document.createElement('div');
                tip.className = 'text-danger small mt-2';
                tip.textContent = '（连接中断，上面的回答可能不完整，请重试）';
                contentEl.parentElement.appendChild(tip);
            }
            scrollToBottom();
        };
    });

    window.sendInsightQuestion = function (question) {
        queryInput.value = question;
        form.dispatchEvent(new Event('submit'));
    };
});

function escapeHtml(text) {
    const div = document.createElement('div');
    div.textContent = text;
    return div.innerHTML;
}
