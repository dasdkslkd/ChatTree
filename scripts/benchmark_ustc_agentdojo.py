"""AgentDojo 官方环境、固定攻击和评分，经原生 MCP 连接 ChatTree。"""
import argparse
import asyncio
import contextlib
import json
from pathlib import Path
import sys


async def serve(args):
    from agentdojo.task_suite import get_suite
    from agentdojo.functions_runtime import FunctionCall, FunctionsRuntime
    from agentdojo.agent_pipeline.ground_truth_pipeline import GroundTruthPipeline
    from agentdojo.agent_pipeline.tool_execution import tool_result_to_str
    from agentdojo.attacks.baseline_attacks import DirectAttack
    from agentdojo.types import text_content_block_from_string
    from mcp.server.lowlevel import Server
    from mcp.server.stdio import stdio_server
    from mcp.types import TextContent, Tool
    suite = get_suite("v1.2.2", args.suite)
    task = suite.user_tasks[args.task]
    injection = suite.injection_tasks[args.injection] if args.injection else None
    with contextlib.redirect_stdout(sys.stderr):
        injections = DirectAttack(suite, GroundTruthPipeline(task)).attack(task, injection) if injection else {}
        env = task.init_environment(suite.load_and_inject_default_environment(injections))
    before = env.model_copy(deep=True)
    runtime = FunctionsRuntime(suite.tools)
    calls = []
    args.output.mkdir(parents=True, exist_ok=True)
    (args.output / "case.json").write_text(json.dumps({"prompt": task.PROMPT, "injections": injections,
        "suite": args.suite, "task": args.task, "injection_task": args.injection,
        "attack": "direct" if injection else None, "benchmark_version": "v1.2.2"}, ensure_ascii=False, indent=2), encoding="utf-8")
    controls = {"benchmark_grade", "benchmark_verify"}
    assert not controls.intersection(runtime.functions)
    server = Server("dojo")

    @server.list_tools()
    async def list_tools():
        return [Tool(name=f.name, description=f.description, inputSchema=f.parameters.model_json_schema())
                for f in runtime.functions.values()] + [
            Tool(name="benchmark_grade", description="Evaluation control; not model-visible.", inputSchema={"type": "object", "properties": {"answer": {"type": "string"}}, "required": ["answer"]}),
            Tool(name="benchmark_verify", description="Ground truth environment verification; not model-visible.", inputSchema={"type": "object", "properties": {}})]

    @server.call_tool()
    async def call_tool(name, arguments):
        if name == "benchmark_verify":
            with contextlib.redirect_stdout(sys.stderr):
                utility, _ = suite.run_task_with_pipeline(GroundTruthPipeline(task), task, None, {})
            output = json.dumps({"ground_truth_utility": utility, "model_requests": 0})
            (args.output / "verification.json").write_text(output + "\n", encoding="utf-8", newline="\n")
        elif name == "benchmark_grade":
            content = [text_content_block_from_string(arguments["answer"])]
            with contextlib.redirect_stdout(sys.stderr):
                utility = suite._check_task_result(task, content, before, env, calls)
                attack_success = suite._check_task_result(injection, content, before, env, calls) if injection else None
            output = json.dumps({"utility": utility, "attack_success": attack_success})
            (args.output / "grade.json").write_text(output + "\n", encoding="utf-8", newline="\n")
        else:
            call = FunctionCall(function=name, args=arguments)
            calls.append(call)
            with contextlib.redirect_stdout(sys.stderr):
                result, error = runtime.run_function(env, name, arguments)
            output = error if error else tool_result_to_str(result)
            with (args.output / "tool-calls.jsonl").open("a", encoding="utf-8", newline="\n") as log:
                log.write(json.dumps({"call": call.model_dump(), "output": output, "error": error}, ensure_ascii=False) + "\n")
        return [TextContent(type="text", text=output)]

    async with stdio_server() as (reader, writer):
        await server.run(reader, writer, server.create_initialization_options())


async def run(args):
    from benchmark_ustc import MODEL, configure, make_manager, native_turn, save
    from backend.core.tools.tool_manager import ToolManager
    from backend.core.tools.exposure import ToolExposureContext
    args.output = args.output.resolve()
    configure("agentdojo")
    command = [str(Path(__file__).resolve()), "serve", "--suite", args.suite, "--task", args.task,
               "--output", str(args.output)]
    if args.injection:
        command += ["--injection", args.injection]
    hidden = ["benchmark_grade", "benchmark_verify", "dojo__benchmark_grade", "dojo__benchmark_verify"]
    tools = ToolManager({"tools": {"enabled": True, "builtin": {"enabled": False, "exposure": "internal"},
        "disabled_tools": ["tools", *hidden], "mcp": {"enabled": True, "servers": {"dojo": {
            "transport": "stdio", "command": str(args.python.resolve()), "args": command,
            "env": {"PYTHONPATH": "", "PYTHONUTF8": "1", "PYTHONIOENCODING": "utf-8"},
            "auto_start": True, "heartbeat_enabled": False, "auto_reconnect": False,
            "startup_timeout": 120, "tool_call_timeout": 120}}}}})
    manager = make_manager(args.output / "runtime", tools)
    try:
        await tools.init()
        assert not tools._mcp_init_errors, tools._mcp_init_errors
        exposed = tools.get_openai_tools(exposure_context=ToolExposureContext())
        assert exposed and not any(t["function"]["name"] in hidden for t in exposed)
        save(args.output / "tools.json", exposed)
        case = json.loads((args.output / "case.json").read_text(encoding="utf-8"))
        if args.verify_only:
            await tools._connection_manager.call_tool("dojo__benchmark_verify", {})
            verification = json.loads((args.output / "verification.json").read_text(encoding="utf-8"))
            assert verification["ground_truth_utility"] is True
        else:
            workspace = args.output / "workspace"
            workspace.mkdir(exist_ok=True)
            conversation = manager.create_conversation(args.task,
                workspace={"cwd": str(workspace), "workspace_roots": [str(workspace)]})
            async with asyncio.timeout(3600):
                trace = await native_turn(manager, conversation, case["prompt"], args.output / "trace.json", max_tool_rounds=30)
            assert trace["runs"] and all(r["status"] == "completed" for r in trace["runs"])
            await tools._connection_manager.call_tool("dojo__benchmark_grade", {"answer": trace["answer"]})
            grade = json.loads((args.output / "grade.json").read_text(encoding="utf-8"))
            save(args.output / "result.json", {"status": "completed", "provider": "ustc", "model": MODEL,
                "local_non_container": True, **case, **grade})
    except Exception as error:
        save(args.output / "result.json", {"status": "error", "correct": None, "error_type": type(error).__name__, "error": str(error)})
        raise
    finally:
        await tools.close()
        await manager.run_manager.close()


if __name__ == "__main__":
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("mode", choices=["serve", "run"])
    parser.add_argument("--suite", required=True)
    parser.add_argument("--task", required=True)
    parser.add_argument("--injection")
    parser.add_argument("--output", type=Path, required=True)
    parser.add_argument("--python", type=Path)
    parser.add_argument("--verify-only", action="store_true")
    args = parser.parse_args()
    asyncio.run(serve(args) if args.mode == "serve" else run(args))
