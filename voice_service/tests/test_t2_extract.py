"""T2 用例：答案提取（F2）。

被测模块：voice_service/answer_extract.py
契约：
  - extract_answers(back_html) -> list[str]
        按 DOM 顺序取全部 span.ans 的文本（去首尾空白、HTML 实体反转义、嵌套标签取纯文本）；
        空文本 span.ans 保留为空字符串以维持与空位的一一对应。
  - annotate_blanks(front_html) -> str
        将 front_html 中每个 <span class="blank"></span> 按顺序替换为 [空1]、[空2]…；
        其余 HTML 保持原样；front_html 里的 span.ans（若有）不受影响。
  - extract_card(front_html, back_html) -> dict
        返回 {"front": 带 [空n] 标注的正面 HTML, "answers": [...], "count": n}
        空位数与答案数不一致时抛 AnswerExtractError（ValueError 子类）。
  - AnswerExtractError(ValueError)
"""
from __future__ import annotations

import pytest

from voice_service.answer_extract import (
    AnswerExtractError,
    annotate_blanks,
    extract_answers,
    extract_card,
)


# ----------------------------- extract_answers ----------------------------- #
def test_single_answer():
    back = '<p>rm 包含<span class="ans">启动过程</span></p>'
    assert extract_answers(back) == ["启动过程"]


def test_multiple_answers_in_dom_order():
    back = '<p>包括<span class="ans">整体规划</span>与<span class="ans">整体控制</span></p>'
    assert extract_answers(back) == ["整体规划", "整体控制"]


def test_nested_tags_inside_ans():
    back = '<p><span class="ans">风险<b>管理</b></span>与<span class="ans">进度 控制</span></p>'
    assert extract_answers(back) == ["风险管理", "进度 控制"]


def test_html_entities_unescaped():
    back = '<p><span class="ans">范围 &amp; 进度</span> <span class="ans">&lt;基线&gt;</span></p>'
    assert extract_answers(back) == ["范围 & 进度", "<基线>"]


def test_class_token_match_with_extra_classes():
    back = '<p><span class="ans hl">质量</span><span class="answer">不是答案</span></p>'
    assert extract_answers(back) == ["质量"]


def test_no_ans_and_empty_ans_tolerated():
    assert extract_answers("<p>没有答案标记</p>") == []
    back = '<p><span class="ans">  </span><span class="ans">成本</span></p>'
    out = extract_answers(back)
    assert out == ["", "成本"]


def test_strips_surrounding_whitespace():
    back = '<p><span class="ans">\n  风险管理  \n</span></p>'
    assert extract_answers(back) == ["风险管理"]


# ----------------------------- annotate_blanks ----------------------------- #
def test_annotate_single_blank():
    front = '<p>rm 包含<span class="blank"></span></p>'
    out = annotate_blanks(front)
    assert "<p>rm 包含[空1]</p>" in out
    assert 'class="blank"' not in out


def test_annotate_multiple_blanks_ordered():
    front = '<p>包括<span class="blank"></span>与<span class="blank"></span>及<span class="blank"></span></p>'
    out = annotate_blanks(front)
    assert "[空1]" in out and "[空2]" in out and "[空3]" in out
    assert out.index("[空1]") < out.index("[空2]") < out.index("[空3]")
    assert 'class="blank"' not in out


def test_annotate_keeps_other_html_intact():
    front = '<div class="q"><p>甲 <strong>乙</strong><span class="blank"></span></p><p>丙</p></div>'
    out = annotate_blanks(front)
    assert "<strong>乙</strong>" in out
    assert "[空1]" in out
    assert "丙" in out


# ----------------------------- extract_card ----------------------------- #
def test_extract_card_counts_match():
    front = '<p>包括<span class="blank"></span>与<span class="blank"></span></p>'
    back = '<p>包括<span class="ans">整体规划</span>与<span class="ans">整体控制</span></p>'
    res = extract_card(front, back)
    assert res["answers"] == ["整体规划", "整体控制"]
    assert res["count"] == 2
    assert "[空1]" in res["front"] and "[空2]" in res["front"]
    assert 'class="blank"' not in res["front"]


def test_extract_card_count_mismatch_raises():
    front = '<p>包括<span class="blank"></span>与<span class="blank"></span></p>'
    back = '<p>包括<span class="ans">整体规划</span></p>'
    with pytest.raises(AnswerExtractError) as ei:
        extract_card(front, back)
    assert "2" in str(ei.value) and "1" in str(ei.value)
    assert issubclass(AnswerExtractError, ValueError)


def test_extract_card_zero_blank_ok():
    res = extract_card("<p>纯文本无空</p>", "<p>纯文本无空</p>")
    assert res["count"] == 0
    assert res["answers"] == []
