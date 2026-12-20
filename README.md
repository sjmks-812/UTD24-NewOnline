# UTD24 Radar / UTD24 NewOnline

开源自托管的 **UTD24 新上线论文雷达**：每天自动发现 24 本现行 UTD24 商学顶刊的 online-first 论文，用候选主题与关键词做初筛，再用可配置的大模型（默认 DeepSeek，也支持 OpenAI 兼容服务）给出中文 TL;DR、主题相关度和按需结构化速读；支持每周主题邮件、本地全文检索、排名与统计。所有数据、密钥和阅读状态都留在你自己的电脑上。

许可证：MIT · 产品设计见 [PRD](docs/PRD.md) · 技术方案见 [架构文档](docs/ARCHITECTURE.md) · 实现与验证见 [M1 报告](docs/M1_REPORT.md) 与 [M2–M4 报告](docs/M2_M3_M4_REPORT.md)

## 功能一览

### 数据底座

- 24 本现行 UTD24 期刊目录（2026-12-19 官网核对），Crossref 为主，OpenAlex 补摘要，ScienceDirect RSS 校正 JFE/JAE 上线日期。
- SQLite 持久化；首次启动自动回溯 90 天；每日 07:00 增量；错过任务启动补做；任务失败退避重试；重复运行幂等去重。
- 每刊同步状态、最近错误、最近任务进度可见。

### 主题清单、AI 速判与预算

- 多个候选主题：名称、研究兴趣描述、包含/排除关键词、限定期刊、推送阈值、启停。
- 规则初筛（标题 + 摘要关键词，不花钱）→ 仅命中候选送给 AI 模型。
- 首页按场景组织成队列：有启用主题且 AI 可用时默认打开「为你推荐」（未读 + 达到主题阈值 + 近 30 天，可切到不限时间）；另有「今日新上线」「全部论文」「收藏夹」，以及可批量清理的「低分候选」队列。系统统计收成标题旁的一行状态；卡片默认展示期刊、日期、标题、相关度、TL;DR 与 AI 生成的内容/方法标签，作者、摘要和判断理由按需展开，已读/收藏按钮就在标题旁。
- 每篇论文的速判：中文 TL;DR、内容标签、方法标签；针对它命中的每个主题给出 0–100 相关度与具体理由。摘要缺失时显著标记“仅标题，仅供参考”。
- 每月可配置预算与单价；调用前预留额度、返回后按真实 token 结算；同输入复用缓存；达到上限自动延期到下一预算周期。每条调用都可在“AI 用量”查看。
- 主题表单把“保存规则”和“开始评估”拆开：保存前可预览规则命中、保存后待评估数量、按当前单价上限估算的费用与预算余额；默认只保存规则，只有明确点击“保存并评估”或主题页的“评估待评论文（调用付费 AI）”才会入队。修改主题、重建初筛、启停主题或保存设置都不会隐式发起付费调用。
- 已读/未读、收藏；`收藏夹`（`/saved`）是独立的阅读清单视图：只显示收藏专属概览（收藏数、已读/未读进度、来源期刊数）、全部/未读/已读切换、收藏内搜索与收藏范围导出，不混入全站统计和主题筛选面板；卡片/详情页的“标为已读”“收藏”按钮原地更新并弹出提示，不跳回页面顶部（无 JavaScript 时自动回退为表单提交）；从未读/收藏/达标推荐/主题/期刊/时间/关键词等维度筛选。

### 按需建模速读与每周主题邮件

