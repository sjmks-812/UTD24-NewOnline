# UTD24 Radar

开源自托管的 **UTD24 新上线论文雷达**：每天自动发现 24 本现行 UTD24 商学顶刊的 online-first 论文，把公开元数据存到自己电脑上，用本地网页浏览与筛选；后续版本将加入 DeepSeek 主题相关度、AI 速读、每周主题邮件，以及检索、排名与统计功能。

许可证：MIT。产品设计见 [PRD](docs/PRD.md)，技术方案见 [架构文档](docs/ARCHITECTURE.md)，M1 交付记录见 [M1 报告](docs/M1_REPORT.md)。

## 当前进度

- ✅ **M1 数据底座（已完成并实机验证）**：24 刊目录、Crossref / OpenAlex / ScienceDirect RSS 多源采集、SQLite 存储、回溯 3 个月、每日增量任务与持久化队列、手动触发、运行状态页、论文列表与详情页、Alembic 迁移、27 个自动化测试。
- ⏳ **M2 主题与 AI 速判**：多候选主题、关键词初筛、DeepSeek 列表速判、主题相关度、月度预算与用量。
- ⏳ **M3 深读与周报**：按需结构化建模速读、每周主题邮件、设置与首次引导。
- ⏳ **M4 开源发布准备**：完整打包、Docker 可选、文档与 CI。
- 📋 **后续版本**：文献检索、期刊/作者排名、发文趋势、关键词词云、合作网络、引用分析、收藏与导出（对标 UTD24-from-here 的前端分析能力，见 PRD §2.2、§11）。

## 本机现在就能用

当前工作区已经配置好 E 盘数据目录、依赖环境与回溯数据，本机服务地址：

**http://127.0.0.1:8899**

（本机 8787 端口被其他本地服务占用，因此本地 `.env` 把 `UTD_PORT` 设为 8899；其他机器默认 8787。）

重新启动：

```bat
start.bat
```

或在本目录运行：

```powershell
.\.venv\Scripts\python.exe -m app
```

首次启动若数据库为空，会自动创建“回溯最近 90 天”任务；之后每天 07:00（Asia/Shanghai）自动入队每日增量，程序未运行时错过的任务会在下次启动时补做。

## 安装与运行（给其他使用者）

### 要求

- Python **3.10+**
- 可访问公开元数据源：Crossref、OpenAlex、ScienceDirect RSS（无需 API Key）
- 可选：Docker（后续版本提供）

### Windows

```bat
start.bat
```

脚本会自动创建 `.venv`、安装依赖、启动服务并在浏览器打开本地页面。首次运行需要联网安装依赖。

### macOS / Linux

```bash
chmod +x start.sh
./start.sh
```

### 手动运行与测试

```powershell
python -m venv .venv
.\.venv\Scripts\python.exe -m pip install -r requirements-dev.txt
Copy-Item .env.example .env
.\.venv\Scripts\python.exe -m pytest
.\.venv\Scripts\python.exe -m ruff check app tests
.\.venv\Scripts\python.exe -m app
```

## 配置（`.env`）

复制 `.env.example` 为 `.env`，按需修改。所有应用环境变量使用 `UTD_` 前缀。

| 变量 | 默认 | 说明 |
|---|---|---|
| `UTD_HOST` / `UTD_PORT` | `127.0.0.1` / `8787` | 只监听本机回环地址；本机实际使用 8899 |
| `UTD_DATA_DIR` | `./data` | **数据目录**，相对路径基于项目根目录；可设为绝对路径（本机为 `E:/DSH Project/UTD online文献搜集/data`） |
| `UTD_TIMEZONE` | `Asia/Shanghai` | 定时任务与日期展示时区 |
| `UTD_DAILY_INGEST_HOUR` / `UTD_DAILY_INGEST_MINUTE` | `7` / `0` | 每日增量抓取时间 |
| `UTD_BACKFILL_DAYS` | `90` | 首次回溯/手动回溯天数 |
| `UTD_INCREMENTAL_LOOKBACK_DAYS` | `7` | 每次增量至少回看的窗口，防晚登记漏文 |
| `UTD_AUTO_BACKFILL_ON_EMPTY` | `true` | 空库首次启动自动回溯 |
| `UTD_AUTO_DAILY_CATCHUP` | `true` | 启动时补做当天错过的每日任务 |
| `UTD_CROSSREF_MAILTO` / `UTD_OPENALEX_MAILTO` | 空 | polite pool 联系邮箱（建议填，非必填） |
| `UTD_HTTP_TRUST_ENV` | `false` | 是否需要系统/环境代理；需要代理时设为 `true` |

