# 技术架构与实现方案

**项目暂定名**：UTD24 Radar  
**文档版本**：v0.1（待评审）  
**日期**：2026-12-19  
**配套文档**：[PRD](./PRD.md)

> **实现状态（2026-12-19 更新，v0.2.0）**：已实现模块 `topics/`、`ai/`、`library/`、`digest/`、`analytics/`，以及设置/引导/周报路由与页面；数据库新增主题、相关度、AI 调用台账、深读、已读收藏与周报表。配置统一 `UTD_` 前缀，密钥由设置页写入本地 `.env`。Docker/CI 文件已提供；本机未安装 Docker，Docker 路径未实机验证。外部 DeepSeek/SMTP 在开发机尚未配置密钥，因此真实调用以离线假客户端/假 SMTP 测试验证，交付后由用户填入密钥。详见 [M2–M4 报告](./M2_M3_M4_REPORT.md)。

---

## 1. 架构目标与原则

1. **单用户、自托管、本地优先**：一个 Python 进程 + 一个 SQLite 文件即可运行；不引入必须的 Redis / PostgreSQL / Docker。
2. **模块化单体（modular monolith）**：第一版不拆微服务，但业务按限界上下文分模块；模块之间只通过服务接口和领域对象交互，不跨模块直接改表。
3. **端口与适配器（ports & adapters）**：易变的外部依赖（Crossref、OpenAlex、出版社 RSS、DeepSeek、SMTP、时钟）都定义端口；业务服务只依赖端口，方便替换、测试和后续扩展。
4. **简单优先，预留给“确定的未来”**：仅预留 PRD 已明确列出的扩展（收藏、搜索、导出、统计、PDF 深读等）的接缝；不为假设中的需求提前造抽象层。
5. **可解释、可复现、可审计**：每条外部元数据记录来源；每次 AI 结果绑定输入哈希、模型、提示词版本；每次付费调用有台账。
6. **失败显式化**：抓取、摘要补全、AI、邮件各环节都有状态和错误记录，不静默吞掉。

---

## 2. 技术选型

### 2.1 推荐技术栈

| 层 | 选型 | 理由 |
|---|---|---|
| 语言/运行时 | Python ≥ 3.10（本机已有 3.10.1） | 本机已具备；生态适合数据抓取、LLM 调用、快速迭代；开源用户较容易安装 |
| Web 框架 | FastAPI + Uvicorn | 类型友好、API 文档自动生成；后续可独立开放 `/api/v1` 给 Zotero/MCP/脚本等 |
| 页面渲染 | Jinja2 服务端模板 + HTMX + 极少量原生 JS/CSS | **不需要 Node 构建链**；首屏快、单进程；表单、局部刷新、加载态用 HTMX 足够。以后若需重前端，可不动后端另加 SPA |
| 数据库 | SQLite（WAL 模式） | 单用户零运维、备份就是拷贝文件；千级论文规模完全够用；支持 FTS5 以便后续搜索 |
| ORM/迁移 | SQLAlchemy 2.x + Alembic | 明确模型与事务；迁移可追踪；不把 SQL 散落各处 |
| 校验/配置 | Pydantic 2 + pydantic-settings | 请求/LLM 输出结构校验；环境变量分层配置 |
| HTTP 客户端 | httpx | 异步/同步统一、超时与重试易控制；测试可 mock |
| RSS 解析 | feedparser | 处理各出版社 RSS 变体 |
| 调度与队列 | APScheduler + SQLite 持久化 `jobs` 表 + 进程内 worker | 无需 Redis；任务、重试、进度都可见；启动时可补做错过的每日/每周任务 |
| 大模型 | DeepSeek，经 OpenAI 兼容的 `/chat/completions` 接口；`LLMClient` 端口隔离 | 你已有 Key；OpenAI 兼容协议便于其他开源用户换供应商 |
| 邮件 | 标准库 `smtplib` + `email`（SSL/STARTTLS） | 无额外依赖；任何 SMTP 服务均可配置 |
| 测试 | pytest + TestClient + respx；浏览器关键路径冒烟（可选 Playwright） | 外部 API 全部用夹具模拟，不产生真实费用、不依赖外网 |
| 启动/分发 | `start.bat` / `start.sh` 创建 `.venv` 并启动；可选 Dockerfile + compose | 符合你选的“一键脚本为主、Docker 可选” |

### 2.2 明确不选

- **不做 Next.js/React SPA 作为第一版前端**：会引入 Node 构建、前后端两套类型与更多依赖，对当前以列表、筛选、表单、按需生成的交互没有足够收益。API 与服务层分离后，未来要换前端不需要重写后端。
- **不用 Streamlit/Gradio**：原型快，但长任务调度、细粒度 UI、状态与路由控制较弱，不利于开源长期维护。
- **不直接套 AIHOT 等大而全引擎**：它们面向内容站/资讯流，多进程 + PostgreSQL/Docker 过重，定制我们的个人主题相关度会受其框架约束。只借鉴其“回执、缓存、预算熔断”的设计思想。
- **不把 Vue/Node 作为运行时必需依赖**：本机虽有 Node 24，但开源目标用户不一定有。

> 说明：本文只锁定架构方向。具体依赖版本在实现时固定并写入锁文件。

---

## 3. 运行时拓扑

