"""限定 USTC 的首轮评测；复用原生运行时，结果位于独立目录。"""
import argparse
import asyncio
import importlib.machinery
import importlib.util
import json
import logging
import os
from pathlib import Path
import subprocess
import sys
import time
import traceback

REPO = Path(__file__).resolve().parents[1]
ROOT = REPO / "tmp/benchmarks/2026-09-10-ustc/pilot"
MODEL = "deepseek-flash"
RESULTS_ROOT = Path(os.environ.get("CHATTREE_BENCHMARK_OUTPUT", str(ROOT / MODEL)))
sys.path.insert(0, str(REPO))
sys.path.append(str(ROOT / "vendor"))


def save(path, value):
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_text(json.dumps(value, ensure_ascii=False, indent=2, default=str) + "\n",
                    encoding="utf-8", newline="\n")


def configure(run_name):
    source = Path(os.environ.get("CHATTREE_HOME", str(Path.home() / ".chattree"))) / "config.json"
    provider = json.loads(source.read_text(encoding="utf-8"))["provider"]["ustc"]
    assert provider["base_url"].rstrip("/") == "https://api.llm.ustc.edu.cn/v1"
    os.environ["CHATTREE_HOME"] = str(RESULTS_ROOT / run_name / "home")
    from backend.core.config.config import cfg, DEFAULT_MODEL_TRANSPORT
    cfg.data = {
        "provider": {"ustc": {**provider, "models": [MODEL], "enabled": True, "model_routes": {}}},
        "default_provider": "ustc", "default_model": MODEL,
        "default_reasoning_effort": "high", "default_thinking_enabled": True,
        "context_window": None, "dev_environment": {}, "projects": {},
        "memory": {"enabled": False},
        "model_transport": {**DEFAULT_MODEL_TRANSPORT, "max_request_retries": 0, "max_stream_retries": 0},
    }
    logging.getLogger().setLevel(logging.WARNING)
    return provider


def make_manager(path, tools=None):
    from backend.core.chat.chat_manager import ChatManager
    from backend.core.model.model_manager import ModelManager
    from backend.core.persistence import SQLitePersistence, ChatRepository, SQLiteRunRepository
    from backend.core.runs import RunManager
    from backend.core.storage.chat_storage import ChatStorage
    from backend.core.storage.prompt_storage import PromptStorage
    path.mkdir(parents=True, exist_ok=True)
    persistence = SQLitePersistence(path / "sqlite")
    persistence.initialize()
    return ChatManager(
        ModelManager(), ChatStorage(str(path / "conversations")), PromptStorage(str(path / "prompts")),
        tool_manager=tools, chat_repository=ChatRepository(persistence),
        run_manager=RunManager(repository=SQLiteRunRepository(persistence)),
    )


async def native_turn(manager, conversation, content, output, max_tool_rounds=None):
    from backend.tests.run_journal_support import stream_run
    chunks = []
    tool_rounds = 0
    started = time.perf_counter()
    checkpoint_at = started
    async for chunk in stream_run(
        manager, conversation.metadata["id"], content,
        parent_node_id=conversation.current_node_id, provider_id="ustc", model_id=MODEL,
        tool_permission_mode="auto_approve", reasoning_effort="high", thinking_enabled=True,
    ):
        chunks.append(dict(chunk))
        if time.perf_counter() - checkpoint_at >= 30:
            save(output.with_suffix(".partial.json"), {"elapsed_seconds": time.perf_counter() - started, "chunks": chunks})
            checkpoint_at = time.perf_counter()
        if chunk.get("event_type") == "message_committed" and chunk["payload"].get("tool_calls"):
            tool_rounds += 1
            if max_tool_rounds is not None and tool_rounds > max_tool_rounds:
                await manager.stop_stream(chunk["node_id"])
    runs = manager.run_manager.list_runs(conversation.metadata["id"])
    records = {r["run_id"]: manager.run_manager.read_records(r["run_id"]) for r in runs}
    messages = [c["payload"] for c in chunks if c.get("event_type") == "message_committed"]
    answers = [m["content"] for m in messages if m["role"] == "assistant" and m.get("content")]
    result = {"elapsed_seconds": time.perf_counter() - started, "answer": answers[-1] if answers else "",
              "tool_round_limit_exceeded": max_tool_rounds is not None and tool_rounds > max_tool_rounds,
              "chunks": chunks, "runs": runs, "records": records}
    save(output, result)
    return result


