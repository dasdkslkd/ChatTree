from __future__ import annotations

import json
import uuid
from contextlib import suppress
from typing import Any

from backend.core.model.usage import add_usage, estimated_usage

from .database import SQLitePersistence


_UNSET = object()
_SUBTREE = """
    WITH RECURSIVE subtree(id, parent_id, depth) AS (
        SELECT id, parent_id, depth FROM nodes WHERE conversation_id = ? AND id = ?
        UNION ALL
        SELECT n.id, n.parent_id, n.depth FROM nodes AS n
        JOIN subtree AS s ON n.parent_id = s.id WHERE n.conversation_id = ?
    )
"""


class ChatRepository:
    """只持久化对话与节点结构；运行内容统一来自 V3 run records。"""

    def __init__(self, persistence: SQLitePersistence) -> None:
        self.persistence = persistence

    def create_conversation(
        self,
        title: str = "",
        *,
        conversation_id: str | None = None,
        provider_id: str | None = None,
        model_id: str | None = None,
        workspace: dict[str, Any] | None = None,
        reasoning_effort: str | None = None,
        thinking_enabled: bool | None = None,
        multi_agent_mode: str | None = None,
        sidebar_parent_id: str | None = None,
        supervised: bool = False,
    ) -> str:
        conversation_id = conversation_id or str(uuid.uuid4())
        with self.persistence.connect() as conn:
            conn.execute(
                """
                INSERT INTO conversations (
                  id, title, provider_id, model_id, reasoning_effort,
                  thinking_enabled, multi_agent_mode, workspace_json, settings_json,
                  created_at, updated_at
                )
                VALUES (
                  ?, ?, ?, ?, ?, ?, COALESCE(?, 'explicit_request_only'), ?, ?,
                  strftime('%s', 'now'), strftime('%s', 'now')
                )
                """,
                (
                    conversation_id,
                    title,
                    provider_id,
                    model_id,
                    reasoning_effort,
                    None if thinking_enabled is None else int(bool(thinking_enabled)),
                    multi_agent_mode,
                    self._json_field(workspace),
                    self._json_field({"sidebar_parent_id": sidebar_parent_id, "supervised": supervised}),
                ),
            )
        return conversation_id

    def ensure_conversation(
        self,
        conversation_id: str,
        *,
        title: str = "",
        provider_id: str | None = None,
        model_id: str | None = None,
        workspace: dict[str, Any] | None = None,
        reasoning_effort: str | None = None,
        thinking_enabled: bool | None = None,
        multi_agent_mode: str | None = None,
        sidebar_parent_id: str | None = None,
        supervised: bool = False,
        dialogue_history_only: bool = False,
    ) -> str:
        """首次保存设置标题；已有标题只通过显式标题更新写入。"""
        with self.persistence.connect() as conn:
            cursor = conn.execute(
                """
                INSERT INTO conversations (
                  id, title, provider_id, model_id, reasoning_effort,
                  thinking_enabled, multi_agent_mode, workspace_json, settings_json,
                  created_at, updated_at
                )
                VALUES (
                  ?, ?, ?, ?, ?, ?, COALESCE(?, 'explicit_request_only'), ?, ?,
                  strftime('%s', 'now'), strftime('%s', 'now')
                )
                ON CONFLICT(id) DO UPDATE SET
                  provider_id = COALESCE(excluded.provider_id, conversations.provider_id),
                  model_id = COALESCE(excluded.model_id, conversations.model_id),
                  reasoning_effort = excluded.reasoning_effort,
                  thinking_enabled = excluded.thinking_enabled,
                  multi_agent_mode = COALESCE(excluded.multi_agent_mode, conversations.multi_agent_mode),
                  workspace_json = COALESCE(excluded.workspace_json, conversations.workspace_json),
                  settings_json = json_patch(COALESCE(conversations.settings_json, '{}'),
                                             json_remove(excluded.settings_json, '$.dialogue_history_only')),
                  updated_at = strftime('%s', 'now')
                WHERE conversations.deleted_at IS NULL
                """,
                (
                    conversation_id,
                    title,
                    provider_id,
                    model_id,
                    reasoning_effort,
                    None if thinking_enabled is None else int(bool(thinking_enabled)),
                    multi_agent_mode,
                    self._json_field(workspace),
                    self._json_field({"sidebar_parent_id": sidebar_parent_id, "supervised": supervised,
                                      "dialogue_history_only": dialogue_history_only}),
                ),
            )
        if not cursor.rowcount:
            raise KeyError(conversation_id)
        return conversation_id

    def get_conversation(self, conversation_id: str) -> dict[str, Any]:
        with self.persistence.connect() as conn:
            row = conn.execute(
                "SELECT * FROM conversations WHERE id = ? AND deleted_at IS NULL", (conversation_id,)
            ).fetchone()
        if row is None:
            raise KeyError(conversation_id)
        return dict(row)

    def list_conversations(self, *, sidebar_parent_id: str | None = None) -> list[dict[str, Any]]:
        with self.persistence.connect() as conn:
            rows = conn.execute(
                """
                SELECT conversations.*, COUNT(nodes.id) AS node_count
                FROM conversations
                LEFT JOIN nodes ON nodes.conversation_id = conversations.id
                WHERE conversations.deleted_at IS NULL
                  AND json_extract(conversations.settings_json, '$.sidebar_parent_id') IS ?
                GROUP BY conversations.id
                ORDER BY conversations.updated_at DESC, conversations.created_at DESC
                """,
                (sidebar_parent_id,),
            ).fetchall()
        result: list[dict[str, Any]] = []
        for row in rows:
            item = dict(row)
            item["workspace"] = self._json_object(item.pop("workspace_json", None))
            settings = self._json_object(item.pop("settings_json", None)) or {}
            item["supervised"] = bool(settings.get("supervised"))
            item["supervision_locked"] = bool(settings.get("supervision_locked"))
            item["dialogue_history_only"] = bool(settings.get("dialogue_history_only"))
            result.append(item)
        return result

    def update_conversation(
        self,
        conversation_id: str,
        *,
        title: Any = _UNSET,
        provider_id: Any = _UNSET,
        model_id: Any = _UNSET,
        reasoning_effort: Any = _UNSET,
        thinking_enabled: Any = _UNSET,
        multi_agent_mode: Any = _UNSET,
        workspace: Any = _UNSET,
        current_node_id: Any = _UNSET,
        require_untitled: bool = False,
    ) -> bool:
        assignments = ["updated_at = strftime('%s', 'now')"]
        values: list[Any] = []
        fields = {
            "title": title,
            "provider_id": provider_id,
            "model_id": model_id,
            "reasoning_effort": reasoning_effort,
            "thinking_enabled": (
                _UNSET
                if thinking_enabled is _UNSET
                else None
                if thinking_enabled is None
                else int(bool(thinking_enabled))
            ),
            "multi_agent_mode": multi_agent_mode,
            "workspace_json": (
                self._json_field(workspace) if workspace is not _UNSET else _UNSET
            ),
            "current_node_id": current_node_id,
        }
        for column, value in fields.items():
            if value is _UNSET:
                continue
            assignments.append(f"{column} = ?")
            values.append(value)
        title_condition = " AND title = ''" if require_untitled else ""
        with self.persistence.connect() as conn:
            cursor = conn.execute(
                f"UPDATE conversations SET {', '.join(assignments)} WHERE id = ? AND deleted_at IS NULL{title_condition}",
                (*values, conversation_id),
            )
        return cursor.rowcount > 0

    def delete_conversation(self, conversation_id: str) -> bool:
        with self.persistence.connect() as conn:
            row = conn.execute("SELECT settings_json FROM conversations WHERE id = ?", (conversation_id,)).fetchone()
            settings = json.loads(row[0] or "{}") if row else {}
            if settings.get("supervised") and settings.get("sidebar_parent_id"):
                parent = conn.execute("SELECT deleted_at FROM conversations WHERE id = ?", (settings["sidebar_parent_id"],)).fetchone()
                if parent and parent[0] is None:
                    raise ValueError("监督侧栏固定绑定主对话，不能单独删除或刷新")
            cursor = conn.execute(
                "UPDATE conversations SET deleted_at = strftime('%s','now') "
                "WHERE (id = ? OR json_extract(settings_json, '$.sidebar_parent_id') = ?) "
                "AND deleted_at IS NULL", (conversation_id, conversation_id),
            )
        return cursor.rowcount > 0

    def discard_sidebar_conversations(self) -> int:
        """侧边会话仅在当前服务生命周期内保留，启动时交给既有回收流程。"""
        with self.persistence.connect() as conn:
            cursor = conn.execute(
                "UPDATE conversations SET deleted_at = strftime('%s','now') "
                "WHERE json_extract(settings_json, '$.sidebar_parent_id') IS NOT NULL "
                "AND COALESCE(json_extract(settings_json, '$.supervised'), 0) = 0 AND deleted_at IS NULL"
            )
        return cursor.rowcount

    def create_node(
        self,
        conversation_id: str,
        parent_id: str | None,
        child_order: int = 0,
        node_id: str | None = None,
        focus: bool = True,
    ) -> str:
        node_id = node_id or str(uuid.uuid4())
        if parent_id in {"", "None"}:
            parent_id = None
        with self.persistence.connect() as conn:
            self.create_node_in_connection(
                conn,
                conversation_id=conversation_id,
                node_id=node_id,
                parent_id=parent_id,
                child_order=child_order,
                focus=focus,
            )
        return node_id

    @classmethod
    def create_node_in_connection(
        cls,
        conn: Any,
        *,
        conversation_id: str,
        node_id: str,
        parent_id: str | None,
        child_order: int = 0,
        focus: bool = True,
    ) -> None:
        conversation = conn.execute(
            "SELECT root_node_id, settings_json FROM conversations WHERE id = ? AND deleted_at IS NULL",
            (conversation_id,),
        ).fetchone()
        if conversation is None:
            raise KeyError(conversation_id)
        existing = conn.execute(
            "SELECT id FROM nodes WHERE conversation_id = ? AND id = ?",
            (conversation_id, node_id),
        ).fetchone()
        if existing is not None:
            if focus:
                cls._focus_node(conn, conversation_id, node_id)
            return
        if (
            parent_id is None
            and conversation["root_node_id"] is not None
            and str(conversation["root_node_id"]) != node_id
        ):
            raise ValueError(f"Conversation {conversation_id} already has a root node")
        depth = 0
        if parent_id is not None:
            parent = conn.execute(
                "SELECT depth FROM nodes WHERE conversation_id = ? AND id = ?",
                (conversation_id, parent_id),
            ).fetchone()
            if parent is None:
                raise KeyError(parent_id)
            if json.loads(conversation["settings_json"] or "{}").get("supervised") and conn.execute(
                "SELECT 1 FROM nodes WHERE conversation_id = ? AND parent_id = ?", (conversation_id, parent_id),
            ).fetchone():
                raise ValueError("实验模式只允许线性追加，不能从历史节点创建分支")
            depth = int(parent["depth"]) + 1
        conn.execute(
            """
            INSERT INTO nodes (
              id, conversation_id, parent_id, child_order, depth,
              created_at, updated_at
            )
            VALUES (?, ?, ?, ?, ?, strftime('%s', 'now'), strftime('%s', 'now'))
            """,
            (node_id, conversation_id, parent_id, int(child_order), depth),
        )
        if parent_id is None:
            conn.execute(
                """
                UPDATE conversations
                SET root_node_id = ?, current_node_id = ?, updated_at = strftime('%s', 'now')
                WHERE id = ?
                """,
                (node_id, node_id, conversation_id),
            )
        elif focus:
            cls._focus_node(conn, conversation_id, node_id)

    def ensure_node(
        self,
        conversation_id: str,
        node_id: str,
        parent_id: str | None,
        child_order: int = 0,
        focus: bool = True,
    ) -> str:
        return self.create_node(
            conversation_id,
            parent_id,
            child_order=child_order,
            node_id=node_id,
            focus=focus,
        )

    def reparent_node(self, conversation_id: str, node_id: str, parent_id: str) -> None:
        """将预留节点接到压缩节点下，并同步整棵子树的深度。"""
        with self.persistence.connect() as conn:
            conn.execute(
                """
                WITH RECURSIVE subtree(id, depth) AS (
                  SELECT ?, depth + 1 FROM nodes
                  WHERE conversation_id = ? AND id = ?
                  UNION ALL
                  SELECT n.id, s.depth + 1 FROM nodes AS n
                  JOIN subtree AS s ON n.parent_id = s.id
                  WHERE n.conversation_id = ?
                )
                UPDATE nodes
                SET parent_id = CASE WHEN id = ? THEN ? ELSE parent_id END,
                    depth = (SELECT depth FROM subtree WHERE subtree.id = nodes.id)
                WHERE conversation_id = ? AND id IN (SELECT id FROM subtree)
                """,
                (node_id, conversation_id, parent_id, conversation_id,
                 node_id, parent_id, conversation_id),
            )

    def list_nodes(self, conversation_id: str, *, tip_node_id: str | None = None) -> list[dict[str, Any]]:
        self.get_conversation(conversation_id)
        # 节点投影依赖祖先的用量与权限，但不依赖兄弟分支的运行历史。
        branch = "" if tip_node_id is None else """
            WITH RECURSIVE branch(id, parent_id) AS (
                SELECT id, parent_id FROM nodes WHERE conversation_id = ? AND id = ?
                UNION ALL
                SELECT n.id, n.parent_id FROM nodes AS n
                JOIN branch AS b ON n.id = b.parent_id
                WHERE n.conversation_id = ?
            )
        """
        params = (conversation_id,) if tip_node_id is None else (
            conversation_id, tip_node_id, conversation_id, conversation_id,
        )
        with self.persistence.connect() as conn:
            rows = conn.execute(
                branch + """
                SELECT * FROM nodes
                WHERE conversation_id = ?
                """ + (" AND id IN (SELECT id FROM branch)" if tip_node_id is not None else "") + """
                ORDER BY depth, child_order, created_at, id
                """,
                params,
            ).fetchall()
            facts = conn.execute(
                branch + """
                SELECT nr.node_id, nr.ordinal, rr.record_index,
                       rr.record_type, rr.payload_json
                FROM node_runs AS nr
                JOIN runs AS r ON r.id = nr.run_id AND r.committed_at IS NOT NULL
                JOIN run_records AS rr ON rr.run_id = nr.run_id
                WHERE nr.conversation_id = ?
                """ + (" AND nr.node_id IN (SELECT id FROM branch)" if tip_node_id is not None else "") + """
                  AND rr.record_type IN ('run_opened', 'permission_mode_changed', 'message_committed', 'usage_committed')
                ORDER BY nr.node_id, nr.ordinal, rr.record_index
                """,
                params,
            ).fetchall()
            child_rows = rows if tip_node_id is None else conn.execute(
                branch + """
                SELECT id, parent_id FROM nodes
                WHERE conversation_id = ? AND parent_id IN (SELECT id FROM branch)
                ORDER BY depth, child_order, created_at, id
                """, params,
            ).fetchall()
        node_facts: dict[str, list[tuple[str, dict[str, Any]]]] = {}
        for row in facts:
            node_facts.setdefault(str(row["node_id"]), []).append(
                (str(row["record_type"]), json.loads(str(row["payload_json"])))
            )
        nodes = [dict(row) for row in rows]
        children: dict[str, list[str]] = {str(node["id"]): [] for node in nodes}
        for node in child_rows:
            parent_id = node["parent_id"]
            if parent_id in children:
                children[str(parent_id)].append(str(node["id"]))

        projected: dict[str, dict[str, Any]] = {}
        for node in nodes:
            node_id = str(node["id"])
            model_id = None
            provider_id = None
            permission_mode = None
            task_context_mode = None
            turn_usage = estimated_usage(0)
            active_context_usage = None
            for record_type, payload in node_facts.get(node_id, []):
                if record_type == "run_opened":
                    context = payload.get("context") or {}
                    model_id = context.get("model_id") or model_id
                    provider_id = context.get("provider_id") or provider_id
                    permission_mode = context.get("permission_mode") or permission_mode
                    task_context_mode = context.get("task_context_mode") or task_context_mode
                elif record_type == "permission_mode_changed":
                    permission_mode = payload["permission_mode"]
                elif record_type == "message_committed":
                    usage = payload.get("usage")
                    if isinstance(usage, dict) and usage:
                        if payload.get("role") == "assistant" or payload.get("subtype") == "compact_boundary":
                            turn_usage = add_usage(turn_usage, usage)
                        if payload.get("subtype") != "compact_boundary":
                            active_context_usage = dict(usage)
                elif record_type == "usage_committed":
                    turn_usage = add_usage(turn_usage, payload["usage"])
            parent_key = str(node.get("parent_id") or "")
            parent = projected.get(parent_key)
            branch_usage = add_usage(
                (parent or {}).get("branch_usage_info"), turn_usage
            )
            if active_context_usage is None:
                active_context_usage = dict(
                    ((parent or {}).get("usage") or {}).get("active_context_usage")
                    or estimated_usage(0)
                )
            item = dict(node)
            item.update({
                "children_ids": children[node_id],
                "parent_id": node.get("parent_id") or "None",
                "timestamp": int(node.get("created_at") or 0),
                "model_id": model_id,
                "provider_id": provider_id,
                "tool_permission_mode": permission_mode,
                "task_context_mode": task_context_mode
                or ((parent or {}).get("task_context_mode") if parent else None)
                or "attached",
                "total_tokens": int(branch_usage.get("total_tokens") or 0),
                "branch_usage_info": branch_usage,
                "usage": {
                    "turn_usage": turn_usage,
                    "branch_usage": branch_usage,
                    "active_context_usage": active_context_usage,
                },
            })
            projected[node_id] = item
        return list(projected.values())

    def descendant_node_ids(self, conversation_id: str, node_id: str) -> list[str]:
        with self.persistence.connect() as conn:
            return [str(row[0]) for row in conn.execute(
                _SUBTREE + "SELECT id FROM subtree", (conversation_id, node_id, conversation_id),
            )]

    def delete_node(self, conversation_id: str, node_id: str) -> dict[str, str | None] | None:
        with self.persistence.connect() as conn:
            conn.execute("BEGIN IMMEDIATE")
            conversation = conn.execute(
                """
                SELECT COALESCE(n.id, c.root_node_id) AS current_node_id
                FROM conversations AS c
                LEFT JOIN nodes AS n ON n.conversation_id = c.id AND n.id = c.current_node_id
                WHERE c.id = ? AND c.deleted_at IS NULL
                """, (conversation_id,),
            ).fetchone()
            if conversation is None:
                return None
            params = (conversation_id, node_id, conversation_id)
            subtree = conn.execute(
                _SUBTREE + "SELECT id, parent_id FROM subtree ORDER BY depth DESC", params,
            ).fetchall()
            current_node_id = conversation["current_node_id"]
            parent_id = subtree[-1]["parent_id"] if subtree else None
            if subtree:
                # 节点被删除后，节点与运行的绑定会级联消失；必须先处理运行和附件引用。
                bound_runs = """
                    SELECT nr.run_id FROM subtree AS s
                    JOIN node_runs AS nr ON nr.conversation_id = ? AND nr.node_id = s.id
                    JOIN runs AS r ON r.id = nr.run_id AND r.committed_at IS NOT NULL
                """
                conn.execute(
                    _SUBTREE + f"""
                    INSERT OR IGNORE INTO pending_blob_reclaims (blob_id)
                    SELECT blob_id FROM run_blob_refs WHERE run_id IN ({bound_runs})
                    """, (*params, conversation_id),
                )
                conn.execute(
                    _SUBTREE + f"DELETE FROM runs WHERE id IN ({bound_runs})",
                    (*params, conversation_id),
                )
                if any(row["id"] == current_node_id for row in subtree):
                    current_node_id = parent_id
                conn.execute(
                    """
                    UPDATE conversations
                    SET current_node_id = ?,
                        root_node_id = CASE WHEN root_node_id = ? THEN NULL ELSE root_node_id END,
                        updated_at = strftime('%s', 'now')
                    WHERE id = ?
                    """, (current_node_id, node_id, conversation_id),
                )
                conn.executemany("DELETE FROM nodes WHERE id = ?", [(row["id"],) for row in subtree])
            return {
                "deleted_node_id": node_id,
                "new_current_node_id": current_node_id,
                "parent_node_id": parent_id,
            }

    def ensure_branch(
        self,
        conversation: Any,
        node_id: str,
        *,
        provider_id: str | None = None,
        model_id: str | None = None,
        focus_node_id: str | None = None,
    ) -> None:
        metadata = conversation.metadata
        self.ensure_conversation(
            metadata["id"],
            title=str(metadata.get("title") or ""),
            provider_id=provider_id or metadata.get("provider_id"),
            model_id=model_id or metadata.get("model_id"),
            reasoning_effort=metadata.get("reasoning_effort"),
            thinking_enabled=metadata.get("thinking_enabled"),
            multi_agent_mode=metadata.get("multi_agent_mode"),
            sidebar_parent_id=metadata.get("sidebar_parent_id"),
            supervised=bool(metadata.get("supervised")),
            dialogue_history_only=bool(metadata.get("dialogue_history_only")),
            workspace=(
                metadata.get("workspace")
                if isinstance(metadata.get("workspace"), dict)
                else None
            ),
        )
        for item in conversation.get_node_chain(node_id):
            parent_id = item.get("parent_id")
            if parent_id == "None":
                parent_id = None
            child_order = 0
            if parent_id and parent_id in conversation.nodes:
                siblings = conversation.nodes[parent_id].get("children_ids") or []
                with suppress(ValueError):
                    child_order = siblings.index(item["id"])
            self.ensure_node(
                metadata["id"],
                item["id"],
                parent_id,
                child_order=child_order,
                focus=item["id"] == focus_node_id,
            )

    def save(self, conversation: Any) -> None:
        if conversation.current_node_id:
            self.ensure_branch(
                conversation,
                conversation.current_node_id,
                provider_id=conversation.metadata.get("provider_id"),
                model_id=conversation.metadata.get("model_id"),
                focus_node_id=conversation.current_node_id,
            )
            return
        metadata = conversation.metadata
        self.ensure_conversation(
            metadata["id"],
            title=str(metadata.get("title") or ""),
            provider_id=metadata.get("provider_id"),
            model_id=metadata.get("model_id"),
            reasoning_effort=metadata.get("reasoning_effort"),
            thinking_enabled=metadata.get("thinking_enabled"),
            multi_agent_mode=metadata.get("multi_agent_mode"),
            sidebar_parent_id=metadata.get("sidebar_parent_id"),
            supervised=bool(metadata.get("supervised")),
            dialogue_history_only=bool(metadata.get("dialogue_history_only")),
            workspace=(
                metadata.get("workspace")
                if isinstance(metadata.get("workspace"), dict)
                else None
            ),
        )

    @staticmethod
    def _focus_node(conn: Any, conversation_id: str, node_id: str) -> None:
        conn.execute(
            """
            UPDATE conversations
            SET current_node_id = ?, updated_at = strftime('%s', 'now')
            WHERE id = ?
            """,
            (node_id, conversation_id),
        )

    @staticmethod
    def _json_field(value: Any) -> str | None:
        if value is None:
            return None
        return json.dumps(value, ensure_ascii=False, sort_keys=True)

    @staticmethod
    def _json_object(value: str | None) -> dict[str, Any]:
        if not value:
            return {}
        loaded = json.loads(value)
        return loaded if isinstance(loaded, dict) else {}