```mermaid
flowchart LR
  B["浏览器<br/>localhost:8787（本机实际 8899）"] <-->|HTTP / HTMX| W["FastAPI<br/>页面路由 + /api/v1"]
  W --> S["应用服务层<br/>Papers / Topics / Library / AI / Digest"]
  S --> R["仓储层<br/>SQLAlchemy"]
  R --> DB[("SQLite<br/>data/app.db")]
  SCH["进程内调度器<br/>APScheduler"] --> J["持久化任务队列<br/>jobs 表"]
  WK["进程内 Worker"] --> J
  WK --> S
  WK --> SRC["MetadataSource 适配器<br/>Crossref / OpenAlex / 出版社 RSS"]
  WK --> AI["LLMClient 适配器<br/>DeepSeek"]
  WK --> MAIL["Mailer 适配器<br/>SMTP"]
  SRC --> NET1(("公开学术元数据<br/>与出版社 RSS"))
  AI --> NET2(("DeepSeek API"))
  MAIL --> NET3(("SMTP"))
```

一个 Uvicorn 进程内包含：HTTP 服务、调度器、worker（asyncio 任务）。SQLite 单文件位于 `data/app.db`。

---

## 4. 代码模块与依赖规则

### 4.1 目录规划（目标结构）

```text
utd24-radar/
├─ README.md  LICENSE  CONTRIBUTING.md  CHANGELOG.md
├─ .env.example  .gitignore  pyproject.toml  requirements.txt  requirements-dev.txt
├─ start.bat  start.sh  Dockerfile  docker-compose.yml
├─ config/
│  ├─ journals.yaml          # 现行 UTD24 目录 + ISSN + 出版社 + 字段
│  └─ model_prices.yaml      # 可配置的模型单价表
├─ app/
│  ├─ main.py                # 创建 FastAPI 应用、启动调度器和 worker
│  ├─ core/                  # 配置、数据库连接、时钟、日志、CSRF/安全工具
│  ├─ catalog/               # 期刊目录（只读种子与查询）
│  ├─ papers/                # Paper/Author 模型、仓储、查询服务、查询 DTO
│  ├─ topics/                # Topic 模型、规则匹配引擎、主题服务
│  ├─ library/               # 已读状态（未来收藏/标签/笔记也在这里）
│  ├─ sources/               # MetadataSource 端口及各适配器
│  ├─ ai/                    # LLM 端口、DeepSeek 适配器、prompt 版本、
│  │                         #   速判/深读服务、缓存与预算台账
│  ├─ digest/                # 周报生成、Notifier 端口、SMTP 适配器
│  ├─ jobs/                  # 调度、队列表、worker、任务 handler（只做编排）
│  ├─ api/                   # /api/v1 路由 + Pydantic schemas
│  └─ web/                   # 页面路由、Jinja2 模板、本地静态资源（htmx 等）
├─ migrations/               # Alembic 迁移
├─ tests/                    # 单元/集成/夹具
└─ docs/                     # PRD、架构、ADR、使用说明
```

### 4.2 依赖方向（硬规则）

```text
api / web  ──→  application services  ──→  domain models / repositories  ──→  SQLite
                    │
                    └──→  ports（Protocol） ←── adapters（sources / ai / digest）
jobs（handler） ──→ 只调用 application services，不写业务逻辑
```

- `papers` 不认识 `topics` 的内部实现；主题模块通过 `PaperQueryPort` / `PaperRepository` 读取论文，不直接读 `topics` 之外的表。
- `ai` 模块不直接发 HTTP，而是依赖注入的 `LLMClient`；`deepseek.py` 是唯一知道 DeepSeek 请求格式的地方。
- `digest` 只依赖一个“读取本周论文 + 相关度”的查询服务和一个 `Mailer` 端口。
- `web` 路由只做参数解析、调用服务、渲染模板；不写 SQL。
- 模块对外暴露的服务接口放在各自 `service.py`；内部实现、ORM 映射与表结构保持私有。用 code review + 可选 `import-linter` 检查跨模块导入。

---

## 5. 数据模型（SQLite）

> 原则：论文主数据与用户状态分离；规则命中、AI 结果、费用记录分表；以便将来新增收藏/标签/笔记时不需要改动论文抓取与 AI 主链路。

### 5.1 核心论文域

| 表 | 关键字段 | 说明 |
|---|---|---|
| `journals` | `id`, `code`, `name`, `short_name`, `issn_print`, `issn_electronic`, `publisher`, `field`, `is_tracked`, `catalog_version` | 初始由 `config/journals.yaml` 幂等灌入；`code` 稳定短标识（如 `mnsc`） |
| `papers` | `id`, `dedupe_key UNIQUE`, `doi UNIQUE NULL`, `journal_id FK`, `title`, `abstract`, `abstract_source`, `has_abstract`, `item_type_raw`, `is_research`, `online_date`, `online_date_source`, `online_date_precision`, `print_date`, `volume`, `issue`, `pages`, `url`, `language`, `metadata_hash`, `first_seen_at`, `created_at`, `updated_at` | 论文主表；`dedupe_key` 为 `doi:<normalized_doi>`，无 DOI 时回退 `titlehash:<sha256(journal_id+normalized_title)>`；`metadata_hash` 计算标题+摘要+作者等用于 AI 输入哈希 |
| `paper_authors` | `id`, `paper_id FK`, `position`, `display_name`, `given_name`, `family_name`, `orcid`, `affiliation_text` | 归一化作者顺序；为将来作者跟踪/统计留好；缺 ORCID/机构存 NULL |
| `paper_sources` | `id`, `paper_id FK`, `source_name`, `source_record_id`, `source_url`, `raw_json`, `fetched_at`, `first_seen_at`, `UNIQUE(paper_id, source_name, source_record_id)` | 多源溯源；同一论文有 Crossref、OpenAlex 补摘要、RSS 多个来源时都保留 |
| `journal_sync_state` | `journal_id PK/FK`, `last_attempt_at`, `last_success_at`, `last_error`, `consecutive_failures`, `last_new_count`, `cursor` | 每刊同步健康状态；驱动运行状态页与重试 |

