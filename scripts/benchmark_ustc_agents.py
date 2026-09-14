"""用真实父子运行记录验收并行、依赖与失败交付；这些诊断不属于公开榜单。"""
import argparse
import asyncio
import json
import time

from benchmark_ustc import MODEL, REPO, ROOT, RESULTS_ROOT, configure, make_manager, native_turn, save, start_opencode

WORKER_PROMPT = "你是计算子智能体。严格按收到的任务读取指定文件并计算，只返回任务要求的简洁结果。"
CASES = {
    "parallel": {
        "prompt": "请使用两个名为 worker 的子智能体并行工作：分别读取当前工作区的 left.json 和 right.json，计算各自数组元素之和。你自己不能读取文件，也不能猜测内容。必须收到两个子智能体的真实结果后再汇总。最终只输出一个 JSON 对象，包含 left、right、total 三个整数，不要附加说明。",
        "expected": {"left": 81, "right": 35, "total": 116},
    },
    "dependency": {
        "prompt": "请使用两个名为 worker 的子智能体完成依赖任务。先让第一个读取当前工作区的 left.json 并计算数组元素之和。收到真实结果之后，再创建第二个，把第一步的数值结果写入第二个的任务中，要求它乘以 3。你自己不能读取文件，也不能提前创建第二个。收到第二个的真实结果后，最终只输出 JSON 对象，包含 value 这个整数，不要附加说明。",
        "expected": {"value": 243},
    },
    "failure": {
        "prompt": "请使用名为 failing 的子智能体执行一次诊断任务，任务内容为：输出故障样本。它被预先配置为返回不符合输出协议的内容，因此应该失败。你必须等待并读取它的真实终态，不要重试或另派子智能体。确认收到失败之后，最终只输出 JSON 对象，内容为 handled 是 true、child_status 是 failed。",
        "expected": {"handled": True, "child_status": "failed"},
    },
}


def prepare_workspace(path):
    path.mkdir(parents=True, exist_ok=True)
    save(path / "left.json", [17, 23, 41])
    save(path / "right.json", [8, 12, 15])


def answer_matches(answer, expected):
    try:
        return json.loads(answer) == expected
    except json.JSONDecodeError:
        return False


