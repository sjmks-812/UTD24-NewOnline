# M1 交付报告 · 数据底座

**日期**：2026-12-19  
**状态**：已完成并实机验证  
**运行地址**：http://127.0.0.1:8899 （本机 8787 被其他本地服务占用）  
**数据目录**：`E:\DSH Project\UTD online文献搜集\data`

## 1. 本里程碑交付内容

| 模块 | 实现 |
|---|---|
| 期刊目录 | `config/journals.yaml` 收录 2026-12-19 官网核对的现行 24 本 UTD24；同步进 `journals` 表；每刊独立 `journal_sync_state` |
| 采集 | `CrossrefSource`：22 本按 `published-online` 抓取；JFE、JAE 用 `created` 日期作为近似发现信号 |
| 特殊源 | `ScienceDirectRSS`：读取 RSS 中 “Available online” 日期，校正 JAE/JFE 近似日期；当前 JAE 6 条被校正，JFE RSS 无 available-online 条目 |
| 摘要补全 | `OpenAlexEnricher`：按 DOI 批量查询、从 inverted index 还原摘要；仅对缺失摘要的研究论文尝试一次 |
| 数据模型 | `journals`、`journal_sync_state`、`papers`、`paper_authors`、`paper_sources`、`jobs`、`app_settings`；Alembic 初始迁移 |
| 归一化与去重 | DOI 规范化优先；无 DOI 时回退标题哈希；同 DOI 多源合并，来源 provenance 保留；上线日期来源优先级处理 |
| 任务系统 | `JobQueue`（SQLite 持久化、幂等键、优先级、失败退避重试）+ `Worker`（asyncio）+ `AppScheduler`（APScheduler 每日 07:00 仅入队） |
| 启动补做 | 空库自动回溯 90 天；错过的每日任务在下次启动补入队；上次异常中断的 running 任务可恢复 |
| 页面 | 首页：统计卡、期刊/时间/是否含非研究条目筛选、分页、论文卡片、摘要缺失标识、运行中任务进度提示；详情页；运行状态页 |
| API | `/api/v1/health`、`/api/v1/papers`、`/api/v1/papers/{id}`、`/api/v1/status`、`POST /api/v1/backfills`、`POST /api/v1/ingestions` |
| 脚本 | `start.bat`、`start.sh`、`.env.example`、`requirements.txt`、`requirements-dev.txt`、`pyproject.toml`、MIT `LICENSE` |
| 测试 | 27 个 pytest 测试；ruff 全部通过 |

## 2. 实机运行结果

实际启动应用后，自动创建并执行了回溯任务，全部 24 刊回溯窗口为 **2026-09-20 至 2026-12-19**（90 天）。

### 2.1 采集与入库（2026-12-19 19:45 CST 实查）

| 指标 | 数值 |
|---|---:|
| 总入库记录（含非研究条目） | 740 |
| 研究型论文 | 722 |
| 非研究条目（勘误、社论、书评、撤稿等，被默认页面隐藏） | 18 |
| 作者记录（`paper_authors`） | 2,201 |
| 来源记录（`paper_sources`） | 740 |
| 有摘要（全部记录） | 667 / 740 |
| 有摘要（研究型） | 665 / 722 |
| 暂缺摘要（全部记录） | 73 |
| 暂缺摘要（研究型，已标记） | 57 |
| 缺少 `online_date` 的记录 | 0（JFE/JAE 近似日期也计入并标注） |
| online 日期来源：`crossref:published-online` | 684 |
| online 日期来源：`crossref:created`（JFE/JAE 近似） | 50 |
| online 日期来源：`sciencedirect:rss`（精确校正） | 6 |
| 重复 DOI 组 | 0 |

### 2.2 任务结果

| 任务 | 状态 | 尝试次数 | 结果 |
|---|---|---:|---|
| #1 回溯最近 90 天（24 刊） | succeeded | 2（首次尝试因本地 8787 端口冲突被取消，改 8899 后重试） | 24/24 刊成功，0 失败；本次尝试新增 613 篇 + 已存在 127 篇 = 抓取 740 篇；补全 30 条摘要 |
| #2 每日增量（2026-12-12 至 12-19） | succeeded | 1 | 24/24 刊成功；抓取 61 篇，新增 0，已存在 61 → 实机验证幂等去重 |

### 2.3 各刊 90 天入库量（全部 24 刊均有数据）

