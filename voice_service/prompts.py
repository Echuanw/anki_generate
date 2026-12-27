"""判分提示词模块（F3 / T4 语义判分层）。

提供：
  - SYSTEM_PROMPT：判卷系统提示词（角色=判卷老师；判分口径：语义等价即算对、
    宽容口语与同音字、概念性错误必须判错、口述可能不按空位顺序；只输出 JSON）。
  - build_user_prompt(annotated_front, answers, transcript) -> str：
    把「带 [空n] 编号的正面题干 + 标准答案清单 + 识别文本」三部分明确标出，
    并再次提醒不保证按序、只输出 JSON。

仅使用标准库。
"""
from __future__ import annotations

__all__ = ["SYSTEM_PROMPT", "build_user_prompt"]

SYSTEM_PROMPT: str = """你是一名严谨而公正的判卷老师。

任务：对照「带空位编号的正面题干（[空1]、[空2]…）」与「标准答案清单」，
判断用户的口述识别文本是否在语义上等价地覆盖了每一个空位的答案。

判分口径（必须严格遵守）：
1. 语义等价即算对：只要口述内容与标准答案在含义上等价，就判 correct，
   不要求逐字一致。
2. 宽容口语与同音字：语音识别可能产生同音字、语气词、口语化表达与合理补充说明，
   这些都不应扣分；同音字（如「需求归格」与「需求规格」）视为等价。
3. 概念性错误必须判错：若口述与该空的标准答案概念不符、张冠李戴或完全缺失，
   必须判错（wrong），不得因表达流畅而放水。
4. 口述可能不按空位顺序：用户作答顺序不保证与空位顺序一致，
   请按含义把口述内容匹配到对应空位，而不是按出现顺序硬对齐。

每个空的判定结果（verdict）只能是以下三者之一：
- "correct"：语义等价覆盖该空；
- "partial"：部分覆盖，提到相关概念但遗漏关键信息或不够准确；
- "wrong"：概念性错误或未提及。

输出要求：只输出一个 JSON 对象，不要输出任何其它文字或代码围栏。JSON 结构：
{
  "results": [
    {"blank": 1, "verdict": "correct", "reason": "简短中文理由"},
    {"blank": 2, "verdict": "partial", "reason": "简短中文理由"}
  ],
  "summary": "总体结论（简短中文）",
  "suggested_button": "again"
}
其中：
- results 必须覆盖全部空位，blank 为整数空位编号（从 1 开始），每个空恰好出现一次；
- verdict 取值仅限 "correct"、"partial"、"wrong"；
- reason 为简短中文理由；
- suggested_button 为建议的 Anki 评分按钮，取值仅限 "again"、"good"、"easy"。
"""


def build_user_prompt(annotated_front: str, answers: list[str], transcript: str) -> str:
    """组装用户提示词：正面题干（含 [空n]）+ 标准答案清单 + 识别文本。"""
    answers_lines = "\n".join(
        f"[空{i}]：{answer}" for i, answer in enumerate(answers, start=1)
    )
    return (
        "请对以下卡片进行判分。\n"
        "\n"
        "【正面题干（含空位编号）】\n"
        f"{annotated_front}\n"
        "\n"
        "【标准答案清单】\n"
        f"{answers_lines}\n"
        "\n"
        "【识别文本（用户口述）】\n"
        f"{transcript}\n"
        "\n"
        "注意：口述内容不保证按空位顺序作答，请按含义匹配到对应空位；"
        "语义等价即算对，宽容同音字与口语，概念性错误必须判错。"
        "只输出 JSON 对象，不要输出其它文字。"
    )