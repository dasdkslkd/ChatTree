"""运行 MultiAgentBench 官方 MARBLE 对照，模型与裁判均限定 USTC。"""
import argparse
import asyncio
import contextlib
import importlib.util
import json
import logging.handlers
import os
from pathlib import Path
import shutil
import subprocess
import sys
import time


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("mode", choices=["run", "official", "serve"])
    parser.add_argument("--source", type=Path, required=True)
    parser.add_argument("--scenario", choices=["bargaining", "coding"], required=True)
    parser.add_argument("--task", type=int, required=True)
    parser.add_argument("--output", type=Path, required=True)
    parser.add_argument("--python", type=Path)
    parser.add_argument("--condition", choices=["MARBLE", "chattree"], default="MARBLE")
    parser.add_argument("--verify-only", action="store_true")
    args = parser.parse_args()
    args.source = args.source.resolve()
    args.output = args.output.resolve()
    args.output.mkdir(parents=True, exist_ok=True)
    if args.mode == "run":
        from benchmark_ustc import configure
        provider = configure("marble")
        if args.condition == "chattree":
            asyncio.run(native(args, provider))
            return
        environment = dict(os.environ)
        environment.update(OPENAI_API_KEY=provider["api_key"], OPENAI_API_BASE=provider["base_url"],
            OPENAI_BASE_URL=provider["base_url"], PYTHONPATH="", PYTHONUTF8="1", PYTHONIOENCODING="utf-8",
            LITELLM_LOCAL_MODEL_COST_MAP="True", HF_HUB_OFFLINE="1", TRANSFORMERS_OFFLINE="1")
        command = [str(args.python.resolve()), str(Path(__file__).resolve()), "official", "--source", str(args.source),
            "--scenario", args.scenario, "--task", str(args.task), "--output", str(args.output)]
        if args.verify_only:
            command.append("--verify-only")
        subprocess.run(command, env=environment, check=True)
        return

    import yaml
    from marble.configs.config import Config
    from marble.engine.engine import Engine
    model = "openai/deepseek-flash"
    assert os.environ["OPENAI_API_BASE"] == os.environ["OPENAI_BASE_URL"] == "https://api.llm.ustc.edu.cn/v1"
    rows = [json.loads(line) for line in (args.source / f"multiagentbench/{args.scenario}/{args.scenario}_main.jsonl").read_text(encoding="utf-8").splitlines() if line.strip()]
    data = next(row for row in rows if row["task_id"] == args.task)
    spec = importlib.util.spec_from_file_location("marble_data_defaults", args.source / "multiagentbench/jsonl2yaml.py")
    converter = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(converter)
    env_type = "WorldSimulation" if args.scenario == "bargaining" else "Coding"
    data = converter.fill_defaults(data, {"coordinate_mode": "graph", "llm": model,
        "environment": {"type": env_type, "name": env_type, "max_iterations": 5},
        "memory": {"type": "BaseMemory"}, "metrics": {"evaluate_llm": model},
        "output": {"file_path": str(args.output / "official.jsonl")}})
    data["llm"] = model
    data["metrics"]["evaluate_llm"] = model
    for agent in data["agents"]:
        agent["llm"] = model
    workspace = args.output / "marble/workspace"
    workspace.mkdir(parents=True, exist_ok=True)
    (args.output / "logs").mkdir()
    data["environment"]["workspace_dir"] = str(workspace)
    data["output"]["file_path"] = str(args.output / "official.jsonl")
    shutil.copytree(args.source / "marble/evaluator", args.output / "evaluator")
    config_path = args.output / "marble/configs/coding_config/coding_config.yaml"
    config_path.parent.mkdir(parents=True, exist_ok=True)
    config_path.write_text(yaml.safe_dump(data, allow_unicode=True, sort_keys=False), encoding="utf-8", newline="\n")
    (args.output / "case.json").write_text(json.dumps(data, ensure_ascii=False, indent=2) + "\n", encoding="utf-8", newline="\n")
    os.chdir(args.output)
    started = time.perf_counter()
    result = {"condition": "MARBLE", "provider": "ustc", "model": "deepseek-flash", "scenario": args.scenario,
        "task_id": args.task, "local_non_container": True,
        "protocol": "官方框架及数据转换默认值，图式协调、最多5轮；USTC裁判。编程使用官方代码评分器对本题产物单独评分。"}
    try:
        engine = Engine(Config(data))
        grading_errors = logging.handlers.MemoryHandler(capacity=1000)
        grading_errors.setLevel(logging.ERROR)
        engine.evaluator.logger.addHandler(grading_errors)
        assert all(agent.llm == model for agent in engine.agents)
        assert engine.planner.model == model and engine.evaluator.llm == model
        if args.scenario == "coding":
            for action in engine.environment.action_handler_descriptions.values():
                action["function"]["parameters"]["properties"]["model_name"].update(default=model, enum=[model])
        if args.mode == "serve":
            asyncio.run(serve(args, engine, grading_errors))
            return
        if args.verify_only:
            result.update(status="verified", model_requests=0, agents=len(engine.agents), tools=len(engine.environment.action_handler_descriptions))
        else:
            engine.start()
            if args.scenario == "coding":
                code = workspace / "solution.py"
                engine.evaluator.evaluate_code_quality(data["task"]["content"], code.read_text(encoding="utf-8") if code.exists() else "")
                metrics = engine.evaluator.metrics["code_quality"]
                assert metrics, "官方评分器未生成代码评分"
            else:
                metrics = engine.evaluator.metrics["task_evaluation"]
                assert metrics and all(value >= 0 for side in metrics.values() for value in side.values()), "官方裁判返回无效分数"
            assert not grading_errors.buffer, [record.getMessage() for record in grading_errors.buffer]
            result.update(status="completed", metrics=metrics)
    except Exception as exc:
        result.update(status="error", error=repr(exc))
        raise
    finally:
        result["elapsed_seconds"] = time.perf_counter() - started
        filename = "verification.json" if args.verify_only else "result.json"
        if args.mode != "serve":
            (args.output / filename).write_text(json.dumps(result, ensure_ascii=False, indent=2) + "\n", encoding="utf-8", newline="\n")


