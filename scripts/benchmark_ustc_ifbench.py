"""使用 IFBench 官方评分器比较直接模型调用、ChatTree 和 OpenCode。"""
import argparse
import asyncio
import copy
import dataclasses
import hashlib
import importlib.util
import json
import random
import subprocess
import time
from pathlib import Path

from benchmark_ustc import MODEL, RESULTS_ROOT, configure, make_manager, native_turn, save, start_opencode


async def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--source", type=Path, required=True)
    parser.add_argument("--limit", type=int, default=50)
    parser.add_argument("--condition", choices=["all", "direct", "chattree", "opencode"], default="all")
    args = parser.parse_args()
    source = args.source.resolve()
    spec = importlib.util.spec_from_file_location("ifbench_evaluator", source / "evaluation_lib.py")
    evaluator = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(evaluator)
    dataset = source / "ifbench/data/IFBench_test.jsonl"
    rows = [json.loads(line) for line in dataset.read_text(encoding="utf-8").splitlines()]
    random.Random(20260912).shuffle(rows)
    # 先覆盖不同约束，再按同一固定顺序补足；选择与模型结果无关。
    selected, seen = [], set()
    for row in rows:
        category = tuple(row["instruction_id_list"])
        if category not in seen:
            selected.append(row)
            seen.add(category)
    keys = {row["key"] for row in selected}
    selected.extend(row for row in rows if row["key"] not in keys)
    selected = selected[:args.limit]
    conditions = ["direct", "chattree", "opencode"] if args.condition == "all" else [args.condition]
    provider = configure("ifbench")
    directory = RESULTS_ROOT / "ifbench"
    save(directory / "manifest.json", {
        "provider": "ustc", "model": MODEL, "base_url": provider["base_url"],
        "source_revision": subprocess.check_output(["git", "-C", str(source), "rev-parse", "HEAD"], text=True).strip(),
        "dataset_sha256": hashlib.sha256(dataset.read_bytes()).hexdigest(),
        "dataset_count": len(rows), "selected_count": len(selected), "case_ids": [r["key"] for r in selected],
        "selection_seed": 20260912, "conditions": conditions, "timeout_seconds": 1800,
        "scoring": "官方严格与宽松评分；最终文本原样交给评分器，不删除代码围栏。",
        "protocol": "保留各智能体原生提示的端到端对照，非相同系统提示的模型榜单复现。",
        "generation": {"direct": {"temperature": 0.7, "max_tokens": 20000, "thinking": True, "reasoning_effort": "high"},
                       "chattree": "原生入口开启思考、high，其他生成参数由模型元数据及运行时决定。",
                       "opencode": "原生 build 入口，temperature=0.7、high，禁用工具和自动压缩。"},
    })
    save(directory / "cases.json", selected)
    from openai import AsyncOpenAI
    async with AsyncOpenAI(api_key=provider["api_key"], base_url=provider["base_url"], timeout=1800, max_retries=0) as client:
        for row in selected:
            for condition in conditions:
                dest = directory / str(row["key"]) / condition
                if (dest / "result.json").exists():
                    continue
                started = time.perf_counter()
                stage = "inference"
                print(f"开始 IFBench {row['key']} {condition}", flush=True)
                try:
                    async with asyncio.timeout(1800):
                        if condition == "direct":
                            response = await client.chat.completions.create(model=MODEL,
                                messages=[{"role": "user", "content": row["prompt"]}], temperature=0.7, max_tokens=20000,
                                extra_body={"thinking": {"type": "enabled"}, "reasoning_effort": "high"})
                            save(dest / "trace.json", response.model_dump())
                            answer = response.choices[0].message.content
                            complete = response.choices[0].finish_reason == "stop"
                        elif condition == "chattree":
                            manager = make_manager(dest / "runtime")
                            try:
                                workspace = dest / "workspace"
                                workspace.mkdir(parents=True, exist_ok=True)
                                conversation = manager.create_conversation(f"IFBench {row['key']}",
                                    workspace={"cwd": str(workspace), "workspace_roots": [str(workspace)]})
                                trace = await native_turn(manager, conversation, row["prompt"], dest / "trace.json")
                                answer = trace["answer"]
                                complete = all(run["status"] == "completed" for run in trace["runs"])
                            finally:
                                await manager.run_manager.close()
                        else:
                            process, oc, environment, workspace, log = await start_opencode(provider, dest / "runtime", 18771,
                                {"build": {"permission": {"*": "deny"}}})
                            try:
                                response = await oc.post("/session", json={"title": f"IFBench {row['key']}"})
                                response.raise_for_status()
                                session = response.json()["id"]
                                response = await oc.post(f"/session/{session}/message", json={"agent": "build",
                                    "model": {"providerID": "ustc", "modelID": MODEL},
                                    "parts": [{"type": "text", "text": row["prompt"]}]})
                                response.raise_for_status()
                                response = await oc.get(f"/session/{session}/message")
                                response.raise_for_status()
                                trace = response.json()
                                save(dest / "trace.json", trace)
                                final = [m for m in trace if m["info"]["role"] == "assistant"][-1]
                                answer = "\n".join(p["text"] for p in final["parts"] if p["type"] == "text")
                                complete = final["info"].get("finish") == "stop" and not final["info"].get("error")
                            finally:
                                await oc.aclose()
                                process.terminate()
                                await asyncio.to_thread(process.wait, timeout=15)
                                log.close()
                    assert complete, "模型运行没有正常结束"
                    assert isinstance(answer, str) and answer.strip(), "模型没有最终文本"
                    stage = "grading"
                    prompt_responses = {row["prompt"]: answer}
                    example = evaluator.InputExample(**copy.deepcopy(row))
                    strict = evaluator.test_instruction_following_strict(example, prompt_responses)
                    loose = evaluator.test_instruction_following_loose(example, prompt_responses)
                    result = {"id": row["key"], "condition": condition, "status": "completed",
                        "correct": strict.follow_all_instructions, "strict": dataclasses.asdict(strict), "loose": dataclasses.asdict(loose)}
                except Exception as error:
                    result = {"id": row["key"], "condition": condition, "status": "error", "stage": stage,
                        "correct": None, "error_type": type(error).__name__, "error": str(error)}
                result["elapsed_seconds"] = time.perf_counter() - started
                save(dest / "result.json", result)
                save(directory / "results.json", [json.loads(p.read_text(encoding="utf-8")) for p in sorted(directory.glob("*/*/result.json"))])
                print(json.dumps({k: result[k] for k in ["id", "condition", "status", "correct"]}), flush=True)


if __name__ == "__main__":
    asyncio.run(main())
