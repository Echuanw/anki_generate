"""确定性判分层（F3 双层判分引擎的第一层，离线兜底）。

职责（见 docs/语音判题/语音判题-架构设计.md 6.3 节）：
  - normalize(text)：NFKC 归一化、转小写、去空白与 Unicode 标点（P* 类），
    便于做包含匹配与相似度计算；
  - similarity(a, b)：归一化后用 difflib.SequenceMatcher 计算 0.0~1.0 相似度；
  - judge_blank(expected, transcript)：单空判定，返回
    {"verdict": "correct"|"partial"|"wrong", "similarity": float, "exact_hit": bool}；
  - evaluate_blanks(answers, transcript)：逐空判定，顺序与 answers 一致，
    每项附带 "blank"（从 1 开始）与 "expected"（原始答案文本）。

仅使用标准库。本层在 LLM 语义层不可用时可独立工作（离线兜底）。
"""
from __future__ import annotations

import difflib
import unicodedata

# 判定阈值（架构设计 6.3 节：确定性层规则兜底）
_SIMILARITY_CORRECT = 0.85  # >= 0.85 判 correct
_SIMILARITY_PARTIAL = 0.60  # [0.60, 0.85) 判 partial，< 0.60 判 wrong


def normalize(text: str) -> str:
    """归一化文本：NFKC、小写、去空白与标点（Unicode 类别以 P 开头）。

    示例：
      "风险 管理！"  -> "风险管理"
      "ＳＱＬ 注入"  -> "sql注入"
      "  A、B；C。 " -> "abc"
    """
    if not text:
        return ""
    text = unicodedata.normalize("NFKC", text).lower()
    out = []
    for ch in text:
        if ch.isspace():
            continue
        if unicodedata.category(ch).startswith("P"):
            continue
        out.append(ch)
    return "".join(out)


def similarity(a: str, b: str) -> float:
    """归一化后的相似度，范围 0.0~1.0，对称。"""
    x = normalize(a)
    y = normalize(b)
    return difflib.SequenceMatcher(None, x, y).ratio()


def judge_blank(expected: str, transcript: str) -> dict:
    """单空判定。

    规则（对归一化后的文本）：
      - expected 归一化后为空 -> wrong, similarity=0.0, exact_hit=False；
      - expected 非空且是 transcript 的子串 -> correct, similarity=1.0, exact_hit=True；
      - 否则按相似度：>=0.85 correct；[0.60, 0.85) partial；<0.60 wrong（exact_hit=False）。
    """
    e = normalize(expected)
    t = normalize(transcript)

    if not e:
        return {"verdict": "wrong", "similarity": 0.0, "exact_hit": False}

    if e in t:
        return {"verdict": "correct", "similarity": 1.0, "exact_hit": True}

    sim = similarity(expected, transcript)
    if sim >= _SIMILARITY_CORRECT:
        verdict = "correct"
    elif sim >= _SIMILARITY_PARTIAL:
        verdict = "partial"
    else:
        verdict = "wrong"
    return {"verdict": verdict, "similarity": sim, "exact_hit": False}


def evaluate_blanks(answers: list[str], transcript: str) -> list[dict]:
    """逐空判定，顺序与 answers 一致。

    每项在 judge_blank 结果基础上增加：
      "blank"（从 1 开始的空位序号）与 "expected"（原始答案文本）。
    answers 为空时返回 []。
    """
    results: list[dict] = []
    for i, expected in enumerate(answers, start=1):
        item = judge_blank(expected, transcript)
        results.append(
            {
                "blank": i,
                "expected": expected,
                "verdict": item["verdict"],
                "similarity": item["similarity"],
                "exact_hit": item["exact_hit"],
            }
        )
    return results