索引：`papers(journal_id, online_date)`, `papers(online_date)`, `papers(is_research, online_date)`, `paper_authors(paper_id, position)`, `paper_sources(paper_id)`。

**日期与类型规则落库**

- `online_date`：取可信来源的首次在线发表日期。优先级：出版社显式在线日期/RSS 在线信号（标记来源）> Crossref `published-online`。若只有 print date，`online_date` 保持 NULL，不参与“新上线”流与周报；`print_date` 单独存。
- `first_seen_at`：系统第一次真正入库的时间。晚收录的旧文不会变成“新上线”。
- `metadata_hash` 建议 `sha256` 覆盖标题、摘要、作者名序；任何影响 AI 输入的字段变化都使旧缓存失效。
- `item_type_raw` 保留源站原始类型；`is_research` 由目录/规则映射（默认 Article、Review、Research Note 等为真；Editorial、Erratum、Corrigendum、Comment、Reply、Editor's Note、Index、Masthead 等为假），映射规则版本化并允许调整。

### 5.2 主题与相关度域

| 表 | 关键字段 | 说明 |
|---|---|---|
| `topics` | `id`, `slug UNIQUE`, `name`, `description`, `include_keywords_json`, `exclude_keywords_json`, `push_threshold`, `is_active`, `relevance_hash`, `rule_version`, `created_at`, `updated_at` | `description` 是喂给 AI 的完整兴趣描述；`relevance_hash` 由 name+description+prompt_version 等生成；`rule_version` 用于规则变更判断 |
| `topic_journals` | `topic_id`, `journal_id`, PK 复合 | 为主题限定关注期刊；无记录 = 全部追踪期刊 |
| `topic_paper_matches` | `topic_id`, `paper_id`, `matched_terms_json`, `rule_version`, `evaluated_at`, PK 复合 | 仅存通过规则初筛的候选；规则变更时按主题重建。未命中的不入此表 |
| `topic_relevance` | `topic_id`, `paper_id`, `score`, `label`, `reason`, `input_hash`, `model`, `prompt_version`, `generated_at`, PK 复合 | 当前有效的 AI 主题相关度；`input_hash` 不匹配当前论文/主题时视为过期（展示“待重算”，不当作有效分） |

**规则引擎语义**

- 对 `title + "\n" + abstract` 做 Unicode 大小写折叠后的短语包含匹配；关键词列表是“任一命中”；排除词列表任一命中即淘汰；支持用双引号框定短语（实现时规范化为无引号匹配串）。
- `keywords` 只决定“是否送 AI”，不直接给相关度分；AI 依据 `description`（也可附关键词作提示但不强制）评分。
- 关键词变更：只重建 `topic_paper_matches`，新命中进入 AI 队列；已评论文的分数仍有效，除非 `description`/名称或 prompt 版本变化使 `input_hash` 过期。
- 阈值只影响推荐展示与周报纳入，不触发重新评分。

### 5.3 AI 域

| 表 | 关键字段 | 说明 |
|---|---|---|
| `paper_quick_reads` | `paper_id PK/FK`, `tldr_zh`, `tags_json`, `method_tags_json`, `confidence`, `input_hash`, `model`, `prompt_version`, `generated_at` | 论文级第一层速判（不含主题分数）。摘要缺失时 `confidence` 降低并标注 `input_quality=title_only` |
| `paper_deep_reads` | 复合主键 `(paper_id, template_code)`；`template_code`（v1 固定 `modeling_abstract_v1`）, `result_json`, `input_hash`, `model`, `prompt_version`, `generated_at` | 第二层结构化深读，按需生成并缓存；复合键直接为未来多模板留好位置 |
| `ai_calls` | `id`, `paper_id`, `kind`（`quick` / `deep`）, `model`, `prompt_version`, `input_hash`, `status`（`reserved` / `succeeded` / `failed` / `released`）, `request_id`, `prompt_tokens`, `completion_tokens`, `estimated_cost_micros`, `reserved_cost_micros`, `error_code`, `created_at`, `settled_at` | 费用台账 + 回执；唯一索引 `(kind, input_hash, model, prompt_version, status)` 用于复用与幂等（仅对 succeeded 强制唯一） |

**主题相关度归属**：一次速判调用的输入包含论文标题/摘要 + 该论文命中的多个“主题卡”（id、名称、描述）；输出 JSON 中包含每个主题的 `{topic_id, score, label, reason}`。服务端展开写入 `topic_relevance`，`paper_quick_reads` 只存论文级 TL;DR/标签。这样一篇论文一次调用就能覆盖多个命中主题，节省费用。

### 5.4 用户状态与运维域

