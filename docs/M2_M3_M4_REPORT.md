# M2–M4 交付报告 · 主题、AI、周报、检索统计与开源准备

**版本**：0.2.0  
**日期**：2026-12-19  
**状态**：功能已实现并通过离线测试与本机实机冒烟；外部模型与发信需用户填入自己的密钥/授权码

## 1. 交付范围

### M2 · 主题清单、AI 列表速判、预算与已读/收藏

| 能力 | 实现 |
|---|---|
| 多候选主题 | `/topics`、`/topics/new`、`/topics/{id}`、`/topics/{id}/edit`；名称、描述、包含/排除关键词、限定期刊、推送阈值、启停；JSON API `/api/v1/topics` |
| 关键词初筛 | `app/topics/rules.py`：标题+摘要、不区分大小写、包含词任一命中且排除词未命中；空包含词不允许保存；记录 `matched_terms`；保存/修改自动重建匹配 |
| 缓存失效 | 主题描述/名称变更 → 该主题相关度与受影响论文的速判失效；关键词变化 → 仅对匹配集合变化的论文失效；新匹配论文会进入 AI 队列 |
| AI 列表速判 | `app/ai/deepseek.py` + `AIService.review_paper_quick`：DeepSeek OpenAI-compatible `/chat/completions`（默认 `deepseek-flash`、关闭 thinking、JSON 模式）；输出 `tldr_zh`、内容标签（≤3）、方法标签（≤5）、逐主题 score/reason；Pydantic 校验 topic_id 完整性与分数范围 |
| 仅标题兜底 | 摘要缺失的论文允许仅基于标题评估，但速判字段标 `title_only`，页面/邮件显著提示“仅供参考”，不编造摘要 |
| 缓存 | `paper_quick_reads` 与 `topic_relevance` 按 `input_hash` 缓存；论文/主题描述/模型/提示词变化前不重复调用；同一主题命中多个主题时一次调用覆盖全部命中主题 |
| 预算与台账 | `ai_calls` 记录每次调用的 reserved/succeeded/failed/released 状态、模型、提示词版本、请求 id、输入输出 token、估算费用；按 Asia/Shanghai 自然月核算；`reserve_call` 预留最坏估算，上调预算立即生效；超限任务 `DeferredJob` 自动延期到下一月且不消耗重试次数；启动时释放陈旧预留 |
| 费用估算 | 默认按 `deepseek-flash` 峰时 cache-miss 价格保守估算：输入 ¥2.16 / 百万 tokens、输出 ¥8.64 / 百万 tokens，均可配置；`/usage` 展示用量/剩余/缓存与调用明细 |
| 人工操作 | `/usage` “评估/重试待评论文”调用 `enqueue_pending_quick_reviews(respect_auto=False)`；配置 Key 后自动对命中未评论文入队；`/api/v1/ai/enqueue-pending` |
| 阅读状态 | `paper_user_state`：已读/未读、收藏/取消收藏；首页筛选“仅未读/仅收藏/只看达标推荐（≥该主题阈值）”；API `POST/DELETE /papers/{id}/read|save` |
| 列表体验 | 首页加入关键词搜索（标题/摘要/作者/机构/DOI/期刊名/缩写/领域）、主题筛选、相关度/日期排序、AI TL;DR 与标签、相关度徽标与理由展开、导出 CSV/BibTeX |

### M3 · 按需建模速读、每周主题邮件、设置与引导