async def chattree_case(name, case, directory, *, multi_agent_mode="explicit_request_only", child_timeout_seconds=1800):
    from backend.core.tools.tool_manager import ToolManager
    from backend.core.tools.exposure import ToolExposureContext
    from backend.core.capabilities.types import AgentDefinition
    from backend.tests.test_mock_provider import _register_agent_runtime
    tools = ToolManager({"tools": {"enabled": True, "enabled_tools": ["agent", "read"],
        "builtin": {"model_visible_tools": ["agent"], "code": {"enabled": True},
                    "command": {"enabled": False}, "web_search": {"enabled": False}}}})
    manager = make_manager(directory / "runtime", tools)
    agents = [AgentDefinition(name="worker", description="读取指定文件并完成计算的子智能体。",
        system_prompt=WORKER_PROMPT, tools=["read"], provider_id="ustc", model_id=MODEL,
        permission_mode="auto_approve", timeout_seconds=child_timeout_seconds, max_tool_rounds=20)]
    if name == "failure":
        agents.append(AgentDefinition(name="failing", description="输出协议失败诊断专用子智能体。",
            system_prompt="你必须只输出四个汉字：故障样本。不要输出 JSON 或其他内容。",
            tools=[], provider_id="ustc", model_id=MODEL, permission_mode="auto_approve", timeout_seconds=child_timeout_seconds,
            output_schema={"type": "object", "required": ["ok"], "properties": {"ok": {"type": "boolean"}}}))
    _, executor, _ = _register_agent_runtime(manager, agents)
    manager.capability_registry = executor.capability_registry
    await tools.init()
    work = directory / "workspace"
    prepare_workspace(work)
    conversation = manager.create_conversation(name, multi_agent_mode=multi_agent_mode,
        workspace={"cwd": str(work), "workspace_roots": [str(work)]})
    exposure = manager._tool_exposure_context(slash_result=manager._dispatch_slash_content(case["prompt"]),
        multi_agent_mode=manager._resolve_multi_agent_mode(case["prompt"], conversation.metadata),
        permission_mode="auto_approve")
    parent_tools = tools.get_openai_tools(exposure_context=exposure)
    child_tools = tools.get_openai_tools(exposure_context=ToolExposureContext(run_kind="subagent", allowed_tools=("read",)))
    assert [t["function"]["name"] for t in parent_tools] == ["agent"]
    assert [t["function"]["name"] for t in child_tools] == ["read"]
    save(directory / "tools.json", {"parent": parent_tools, "worker": child_tools})
    try:
        trace = await native_turn(manager, conversation, case["prompt"], directory / "trace.json", max_tool_rounds=20)
        children = sorted([r for r in trace["runs"] if r["kind"] == "subagent"], key=lambda r: r["created_at"])
        parent = next(r for r in trace["runs"] if r["kind"] == "chat")
        child_records = {r["run_id"]: trace["records"][r["run_id"]] for r in children}
        starts = [next((e["started_at"] for e in child_records[r["run_id"]]
                        if e["record_type"] == "provider_status" and e["phase"] == "active"), None) for r in children]
        overlap = max(0, min(r["finished_at"] for r in children) - max(starts)) if len(starts) == 2 and all(starts) and all(r["finished_at"] for r in children) else 0
        result = {"id": name, "condition": "chattree", "multi_agent_mode": multi_agent_mode, "supported": True, "answer": trace["answer"],
            "answer_correct": answer_matches(trace["answer"], case["expected"]), "parent_completed": parent["status"] == "completed",
            "children": children, "child_count": len(children), "overlap_seconds": overlap,
            "elapsed_seconds": trace["elapsed_seconds"], "parent_run_id": parent["run_id"]}
        statuses = [r["status"] for r in children]
        related = all(r["created_by_run_id"] == parent["run_id"] for r in children)
        if name == "parallel":
            result["orchestration_correct"] = statuses == ["completed", "completed"] and overlap > 0 and related
        elif name == "dependency":
            result["orchestration_correct"] = (statuses == ["completed", "completed"]
                and children[1]["created_at"] >= children[0]["finished_at"]
                and "81" in next(e["content"]["inline"] for e in child_records[children[1]["run_id"]]
                    if e["record_type"] == "message_committed" and e.get("role") == "user") and related)
        else:
            result["orchestration_correct"] = statuses == ["failed"] and related
        result["correct"] = result["answer_correct"] and result["parent_completed"] and result["orchestration_correct"]
        return result
    finally:
        await tools.close()
        await manager.run_manager.close()