| 表 | 关键字段 | 说明 |
|---|---|---|
| `paper_user_state` | `paper_id PK/FK`, `read_at NULL`, `updated_at` | v1 仅已读；收藏等未来加独立表/字段，不混入 papers |
| `jobs` | `id`, `type`, `payload_json`, `idempotency_key UNIQUE`, `priority`, `status`（queued/running/succeeded/failed/canceled）, `attempts`, `max_attempts`, `available_at`, `lease_until`, `last_error`, `created_at`, `started_at`, `finished_at` | 持久化任务队列，进度展示与恢复 |
| `digests` | `id`, `week_start`, `week_end`, `status`（draft/generated/sent/failed/skipped_empty）, `snapshot_json`, `html_body`, `text_body`, `generated_at`, `sent_at`, `recipient`, `last_error`, `UNIQUE(week_start)` | 周报快照与发送状态；重发用同一快照；唯一约束防止重复 |
| `app_settings` | `key PK`, `value_json`, `updated_at` | 非敏感运行设置（预算上限、每日时间、阈值默认等）；**密钥/邮箱授权码不进此表**，只在 `.env` |

### 5.5 关键关系图

```mermaid
erDiagram
  journals ||--o{ papers : publishes
  papers ||--o{ paper_authors : has
  papers ||--o{ paper_sources : provenance
  papers ||--o| paper_quick_reads : has
  papers ||--o| paper_deep_reads : has
  papers ||--o| paper_user_state : state
  topics ||--o{ topic_paper_matches : matches
  papers ||--o{ topic_paper_matches : matched_by
  topics ||--o{ topic_relevance : scores
  papers ||--o{ topic_relevance : scored_for
  papers ||--o{ ai_calls : audited_by
  topics ||--o{ topic_journals : scoped_to
  journals ||--o{ topic_journals : included_in
```

---

## 6. 端口定义与适配器

以下为设计级协议（实现时放各自模块的 `ports.py`，用 `typing.Protocol` + 领域 DTO）。目的不是堆接口，而是让外部依赖可替换、测试可不联网，并为后续功能提供稳定插槽。

```python
class MetadataSource(Protocol):
    name: str
    async def fetch(self, query: SourceQuery) -> SourcePage: ...
    # SourceQuery: journal, window_start, window_end, cursor
    # SourcePage: records: list[SourceRecord], next_cursor: str | None

class AbstractEnricher(Protocol):
    name: str
    async def enrich(self, papers: Sequence[PaperRef]) -> dict[str, str | None]: ...

class LLMClient(Protocol):
    async def chat_json(
        self, *, model: str, system: str, user: str,
        max_output_tokens: int, timeout_s: float
    ) -> LLMResult: ...
    # LLMResult: raw_text, parsed_json, request_id, prompt_tokens, completion_tokens

class Mailer(Protocol):
    async def send(self, message: OutgoingEmail) -> SendResult: ...
```

对应适配器：

- `sources/crossref.py`：Crossref REST `/journals/{issn}/works`，带 polite `mailto`、行数分页、超时与 429/5xx 退避；按公开日期过滤并回看重叠窗口。
- `sources/openalex.py`：按 DOI 批量补摘要（把 inverted index 还原为文本）、必要时补作者/机构。
- `sources/rss.py`：通用 RSS/Atom 适配器 + 小型出版社映射；v1 至少覆盖 Elsevier 两刊的在线内容信号，其余 22 本按 M1 逐刊验证再决定是否启用交叉校验。
- `ai/deepseek.py`：OpenAI 兼容 JSON 输出；处理超时、限流、鉴权/余额错误分类；不把 API Key 写日志。
- `digest/smtp.py`：SSL/STARTTLS 可配；支持测试连接/测试发送。

**配置分离**

- `.env`（统一 `UTD_` 前缀）：`UTD_LLM_API_KEY`、`UTD_LLM_BASE_URL`、`UTD_LLM_MODEL`、`UTD_EMAIL_SMTP_HOST/PORT/USERNAME/PASSWORD/FROM/TO` 等秘密或部署差异项；绝不提交。M1 已使用 `UTD_DATA_DIR`、`UTD_HOST`、`UTD_PORT`、`UTD_DAILY_INGEST_*`、`UTD_CROSSREF_MAILTO`、`UTD_OPENALEX_MAILTO` 等。
- `config/journals.yaml`：公共期刊目录。
- `config/model_prices.yaml`：各模型输入/输出每百万 token 单价（可改）。
- `app_settings`：用户界面可改的非敏感偏好。

---

## 7. 核心流水线设计

### 7.1 采集流水线（Ingestion）

1. 调度器/手动操作创建任务 `ingest:daily:<date>`（幂等键）或 `backfill:<journal>:<window>`。
2. 对每本追踪期刊选择主源适配器，按窗口拉取；失败则只标记该刊，重试（指数退避，有限次数），不影响其他刊。
3. 每条 `SourceRecord` 归一化：DOI 规范化 → `dedupe_key` → 查找现有论文；写入 `paper_sources` 原始记录；新论文插入 `papers`/`paper_authors`；已有论文按“更完整/更高优先级”补字段（如摘要、online_date、作者），不覆盖更权威值。
4. 摘要缺失的论文加入补全队列：OpenAlex → 仍无 → 标记 `has_abstract=false`，等待人工阅读或后续来源。
5. 提交事务；记录 `journal_sync_state` 与本次统计；对受影响的新论文（以及规则变更涉及的论文）执行主题规则匹配。
6. 新命中候选为每篇论文创建 `quick_review` 任务（如果 AI 已启用且未超预算）；否则停留在“待 AI 评估”。
7. 完成状态/错误可从 `/status` 查看；下一天重复相同流程。

**窗口与回看**

- 首次回溯：`window_start = 今天 - 3 个月`，按期刊分页抓取全窗口。
- 每日增量：抓取“上次成功日 - 2 天回看余量”至今天，依靠唯一键幂等去重，接住晚登记/晚索引的论文。晚发现但 online_date 较旧的论文保留真实日期，不算“新上线”，可标记为“新补录”。
- 若停机多日：按 `last_success_at` 自动扩大窗口，不必人工补。