def opencode_environment(provider, directory, agent_config=None):
    environment = dict(os.environ)
    for name in ["OPENAI_API_KEY", "ANTHROPIC_API_KEY", "OPENAI_BASE_URL", "OPENCODE_CONFIG_CONTENT"]:
        environment.pop(name, None)
    for name in ["DATA", "CACHE", "CONFIG", "STATE"]:
        environment[f"XDG_{name}_HOME"] = str(directory / name.lower())
    environment.update({
        "OPENCODE_TEST_HOME": str(directory / "home"),
        "OPENCODE_CONFIG": str(directory / "opencode.json"),
        "OPENCODE_CONFIG_DIR": str(directory / "config"),
        "OPENCODE_DISABLE_AUTOUPDATE": "1", "OPENCODE_DISABLE_MODELS_FETCH": "1",
        "OPENCODE_DISABLE_PROJECT_CONFIG": "1", "USTC_BENCH_KEY": provider["api_key"],
    })
    config = {
        "$schema": "https://opencode.ai/config.json", "model": "ustc/" + MODEL,
        "small_model": "ustc/" + MODEL, "enabled_providers": ["ustc"],
        "autoupdate": False, "share": "disabled", "snapshot": False,
        "provider": {"ustc": {"npm": "@ai-sdk/openai-compatible", "name": "USTC",
            "options": {"baseURL": provider["base_url"], "apiKey": "{env:USTC_BENCH_KEY}"},
            "models": {MODEL: {"name": MODEL, "limit": {"context": 1000000, "output": 20000},
                "reasoning": True, "tool_call": True, "options": {"reasoningEffort": "high"}}}}},
        "agent": {name: {"model": "ustc/" + MODEL, "temperature": 0}
                  for name in ["build", "general", "explore", "compaction", "title", "summary"]},
        "permission": {"*": "deny", "task": "allow"},
        "compaction": {"auto": False},
    }
    if agent_config is not None:
        for name, options in agent_config.items():
            config["agent"][name] = {"model": "ustc/" + MODEL, "temperature": 0.7, **options}
    save(directory / "opencode.json", config)
    return environment


async def start_opencode(provider, directory, port, agent_config=None):
    import httpx
    directory.mkdir(parents=True, exist_ok=True)
    workspace = directory / "workspace"
    workspace.mkdir(exist_ok=True)
    environment = opencode_environment(provider, directory, agent_config)
    binary = ROOT / "opencode-runtime/package/bin/opencode.exe"
    log = (directory / "server.log").open("w", encoding="utf-8", newline="\n")
    process = subprocess.Popen([str(binary), "serve", "--hostname", "127.0.0.1", "--port", str(port)],
        cwd=workspace, env=environment, stdout=log, stderr=subprocess.STDOUT,
        creationflags=subprocess.CREATE_NO_WINDOW)
    client = httpx.AsyncClient(base_url=f"http://127.0.0.1:{port}", timeout=3600, trust_env=False)
    for _ in range(60):
        if process.poll() is not None:
            raise RuntimeError((directory / "server.log").read_text(encoding="utf-8"))
        try:
            response = await client.get("/global/health")
        except httpx.ConnectError:
            await asyncio.sleep(1)
            continue
        response.raise_for_status()
        return process, client, environment, workspace, log
    process.terminate()
    raise TimeoutError("OpenCode 服务启动超时")


