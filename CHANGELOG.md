# Changelog

## 0.2.0 — 2026-12-19

### Added — M2: topics, AI quick review, budget

- 多候选主题清单：描述、包含/排除关键词、限定期刊、推送阈值；保存后自动对存量论文重建规则匹配。
- 关键词初筛（不花钱）只让有候选的论文进入 AI 队列；论文/主题输入变化时自动失效旧缓存。
- DeepSeek（OpenAI-compatible）列表速判：中文 TL;DR、内容/方法标签、逐主题 0–100 相关度与理由；JSON 校验，失败重试可控。
- `ai_calls` 台账：预留/结算/释放、token 用量、按可配置模型单价估算费用、月度硬上限；达到上限自动延期到下一自然月。
- 已读/未读、收藏；首页主题筛选、仅未读/仅收藏/只看达标推荐、关键词搜索、相关度/日期排序。
- `/topics`、`/usage` 页面与 `/api/v1/topics`、`/api/v1/usage` 等 API。

### Added — M3: deep read, weekly digest, settings

- 详情页按需生成“结构化建模速读”（摘要级）：研究问题、动机、方法/模型、数据/实验、发现、贡献、需读全文确认清单、原文依据；按需缓存。
- 每周主题邮件：按最高分达标主题分组、TL;DR/理由/DOI 链接；HTML + 纯文本；生成/发送状态与重发；空周默认不发。
- APScheduler 周报计划（默认周一 08:00）+ 启动补发错过的上一完整周；SMTP（SSL/STARTTLS）配置与测试发送。
- `/settings` 本地设置（写入已 gitignore 的 `.env`，密钥遮罩且不回显）、`/onboarding` 四步引导、`/digests` 周报档案。

### Added — Analytics & exports

- `/analytics`：发文趋势、期刊发文量排名、领域分布、标题关键词云、高产作者 Top 20、机构 Top 15、作者合作网络。
- 首页关键词搜索（标题/摘要/作者/机构/DOI/期刊）与筛选；CSV、BibTeX 导出当前筛选结果。
- `/api/v1/analytics` 等只读 JSON 接口。

### Added — Open-source readiness

- `Dockerfile`、`docker-compose.yml`、`.dockerignore`、GitHub Actions CI（Python 3.10 / 3.12）。
- `CONTRIBUTING.md`、`CHANGELOG.md`、更新 README。

## 0.1.0 — M1 data foundation

- 24 本现行 UTD24 目录；Crossref / OpenAlex / ScienceDirect RSS 采集、去重与 provenance。
- SQLite + Alembic；持久化任务队列、每日调度、90 天回溯、启动补做。
- 最新论文列表、论文详情、运行状态页与 `/api/v1` 基础接口。
- MIT 许可证。