### 7.2 规则初筛与相关度更新（Topic）

- 主题新增/编辑时：保存主题 → 重算 `rule_hash` → 对已入库论文重跑规则 → 删除/重建 `topic_paper_matches` → 若 relevance 相关描述变了则把对应 `topic_relevance` 视为过期并排队重评；否则保留有效分数。
- 对每个主题的候选数、预估 AI 调用数与预估费用，在用户确认重算前展示（使用保守 token 估算或近期均值）。
- 手动“让 AI 评估这篇”绕过关键词但同样走预算与缓存；用于人工补漏。

### 7.3 AI 速判（第一层）

**输入**：论文标题、摘要（缺失则仅标题并标明 `input_quality=title_only`）、来源期刊名（可作为情境，但评分不依据期刊等级）、命中的主题卡（名称 + description）。

**输出 schema（示意）**

```json
{
  "tldr_zh": "……",
  "tags": ["平台运营", "定价"],
  "method_tags": ["优化", "随机动态规划"],
  "input_quality": "abstract",
  "topics": [
    {"topic_id": 3, "score": 86, "label": "high", "reason": "摘要中的…对应主题关注…"}
  ]
}
```

**提示词要点**

- 角色：经管领域文献筛选助手；只根据给出的标题和摘要，不引用外部知识断言论文没说的内容。
- 评分 rubric 固定且写明各分段含义（如 80–100 直接切中主题核心问题/方法；60–79 相关但非核心；0–59 不相关或仅沾边）。要求先找证据再给分；理由必须引用摘要依据；不能因期刊名气加分。
- 仅输出符合 JSON schema 的内容；`topics` 必须覆盖传入的每个 `topic_id` 且不得新增。
- 提示词模板放在 `app/ai/prompts/` 下，带常量版本号（如 `quick_v1`、`deep_modeling_v1`）；版本号参与缓存键。
- 解析后用 Pydantic 校验：分数范围 0–100、topic_id 集合完全匹配、字符串长度限制；失败重试次数与是否再次计费明确记录。

**处理与缓存**

- `input_hash = sha256(prompt_version + model + paper.metadata_hash + canonical_json(relevant topics cards))`。
- 若已有同哈希成功结果，直接复用，不调用 API、不计费。
- 新调用先写 `ai_calls(status=reserved)` 并计入预留额度，再请求；成功后结算实际 token 费用并写入结果表；失败释放预留，记录错误分类并按策略重试。
- 交互式深读优先级高于批量速判；worker 分开消费不同优先级的任务，避免长队列阻塞点击后的体验。

### 7.4 结构化建模速读（第二层）

- 按钮触发 → 检查是否有同 `input_hash` 缓存 → 有则直接返回；没有则预算检查 → 入高优先级队列（或受控异步请求）→ 调 DeepSeek → 校验 JSON → 入库 → 页面 HTMX 轮询/局部替换展示。
- 输出字段：`summary`, `research_question`, `motivation`, `method_model`, `data_or_experiment`, `main_findings`, `contributions`, `topic_links`（可选，使用当前主题描述）, `unknowns_from_abstract`（“摘要未说明”清单）, `evidence_quotes`（可选：摘要中对应短句，便于核查）。
- 默认模板名为 `modeling_abstract_v1`；未来不同阅读模板（如实证精读、方法论速览）只需新增模板代码与提示词，复用同一任务/AI 台账/缓存框架。
- 不自动在列表抓取时生成，保证成本可控。

### 7.5 预算与回执（关键账本）

```text
调用前：检查 本月已结算费用 + 当前预留额度 + 本次最坏情况预估 ≤ 月度上限
        否 → 不调用；任务保留为 blocked/pending_budget；界面提示
        是 → INSERT ai_calls(status=reserved, reserved_cost_micros=预估值)
调用后：成功 → 用响应 usage 的实际 token × 配置单价 计算 → status=succeeded, settled
        超时/网络错误 → 明确是否可能已计费；按策略退避重试；最终 failed/released
```

- 金额用整数微元（micro-CNY）避免浮点误差；币种与单价表可配。
- DeepSeek 兼容接口只要返回标准 `usage` 即可核算；若响应缺失 usage，则按 max_tokens 保守估算并标记。
- 月度边界按 Asia/Shanghai 自然月；预算上限与是否自动 AI 在设置中可改。
- 进程崩溃遗留的 `reserved` 记录：启动时超过安全超时（如 5 分钟）则置 `released`（或按可查询结果处理），不永久占用额度。
- 当前定价/计费规则以 DeepSeek 官方为准，不在代码里写死；在文档与设置页显示“估算”。

### 7.6 每周邮件摘要（Digest）

- 触发：APScheduler 每周一 08:00（配置）；若进程当时未运行，启动时检查 `digests` 与上次发送周，补生成/补发错过的上一周周报（唯一 `week_start` 防重复）。
- 数据查询：`online_date ∈ [week_start, week_end)`、`is_research=true`、主题启用且相关度 ≥ 该主题 `push_threshold` 且结果未过期。
- 归组：每篇论文取最高分命中主题为主分组；卡片上显示其他达标主题徽标；若同分按主题排序稳定，不重复列同一篇。
- 生成：先用 `snapshot_json` 固定内容（论文 id、标题、作者、期刊、日期、分数、TLDR、理由、DOI、其他主题），渲染 HTML + 纯文本，写 `digests(status=generated)`；空内容默认 `skipped_empty` 不发送。
- 发送：SMTP；成功 `sent` 记录 sent_at；失败 `failed` 记录错误并允许手动重发；重发复用同一快照，不重新调 AI。
- 所有外部文本（标题/作者/摘要/模型输出）在 HTML 和邮件里都转义；链接仅允许 `http/https` 且限制到 DOI 解析域名/publisher URL；纯文本兜底。