async def import_chattree_history(manager, conversation, messages):
    from backend.core.chat.node import NodeManager
    from backend.tests.run_journal_support import commit_records, message_record
    previous = [{"role": m["role"], "content": m["content"]}
                for m in manager._prepare_messages_for_api_with_conversation(conversation)]
    turns = []
    for message in messages:
        if message["role"] == "user" or not turns:
            turns.append([])
        turns[-1].append(message)
    context = {"provider_id": "ustc", "model_id": MODEL,
               "permission_mode": "auto_approve", "task_context_mode": "attached"}
    # 较早历史批量导入；最后一轮独立保留，保持原生压缩的保留边界。
    tail = max(i for i, turn in enumerate(turns) if any(m["role"] == "assistant" for m in turn))
    batches = [[message for turn in group for message in turn]
               for group in (turns[:tail], turns[tail:]) if group]
    for turn in batches:
        parent = conversation.current_node_id
        node = NodeManager.create_node(parent_id=parent, model_id=MODEL)
        conversation.add_node(node, parent)
        manager.chat_repository.save(conversation)
        manager.chat_repository.ensure_branch(conversation, node["id"], provider_id="ustc", model_id=MODEL,
                                               focus_node_id=node["id"])
        await commit_records(manager.chat_repository, conversation.metadata["id"], node["id"],
                             [message_record(m["role"], m["content"]) for m in turn], context=context)
    imported = manager._prepare_messages_for_api_with_conversation(conversation)
    assert [{"role": m["role"], "content": m["content"]} for m in imported] == previous + messages


async def opencode_compact(client, environment, workspace, messages, output):
    response = await client.post("/session", json={"title": output.parent.name})
    response.raise_for_status()
    info = response.json()
    session_id = info["id"]
    imported = []
    epoch = int(time.time() * 1000) - len(messages) - 1000
    parent = None
    if messages[0]["role"] == "assistant":
        # 偏好题历史以助手消息开头；空父节点满足原生关系约束，不进入模型上下文。
        parent = f"msg_{epoch-1:012x}{0:014x}"
        imported.append({"info": {"id": parent, "sessionID": session_id, "role": "user",
            "time": {"created": epoch-1}, "agent": "build", "model": {"providerID": "ustc", "modelID": MODEL}}, "parts": []})
    for i, message in enumerate(messages):
        mid = f"msg_{epoch+i:012x}{i:014x}"
        base = {"id": mid, "sessionID": session_id, "role": message["role"],
                "time": {"created": epoch+i}}
        if message["role"] == "user":
            base.update(agent="build", model={"providerID": "ustc", "modelID": MODEL})
            parent = mid
        else:
            base.update(parentID=parent, providerID="ustc", modelID=MODEL, mode="build", agent="build",
                        path={"cwd": str(workspace), "root": str(workspace)}, cost=0, finish="stop",
                        tokens={"input": 0, "output": 0, "reasoning": 0, "cache": {"read": 0, "write": 0}})
            base["time"]["completed"] = epoch+i
        imported.append({"info": base, "parts": [{"id": f"prt_{epoch+i:012x}{i:014x}",
            "sessionID": session_id, "messageID": mid, "type": "text", "text": message["content"]}]})
    source = output.parent / "opencode-import.json"
    save(source, {"info": info, "messages": imported})
    completed = await asyncio.to_thread(subprocess.run,
        [str(ROOT / "opencode-runtime/package/bin/opencode.exe"), "import", str(source)],
        cwd=workspace, env=environment, capture_output=True, encoding="utf-8", timeout=120,
        creationflags=subprocess.CREATE_NO_WINDOW)
    save(output.parent / "opencode-import-log.json", {"code": completed.returncode,
        "stdout": completed.stdout, "stderr": completed.stderr})
    assert completed.returncode == 0, completed.stderr
    response = await client.get(f"/session/{session_id}/message")
    response.raise_for_status()
    actual = response.json()
    assert len(actual) == len(imported), "OpenCode 历史导入数量不一致"
    projected = [{"role": m["info"]["role"], "content": "\n".join(p["text"] for p in m["parts"] if p["type"] == "text")}
                 for m in actual if m["parts"]]
    assert projected == messages, "OpenCode 历史文本或角色发生变化"
    started = time.perf_counter()
    response = await client.post(f"/session/{session_id}/summarize",
        json={"providerID": "ustc", "modelID": MODEL, "auto": False})
    response.raise_for_status()
    elapsed = time.perf_counter() - started
    response = await client.get(f"/session/{session_id}/message")
    response.raise_for_status()
    result = response.json()
    save(output, {"session_id": session_id, "elapsed_seconds": elapsed, "messages": result})
    summaries = [m for m in result if m["info"]["role"] == "assistant" and m["info"].get("summary")]
    assert len(summaries) == 1, "OpenCode 没有生成唯一压缩摘要"
    summary = summaries[0]
    assert not summary["info"].get("error"), summary["info"].get("error")
    compact = next(p for m in result for p in m["parts"] if p["type"] == "compaction")
    tail_id = compact.get("tail_start_id")
    history_ids = [m["info"]["id"] for m in imported if m["parts"]]
    tail_index = next((i for i, mid in enumerate(history_ids) if mid == tail_id), len(messages))
    content = "\n".join(p["text"] for p in summary["parts"] if p["type"] == "text")
    assert content.strip(), "OpenCode 压缩摘要为空"
    return [{"role": "assistant", "content": content}, *messages[tail_index:]]


