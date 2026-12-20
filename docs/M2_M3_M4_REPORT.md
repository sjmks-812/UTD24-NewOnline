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

## 7. 交付后体验修复（2026-12-20）

- 用户反馈：在“最近论文”点击收藏按钮后页面跳回顶部；已收藏文章找不到入口。
- 已实现：
  - 读/收藏操作改为 `fetch` + JSON 原地更新（`app/web/static/app.js`）：只更新卡片状态、按钮文字、已读/收藏徽标与顶部计数并显示 toast，不再刷新跳顶；非 JS 客户端仍走原有 POST → 303 流程。详情页同一套逻辑适用。
  - 新增 `/saved` 收藏夹页面与顶部导航“收藏夹”、首页快捷视图“★ 我的收藏 / 仅未读 / 全部论文”；收藏夹默认 `days=all`（全部已回溯时间），分页、导出、空状态均适配；在收藏夹取消收藏或在“仅未读”视图标为已读时自动移出当前列表。
  - 收藏夹导出筛选正确带 `saved=true&days=all`。
- 验证：`ruff` 通过，**45 passed**；新增覆盖收藏夹旧文章可见、空状态、收藏夹导出链接、fetch JSON 计数与 `POST/DELETE` 语义、404、无 JS 回退、静态 JS 可访问的测试；`node --check app/web/static/app.js` 通过；本机页面实测 `/`、`/saved`、`/static/app.js` 均 200。
- 说明：当前真实 DB 的 `paper_user_state` 只有一条 paper #225（ISR《AI Outsourcing under Free-Riding…》）的记录，`read_at`/`saved_at` 均为空（此前页面跳顶后可能再次点击把收藏取消）；收藏夹现在为空，刷新后重新点一次“☆ 收藏”即可看到。本次未擅自修改该用户状态记录。

## 8. 交付后产品化调整（2026-12-20）

- 用户反馈：数据存放位置、配置保存位置等部署细节不应直接出现在界面，更适合放 README；也提出可做目录选择器。
- 本轮采用“界面收敛 + README 说明”的方案（改动小、不引入改数据目录的迁移风险）：
  - `/settings` 移除“本机数据与版本”区块（数据目录、`.env` 路径、服务地址、原始部署信息），不再出现 `.env`/`UTD_DATA_DIR`/绝对路径等字样；改为“关于与帮助”（数据与隐私、备份与迁移、首次使用）。
  - AI 设置重新分层：默认只展示 API Key、月度预算、自动速判；Base URL、模型名、输入/输出单价、thinking 收进可折叠“高级选项”；密钥与保存栏文案改为用户语言（“仅保存在本机”“不会上传到 Git 或第三方”）。
  - `README.md` 新增“数据与配置存放位置（备份 / 迁移 / 高级配置）”：`data/` 与 `app.db`/WAL、`.env`、密钥边界、备份步骤、修改 `UTD_DATA_DIR` 迁移步骤、Docker 卷说明。
- 未实现目录选择器（原因：更改数据目录涉及停服、复制 SQLite/WAL、修改 `.env` 与重启；容易造成数据分裂，本轮按用户给出的 README 方案处理更稳妥）。
- 验证：`ruff` 通过，**45 passed**；新增断言防止设置页再次出现本机数据/配置路径；本机实测 `/settings` 200，`.env`/`UTD_DATA_DIR`/`E:/`/`E:\\`/`data_dir`/`环境文件`/`数据目录`/`本机数据与版本` 计数均为 0，高级选项与关于区块存在，AI/邮箱字段仍可正常提交。

## 9. 收藏夹产品化重做（2026-12-20）

