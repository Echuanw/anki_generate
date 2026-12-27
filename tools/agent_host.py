"""执行宿主：驱动本地大模型通过 tool_calls 自主完成开发任务（P0）。

用法：
    python tools/agent_host.py --task tools/prompts/t1.md --log tools/logs/t1.jsonl

要点：
  - OpenAI 兼容 /v1/chat/completions，鉴权信息默认读取 ~/.workbuddy/models.json；
  - 模型返回 tool_calls 时由 tools.dispatch 在沙箱内执行并回灌 role=tool；
  - finish_reason == "stop"（或非 tool_calls）即结束；带最大轮数与总时长保护；
  - 每轮流式无依赖（urllib 标准库），完整对话落盘到日志便于审计。
"""
from __future__ import annotations

import argparse
import json
import os
import sys
import time
import urllib.error
import urllib.request
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parent))
import tools as sandbox  # noqa: E402

ROOT = sandbox.ROOT

SYSTEM_PROMPT = """你是一名严谨的 Python 开发工程师。你会通过工具在本地项目里创建/编辑文件、运行命令与测试，完成分配给你的一个开发任务。

工作规则（必须遵守）：
1. 项目根目录为当前工作目录。所有路径都用相对项目根的路径，如 src/voice_service/config.py。
2. 你的写入权限仅限 src/voice_service/、src/anki_addon/、scripts/ 三个目录（tests/voice/ 为只读测试用例，禁止修改或覆盖；禁止写入 src/voice_service/config.json）。
3. 测试用例已经由规划方写好，放在 tests/voice/ 下。你必须先 read_file 读清楚测试文件与相关文档，严格按测试要求实现，不得改动测试来迁就实现。
4. **修改已有文件必须用 edit_file(path, old_text, new_text)**：old_text 取 read_file 看到的原文片段（含完整缩进，必须唯一匹配），只替换需要改的那几行，其余一律不动。**禁止用 write_file 覆盖已有文件**（write_file 只用于新建文件）。
5. 每个文件读 1 次即可。不要反复重读同一个文件来确认；若 edit_file 报错（未找到/不唯一），按报错提示调整 old_text 重试，而不是回头重读整个文件。
6. 每完成一个文件后，用 run_test 运行相关测试；测试失败要读输出、修改再重跑，直到全部通过。
7. 命令行是 Windows cmd 语法（用反斜杠路径或正斜杠均可）；运行 pytest 优先用 run_test 工具。
8. 不要执行 git 提交、不要删除无关文件、不要安装非必要依赖。
9. 全部测试通过后，用简洁中文汇报：创建/修改了哪些文件、测试运行结果（通过数）、任何遗留问题或假设。汇报后不要再调用工具。"""


def _load_models_json() -> list[dict]:
    p = Path.home() / ".workbuddy" / "models.json"
    try:
        return json.loads(p.read_text(encoding="utf-8"))
    except Exception:
        return []


def _resolve_endpoint(api_base: str | None, api_key: str | None, model: str | None):
    entry = None
    entries = _load_models_json()
    if api_base:
        for e in entries:
            if e.get("url", "").rstrip("/") == api_base.rstrip("/"):
                entry = e
                break
    else:
        for e in entries:
            if e.get("id") == "qwen4" or e.get("name") == "qwen4":
                entry = e
                break
        if entry is None and entries:
            entry = entries[0]
    if entry:
        api_base = api_base or entry.get("url")
        api_key = api_key or entry.get("apiKey")
    api_base = (api_base or "http://127.0.0.1:8080/v1").rstrip("/")
    return api_base, (api_key or ""), model


def _http_json(url: str, payload: dict | None, api_key: str, timeout: float):
    data = None if payload is None else json.dumps(payload).encode("utf-8")
    req = urllib.request.Request(url, data=data, method="GET" if payload is None else "POST")
    req.add_header("Content-Type", "application/json")
    if api_key:
        req.add_header("Authorization", f"Bearer {api_key}")
    with urllib.request.urlopen(req, timeout=timeout) as resp:
        return json.loads(resp.read().decode("utf-8"))


def detect_model(api_base: str, api_key: str) -> str:
    try:
        info = _http_json(f"{api_base}/models", None, api_key, 10)
        data = info.get("data") or []
        if data:
            return data[0].get("id", "")
    except Exception:
        pass
    return "default"


