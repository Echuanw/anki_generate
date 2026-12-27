"""T13 / F9 联调验收矩阵脚本（WorkBuddy 独立复跑用）。

覆盖 docs/语音判题/06_开发测试执行计划.md 第 8 节场景矩阵中可自动化的部分：
  - 单空全对、多空全对/部分/错误、多空不按序、口语同音字（真实 8080 LLM）
  - LLM 离线降级（指向不可达端口）
  - HTTP 服务真实依赖端到端（/evaluate 真实 LLM；/record_and_evaluate 真实 evoice 转写 + 真实 LLM）
  - evoice 鉴权失效 → AUTH_FAILED（真实 evoice 401，单次失败后立即用正确口令复位计数）
  - 零卡片改动（git diff 对照）
用法：.venv-voice/Scripts/python.exe tools/acceptance_t13.py
"""
from __future__ import annotations

import io
import json
import subprocess
import sys
from pathlib import Path

ROOT = Path(__file__).resolve().parent.parent
sys.path.insert(0, str(ROOT / "src"))

import numpy as np
import soundfile as sf
from fastapi.testclient import TestClient

from voice_service import config as cfgmod
from voice_service import evaluator, server

BASELINE = "0a176b1"  # 配置文件迁至 config/ 之后的新基线（语音判题零卡片改动从此提交起算）

FRONT = '<p>项目范围管理包括<span class="blank"></span>与<span class="blank"></span>。</p>'
BACK = '<p>项目范围管理包括<span class="ans">整体规划</span>与<span class="ans">整体控制</span>。</p>'
FRONT_3 = (
    '<p>包括<span class="blank"></span>、<span class="blank"></span>与<span class="blank"></span>。</p>'
)
BACK_3 = (
    '<p>包括<span class="ans">整体规划</span>、<span class="ans">整体控制</span>与'
    '<span class="ans">需求规格</span>。</p>'
)

results: list[tuple[str, bool, str]] = []


def check(name: str, cond: bool, detail: str = "") -> None:
    results.append((name, bool(cond), detail))
    print(("PASS  " if cond else "FAIL  ") + name + (f"  | {detail}" if detail and not cond else ""))


def real_cfg() -> dict:
    cfg = cfgmod.load_config(ROOT / "config" / "config-voice.json")
    return dict(cfg)


def silent_wav() -> bytes:
    sr = 16000
    data = np.zeros((sr,), dtype=np.float32)
    buf = io.BytesIO()
    sf.write(buf, data, sr, format="WAV", subtype="PCM_16")
    return buf.getvalue()


def score(front: str, back: str, transcript: str, cfg: dict) -> dict:
    return evaluator.evaluate_card(front, back, transcript, config=cfg)


