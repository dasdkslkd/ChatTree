"""通过官方逐步交互环境连接 ChatTree，模拟用户和自然语言裁判均使用 USTC。"""
import argparse
import asyncio
import contextlib
import json
from pathlib import Path
import sys


async def serve(args):
    from benchmark_ustc import MODEL, save
    from tau2.gym.gym_agent import AgentGymEnv
    from tau2.evaluator import evaluator_nl_assertions
    from mcp.server.lowlevel import Server
    from mcp.server.stdio import stdio_server
    from mcp.types import TextContent, Tool
    assert evaluator_nl_assertions.DEFAULT_LLM_NL_ASSERTIONS == "openai/" + MODEL
    assert evaluator_nl_assertions.DEFAULT_LLM_NL_ASSERTIONS_ARGS["api_base"] == "https://api.llm.ustc.edu.cn/v1"
    with contextlib.redirect_stdout(sys.stderr):
        world = AgentGymEnv(domain=args.domain, task_id=args.task, max_steps=100,
            user_llm="openai/" + MODEL, user_llm_args={"temperature": 0, "max_tokens": 4096,
                "api_base": "https://api.llm.ustc.edu.cn/v1", "timeout": 1800, "num_retries": 0})
        agent = world._get_agent()
        schemas = [tool.openai_schema["function"] for tool in agent.tools]
        policy = world._get_environment().get_policy()
    controls = {"benchmark_start", "benchmark_reply"}
    assert not controls.intersection(t["name"] for t in schemas)
    save(args.output / "case.json", {"domain": args.domain, "task": args.task, "policy": policy,
        "user_model": world.user_llm, "judge_model": evaluator_nl_assertions.DEFAULT_LLM_NL_ASSERTIONS,
        "model_requests": 0, "tools": len(schemas)})
    server = Server("tau2")

    @server.list_tools()
    async def list_tools():
        return [Tool(name=t["name"], description=t["description"], inputSchema=t["parameters"]) for t in schemas] + [
            Tool(name="benchmark_start", description="Evaluation control; not model-visible.", inputSchema={"type": "object", "properties": {}}),
            Tool(name="benchmark_reply", description="Evaluation control; not model-visible.", inputSchema={"type": "object", "properties": {"content": {"type": "string"}}, "required": ["content"]})]

    @server.call_tool()
    async def call_tool(name, arguments):
        with contextlib.redirect_stdout(sys.stderr):
            if name == "benchmark_start":
                observation, info = await asyncio.to_thread(world.reset, seed=300)
                reward, terminated, truncated = 0, False, False
            else:
                action = arguments["content"] if name == "benchmark_reply" else json.dumps({"name": name, "arguments": arguments})
                observation, reward, terminated, truncated, info = await asyncio.to_thread(world.step, action)
        state = {"observation": observation, "reward": reward, "terminated": terminated,
            "truncated": truncated, "reward_info": info.get("reward_info"), "simulation": info["simulation_run"]}
        save(args.output / "state.json", state)
        if terminated:
            assert json.loads(state["simulation"]), "官方交互线程未生成完整运行记录，不能计为能力零分"
        return [TextContent(type="text", text=observation)]

    async with stdio_server() as (reader, writer):
        await server.run(reader, writer, server.create_initialization_options())


async def run(args):
    from benchmark_ustc import MODEL, configure, make_manager, native_turn, save
    from backend.core.tools.tool_manager import ToolManager
    from backend.core.tools.exposure import ToolExposureContext
    args.output = args.output.resolve()
    provider = configure("tau2")
    hidden = ["benchmark_start", "benchmark_reply", "tau2__benchmark_start", "tau2__benchmark_reply"]
    tools = ToolManager({"tools": {"enabled": True, "builtin": {"enabled": False, "exposure": "internal"},
        "disabled_tools": ["tools", *hidden], "mcp": {"enabled": True, "servers": {"tau2": {
            "transport": "stdio", "command": str(args.python.resolve()),
            "args": [str(Path(__file__).resolve()), "serve", "--domain", args.domain, "--task", args.task, "--output", str(args.output)],
            "env": {"PYTHONPATH": "", "PYTHONUTF8": "1", "PYTHONIOENCODING": "utf-8",
                "TAU2_DATA_DIR": str(args.data.resolve()), "LITELLM_LOCAL_MODEL_COST_MAP": "True",
                "OPENAI_API_KEY": provider["api_key"], "OPENAI_API_BASE": provider["base_url"]},
            "auto_start": True, "heartbeat_enabled": False, "auto_reconnect": False,
            "startup_timeout": 120, "tool_call_timeout": 1800}}}}})
    manager = make_manager(args.output / "runtime", tools)
    try:
        await tools.init()
        assert not tools._mcp_init_errors, tools._mcp_init_errors
        exposed = tools.get_openai_tools(exposure_context=ToolExposureContext())
        assert exposed and not any(t["function"]["name"] in hidden for t in exposed)
        save(args.output / "tools.json", exposed)
        case = json.loads((args.output / "case.json").read_text(encoding="utf-8"))
        assert case["user_model"] == case["judge_model"] == "openai/" + MODEL
        if args.verify_only:
            save(args.output / "verification.json", {"provider": "ustc", "model_requests": 0, "tool_count": len(exposed), "control_tools_hidden": True})
            return
        await tools._connection_manager.call_tool("tau2__benchmark_start", {})
        state = json.loads((args.output / "state.json").read_text(encoding="utf-8"))
        workspace = args.output / "workspace"
        workspace.mkdir(exist_ok=True)
        conversation = manager.create_conversation(f"{args.domain}-{args.task}",
            workspace={"cwd": str(workspace), "workspace_roots": [str(workspace)]})
        prompt = case["policy"] + "\n\n" + state["observation"]
        for turn in range(100):
            trace = await native_turn(manager, conversation, prompt, args.output / f"turn-{turn}.json", max_tool_rounds=100)
            assert trace["runs"] and all(r["status"] == "completed" for r in trace["runs"])
            state = json.loads((args.output / "state.json").read_text(encoding="utf-8"))
            if state["terminated"] or state["truncated"]:
                break
            await tools._connection_manager.call_tool("tau2__benchmark_reply", {"content": trace["answer"]})
            state = json.loads((args.output / "state.json").read_text(encoding="utf-8"))
            if state["terminated"] or state["truncated"]:
                break
            prompt = state["observation"]
        assert state["terminated"] or state["truncated"], "交互未到官方终态"
        save(args.output / "result.json", {"status": "completed", "provider": "ustc", "model": MODEL,
            "domain": args.domain, "task": args.task, "reward": state["reward"],
            "reward_info": state["reward_info"], "simulation": json.loads(state["simulation"]),
            "protocol": "官方逐步交互、环境与评分；原生 ChatTree，USTC 模拟用户和裁判；非原论文模型条件。"})
    except Exception as error:
        save(args.output / "result.json", {"status": "error", "reward": None, "error_type": type(error).__name__, "error": str(error)})
        raise
    finally:
        await tools.close()
        await manager.run_manager.close()


if __name__ == "__main__":
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("mode", choices=["serve", "run"])
    parser.add_argument("--domain", required=True)
    parser.add_argument("--task", required=True)
    parser.add_argument("--output", type=Path, required=True)
    parser.add_argument("--python", type=Path)
    parser.add_argument("--data", type=Path)
    parser.add_argument("--verify-only", action="store_true")
    args = parser.parse_args()
    asyncio.run(serve(args) if args.mode == "serve" else run(args))
