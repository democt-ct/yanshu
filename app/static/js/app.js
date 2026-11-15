// 研枢 - 全局前端脚本

document.addEventListener("DOMContentLoaded", function () {
    // 侧边栏切换
    const sidebar = document.getElementById("sidebar");
    const sidebarToggle = document.getElementById("sidebar-toggle");
    const sidebarOverlay = document.getElementById("sidebar-overlay");
    const mainWrapper = document.getElementById("main-wrapper");

    if (sidebarToggle && sidebar) {
        // 全站统一导航抽屉：三根横线弹出/收起，所有页面、所有宽度行为一致。
        // 不再有"桌面折叠 + 移动端抽屉"两套状态机（collapsed/localStorage 与
        // 抽屉开合互相打架，是"三根横线经常弹不出来"的历史根因）。
        function setNav(open) {
            document.body.classList.toggle("nav-open", open);
            if (sidebarOverlay) sidebarOverlay.classList.toggle("show", open);
        }

        const isChatPage = document.body.classList.contains("page-chat");
        const chatConvPanel = document.getElementById("chat-conversations");
        if (isChatPage && chatConvPanel) {
            // 聊天页：三根横线 = 收起/展开左侧对话历史栏（图标按钮，无文字），
            // 与 chat.js 共用 convCollapsed 状态；全站导航抽屉在聊天页不弹出。
            sidebarToggle.addEventListener("click", function () {
                const collapsed = chatConvPanel.classList.toggle("collapsed");
                const layout = document.querySelector(".chat-layout");
                if (layout) layout.classList.toggle("sidebar-collapsed", collapsed);
                try {
                    localStorage.setItem("convCollapsed", collapsed ? "1" : "0");
                } catch (e) { /* 隐私模式 */ }
            });
        } else {
            // 桌面端：侧栏常驻，三根横线在"展开 / 64px 图标栏"之间切换
            // （2026-11-15 用户拍板：收起只留图标，不弹抽屉）；
            // 移动端（<992px）空间不够，保持抽屉弹出。
            const desktopMq = window.matchMedia("(min-width: 992px)");
            function applyNavCollapsed(collapsed) {
                sidebar.classList.toggle("collapsed", collapsed);
                document.body.classList.toggle("nav-collapsed", collapsed);
                try {
                    localStorage.setItem("navCollapsed", collapsed ? "1" : "0");
                } catch (e) { /* 隐私模式 */ }
            }
            try {
                if (localStorage.getItem("navCollapsed") === "1") {
                    applyNavCollapsed(true);
                }
            } catch (e) { /* 隐私模式 */ }
            sidebarToggle.addEventListener("click", function () {
                if (desktopMq.matches) {
                    applyNavCollapsed(!sidebar.classList.contains("collapsed"));
                } else {
                    setNav(!document.body.classList.contains("nav-open"));
                }
            });
        }

        // 点击遮罩关闭（所有宽度）
        if (sidebarOverlay) {
            sidebarOverlay.addEventListener("click", function () {
                setNav(false);
            });
        }

        // 移动端滑动手势关闭抽屉
        let touchStartX = 0;
        sidebar.addEventListener('touchstart', function(e) {
            touchStartX = e.touches[0].clientX;
        }, { passive: true });

        sidebar.addEventListener('touchmove', function(e) {
            const touchX = e.touches[0].clientX;
            if (touchStartX - touchX > 50) setNav(false);
        }, { passive: true });
    }

    // 键盘快捷键
    document.addEventListener('keydown', function(e) {
        // Ctrl+B 或 Cmd+B 切换侧边栏
        if ((e.ctrlKey || e.metaKey) && e.key === 'b') {
            e.preventDefault();
            if (sidebarToggle) sidebarToggle.click();
        }

        // Ctrl+K 或 Cmd+K 聚焦搜索
        if ((e.ctrlKey || e.metaKey) && e.key === 'k') {
            e.preventDefault();
            const searchInput = document.querySelector('input[name="q"]');
            if (searchInput) {
                searchInput.focus();
            } else {
                window.location.href = '/search';
            }
        }

        // ? 显示快捷键帮助
        if (e.key === '?' && !e.ctrlKey && !e.metaKey && !e.altKey) {
            const activeElement = document.activeElement;
            if (activeElement && (activeElement.tagName === 'INPUT' || activeElement.tagName === 'TEXTAREA')) {
                return;
            }
            e.preventDefault();
            toggleShortcutsPanel();
        }

        // ESC 关闭快捷键面板和侧边栏
        if (e.key === 'Escape') {
            const shortcutsPanel = document.getElementById('shortcuts-panel');
            if (shortcutsPanel && shortcutsPanel.classList.contains('show')) {
                shortcutsPanel.classList.remove('show');
                return;
            }
            if (document.body.classList.contains('nav-open')) {
                document.body.classList.remove('nav-open');
                if (sidebarOverlay) sidebarOverlay.classList.remove('show');
            }
        }
    });

    // 回到顶部按钮
    const backToTop = document.createElement('button');
    backToTop.className = 'back-to-top';
    backToTop.innerHTML = '<i class="bi bi-arrow-up"></i>';
    backToTop.setAttribute('aria-label', '回到顶部');
    backToTop.addEventListener('click', function() {
        window.scrollTo({ top: 0, behavior: 'smooth' });
    });
    document.body.appendChild(backToTop);

    let scrollTimeout;
    window.addEventListener('scroll', function() {
        clearTimeout(scrollTimeout);
        scrollTimeout = setTimeout(function() {
            if (window.scrollY > 300) {
                backToTop.classList.add('show');
            } else {
                backToTop.classList.remove('show');
            }
        }, 100);
    }, { passive: true });

    // 快捷键提示面板
    createShortcutsPanel();

    // HTMX 全局配置
    document.body.addEventListener("htmx:configRequest", function (evt) {
        // 可在此添加全局请求头，例如 CSRF Token
        // evt.detail.headers["X-Requested-With"] = "XMLHttpRequest";
    });

    // HTMX 请求错误处理
    document.body.addEventListener("htmx:responseError", function (evt) {
        console.error("HTMX 请求失败:", evt.detail);
        let message = "请求失败，请稍后重试";
        if (evt.detail.xhr && evt.detail.xhr.status === 403) {
            message = "权限不足，无法执行此操作";
        } else if (evt.detail.xhr && evt.detail.xhr.status === 404) {
            message = "请求的资源不存在";
        } else if (evt.detail.xhr && evt.detail.xhr.status >= 500) {
            message = "服务器内部错误，请稍后重试";
        }
        showToast(message, "error");
    });

    // HTMX 请求成功后的提示
    document.body.addEventListener("htmx:afterRequest", function (evt) {
        const xhr = evt.detail.xhr;
        if (xhr && xhr.status >= 200 && xhr.status < 300) {
            // 检查响应头中是否有消息
            const toastMsg = xhr.getResponseHeader('X-Toast-Message');
            const toastType = xhr.getResponseHeader('X-Toast-Type') || 'success';
            if (toastMsg) {
                showToast(decodeURIComponent(toastMsg), toastType);
            }
        }
    });

    // HTMX 请求前显示加载
    document.body.addEventListener("htmx:beforeRequest", function (evt) {
        const target = evt.detail.target;
        if (target && target.id === "search-results") {
            // 搜索结果区域显示骨架屏
            target.innerHTML = `
                <div class="skeleton skeleton-card"></div>
                <div class="skeleton skeleton-card"></div>
                <div class="skeleton skeleton-card"></div>
            `;
        }
    });

    // HTMX 请求完成后添加动画
    document.body.addEventListener("htmx:afterSwap", function (evt) {
        const target = evt.detail.target;
        if (target) {
            target.classList.add("fade-in");
            // 动画结束后移除类
            setTimeout(() => target.classList.remove("fade-in"), 500);
        }
    });

    // 全局确认框替代
    let confirmOpen = false;
    document.body.addEventListener("htmx:confirm", function (evt) {
        if (evt.detail.question) {
            evt.preventDefault();
            // 防止同一操作触发多次确认弹窗
            if (confirmOpen) return;
            confirmOpen = true;
            showConfirm(evt.detail.question, function () {
                confirmOpen = false;
                evt.detail.issueRequest();
            }, function () {
                confirmOpen = false;
            });
        }
    });

    // 表单提交自动显示加载状态
    document.querySelectorAll('form').forEach(function(form) {
        if (!form.hasAttribute('enctype') || !form.getAttribute('enctype').includes('multipart')) {
            form.addEventListener('submit', function() {
                const submitBtn = form.querySelector('button[type="submit"]');
                if (submitBtn && !submitBtn.disabled) {
                    submitBtn.dataset.originalText = submitBtn.innerHTML;
                    submitBtn.disabled = true;
                    submitBtn.innerHTML = '<span class="spinner-border spinner-border-sm me-2"></span>处理中...';
                }
            });
        }
    });
});