- 用户反馈：收藏夹沿用了首页仪表盘，出现“收录研究论文 722 / 今日新上线 / AI 已速判”等全站统计与通用筛选区块，不合理；应按收藏场景重新设计。
- 反省：`/saved` 初版复用了 `index.html` + `paper_list`，虽然省代码，但用户来收藏夹的目的只是“看自己存下的论文并继续读”，全站统计、主题提示、期刊/时间筛选都是噪音；收藏概览应围绕“收藏了多少、读了多少、还剩多少”，而非全站规模。
- 重做：
  - 新增独立模板 `app/web/templates/saved.html` 与独立路由渲染：不继承首页统计卡、hero 同步信息、主题提示、期刊/时间筛选面板与站点级提示。
  - 收藏专属概览：收藏总数、已读/未读阅读进度条、来源期刊数（数据库 `get_saved_stats` 只统计已收藏论文，不受全站统计影响）；导出按钮只导出当前收藏视图。
  - 全部 / 未读 / 已读页签（`status=all|unread|read`）+ 收藏内搜索（`q`，标题/作者/摘要/DOI/期刊等）+ 分页；导出参数跟随当前状态与搜索（新增 `read_only` 导出过滤）；无收藏与“当前筛选无结果”分开提示。
  - 保留既有卡片（TL;DR、相关度、已读/收藏按钮）与 JS 原地操作：在未读页签标为已读→移出未读；在已读页签标为未读→移出已读；取消收藏→扣减收藏计数并在全部页签移除；收藏统计以 `data-count="saved-*"` 与 `saved_unread/saved_read` JSON 回传实时更新。
- 验证：`ruff` 通过，**45 passed**（更新收藏夹测试：校验全站区块均不出现、收藏专属概览/来源期刊、状态页签、收藏内搜索、read_only 导出、JSON 计数与保存/取消恢复）；`node --check` 通过；实机临时收藏再恢复验证 `/saved` 有内容/空状态、无全站区块泄漏，随后恢复原 `saved_count=0` 状态。

## 10. 前端功能初审修复 F1–F5（2026-12-20）

范围：只处理运行中界面的核心任务清晰度、顺手程度与自洽性；不改变采集/速判/深读的业务数据口径，不触发真实付费 AI 或 SMTP。

- **F1 首页任务流与卡片密度**：`/` 从“宣传 hero + 四张统计卡 + 完整筛选 + 大摘要卡”收成场景队列。有启用主题且 AI 可用时默认进「为你推荐」（未读 + 达标 + 近 30 天，可切不限时间/含已读，默认相关度优先）；「今日新上线」「全部论文」「收藏夹」并列；「全部论文」默认全量回溯而非隐藏 30 天；搜索固定在队列工具栏并覆盖全量回溯；筛选折叠。卡片默认只留期刊、日期、标题、相关度与 TL;DR，作者/摘要/标签/判断理由收进 `<details>`；已读/收藏移到标题旁；可原地更新并保持滚动位置。「低分候选」队列按“有启用主题评分但未达任何主题阈值 + 未读”筛选，支持全选本页、批量标为已读（`POST /papers/batch-read`，JSON 或无 JS 303 回退），处理后卡片移出、计数同步。
- **F2 主题保存与付费评估解耦**：新增只读 `app/ai/planning.py`（复刻 `TopicService` 的失效语义与 `enqueue_pending_quick_reviews` 的缓存判定，不写库不调 LLM）；`POST /topics/preview` 返回 `matched`、`newly_pending`、`estimated_cost_cny`（按当前输入/输出单价与 `llm_quick_max_tokens` 保守上限，向上取整）、`remaining_budget_cny`、`estimated_cost_micros`、`warnings` 等。主题表单内嵌影响预览（JS 450ms 防抖 + 无 JS“预览影响”整页回显），动作拆成“仅保存规则”（默认主按钮）与“保存并评估（约 ¥…）”（仅 AI 可用且有 pending 时显示，附费用说明）。create/update 仅在显式 `evaluate=1` 时入队；toggle/rebuild、设置保存、JSON API 创建/更新均不再入队。主题详情新增显式“评估待评论文（调用付费 AI）”条（显示预计篇数/费用/余额，禁用态说明）；`/actions/ai-enqueue` 支持安全 `next_url` 回跳并带实际入队结果。保留 `ai_auto_enabled` 对入库/启动自动速判的语义。
- **F3 设置独立闭环**：`/settings` 拆成 DeepSeek、每周邮件、每日抓取三个独立 `<form>` + 关于帮助卡，各组只提交/保存本组字段，校验错误局部展示并回填非敏感输入、高级字段出错自动展开、密钥不回显。邮件主按钮“保存邮箱设置并发送测试邮件”，另有“仅保存邮件设置”与“测试已保存配置”；保存 AI/邮件/抓取均不调用 AI 入队。时间字段修复为同日/时/分一行展示。
- **F4 建模速读原地反馈**：`POST /papers/{id}/deep-read` 对 fetch 返回 JSON，`GET /papers/{id}/deep-read/status` 返回状态与 done 时的服务端 `_deep_read_result.html` 片段；`paper_detail` 统一用 `paper_deep_context` 计算 idle/queued/running/failed/done。`deep_read.js` 原地禁用按钮→轮询（1.5s，失败退避，隐藏暂停，15 分钟上限）→ done 替换结果区且保持滚动位置；失败显示可读原因与重试，重试由后端新建 job（修复 failed/succeeded 无缓存时同 key 无法重试）；刷新自动恢复 queued/running/failed；无 JS 保留原生表单 303 回退。状态/错误仅 textContent 写入。
- **F5 导航与命名**：主导航收为「论文 / 收藏夹 / 主题与推送 / 统计分析」，周报、AI 用量与预算、运行状态、设置、使用引导进入“更多”；“检索统计”改名“统计分析”，标题/返回按钮说明搜索在论文页；主题/周报互链；首次引导未完成（0–3/4）在导航显示进度徽标，完成后收起，仍可从“更多”进入。文案同步更新 `usage.html` 空态与 `onboarding.html` 的每日节奏。

