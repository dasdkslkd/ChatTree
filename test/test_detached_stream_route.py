import asyncio
import json
from types import SimpleNamespace

from backend.api.routes import messages as messages_route
from backend.api.routes import runs as runs_route
from backend.core.config.config import cfg
from backend.core.config.types import StreamChunk, StreamStatus
from backend.core.runs import RunKind, RunManager
from backend.core.slash import SlashCommandDispatcher, SlashDispatchKind


def parse_sse(event: str):
    assert event.startswith("data: ")
    return json.loads(event.removeprefix("data: ").strip())


class PatchSession:
    def __init__(self):
        self.revision = 0

    def feed(self, payload, *, emit=True):
        if not emit:
            return None
        conversation_id = payload.get("conversation_id") or "conv-1"
        node_id = payload.get("target_node_id") or payload.get("node_id") or "node-1"
        self.revision += 1
        return {
            "type": "transcript_patch",
            "conversation_id": conversation_id,
            "node_id": node_id,
            "revision": self.revision,
            "operations": [],
        }


class PatchAssembler:
    def patch_session(self, run_id, from_event=0):
        return PatchSession()


async def _start_test_producer(
    request: messages_route.SendMessageRequest,
    chat_manager,
    run_manager: RunManager,
):
    slash_result = SlashCommandDispatcher().dispatch(request.content)
    run_kind = RunKind(str(slash_result.run_kind or RunKind.CHAT.value))
    run = await run_manager.create_run(
        conversation_id="conv-1",
        kind=run_kind,
        anchor_node_id=request.parent_node_id,
        summary=request.content[:80],
        metadata=messages_route._message_run_metadata(
            request,
            chat_manager,
            "conv-1",
        ),
    )
    if slash_result.kind == SlashDispatchKind.DIRECT_RESPONSE:
        producer = messages_route._produce_direct_response(
            run=run,
            conversation_id="conv-1",
            request=request,
            slash_result=slash_result,
            chat_manager=chat_manager,
            run_manager=run_manager,
        )
    else:
        producer = messages_route._produce_chat_run(
            run=run,
            conversation_id="conv-1",
            request=request,
            chat_manager=chat_manager,
            run_manager=run_manager,
        )
    return run, asyncio.create_task(producer)


class ConversationLookup:
    def get_conversation(self, conversation_id):
        assert conversation_id == "conv-1"
        return SimpleNamespace(
            current_model="fake-model",
            current_provider="fake-provider",
            metadata={},
        )


class FakeChatManager(ConversationLookup):
    def __init__(self):
        self.allow_continue = asyncio.Event()
        self.completed = asyncio.Event()
        self.cancelled = False

    async def send_message_stream(self, **kwargs):
        try:
            yield StreamChunk(
                status=StreamStatus.CONTENT,
                content=None,
                event_type="process_content_delta",
                text="first",
                node_id="node-1",
                conversation_id=kwargs["conversation_id"],
                tokens_used=0,
            )
            await self.allow_continue.wait()
            yield StreamChunk(
                status=StreamStatus.CONTENT,
                content=None,
                event_type="message_committed",
                payload={
                    "message_id": "assistant-1",
                    "role": "assistant",
                    "content": "first",
                    "audience": "both",
                    "created_at": 1,
                    "round_index": 0,
                },
            )
            yield StreamChunk(
                status=StreamStatus.COMPLETE,
                content=None,
                node_id="node-1",
                conversation_id=kwargs["conversation_id"],
                tokens_used=1,
            )
            self.completed.set()
        except asyncio.CancelledError:
            self.cancelled = True
            raise