- 详情页点击“生成建模速读”才调用 AI（缓存结果）：一句话总结、研究问题、动机、方法/模型、数据/实验、主要发现、贡献、潜在关联主题、需读全文确认的清单、摘要原文依据。明确标注“基于摘要、非全文精读”。生成过程原地反馈：按钮进入生成中、自动轮询，完成后在当前位置渲染结果，失败就地显示原因并可重试；刷新页面会自动恢复进行中/失败状态。
- 每周邮件按主题分组：每篇只归入其得分最高的达标主题，包含 TL;DR、理由、作者、上线日期、DOI/原文链接与本地详情链接；HTML + 纯文本。
- HTML 邮件内所有论文文本自动转义；空周默认不发；已发周不重复发送；忘记生成的上一完整周会在下次启动补做。
- `/digests` 可查看历史周报、发送状态、错误与手动重发；`/settings` 的 AI、每周邮件、每日抓取各自独立保存，邮件区主按钮为“保存邮箱设置并发送测试邮件”。

### 论文检索与统计分析

- 论文页全文搜索（标题、摘要、作者、机构、DOI、期刊名/缩写/领域），在「全部论文」中默认覆盖全部已回溯时间；配合期刊/主题/时间/排序等折叠筛选与按相关度/最新日期排序。
- `/analytics` 洞察页面：
  - 上线趋势（按月）
  - 期刊发文量排名、领域分布
  - 高产作者 Top 20、机构发文量 Top 15
  - 标题关键词云
  - 作者合作网络（发文量前 18 位作者的合著关系）
- 当前筛选结果一键导出 **CSV** 与 **BibTeX**。
- 明确标注统计口径：作者按显示名聚合（未做 ORCID 消歧）、机构来自 Crossref affiliation 文本、排名只反映当前回溯窗口。引用/高被引分析、国家/地区地图、标签笔记与 Zotero 衔接留待后续。

## 快速开始

### 要求

- Python **3.10+**
- 可访问 Crossref、OpenAlex、ScienceDirect RSS（无需 API Key）
- 可选：大模型 API Key（默认 DeepSeek，也可选其他 OpenAI 兼容服务；用于 AI 速判/深读）、SMTP 授权码（周报）。**没有它们也能使用数据抓取、规则初筛、检索、统计和导出。**

### Windows 一键启动

```bat
start.bat
```

脚本自动创建 `.venv`、安装依赖、启动服务并打开浏览器。默认监听 `http://127.0.0.1:8787`；如端口被占用可在 `.env` 中改 `UTD_PORT`。

### macOS / Linux

```bash
chmod +x start.sh
./start.sh
```

### 手动运行

```powershell
python -m venv .venv
.\.venv\Scripts\python.exe -m pip install -r requirements-dev.txt
Copy-Item .env.example .env
.\.venv\Scripts\python.exe -m app
```

首次启动会自动回溯最近 90 天。程序把日志写到 `data/logs/app.log`。

### 双端口：正式版（main）与迭代版（dev）

本机开发采用两套互不干扰的实例，根目录已切到 `dev` 分支，正式版在独立工作树 `.worktrees/prod`（`main` 分支）中运行：

| 版本 | 分支 / 目录 | 地址 | 数据与配置 | 启动 |
|---|---|---|---|---|
| 正式版 | `main` · `.worktrees/prod` | `http://127.0.0.1:8899` | 真实数据 `data/`；`.worktrees/prod/.env` | `start-prod.bat` |
| 迭代版 | `dev` · 项目根目录 | `http://127.0.0.1:8900` | 独立副本 `.worktrees/dev-data/`；根目录 `.env` | `start-dev.bat` |

- 正式版只运行 `main` 的已提交代码，不会被根目录里尚未验收的修改影响；其 worker 与调度器保持开启。
- 迭代版用于改代码、测页面和验证流程：可使用独立数据副本，保存设置只写根目录 `.env`，不碰正式版数据/配置；调度器默认关闭、worker 开启（用于测试手动发起的任务）。`.worktrees/`、`.env` 与 `data/` 均被 Git 忽略。
- 仓库远程默认分支是 **`main`**（没有 `master` 分线）；验收后把 `dev` 的提交合并进 `main`，再在 `.worktrees/prod` 中更新到新的 `main` 并重启正式版。**未验收前不提交、不推送，也不合并到 `main`。**
- 双端口脚本仅用于本机 Windows 环境；通用部署仍使用 `start.bat` / `start.sh` / Docker，默认端口与数据目录由 `.env` 决定。

