"""ask 选项新样式预览（2026-11-20）：注入真实 DOM 截图。"""
from __future__ import annotations

import os
import sys

sys.path.insert(0, "/app")
sys.path.insert(0, os.path.dirname(os.path.abspath(__file__)))

import gui_test_common as common
from gui_test_common import BASE_URL


def _case(page, failures: list[str]) -> None:
    resp = page.request.post(f"{BASE_URL}/auth/test-login")
    common.check(failures, resp.ok, f"登录（HTTP {resp.status}）")
    page.goto(f"{BASE_URL}/chat", wait_until="domcontentloaded")
    page.wait_for_selector("#query", state="visible", timeout=30_000)
    page.wait_for_timeout(1200)
    options = [
        "大模型/多模态前沿（GPT、Claude、开源模型、推理能力）",
        "医学 AI 与医学影像分割（SAM/MedSAM/nnU-Net 方向）",
        "AI 工具与科研工作流（文献检索、写作、代码、PPT）",
        "实验室落地与安全（AI 在检测/质检/管理中的应用）",
    ]
    page.evaluate(
        """
        (opts) => {
            const banner = document.createElement('div');
            banner.className = 'chat-confirm-banner ask-mode';
            const text = document.createElement('div');
            text.className = 'chat-confirm-text';
            text.textContent = '你想看的 AI 最新知识，主要偏向哪个方向？';
            banner.appendChild(text);
            const box = document.createElement('div');
            box.className = 'chat-confirm-actions ask-options';
            opts.forEach((opt, i) => {
                const btn = document.createElement('button');
                btn.type = 'button';
                btn.className = 'ask-option';
                const idx = document.createElement('span');
                idx.className = 'ask-idx';
                idx.textContent = (i + 1) + '.';
                const label = document.createElement('span');
                label.className = 'ask-label';
                label.textContent = opt;
                btn.appendChild(idx);
                btn.appendChild(label);
                box.appendChild(btn);
            });
            banner.appendChild(box);
            const area = document.querySelector('.chat-input-area');
            if (area) area.parentNode.insertBefore(banner, area);
            else document.body.appendChild(banner);
        }
        """,
        options,
    )
    page.wait_for_timeout(400)
    common.shot(page, "ask-ui-preview.png")


if __name__ == "__main__":
    raise SystemExit(common.run(_case, "ask 选项样式预览"))
