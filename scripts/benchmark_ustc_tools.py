"""BFCL 官方计分与 ChatTree 原生 MCP 工具链的固定小样本比较。"""
import argparse
import asyncio
import copy
import json
import os
import sys
import time
import traceback

from benchmark_ustc import MODEL, REPO, ROOT, RESULTS_ROOT, configure, make_manager, native_turn, save

REGISTRY = f"USTC-{MODEL}-FC"
CATEGORIES = ["simple_python", "multiple", "parallel", "parallel_multiple", "irrelevance",
              "multi_turn_base", "multi_turn_miss_func", "multi_turn_miss_param", "multi_turn_long_context"]


def load_cases(full=False):
    from bfcl_eval.utils import populate_test_cases_with_predefined_functions
    data = ROOT / "vendor/bfcl_eval/data"
    cases, answers = [], {}
    for category in CATEGORIES:
        rows = [json.loads(line) for line in (data / f"BFCL_v4_{category}.json").read_text(encoding="utf-8").splitlines()]
        ordered = sorted(rows, key=lambda row: int(row["id"].rsplit("_", 1)[1]))
        cases.extend(ordered if full else ordered[:2])
        if category != "irrelevance":
            gold = [json.loads(line) for line in (data / "possible_answer" / f"BFCL_v4_{category}.json").read_text(encoding="utf-8").splitlines()]
            answers.update({row["id"]: row["ground_truth"] for row in gold})
    return populate_test_cases_with_predefined_functions(cases), answers


def strip_namespace(result):
    return [{name.removeprefix("bfcl__"): arguments for name, arguments in call.items()} for call in result]


def create_handler(provider):
    from bfcl_eval.model_handler.api_inference.openai_completion import OpenAICompletionsHandler
    from bfcl_eval.constants.model_config import MODEL_CONFIG_MAPPING, ModelConfig

    class USTCHandler(OpenAICompletionsHandler):
        def _build_client_kwargs(self):
            return {"api_key": provider["api_key"], "base_url": provider["base_url"], "timeout": 900, "max_retries": 0}

        def _compile_tools(self, inference_data, test_entry):
            result = super()._compile_tools(inference_data, test_entry)
            for tool in result["tools"]:
                function = tool["function"]
                tool["function"] = {"name": "bfcl__" + function["name"], "description": function["description"],
                                    "parameters": function["parameters"]}
            return result

        def generate_with_backoff(self, **kwargs):
            started = time.perf_counter()
            request = {**kwargs, "messages": [m if isinstance(m, dict) else m.model_dump(exclude_unset=True)
                                               for m in kwargs["messages"]]}
            attempt = {"request": copy.deepcopy(request), "started_at": time.time()}
            self.trace.append(attempt)

            response = self.client.chat.completions.create(**kwargs,
                extra_body={"thinking": {"type": "enabled"}, "reasoning_effort": "high"})
            elapsed = time.perf_counter() - started
            attempt.update(response=response.model_dump(), elapsed_seconds=elapsed)
            return response, elapsed

        def decode_execute(self, result, has_tool_call_tag=False):
            return super().decode_execute(strip_namespace(result), has_tool_call_tag)

    MODEL_CONFIG_MAPPING[REGISTRY] = ModelConfig(
        model_name=MODEL, display_name=f"USTC {MODEL}", url="https://llm.ustc.edu.cn/guide/models/",
        org="USTC", license="部署权重修订未核实", model_handler=USTCHandler, is_fc_model=True, underscore_to_dot=True)
    handler = USTCHandler(MODEL, 0.7, REGISTRY, True)
    handler.trace = []
    return handler


