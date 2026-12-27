"""T3 用例：确定性判分层（F3）。

被测模块：voice_service/deterministic.py（仅标准库）
契约：
  - normalize(text: str) -> str
        NFKC 归一化、转小写、去空白与标点（Unicode P* 类）等，便于包含匹配。
  - similarity(a: str, b: str) -> float
        对两者 normalize 后计算 difflib.SequenceMatcher 相似度（0.0~1.0，对称）。
  - judge_blank(expected: str, transcript: str) -> dict
        返回 {"verdict": "correct"|"partial"|"wrong", "similarity": float, "exact_hit": bool}
        规则（对 normalize 后的文本）：
          * expected 非空且是 transcript 的子串 → correct，similarity=1.0，exact_hit=True
          * 否则 sim=similarity(expected, transcript)：
              sim >= 0.85 → correct，exact_hit=False
              0.60 <= sim < 0.85 → partial，exact_hit=False
              sim < 0.60 → wrong，exact_hit=False
          * expected 归一化后为空 → wrong，similarity=0.0，exact_hit=False
  - evaluate_blanks(answers: list[str], transcript: str) -> list[dict]
        逐空返回，顺序与 answers 一致；每项：
        {"blank": i(从1开始), "expected": answers[i-1], "verdict": ..., "similarity": ..., "exact_hit": ...}
"""
from __future__ import annotations

import pytest

from voice_service import deterministic as det


def test_normalize_basic():
    assert det.normalize("风险 管理！") == "风险管理"
    assert det.normalize("ＳＱＬ 注入") == "sql注入"
    assert det.normalize("  A、B；C。 ") == "abc"
    assert det.normalize("") == ""


def test_exact_match_is_correct():
    r = det.judge_blank("风险管理", "风险管理")
    assert r["verdict"] == "correct"
    assert r["exact_hit"] is True
    assert r["similarity"] == pytest.approx(1.0)


def test_normalized_containment_is_correct():
    r = det.judge_blank("风险管理", "嗯……我觉得是 风险 管理！大概这样")
    assert r["verdict"] == "correct"
    assert r["exact_hit"] is True


def test_partial_coverage():
    r = det.judge_blank("风险管理", "风险")
    assert r["verdict"] == "partial"
    assert r["exact_hit"] is False
    assert 0.6 <= r["similarity"] < 0.85


def test_completely_unrelated_is_wrong():
    r = det.judge_blank("风险管理", "进度管理")
    assert r["verdict"] == "wrong"
    assert r["exact_hit"] is False
    assert r["similarity"] < 0.6


def test_similarity_range_and_symmetry():
    a, b = "整体规划", "整体控制"
    s1 = det.similarity(a, b)
    s2 = det.similarity(b, a)
    assert 0.0 <= s1 <= 1.0
    assert s1 == pytest.approx(s2)
    assert det.similarity("风险管理", "风险管理") == pytest.approx(1.0)


def test_empty_expected_is_wrong():
    r = det.judge_blank("", "随便说点什么")
    assert r["verdict"] == "wrong"
    assert r["exact_hit"] is False


def test_evaluate_blanks_multi_in_order():
    answers = ["整体规划", "整体控制"]
    transcript = "我觉得包括整体规划，还有就是整体控制"
    out = det.evaluate_blanks(answers, transcript)
    assert [x["blank"] for x in out] == [1, 2]
    assert [x["expected"] for x in out] == answers
    assert [x["verdict"] for x in out] == ["correct", "correct"]
    assert all(x["exact_hit"] for x in out)


def test_evaluate_blanks_mixed_verdicts():
    answers = ["风险管理", "整体规划", "整体控制"]
    transcript = "风险管理 还有整体规划"
    out = det.evaluate_blanks(answers, transcript)
    assert [x["verdict"] for x in out][0] == "correct"
    assert [x["verdict"] for x in out][1] == "correct"
    assert out[2]["verdict"] in ("partial", "wrong")


def test_evaluate_blanks_empty_answers():
    assert det.evaluate_blanks([], "任何文本") == []