async def serve(args, engine, grading_errors):
    from mcp.server.lowlevel import Server
    from mcp.server.stdio import stdio_server
    from mcp.types import TextContent, Tool
    server = Server("marble")
    actions = engine.environment.action_handler_descriptions
    routes = {f"{agent.agent_id}__{action}": (agent.agent_id, action) for agent in engine.agents for action in actions}
    roles = [{"name": agent.agent_id, "system_prompt": agent.system_message,
              "tools": ["marble__" + name for name, (role, _) in routes.items() if role == agent.agent_id]} for agent in engine.agents]
    (args.output / "roles.json").write_text(json.dumps(roles, ensure_ascii=False, indent=2) + "\n", encoding="utf-8", newline="\n")
    calls = []

    @server.list_tools()
    async def list_tools():
        return [Tool(name=name, description=actions[action]["function"]["description"],
                     inputSchema=actions[action]["function"]["parameters"]) for name, (_, action) in routes.items()] + [
            Tool(name="benchmark_grade", description="Evaluation control; not model-visible.",
                 inputSchema={"type": "object", "properties": {"answer": {"type": "string"}}, "required": ["answer"]})]

    @server.call_tool()
    async def call_tool(name, arguments):
        with contextlib.redirect_stdout(sys.stderr):
            if name == "benchmark_grade":
                if args.scenario == "bargaining":
                    await asyncio.to_thread(engine.evaluator.evaluate_task_world, engine.task, arguments["answer"])
                    metrics = engine.evaluator.metrics["task_evaluation"]
                    assert metrics and all(value >= 0 for side in metrics.values() for value in side.values())
                else:
                    code = args.output / "marble/workspace/solution.py"
                    await asyncio.to_thread(engine.evaluator.evaluate_code_quality, engine.task,
                                            code.read_text(encoding="utf-8") if code.exists() else "")
                    metrics = engine.evaluator.metrics["code_quality"]
                    assert metrics
                assert not grading_errors.buffer, [record.getMessage() for record in grading_errors.buffer]
                result = {"metrics": metrics, "actions": calls}
                (args.output / "grade.json").write_text(json.dumps(result, ensure_ascii=False, indent=2) + "\n", encoding="utf-8", newline="\n")
            else:
                role, action = routes[name]
                result = await asyncio.to_thread(engine.environment.apply_action, role, action, arguments)
                calls.append({"agent": role, "action": action, "arguments": arguments, "result": result})
                (args.output / "actions.json").write_text(json.dumps(calls, ensure_ascii=False, indent=2) + "\n", encoding="utf-8", newline="\n")
        return [TextContent(type="text", text=json.dumps(result, ensure_ascii=False))]

    async with stdio_server() as (reader, writer):
        await server.run(reader, writer, server.create_initialization_options())