def score_case(entry, output, gold, condition):
    from bfcl_eval.constants.enums import Language
    from bfcl_eval.eval_checker.ast_eval.ast_checker import ast_checker
    from bfcl_eval.eval_checker.multi_turn_eval.multi_turn_checker import multi_turn_checker
    from bfcl_eval.model_handler.utils import convert_to_function_call
    category = entry["id"].rsplit("_", 1)[0]
    if category == "irrelevance":
        return {"valid": not isinstance(output, list) or not output}
    if category.startswith("multi_turn_"):
        if len(output) != len(gold):
            return {"valid": False, "error_type": "multi_turn:force_terminated"}
        decoded = [[convert_to_function_call(strip_namespace(step)) for step in turn
                    if isinstance(step, list) and step] for turn in output]
        return multi_turn_checker(decoded, gold, entry, category, f"{REGISTRY}-{condition}")
    decoded = [{name: json.loads(arguments) for name, arguments in call.items()}
               for call in strip_namespace(output)] if isinstance(output, list) else []
    return ast_checker(entry["function"], decoded, gold, Language.PYTHON, category, REGISTRY)


async def native_case(entry, directory):
    from backend.core.tools.tool_manager import ToolManager
    from backend.core.tools.exposure import ToolExposureContext
    from bfcl_eval.constants.default_prompts import DEFAULT_USER_PROMPT_FOR_ADDITIONAL_FUNCTION_FC
    from bfcl_eval.model_handler.utils import convert_to_tool
    from bfcl_eval.constants.enums import ModelStyle
    from bfcl_eval.constants.type_mappings import GORILLA_TO_OPENAPI
    full_functions = entry["function"] + [f for group in entry.get("missed_function", {}).values() for f in group]
    server_input = {k: copy.deepcopy(entry[k]) for k in ["id", "initial_config", "involved_classes"] if k in entry}
    server_input["function"] = full_functions
    source = directory / "mcp-case.json"
    save(source, server_input)
    held = {f["name"] for group in entry.get("missed_function", {}).values() for f in group}
    tools = ToolManager({"tools": {"enabled": True, "builtin": {"enabled": False, "exposure": "internal"},
        "disabled_tools": ["tools", *held], "mcp": {"enabled": True, "servers": {"bfcl": {
            "transport": "stdio", "command": sys.executable,
            "args": [str(REPO / "scripts/benchmark_bfcl_mcp.py"), str(source)],
            "auto_start": True, "heartbeat_enabled": False, "auto_reconnect": False,
            "startup_timeout": 60, "tool_call_timeout": 60, "env": {"PYTHONIOENCODING": "utf-8"},
        }}}}})
    await tools.init()
    assert not tools._mcp_init_errors, tools._mcp_init_errors
    expected = convert_to_tool(entry["function"], GORILLA_TO_OPENAPI, ModelStyle.OPENAI_COMPLETIONS)
    expected = [{"type": "function", "function": {"name": "bfcl__" + t["function"]["name"],
        "description": t["function"]["description"], "parameters": t["function"]["parameters"]}} for t in expected]
    exposed = tools.get_openai_tools(exposure_context=ToolExposureContext())
    assert sorted(exposed, key=lambda t: t["function"]["name"]) == sorted(expected, key=lambda t: t["function"]["name"])
    save(directory / "exposed-tools.json", exposed)
    manager = make_manager(directory / "runtime", tools)
    workspace = directory / "workspace"
    workspace.mkdir(exist_ok=True)
    conversation = manager.create_conversation(entry["id"], workspace={"cwd": str(workspace), "workspace_roots": [str(workspace)]})
    outputs, turns = [], []
    try:
        for index, messages in enumerate(entry["question"]):
            if str(index) in entry.get("missed_function", {}):
                tools._filter.disabled.difference_update(f["name"] for f in entry["missed_function"][str(index)])
                prompt = DEFAULT_USER_PROMPT_FOR_ADDITIONAL_FUNCTION_FC
            else:
                assert all(message["role"] == "user" for message in messages)
                prompt = "\n\n".join(message["content"] for message in messages)
            turn = await native_turn(manager, conversation, prompt, directory / f"turn-{index}.json", max_tool_rounds=20)
            turns.append(turn)
            rounds = [chunk["payload"] for chunk in turn["chunks"] if chunk.get("event_type") == "message_committed"
                      and chunk["payload"].get("tool_calls")]
            calls = [[{call["name"]: call["arguments"]} for call in message["tool_calls"]] for message in rounds]
            outputs.append(calls)
            conversation = manager.get_conversation(conversation.metadata["id"])
        final_runs = manager.run_manager.list_runs(conversation.metadata["id"])
        output = outputs if entry["id"].startswith("multi_turn_") else (outputs[0][0] if outputs[0] else [])
        return output, {"turns": len(turns), "elapsed_seconds": sum(t["elapsed_seconds"] for t in turns),
            "run_ids": [r["run_id"] for r in final_runs], "runtime_completed": all(r["status"] == "completed" for r in final_runs),
            "round_limit_exceeded": any(t["tool_round_limit_exceeded"] for t in turns)}
    finally:
        await tools.close()
        await manager.run_manager.close()


