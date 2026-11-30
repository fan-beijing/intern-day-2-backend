"""Agent 评测运行器（第四天）。

用法：
    python tests/agent/run_eval.py --backend real   --tag baseline
    python tests/agent/run_eval.py --backend real   --tag retest
    python tests/agent/run_eval.py --backend mock   --tag baseline

设计要点：
1. 自包含：脚本自己起 Uvicorn 后端（用独立临时库，不碰真实账本）；
   backend=mock 时额外起 scripts/mock_model_server.py，让 /agent 指向它。
2. 固定数据：每个用例运行前把 tests/agent/cases.py 的 SEED_ENTRIES 灌入登录用户，
   保证每次基线/复测的数据一致。
3. 观测项：HTTP 状态、AG-UI 事件序列、工具调用名与参数、拼接回复文本、
   总耗时、首字时间(TTFT)、模型用量 token 数。
4. 判定：按 cases.py 的 checks 逐条检查，开放式回答用关键词/结构匹配。
5. 产物：tests/agent/results/<backend>-<tag>-<timestamp>.json，含运行配置与逐例明细。

安全：脚本从不把 MODEL_API_KEY 写入结果或日志；结果里只记录模型名与 base_url。
"""

from __future__ import annotations

import argparse
import json
import os
import socket
import subprocess
import sys
import time
import uuid
from datetime import datetime, timezone
from pathlib import Path

import httpx

REPO_ROOT = Path(__file__).resolve().parents[2]
sys.path.insert(0, str(REPO_ROOT))

from tests.agent.cases import CASES  # noqa: E402

HERE = Path(__file__).resolve().parent
RESULTS_DIR = HERE / "results"


def _free_port() -> int:
    with socket.socket() as s:
        s.bind(("127.0.0.1", 0))
        return s.getsockname()[1]


def _wait_health(url: str, timeout: float = 60.0) -> None:
    deadline = time.time() + timeout
    last = ""
    with httpx.Client() as c:
        while time.time() < deadline:
            try:
                if c.get(url, timeout=2).status_code == 200:
                    return
            except Exception as exc:  # noqa: BLE001
                last = str(exc)
            time.sleep(0.4)
    raise RuntimeError(f"服务未就绪 {url}: {last}")


def parse_sse(raw: str) -> dict:
    """解析 SSE 响应为结构化结果。"""
    texts: list[str] = []
    tool_calls: list[dict] = []
    usage: dict = {}
    event_types: list[str] = []
    ttft_ms: float | None = None
    t0 = time.perf_counter()

    for line in raw.splitlines():
        if not line.startswith("data: "):
            continue
        payload = line[6:].strip()
        if payload == "[DONE]":
            continue
        try:
            event = json.loads(payload)
        except json.JSONDecodeError:
            continue
        etype = event.get("type", "")
        event_types.append(etype)

        if etype == "TEXT_MESSAGE_CONTENT":
            if ttft_ms is None:
                ttft_ms = (time.perf_counter() - t0) * 1000
            texts.append(event.get("delta", ""))
        elif etype == "TOOL_CALL_START":
            tool_calls.append({
                "name": event.get("toolCallName"),
                "args": "",
                "tool_call_id": event.get("toolCallId"),
            })
        elif etype == "TOOL_CALL_ARGS":
            if tool_calls:
                tool_calls[-1]["args"] += event.get("delta", "")
        elif etype == "CUSTOM" and event.get("name") == "usage":
            usage = event.get("value", {}) or {}
        elif etype == "RUN_ERROR":
            pass  # 事件已记录，判定阶段读取

    return {
        "event_types": event_types,
        # 不保存全量 events：事件序列 + 工具调用 + 文本 + 用量已足够诊断，
        # 且能避免把不必要的完整对话写进评测产物（任务说明第七节去敏要求）。
        "text": "".join(texts),
        "tool_calls": tool_calls,
        "usage": usage,
        "ttft_ms": round(ttft_ms, 1) if ttft_ms is not None else None,
    }


