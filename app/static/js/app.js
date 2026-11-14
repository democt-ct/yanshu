// 研枢 - 全局前端脚本

document.addEventListener("DOMContentLoaded", function () {
    // 侧边栏切换
    const sidebar = document.getElementById("sidebar");
    const sidebarToggle = document.getElementById("sidebar-toggle");
    const sidebarOverlay = document.getElementById("sidebar-overlay");
    const mainWrapper = document.getElementById("main-wrapper");

    if (sidebarToggle && sidebar) {
        // 从 localStorage 读取折叠状态
        const isCollapsed = localStorage.getItem("sidebar-collapsed") === "true";
        if (isCollapsed && window.innerWidth >= 992) {
            sidebar.classList.add("collapsed");
            if (mainWrapper) mainWrapper.classList.add("sidebar-collapsed");
        }

        sidebarToggle.addEventListener("click", function () {
            // 聊天页的抽屉由 chat.js 独占接管（body.chat-nav-open）。
            // 本监听与 chat.js 的监听都在 DOMContentLoaded 注册，同一次点击
            // 两套逻辑会各切各的（collapsed 与抽屉开合状态错位），表现为
            // "三根横线经常弹不出来"——聊天页直接让路。
            if (document.getElementById("chat-theme")) return;
            if (window.innerWidth < 992) {
                // 移动端：显示/隐藏
                sidebar.classList.toggle("show");
                if (sidebarOverlay) sidebarOverlay.classList.toggle("show");
            } else {
                // 桌面端：折叠/展开
                sidebar.classList.toggle("collapsed");
                if (mainWrapper) mainWrapper.classList.toggle("sidebar-collapsed");
                localStorage.setItem("sidebar-collapsed", sidebar.classList.contains("collapsed"));
            }
        });

        // 移动端点击遮罩关闭
        if (sidebarOverlay) {
            sidebarOverlay.addEventListener("click", function () {
                sidebar.classList.remove("show");
                sidebarOverlay.classList.remove("show");
            });
        }

        // 移动端滑动手势关闭侧边栏
        let touchStartX = 0;
        sidebar.addEventListener('touchstart', function(e) {
            touchStartX = e.touches[0].clientX;
        }, { passive: true });

        sidebar.addEventListener('touchmove', function(e) {
            const touchX = e.touches[0].clientX;
            const diff = touchStartX - touchX;
            if (diff > 50 && window.innerWidth < 992) {
                sidebar.classList.remove("show");
                if (sidebarOverlay) sidebarOverlay.classList.remove("show");
            }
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
            if (sidebar && sidebar.classList.contains('show')) {
                sidebar.classList.remove('show');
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
