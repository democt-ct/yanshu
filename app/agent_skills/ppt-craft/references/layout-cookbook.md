# PPT-Craft 版式坐标与程序化自检速查（python-pptx）

## 1. 通用工具函数模板（直接复用，避免坐标漂移与中文乱码）

```python
from pathlib import Path
from pptx import Presentation
from pptx.util import Inches, Pt
from pptx.dml.color import RGBColor
from pptx.enum.text import PP_ALIGN, MSO_ANCHOR
from pptx.enum.shapes import MSO_SHAPE
import matplotlib
matplotlib.use("Agg")
import matplotlib.pyplot as plt
from matplotlib import font_manager

def hex_rgb(h: str) -> RGBColor:
    h = h.lstrip("#")
    return RGBColor(int(h[0:2], 16), int(h[2:4], 16), int(h[4:6], 16))

def detect_cjk_font() -> str | None:
    """探测沙箱内是否存在中文字体；若返回 None，Matplotlib 图表内部用简洁英文标签防方块乱码。"""
    candidates = ("Noto Sans CJK", "WenQuanYi", "SimHei", "Microsoft YaHei", "PingFang", "Source Han")
    for f in font_manager.fontManager.ttflist:
        if any(c.lower() in f.name.lower() for c in candidates):
            return f.name
    return None

def set_slide_bg(slide, color_hex: str):
    fill = slide.background.fill
    fill.solid()
    fill.fore_color.rgb = hex_rgb(color_hex)

def add_text(slide, x, y, w, h, text, size=14, color="#111214", bold=False,
             align=PP_ALIGN.LEFT, font_name="Microsoft YaHei", line_spacing=1.25):
    tb = slide.shapes.add_textbox(Inches(x), Inches(y), Inches(w), Inches(h))
    tf = tb.text_frame
    tf.word_wrap = True
    tf.margin_left = Inches(0.06)
    tf.margin_right = Inches(0.06)
    tf.margin_top = Inches(0.04)
    tf.margin_bottom = Inches(0.04)
    p = tf.paragraphs[0]
    p.alignment = align
    p.line_spacing = line_spacing
    run = p.add_run()
    run.text = text
    run.font.name = font_name
    run.font.size = Pt(size)
    run.font.bold = bold
    run.font.color.rgb = hex_rgb(color)
    return tb

def add_card(slide, x, y, w, h, fill_hex, border_hex=None, accent_top_hex=None):
    card = slide.shapes.add_shape(MSO_SHAPE.ROUNDED_RECTANGLE, Inches(x), Inches(y), Inches(w), Inches(h))
    card.adjustments[0] = 0.04
    card.fill.solid()
    card.fill.fore_color.rgb = hex_rgb(fill_hex)
    if border_hex:
        card.line.color.rgb = hex_rgb(border_hex)
        card.line.width = Pt(0.75)
    else:
        card.line.fill.background()
    if accent_top_hex:
        bar = slide.shapes.add_shape(MSO_SHAPE.RECTANGLE, Inches(x + 0.14), Inches(y), Inches(w - 0.28), Inches(0.055))
        bar.fill.solid()
        bar.fill.fore_color.rgb = hex_rgb(accent_top_hex)
        bar.line.fill.background()
    return card
```

## 2. 关键版式精确坐标（13.333 × 7.5 in）

- **页头规范**：
  - 章节微标签：`x=0.75, y=0.36, w=6.0, h=0.28`（`10.5pt` Bold，`ACCENT`）
  - 结论主标题：`x=0.75, y=0.64, w=11.83, h=0.55`（`23pt` Bold，`INK`）
  - 1px 分隔细线：`x=0.75, y=1.26, w=11.83, h=0.015`
- **页脚规范**：
  - 左下来源/说明：`x=0.75, y=7.02, w=9.5, h=0.28`（`10pt`，`MUTED`）
  - 右下页码：`x=11.2, y=7.02, w=1.38, h=0.28`（`10pt` 右对齐，`02 / 12`）
