"""MemoryAgentBench 全部任务：完整历史与原生增量压缩，使用官方评分及 USTC 裁判。"""
import argparse
import asyncio
import hashlib
import importlib.util
import json
import os
from pathlib import Path
import subprocess
import time

from benchmark_ustc import MODEL, RESULTS_ROOT, configure, import_chattree_history, make_manager, native_turn, save


def load_module(path):
    spec = importlib.util.spec_from_file_location(path.stem, path)
    module = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(module)
    return module


def memory_messages(content):
    # 末轮仅为保留边界，使本轮事实进入原生压缩区；确认文本由评测器导入。
    return [{"role": "user", "content": content}, {"role": "assistant", "content": "Received."},
            {"role": "user", "content": "Wait for the next memory update or question."},
            {"role": "assistant", "content": "Ready."}]


async def judge_answer(provider, source, row, index, answer, directory):
    from openai import AsyncOpenAI
    metadata = row["metadata"]
    is_longmem = "longmemeval" in metadata["source"]
    if is_longmem:
        judge = load_module(source / "llm_based_eval/longmem_qa_evaluate.py")
        prompts = [judge.get_anscheck_prompt(metadata["question_types"][index], row["questions"][index],
            row["answers"][index], answer, abstention="_abs" in metadata["question_ids"][index])]
    else:
        judge = load_module(source / "llm_based_eval/summarization_evaluate.py")
        answer = answer.strip()
        prompts = [judge.fluency_prompt_book.format(text=answer),
            judge.recall_prompt_book.format(keypoints="\n".join(f"{i + 1}. {point}" for i, point in enumerate(metadata["keypoints"])), summary=answer),
            judge.precision_prompt_book.format(expert_summary=row["answers"][index][0], summary=answer)]
    responses = []
    async with AsyncOpenAI(api_key=provider["api_key"], base_url=provider["base_url"], timeout=1800, max_retries=0) as client:
        for prompt in prompts:
            response = await client.chat.completions.create(model=MODEL, messages=[{"role": "user", "content": prompt}],
                max_tokens=4096, temperature=0, extra_body={"thinking": {"type": "disabled"}})
            responses.append(response.model_dump())
            save(directory / "judge.json", {"model": MODEL, "provider": "ustc", "prompts": prompts, "responses": responses})
            assert response.choices[0].finish_reason == "stop"
    outputs = [r["choices"][0]["message"]["content"] for r in responses]
    if is_longmem:
        verdict = outputs[0].strip().lower().rstrip(".")
        assert verdict in {"yes", "no"}, verdict
        return {"ustc_judge_accuracy": int(verdict == "yes")}
    fluency, recall, precision = [judge.parse_json(output) for output in outputs]
    rec = recall["recall"] / len(metadata["keypoints"]) if metadata["keypoints"] else 0
    prec = precision["precision"] / precision["sentence_count"] if precision["sentence_count"] else 0
    f1 = fluency["fluency"] * 2 * rec * prec / (rec + prec) if rec + prec else 0
    return {"ustc_judge_fluency": fluency["fluency"], "ustc_judge_recall": rec, "ustc_judge_precision": prec, "ustc_judge_f1": f1}