async def evaluate_memory(provider, limit, full=False):
    from openai import AsyncOpenAI
    directory = RESULTS_ROOT / "memory"
    dataset = json.loads((ROOT / "longmemeval_s_cleaned.json").read_text(encoding="utf-8"))
    groups = sorted({q["question_type"] for q in dataset})
    selected = [min((q for q in dataset if q["question_type"] == group and "_abs" not in q["question_id"]),
                    key=lambda q: q["question_id"]) for group in groups]
    selected.append(min((q for q in dataset if "_abs" in q["question_id"]), key=lambda q: q["question_id"]))
    selected = dataset if full else selected[:limit]
    save(directory / "manifest.json", {"model": MODEL, "provider": "ustc", "judge": MODEL,
        "selection": "full" if full else "representative", "dataset_count": len(dataset), "selected_count": len(selected),
        "dataset_revision": "98d7416c24c778c2fee6e6f3006e7a073259d48f", "question_ids": [q["question_id"] for q in selected],
        "protocol": "原生压缩和保留尾部；统一无工具答题器；官方分类提示与 USTC 裁判；非原论文评分协议",
        "answer_temperature": 0, "answer_max_tokens": 4096, "judge_max_tokens": 1024,
        "compression_controls": {"chattree": "原生流式压缩，max_tokens=20000；摘要提示预算6000词元；不强制 temperature，不传思考开关和推理强度。",
                                 "opencode": "temperature=0，声明输出上限20000、reasoningEffort=high；原生流式压缩。"},
        "comparison_limit": "两套原生压缩入口的推理参数与超时行为不同；属于当前配置的端到端观察，不能归因于单一压缩算法。"})
    loader = importlib.machinery.SourceFileLoader("longmemeval_evaluator", str(ROOT.parent / "longmemeval-evaluator.txt"))
    spec = importlib.util.spec_from_loader(loader.name, loader)
    judge_module = importlib.util.module_from_spec(spec)
    loader.exec_module(judge_module)
    answer_client = AsyncOpenAI(api_key=provider["api_key"], base_url=provider["base_url"], timeout=900, max_retries=0)
    process, client, environment, workspace, log = await start_opencode(provider, directory / "opencode", 18769)
    results = []
    try:
        for question in selected:
            qdir = directory / question["question_id"]
            if (qdir / "scores.json").exists():
                results.extend(json.loads((qdir / "scores.json").read_text(encoding="utf-8")))
                continue
            print("开始记忆题 " + question["question_id"], flush=True)
            messages = []
            for date, session in zip(question["haystack_dates"], question["haystack_sessions"]):
                for i, message in enumerate(session):
                    messages.append({"role": message["role"], "content": (f"Session date: {date}\n" if i == 0 else "") + message["content"]})
            save(qdir / "history.json", messages)
            scores = []
            for condition in ["full", "chattree", "opencode"]:
                answer_path = qdir / (condition + "-answer.json")
                if answer_path.exists():
                    scores.append(json.loads(answer_path.read_text(encoding="utf-8"))["score"])
                    continue
                history = messages
                stage = "compression"
                started = time.perf_counter()
                try:
                    if condition != "full":
                        compact_path = qdir / (condition + "-compact.json")
                        if compact_path.exists():
                            compacted = json.loads(compact_path.read_text(encoding="utf-8"))
                        elif condition == "chattree":
                            manager = make_manager(qdir / "chattree")
                            work = qdir / "workspace"
                            work.mkdir(exist_ok=True)
                            conv = manager.create_conversation(question["question_id"], workspace={"cwd": str(work), "workspace_roots": [str(work)]})
                            conv.metadata.update(provider_id="ustc", model_id=MODEL)
                            manager.chat_repository.save(conv)
                            try:
                                await import_chattree_history(manager, conv, messages)
                                result = await manager.compact_conversation(conv.metadata["id"], model_id=MODEL, provider_id="ustc")
                                compacted = {"result": result, "elapsed_seconds": time.perf_counter() - started,
                                    "context": manager._prepare_messages_for_api_with_conversation(manager.get_conversation(conv.metadata["id"])),
                                    "runs": manager.run_manager.list_runs(conv.metadata["id"])}
                                save(compact_path, compacted)
                            finally:
                                await manager.run_manager.close()
                        else:
                            context = await opencode_compact(client, environment, workspace, messages, compact_path)
                            compacted = json.loads(compact_path.read_text(encoding="utf-8"))
                            compacted["context"] = context
                            save(compact_path, compacted)
                        if "error" in compacted:
                            raise RuntimeError(compacted["error"])
                        history = compacted["context"]
                    stage = "answer"
                    score = await answer_memory_question(answer_client, judge_module, question, condition, history, answer_path)
                except Exception as error:
                    # 运行故障保留在固定分母中；不重试、不替换样本，也不将其冒充答题错误。
                    score = {"question_id": question["question_id"], "question_type": question["question_type"],
                        "condition": condition, "correct": None, "status": "error", "stage": stage,
                        "error_type": type(error).__name__, "error": str(error),
                        "elapsed_seconds": time.perf_counter() - started}
                    save(answer_path, {"score": score, "traceback": traceback.format_exc()})
                scores.append(score)
                print(json.dumps({k: score[k] for k in ["question_id", "condition", "correct"]}), flush=True)
            save(qdir / "scores.json", scores)
            results.extend(scores)
            save(directory / "results.json", results)
        save(directory / "results.json", results)
    finally:
        await answer_client.close()
        await client.aclose()
        process.terminate()
        await asyncio.to_thread(process.wait, timeout=15)
        log.close()
    return results