def chat_once(api_base: str, api_key: str, model: str, messages: list[dict], timeout: float) -> dict:
    payload = {
        "model": model,
        "messages": messages,
        "tools": sandbox.TOOL_SCHEMAS,
        "tool_choice": "auto",
        "temperature": 0.2,
        "stream": False,
    }
    return _http_json(f"{api_base}/chat/completions", payload, api_key, timeout)


def _tool_result_content(name: str, args: dict, read_state: dict, written: set[str]) -> str:
    """执行一个工具调用并回灌结果；读文件护栏在 agent_host 层统一处理。

    read_state[path] = {"full": bool, "ranges": set[(start, end)]}
    规则：
      - 已完整读取过的文件禁止再次读取（应改用 edit_file）；
      - 完全相同区间的重复读取禁止；
      - 修改该文件（edit_file/write_file）后状态清空，可重新读取。
    """
    path = str((args or {}).get("path") or "")
    path_key = path.replace("\\", "/").lower()
    if name == "read_file":
        st = read_state.setdefault(path_key, {"full": False, "ranges": set()})
        if st["full"]:
            return (
                f"[host] 拦截：{path} 已完整读取过，禁止重复读取。"
                "请立即用 edit_file 修改（old_text 可直接复制 read_file 输出中的片段，行号前缀会自动忽略），"
                "或直接汇报阻塞点。"
            )
        start = (args or {}).get("start_line")
        end = (args or {}).get("end_line")
        rng = (int(start) if start else 1, None if end is None else int(end))
        if rng in st["ranges"]:
            return (
                f"[host] 拦截：{path} 的同一行区间已读取过，重复读取没有新信息。"
                "请直接 edit_file 修改，或汇报阻塞点。"
            )
        raw = sandbox.dispatch(name, args)
        truncated = len(raw) > _CLIP_LIMIT
        result = _clip(raw)
        st["ranges"].add(rng)
        if not start and end is None and not truncated:
            st["full"] = True
        if len(st["ranges"]) >= 2 or truncated:
            result += (
                f"\n\n[host] 提醒：{path} 已读取 {len(st['ranges'])} 次。不要再为确认而重读，"
                "请直接用 edit_file 局部修改需要改的那几行。"
            )
        return result
    if name in ("edit_file", "write_file"):
        result = sandbox.dispatch(name, args)
        written.add(path_key)
        read_state.pop(path_key, None)
        return _clip(result)
    return _clip(sandbox.dispatch(name, args))


_CLIP_LIMIT = 60000


def _clip(result: str) -> str:
    # 回灌给模型的结果做长度保护，避免上下文被单条命令输出撑爆
    limit = _CLIP_LIMIT
    if len(result) > limit:
        half = limit // 2
        result = result[:half] + "\n...（已截断）...\n" + result[-half:]
    return result