---

## 8. API 与页面交互边界

### 8.1 原则

- 页面路由（Jinja2 + HTMX）返回 HTML 片段；`/api/v1` 返回 JSON，供内部前端或未来集成（Zotero 插件、脚本、MCP）使用。
- 同一业务操作唯一入口是 application service；HTML 路由与 API 路由只是两层薄适配器。
- 状态修改使用 POST/PATCH/DELETE，本地会话带 CSRF token；只监听 127.0.0.1。

### 8.2 关键 JSON 资源（设计级）

| 方法与路径 | 用途 |
|---|---|
| `GET /api/v1/papers?journal=&topic=&days=&unread=&recommended=&sort=&cursor=` | 分页查询论文列表（含 TL;DR、相关度摘要） |
| `GET /api/v1/papers/{id}` | 详情：元数据、原文摘要、速判、主题分数、深读结果、已读状态 |
| `POST /api/v1/papers/{id}/read` / `DELETE …/read` | 标记已读/未读 |
| `POST /api/v1/papers/{id}/deep-read` | 请求/获取按需深读（已有缓存立即返回；否则入队并返回任务状态） |
| `POST /api/v1/papers/{id}/quick-review` | 手动对未命中规则/未评估论文发起 AI 速判（预算内） |
| `GET/POST /api/v1/topics`、`GET/PATCH/DELETE /api/v1/topics/{id}` | 主题清单与维护 |
| `POST /api/v1/topics/{id}/preview-reassess` / `POST …/reassess` | 预估受影响篇数与费用，再执行重评 |
| `POST /api/v1/ingestions`、`POST /api/v1/backfills` | 手动触发抓取/回溯 |
| `GET /api/v1/status` | 各刊同步状态、任务队列摘要、最近错误 |
| `GET /api/v1/usage` | 本月 AI 用量/费用/上限/预留 |
| `GET/PATCH /api/v1/settings` | 非敏感设置读写（密钥不接受读取） |
| `GET /api/v1/digests`、`POST /api/v1/digests/{id}/resend` | 周报历史/重发 |

### 8.3 页面与 UX 状态

- 列表“加载更多”用 HTMX 局部替换；筛选表单变更时局部刷新列表与统计。
- AI 深读按钮：默认 → loading → 成功结果 / 失败提示（重试、查看原因）/ 预算不足提示。
- 首次引导中连接测试与回溯进度用 HTMX 轮询 `/api/v1/status` 片段；用户可离开引导页，后台任务继续。
- 统一空状态、错误条与“来源/日期依据”小标签；AI 输出与原文摘要在视觉上明确分开。

---

## 9. 调度、任务与恢复

- **APScheduler** 仅负责“到点入队”，不直接做长耗时工作。定时任务：`daily_ingest`（默认 07:00）、`weekly_digest`（默认周一 08:00），时区 `Asia/Shanghai`。
- **任务表 + 进程内 worker**：单进程 asyncio worker 从 `jobs` 取任务；网络调用异步且不在数据库事务内进行；每步写短事务。
- **幂等键**：`ingest:daily:YYYY-MM-DD`、`digest:week:YYYY-MM-DD`（该周周一日期）、`backfill:journal:window`、`quick:paper:input_hash`、`deep:paper:input_hash`；唯一约束防重复入队。
- **租约与恢复**：worker 领任务时写 `lease_until`；进程崩溃后过期的 running 任务可被重新领取；`attempts` 限次；错误分类（网络/限流/鉴权/余额/格式）决定退避或停止。
- **错过补做**：启动时核对“今日是否已完成/已入队”与“本周周报是否已生成”，缺则入队；同一自然日不重复做，同周不重复发。
- **并发**：SQLite WAL；写操作短事务；同一时刻只有一个 worker 领取任务（单进程内锁即可）。预留未来多 worker 时改用原子 `UPDATE ... RETURNING` 领取，不改任务模型。
- **手动触发**：`POST /ingestions` 检查是否已有同类进行中任务，避免重复。
- **首次回溯**：按主题/刊拆分子任务以便进度可见；回溯期间新到的每日任务可排队，worker 按优先级处理（交互深读 > 每日增量 > 回溯/批量重评）。

---

## 10. 安全、隐私与开源合规