验证：

- `ruff check app tests` 通过；`node --check` 三个脚本通过；全量 `pytest -q` **104 passed**（新增 `test_frontend_flows.py` 8、`test_settings_split.py` 14、`test_topic_preview.py` 9、`test_home_queue_backend.py` 5、`test_deep_read_ui.py` 23；测试全程离线假 LLM/SMTP，使用独立 `--basetemp`）。
- 重启真实服务（8899，`.venv`、worker/scheduler 启用）后 `/`、`?view=all|today|low`、`/saved`、`/analytics`、`/topics`、`/topics/1`、`/topics/1/edit`、`/topics/new`、`/usage`、`/status`、`/settings`、`/onboarding`、`/digests`、`/papers/1` 及静态资源全部 200；真实库保持 `papers=740, quick=107, read=0, saved=1, deep_reads=0`，无新增任务。
- 真实数据桌面 1440px 与移动 390px（CDP 设备模拟）截图审计：无页面横向溢出；首页默认显示 11 篇未读达标推荐（全部推荐 47、低分候选 60），卡片折叠/标题旁操作/统计一行状态正常；移动端队列页签可横向滑动、菜单在视口内。
- 隔离数据库副本上的浏览器实测：推荐队列标已读 → 卡片原地移除、`total 11→10`、`unread 722→721`、`queue-recommended 11→10`、`scrollY` 保持 420；全部论文收藏 → `saved 1→2`、`scrollY` 保持 520、toast 正常；低分候选选 3 篇批量标已读 → `total 60→57`、`unread 721→718`、卡片移除、toast 正常，无 JS 异常。
- 主题预览实时联动：输入 `platform` 后命中 101、待评估 101、费用上限 ¥1.4365、余额 ¥19.60，“保存并评估（约 ¥1.4365）”启用；只读预览不产生写库/任务。
- 深读隔离副本 + 真实 Job 行浏览器实测：刷新遇 queued → 按钮禁用“正在生成建模速读…”并自动轮询 → job 完成后原地出现 10 项结果与“基于摘要·非全文精读”徽标，`scrollY` 1710 不变；failed 初始显示原因“timeout: 模拟上游超时，请稍后重试”和“重新生成建模速读”，点击后新建 job 进入 queued。未调用真实 DeepSeek/SMTP。
- 未提交、未推送；改动留在工作区待用户确认。

## 11. 初审反馈修订、模型服务商解耦与双端口（2026-12-20）

