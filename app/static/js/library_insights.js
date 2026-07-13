// 文献库洞察问答专用脚本

document.addEventListener('DOMContentLoaded', function () {
    const form = document.getElementById('insights-form');
    const queryInput = document.getElementById('insights-query');
    const messages = document.getElementById('insights-messages');
    const welcome = document.getElementById('insights-welcome');
    const sendBtn = document.getElementById('insights-send-btn');

    const CONNECTION_TIMEOUT_MS = 30000;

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
                '<div class="msg-content"><span class="content"></span></div>' +
            '</div>';
        messages.appendChild(div);
        scrollToBottom();
        return div.querySelector('.content');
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

    // 使用 pagehide 替代 beforeunload，避免 Permissions Policy violation
    window.addEventListener('pagehide', closeActiveEventSource);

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

        var evtSource = new EventSource('/library/insights/stream?query=' + encodeURIComponent(query));
        window.insightsEventSource = evtSource;
        resetTimeout();

        evtSource.onmessage = function (event) {
            resetTimeout();
            if (event.data === '[DONE]') {
                // 流结束后用 \n\n 收尾，确保最后一段被识别为已完成块
                contentEl.innerHTML = renderMarkdown(answerText + '\n\n');
                finishStream();
                evtSource.close();
                return;
            }
            if (event.data.startsWith('[ERROR]')) {
                finishStream();
                evtSource.close();
                if (!contentEl) contentEl = appendAssistantMessage();
                contentEl.innerHTML = '<span class="text-danger">' + escapeHtml(event.data.substring(7)) + '</span>';
                scrollToBottom();
                return;
            }
            hasReceivedData = true;
            if (!contentEl) contentEl = appendAssistantMessage();
            answerText += event.data;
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
                contentEl.innerHTML = '<span class="text-danger">连接出错，请稍后重试。</span>';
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