async def native(args, provider):
    from benchmark_ustc import MODEL, make_manager, native_turn, save
    from backend.core.tools.tool_manager import ToolManager
    from backend.core.tools.exposure import ToolExposureContext
    from backend.core.capabilities.types import AgentDefinition
    from backend.tests.test_mock_provider import _register_agent_runtime
    hidden = ["tools", "benchmark_grade", "marble__benchmark_grade"]
    tools = ToolManager({"tools": {"enabled": True, "disabled_tools": hidden,
        "builtin": {"model_visible_tools": ["agent"], "code": {"enabled": True}, "command": {"enabled": False}, "web_search": {"enabled": False}},
        "mcp": {"enabled": True, "servers": {"marble": {"transport": "stdio", "command": str(args.python.resolve()),
            "args": [str(Path(__file__).resolve()), "serve", "--source", str(args.source), "--scenario", args.scenario,
                     "--task", str(args.task), "--output", str(args.output)],
            "env": {"PYTHONPATH": "", "PYTHONUTF8": "1", "PYTHONIOENCODING": "utf-8", "LITELLM_LOCAL_MODEL_COST_MAP": "True",
                "HF_HUB_OFFLINE": "1", "TRANSFORMERS_OFFLINE": "1", "OPENAI_API_KEY": provider["api_key"],
                "OPENAI_API_BASE": provider["base_url"], "OPENAI_BASE_URL": provider["base_url"]},
            "auto_start": True, "heartbeat_enabled": False, "auto_reconnect": False,
            "startup_timeout": 180, "tool_call_timeout": 3600}}}}})
    manager = make_manager(args.output / "runtime", tools)
    try:
        await tools.init()
        assert not tools._mcp_init_errors, tools._mcp_init_errors
        roles = json.loads((args.output / "roles.json").read_text(encoding="utf-8"))
        agents = [AgentDefinition(name=role["name"], description=role["system_prompt"], system_prompt=role["system_prompt"],
            tools=role["tools"], provider_id="ustc", model_id=MODEL, permission_mode="auto_approve",
            timeout_seconds=3600, max_tool_rounds=30) for role in roles]
        _, executor, _ = _register_agent_runtime(manager, agents)
        manager.capability_registry = executor.capability_registry
        child_tools = {role["name"]: tools.get_openai_tools(exposure_context=ToolExposureContext(run_kind="subagent", allowed_tools=tuple(role["tools"]))) for role in roles}
        assert all({t["function"]["name"] for t in child_tools[role["name"]]} == set(role["tools"]) for role in roles)
        save(args.output / "tools.json", child_tools)
        if args.verify_only:
            save(args.output / "verification.json", {"condition": "chattree", "model_requests": 0,
                "roles": len(roles), "child_tools_restricted": True, "control_tools_hidden": True})
            return
        case = json.loads((args.output / "case.json").read_text(encoding="utf-8"))
        workspace = args.output / "marble/workspace"
        conversation = manager.create_conversation(f"marble-{args.scenario}-{args.task}", multi_agent_mode="explicit_request_only",
            workspace={"cwd": str(workspace), "workspace_roots": [str(workspace)]})
        prompt = "请使用已注册的子智能体完成以下多智能体任务。按各自角色分工，串行派发并等待真实结果，最多协调5轮。环境动作交给对应子智能体，你负责协调和最终汇总。\n" + case["task"]["content"] + "\n" + case["task"]["output_format"]
        async with asyncio.timeout(7200):
            trace = await native_turn(manager, conversation, prompt, args.output / "trace.json", max_tool_rounds=50)
        assert trace["runs"] and all(run["status"] == "completed" for run in trace["runs"])
        children = [run for run in trace["runs"] if run["kind"] == "subagent"]
        grade_output = await tools._connection_manager.call_tool("marble__benchmark_grade", {"answer": trace["answer"]})
        save(args.output / "grade-response.json", {"output": grade_output})
        grade = json.loads(grade_output)
        save(args.output / "result.json", {"status": "completed", "condition": "chattree", "scenario": args.scenario,
            "task_id": args.task, "model": MODEL, "provider": "ustc", "local_non_container": True,
            "metrics": grade["metrics"], "subagent_runs": children, "used_subagents": bool(children),
            "elapsed_seconds": trace["elapsed_seconds"], "protocol": "官方环境、角色提示及裁判；ChatTree原生协调，提示最多5轮、50工具轮上限，子运行30工具轮上限。父智能体可见环境工具，是否真实委派单独记录。"})
    except Exception as exc:
        save(args.output / "result.json", {"status": "error", "condition": "chattree", "scenario": args.scenario,
            "task_id": args.task, "error": repr(exc)})
        raise
    finally:
        await tools.close()
        await manager.run_manager.close()


if __name__ == "__main__":
    main()