### Docker（可选）

```bash
cp .env.example .env   # 可填写 DeepSeek / SMTP 配置；不填也可运行
docker compose up -d --build
```

打开 `http://127.0.0.1:8787`。数据保存在 Docker 命名卷 `utd24-data`（容器内 `/data`）。`docker-compose.yml` 只把端口发布到宿主机 `127.0.0.1`，不会默认暴露公网。Docker 部署方式在本次开发机上未实测（本机无 Docker）；GitHub Actions CI 会运行代码测试与 lint。

## 首次使用（约 5 分钟）

1. 打开 `/onboarding`（顶部或首页引导入口）查看四步清单。
2. 去 `/settings` 选择大模型服务商并填写对应 API Key；保存后立即生效。默认是 DeepSeek（`deepseek-flash`）；也可在“服务商”快捷填入 OpenAI、通义千问（阿里云百炼）、Kimi、硅基流动、OpenRouter、本地 Ollama，或选“自定义（OpenAI 兼容）”填写任意兼容 `/chat/completions` 的模型名、Base URL 与单价。快捷填入的单价只是参考，请以服务商当前账单为准。
3. 去 `/topics/new` 创建第一个候选主题。关键词必须填至少一个；表单会先只读估算命中与待评估数量。默认“仅保存规则”只做免费关键词初筛；确认费用后可显式点击“保存并评估”再发起 AI 速判。
4. 可选：在 `/settings#email` 配置 QQ/163/Gmail 等 SMTP 授权码、发件人与收件人，点击“保存邮箱设置并发送测试邮件”（也可仅保存或只测试已保存配置）。
5. 在 `/topics` 查看各主题的初筛命中/AI 已评/达标数量；在 `/usage` 查看 token 与估算费用。

> 费用按设置中的输入/输出单价估算（默认参考 deepseek-flash 峰时 cache-miss 列表价约 ¥2.16 / ¥8.64 每百万 token），默认月度上限 ¥20。更换服务商/模型后请按实际单价修改，实际扣费以服务商账单为准。AI 输出可能出错，相关度不是学术评价，请以论文原文为准。

## 配置项

所有配置在本地 `.env`（已 gitignore），环境变量统一 `UTD_` 前缀。设置页面会更新 `.env` 并立即生效；密钥只显示遮罩。主要字段：

| 分组 | 变量 | 说明 |
|---|---|---|
| 服务 | `UTD_HOST`, `UTD_PORT`, `UTD_DATA_DIR`, `UTD_TIMEZONE` | 数据目录默认 `./data`；本机数据放在 E 盘项目目录；相对路径基于项目根目录 |
| 抓取 | `UTD_DAILY_INGEST_HOUR`, `UTD_DAILY_INGEST_MINUTE`, `UTD_BACKFILL_DAYS`, `UTD_INCREMENTAL_LOOKBACK_DAYS`, `UTD_AUTO_BACKFILL_ON_EMPTY`, `UTD_AUTO_DAILY_CATCHUP` | 默认 07:00、回溯 90 天、回看 7 天 |
| AI | `UTD_LLM_API_KEY`, `UTD_LLM_BASE_URL`, `UTD_LLM_MODEL`, `UTD_LLM_MONTHLY_BUDGET_CNY`, `UTD_LLM_INPUT_PRICE_PER_MILLION_CNY`, `UTD_LLM_OUTPUT_PRICE_PER_MILLION_CNY`, `UTD_AI_AUTO_ENABLED`, `UTD_LLM_THINKING_ENABLED` | 任意 OpenAI 兼容 `/chat/completions` 端点；默认 DeepSeek。`UTD_LLM_THINKING_ENABLED` 仅在 Base URL 为 DeepSeek 官方域名时发送，其他服务不发送该参数；密钥只在 `.env` |
| 邮件 | `UTD_EMAIL_SMTP_HOST`, `UTD_EMAIL_SMTP_PORT`, `UTD_EMAIL_SMTP_SECURITY` (`ssl`/`starttls`/`none`), `UTD_EMAIL_SMTP_USERNAME`, `UTD_EMAIL_SMTP_PASSWORD`, `UTD_EMAIL_FROM`, `UTD_EMAIL_TO`, `UTD_DIGEST_ENABLED` | 支持多个收件人（英文逗号） |
| 周报 | `UTD_WEEKLY_DIGEST_DAY`, `UTD_WEEKLY_DIGEST_HOUR`, `UTD_WEEKLY_DIGEST_MINUTE` | 默认周一 08:00 Asia/Shanghai；汇总刚结束的周一至周日 |
| 其他 | `UTD_CROSSREF_MAILTO`, `UTD_OPENALEX_MAILTO`, `UTD_HTTP_TRUST_ENV`, `UTD_HTTP_TIMEOUT_SECONDS` | 礼貌池邮箱；默认直连，如需代理设 `UTD_HTTP_TRUST_ENV=true` |