范围：按用户审查反馈调整已交付界面，并把“迭代版 / 正式版”和 `dev` 分支流程落到本机运行环境；仍不提交、不推送、不合并。

### 11.1 文章标签恢复可见

- 紧凑卡片把 AI 内容标签与方法标签从 `<details>` 移到 TL;DR 下方，新增 `.paper-tag-row`（`aria-label="AI 标签"`），每篇有标签的论文默认始终可见；展开区只保留作者、完整摘要与“为什么相关”，不再重复标签。旧版 `app/web/templates/_paper_card.html` 的 `tags_json` / `method_tags_json` 数据口径未变。

### 11.2 折叠箭头

- “更多”和“筛选与排序”的 `⌄` 字符全部换成 12/13px 描边 SVG chevron（`stroke="currentColor"`、`stroke-linecap/linejoin="round"`），`summary` 居中 `inline-flex`，展开 `rotate(180deg)`；修复旧字形的上标/基线错位，展开态箭头朝上且平滑旋转。保留 `summary` 原生 `<details>` 键盘交互。

### 11.3 设置不再假定 DeepSeek

- `settings.html` 的 AI 卡片改为“大模型服务”“模型 API Key”：服务商下拉（DeepSeek 官方、OpenAI 官方、通义千问/阿里云百炼、月之暗面 Kimi、硅基流动 SiliconFlow、OpenRouter、本地 Ollama、OpenAI 兼容自定义）由 `LLM_PROVIDER_PRESETS` 提供快捷填入参考 Base URL、示例模型与参考单价；模型名称与 API 地址升为主字段，仍可手动修改；切换服务商不会替换已填写的 Key。服务商仅是本地快捷填入，不作为付费调用依据；所有字段留空/自定义均照常保存。
- 新增 `app/web/static/settings.js`：选择预设时填入对应字段；选“自定义”清空预填并聚焦 Base URL；根据当前 Base URL 的 hostname 判断是否指向 DeepSeek 官方域名（含 `*.deepseek.com`），只在那里显示/启用 thinking 开关，其余服务隐藏并 `disabled`；自定义填入 DeepSeek 官方地址会重新显示，仿冒后缀（`deepseek.com.evil.example`、`notdeepseek.com`）不显示。无 JS 时下拉仅是辅助，所有字段仍可直接填写保存。
- `app/ai/deepseek.py`（类名保留兼容）只对 DeepSeek 官方域名的 Base URL 发送 `thinking` 字段；OpenAI、通义、Kimi、硅基流动、OpenRouter、Ollama、自建网关等只发送标准 chat-completions 字段（`model/messages/max_tokens/stream/response_format`，非 thinking 时带 `temperature`），避免不支持的 `thinking` 参数导致兼容端点报错。错误文案改为“模型服务 HTTP/超时/网络错误”等通用表述。
- 所有用户可见的“DeepSeek API Key / DeepSeek 大模型 / DeepSeek 平台账单 / 送给 DeepSeek”等 UI、JS、后端提示统一改为“模型 API Key / 模型服务 / 模型服务商账单 / 送给配置的模型服务”；默认配置仍为 DeepSeek `deepseek-flash`，官方 thinking 开关仍仅对 DeepSeek 生效。README、CHANGELOG、onboarding 同步。

### 11.4 双端口与 dev 分支（本地运行环境）

