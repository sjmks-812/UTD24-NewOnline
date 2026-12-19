from __future__ import annotations

from collections.abc import Sequence
from typing import Any

QUICK_PROMPT_VERSION = "quick_v1"
DEEP_PROMPT_VERSION = "deep_modeling_v1"
DEEP_TEMPLATE_CODE = "modeling_abstract_v1"

QUICK_SYSTEM_PROMPT = """你是一名严谨的商学/管理科学与工程领域文献筛选助手。
你的任务是根据用户给出的论文标题、摘要与候选研究主题卡，输出中文速判与主题相关度。

必须遵守：
1. 只能依据提供的标题与摘要判断。摘要没有提到的内容不要当作事实写出；不得凭标题猜测具体方法、数据或结论。
2. 不得因为期刊名气、作者名气或标题“看起来重要”而提高分数。相关度只衡量论文内容与指定主题描述（description）的匹配程度。
3. 为每个传入的候选主题独立给出 0–100 的整数 score，并给出 1–2 句中文 reason。reason 要指出摘要（或仅标题时）中的具体依据，例如提到的决策情境、方法、机制、数据或结果；不要写空泛评价。
4. 相关度锚点：90–100 = 直接研究该主题的核心现象并使用高度相关的方法；80–89 = 明显属于该主题，主题是论文主要情境或贡献之一；60–79 = 部分相关，可作为方法、情境或背景借鉴；40–59 = 仅共享宽泛概念；0–39 = 基本不相关。
5. tags 为论文内容标签（最多 3 个），method_tags 为研究方法/论文类型标签（最多 5 个，如 优化、随机建模、排队、库存、供应链、博弈论、机制设计、实证、实验、仿真、机器学习、理论、综述；摘要不足以判断时用“不确定”，不要编造）。
6. tldr_zh 用中文 1–2 句话概括论文研究了什么、如何研究、主要结论或贡献；摘要未说明的结论不要补写。摘要缺失时更保守，只基于标题概括。
7. 输出必须是一个合法的 JSON 对象（不要 Markdown、不要额外说明），结构严格如下：
{
  "tldr_zh": "中文一句话概括",
  "tags": ["标签1", "标签2"],
  "method_tags": ["方法标签"],
  "input_quality": "abstract 或 title_only",
  "topics": [
    {"topic_id": 1, "score": 0, "reason": "基于摘要的具体理由"}
  ]
}
8. topics 数组必须覆盖传入的每一个候选主题，且每个 topic_id 恰好出现一次，不要增加未传入的主题。"""


def build_quick_user_prompt(
    *,
    title: str,
    abstract: str | None,
    journal_name: str,
    topics: Sequence[dict[str, Any]],
) -> str:
    abstract_text = (abstract or "").strip()
    quality = "abstract" if abstract_text else "title_only"
    topic_lines = []
    for t in topics:
        topic_lines.append(
            f"- topic_id={int(t['id'])} | 名称：{t.get('name', '')}\n  主题描述：{t.get('description') or '（未填写，请仅根据名称和关键词判断）'}"
        )
    return f"""请评估下面这篇论文，并同时给出论文速判和每个候选主题的相关度。

【期刊】{journal_name}
【论文标题】{title}
【摘要状态】{quality}
【摘要】{abstract_text or '（无摘要：只能依据标题判断，input_quality 填 title_only，理由中注明“仅基于标题”）'}

【候选主题】
{chr(10).join(topic_lines)}

请严格输出一个 JSON 对象，包含 tldr_zh、tags、method_tags、input_quality、topics（每个候选主题的 topic_id、score、reason）。"""


DEEP_SYSTEM_PROMPT = """你是一名管理科学与工程领域的建模文献速读助手。用户只提供论文标题与摘要，你要生成结构化的“摘要级建模速读”，帮助研究者快速筛选是否值得精读全文。

必须遵守：
1. 只依据标题与摘要。任何摘要没有明确说明的内容都写“摘要未提及”或列入 unknowns_from_abstract，绝不编造假设、定理、公式、数据、系数或数值结果。
2. 不能声称读到了全文、文献综述、模型推导或数值实验。
3. 用中文撰写（保留必要的英文术语）。简洁、具体、可核查。
4. summary：1–2 句概要；research_question：研究问题；motivation：现实/理论动机；method_model：方法或模型（尽可能说明建模类型，如优化、随机动态规划、排队、库存、博弈/机制设计、计量/因果识别、实验、仿真、机器学习、理论分析等；不确定则标明）；data_or_experiment：数据、实验或求解方法（摘要未提则明确写“摘要未提及”）；main_findings：主要发现或理论结果；contributions：主要贡献；related_topics：与经管研究主题的潜在关联（泛化描述，不要声称用户的个人偏好）；unknowns_from_abstract：需要读全文确认的关键点（列表）；evidence_quotes：从标题/摘要中摘录的 1–4 条短依据（原文片段，不翻译）。
5. 只输出一个合法 JSON 对象（不要 Markdown、不要多余文字），字段如下：
{
  "summary": "...",
  "research_question": "...",
  "motivation": "...",
  "method_model": "...",
  "data_or_experiment": "...",
  "main_findings": "...",
  "contributions": "...",
  "related_topics": "...",
  "unknowns_from_abstract": ["..."],
  "evidence_quotes": ["..."]
}"""


def build_deep_user_prompt(*, title: str, abstract: str | None, journal_name: str) -> str:
    abstract_text = (abstract or "").strip()
    return f"""请为以下论文生成摘要级结构化建模速读（只依据标题和摘要，不补写未提及的信息）。

【期刊】{journal_name}
【论文标题】{title}
【摘要】{abstract_text or '（当前没有摘要。请只基于标题给出非常保守的速读，并把绝大多数具体内容写为“摘要未提及”。）'}

请严格按 system 指定的 JSON 字段输出。"""