| 能力 | 实现 |
|---|---|
| 按需深读 | 详情页“生成建模速读” → 高优先级 durable job `deep_read` → `AIService.review_deep_read`；模型 `PaperDeepRead` 缓存按 `(paper_id, template_code)`，默认模板 `modeling_abstract_v1`；输出一句话总结、研究问题、动机、方法与模型、数据/实验、主要发现、贡献、潜在关联主题、未知清单、原文依据；所有字段要求只据摘要、不足写“摘要未提及”；失败/缓存/预算逻辑复用台账 |
| 深读 UI | 结构化卡片、依据引用、模型/提示词/生成时间；明确“基于摘要 · 非全文精读”；未配置 Key 时提示并禁用调用 |
| 每周摘要 | `app/digest/service.py`：按 online_date ∈ [周一, 下周一) 统计研究型论文，按主题阈值筛选，取每篇论文得分最高的达标主题归组；同一篇不重复；输出 HTML + 纯文本邮件（`app/digest/templates/`） |
| 发送与归档 | `digests` 表保存快照、HTML、纯文本、状态（generated/sent/failed/skipped_empty）、收件人、错误与时间；`/digests` 页面可预览历史、查看错误、重发；空周默认不发；同一周已发送不重复自动发 |
| 调度与补做 | APScheduler 新增周报 cron（默认周一 08:00 Asia/Shanghai，支持设置页热更新）；启动时自动补入队最近一个已完成但尚未有 digest 记录的周；每周手动按钮用强制键入队 |
| SMTP | `SMTPMailer`：SSL(465)、STARTTLS(587) 或不加密；支持多个收件人；`/settings#email` 配置、`发送测试邮件`；失败只记录错误不泄露凭据 |
| 设置页 | `/settings`：DeepSeek Key/Base URL/模型/预算/单价/自动与 thinking 开关、SMTP 全字段、周报开关/星期/时间、每日抓取时间。保存写入本地 `.env`（保留注释、原子替换）并更新当前进程；密钥输入 type=password、留空保持不变、页面仅显示掩码；写失败/校验错误显示可读信息 |
| 首次引导 | `/onboarding` 四步清单：配置 API Key、创建主题、配置邮件、等待回溯数据；每步显示状态与入口。页面和主题页也给出上下文提示 |

### 后续规划中的检索、排名、统计（已实现部分）

`/analytics` 页面（`app/analytics/service.py`，只读统计，可按时间/期刊/领域筛选）：

- 数据范围与统计卡：论文数、去重作者数、机构信息覆盖率、合作作者对数。
- 上线趋势（按月柱状图，按 online-first 日期）。
- 期刊发文量排名（含篇数、占比、进度条、点击跳转对应期刊论文列表）。
- 领域分布。
- 高产作者 Top 20（点击姓名回首页搜索该作者）。
- 机构发文量 Top 15（按 Crossref affiliation 文本聚合，点击搜索）。
- 论文标题关键词云（停用词过滤，单/双词短语频次，字号映射）。
- 作者合作网络（前 18 位高产作者，同篇论文即连边；SVG 图形 + 索引图例）。
- 明确口径与限制说明（作者同名未消歧、机构文本误差、排名不代表质量、引用/国家地图未纳入）。
- 导出：首页当前筛选结果可导出 CSV（带 BOM、全部元数据/AI 结果/相关度/已读收藏）与 BibTeX；API `/api/v1/analytics`。

### M4 · 开源发布准备

- `Dockerfile`（python:3.12-slim、数据卷 `/data`、容器内监听 0.0.0.0，由 compose 仅在宿主机 127.0.0.1 发布端口）
- `docker-compose.yml`（只绑定宿主机 `127.0.0.1:8787`；命名卷；可选 `.env`）
- `.dockerignore`
- `.github/workflows/ci.yml`：push/PR 触发，Python 3.10 与 3.12 矩阵，`ruff check app tests` + `pytest -q`
- `CONTRIBUTING.md`、`CHANGELOG.md`、重写 `README.md`
- 版本号更新为 `0.2.0`（`app/__init__.py`、`app/core/config.py`、`pyproject.toml`）
- 迁移：`dba2a7622f24_topics_ai_library_m2.py`、`54ce4455cffa_weekly_digest_m3.py`

## 2. 自动化验证

```text
.\.venv\Scripts\python.exe -m ruff check app tests
All checks passed!

.\.venv\Scripts\python.exe -m pytest -q
43 passed
```

测试全部离线（`respx` 模拟 HTTP，假 LLM、假 SMTP），不产生模型/邮件费用。覆盖 M1 原有 27 项 + M2/M3/Analytics 新增 16 项：规则匹配、主题创建/更新重建/缓存失效、AI 速判成功与缓存、非法输出费用记录、预算超限延期且不消耗重试、月份边界、深读按需/缓存、未配置 Key、密钥遮罩/留空保持、设置 .env 写入、测试邮件、周报选最高主题/渲染/发送/已发送不重发/重发/空周、分析指标（作者/机构/趋势/关键词/网络）、导出、搜索/筛选/收藏/已读/API CRUD 等。