> `.env` 已被 `.gitignore` 忽略，**不要提交**。M2 起将增加 `UTD_LLM_API_KEY`、`UTD_LLM_MODEL` 等；M3 起增加 SMTP 邮箱变量。

## 页面与 API

| 地址 | 说明 |
|---|---|
| `/` | 最新论文：按上线日期浏览；按期刊、时间范围筛选；查看摘要、作者、DOI/原文链接 |
| `/papers/{id}` | 论文详情：完整摘要、作者、日期依据、来源记录 |
| `/status` | 运行状态：各刊最近同步情况、最近任务、手动“立即抓取增量/回溯”按钮、数据源说明 |
| `/api/v1/health` | 健康检查 |
| `/api/v1/papers` | JSON 论文列表，支持 `journal=`、`days=`、`page=`、`page_size=`、`include_non_research=` |
| `/api/v1/papers/{id}` | 论文详情 JSON |
| `/api/v1/status` | 运行状态 JSON |
| `POST /api/v1/backfills` | 触发回溯，可传 `{"days": 90, "force": false}` |
| `POST /api/v1/ingestions` | 立即入队一次增量抓取 |

## 数据来源与已知限制

- **Crossref 为主**：22 本按 `published-online` 抓取；`Journal of Financial Economics`、`Journal of Accounting and Economics` 的 Crossref 记录不提供 online 日期，临时以 Crossref `created` 登记日期近似，并用 ScienceDirect RSS 的 “Available online” 日期校正（JAE 可校正；JFE 的 RSS 当前不含 available-online 条目，因此 JFE 日期标记为“约”）。
- **OpenAlex 补摘要**：Crossref 缺失摘要时按 DOI 批量补全；仍缺失的在页面标记“摘要待补全”。M1 实机回溯 740 条记录：667 条有摘要、73 条暂缺。
- 公开元数据存在滞后、缺项与期刊覆盖差异；各刊同步状态可见。JOM、MISQ 等个别刊在 Crossref 中 90 天记录量偏少，后续会继续验证出版社 RSS 等补漏来源。
- 只使用公开元数据/RSS，不绕过付费墙，不保存或分发全文。论文原文版权归各期刊与作者所有。
- 本工具仅用于个人科研信息追踪；元数据统计不代表对期刊、作者或机构的学术评价。

## 目录结构

```text
app/
  core/        配置、数据库连接、时钟、日志
  catalog/     期刊目录种子与同步（config/journals.yaml）
  papers/      论文 ORM 模型与只读查询
  sources/     Crossref / OpenAlex / ScienceDirect RSS 适配器
  ingestion/   归一化、去重、摘要补全、单刊采集服务
  jobs/        持久化任务队列、worker、APScheduler 调度、任务 handler
  api/         /api/v1 JSON 接口
  web/         Jinja2 页面与静态资源
config/        期刊目录 YAML
migrations/    Alembic 迁移
tests/         pytest 测试（全部离线夹具，无真实网络/费用）
docs/          PRD、架构、M1 报告
data/          本机数据目录（已 gitignore）：app.db、logs/
```

## 后续路线

1. **M2**：主题清单与规则初筛、DeepSeek 速判/主题相关度、月度预算与缓存、已读状态。
2. **M3**：详情页按需结构化建模速读、每周主题邮件、设置与引导页。
3. **M4**：开源发布材料与可选 Docker。
4. **M5+（按反馈逐步）**：检索、筛选排序、收藏、导出；期刊/作者/机构排名、发文趋势、关键词词云、合作网络与引用分析。

所有外部依赖（数据源、LLM、邮件）都通过端口/适配器接入；扩展方式见架构文档 §13。

## 许可证

[MIT](LICENSE)。代码可自由使用、修改与分发；公开元数据与论文内容的版权归原权利人。
