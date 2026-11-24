# 内置学术技能（agent_skills）

本目录是智能体「技能库」的技能内容：每个子目录是一个技能，含 `SKILL.md`（何时使用、核心流程）
以及按需加载的参考资料与脚本。加载机制在 `app/services/skill_registry.py`——智能体先看到技能目录，
需要时再通过 `load_skill` / `read_skill_file` 读取正文，避免一次性占满上下文。

## 技能一览

| 技能 | 用途 |
| --- | --- |
| `nature-academic-search` | 多源文献检索、引文核对、参考文献管理 |
| `nature-citation` | 为稿件论断查找并核实支撑文献，导出到文献管理器 |
| `nature-ref-verifier` | 参考文献核验 |
| `nature-literature-pipeline` | 文献处理流水线 |
| `nature-reader` | 生成带图表与公式对照的中英论文精读材料 |
| `nature-paper-card` | 为单篇论文生成结构化精读卡片（方法、证据、局限、研究灵感） |
| `nature-writing` | 基于作者提供的证据起草或重组稿件章节与投稿材料 |
| `nature-polishing` | 学术润色、翻译与精简，保留事实、术语与证据边界 |
| `nature-reviewer` | 基于证据的模拟同行评审 |
| `nature-figure` | 出版级图表规范与版式检查 |
| `nature-paper2ppt` | 由论文或阅读笔记生成中文学术演示文稿 |
| `nature-statistics` | 审查并改进稿件中的统计报告 |

## 来源与许可

本目录的技能内容**不是本仓库的原创作品**，而是以下开源项目的副本（只收录了其中 12 个技能）：

- 上游仓库：<https://github.com/Yuan1z0825/nature-skills>
- 上游许可证：Apache License 2.0（原文见本目录的 [`LICENSE`](./LICENSE)）
- 比对基准：上游提交 `2375e0a`（2026-09-16）

本仓库根目录的 MIT 许可证**不适用于本目录**；此处内容的著作权归上游作者所有，使用时请遵循 Apache-2.0。

### 相对上游的改动

- 未收录上游的其余技能与共享层目录（`nature-shared` 等），只保留上表 12 个技能。
- `nature-paper2ppt/SKILL.md` 相对上游有本地改动，以适配本仓库的运行环境（约 128 行差异）。
- 其余 11 个技能的文件内容与上述上游提交逐文件一致。
