"""T4 用例：语义判分层与融合降级（F3）。

被测模块：voice_service/prompts.py、voice_service/evaluator.py
契约：
  prompts.py:
    - SYSTEM_PROMPT: str（判卷系统提示词，须体现「语义等价即算对/容忍同音字口语/概念错必判错/JSON 输出」）
    - build_user_prompt(annotated_front: str, answers: list[str], transcript: str) -> str
        须包含带 [空1]..[空n] 标注的题干、标准答案清单、识别文本，并注明口述可能不按空序。
  evaluator.py:
    - call_llm(messages: list[dict], config: dict | None = None) -> str
        调用本地 OpenAI 兼容接口 {llm_base_url}/chat/completions，返回 choices[0].message.content。
    - evaluate_card(front_html, back_html, transcript, *, config=None, llm_call=None) -> dict
        * 先 answer_extract.extract_card 得到 answers 与带 [空n] 标注的题干；数量不一致应抛 AnswerExtractError。
        * llm_call 若传入则为 callable(messages)->str，用于注入/测试；为 None 时用 call_llm。
        * 解析模型输出（容错：可带 ```json 代码围栏、前后可有说明文字）；
          要求 results 为列表、每项含整数 blank（1..n 且覆盖全部空位）与 verdict ∈ {correct,partial,wrong}；
          summary/suggested_button 缺失或非法时应合理兜底（suggested_button 必须 ∈ {again,good,easy}）。
        * 任意环节异常（调用超时/报错、输出不可解析、空位缺失/重复/越界）→ 降级为确定性层结果：
          degraded=True，results 取 deterministic.evaluate_blanks 的 verdict，reason 为非空中文说明，
          summary 非空并包含答对数量信息（如「答对 1/2 空」），suggested_button 仍合法。
        * 融合：若确定性层 exact_hit=True 且模型判的不是 correct，则该空以 correct 为准（reason 注明融合/精确命中）。
        * 返回结构（顶层键严格为这 5 个）：
          {"transcript": str, "results": [{"blank": int, "expected": str, "verdict": str, "reason": str}, ...],
           "summary": str, "suggested_button": "again"|"good"|"easy", "degraded": bool}
          results 按 blank 升序；每项 expected 必须等于反面提取的标准答案；reason 非空。
        * 建议评分兜底规则：全对→easy；无 wrong→good；其余→again。
"""
from __future__ import annotations

import json

import pytest

from voice_service import evaluator
from voice_service.answer_extract import AnswerExtractError

FRONT_3 = (
    '<p>项目范围管理包括<span class="blank"></span>、'
    '<span class="blank"></span>与<span class="blank"></span>。</p>'
)
BACK_3 = (
    '<p>项目范围管理包括<span class="ans">整体规划</span>、'
    '<span class="ans">整体控制</span>与<span class="ans">需求规格</span>。</p>'
)
FRONT_2 = '<p>包括<span class="blank"></span>与<span class="blank"></span></p>'
BACK_2 = '<p>包括<span class="ans">整体规划</span>与<span class="ans">整体控制</span></p>'

TOP_KEYS = {"transcript", "results", "summary", "suggested_button", "degraded"}
ITEM_KEYS = {"blank", "expected", "verdict", "reason"}


def _llm_payload(results, summary="总体结论：判定完成", suggested="good") -> str:
    return json.dumps(
        {"results": results, "summary": summary, "suggested_button": suggested},
        ensure_ascii=False,
    )


def _assert_structure(res: dict, n: int):
    assert set(res.keys()) == TOP_KEYS
    assert isinstance(res["transcript"], str)
    assert isinstance(res["degraded"], bool)
    assert res["suggested_button"] in {"again", "good", "easy"}
    assert isinstance(res["summary"], str) and res["summary"].strip()
    assert len(res["results"]) == n
    assert [r["blank"] for r in res["results"]] == list(range(1, n + 1))
    for r in res["results"]:
        assert set(r.keys()) == ITEM_KEYS
        assert r["verdict"] in {"correct", "partial", "wrong"}
        assert isinstance(r["expected"], str) and r["expected"]
        assert isinstance(r["reason"], str) and r["reason"].strip()


# ------------------------------- 提示词 ---------------------------------- #
def test_system_prompt_has_scoring_standards():
    from voice_service import prompts as prompts_mod

    sp = prompts_mod.SYSTEM_PROMPT
    assert "JSON" in sp
    assert "同音字" in sp
    assert "correct" in sp and "partial" in sp and "wrong" in sp
    # 语义等价即算对 / 概念性错误必判错
    assert ("等价" in sp)
    assert ("错误" in sp or "判错" in sp)


