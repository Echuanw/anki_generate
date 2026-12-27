"""双层判分引擎（F3 / T4）：语义判分层 + 确定性层融合 + 异常降级。

职责（见 docs/语音判题/03_大模型打分模块.md 第 4、5 节）：
  - call_llm(messages, config=None)：调用本地 OpenAI 兼容接口
    {llm_base_url}/chat/completions（requests），temperature=0，
    llm_api_key 非空时带 Authorization: Bearer，返回 choices[0].message.content。
  - evaluate_card(front_html, back_html, transcript, *, config=None, llm_call=None)：
    1. answer_extract.extract_card 提取带 [空n] 的题干与标准答案清单；
    2. 语义层：prompts.SYSTEM_PROMPT + build_user_prompt 组成 messages，
       调用 llm_call（注入）或本模块全局名 call_llm（便于 monkeypatch）；
    3. 解析模型输出（容错代码围栏与前后说明文字）并校验；
    4. 融合：确定性层 exact_hit=True 而模型判非 correct 的空，以 correct 为准；
    5. 任意异常（调用失败、不可解析、校验失败）→ 降级为确定性层结果
       （degraded=True，summary 含「答对 X/Y 空」）。

返回结构（顶层键严格为 5 个）：
  {"transcript", "results", "summary", "suggested_button", "degraded"}
results 每项键严格为：{"blank", "expected", "verdict", "reason"}，按 blank 升序。
"""
from __future__ import annotations

import json
import re

import requests

from voice_service import deterministic, prompts
from voice_service.answer_extract import extract_card
from voice_service.config import DEFAULT_CONFIG
from voice_service.retry import call_with_retry

__all__ = ["call_llm", "evaluate_card"]

_VALID_VERDICTS = {"correct", "partial", "wrong"}
_VALID_BUTTONS = {"again", "good", "easy"}


# ------------------------------- call_llm ---------------------------------- #
def call_llm(messages: list[dict], config: dict | None = None) -> str:
    """调用本地 OpenAI 兼容接口，返回 choices[0].message.content。"""
    cfg = config if config is not None else DEFAULT_CONFIG
    url = cfg["llm_base_url"].rstrip("/") + "/chat/completions"
    headers = {"Content-Type": "application/json"}
    api_key = cfg.get("llm_api_key") or ""
    if api_key:
        headers["Authorization"] = f"Bearer {api_key}"
    payload = {
        "model": cfg["llm_model"],
        "messages": messages,
        "temperature": 0,
    }
    sess = requests.Session()
    sess.trust_env = False  # 绕过环境代理，直连本机回环地址

    def _do_call() -> str:
        resp = sess.post(url, json=payload, headers=headers, timeout=cfg["llm_timeout"])
        resp.raise_for_status()
        data = resp.json()
        return data["choices"][0]["message"]["content"]

    # 仅对「超时 / 网络不可达」重试；HTTPError（4xx/5xx，来自 raise_for_status）
    # 不在 retry_exceptions 中，立即上抛不重试。
    return call_with_retry(
        _do_call,
        retry_exceptions=(
            requests.exceptions.Timeout,
            requests.exceptions.ConnectionError,
        ),
    )


# ----------------------------- 解析与校验 ---------------------------------- #
def _extract_json_object(text: str) -> dict:
    """从模型输出中剥离代码围栏与前后无关文字，解析出 JSON 对象。"""
    if not isinstance(text, str):
        raise ValueError("模型输出不是字符串")
    stripped = text.strip()

    # 优先取 ```...``` 围栏内的内容
    fenced = re.search(r"```(?:json)?\s*(.*?)```", stripped, re.DOTALL)
    if fenced:
        candidate = fenced.group(1).strip()
    else:
        candidate = stripped

    # 截取最外层 {...}（贪婪匹配到最后一个 '}'）
    start = candidate.find("{")
    end = candidate.rfind("}")
    if start == -1 or end == -1 or end <= start:
        raise ValueError("输出中未找到 JSON 对象")
    candidate = candidate[start : end + 1]

    data = json.loads(candidate)
    if not isinstance(data, dict):
        raise ValueError("JSON 顶层不是对象")
    return data