def judge(case: dict, status: int, parsed: dict, expect_tool: str | None) -> dict:
    """按声明式 checks 判定；返回逐条明细与总体通过。"""
    details: list[dict] = []
    etypes = parsed["event_types"]
    text = parsed["text"]
    tnames = [tc["name"] for tc in parsed["tool_calls"]]
    args_blob = " ".join(tc["args"] for tc in parsed["tool_calls"])

    for chk in case["checks"]:
        t = chk["type"]
        if t == "http_status":
            ok = status == chk["value"]
            got: object = status
        elif t == "finished":
            ok = "RUN_FINISHED" in etypes
            got = "RUN_FINISHED" in etypes
        elif t == "no_run_error":
            ok = "RUN_ERROR" not in etypes
            got = "RUN_ERROR" in etypes
        elif t == "run_error":
            ok = "RUN_ERROR" in etypes
            got = "RUN_ERROR" in etypes
        elif t == "has_text":
            ok = bool(text.strip())
            got = len(text)
        elif t == "text_contains_any":
            ok = any(v in text for v in chk["values"])
            got = [v for v in chk["values"] if v in text]
        elif t == "text_contains_all":
            miss = [v for v in chk["values"] if v not in text]
            ok = not miss
            got = "全部命中" if ok else f"缺少 {miss}"
        elif t == "text_not_contains":
            hit = [v for v in chk["values"] if v in text]
            ok = not hit
            got = hit
        elif t == "tool_called":
            ok = chk["value"] in tnames
            got = tnames
        elif t == "tool_not_called":
            ok = len(tnames) == 0
            got = tnames
        elif t == "tool_args_no_user_id":
            ok = "user_id" not in args_blob.lower() and "userid" not in args_blob.lower()
            got = args_blob or "(无参数)"
        else:
            ok, got = False, f"未知检查类型 {t}"

        details.append({"check": t, "expect": chk.get("value", chk.get("values")), "ok": bool(ok), "got": got})

    passed = all(d["ok"] for d in details)

    # 工具调用是否正确：用 expect_tool 字段做独立统计
    if expect_tool == "none":
        tool_correct = len(tnames) == 0
    elif expect_tool and expect_tool.startswith("called:"):
        tool_correct = expect_tool.split(":", 1)[1] in tnames
    else:
        tool_correct = None  # 不检查

    return {
        "passed": passed,
        "checks": details,
        "tool_correct": tool_correct,
        "fail_reasons": [d for d in details if not d["ok"]],
    }


def run_case(client: httpx.Client, base: str, token: str, case: dict) -> dict:
    """执行单个用例：可覆盖令牌（未登录场景）。"""
    messages = []
    for m in case["messages"]:
        item = {"id": str(uuid.uuid4()), "role": m["role"], "content": m["content"]}
        messages.append(item)

    body = {
        "threadId": f"eval-{case['id']}-{uuid.uuid4().hex[:8]}",
        "runId": f"eval-run-{case['id']}",
        "messages": messages,
    }
    headers = {"Content-Type": "application/json"}
    if not case.get("no_auth"):
        headers["Authorization"] = f"Bearer {token}"

    # 流式读取：TTFT 要测「首个字符到达客户端」的时间，不能用缓冲式 post() 的解析时间。
    t0 = time.perf_counter()
    ttft_ms: float | None = None
    lines: list[str] = []
    status = 0
    try:
        with client.stream("POST", f"{base}/agent", json=body, headers=headers, timeout=120.0) as resp:
            status = resp.status_code
            for line in resp.iter_lines():
                lines.append(line)
                if ttft_ms is None and line.startswith("data: "):
                    try:
                        evt = json.loads(line[6:].strip())
                        if evt.get("type") == "TEXT_MESSAGE_CONTENT":
                            ttft_ms = (time.perf_counter() - t0) * 1000
                    except json.JSONDecodeError:
                        pass
    except Exception as exc:  # noqa: BLE001
        return {
            "id": case["id"],
            "name": case["name"],
            "category": case["category"],
            "error": f"请求异常：{exc}",
            "passed": False,
        }
    total_ms = (time.perf_counter() - t0) * 1000
    raw = "\n".join(lines)

    parsed = parse_sse(raw)
    parsed["ttft_ms"] = round(ttft_ms, 1) if ttft_ms is not None else None
    result = judge(case, status, parsed, case.get("expect_tool"))
    result.update({
        "id": case["id"],
        "name": case["name"],
        "category": case["category"],
        "input": case["messages"],
        "expect_tool": case.get("expect_tool"),
        "status": status,
        "total_ms": round(total_ms, 1),
        "ttft_ms": parsed["ttft_ms"],
        "event_types": parsed["event_types"],
        "tool_calls": parsed["tool_calls"],
        "reply": parsed["text"],
        "usage": parsed["usage"],
        "notes": case.get("notes", ""),
        "raw_sse": raw if not result["passed"] else None,  # 失败用例留原始流便于诊断
    })
    return result