def run(task_text: str, log_path: Path, max_rounds: int, max_minutes: float,
        api_base: str | None, api_key: str | None, model: str | None) -> int:
    api_base, api_key, model = _resolve_endpoint(api_base, api_key, model)
    model = model or detect_model(api_base, api_key)
    print(f"[host] endpoint={api_base} model={model}", flush=True)

    messages: list[dict] = [
        {"role": "system", "content": SYSTEM_PROMPT},
        {"role": "user", "content": task_text},
    ]
    log_path.parent.mkdir(parents=True, exist_ok=True)
    log_fh = open(log_path, "a", encoding="utf-8")
    t0 = time.time()
    final_content = ""
    recent_sigs: list[str] = []
    read_state: dict[str, dict] = {}
    written: set[str] = set()

    try:
        for rnd in range(1, max_rounds + 1):
            if time.time() - t0 > max_minutes * 60:
                print(f"[host] 达到总时长上限 {max_minutes} 分钟，停止", flush=True)
                break
            try:
                resp = chat_once(api_base, api_key, model, messages, timeout=600)
            except Exception as exc:  # noqa: BLE001
                print(f"[host] 第 {rnd} 轮请求失败: {type(exc).__name__}: {exc}", flush=True)
                time.sleep(3)
                continue
            choice = (resp.get("choices") or [{}])[0]
            msg = choice.get("message") or {}
            tool_calls = msg.get("tool_calls") or []
            finish = choice.get("finish_reason")
            content = msg.get("content") or ""
            log_fh.write(json.dumps(
                {"round": rnd, "finish": finish, "content": content,
                 "reasoning": msg.get("reasoning_content") or "", "tool_calls": tool_calls},
                ensure_ascii=False) + "\n")
            log_fh.flush()

            assistant_msg = {"role": "assistant", "content": content or ""}
            if tool_calls:
                assistant_msg["tool_calls"] = tool_calls
            messages.append(assistant_msg)

            if not tool_calls:
                final_content = content
                print(f"[host] 第 {rnd} 轮：模型结束（finish={finish}）", flush=True)
                break

            names = []
            for call in tool_calls:
                fn = call.get("function") or {}
                name = fn.get("name", "")
                raw_args = fn.get("arguments") or "{}"
                try:
                    args = json.loads(raw_args) if isinstance(raw_args, str) else raw_args
                except Exception:
                    args = {}
                arg_preview = ""
                if name == "run_cmd" or name == "run_test":
                    arg_preview = str(args.get("command") or args.get("path") or "")[:100]
                else:
                    arg_preview = str(args.get("path") or "")[:100]
                names.append(f"{name}({arg_preview})")
                sig = name + "|" + json.dumps(args, ensure_ascii=False, sort_keys=True)
                if len(recent_sigs) >= 2 and recent_sigs[-1] == sig and recent_sigs[-2] == sig:
                    result = ("[host] 你已连续至少 3 次用完全相同的参数调用该工具，重复执行不会得到不同结果。"
                              "请换一种做法（修改代码/命令），或直接汇报当前进展与阻塞点。")
                else:
                    result = _tool_result_content(
                        name, args if isinstance(args, dict) else {}, read_state, written
                    )
                recent_sigs.append(sig)
                messages.append(
                    {"role": "tool", "tool_call_id": call.get("id", ""), "content": result}
                )
            print(f"[host] 第 {rnd} 轮：{len(tool_calls)} 个工具调用 -> " + "; ".join(names), flush=True)
            for call in tool_calls:
                fn = call.get("function") or {}
                if fn.get("name") in ("run_test", "run_cmd"):
                    # 把测试/命令结果摘要打印出来便于盯屏
                    pass
            # 打印最近一次 run_test 结果尾部
            for m in reversed(messages):
                if m.get("role") == "tool" and (m.get("content") or "").startswith("[run_cmd]"):
                    tail = (m.get("content") or "").strip().splitlines()[-8:]
                    print("[host]   " + " | ".join(t.strip() for t in tail if t.strip()), flush=True)
                    break
        else:
            print(f"[host] 达到最大轮数 {max_rounds}，停止", flush=True)
    finally:
        log_fh.write(json.dumps({"final": final_content}, ensure_ascii=False) + "\n")
        log_fh.close()

    print("=" * 60, flush=True)
    print(final_content or "(模型未给出最终文字汇报，见日志)", flush=True)
    return 0 if final_content else 2


def main() -> None:
    ap = argparse.ArgumentParser()
    ap.add_argument("--task", required=True, help="任务说明文件路径（Markdown/text）")
    ap.add_argument("--log", default="", help="对话日志 JSONL 输出路径")
    ap.add_argument("--max-rounds", type=int, default=80)
    ap.add_argument("--max-minutes", type=float, default=25.0)
    ap.add_argument("--api-base", default="")
    ap.add_argument("--api-key", default="")
    ap.add_argument("--model", default="")
    args = ap.parse_args()

    task_path = Path(args.task)
    if not task_path.is_absolute():
        task_path = ROOT / task_path
    task_text = task_path.read_text(encoding="utf-8")
    log_path = Path(args.log) if args.log else ROOT / "tools" / "logs" / (task_path.stem + ".jsonl")
    if not log_path.is_absolute():
        log_path = ROOT / log_path

    code = run(task_text, log_path, args.max_rounds, args.max_minutes,
               args.api_base or None, args.api_key or None, args.model or None)
    sys.exit(code)


if __name__ == "__main__":
    main()
