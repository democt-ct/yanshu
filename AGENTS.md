# 研枢（Yanshu）— 根目录最小约束

- 验证：`python -m ruff check app tests` 与 `python -m pytest`（含 `tests/test_architecture_guardrails.py`）；外部 API/LLM 一律 mock。
- 运行边界：不得同时运行 Docker `app` 与本机 uvicorn。
- 工作区纪律：禁止触碰 `.reasonix/`；不覆盖用户已有无关改动；不扩大任务范围；不提交 `.env`/密钥/上传文件。