- **3 列卡片网格**：`w = 3.74`, `gap = 0.305` → `x = [0.75, 4.795, 8.84]`，`y = 1.55, h = 5.10`
- **4 列指标卡**：`w = 2.75`, `gap = 0.275` → `x = [0.75, 3.775, 6.80, 9.825]`，`y = 1.65, h = 2.15`（下方 `y = 4.05, h = 2.65` 可放图表或深度洞察卡）
- **左图右文（60 / 40）**：
  - 左侧图区：`x=0.75, y=1.55, w=7.05, h=5.15`（图片等比嵌入，勿同时设宽和高）
  - 右侧 3 张垂直要点卡：`x=8.10, w=4.48`, `h=1.55`, `y = [1.55, 3.35, 5.15]`
- **5 步原生水平流程图**：
  - 节点宽 `2.05`，间距 `0.395` → `x = [0.75, 3.195, 5.64, 8.085, 10.53]`，`y = 2.10, h = 3.90`，节点间放 `MSO_SHAPE.RIGHT_ARROW`（宽 `0.24`, 高 `0.28`）。

## 3. 交付前必跑程序化质检函数

```python
def audit_pptx(pptx_path: str) -> list[str]:
    """检查空白页、画布越界、文字估算溢出与文本框碰撞。返回告警列表（空=全部通过）。"""
    prs = Presentation(pptx_path)
    W = prs.slide_width / 914400.0
    H = prs.slide_height / 914400.0
    issues: list[str] = []
    for idx, slide in enumerate(prs.slides, 1):
        if len(slide.shapes) < 2:
            issues.append(f"Slide {idx}: 内容过少（仅 {len(slide.shapes)} 个元素）")
        text_boxes = []
        for shp in slide.shapes:
            x, y = shp.left / 914400.0, shp.top / 914400.0
            w, h = shp.width / 914400.0, shp.height / 914400.0
            if x < -0.05 or y < -0.05 or x + w > W + 0.08 or y + h > H + 0.08:
                issues.append(f"Slide {idx}: 元素越界 ({x:.2f},{y:.2f},{w:.2f}x{h:.2f})")
            if shp.has_text_frame:
                txt = shp.text_frame.text.strip()
                if not txt:
                    continue
                # 粗估中文全角换行与溢出
                font_pt = 14.0
                for p in shp.text_frame.paragraphs:
                    for r in p.runs:
                        if r.font.size:
                            font_pt = r.font.size.pt
                            break
                cpl = max(4, int((w - 0.14) * 72 / (font_pt * 1.05)))
                est_lines = sum(max(1, (len(line) + cpl - 1) // cpl) for line in txt.splitlines())
                need_h = est_lines * (font_pt * 1.32 / 72.0)
                if need_h > h + 0.22:
                    issues.append(f"Slide {idx}: 文本可能纵向溢出（需约 {need_h:.2f}in > 框高 {h:.2f}in）：{txt[:18]}…")
                # 排除全屏背景大框后再测重叠
                if w < W * 0.92 and h < H * 0.92:
                    text_boxes.append((x, y, x + w, y + h, txt[:14]))
        for i in range(len(text_boxes)):
            ax1, ay1, ax2, ay2, at = text_boxes[i]
            for j in range(i + 1, len(text_boxes)):
                bx1, by1, bx2, by2, bt = text_boxes[j]
                ix = min(ax2, bx2) - max(ax1, bx1)
                iy = min(ay2, by2) - max(ay1, by1)
                if ix > 0.15 and iy > 0.15:
                    # 忽略一个框完全包含在卡片容器内的合法嵌套
                    a_in_b = ax1 >= bx1 - 0.02 and ay1 >= by1 - 0.02 and ax2 <= bx2 + 0.02 and ay2 <= by2 + 0.02
                    b_in_a = bx1 >= ax1 - 0.02 and by1 >= ay1 - 0.02 and bx2 <= ax2 + 0.02 and by2 <= ay2 + 0.02
                    if not (a_in_b or b_in_a):
                        issues.append(f"Slide {idx}: 文本框重叠「{at}」与「{bt}」")
    return issues
```