def test_build_user_prompt_contains_all_inputs():
    from voice_service import prompts as prompts_mod

    prompt = prompts_mod.build_user_prompt(
        "包括[空1]、[空2]与[空3]。", ["整体规划", "整体控制", "需求规格"], "需求规格还有整体控制整体规划"
    )
    for token in ("[空1]", "[空2]", "[空3]", "整体规划", "整体控制", "需求规格", "需求规格还有整体控制整体规划"):
        assert token in prompt, f"提示词缺少 {token}"
    assert "顺序" in prompt, "提示词应说明口述可能不按空位顺序"


# ------------------------------- 正常路径 -------------------------------- #
def test_all_correct_uses_llm_and_fills_expected():
    def fake_llm(messages):
        assert any("系统" in (m.get("content") or "") or "判" in (m.get("content") or "") for m in messages)
        return _llm_payload(
            [
                {"blank": 1, "verdict": "correct", "reason": "口述命中整体规划"},
                {"blank": 2, "verdict": "correct", "reason": "口述命中整体控制"},
                {"blank": 3, "verdict": "correct", "reason": "同音字，语义等价"},
            ],
            summary="三空全部答对",
            suggested="easy",
        )

    res = evaluator.evaluate_card(
        FRONT_3, BACK_3, "整体规划整体控制需求归格", llm_call=fake_llm
    )
    _assert_structure(res, 3)
    assert res["degraded"] is False
    assert res["transcript"] == "整体规划整体控制需求归格"
    assert [r["verdict"] for r in res["results"]] == ["correct", "correct", "correct"]
    assert [r["expected"] for r in res["results"]] == ["整体规划", "整体控制", "需求规格"]
    assert res["suggested_button"] == "easy"
    assert "三空全部答对" in res["summary"]


def test_homophone_scored_correct():
    def fake_llm(messages):
        return _llm_payload(
            [{"blank": 1, "verdict": "correct", "reason": "「需求归格」与「需求规格」同音"}],
            suggested="good",
        )

    res = evaluator.evaluate_card(
        '<p>范围包括<span class="blank"></span></p>',
        '<p>范围包括<span class="ans">需求规格</span></p>',
        "范围包括需求归格",
        llm_call=fake_llm,
    )
    _assert_structure(res, 1)
    assert res["degraded"] is False
    assert res["results"][0]["verdict"] == "correct"


def test_partial_and_wrong_passed_through():
    def fake_llm(messages):
        return _llm_payload(
            [
                {"blank": 1, "verdict": "partial", "reason": "只说了风险，未提管理"},
                {"blank": 2, "verdict": "wrong", "reason": "概念相反"},
            ],
            suggested="again",
        )

    res = evaluator.evaluate_card(FRONT_2, BACK_2, "风险 进度控制", llm_call=fake_llm)
    _assert_structure(res, 2)
    assert [r["verdict"] for r in res["results"]] == ["partial", "wrong"]
    assert res["suggested_button"] == "again"
    assert res["degraded"] is False


def test_out_of_order_llm_results_are_reordered_by_blank():
    def fake_llm(messages):
        return _llm_payload(
            [
                {"blank": 2, "verdict": "correct", "reason": "第二个空答对"},
                {"blank": 1, "verdict": "correct", "reason": "第一个空答对"},
            ],
            suggested="easy",
        )

    res = evaluator.evaluate_card(FRONT_2, BACK_2, "整体控制还有整体规划", llm_call=fake_llm)
    _assert_structure(res, 2)
    assert [r["blank"] for r in res["results"]] == [1, 2]
    assert res["results"][0]["expected"] == "整体规划"
    assert res["results"][1]["expected"] == "整体控制"


def test_markdown_fenced_output_accepted():
    def fake_llm(messages):
        payload = _llm_payload(
            [{"blank": 1, "verdict": "correct", "reason": "ok"}], suggested="easy"
        )
        return "判分如下：\n```json\n" + payload + "\n```\n以上。"

    res = evaluator.evaluate_card(
        '<p><span class="blank"></span></p>',
        '<p><span class="ans">整体规划</span></p>',
        "整体规划",
        llm_call=fake_llm,
    )
    assert res["degraded"] is False
    assert res["results"][0]["verdict"] == "correct"