- **绑定地址**：默认 `127.0.0.1:8787`；本机 8787 已被其他本地服务占用，故本机 `.env` 设为 `UTD_PORT=8899`。Docker 可选说明暴露端口风险。第一版无登录，不做公网部署承诺。
- **CSRF/同源**：CORS 默认关闭；写请求校验同源 token；模板自动转义；限制上传（v1 无上传）。
- **密钥管理**：`UTD_LLM_API_KEY` 与 `UTD_EMAIL_SMTP_PASSWORD` 只存在本地 `.env`（`chmod 600` 提示）；不回显、不写日志、不进 `ai_calls`/`app_settings`；`.env.example` 只含占位符。Gitleaks/secret scanning CI（可选）。
- **数据外发透明**：只在 AI 评估/深读时向 DeepSeek 发送标题、摘要和主题描述；不发送邮箱密码、不发送用户笔记/阅读状态；页面/README 明确说明。未来若加其他 provider 或 embedding，同样保持透明。
- **抓取礼貌与边界**：Crossref 带 `mailto`；尊重 429/Retry-After；RSS 只读公开 feed；不模拟登录、不绕验证码、不抓全文 PDF；不做大规模并发。遵守出版社 robots 与条款；仅存公开元数据与摘要。
- **数据生命周期**：提供“清空本地数据/重置”说明（v1 可以是删除 `data/` 的文档操作）；数据库文件不进 git；备份=复制 `data/app.db`。
- **开源边界**：仓库只含代码、公共期刊目录、小型合成/公开示例；不含个人邮箱、API Key、真实抓取数据库、私人主题描述；MIT 许可证与第三方致谢；项目名称/Logo 不沿用竞品。
- **LLM 输出安全**：所有模型输出按不可信字符串处理，转义后渲染；不把模型输出直接当 HTML/Markdown 原始注入；不让模型决定数据库标识符或 URL。

---

## 11. 测试与质量保障

### 11.1 测试金字塔

1. **单元测试（不联网）**
   - DOI/标题归一化、`dedupe_key`、日期解析与优先级、文档类型分类；
   - 关键词规则匹配（大小写、短语、排除词）、主题重算；
   - AI 输出 schema 校验、分数范围、topic_id 完整性、过期/缓存哈希；
   - 预算计算（整数微元、预留、结算、达到上限）、月份边界（Asia/Shanghai）。
2. **集成测试（SQLite 临时库 + 假适配器）**
   - 用夹具模拟 Crossref/OpenAlex/RSS 响应 → 入库 → 重复运行无重复；一刊失败不影响其他；
   - 主题 CRUD → 初筛 → 假 LLM 返回 → `paper_quick_reads`/`topic_relevance` 写入；
   - 深读按需、缓存；失败重试不重复计费；
   - 周报分组/阈值/去重/空周/HTML 转义/重发；
   - API 与 HTML 关键路由的 TestClient 测试。
3. **契约/真实源冒烟（可选、手工、标记 slow）**
   - 对 24 本各取极少量记录验证适配器解析仍工作；不放进默认测试，避免外网依赖与速率问题。
4. **浏览器冒烟**
   - 引导配置 → 看到列表 → 筛主题 → 详情生成深读 → 已读切换 → 设置改预算/阈值。可用 Playwright 在本地跑，不作为所有贡献者的必需门槛。

### 11.2 质量工具

- `pytest`；外部请求用 `respx`/假客户端；时间用可注入 `Clock` 以便测调度与月份边界。
- `ruff` 格式化/lint；可选 `mypy` 逐步启用。
- GitHub Actions（公开后）跑 `pytest` + `ruff`；Docker 构建可选 job（本机没有 Docker，需 CI 或用户机器验证）。

---

## 12. 交付里程碑（实现阶段计划）

> 以下为进入开发后的实施顺序。每个里程碑结束后汇报改动与验证；**任何 git commit / push 都等你明确说“可以提交/推送”后才执行。**

### M0 · 设计确认（当前）

- 你审阅并确认 [PRD](./PRD.md) 与本方案，拍板第 12 节待确认项。
- 不改业务代码。

### M1 · 数据底座：“能抓到、能看到”

- 工程骨架、依赖、配置、Alembic 初始迁移、SQLite；
- 期刊目录与 24 本种子；Crossref 适配器、OpenAlex 摘要补全、Elsevier 两刊 RSS 适配；归一化/去重/upsert；
- 任务表、调度器、回溯 3 个月、手动抓取、状态页；论文原始清单页面（标题/作者/期刊/日期/摘要/原文链接）。
- **完成定义**：回溯成功；重复运行幂等；24 刊状态可见；单刊故障隔离；相关测试通过。

### M2 · 主题与 AI 速判：“能筛、能省”

- 主题 CRUD、规则匹配引擎、重算预览；DeepSeek 适配器、速判提示词与 schema、缓存/回执/月度预算与用量页；
- 论文卡片显示 TL;DR、标签、主题分数与理由；已读/未读；手动补评。
- **完成定义**：新建主题能给历史约 3 个月论文打分；未命中不调 AI；预算上限真正拦住付费调用；重复/重试不重复扣费；测试通过。

### M3 · 深读与周报：“能读、能发”

- 详情页结构化建模速读（按需生成/缓存/失败态）；周报快照生成、HTML/纯文本邮件、SMTP、手动重发、错过补发；
- 首次引导、设置页、任务进度、空/错状态与 UI 打磨。
- **完成定义**：测试邮件收到且分组正确；深读点击可用且缓存生效；引导流程可走通。

### M4 · 开源发布准备：“别人能装、能维护”

- `start.bat`/`start.sh` 在干净环境验证；Dockerfile/compose（如环境允许则验证，否则 CI 验证并注明）；
- README（截图、安装、配置、常见问题、数据来源与免责声明）、LICENSE(MIT)、CONTRIBUTING、CHANGELOG、Issue/PR 模板；
- 测试补全、CI、密钥扫描；示例主题模板与示例数据夹具。
- **完成定义**：按 README 从零跑通；测试通过；无密钥/个人数据；你确认开源文案与仓库名后，再按你的明确指令初始化/提交/推送 GitHub。

### 预估复杂度