## 数据与配置存放位置（备份 / 迁移 / 高级配置）

这些是本机部署细节，不放在设置页面里；需要备份、迁移或排查问题时看这里即可。

- **数据目录**：由 `UTD_DATA_DIR` 指定，默认 `./data`（相对于项目根目录）。本机 `.env` 使用 E 盘的绝对路径。目录内主要有：
  - `app.db`：SQLite 数据库（论文、主题、已读/收藏、AI 台账、周报等全部业务数据）
  - `logs/app.log`：运行日志
- **配置文件**：项目根目录的 `.env`。首次 `Copy-Item .env.example .env` 生成；在 `/settings` 保存时写回这里（保留原有注释与其他配置），并立即应用到当前进程。`.env` 已被 `.gitignore` 忽略，**不要提交或分享**。
- **密钥与隐私**：模型 API Key、SMTP 授权码只存在本机 `.env`（或你在启动环境中显式设置的同名环境变量）；不会写入 SQLite、不会出现在日志、不会被前端回显完整值，也不会进入 Git。若在设置页把密钥输入框留空，表示保持原值。模型请求只发往你填写的 Base URL。
- **备份**：停止服务后，复制整个数据目录（至少 `app.db`，连同可能存在的 `app.db-wal` / `app.db-shm`）以及 `.env`。要打包成一个归档也可以；不要只复制 `app.db` 而漏掉尚未 checkpoint 的 WAL 文件。
- **迁移 / 改存放位置**：
  1. 停止当前程序；
  2. 把现有 `data/` 内容复制到新目录（保持 `app.db` 与其 WAL/SHM 文件一致）；
  3. 修改 `.env` 中的 `UTD_DATA_DIR=新目录绝对路径`（环境变量优先于 `.env`，若你在系统环境变量里设过同名变量也要改那边）；
  4. 重新启动。空数据目录会触发首次回溯，因此迁移已有数据时务必先复制旧库。
- **Docker 部署**：数据在命名卷 `utd24-data` 内（容器内 `/data`）；容器内不挂载 `.env` 文件，`docker-compose.yml` 通过 `env_file` 把 `.env` 内容作为环境变量注入容器。
- **不要手动改数据库**：修改数据目录或迁移前先备份；`app.db` 的结构升级由启动时 Alembic 自动完成。

## 页面