// 创建快捷键提示面板
function createShortcutsPanel() {
    const panel = document.createElement('div');
    panel.id = 'shortcuts-panel';
    panel.className = 'shortcuts-panel';
    panel.innerHTML = `
        <div class="shortcuts-content">
            <div class="d-flex justify-content-between align-items-center mb-3">
                <h5 class="mb-0 fw-bold"><i class="bi bi-keyboard me-2"></i>键盘快捷键</h5>
                <button class="btn btn-sm btn-outline-secondary" onclick="toggleShortcutsPanel()">
                    <i class="bi bi-x-lg"></i>
                </button>
            </div>
            <div class="shortcut-item">
                <span>切换侧边栏</span>
                <kbd>Ctrl</kbd> + <kbd>B</kbd>
            </div>
            <div class="shortcut-item">
                <span>聚焦搜索</span>
                <kbd>Ctrl</kbd> + <kbd>K</kbd>
            </div>
            <div class="shortcut-item">
                <span>显示快捷键帮助</span>
                <kbd>?</kbd>
            </div>
            <div class="shortcut-item">
                <span>关闭弹窗/侧边栏</span>
                <kbd>Esc</kbd>
            </div>
            <div class="shortcut-item">
                <span>回到顶部</span>
                <kbd>Home</kbd>
            </div>
        </div>
    `;
    panel.addEventListener('click', function(e) {
        if (e.target === panel) {
            toggleShortcutsPanel();
        }
    });
    document.body.appendChild(panel);
}

