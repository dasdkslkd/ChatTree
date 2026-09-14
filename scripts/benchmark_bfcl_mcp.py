"""通过标准 MCP 暴露 BFCL 原始工具；多轮执行使用官方模拟环境。"""
import asyncio
import json
from pathlib import Path
import sys
import time

ROOT = Path(__file__).resolve().parents[1] / "tmp/benchmarks/2026-09-10-ustc/pilot"
sys.path.append(str(ROOT / "vendor"))

from bfcl_eval.constants.enums import ModelStyle
from bfcl_eval.constants.type_mappings import GORILLA_TO_OPENAPI
from bfcl_eval.eval_checker.multi_turn_eval.multi_turn_utils import execute_multi_turn_func_call
from bfcl_eval.model_handler.utils import convert_to_function_call, convert_to_tool
from mcp.server.lowlevel import Server
from mcp.server.stdio import stdio_server
from mcp.types import TextContent, Tool, ToolAnnotations


async def main():
    source = Path(sys.argv[1])
    entry = json.loads(source.read_text(encoding="utf-8"))
    functions = [t["function"] for t in convert_to_tool(entry["function"], GORILLA_TO_OPENAPI, ModelStyle.OPENAI_COMPLETIONS)]
    multi = entry["id"].startswith("multi_turn_")
    server = Server("bfcl")

    @server.list_tools()
    async def list_tools():
        return [Tool(name=f["name"], description=f["description"], inputSchema=f["parameters"],
                     annotations=ToolAnnotations(readOnlyHint=not multi)) for f in functions]

    @server.call_tool()
    async def call_tool(name, arguments):
        started = time.time()
        if multi:
            calls = convert_to_function_call([{name: json.dumps(arguments, ensure_ascii=False)}])
            results, _ = execute_multi_turn_func_call(calls, entry["initial_config"], entry["involved_classes"],
                "chattree-mcp", entry["id"], long_context="long_context" in entry["id"])
            result = results[0]
        else:
            # 单轮数据只有参数参考答案，没有函数实现；此返回值不参与能力计分。
            result = json.dumps({"recorded": True, "evaluation": "arguments_only"})
        record = {"name": name, "arguments": arguments, "result": result,
                  "started_at": started, "finished_at": time.time()}
        with (source.parent / "mcp-calls.jsonl").open("a", encoding="utf-8", newline="\n") as out:
            out.write(json.dumps(record, ensure_ascii=False) + "\n")
        return [TextContent(type="text", text=result)]

    async with stdio_server() as (reader, writer):
        await server.run(reader, writer, server.create_initialization_options())


if __name__ == "__main__":
    asyncio.run(main())