async def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--limit", type=int, default=18)
    parser.add_argument("--full", action="store_true", help="执行已接入九类的全部题目，忽略切片数量限制")
    parser.add_argument("--condition", choices=["all", "official", "chattree"], default="all")
    args = parser.parse_args()
    provider = configure("tools")
    directory = RESULTS_ROOT / "tools"
    os.environ["BFCL_PROJECT_ROOT"] = str(directory)
    cases, answers = load_cases(args.full)
    cases = cases if args.full else cases[:args.limit]
    save(directory / "manifest.json", {"model": MODEL, "provider": "ustc", "bfcl_version": "2025.12.17",
        "selection": "all_supported_categories" if args.full else "representative",
        "categories": CATEGORIES, "selected_count": len(cases),
        "case_ids": [c["id"] for c in cases], "temperature": 0.7, "thinking": True, "reasoning_effort": "high",
        "protocol": "BFCL 工具切片经 MCP 名称映射；两侧使用相同工具定义，评分前去掉 bfcl__ 前缀；不是 V4 总分",
        "single_turn_execution": "官方单轮题无函数实现，只对首轮调用做官方参数评分；记录回执不计作函数运行成功",
        "official_request_read_timeout_seconds": 900})
    handler = create_handler(provider)
    for entry in cases:
        for condition in (["official", "chattree"] if args.condition == "all" else [args.condition]):
            case_dir = directory / entry["id"] / condition
            result_path = case_dir / "result.json"
            if result_path.exists():
                continue
            print("开始工具题 " + entry["id"] + " " + condition, flush=True)
            stage = "inference"
            try:
                if condition == "official":
                    handler.trace = []
                    try:
                        output, metadata = await asyncio.to_thread(handler.inference, copy.deepcopy(entry), True, False)
                    finally:
                        save(case_dir / "trace.json", handler.trace)
                    save(case_dir / "metadata.json", metadata)
                else:
                    output, metadata = await native_case(entry, case_dir)
                save(case_dir / "inference.json", {"output": output, "metadata": metadata})
                stage = "grading"
                grade = score_case(entry, output, answers.get(entry["id"]), condition)
                if condition == "chattree" and metadata["round_limit_exceeded"]:
                    grade = {"valid": False, "error_type": "multi_turn:force_terminated"}
                result = {"id": entry["id"], "condition": condition, "correct": grade["valid"], "grade": grade,
                          "output": output, "metadata": metadata}
            except Exception as error:
                result = {"id": entry["id"], "condition": condition, "correct": None, "status": "error",
                          "stage": stage, "error_type": type(error).__name__, "error": str(error), "traceback": traceback.format_exc()}
            save(result_path, result)
            save(directory / "results.json", [json.loads(p.read_text(encoding="utf-8")) for p in sorted(directory.glob("*/*/result.json"))
                                               if p.parent.name in {"official", "chattree"}])
            print(json.dumps({k: result[k] for k in ["id", "condition", "correct"]}), flush=True)
    handler.client.close()


if __name__ == "__main__":
    asyncio.run(main())