class DelayedStartChatManager(ConversationLookup):
    def __init__(self):
        self.allow_start = asyncio.Event()
        self.stopped = asyncio.Event()
        self.stop_calls = []

    async def send_message_stream(self, **kwargs):
        await self.allow_start.wait()
        yield StreamChunk(
            status=StreamStatus.START,
            content=None,
            node_id="node-early",
            conversation_id=kwargs["conversation_id"],
            run_id=kwargs.get("run_id"),
            tokens_used=0,
        )
        yield StreamChunk(
            status=StreamStatus.STOPPED,
            content=None,
            node_id="node-early",
            conversation_id=kwargs["conversation_id"],
            run_id=kwargs.get("run_id"),
            tokens_used=0,
        )

    async def stop_stream(self, node_id: str):
        self.stop_calls.append(node_id)
        self.stopped.set()
        return True


class SideQuestionChatManager(ConversationLookup):
    async def send_message_stream(self, **kwargs):
        yield StreamChunk(status=StreamStatus.START, content=None)
        yield StreamChunk(
            status=StreamStatus.CONTENT,
            content=None,
            event_type="process_content_delta",
            text="aside",
        )
        yield StreamChunk(
            status=StreamStatus.CONTENT,
            content=None,
            event_type="message_committed",
            payload={
                "message_id": "assistant-aside",
                "role": "assistant",
                "content": "aside",
                "audience": "both",
                "created_at": 1,
                "round_index": 0,
            },
        )
        yield StreamChunk(status=StreamStatus.COMPLETE, content=None, tokens_used=1)


class FailingChatManager(ConversationLookup):
    async def send_message_stream(self, **kwargs):
        raise AssertionError("chat stream must not run for direct responses")


class IncompleteChatManager(ConversationLookup):
    async def send_message_stream(self, **kwargs):
        yield StreamChunk(
            status=StreamStatus.CONTENT,
            content=None,
            event_type="process_content_delta",
            text="partial",
            node_id="node-incomplete",
            conversation_id=kwargs["conversation_id"],
            tokens_used=1,
        )
        yield StreamChunk(
            status=StreamStatus.ERROR,
            content=None,
            node_id="node-incomplete",
            conversation_id=kwargs["conversation_id"],
            error="模型输出未完整结束（finish_reason=length）",
            tokens_used=1,
            metadata={"finish_reason": "length"},
        )


def test_subscriber_disconnect_does_not_cancel_the_message_producer():
    async def scenario():
        manager = FakeChatManager()
        run_manager = RunManager()
        request = messages_route.SendMessageRequest(
            content="hello",
            parent_node_id="node-anchor",
            model_id="fake-model",
        )
        run, producer = await _start_test_producer(request, manager, run_manager)
        stream = runs_route._subscribe_sse(run_manager, PatchAssembler(), run.run_id)

        assert parse_sse(await anext(stream))["type"] == "transcript_patch"
        assert parse_sse(await anext(stream))["type"] == "transcript_patch"
        await stream.aclose()

        manager.allow_continue.set()
        await asyncio.wait_for(producer, timeout=1)
        assert manager.completed.is_set()
        assert manager.cancelled is False

    asyncio.run(scenario())


def test_run_event_subscription_replays_then_continues_live():
    async def scenario():
        manager = FakeChatManager()
        run_manager = RunManager()
        request = messages_route.SendMessageRequest(
            content="hello",
            parent_node_id="node-anchor",
            model_id="fake-model",
        )
        run, producer = await _start_test_producer(request, manager, run_manager)
        first = runs_route._subscribe_sse(run_manager, PatchAssembler(), run.run_id)
        replayed = [await anext(first) for _ in range(2)]
        await first.aclose()

        attached = runs_route._subscribe_sse(run_manager, PatchAssembler(), run.run_id)
        assert [await anext(attached) for _ in range(2)] == replayed
        manager.allow_continue.set()
        while True:
            event = await anext(attached)
            if event.startswith(": "):
                continue
            if "[DONE]" in event:
                break
            assert parse_sse(event)["type"] == "transcript_patch"
        await asyncio.wait_for(producer, timeout=1)

    asyncio.run(scenario())