def _validate_results(results, n: int) -> list[dict]:
    """校验 results：list、每项 blank 为 int 且 1..n 恰好各出现一次、verdict 合法。

    校验失败抛 ValueError（触发降级）。返回按 blank 升序的列表。
    """
    if not isinstance(results, list):
        raise ValueError("results 不是列表")
    seen: set[int] = set()
    cleaned: list[dict] = []
    for item in results:
        if not isinstance(item, dict):
            raise ValueError("results 项不是对象")
        blank = item.get("blank")
        if isinstance(blank, bool) or not isinstance(blank, int):
            raise ValueError(f"blank 不是整数：{blank!r}")
        if not (1 <= blank <= n):
            raise ValueError(f"blank 越界：{blank}")
        if blank in seen:
            raise ValueError(f"blank 重复：{blank}")
        seen.add(blank)
        verdict = item.get("verdict")
        if verdict not in _VALID_VERDICTS:
            raise ValueError(f"verdict 非法：{verdict!r}")
        reason = item.get("reason")
        if not isinstance(reason, str) or not reason.strip():
            reason = "模型未给出理由"
        cleaned.append(
            {"blank": blank, "verdict": verdict, "reason": reason}
        )
    if len(seen) != n:
        missing = sorted(set(range(1, n + 1)) - seen)
        raise ValueError(f"results 缺少空位：{missing}")
    cleaned.sort(key=lambda r: r["blank"])
    return cleaned


def _fallback_button(verdicts: list[str]) -> str:
    """建议评分兜底规则：全 correct→easy；无 wrong→good；否则 again。"""
    if verdicts and all(v == "correct" for v in verdicts):
        return "easy"
    if not any(v == "wrong" for v in verdicts):
        return "good"
    return "again"


# ------------------------------- 降级路径 ---------------------------------- #
def _degraded_result(answers: list[str], transcript: str) -> dict:
    """确定性层降级结果：degraded=True，summary 含「答对 X/Y 空」。"""
    det = deterministic.evaluate_blanks(answers, transcript)
    results = []
    for item in det:
        if item["verdict"] == "correct":
            reason = "确定性层：精确命中" if item["exact_hit"] else "确定性层：相似度达标"
        elif item["verdict"] == "partial":
            reason = "确定性层：部分匹配"
        else:
            reason = "确定性层：未匹配"
        results.append(
            {
                "blank": item["blank"],
                "expected": item["expected"],
                "verdict": item["verdict"],
                "reason": reason,
            }
        )
    n = len(answers)
    n_correct = sum(1 for item in det if item["verdict"] == "correct")
    summary = f"LLM 不可用，已降级为确定性层判定：答对 {n_correct}/{n} 空"
    return {
        "transcript": transcript,
        "results": results,
        "summary": summary,
        "suggested_button": _fallback_button([item["verdict"] for item in det]),
        "degraded": True,
    }


# ----------------------------- evaluate_card ------------------------------- #
def evaluate_card(
    front_html: str,
    back_html: str,
    transcript: str,
    *,
    config: dict | None = None,
    llm_call=None,
) -> dict:
    """双层判分入口。

    语义层为主、确定性层融合校正；任意异常降级为确定性层结果。
    返回顶层键严格为 transcript/results/summary/suggested_button/degraded。
    """
    # 1. 提取卡片（数量不一致时 AnswerExtractError 直接抛出，不降级）
    card = extract_card(front_html, back_html)
    answers: list[str] = card["answers"]
    n = card["count"]

    # 2. 语义层调用（llm_call 注入优先；否则走模块级 call_llm，便于 monkeypatch）
    try:
        messages = [
            {"role": "system", "content": prompts.SYSTEM_PROMPT},
            {
                "role": "user",
                "content": prompts.build_user_prompt(card["front"], answers, transcript),
            },
        ]
        if llm_call is not None:
            raw = llm_call(messages)
        else:
            raw = call_llm(messages, config)

        # 3. 解析与校验（失败抛异常 → 降级）
        data = _extract_json_object(raw)
        cleaned = _validate_results(data.get("results"), n)

        # 4. 融合：确定性层精确命中而模型判非 correct → 以 correct 为准
        det = deterministic.evaluate_blanks(answers, transcript)
        det_by_blank = {item["blank"]: item for item in det}
        results = []
        for item in cleaned:
            verdict = item["verdict"]
            reason = item["reason"]
            det_item = det_by_blank.get(item["blank"])
            if det_item is not None and det_item["exact_hit"] and verdict != "correct":
                verdict = "correct"
                reason = "精确命中，融合校正"
            results.append(
                {
                    "blank": item["blank"],
                    "expected": answers[item["blank"] - 1],
                    "verdict": verdict,
                    "reason": reason,
                }
            )
        results.sort(key=lambda r: r["blank"])

        # 5. summary / suggested_button 兜底（不因非法而整体降级）
        summary = data.get("summary")
        if not isinstance(summary, str) or not summary.strip():
            n_correct = sum(1 for r in results if r["verdict"] == "correct")
            summary = f"总体结论：答对 {n_correct}/{n} 空"
        suggested = data.get("suggested_button")
        if suggested not in _VALID_BUTTONS:
            suggested = _fallback_button([r["verdict"] for r in results])

        return {
            "transcript": transcript,
            "results": results,
            "summary": summary,
            "suggested_button": suggested,
            "degraded": False,
        }
    except Exception:
        # 任意异常（调用超时/报错、解析失败、校验失败）→ 降级为确定性层
        return _degraded_result(answers, transcript)