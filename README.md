# UTD24 Radar / UTD24 NewOnline

开源自托管的 **UTD24 新上线论文雷达**：每天自动发现 24 本现行 UTD24 商学顶刊的 online-first 论文，用候选主题与关键词做初筛，再用 DeepSeek 给出中文 TL;DR、主题相关度和按需结构化速读；支持每周主题邮件、本地全文检索、排名与统计。所有数据、密钥和阅读状态都留在你自己的电脑上。

许可证：MIT · 产品设计见 [PRD](docs/PRD.md) · 技术方案见 [架构文档](docs/ARCHITECTURE.md) · 实现与验证见 [M1 报告](docs/M1_REPORT.md) 与 [M2–M4 报告](docs/M2_M3_M4_REPORT.md)

## 功能一览

### 数据底座

- 24 本现行 UTD24 期刊目录（2026-12-19 官网核对），Crossref 为主，OpenAlex 补摘要，ScienceDirect RSS 校正 JFE/JAE 上线日期。
- SQLite 持久化；首次启动自动回溯 90 天；每日 07:00 增量；错过任务启动补做；任务失败退避重试；重复运行幂等去重。
- 每刊同步状态、最近错误、最近任务进度可见。

### 主题清单、AI 速判与预算

- 多个候选主题：名称、研究兴趣描述、包含/排除关键词、限定期刊、推送阈值、启停。
- 规则初筛（标题 + 摘要关键词，不花钱）→ 仅命中候选送给 DeepSeek。
- 每篇论文的速判：中文 TL;DR、内容标签、方法标签；针对它命中的每个主题给出 0–100 相关度与具体理由。摘要缺失时显著标记“仅标题，仅供参考”。
- 每月可配置预算与单价；调用前预留额度、返回后按真实 token 结算；同输入复用缓存；达到上限自动延期到下一预算周期。每条调用都可在“AI 用量”查看。
- 已读/未读、收藏；从未读/收藏/达标推荐/主题/期刊/时间/关键词等维度筛选。

### 按需建模速读与每周主题邮件

- 详情页点击“生成建模速读”才调用 AI（缓存结果）：一句话总结、研究问题、动机、方法/模型、数据/实验、主要发现、贡献、潜在关联主题、需读全文确认的清单、摘要原文依据。明确标注“基于摘要、非全文精读”。
- 每周邮件按主题分组：每篇只归入其得分最高的达标主题，包含 TL;DR、理由、作者、上线日期、DOI/原文链接与本地详情链接；HTML + 纯文本。
- HTML 邮件内所有论文文本自动转义；空周默认不发；已发周不重复发送；忘记生成的上一完整周会在下次启动补做。
- `/digests` 可查看历史周报、发送状态、错误与手动重发；`/settings` 可配 SMTP 并发送测试邮件。

### 检索、排名与统计

- 首页全文搜索（标题、摘要、作者、机构、DOI、期刊名/缩写/领域）＋组合筛选＋按相关度/最新日期排序。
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
- 可选：DeepSeek API Key（AI 速判/深读）、SMTP 授权码（周报）。**没有它们也能使用数据抓取、规则初筛、检索、统计和导出。**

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

### Docker（可选）

```bash
cp .env.example .env   # 可填写 DeepSeek / SMTP 配置；不填也可运行
docker compose up -d --build
```

打开 `http://127.0.0.1:8787`。数据保存在 Docker 命名卷 `utd24-data`（容器内 `/data`）。`docker-compose.yml` 只把端口发布到宿主机 `127.0.0.1`，不会默认暴露公网。Docker 部署方式在本次开发机上未实测（本机无 Docker）；GitHub Actions CI 会运行代码测试与 lint。

## 首次使用（约 5 分钟）

1. 打开 `/onboarding`（顶部或首页引导入口）查看四步清单。
2. 去 `/settings` 填 DeepSeek API Key；保存后立即生效。默认模型 `deepseek-flash` 来自 DeepSeek 官方当前模型列表；如你的账号使用其他模型/兼容端点，可在设置里改 Base URL 与模型名。
3. 去 `/topics/new` 创建第一个候选主题。关键词必须填至少一个；保存后系统会立刻对已入库论文做关键词初筛，并在有 API Key 时把命中论文排队做 AI 速判。
4. 可选：在 `/settings#email` 配置 QQ/163/Gmail 等 SMTP 授权码、发件人与收件人，点击“发送测试邮件”。
5. 在 `/topics` 查看各主题的初筛命中/AI 已评/达标数量；在 `/usage` 查看 token 与估算费用。