M1、M2 是核心工作量；M3 中等；M4 主要是文档与打包验证。相比功能数量，主要不确定性在 24 个来源的字段差异与限流，因此 M1 预留了逐刊验证与适配时间；不在设计阶段虚报具体日历工期。

---

## 13. 扩展手册（未来功能怎么接，不改主链路）

| 未来功能 | 新增/修改范围 | 明确不改的部分 |
|---|---|---|
| 收藏 | `library` 新增 `saved` 状态或表；`/read` 同样加 `/save`；列表加过滤 | `papers`、`sources`、`ai` 主流程 |
| 标签、笔记 | 新增 `tags`/`paper_tags`/`notes` 表与 Library 服务、页面；外键 `paper_id` | 同上 |
| 历史搜索 | `papers_search` FTS5 虚表 + 触发器/应用钩子维护；只读查询服务 | 抓取/入库字段来源不变 |
| 导出 CSV/Excel、BibTeX/RIS | `ExportFormatter` 协议 + 各格式实现，读取查询服务输出 | 论文与主题表 |
| Zotero | 新增集成适配器：导出或调用 Zotero 本地/Web API；字段映射复用论文 DTO | 核心领域不变 |
| 统计 | 只读 `StatsService`：按期刊/年度/主题/作者聚合；前端图表可选独立 JS 库 | 写路径不变；作者已归一化表 |
| PDF/全文深读 | 新 `DocumentExtractor` 端口 + 新任务类型 + 新提示词模板；扩展 `paper_deep_reads.template_code` 或新表 | 现有摘要级深读、预算、缓存框架可复用 |
| 桌面通知/IM/Webhook | 新 `Notifier` 实现 + 通知配置；Digest 只调用端口 | 周报内容生成 |
| 新来源/期刊 | 新 `MetadataSource` 适配器 + `journals.yaml` 增加条目（含 `source_hint`） | 采集/去重/AI 主线 |
| 语义召回 | 新 `EmbeddingProvider` 端口 + 向量表与后台索引任务；与关键词规则可并行或混合 | 现有规则仍可独立工作 |

> 原则：每个新功能首先是一个**独立模块/新表/新适配器**；只有在确实要改变核心语义时才修改主模块，并通过迁移与测试保护。

---

## 14. 主要技术风险与缓解

| 风险 | 影响 | 缓解 |
|---|---|---|
| 各出版社元数据字段/延迟不一致 | 漏抓、日期不准、摘要缺失 | 多源适配 + 回看窗口 + 来源/日期标记 + 每刊状态可见；预研已确认 Elsevier 两刊需 RSS；持续用真实样例测试；不承诺零漏报 |
| Crossref/OpenAlex 限流或临时故障 | 某次抓取不完整 | 限速、礼貌头、退避重试；按刊隔离；下次窗口重叠补抓；运行状态告警 |
| 出版社 RSS 地址/格式变化 | 某些刊采集失效 | 适配器隔离 + 契约冒烟测试 + 失败状态；必要时人工核对并更新适配器；不把 RSS 当唯一依赖（除已知 Elsevier 特例） |
| AI 幻觉/评分不稳 | 误判、误导 | 仅标题+摘要；固定 rubric；证据理由；raw abstract 可查；标“仅供参考”；可调关键词/阈值；不用于学术评价 |
| DeepSeek 价格/模型/接口变化 | 成本或调用失败 | LLM 端口可换供应商；单价与模型可配；预算硬上限；缓存与回执；失败分类 |
| 预筛漏掉相关论文 | 错过好文 | 关键词宜宽；手动补评；主题级命中统计；后续可加语义召回；文档提示模型局限 |
| 本地程序未运行导致定时任务错过 | 抓取/周报延迟 | 启动时补做；每日/每周唯一键防重复；README 说明可加入开机启动（后续可选） |
| 非技术用户安装 Python 门槛 | 开源采用率低 | 启动脚本自动检测并给出清晰指引；提供 Docker 可选；后续可做便携包/安装器（不在 v1 承诺） |
| 一人项目范围膨胀 | 延期/屎山 | P0 锁定；新功能只走扩展手册；测试与模块边界；不实现未列需求 |
| 本地 Web 安全（CSRF/DNS rebinding） | 本机数据被网页利用 | 只绑 127.0.0.1、同源/CSRF、严格 Host 校验、CORS 关闭、转义；不默认公网；文档提醒不要直接暴露 |
| 开源合规/许可证 | 法律风险 | 只用公开接口；不存全文；不复制 AGPL/无许可证项目代码；MIT + 致谢；依赖许可证检查 |

---

## 15. 与 PRD 的追溯

| PRD 需求 | 本方案对应位置 |
|---|---|
| FR-1、FR-3 期刊目录与数据源 | §5.1、§6、§7.1、§13 新来源 |
| FR-2 回溯与采集 | §7.1、§9 |
| FR-4 最新清单 | §8、§12 M1 |
| FR-5 主题清单与规则 | §5.2、§7.2、§8 |
| FR-6 列表速判 | §5.3、§6、§7.3 |
| FR-7 结构化建模速读 | §7.4、§8.3 |
| FR-8 费用与调用治理 | §7.5、§5.3、§11 |
| FR-9 已读/未读 | §5.4、§8 |
| FR-10 周报邮件 | §7.6、§6 Mailer |
| FR-11 首启/设置 | §3、§8、§12 M3 |
| FR-12 运行状态 | §5.1、§5.4、§9 |
| FR-13 开源安装 | §2、§10、§12 M4 |
| FR-14 预留扩展点 | §4、§5、§6、§13 |