def test_run_event_subscription_sends_heartbeat_while_idle():
    async def scenario():
        run_manager = RunManager()
        run = await run_manager.create_run(
            conversation_id="conv-1",
            kind="chat",
            anchor_node_id="node-anchor",
            metadata={"provider_id": "fake-provider", "model_id": "fake-model"},
        )
        previous = dict(cfg.data.get("model_transport") or {})
        cfg.data["model_transport"] = {**previous, "sse_heartbeat_seconds": 0.01}
        stream = runs_route._subscribe_sse(run_manager, PatchAssembler(), run.run_id)
        try:
            for _ in range(run_manager.get_run(run.run_id)["stream_revision"]):
                assert parse_sse(await anext(stream))["type"] == "transcript_patch"
            assert await asyncio.wait_for(anext(stream), timeout=0.1) == ": keepalive\n\n"
        finally:
            await stream.aclose()
            cfg.data["model_transport"] = previous

    asyncio.run(scenario())


def test_side_question_run_does_not_bind_a_target_node():
    async def scenario():
        run_manager = RunManager()
        request = messages_route.SendMessageRequest(
            content="/btw explain this",
            parent_node_id="node-anchor",
            model_id="fake-model",
        )
        run, producer = await _start_test_producer(
            request,
            SideQuestionChatManager(),
            run_manager,
        )
        await producer

        assert run.kind == RunKind.SIDE_QUESTION
        assert run_manager.get_run(run.run_id)["status"] == "completed"
        assert run_manager.get_run(run.run_id)["target_node_id"] is None

    asyncio.run(scenario())


def test_direct_response_run_never_calls_the_chat_stream():
    async def scenario():
        run_manager = RunManager()
        request = messages_route.SendMessageRequest(
            content="/status",
            parent_node_id="node-anchor",
            model_id="fake-model",
        )
        run, producer = await _start_test_producer(
            request,
            FailingChatManager(),
            run_manager,
        )
        await producer

        assert run.kind == RunKind.DIRECT_RESPONSE
        assert "ChatTree" in run_manager.timeline_snapshot(run.run_id)["state"]["answer"]
        assert run_manager.get_run(run.run_id)["target_node_id"] is None

    asyncio.run(scenario())


def test_incomplete_model_output_marks_run_failed():
    async def scenario():
        run_manager = RunManager()
        request = messages_route.SendMessageRequest(
            content="write the file",
            parent_node_id="node-anchor",
            model_id="fake-model",
        )
        run, producer = await _start_test_producer(
            request,
            IncompleteChatManager(),
            run_manager,
        )
        await producer

        finished = run_manager.get_run(run.run_id)
        assert finished["status"] == "failed"
        assert finished["metadata"]["error"] == "模型输出未完整结束（finish_reason=length）"

    asyncio.run(scenario())


def test_active_streams_include_targetless_direct_responses():
    async def scenario():
        run_manager = RunManager()
        direct = await run_manager.create_run(
            conversation_id="conv-1",
            kind="direct_response",
            anchor_node_id="node-anchor",
        )

        active_streams = await runs_route.list_active_runs(run_manager=run_manager)

        assert len(active_streams) == 1
        assert active_streams[0]["run_id"] == direct.run_id
        assert active_streams[0]["kind"] == "direct_response"
        assert active_streams[0]["target_node_id"] is None

    asyncio.run(scenario())


def test_stop_requested_before_target_bind_is_applied_when_node_arrives():
    async def scenario():
        manager = DelayedStartChatManager()
        run_manager = RunManager()
        request = messages_route.SendMessageRequest(
            content="hello",
            parent_node_id="node-anchor",
            model_id="fake-model",
        )
        run, producer = await _start_test_producer(request, manager, run_manager)
        assert await run_manager.request_stop(run.run_id) is True

        manager.allow_start.set()
        await asyncio.wait_for(manager.stopped.wait(), timeout=1)
        await asyncio.wait_for(producer, timeout=1)
        assert manager.stop_calls == ["node-early"]

    asyncio.run(scenario())