| 地址 | 作用 |
|---|---|
| `/` | 场景队列首页：为你推荐（默认，未读达标）、今日新上线、全部论文（含搜索/折叠筛选/导出）与低分候选批量清理 |
| `/saved` | 收藏夹（独立阅读清单）：收藏专属概览与阅读进度、全部/未读/已读、收藏内搜索、导出收藏；不显示全站仪表盘 |
| `/papers/{id}` | 详情：完整摘要、速判、主题评分与理由、按需建模速读（原地生成/轮询/失败重试） |
| `/topics`、`/topics/new`、`/topics/{id}`、`/topics/{id}/edit` | 候选主题清单、创建/编辑（含影响与费用预览）、命中论文与统计、显式评估待评论文 |
| `/usage` | AI 月度预算、token、调用明细、评估待评论文 |
| `/digests` | 周报档案、预览、生成/重发 |
| `/analytics` | 统计分析：趋势、期刊/作者/机构排名、领域分布、关键词云、合作网络 |
| `/status` | 各刊同步状态、后台任务、手动抓取/回溯 |
| `/settings` | 大模型服务、每周邮件、每日抓取分区独立保存；关于与帮助 |
| `/onboarding` | 四步使用引导 |

## JSON API（`/api/v1`）

`GET /health` · `GET /papers`（`journal`, `days`, `q`, `topic`, `unread`, `saved`, `recommended`, `sort`, `page`, `page_size`, `include_non_research`）· `GET /papers/{id}` · `POST|DELETE /papers/{id}/read` · `POST|DELETE /papers/{id}/save` · `POST /papers/{id}/deep-read` · `GET /topics` · `POST /topics` · `PATCH|DELETE /topics/{id}` · `GET /usage` · `POST /ai/enqueue-pending` · `GET /analytics` · `GET /status` · `POST /backfills` · `POST /ingestions`

## 测试与质量

```powershell
.\.venv\Scripts\python.exe -m ruff check app tests
.\.venv\Scripts\python.exe -m pytest -q
```

测试完全离线（respx 模拟 HTTP，假 LLM/假 SMTP），不访问真实模型或产生费用。覆盖：归一化与规则、目录、采集/去重/摘要补全、任务队列/幂等/重试/预算延期、AI 速判/缓存/非法输出/费用台账、按需深读、已读收藏、主题重建与失效、周报分组/渲染/发送/空周/重发、设置保存与密钥遮罩、检索/统计/导出等。

## 数据来源与已知限制

- Crossref 的 `published-online` 为主；JFE/JAE 不提供 online 日期，用 Crossref `created` 近似，JAE 可由 ScienceDirect RSS 的 “Available online” 校正；JFE 的 RSS 当前没有 available-online 条目，页面日期标“约”。
- OpenAlex 只补全公开摘要；仍缺失时页面明确标记“摘要待补全”，AI 仅能基于标题并降低置信度。部分期刊在 Crossref 的覆盖量偏低（如 JOM、MISQ），后续可继续增加出版社源。
- 只使用公开元数据和 RSS，不绕过付费墙/不保存分发全文。AI 结果可能出错，相关度/速读/周报均只用于个人科研初筛，不是学术评价。机构/作者排名存在姓名消歧与文本聚合误差。
- 尚未包含：引用/高被引分析、国家/地区地图、标签/笔记、Zotero 双向同步、上传 PDF 深读。

## 目录结构

```text
app/
  core/       配置、SQLite、日志、.env 写入
  catalog/    期刊目录
  sources/    Crossref / OpenAlex / ScienceDirect RSS
  ingestion/  归一化、去重、摘要补全、单刊采集
  topics/     主题、关键词规则、匹配与失效
  ai/         OpenAI 兼容模型客户端（默认 DeepSeek）、提示词、速判/深读、预算与回执
  library/    已读/收藏状态
  digest/     周报快照、HTML/文本模板、SMTP
  analytics/  排名、趋势、关键词、合作网络
  jobs/       持久化队列、worker、调度、任务编排
  api/        /api/v1
  web/        Jinja2 页面与静态资源
config/       期刊目录 YAML
migrations/   Alembic 迁移
tests/        pytest 测试
docs/         PRD、架构、交付报告
data/         本机数据库与日志（gitignore）
```

## 参与贡献

见 [CONTRIBUTING.md](CONTRIBUTING.md) 与 [CHANGELOG.md](CHANGELOG.md)。

## 许可证

[MIT](LICENSE)。代码可自由使用、修改与分发；公开元数据与论文内容的版权归原权利人。