async def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--source", type=Path, required=True)
    parser.add_argument("--data", type=Path, required=True)
    parser.add_argument("--verify-only", action="store_true")
    parser.add_argument("--task", choices=["conflict", "icl", "retrieval", "understanding", "recsys"], default="conflict", help="选择冲突消解、示例分类、检索、长程理解或电影推荐")
    parser.add_argument("--history-limit", type=int)
    parser.add_argument("--question-limit", type=int)
    args = parser.parse_args()
    args.source = args.source.resolve()
    args.data = args.data.resolve()
    import pyarrow.parquet as pq
    evaluator = load_module(args.source / "utils/eval_other_utils.py")
    templates = load_module(args.source / "utils/templates.py")
    split = {"conflict": "Conflict_Resolution", "icl": "Test_Time_Learning",
             "retrieval": "Accurate_Retrieval", "understanding": "Long_Range_Understanding",
             "recsys": "Test_Time_Learning"}[args.task]
    data = args.data / f"{split}-00000-of-00001.parquet"
    rows = pq.read_table(data).to_pylist()
    if args.task == "icl":
        rows = [r for r in rows if r["metadata"]["source"].startswith("icl_")]
    if args.task == "recsys":
        rows = [r for r in rows if r["metadata"]["source"].startswith("recsys_")]
        os.chdir(args.data)
    rows = rows[:args.history_limit]
    provider = configure("memoryagentbench")
    from backend.core.config.config import cfg
    cfg.data["context_window"] = 0
    root = RESULTS_ROOT / "memoryagentbench"
    save(root / f"{args.task}-manifest.json", {"provider": "ustc", "model": MODEL,
        "source_revision": subprocess.check_output(["git", "-C", str(args.source), "rev-parse", "HEAD"], text=True).strip(),
        "dataset_sha256": hashlib.sha256(data.read_bytes()).hexdigest(),
        "dataset_revision": "7ea066982b140a19337e17e60d45d4076e042faf",
        "split": split, "task": args.task, "sources": [r["metadata"]["source"] for r in rows], "histories": len(rows),
        "questions": sum(len(r["questions"][:args.question_limit]) for r in rows),
        "conditions": ["full", "incremental"], "chunk_tokens": 4096,
        "tokenizer": "官方本地 gpt-4o-mini 分词器，仅分词，不调用该模型",
        "verify_only": args.verify_only,
        "auto_compaction": False,
        "judge": "LongMemEval 与摘要使用官方裁判提示、USTC deepseek-flash；其余使用官方程序评分。超过供应商输入上限的完整历史不能算作能力零分。",
        "protocol": "官方分块、记忆及查询模板、程序评分；原生 ChatTree 提示与生成参数。每块事实后加保留边界，连续压缩同一会话；各问题使用独立会话。非官方智能体榜单复现。"})
    for row_index, row in enumerate(rows):
        name = row["metadata"]["source"]
        directory = root / args.task / name.replace("*", "_star") / str(row_index)
        chunks = evaluator.chunk_text_into_sentences(row["context"], chunk_size=4096)
        assert chunks and all(chunks)
        template = templates.get_template(name, "memorize", "Long_context_agent")
        system = templates.get_template(name, "system", "Long_context_agent")
        query_template = templates.get_template(name, "query", "Long_context_agent")
        full = memory_messages(system + "\n" + template.format(context=row["context"], time_stamp=""))
        save(directory / "chunks.json", chunks)
        manager = make_manager(directory / "memory-runtime")
        workspace = directory / "workspace"
        workspace.mkdir(parents=True, exist_ok=True)
        conversation = manager.create_conversation(name, workspace={"cwd": str(workspace), "workspace_roots": [str(workspace)]})
        try:
            for index, chunk in enumerate(chunks):
                messages = memory_messages(system + "\n" + template.format(context=chunk, time_stamp=""))
                await import_chattree_history(manager, conversation, messages)
                if args.verify_only:
                    continue
                started = time.perf_counter()
                result = await manager.compact_conversation(conversation.metadata["id"], model_id=MODEL, provider_id="ustc")
                assert result["summary"].strip()
                conversation = manager.get_conversation(conversation.metadata["id"])
                runs = manager.run_manager.list_runs(conversation.metadata["id"])
                assert all(r["status"] == "completed" for r in runs)
                save(directory / f"compact-{index}.json", {"result": result, "elapsed_seconds": time.perf_counter() - started,
                    "runs": runs, "records": {r["run_id"]: manager.run_manager.read_records(r["run_id"]) for r in runs}})
            context = manager._prepare_messages_for_api_with_conversation(conversation)
            incremental = [{"role": m["role"], "content": m["content"]} for m in context]
            save(directory / "memory.json", {"chunks": len(chunks), "verify_only": args.verify_only,
                "conversation_id": conversation.metadata["id"], "context": incremental})
        finally:
            await manager.run_manager.close()
        if args.verify_only:
            assert len(incremental) == len(chunks) * 4
            answer = row["answers"][0]
            exact = answer if isinstance(answer, str) else answer[0]
            if args.task == "recsys":
                mapping = json.loads((args.data / "processed_data/Recsys_Redial/entity2id.json").read_text(encoding="utf-8"))
                exact = evaluator.extract_movie_name(next(k for k, v in mapping.items() if v == int(exact)))
            metrics, _ = evaluator.post_process({"output": exact}, answer, {"sub_dataset": name})
            assert metrics["recsys_recall@5" if args.task == "recsys" else "exact_match"] == 1
            save(directory / "verification.json", {"append_history": True, "chunks": len(chunks),
                "messages": len(incremental), "official_positive_score": metrics, "model_requests": 0})
            continue
        for index, (question, answer) in enumerate(list(zip(row["questions"], row["answers"]))[:args.question_limit]):
            for condition, history in [("full", full), ("incremental", incremental)]:
                dest = directory / str(index) / condition
                manager = make_manager(dest / "runtime")
                try:
                    conv = manager.create_conversation(f"{name}-{index}-{condition}",
                        workspace={"cwd": str(workspace), "workspace_roots": [str(workspace)]})
                    await import_chattree_history(manager, conv, history)
                    trace = await native_turn(manager, conv, query_template.format(question=question), dest / "trace.json")
                    assert trace["runs"] and all(r["status"] == "completed" for r in trace["runs"])
                    metrics, details = evaluator.post_process({"output": trace["answer"]}, answer, {"sub_dataset": name})
                    if "longmemeval" in name or "infbench_sum" in name:
                        metrics.update(await judge_answer(provider, args.source, row, index, trace["answer"], dest))
                    save(dest / "result.json", {"status": "completed", "condition": condition, "metrics": metrics,
                        "details": details, "question": question, "reference": answer, "answer": trace["answer"]})
                    print(json.dumps({"source": name, "question": index, "condition": condition, "metrics": metrics}), flush=True)
                finally:
                    await manager.run_manager.close()


if __name__ == "__main__":
    asyncio.run(main())