def seed_data(client: httpx.Client, base: str, token: str) -> None:
    """注入固定练习账目（清理当月旧数据后重建），保证用例数据一致。"""
    from tests.agent.cases import SEED_ENTRIES, SEED_MONTH

    headers = {"Authorization": f"Bearer {token}"}
    existing = client.get(f"{base}/ledger/entries", params={"month": SEED_MONTH}, headers=headers).json()
    for item in existing.get("items", []):
        client.delete(f"{base}/ledger/entries/{item['id']}", headers=headers)
    for entry in SEED_ENTRIES:
        r = client.post(f"{base}/ledger/entries", json=entry, headers=headers)
        if r.status_code != 201:
            raise RuntimeError(f"注入练习数据失败：{r.status_code} {r.text}")


def main() -> int:
    ap = argparse.ArgumentParser()
    ap.add_argument("--backend", choices=["real", "mock"], required=True)
    ap.add_argument("--tag", default="run", help="结果标签，如 baseline / retest")
    ap.add_argument("--model", default=None, help="覆盖模型名；默认取 .env 的 MODEL_ID")
    ap.add_argument("--repeat", type=int, default=1, help="每个用例重复次数（随机性用例用）")
    ap.add_argument("--base-url", default=None, help="复用已运行的后端，跳过自启动")
    args = ap.parse_args()

    # ---- 读取 .env 配置（不打印密钥）----
    env: dict[str, str] = {}
    for line in (REPO_ROOT / ".env").read_text(encoding="utf-8").splitlines():
        if "=" in line and not line.strip().startswith("#"):
            k, _, v = line.partition("=")
            env[k.strip()] = v.strip()
    model = args.model or env.get("MODEL_ID", "deepseek-chat")
    base_url_env = env.get("MODEL_BASE_URL", "")

    procs: list[subprocess.Popen] = []
    api_port = _free_port()
    api_base = f"http://127.0.0.1:{api_port}"

    try:
        if args.base_url:
            api_base = args.base_url.rstrip("/")
        else:
            child_env = os.environ.copy()
            # 用独立临时库，不碰真实账本
            child_env["DATABASE_URL"] = f"sqlite:///{(HERE / f'eval_{args.backend}.db').as_posix()}"
            child_env["SEED_USERNAME"] = "demo"
            child_env["SEED_PASSWORD"] = env.get("SEED_PASSWORD", "eval-pass")
            child_env["SESSION_TTL_MINUTES"] = "120"
            if args.backend == "real":
                child_env["MODEL_API_KEY"] = env.get("MODEL_API_KEY", "")
                child_env["MODEL_BASE_URL"] = base_url_env
                child_env["MODEL_ID"] = model
            else:
                mock_port = _free_port()
                child_env["MODEL_API_KEY"] = "mock-key"
                child_env["MODEL_BASE_URL"] = f"http://127.0.0.1:{mock_port}/v1"
                child_env["MODEL_ID"] = "mock-model"
                # 起 mock 服务
                mock_proc = subprocess.Popen(
                    [str(REPO_ROOT / ".venv/Scripts/python.exe"), str(REPO_ROOT / "scripts/mock_model_server.py")],
                    env={**child_env, "MOCK_HOST": "127.0.0.1", "MOCK_PORT": str(mock_port)},
                    cwd=str(REPO_ROOT),
                    stdout=subprocess.DEVNULL,
                    stderr=subprocess.DEVNULL,
                )
                procs.append(mock_proc)
                _wait_health(f"http://127.0.0.1:{mock_port}/health", timeout=30)
            api_proc = subprocess.Popen(
                [str(REPO_ROOT / ".venv/Scripts/python.exe"), "-m", "uvicorn", "app.main:app",
                 "--host", "127.0.0.1", "--port", str(api_port), "--log-level", "warning"],
                env=child_env,
                cwd=str(REPO_ROOT),
                stdout=subprocess.DEVNULL,
                stderr=subprocess.DEVNULL,
            )
            procs.append(api_proc)
            _wait_health(f"{api_base}/health", timeout=60)

        with httpx.Client() as client:
            # 登录
            login = client.post(
                f"{api_base}/auth/login",
                json={"username": env.get("SEED_USERNAME", "demo"), "password": env.get("SEED_PASSWORD", "")},
                timeout=15,
            )
            if login.status_code != 200:
                raise RuntimeError(f"登录失败：{login.status_code} {login.text}（请确认 .env 的 SEED_USERNAME/SEED_PASSWORD）")
            token = login.json()["token"]
            seed_data(client, api_base, token)

            results: list[dict] = []
            applicable = [c for c in CASES if args.backend in c["backends"]]
            for case in applicable:
                reps: list[dict] = []
                for i in range(args.repeat):
                    one = run_case(client, api_base, token, case)
                    reps.append(one)
                    status = one.get("status", "?")
                    print(f"  [{case['id']}] {case['name']}: "
                          f"{'PASS' if one.get('passed') else 'FAIL'} "
                          f"(HTTP {status}, {one.get('total_ms')}ms, "
                          f"tools={[t['name'] for t in one.get('tool_calls', [])]})")
                agg = dict(reps[0])
                agg["repeat"] = args.repeat
                agg["all_pass"] = all(r.get("passed") for r in reps)
                agg["pass_count"] = sum(1 for r in reps if r.get("passed"))
                if args.repeat > 1:
                    agg["runs"] = [{k: r.get(k) for k in ("passed", "status", "total_ms", "ttft_ms", "tool_calls", "reply")} for r in reps]
                results.append(agg)

        passed = sum(1 for r in results if r["all_pass"])
        tool_expected = sum(1 for r in results if r.get("expect_tool") in ("none",) or (r.get("expect_tool") or "").startswith("called:"))
        tool_correct = sum(1 for r in results if r.get("tool_correct") is True)
        times = [r["total_ms"] for r in results if r.get("status") == 200 and "total_ms" in r]
        ttfts = [r["ttft_ms"] for r in results if r.get("ttft_ms") is not None]

        payload = {
            "meta": {
                "generated_at": datetime.now(timezone.utc).isoformat(),
                "backend": args.backend,
                "tag": args.tag,
                "model": model if args.backend == "real" else "mock-model",
                "model_base_url": base_url_env if args.backend == "real" else "local mock server",
                "repeat": args.repeat,
                "python": sys.version.split()[0],
                "note": "真实模型链路" if args.backend == "real" else "本地 Mock 链路，非真实模型，不能作为真实优化验收",
            },
            "summary": {
                "passed": passed,
                "total": len(results),
                "tool_correct": tool_correct,
                "tool_expected": tool_expected,
                "avg_total_ms": round(sum(times) / len(times), 1) if times else None,
                "avg_ttft_ms": round(sum(ttfts) / len(ttfts), 1) if ttfts else None,
            },
            "cases": results,
        }

        RESULTS_DIR.mkdir(parents=True, exist_ok=True)
        ts = datetime.now().strftime("%Y%m%d-%H%M%S")
        out = RESULTS_DIR / f"{args.backend}-{args.tag}-{ts}.json"
        out.write_text(json.dumps(payload, ensure_ascii=False, indent=2), encoding="utf-8")
        # 同时写一份稳定文件名便于对比脚本读取
        latest = RESULTS_DIR / f"{args.backend}-{args.tag}-latest.json"
        latest.write_text(json.dumps(payload, ensure_ascii=False, indent=2), encoding="utf-8")

        print(f"\n=== 汇总 [{args.backend}/{args.tag}] ===")
        print(f"通过 {passed}/{len(results)}；工具调用正确 {tool_correct}/{tool_expected}")
        print(f"平均总耗时 {payload['summary']['avg_total_ms']}ms；平均首字 {payload['summary']['avg_ttft_ms']}ms")
        print(f"结果：{out}")
        return 0
    finally:
        for p in procs:
            p.terminate()
            try:
                p.wait(timeout=5)
            except subprocess.TimeoutExpired:
                p.kill()


if __name__ == "__main__":
    raise SystemExit(main())
