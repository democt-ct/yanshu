/* 个人资料页：X-MOL 外部来源绑定（批次 6a-4）
 *
 * 流程：POST /chat/webauth/session 建会话 → WS /chat/webauth/{id} 收 JPEG 帧；
 * 鼠标/键盘事件按 1280x800 视图换算后回传；服务端检测到登录成功会推 login_ok。
 */
(function () {
    'use strict';

    var bindBtn = document.getElementById('xmol-bind-btn');
    if (!bindBtn) return;

    var statusBadge = document.getElementById('xmol-status-badge');
    var statusMeta = document.getElementById('xmol-status-meta');
    var unbindBtn = document.getElementById('xmol-unbind-btn');
    var modalEl = document.getElementById('webauth-modal');
    var stage = document.getElementById('webauth-stage');
    var img = document.getElementById('webauth-frame');
    var placeholder = document.getElementById('webauth-placeholder');
    var connBadge = document.getElementById('webauth-conn');
    var urlEl = document.getElementById('webauth-url');
    var hintEl = document.getElementById('webauth-hint');
    var modal = modalEl && window.bootstrap ? bootstrap.Modal.getOrCreateInstance(modalEl) : null;

    var VIEW_W = 1280;
    var VIEW_H = 800;
    var ws = null;
    var sessionId = null;
    var dragging = false;
    var lastPos = null;
    var lastMoveAt = 0;
    var wheelDx = 0;
    var wheelDy = 0;
    var wheelTimer = null;
    var finished = false;
    var userClosed = false;

    function setBadge(el, text, kind) {
        if (!el) return;
        el.className = 'badge text-bg-' + (kind || 'secondary');
        el.textContent = text;
    }

    function setHint(text, kind) {
        if (!hintEl) return;
        hintEl.textContent = text;
        hintEl.classList.toggle('is-error', kind === 'error');
        hintEl.classList.toggle('is-success', kind === 'success');
    }

    function formatTime(iso) {
        var d = new Date(iso);
        if (isNaN(d.getTime())) return iso;
        return d.toLocaleString('zh-CN', { hour12: false });
    }

    function renderStatus(data) {
        var bound = !!(data && data.bound);
        var active = bound && data.status === 'active';
        setBadge(statusBadge, active ? '已绑定' : (bound ? '登录态已失效' : '未绑定'),
            active ? 'success' : (bound ? 'warning' : 'secondary'));
        if (statusMeta) {
            if (data && data.bound_at) {
                statusMeta.textContent = '绑定时间：' + formatTime(data.bound_at);
                statusMeta.dataset.boundAt = data.bound_at;
            } else {
                statusMeta.textContent = '绑定后可提升 X-MOL 检索成功率。';
                delete statusMeta.dataset.boundAt;
            }
        }
        bindBtn.textContent = bound ? '重新绑定' : '绑定 X-MOL';
        bindBtn.dataset.bound = bound ? '1' : '0';
        if (unbindBtn) unbindBtn.hidden = !bound;
    }

    function refreshStatus() {
        return fetch('/chat/webauth/xmol/status', {
            headers: { Accept: 'application/json' },
            credentials: 'same-origin'
        }).then(function (r) {
            if (!r.ok) throw new Error('status ' + r.status);
            return r.json();
        }).then(renderStatus).catch(function () { /* 状态刷新失败不打断操作 */ });
    }

    function send(payload) {
        if (ws && ws.readyState === WebSocket.OPEN) {
            ws.send(JSON.stringify(payload));
        }
    }

    function posFromEvent(evt) {
        var rect = img.getBoundingClientRect();
        if (!rect.width || !rect.height) return { x: 0, y: 0 };
        return {
            x: Math.round((evt.clientX - rect.left) * VIEW_W / rect.width),
            y: Math.round((evt.clientY - rect.top) * VIEW_H / rect.height)
        };
    }

    function closeSocket() {
        if (ws) {
            var sock = ws;
            ws = null;
            try { sock.close(); } catch (e) { /* noop */ }
        }
    }

    function resetModal() {
        finished = false;
        userClosed = false;
        sessionId = null;
        dragging = false;
        lastPos = null;
        lastMoveAt = 0;
        wheelDx = 0;
        wheelDy = 0;
        if (wheelTimer) { clearTimeout(wheelTimer); wheelTimer = null; }
        if (img) img.removeAttribute('src');
        if (placeholder) placeholder.hidden = false;
        if (urlEl) urlEl.textContent = '';
        setBadge(connBadge, '正在连接', 'secondary');
        setHint('点页面里的输入框可直接打字；遇到滑块请按住拖动。');
    }

    function showError(message) {
        finished = true;
        setBadge(connBadge, '未完成', 'danger');
        setHint(message || '连接中断，请重新打开绑定窗口。', 'error');
        closeSocket();
    }

    function handleMessage(msg) {
        if (!msg || typeof msg !== 'object') return;
        if (msg.type === 'frame') {
            if (placeholder) placeholder.hidden = true;
            if (img && msg.image) img.src = 'data:image/jpeg;base64,' + msg.image;
            if (urlEl) urlEl.textContent = msg.url || '';
            if (!finished) setBadge(connBadge, '已连接', 'success');
            if (msg.logged_in) setHint('检测到登录成功，正在保存登录态…', 'success');
            return;
        }
        if (msg.type === 'login_ok') {
            finished = true;
            setBadge(connBadge, '登录成功', 'success');
            setHint('登录态已保存，正在刷新绑定状态…', 'success');
            closeSocket();
            setTimeout(function () {
                if (modal) modal.hide();
                refreshStatus();
            }, 800);
            return;
        }
        if (msg.type === 'login_error') {
            showError(msg.message || '登录态保存失败，请稍后重试。');
            return;
        }
        if (msg.type === 'expired') {
            showError('会话已过期（5 分钟未完成），请重新打开绑定窗口。');
        }
    }

    function connect() {
        var proto = location.protocol === 'https:' ? 'wss:' : 'ws:';
        var url = proto + '//' + location.host + '/chat/webauth/' + encodeURIComponent(sessionId);
        try {
            ws = new WebSocket(url);
        } catch (e) {
            showError('无法建立连接，请刷新页面后重试。');
            return;
        }
        ws.onopen = function () {
            setBadge(connBadge, '已连接', 'success');
        };
        ws.onmessage = function (event) {
            var msg = null;
            try { msg = JSON.parse(event.data); } catch (e) { return; }
            handleMessage(msg);
        };
        ws.onclose = function () {
            if (!finished && !userClosed) {
                showError('连接已断开，请重新打开绑定窗口。');
            }
        };
        ws.onerror = function () {
            if (!finished && !userClosed) {
                setBadge(connBadge, '连接异常', 'warning');
            }
        };
    }

    function openSession() {
        resetModal();
        if (modal) modal.show();
        if (stage) stage.focus();
        fetch('/chat/webauth/session', {
            method: 'POST',
            headers: { Accept: 'application/json' },
            credentials: 'same-origin'
        }).then(function (r) {
            if (!r.ok) throw new Error('session ' + r.status);
            return r.json();
        }).then(function (data) {
            sessionId = data.session_id;
            connect();
        }).catch(function () {
            showError('无法创建登录会话，请稍后重试。');
        });
    }

    // 鼠标：按下/移动/抬起即覆盖点击与滑块拖动
    if (stage) {
        stage.addEventListener('mousedown', function (evt) {
            if (evt.button !== 0) return;
            evt.preventDefault();
            stage.focus();
            dragging = true;
            lastPos = posFromEvent(evt);
            send({ type: 'down', x: lastPos.x, y: lastPos.y });
        });

        window.addEventListener('mousemove', function (evt) {
            if (!dragging) return;
            var now = performance.now();
            lastPos = posFromEvent(evt);
            if (now - lastMoveAt < 40) return;
            lastMoveAt = now;
            send({ type: 'move', x: lastPos.x, y: lastPos.y });
        });

        window.addEventListener('mouseup', function (evt) {
            if (!dragging) return;
            dragging = false;
            lastPos = posFromEvent(evt);
            send({ type: 'move', x: lastPos.x, y: lastPos.y });
            send({ type: 'up', x: lastPos.x, y: lastPos.y });
        });

        stage.addEventListener('wheel', function (evt) {
            evt.preventDefault();
            wheelDx += evt.deltaX;
            wheelDy += evt.deltaY;
            if (wheelTimer) return;
            wheelTimer = setTimeout(function () {
                wheelTimer = null;
                send({
                    type: 'wheel',
                    dx: Math.max(-2000, Math.min(2000, wheelDx)),
                    dy: Math.max(-2000, Math.min(2000, wheelDy))
                });
                wheelDx = 0;
                wheelDy = 0;
            }, 60);
        }, { passive: false });

        var SPECIAL_KEYS = {
            Enter: 1, Backspace: 1, Tab: 1, Escape: 1, Delete: 1,
            ArrowUp: 1, ArrowDown: 1, ArrowLeft: 1, ArrowRight: 1,
            Home: 1, End: 1, PageUp: 1, PageDown: 1
        };

        stage.addEventListener('keydown', function (evt) {
            if (evt.ctrlKey || evt.metaKey) return; // 浏览器快捷键留给本地
            if (SPECIAL_KEYS[evt.key]) {
                evt.preventDefault();
                send({ type: 'press', key: evt.key });
                return;
            }
            if (evt.key && evt.key.length === 1) {
                evt.preventDefault();
                send({ type: 'type', text: evt.key });
            }
        });

        stage.addEventListener('paste', function (evt) {
            var text = (evt.clipboardData && evt.clipboardData.getData('text')) || '';
            if (!text) return;
            evt.preventDefault();
            send({ type: 'type', text: text.slice(0, 200) });
        });

        stage.addEventListener('contextmenu', function (evt) { evt.preventDefault(); });
    }

    bindBtn.addEventListener('click', openSession);

    if (unbindBtn) {
        unbindBtn.addEventListener('click', function () {
            if (!window.confirm('确定解除 X-MOL 绑定？解除后检索将使用未登录状态。')) return;
            unbindBtn.disabled = true;
            fetch('/chat/webauth/xmol', {
                method: 'DELETE',
                headers: { Accept: 'application/json' },
                credentials: 'same-origin'
            }).then(function (r) {
                if (!r.ok) throw new Error('unbind ' + r.status);
                return r.json();
            }).then(refreshStatus).catch(function () {
                setHint('解除绑定失败，请稍后重试。', 'error');
            }).finally(function () {
                unbindBtn.disabled = false;
            });
        });
    }

    if (modalEl) {
        modalEl.addEventListener('hidden.bs.modal', function () {
            if (!finished) userClosed = true;
            closeSocket();
        });
    }

    // 服务端渲染的 UTC 时间在本地按浏览器时区显示
    if (statusMeta && statusMeta.dataset.boundAt) {
        statusMeta.textContent = '绑定时间：' + formatTime(statusMeta.dataset.boundAt);
    }
})();