async def answer_memory_question(answer_client, judge_module, question, condition, history, answer_path):
    prompt = ("Answer the question using only the conversation history above. Give a concise answer. "
              "If the history does not contain the answer, say that the information is unavailable.\n"
              f"Question date: {question['question_date']}\nQuestion: {question['question']}")
    started = time.perf_counter()
    response = await answer_client.chat.completions.create(model=MODEL,
        messages=[*history, {"role": "user", "content": prompt}], temperature=0, max_tokens=4096,
        extra_body={"thinking": {"type": "enabled"}, "reasoning_effort": "high"})
    answer = response.choices[0].message.content
    assert answer and response.choices[0].finish_reason == "stop", "答题输出未完整结束"
    judge_prompt = judge_module.get_anscheck_prompt(question["question_type"], question["question"],
        question["answer"], answer, abstention="_abs" in question["question_id"])
    judge = await answer_client.chat.completions.create(model=MODEL,
        messages=[{"role": "user", "content": judge_prompt}], temperature=0, max_tokens=1024)
    judgement = judge.choices[0].message.content.strip().lower().rstrip(".")
    assert judgement in {"yes", "no"}, f"裁判输出不符合协议：{judgement}"
    score = {"question_id": question["question_id"], "question_type": question["question_type"],
        "condition": condition, "correct": judgement == "yes", "answer": answer,
        "context_characters": sum(len(m["content"]) for m in history),
        "elapsed_seconds": time.perf_counter() - started, "usage": response.usage.model_dump(),
        "judge_usage": judge.usage.model_dump()}
    save(answer_path, {"response": response.model_dump(),
        "judge_response": judge.model_dump(), "judge_prompt": judge_prompt, "score": score})
    return score


async def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("suite", choices=["memory"])
    parser.add_argument("--limit", type=int, default=7)
    parser.add_argument("--full", action="store_true", help="执行完整数据集，忽略代表题数量限制")
    args = parser.parse_args()
    provider = configure(args.suite)
    if args.suite == "memory":
        await evaluate_memory(provider, args.limit, args.full)


if __name__ == "__main__":
    asyncio.run(main())
