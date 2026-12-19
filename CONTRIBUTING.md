# Contributing to UTD24 Radar

欢迎 issue、bug 修复、新数据源适配器与文档改进。

## 本地开发

```powershell
python -m venv .venv
.\.venv\Scripts\python.exe -m pip install -r requirements-dev.txt
Copy-Item .env.example .env
.\.venv\Scripts\python.exe -m alembic upgrade head
.\.venv\Scripts\python.exe -m app
```

运行检查：

```powershell
.\.venv\Scripts\python.exe -m ruff check app tests
.\.venv\Scripts\python.exe -m pytest -q
```

## 约定

- **不要提交密钥或个人数据**：`.env`、`data/`、`*.db`、`.venv/`、`.worklog/` 等已 gitignore；示例中只放占位符或合成测试数据。
- Python 代码保持模块边界：`sources` 只做外部元数据适配，`ai` 通过 `DeepSeekClient` 端口调用模型，`jobs/handlers.py` 只做编排；新增页面优先复用 `app/web/routes.py` 的模板与辅助函数。
- 数据库变更必须新增 Alembic 迁移，不要改旧迁移。
- 外部文本（标题、摘要、RSS）始终按不可信文本转义；任何会调用付费模型的路径必须经过 `AIService.reserve_call` 与 `ai_calls` 台账。
- 新增行为请配套离线测试（mock HTTP/假 LLM/假 SMTP），不要让默认测试访问真实网络或产生费用。
- 提交信息说清“做了什么 + 如何验证”。PR 描述请列出未验证项。

## 数据源与内容边界

只使用公开元数据、摘要与 RSS；不要添加绕过付费墙、登录抓取 PDF、模拟验证码或大批量抓取的功能。论文全文与摘要版权属于原权利人。

## 许可证

提交贡献即表示同意以 [MIT](LICENSE) 许可证发布。