def test_invalid_suggested_button_falls_back_to_rule():
    def fake_llm(messages):
        return _llm_payload(
            [
                {"blank": 1, "verdict": "correct", "reason": "a"},
                {"blank": 2, "verdict": "correct", "reason": "b"},
            ],
            suggested="banana",
        )

    res = evaluator.evaluate_card(FRONT_2, BACK_2, "整体规划整体控制", llm_call=fake_llm)
    assert res["suggested_button"] == "easy"


# ------------------------------- 融合 ------------------------------------ #
def test_fusion_exact_hit_overrides_llm_wrong():
    def fake_llm(messages):
        return _llm_payload(
            [
                {"blank": 1, "verdict": "wrong", "reason": "模型误判"},
                {"blank": 2, "verdict": "correct", "reason": "ok"},
            ],
            suggested="again",
        )

    res = evaluator.evaluate_card(FRONT_2, BACK_2, "整体规划，然后整体控制", llm_call=fake_llm)
    assert res["degraded"] is False
    assert res["results"][0]["verdict"] == "correct", "确定性层精确命中应覆盖模型误判"
    assert res["results"][1]["verdict"] == "correct"
    assert res["results"][0]["reason"].strip()


def test_fusion_does_not_downgrade_llm_correct():
    def fake_llm(messages):
        return _llm_payload(
            [
                {"blank": 1, "verdict": "correct", "reason": "同音字语义等价"},
                {"blank": 2, "verdict": "correct", "reason": "口语化但等价"},
            ],
            suggested="easy",
        )

    # 识别文本与标准答案字面差异大（同音字），确定性层判 wrong，但语义层判 correct 应保留
    res = evaluator.evaluate_card(FRONT_2, BACK_2, "证体归划 证体空制", llm_call=fake_llm)
    assert [r["verdict"] for r in res["results"]] == ["correct", "correct"]


# ------------------------------- 降级路径 -------------------------------- #
def test_malformed_llm_output_degrades_to_deterministic():
    def garbage_llm(messages):
        return "抱歉，我无法给出结构化结果。"

    res = evaluator.evaluate_card(FRONT_2, BACK_2, "整体规划", llm_call=garbage_llm)
    _assert_structure(res, 2)
    assert res["degraded"] is True
    assert res["results"][0]["verdict"] == "correct"  # 整体规划 精确命中
    assert res["results"][1]["verdict"] != "correct"  # 整体控制 未提及
    assert res["suggested_button"] == "again"
    assert "1/2" in res["summary"] or "答对 1" in res["summary"]


def test_llm_timeout_degrades_to_deterministic():
    def timeout_llm(messages):
        raise TimeoutError("8080 超时")

    res = evaluator.evaluate_card(FRONT_2, BACK_2, "整体规划", llm_call=timeout_llm)
    _assert_structure(res, 2)
    assert res["degraded"] is True
    assert res["results"][0]["verdict"] == "correct"
    assert res["results"][1]["verdict"] != "correct"


def test_default_call_llm_exception_degrades(monkeypatch):
    def boom(messages, config=None):
        raise ConnectionError("LLM 不可达")

    monkeypatch.setattr(evaluator, "call_llm", boom)
    res = evaluator.evaluate_card(FRONT_2, BACK_2, "整体规划")
    _assert_structure(res, 2)
    assert res["degraded"] is True


def test_missing_blank_in_llm_output_degrades():
    def incomplete_llm(messages):
        return _llm_payload([{"blank": 1, "verdict": "correct", "reason": "ok"}], suggested="easy")

    res = evaluator.evaluate_card(FRONT_2, BACK_2, "整体规划整体控制", llm_call=incomplete_llm)
    _assert_structure(res, 2)
    assert res["degraded"] is True
    assert [r["verdict"] for r in res["results"]] == ["correct", "correct"]


def test_invalid_verdict_in_llm_output_degrades():
    def bad_verdict_llm(messages):
        return _llm_payload(
            [
                {"blank": 1, "verdict": "maybe", "reason": "?"},
                {"blank": 2, "verdict": "correct", "reason": "ok"},
            ],
            suggested="good",
        )

    res = evaluator.evaluate_card(FRONT_2, BACK_2, "整体规划", llm_call=bad_verdict_llm)
    _assert_structure(res, 2)
    assert res["degraded"] is True


def test_count_mismatch_raises():
    front = '<p><span class="blank"></span><span class="blank"></span></p>'
    back = '<p><span class="ans">整体规划</span></p>'
    with pytest.raises(AnswerExtractError):
        evaluator.evaluate_card(front, back, "整体规划", llm_call=lambda m: "{}")
