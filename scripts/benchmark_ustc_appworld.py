"""通过原生 MCP 执行 AppWorld 的本地 Python 环境并调用官方状态评分器。"""
import argparse
import asyncio
import contextlib
import hashlib
import json
from pathlib import Path
import re
import sys


async def serve(args):
    from appworld import AppWorld
    from appworld.evaluator import evaluate_task
    from jinja2 import Template
    from mcp.server.lowlevel import Server
    from mcp.server.stdio import stdio_server
    from mcp.types import TextContent, Tool

    with contextlib.redirect_stdout(sys.stderr):
        world = AppWorld(task_id=args.task, experiment_name=args.experiment, load_ground_truth=False)
        rendered = Template(args.prompt.read_text(encoding="utf-8")).render(
            instruction=world.task.instruction, main_user=world.task.supervisor,
            app_descriptions=json.dumps(world.task.app_descriptions, ensure_ascii=False))
    parts = re.split(r"^(USER|ASSISTANT):\s*$", rendered, flags=re.MULTILINE)
    messages = [{"role": parts[i].lower(), "content": parts[i + 1].strip()}
                for i in range(1, len(parts), 2) if parts[i + 1].strip()]
    assert messages[-1]["role"] == "user"
    messages[-1]["content"] += "\nFor this execution interface, submit Python code using the appworld__execute tool. Code blocks in a final answer are not executed. All application and task-completion requirements above still apply."
    args.output.mkdir(parents=True, exist_ok=True)
    (args.output / "case.json").write_text(json.dumps({"task_id": args.task, "messages": messages,
        "prompt_sha256": hashlib.sha256(args.prompt.read_bytes()).hexdigest(),
        "protocol": "官方示例和业务约束；代码通过原生 MCP execute 提交，最终按官方应用状态判分。"},
        ensure_ascii=False, indent=2) + "\n", encoding="utf-8", newline="\n")
    server = Server("appworld")

    @server.list_tools()
    async def list_tools():
        return [Tool(name="execute", description="Execute Python code in the persistent AppWorld environment. Use print() to inspect results. The apis object provides application APIs and api_docs. Submit code through this tool instead of writing a code block in your answer.",
                     inputSchema={"type": "object", "properties": {"code": {"type": "string"}}, "required": ["code"]}),
                Tool(name="evaluate", description="Evaluation control; excluded from model-visible tools.",
                     inputSchema={"type": "object", "properties": {}})]

    @server.call_tool()
    async def call_tool(name, arguments):
        if name == "execute":
            output = world.execute(arguments["code"])
        elif name == "evaluate":
            with contextlib.redirect_stdout(sys.stderr):
                world.save()
                grade = evaluate_task(task_id=args.task, experiment_name=args.experiment).to_dict()
            output = json.dumps(grade, ensure_ascii=False, default=str)
            (args.output / "grade.json").write_text(output + "\n", encoding="utf-8", newline="\n")
        else:
            raise ValueError(name)
        return [TextContent(type="text", text=output)]

    try:
        async with stdio_server() as (reader, writer):
            await server.run(reader, writer, server.create_initialization_options())
    finally:
        with contextlib.redirect_stdout(sys.stderr):
            world.close()


async def run(args):
    from benchmark_ustc import MODEL, configure, make_manager, native_turn, import_chattree_history, save
    args.output = args.output.resolve()
    configure("appworld")
    from backend.core.tools.tool_manager import ToolManager
    from backend.core.tools.exposure import ToolExposureContext
    args.output.mkdir(parents=True, exist_ok=True)
    tools = ToolManager({"tools": {"enabled": True, "builtin": {"enabled": False, "exposure": "internal"},
        "disabled_tools": ["tools", "evaluate", "appworld__evaluate"],
        "mcp": {"enabled": True, "servers": {"appworld": {
            "transport": "stdio", "command": str(args.python.resolve()),
            "args": [str(Path(__file__).resolve()), "serve", "--task", args.task,
                     "--experiment", args.experiment, "--prompt", str(args.prompt.resolve()),
                     "--output", str(args.output.resolve())],
            "env": {"APPWORLD_ROOT": str(args.root.resolve()), "APPWORLD_CACHE": str(args.cache.resolve()),
                    "PYTHONPATH": "", "PYTHONUTF8": "1", "PYTHONIOENCODING": "utf-8"},
            "auto_start": True, "heartbeat_enabled": False, "auto_reconnect": False,
            "startup_timeout": 120, "tool_call_timeout": 120,
        }}}}})
    manager = make_manager(args.output / "runtime", tools)
    try:
        await tools.init()
        assert not tools._mcp_init_errors, tools._mcp_init_errors
        exposed = tools.get_openai_tools(exposure_context=ToolExposureContext())
        assert [t["function"]["name"] for t in exposed] == ["appworld__execute"]
        save(args.output / "tools.json", exposed)
        case = json.loads((args.output / "case.json").read_text(encoding="utf-8"))
        if args.verify_only:
            execution = await tools.execute_tool("appworld__execute", {"code": "print(1 + 1)"})
            assert execution.strip() == "2", execution
        else:
            workspace = args.output / "workspace"
            workspace.mkdir(exist_ok=True)
            conversation = manager.create_conversation(args.task,
                workspace={"cwd": str(workspace), "workspace_roots": [str(workspace)]})
            await import_chattree_history(manager, conversation, case["messages"][:-1])
            async with asyncio.timeout(3600):
                trace = await native_turn(manager, conversation, case["messages"][-1]["content"],
                                          args.output / "trace.json", max_tool_rounds=30)
            assert all(r["status"] == "completed" for r in trace["runs"]), "模型运行没有正常结束"
        # 官方评分属于评测控制，不向模型暴露，也不计作模型工具调用。
        await tools._connection_manager.call_tool("appworld__evaluate", {})
        grade = json.loads((args.output / "grade.json").read_text(encoding="utf-8"))
        save(args.output / "result.json", {"task_id": args.task, "provider": "ustc", "model": MODEL,
            "local_non_container": True, "verify_only": args.verify_only,
            "correct": None if args.verify_only else grade["success"], "grade": grade,
            "model_requests": 0 if args.verify_only else "见原生轨迹"})
    except Exception as error:
        save(args.output / "result.json", {"task_id": args.task, "provider": "ustc", "model": MODEL,
            "local_non_container": True, "status": "error", "correct": None,
            "error_type": type(error).__name__, "error": str(error)})
        raise
    finally:
        await tools.close()
        await manager.run_manager.close()


if __name__ == "__main__":
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("mode", choices=["serve", "run"])
    parser.add_argument("--task", required=True)
    parser.add_argument("--experiment", required=True)
    parser.add_argument("--prompt", type=Path, required=True)
    parser.add_argument("--output", type=Path, required=True)
    parser.add_argument("--python", type=Path)
    parser.add_argument("--root", type=Path)
    parser.add_argument("--cache", type=Path)
    parser.add_argument("--verify-only", action="store_true")
    arguments = parser.parse_args()
    asyncio.run(serve(arguments) if arguments.mode == "serve" else run(arguments))