- Git：仓库当前只有 `main`（远程默认 `main`，没有 `master` 主线）；按用户要求创建并切到本地 `dev` 分支（仍在 `59546c1`）。**所有改动留在 `dev` 工作区未提交**；`main` 仍在 `59546c1`，验收前不提交、不推送、不合并。`.gitignore` 增加 `.worktrees/`（本地运行数据不入库）。
- 正式版（`main`）：独立 Git worktree `.worktrees/prod`，干净检出 `main` 稳定代码，监听 `http://127.0.0.1:8899`，使用真实数据 `data/app.db`（绝对路径写在 `.worktrees/prod/.env`），worker 与 scheduler 开启；`start-prod.bat` 启动。当前 8899 显示的是 `main` 的稳定老版首页（v0.2.0），不含任何未验收改动。
- 迭代版（`dev`）：项目根目录工作区，监听 `http://127.0.0.1:8900`，使用独立数据副本 `.worktrees/dev-data/app.db`（由 `data/app.db` 通过 SQLite online backup 生成的一次性快照，当前 papers=740/quick=107/saved=1）；根目录 `.env` 单独指向 8900/副本数据，scheduler 关闭、worker 开启（用于测试手动发起的深读/评估）；`start-dev.bat` 启动。测试页面保存设置只改根目录 `.env`，不写正式版 `.env`/数据库。
- 两套配置分离：`.worktrees/prod/.env` 是正式版配置（原 `.env` 副本，含密钥，已 gitignore），根目录 `.env` 是迭代配置；均不提交。正式版与迭代版可同时运行；验收后再把 dev 的提交合入 `main` 并重启正式版更新到新 main。

### 11.5 验证

- `ruff check app tests` 通过；`node --check` 四个脚本（`settings.js`、`app.js`、`deep_read.js`、`topic_form.js`）通过；完整 `pytest --basetemp=.cache/pytest-lead2 -p no:warnings` **111 passed**（新增 `test_llm_provider.py`：OpenAI 兼容端点不发送 thinking、自定义网关/Ollama 纯 payload、DeepSeek 官方 thinking enabled/disabled、无 Key 的通用文案、settings.js 的 Node DOM stub；扩展 `test_settings_split.py` 服务商预设/自定义/隐藏 thinking/高级校验自动展开；扩展 `test_frontend_flows.py` 标签可见性与 SVG 箭头）。
- 真实服务：8899（main worktree，正式）与 8900（dev，迭代）同时监听且 `/`、`/settings` 200；8899 首页/设置仍是 main 稳定内容，8900 首页含“为你推荐”/SVG chevron/`.paper-tag-row`、设置页含服务商选择器且不含“DeepSeek API Key”。8899 日志显示 scheduler started（真实数据目录），8900 日志显示 Data directory 为 `.worktrees/dev-data`。两库核对 `papers=740, quick=107, read=0, saved=1, deep=0, active_jobs=0`；无真实模型/SMTP 付费调用。
- 真实 Chrome CDP 设置页交互：初始 `deepseek` 匹配实际保存的 `https://api.deepseek.com`，thinking 可见且未禁用；切 `openai` → `https://api.openai.com/v1` + `gpt-4o-mini` + `1.08/4.32`，thinking 隐藏禁用；切 `qwen` → `https://dashscope.aliyuncs.com/compatible-mode/v1` + `qwen-plus` + `0.8/2`；切 `kimi`、`ollama` 地址/模型/单价正确；切“自定义”清空并聚焦 API 地址。自定义填 `https://api.deepseek.com` 显示 thinking、填网关地址或 OpenAI 地址隐藏、填仿冒域名隐藏；无 JS 异常。该实测发现并修复了前端 hostname 后缀判断差一位导致 DeepSeek 子域不显示 thinking 的 bug（`.slice(-12)` → `.endsWith(".deepseek.com")`），并加入 Node stub 回归测试。
- 真实 Chrome 桌面 1440px 截图：每条推荐卡片 TL;DR 下方直接显示内容/方法标签（如“平台信息设计”“定向定价”“双边市场”“实证”“博弈论”“均衡建模”“反事实模拟”），不再需要展开；“更多”与筛选箭头为对齐的描边 chevron，展开菜单箭头旋转向上。移动端 CDP 设备模拟 390×900：`innerWidth=scrollWidth=clientWidth=bodyScrollWidth=390`、越界元素 0、11 个 `.paper-tag-row`，打开“更多”菜单 `menuRight=378 < 390`，截图确认无横向裁切。`--window-size=390` 的 headless 截图出现裁切是 Chrome 窗口最小宽度伪影，CDP 真视口无此问题。
- 未触发真实 DeepSeek/其他模型 API 或 SMTP；真实付费调用与真实模型延迟仍未验证；改动未提交、未推送、未 merge 到 `main`。