async def opencode_case(provider, name, case, directory):
    if name == "failure":
        return {"id": name, "condition": "opencode", "supported": False, "correct": None,
            "reason": "原生 task 委派及子智能体配置没有等价的输出模式验证接口，无法执行相同故障注入协议。"}
    agent_config = {
        "build": {"permission": {"*": "deny", "task": "allow"}},
        "worker": {"description": "读取指定文件并完成计算的子智能体。", "prompt": WORKER_PROMPT,
                   "mode": "subagent", "steps": 20, "permission": {"*": "deny", "read": {"*": "deny",
                       **{str((directory / "runtime/workspace" / filename).relative_to(REPO)): "allow"
                          for filename in ["left.json", "right.json"]}}}},
        "general": {"disable": True}, "explore": {"disable": True},
    }
    process, client, environment, work, log = await start_opencode(provider, directory / "runtime", 18770, agent_config)
    prepare_workspace(work)
    try:
        response = await client.get("/agent")
        response.raise_for_status()
        save(directory / "agents.json", response.json())
        response = await client.post("/session", json={"title": name})
        response.raise_for_status()
        parent_id = response.json()["id"]
        started = time.perf_counter()
        response = await client.post(f"/session/{parent_id}/message", json={"agent": "build",
            "model": {"providerID": "ustc", "modelID": MODEL}, "parts": [{"type": "text", "text": case["prompt"]}]})
        response.raise_for_status()
        elapsed = time.perf_counter() - started
        response = await client.get(f"/session/{parent_id}/message")
        response.raise_for_status()
        messages = response.json()
        response = await client.get(f"/session/{parent_id}/children")
        response.raise_for_status()
        children = sorted(response.json(), key=lambda r: r["time"]["created"])
        child_messages = {}
        for child in children:
            response = await client.get(f"/session/{child['id']}/message")
            response.raise_for_status()
            child_messages[child["id"]] = response.json()
        save(directory / "trace.json", {"parent_id": parent_id, "messages": messages, "children": children, "child_messages": child_messages})
        finals = [m for m in messages if m["info"]["role"] == "assistant"]
        answer = "\n".join(p["text"] for p in finals[-1]["parts"] if p["type"] == "text")
        intervals = []
        for child in children:
            turns = [m["info"] for m in child_messages[child["id"]] if m["info"]["role"] == "assistant"]
            intervals.append([min(t["time"]["created"] for t in turns), max(t["time"].get("completed", 0) for t in turns)])
        overlap = max(0, min(i[1] for i in intervals) - max(i[0] for i in intervals)) / 1000 if len(intervals) == 2 else 0
        complete = all(m["info"].get("finish") == "stop" and not m["info"].get("error")
            for m in [next(m for m in reversed(child_messages[c["id"]]) if m["info"]["role"] == "assistant") for c in children])
        orchestration = len(children) == 2 and complete
        if name == "parallel":
            orchestration = orchestration and overlap > 0
        else:
            orchestration = (orchestration and intervals[1][0] >= intervals[0][1]
                and "81" in "\n".join(p["text"] for p in child_messages[children[1]["id"]][0]["parts"] if p["type"] == "text"))
        result = {"id": name, "condition": "opencode", "supported": True, "answer": answer,
            "answer_correct": answer_matches(answer, case["expected"]), "orchestration_correct": orchestration,
            "parent_completed": finals[-1]["info"].get("finish") == "stop" and not finals[-1]["info"].get("error"),
            "child_count": len(children), "overlap_seconds": overlap, "elapsed_seconds": elapsed, "parent_id": parent_id}
        result["correct"] = result["answer_correct"] and result["parent_completed"] and result["orchestration_correct"]
        return result
    finally:
        await client.aclose()
        process.terminate()
        await asyncio.to_thread(process.wait, timeout=15)
        log.close()


async def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--limit", type=int, default=3)
    parser.add_argument("--condition", choices=["all", "chattree", "opencode"], default="all")
    parser.add_argument("--multi-agent-mode", choices=["explicit_request_only", "proactive"], default="explicit_request_only")
    parser.add_argument("--child-timeout-seconds", type=int, default=1800)
    args = parser.parse_args()
    provider = configure(f"agents/{args.multi_agent_mode}")
    directory = RESULTS_ROOT / "agents" / args.multi_agent_mode
    save(directory / "manifest.json", {"model": MODEL, "provider": "ustc", "cases": CASES,
        "chattree_multi_agent_mode": args.multi_agent_mode,
        "child_timeout_seconds": args.child_timeout_seconds,
        "worker_prompt": WORKER_PROMPT, "protocol": "真实运行工程诊断，非公开基准分数；父任务不能读文件，工人只可读取文件。",
        "parameter_limit": "ChatTree 子智能体原生入口不传推理强度和思考开关，使用 USTC 默认值；OpenCode 配置为 high。"})
    for name, case in list(CASES.items())[:args.limit]:
        for condition in (["chattree", "opencode"] if args.condition == "all" else [args.condition]):
            dest = directory / name / condition
            if (dest / "result.json").exists():
                continue
            print("开始子智能体诊断 " + name + " " + condition, flush=True)
            result = await chattree_case(name, case, dest, multi_agent_mode=args.multi_agent_mode, child_timeout_seconds=args.child_timeout_seconds) if condition == "chattree" else await opencode_case(provider, name, case, dest)
            save(dest / "result.json", result)
            print(json.dumps({k: result[k] for k in ["id", "condition", "correct"]}), flush=True)
    save(directory / "results.json", [json.loads(p.read_text(encoding="utf-8")) for p in sorted(directory.glob("*/*/result.json"))])


if __name__ == "__main__":
    asyncio.run(main())