> 费用默认按 deepseek-flash 峰时 cache-miss 列表价保守估算（约 $0.30 输入 / $1.20 输出每百万 token，换算约 ¥2.16 / ¥8.64），默认月度上限 ¥20，可在设置中修改。AI 输出可能出错，相关度不是学术评价，请以论文原文为准。

## 配置项

所有配置在本地 `.env`（已 gitignore），环境变量统一 `UTD_` 前缀。设置页面会更新 `.env` 并立即生效；密钥只显示遮罩。主要字段：

| 分组 | 变量 | 说明 |
|---|---|---|
| 服务 | `UTD_HOST`, `UTD_PORT`, `UTD_DATA_DIR`, `UTD_TIMEZONE` | 数据目录默认 `./data`；本机数据放在 E 盘项目目录；相对路径基于项目根目录 |
| 抓取 | `UTD_DAILY_INGEST_HOUR`, `UTD_DAILY_INGEST_MINUTE`, `UTD_BACKFILL_DAYS`, `UTD_INCREMENTAL_LOOKBACK_DAYS`, `UTD_AUTO_BACKFILL_ON_EMPTY`, `UTD_AUTO_DAILY_CATCHUP` | 默认 07:00、回溯 90 天、回看 7 天 |
| AI | `UTD_LLM_API_KEY`, `UTD_LLM_BASE_URL`, `UTD_LLM_MODEL`, `UTD_LLM_MONTHLY_BUDGET_CNY`, `UTD_LLM_INPUT_PRICE_PER_MILLION_CNY`, `UTD_LLM_OUTPUT_PRICE_PER_MILLION_CNY`, `UTD_AI_AUTO_ENABLED`, `UTD_LLM_THINKING_ENABLED` | 密钥只在 `.env`；默认关闭 thinking 以降低延迟/费用 |
| 邮件 | `UTD_EMAIL_SMTP_HOST`, `UTD_EMAIL_SMTP_PORT`, `UTD_EMAIL_SMTP_SECURITY` (`ssl`/`starttls`/`none`), `UTD_EMAIL_SMTP_USERNAME`, `UTD_EMAIL_SMTP_PASSWORD`, `UTD_EMAIL_FROM`, `UTD_EMAIL_TO`, `UTD_DIGEST_ENABLED` | 支持多个收件人（英文逗号） |
| 周报 | `UTD_WEEKLY_DIGEST_DAY`, `UTD_WEEKLY_DIGEST_HOUR`, `UTD_WEEKLY_DIGEST_MINUTE` | 默认周一 08:00 Asia/Shanghai；汇总刚结束的周一至周日 |
| 其他 | `UTD_CROSSREF_MAILTO`, `UTD_OPENALEX_MAILTO`, `UTD_HTTP_TRUST_ENV`, `UTD_HTTP_TIMEOUT_SECONDS` | 礼貌池邮箱；默认直连，如需代理设 `UTD_HTTP_TRUST_ENV=true` |

## 页面

| 地址 | 作用 |
|---|---|
| `/` | 最新论文、搜索与组合筛选、速判卡片、已读/收藏、导出当前结果 |
| `/papers/{id}` | 详情：完整摘要、速判、主题评分与理由、按需建模速读 |
| `/topics`、`/topics/new`、`/topics/{id}`、`/topics/{id}/edit` | 候选主题清单、创建/编辑、命中论文与统计 |
| `/usage` | AI 月度预算、token、调用明细、评估待评论文 |
| `/digests` | 周报档案、预览、生成/重发 |
| `/analytics` | 趋势、期刊/作者/机构排名、领域分布、关键词云、合作网络 |
| `/status` | 各刊同步状态、后台任务、手动抓取/回溯 |
| `/settings` | DeepSeek、SMTP、周报与每日抓取时间、系统信息 |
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
  ai/         DeepSeek 客户端、提示词、速判/深读、预算与回执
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