## 3. 本机实机冒烟（真实数据）

- 数据库迁移已应用到 `data/app.db`，24 刊、740 条论文、722 篇研究型数据保留完整。
- 启动后 APScheduler 显示两个任务：每日增量（07:00）与每周主题邮件（周一 08:00）；周报补做任务 #3 `weekly_digest` 执行成功：最近已完成周 2026-12-07..14 当时尚无主题与评分，按规则记为 `skipped_empty`，未发空邮件。
- 通过真实 API 创建了一个示例候选主题 **“平台运营与数字经济”**（描述、包含/排除关键词、阈值 80）：关键词规则对 722 篇文章初筛命中 **107 篇** 候选；由于本机尚未配置 DeepSeek API Key，`assessed=0`，未产生任何付费调用。该主题可在 `/topics` 编辑或删除。
- 访问 `/`、`/analytics`、`/topics`、`/topics/1`、`/topics/1/edit`、`/usage`、`/settings`、`/onboarding`、`/digests`、`/status` 全部 HTTP 200。
- 真实 DB 下 `/export/papers.csv` 与 `/export/papers.bib` 均返回 200（修复：SQLite 大结果集排序会落临时文件，部分 Windows ACL/临时目录环境报 `unable to open database file`；已在连接 pragma 设置 `PRAGMA temp_store=MEMORY` 并对真实 722 篇导出验证）。
- 未实测项：DeepSeek 真实 API 调用与真实 SMTP 投递（本机 `.env` 没有 DeepSeek Key，也未填 SMTP 授权码；按用户此前说明其有 Key，但尚未提供到本机配置/对话）。请在 `/settings` 填入后点击“评估/重评论文”与“发送测试邮件”验证；Docker 本机无 Docker，未实际 build/run（文件已提供，CI 会跑测试/lint）。

## 4. 后续仍可继续的功能（未在本次完成）

- 标签/个人笔记；Zotero 本地或 Web API 衔接；导入/上传 PDF 并做全文速读。
- 引用/高被引分析（需补充 OpenAlex 引用数快照）；作者/机构精确消歧（ORCID/OpenAlex Author ID）；国家/地区地图（需地理编码）。
- 若需要，可在你验收后再迭代。

## 5. Git 状态

当前工作区相对远端 `main`（`4f6fc19`）包含 M2/M3/分析/M4 的未提交修改。按用户长期约定，**未执行 git commit/push**；待你明确说“可以提交/推送”后再执行。

## 6. 交付后本机实机补记（2026-12-19 21:20）

- 用户已在 `/settings` 填入 DeepSeek API Key 与 QQ 邮箱配置：发件人 / SMTP 用户名为本人 QQ 邮箱，收件人为本人的另一个邮箱，端口 465 / SSL，授权码已保存到 `.env`（本报告不记录密钥、授权码或具体邮箱地址）。
- 深读/速判已真实运行：示例主题 107 篇候选全部完成 `quick_review`（`ai_calls` 107 succeeded / 0 failed，累计估算约 ¥0.4036），最近任务 #110 全部成功。
- 用户反馈“发送测试邮件无反应”：日志显示 21:12–21:16 共 4 次 `SMTP send failed: gaierror: [Errno 11003] getaddrinfo failed`，原因是 “SMTP 主机”被误填为发件邮箱地址。已更正为 `smtp.qq.com` 并实际点击测试：**发送成功**（HTTP 303 → `/settings?notice=email_ok#email`，约 1.4s，无错误日志），测试邮件已交给 QQ SMTP 发往用户收件邮箱。
- 体验修复：设置页现在会拒绝把邮箱地址当作 SMTP 主机保存；测试邮件成功/失败提示会在邮箱区块顶部显示（不再因 `#email` 锚点滚动而看不到错误）。相应新增测试后共 **44 passed**，`ruff` 通过。
- 真实周报目前仍只有 `skipped_empty` 补做记录，尚未触发真实发送；可在 `/digests` 点击“生成 / 发送 2026-12-07 周报”验证主题邮件。