window.toggleShortcutsPanel = function() {
    const panel = document.getElementById('shortcuts-panel');
    if (panel) {
        panel.classList.toggle('show');
    }
};

// Toast 通知系统
window.showToast = function (message, type) {
    type = type || "info";
    const container = document.getElementById("toast-container");
    if (!container) return;

    const icons = {
        success: "✅",
        error: "❌",
        warning: "⚠️",
        info: "ℹ️"
    };

    const toast = document.createElement("div");
    toast.className = "toast-item " + type;
    toast.innerHTML = `
        <span class="toast-icon">${icons[type] || icons.info}</span>
        <span class="toast-message">${escapeHtml(message)}</span>
        <button class="toast-close" onclick="this.parentElement.remove()">&times;</button>
    `;

    container.appendChild(toast);

    // 自动移除
    setTimeout(function () {
        if (toast.parentElement) {
            toast.style.animation = "fadeIn 0.3s ease-out reverse";
            setTimeout(() => toast.remove(), 300);
        }
    }, 4000);
};

// 确认对话框
window.showConfirm = function (message, onConfirm, onCancel) {
    // 创建模态遮罩
    const overlay = document.createElement("div");
    overlay.style.cssText = `
        position: fixed; top: 0; left: 0; width: 100%; height: 100%;
        background: rgba(0,0,0,0.4); z-index: 10000;
        display: flex; align-items: center; justify-content: center;
        animation: fadeIn 0.2s ease-out;
    `;

    overlay.innerHTML = `
        <div class="card" style="max-width: 400px; width: 90%; animation: fadeInUp 0.3s ease-out;">
            <div class="card-body text-center p-4">
                <h5 class="mb-3">请确认</h5>
                <p class="text-muted mb-4">${escapeHtml(message)}</p>
                <div class="d-flex gap-2 justify-content-center">
                    <button class="btn btn-outline-secondary flex-fill" id="confirm-cancel">取消</button>
                    <button class="btn btn-danger flex-fill" id="confirm-ok">确定</button>
                </div>
            </div>
        </div>
    `;

    document.body.appendChild(overlay);

    function closeOverlay() {
        overlay.remove();
        if (onCancel) onCancel();
    }

    overlay.addEventListener("click", function (e) {
        if (e.target === overlay) {
            closeOverlay();
        }
    });

    overlay.querySelector("#confirm-cancel").addEventListener("click", function () {
        closeOverlay();
    });

    overlay.querySelector("#confirm-ok").addEventListener("click", function () {
        overlay.remove();
        if (onConfirm) onConfirm();
    });
};

// HTML 转义
function escapeHtml(text) {
    const div = document.createElement("div");
    div.textContent = text;
    return div.innerHTML;
}

// SSE 连接辅助函数（用于 RAG 流式回答）
window.createEventSource = function (url, onMessage, onError, onComplete) {
    const evtSource = new EventSource(url);

    evtSource.onmessage = function (event) {
        if (onMessage) {
            onMessage(event.data);
        }
    };

    evtSource.onerror = function (err) {
        console.error("SSE 错误:", err);
        if (onError) {
            onError(err);
        }
        evtSource.close();
        if (onComplete) {
            onComplete();
        }
    };

    evtSource.addEventListener("done", function () {
        evtSource.close();
        if (onComplete) {
            onComplete();
        }
    });

    return evtSource;
};

// 全局加载遮罩控制
window.showLoading = function () {
    const overlay = document.getElementById("loading-overlay");
    if (overlay) overlay.classList.add("active");
};

window.hideLoading = function () {
    const overlay = document.getElementById("loading-overlay");
    if (overlay) overlay.classList.remove("active");
};

// 复制到剪贴板
window.copyToClipboard = function(text, successMsg) {
    if (navigator.clipboard) {
        navigator.clipboard.writeText(text).then(function() {
            showToast(successMsg || "已复制到剪贴板", "success");
        }).catch(function() {
            showToast("复制失败，请手动复制", "error");
        });
    } else {
        // 降级方案
        const textarea = document.createElement('textarea');
        textarea.value = text;
        textarea.style.position = 'fixed';
        textarea.style.opacity = '0';
        document.body.appendChild(textarea);
        textarea.select();
        try {
            document.execCommand('copy');
            showToast(successMsg || "已复制到剪贴板", "success");
        } catch (err) {
            showToast("复制失败，请手动复制", "error");
        }
        document.body.removeChild(textarea);
    }
};
