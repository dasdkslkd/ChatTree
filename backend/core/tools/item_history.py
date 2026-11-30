"""监督历史的无编号条目视图；分页位置留在游标中，事实仍来自既有投影。"""
from __future__ import annotations

import base64
import json
from typing import Any

from ..chat.canonical_reader import messages_by_node
from ..transcript import TranscriptAssembler


def _json(value: Any) -> str:
    return json.dumps(value, ensure_ascii=False, separators=(",", ":"))


def _brief(value: Any, length: int = 160, *, tail: bool = False) -> str:
    text = value if isinstance(value, str) else _json(value)
    text = text.strip()
    if len(text) <= length:
        return text
    return "…" + text[-length:] if tail else text[:length] + "…"


def _object(text: str) -> dict:
    try:
        value = json.loads(text)
        return value if isinstance(value, dict) else {}
    except (ValueError, TypeError):
        return {}


class ItemHistory:
    """一次读取中的投影缓存和有界输出，不保存新的历史或摘要。"""

    def __init__(self, context: dict, parent: dict, streams: list, runs: list):
        self.manager = context["chat_manager"]
        self.parent = parent
        self.streams = streams
        self.runs = runs
        self.assembler = TranscriptAssembler(self.manager.chat_repository.persistence)
        self.turns: dict[str, list[dict]] = {}
        self.results: dict[str, str] = {}
        self.arguments: dict[str, dict[str, dict]] = {}
        self.commands: dict[str, dict] = {}
        # 活动投影由调用方在事件循环中捕获；工作线程只读取已结束命令。
        self.live_commands = context.get("history_commands", {})

    def _entries(self, node: str) -> list[dict]:
        if node in self.turns:
            return self.turns[node]
        turn = self.assembler.read_turns(self.parent["id"], node, self.streams)["data"]
        entries = []
        if turn and turn[0]["id"] == node:
            for item in turn[0]["items"]:
                kind = item["type"]
                if kind in {"user_message", "assistant_answer"}:
                    entries.append({"kind": "user" if kind == "user_message" else "answer",
                                    "text": item["content"], "mutable": item.get("status") == "streaming"})
                elif kind == "sidebar_notification":
                    entries.append({"kind": "note", "text": "**侧边对话转达**\n\n" + item["content"], "mutable": False})
                elif kind == "assistant_process":
                    for block in item["blocks"]:
                        if block["type"] == "content":
                            entries.append({"kind": "note", "text": block["content"], "mutable": bool(block.get("streaming"))})
                        elif block["type"] == "tool_call":
                            entries.append({"kind": "tool", "block": block, "run": item.get("run_id")})
                elif kind in {"plan_question", "plan_approval", "tool_approval", "compact", "prune_summary", "task_notification"}:
                    body = {k: v for k, v in item.items() if k not in {"type", "id"} and not k.endswith("_id")}
                    entries.append({"kind": "event", "event": kind, "text": _json(body)})
        self.turns[node] = entries
        return entries

    def _args(self, node: str, entry: dict, full: bool) -> dict:
        block = entry["block"]
        preview = _object(block["args_preview"])
        if not full and preview:
            return preview
        if node not in self.arguments:
            self.arguments[node] = {
                call["id"]: _object(call["function"]["arguments"])
                for message in messages_by_node(self.manager.chat_repository, self.parent["id"], [node]).get(node, [])
                for call in message.get("tool_calls", [])
            }
        return self.arguments[node].get(block["tool_call_id"], preview)

    def _output(self, block: dict) -> str:
        key = block.get("tool_result_id")
        if not key:
            return ""
        if key not in self.results:
            result = self.manager.run_manager.repository.get_tool_result_slice(self.parent["id"], key, offset=0, limit=None)
            self.results[key] = result["content"] if result else ""
        return self.results[key]

    def _command(self, args: dict, result: dict) -> tuple[str | None, dict]:
        command_id = args.get("command_run_id") or result.get("command_run_id")
        if not command_id:
            return None, result
        if command_id not in self.commands:
            frozen = self.live_commands.get(command_id)
            run = frozen["run"] if frozen else self.manager.run_manager.get_run(command_id)
            if not run or run["conversation_id"] != self.parent["id"] or run["kind"] != "command":
                raise ValueError("命令不属于绑定主对话")
            projection = frozen if frozen else self.manager.run_manager.timeline_snapshot(command_id)
            snapshot = projection["state"]
            self.commands[command_id] = {
                **((snapshot.get("run_result") or {}).get("data") or {}),
                **snapshot.get("command_output", {}), "status": run["status"],
                "command": run["metadata"].get("command", ""),
                "_revision": projection["revision"],
            }
        return command_id, self.commands[command_id]

    def _render(self, node: str, index: int, options: dict) -> tuple[dict | None, bool, list]:
        entries = self._entries(node)
        entry = entries[index]
        kind = entry["kind"]
        full = options.get("view") == "detail"
        version = [kind, len(entry.get("text", "")), bool(entry.get("mutable"))]
        if options.get("kind") and kind != options["kind"]:
            return None, False, version
        if kind != "tool":
            if options.get("tool"):
                return None, False, version
            text = entry["text"]
            if options.get("match") and options["match"] not in text:
                return None, False, version
            if kind == "note" and not full and options.get("kind") != "note":
                notes = [i for i, e in enumerate(entries) if e["kind"] == "note"]
                if index != notes[-1]:
                    return None, False, version
                repeated = sum(entries[i]["text"] == text for i in notes)
                row = {"note": _brief(text, 100, tail=True)}
                if repeated > 1:
                    row["repeated"] = repeated
                if len(notes) > repeated:
                    row["folded"] = len(notes) - repeated
                return row, bool(entry.get("mutable")), version
            if kind == "event":
                return {entry["event"]: _object(text) if full else _brief(text)}, False, version
            return {kind: text if full or kind == "user" else _brief(text, 400)}, bool(entry.get("mutable")), version

        block = entry["block"]
        name = block["tool_name"]
        version = [block["status"]]
        args = self._args(node, entry, full or bool(options.get("match")))
        if options.get("tool") and name != options["tool"]:
            return None, False, version
        if options.get("match") and options["match"] not in _json(args):
            return None, False, version
        output = (self._output(block) if full or name not in {"read", "edit", "write", "patch"}
                  or block["status"] == "error" else block.get("result_preview") or "")
        result = _object(output)
        error = result.get("error")
        mutable = block["status"] not in {"complete", "error"}
        if name in {"shell", "wait_command"}:
            command_id, command = self._command(args, result)
            if command_id and not full and not options.get("tool"):
                # 同一轮的启动和等待共用一条命令事实；详细读取仍保留原调用。
                for earlier in entries[:index]:
                    if earlier["kind"] == "tool" and earlier["block"]["tool_name"] in {"shell", "wait_command"}:
                        earlier_args = self._args(node, earlier, False)
                        earlier_result = _object(self._output(earlier["block"]))
                        if (earlier_args.get("command_run_id") or earlier_result.get("command_run_id")) == command_id:
                            return None, False, version
            label = args.get("command") or command.get("command") or "wait"
            row = {name: label if full else _brief(label)}
            if command.get("exit_code") is not None:
                row["exit"] = command["exit_code"]
            elif command.get("status") not in {None, "completed"}:
                row["state"] = command["status"]
            elif mutable:
                row["state"] = block["status"]
            duration = command.get("duration_seconds")
            if duration is not None and duration >= 1:
                row["seconds"] = round(duration, 1)
            if full:
                for source, target in (("stdout", "out"), ("stderr", "err")):
                    if command.get(source):
                        row[target] = command[source]
            else:
                streams = dict.fromkeys(str(command.get(key) or "") for key in ("stdout", "stderr"))
                lines = [line.rstrip() for stream in streams for line in stream.splitlines()
                         if line.strip() and not set(line.strip()) <= set("-=*_ ")]
                if lines:
                    row["out"] = _brief("\n".join(lines), 240, tail=True)
            if error and not row.get("out") and not row.get("err") and "exit" not in row:
                row["error"] = error if full else _brief(error)
            waits = 0
            if command_id:
                waits = sum(e["kind"] == "tool" and e["block"]["tool_name"] == "wait_command"
                            and self._args(node, e, False).get("command_run_id") == command_id for e in entries)
                if waits > 1 and not full:
                    row["waits"] = waits
            version.extend([command.get("status"), command.get("_revision"), waits])
            return row, mutable or command.get("status") in {"queued", "running", "stopping"}, version

        if full:
            return {name: args, **({"output": output} if output else {})}, mutable, version
        target = args.get("path") or args.get("command") or args.get("pattern") or args.get("query") or args.get("url") or args.get("status") or args.get("action")
        if name == "read" and args.get("targets"):
            target = ", ".join(t["path"] for t in args["targets"])
        if name == "read" and args.get("start_line"):
            start = args["start_line"]
            target = f"{target}:{start}" + (f"-{start + args['line_count'] - 1}" if args.get("line_count") else "")
        if not target:
            target = {k: v for k, v in args.items() if k not in {"id", "content", "old_text", "new_text"} and not k.endswith("_id")}
        row = {name: _brief(target) if target else ""}
        if name == "get_goal" and isinstance(result.get("goal"), dict):
            row[name] = result["goal"]["status"]
        if name in {"edit", "write", "patch"} and args.get("operation"):
            row["action"] = args["operation"]
        if error:
            row["error"] = _brief(error)
        elif mutable:
            row["state"] = block["status"]
        elif block["status"] == "error":
            row["error"] = _brief(output)
        elif name not in {"read", "edit", "write", "patch", "get_goal", "update_goal"}:
            facts = {k: result[k] for k in ("count", "total_matches", "truncated") if k in result and result[k] is not False}
            row.update(facts)
            if isinstance(result.get("files"), list):
                row["files"] = result["files"][:5]
                if len(result["files"]) > 5:
                    row["omitted"] = len(result["files"]) - 5
            elif isinstance(result.get("matches"), list):
                row["matches"] = [_brief(match, 100) for match in result["matches"][:3]]
                if len(result["matches"]) > 3:
                    row["omitted"] = len(result["matches"]) - 3
            elif output and not result:
                row["out"] = _brief(output, 160, tail=True)
        return row, mutable, version

    def read(self, options: dict) -> str:
        with self.assembler.persistence.connect() as conn:
            branch = [str(node["id"]) for node in self.assembler._load_branch(conn, self.parent["id"], self.parent["current_node_id"])]
        if options.get("cursor"):
            try:
                frame = json.loads(base64.urlsafe_b64decode(options["cursor"] + "=" * (-len(options["cursor"]) % 4)))
                if any(len(point) != 3 or point[0] not in branch or any(type(v) is not int or v < 0 for v in point[1:])
                       for point in (frame["s"], frame["e"])):
                    raise ValueError()
            except (ValueError, KeyError, TypeError):
                raise ValueError("历史游标无效或不属于绑定主分支") from None
        else:
            offset = int(options.get("turn", 0))
            if offset >= len(branch):
                raise ValueError("指定轮次不存在")
            point = [branch[-1 - offset], 0, 0]
            frame = {"s": point, "e": point, "w": []}
        direction = options.get("direction", "next")
        if direction == "newer" and options.get("view") == "detail":
            raise ValueError("增量检查使用 compact；需要原始证据时请用 current 和 detail 展开该页")
        start = list(frame["s"] if direction == "current" else frame["e"])
        if direction == "current":
            start[2] = 0
        bound = frame.get("b")
        if "turn" in options and not options.get("cursor"):
            bound = start[0]
        if direction == "older":
            position = branch.index(frame["s"][0])
            start = [branch[max(0, position - 1)], 0, 0]
            bound = start[0]
        if direction == "newer":
            bound = None
        rows, watches = [], []
        page_start = list(start)
        limit = int(options.get("limit", 20))
        end = list(start)

        partial = frame.get("p") if direction == "next" else None

        def encode(items, next_point, watched, more, part=None):
            state = {"s": page_start, "e": next_point, "w": watched}
            if bound:
                state["b"] = bound
            if part is not None:
                state["p"] = part
            cursor = base64.urlsafe_b64encode(_json(state).encode("utf-8")).decode("ascii").rstrip("=")
            state = next((r["status"] for r in self.runs if r["kind"] == "chat" and r.get("target_node_id") in branch), "idle")
            return _json({"state": state,
                          "items": items, "page": {"cursor": cursor, "more": more}})

        if direction == "newer":
            for number, (node, index, previous) in enumerate(frame["w"]):
                if node not in branch or index >= len(self._entries(node)):
                    continue
                row, mutable, version = self._render(node, index, options)
                if row is not None and version != previous:
                    if not rows:
                        page_start = [node, index, 0]
                    candidate = {**row, "updated": True}
                    remaining = frame["w"][number:]
                    pending = watches + ([[node, index, version]] if mutable else []) + remaining[1:]
                    if len(encode(rows + [candidate], end, pending, False).encode("utf-8")) > 8000 or len(rows) >= limit:
                        return encode(rows, end, watches + remaining, True)
                    rows.append(candidate)
                if mutable:
                    watches.append([node, index, version])
        else:
            watches = frame["w"]

        position = branch.index(start[0])
        more = False
        stop = branch.index(bound) + 1 if bound else len(branch)
        while position < stop:
            node = branch[position]
            entries = self._entries(node)
            index = start[1] if node == start[0] else 0
            while index < len(entries):
                offset = start[2] if node == start[0] and index == start[1] else 0
                end = [node, index, offset]
                row, mutable, version = self._render(node, index, options)
                if row is None:
                    index += 1
                    continue
                if len(rows) >= limit:
                    more = True
                    break
                watched = [w for w in watches if w[:2] != [node, index]]
                if mutable:
                    watched.append([node, index, version])
                next_point = [node, index + 1, 0]
                if not offset and len(encode(rows + [row], next_point, watched, False).encode("utf-8")) <= 8000:
                    rows.append(row)
                    watches = watched
                    end = next_point
                    index += 1
                    continue
                if rows:
                    more = True
                    break
                # 用户正文和详细原文按字符分段交付，不用摘要替代，也不删除超预算条目。
                key = "user" if entries[index]["kind"] == "user" else "detail"
                text = row["user"] if key == "user" else _json(row)
                stamp = [len(text), version]
                if offset and partial is not None and partial != stamp:
                    raise ValueError("分段原文已更新，请使用 current 从该条目开头重新读取")
                low, high, fitted = 1, len(text) - offset, 0
                while low <= high:
                    length = (low + high) // 2
                    point = [node, index, offset + length] if offset + length < len(text) else next_point
                    part = {key: text[offset:offset + length], "continued": True}
                    if len(encode([part], point, watched, False, stamp if point[2] else None).encode("utf-8")) <= 8000:
                        fitted = length
                        low = length + 1
                    else:
                        high = length - 1
                if not fitted:
                    raise ValueError("历史游标超过分页预算，请重新读取或缩小页大小")
                end = [node, index, offset + fitted] if offset + fitted < len(text) else next_point
                rows.append({key: text[offset:offset + fitted], "continued": True})
                watches = watched
                more = end[1] == index or end[1] < len(entries) or position + 1 < stop
                return encode(rows, end, watches, more, stamp if end[2] else None)
            if more:
                break
            end = [node, len(entries), 0]
            position += 1
        return encode(rows, end, watches, more)