def main() -> int:
    cfg = real_cfg()

    # ---- 1. 真实 LLM：单空全对 ----
    res = score('<p>rm 包含<span class="blank"></span></p>', '<p>rm 包含<span class="ans">启动过程</span></p>', "启动过程", cfg)
    check("单空全对", res["degraded"] is False and res["results"][0]["verdict"] == "correct", json.dumps(res, ensure_ascii=False))

    # ---- 2. 多空全对 ----
    res = score(FRONT_3, BACK_3, "包括整体规划，整体控制，还有需求规格", cfg)
    check("多空全对", [r["verdict"] for r in res["results"]] == ["correct"] * 3 and not res["degraded"], json.dumps(res, ensure_ascii=False))

    # ---- 3. 多空部分 ----
    res = score(FRONT, BACK, "包括整体规划，还有进度管理", cfg)
    v = [r["verdict"] for r in res["results"]]
    check("多空部分（1 对 1 错/部分）", v[0] == "correct" and v[1] != "correct" and not res["degraded"], json.dumps(res, ensure_ascii=False))

    # ---- 4. 多空错误（概念不符） ----
    res = score(FRONT, BACK, "包括成本预算和质量管理", cfg)
    v = [r["verdict"] for r in res["results"]]
    check("多空错误（概念不符判错）", v == ["wrong", "wrong"], json.dumps(res, ensure_ascii=False))

    # ---- 5. 多空不按序 ----
    res = score(FRONT, BACK, "包括整体控制，然后才是整体规划", cfg)
    v = [r["verdict"] for r in res["results"]]
    check("多空不按序仍语义对齐", v == ["correct", "correct"] and not res["degraded"], json.dumps(res, ensure_ascii=False))

    # ---- 6. 口语/同音字宽容 ----
    res = score(FRONT_3, BACK_3, "整体规划、整体空制、需求归格", cfg)
    v = [r["verdict"] for r in res["results"]]
    check("口语同音字宽容判对", v == ["correct"] * 3 and not res["degraded"], json.dumps(res, ensure_ascii=False))

    # ---- 7. LLM 离线降级（确定性层兜底） ----
    bad = dict(cfg, llm_base_url="http://127.0.0.1:9/v1", llm_timeout=2)
    res = score(FRONT, BACK, "整体规划", bad)
    v = [r["verdict"] for r in res["results"]]
    check("LLM 离线降级 degraded=true", res["degraded"] is True and v[0] == "correct" and v[1] != "correct", json.dumps(res, ensure_ascii=False))

    # ---- 8. HTTP /evaluate 真实 LLM 端到端 ----
    client = TestClient(server.create_app(cfg))
    resp = client.post("/evaluate", json={
        "front_html": FRONT_3, "back_html": BACK_3, "transcript": "整体规划、整体控制、需求规格",
    })
    body = resp.json() if resp.status_code == 200 else {}
    check("服务 /evaluate 真实 LLM 端到端", resp.status_code == 200 and body.get("degraded") is False
          and [r["verdict"] for r in body.get("results", [])] == ["correct"] * 3, str(resp.status_code) + " " + str(body)[:200])

    # ---- 9. HTTP /record_and_evaluate 真实 evoice 转写 + 真实 LLM（注入静音 WAV 作为录音源） ----
    silent = silent_wav()
    client2 = TestClient(server.create_app(cfg, recorder=lambda ms, should_stop=None: silent))
    resp = client2.post("/record_and_evaluate", json={"front_html": FRONT, "back_html": BACK})
    body = resp.json() if resp.status_code == 200 else {}
    check("服务 /record_and_evaluate 真实 evoice+LLM 链路", resp.status_code == 200
          and isinstance(body.get("transcript"), str) and body.get("degraded") is False
          and len(body.get("results", [])) == 2, str(resp.status_code) + " " + str(body)[:200])

    # ---- 10. evoice 401 → AUTH_FAILED（真实 evoice，仅 1 次失败随后正确登录复位） ----
    wrong = dict(cfg, evoice_password="definitely-wrong-password-t13")
    client3 = TestClient(server.create_app(wrong, recorder=lambda ms, should_stop=None: silent))
    resp = client3.post("/record_and_evaluate", json={"front_html": FRONT, "back_html": BACK})
    body = resp.json() if resp.headers.get("content-type", "").startswith("application/json") else {}
    check("evoice 鉴权失败 → 401 AUTH_FAILED", resp.status_code == 401 and body.get("code") == "AUTH_FAILED",
          str(resp.status_code) + " " + str(body)[:200])
    # 用正确口令登录一次，复位 evoice 的失败计数
    try:
        from voice_service.evoice_client import create_client
        c = create_client(cfg)
        c.login()
        reset_ok = True
    except Exception as exc:  # noqa: BLE001
        reset_ok = False
        print("evoice 复位登录失败:", exc)
    check("evoice 失败计数复位（正确口令登录成功）", reset_ok)

    # ---- 11. /health 真实依赖 ----
    h = client.get("/health").json()
    check("服务 /health 真实依赖在线", h.get("status") == "ok" and h.get("evoice") == "ok" and h.get("llm") == "ok", str(h))

    # ---- 12. 零卡片改动（git diff 对照基线） ----
    # 卡片生成相关路径仅限 build.py / config/config-anki-generate.yaml / src/anki_generate / templates / .state
    # （src/ 下另有 voice_service、anki_addon 等语音判题代码，不属于卡片生成）
    card_paths = ["build.py", "config/config-anki-generate.yaml", "src/anki_generate", "templates", ".state"]
    commit_range = f"{BASELINE}..HEAD"
    out = subprocess.run(
        ["git", "diff", "--name-only", commit_range, "--", *card_paths],
        cwd=str(ROOT), capture_output=True, text=True,
    )
    changed = [x for x in out.stdout.splitlines() if x.strip()]
    status = subprocess.run(
        ["git", "status", "--porcelain", "--", *card_paths],
        cwd=str(ROOT), capture_output=True, text=True,
    )
    dirty = [x for x in status.stdout.splitlines() if x.strip()]
    check("零卡片改动（build.py/config-anki-generate.yaml/src/templates/.state 无变更）", not changed and not dirty,
          f"committed={changed} dirty={dirty}")

    failed = [r for r in results if not r[1]]
    print("-" * 60)
    print(f"T13 验收矩阵：{len(results) - len(failed)}/{len(results)} 通过")
    return 0 if not failed else 1


if __name__ == "__main__":
    sys.exit(main())