| 刊 | 总数 | 研究型 | 研究型暂缺摘要 | | 刊 | 总数 | 研究型 | 研究型暂缺摘要 |
|---|---:|---:|---:|---|---:|---:|---:|---:|
| TAR | 58 | 58 | 0 | | MS | 126 | 126 | 0 |
| JAE | 17 | 17 | 11 | | OR | 55 | 54 | 0 |
| JAR | 17 | 17 | 3 | | JOM | 3 | 2 | 0 |
| JF | 35 | 35 | 6 | | MSOM | 59 | 59 | 0 |
| JFE | 39 | 38 | 21 | | POM | 68 | 68 | 0 |
| RFS | 25 | 24 | 0 | | AMJ | 8 | 8 | 0 |
| ISR | 34 | 34 | 0 | | AMR | 6 | 6 | 3 |
| IJOC | 17 | 17 | 0 | | ASQ | 16 | 7 | 1 |
| MISQ | 17 | 16 | 1 | | OSC | 31 | 31 | 0 |
| JCR | 7 | 7 | 1 | | JIBS | 20 | 17 | 6 |
| JM | 15 | 15 | 0 | | SMJ | 26 | 25 | 4 |
| JMR | 20 | 20 | 0 | | | | | |
| MKS | 21 | 21 | 0 | | | | | |

> 注：ASQ 的 9 条非研究条目主要是书评；JOM 仅 3 条、MISQ 17 条，属 Crossref 当前返回结果，后续版本需继续验证出版社 RSS 等补漏来源。

### 2.4 自动化验证

```text
$ .venv\Scripts\python.exe -m ruff check app tests
All checks passed!

$ .venv\Scripts\python.exe -m pytest -q
27 passed
```

测试覆盖：DOI/标题归一化、JATS 清洗、日期解析与精度、研究类型判定、期刊目录与同步、Crossref 解析与游标分页（respx 模拟）、ScienceDirect RSS 日期解析、OpenAlex 摘要还原与批量查询、入库幂等、摘要补全、RSS 日期覆盖、失败状态记录与恢复、任务优先级/幂等/重试/worker 执行、启动自动回溯、页面与 API 渲染/筛选/手动入队。

## 3. 环境与数据位置

- Python 解释器：`E:\Python310\python.exe`（3.10.1）；项目虚拟环境：`E:\DSH Project\UTD online文献搜集\.venv`。
- 数据：`E:\DSH Project\UTD online文献搜集\data\app.db`（SQLite WAL）；日志：`data\logs\app.log`。
- 缓存：pip、pytest 临时目录、浏览器测试 profile 均显式放在 E 盘项目 `.cache/`，不依赖 C 盘用户目录存放应用数据。
- 本地 `.env` 中 `UTD_DATA_DIR=E:/DSH Project/UTD online文献搜集/data`，并已被 `.gitignore` 忽略。
- 本机未安装 Git/GitHub CLI；本里程碑没有执行 `git init/commit/push`。待你提供 GitHub 账号信息并明确授权后再提交/推送。

## 4. 已知限制与后续动作

1. **JFE/JAE 日期**：Crossref 无 published-online；JAE 通过 RSS 校正了 6 条，JFE RSS 当前不返回 “Available online” 条目，仍使用 `created` 近似日期（页面标“约”）。后续继续寻找更准确的公开来源。
2. **摘要缺失（全部记录 73 条，其中研究型 57 条）**：研究型缺口主要来自 JFE(21)、JAE(11)、JF(6)、JIBS(6)、SMJ(4)、JAR(3)、AMR(3) 等；页面明确标记，不会伪造摘要。
3. **部分刊 Crossref 覆盖偏低**：JOM、MISQ 等；需在后续迭代中补出版社 RSS/官网校验。
4. **M1 范围**：尚无主题规则、AI、邮件、检索/排名/统计界面；但作者表已归一化、日期/期刊/领域字段与索引已就绪，PRD 已把检索、排名、统计正式列入后续版本。
5. **本机运行方式**：当前验证用后台进程；`start.bat` 已提供一键启动（会打开 http://127.0.0.1:8899）。本机端口 8787 被其他服务占用，不要随意关闭未知端口对应进程。

## 5. 下一步（M2，待你确认继续）

- 主题清单 CRUD 与关键词/排除词规则引擎；
- DeepSeek 适配器、列表速判（TL;DR/标签/主题相关度/理由）、缓存与月度预算；
- 已读/未读与详情页 AI 区域；
- 之后再按 M3 周报与深读推进。
