from __future__ import annotations

import asyncio
import json
from functools import partial
from uuid import uuid4

import httpx
import pytest
from fastapi.responses import StreamingResponse

import backend.api.routes.server as server_routes
import main
from backend.api.errors import GENERIC_5XX_MESSAGE, RequestBoundaryMiddleware
from backend.core.runs import RunStatus
from backend.core.server.identity import ServerIdentity
from backend.tests.test_mock_provider_http_v3 import (
    http_v3_runtime, _create_conversation, _start_run, _wait_finished,
)


SERVER_ID = "5fb0d7cc-785e-40c2-875d-218447b15583"


def request_main_app(method: str, path: str, **kwargs):
    async def send_request():
        transport = httpx.ASGITransport(
            app=main.app,
            raise_app_exceptions=False,
        )
        async with httpx.AsyncClient(
            transport=transport,
            base_url="http://test",
        ) as client:
            return await client.request(method, path, **kwargs)

    return asyncio.run(send_request())


@pytest.fixture()
def production_runtime(http_v3_runtime, monkeypatch):
    monkeypatch.setattr(main.app, "state", http_v3_runtime.app.state)
    return http_v3_runtime


def test_production_server_hides_unhandled_exception(monkeypatch, caplog):
    def explode(_request):
        raise RuntimeError("provider-secret")

    caplog.set_level("ERROR", logger="backend.api.errors")
    monkeypatch.setattr(server_routes, "_identity", explode)

    response = request_main_app(
        "GET",
        "/api/v1/health",
        headers={"X-Request-ID": "req_prod"},
    )

    assert response.status_code == 500
    assert response.headers["X-Request-ID"] == "req_prod"
    assert response.json()["error"] == {
        "code": "internal_error",
        "message": GENERIC_5XX_MESSAGE,
        "retryable": False,
        "request_id": "req_prod",
    }
    assert "provider-secret" not in response.text
    assert "provider-secret" in caplog.text


@pytest.mark.parametrize(
    ("method", "headers"),
    (
        (
            "GET",
            {
                "Origin": "https://evil.example",
                "X-Request-ID": "req_bad_origin",
            },
        ),
        (
            "OPTIONS",
            {
                "Origin": "https://evil.example",
                "Access-Control-Request-Method": "GET",
                "X-Request-ID": "req_bad_preflight",
            },
        ),
    ),
)
def test_production_server_rejects_invalid_origins(method, headers):
    response = request_main_app(method, "/api/v1/health", headers=headers)

    assert response.status_code == 403
    assert response.headers["X-Request-ID"] == headers["X-Request-ID"]
    assert response.json()["error"]["code"] == "origin_not_allowed"
    assert response.json()["error"]["request_id"] == headers["X-Request-ID"]
    assert "access-control-allow-origin" not in response.headers


def test_production_server_allows_preflight_and_adds_request_id():
    response = request_main_app(
        "OPTIONS",
        "/api/v1/health",
        headers={
            "Origin": "http://127.0.0.1:4317",
            "Access-Control-Request-Method": "GET",
            "X-Request-ID": "req_preflight",
        },
    )

    assert response.status_code == 200
    assert response.headers["Access-Control-Allow-Origin"] == (
        "http://127.0.0.1:4317"
    )
    assert response.headers["X-Request-ID"] == "req_preflight"


def test_production_success_response_has_canonical_request_id(monkeypatch):
    monkeypatch.setattr(
        server_routes,
        "_identity",
        lambda _request: ServerIdentity(server_instance_id=SERVER_ID),
    )

    response = request_main_app(
        "GET",
        "/api/v1/health",
        headers={"X-Request-ID": "req_success"},
    )

    assert response.status_code == 200
    assert response.headers["X-Request-ID"] == "req_success"


def test_production_sse_response_keeps_request_id_and_terminal_content(production_runtime):
    runtime = production_runtime
    conversation = _create_conversation(runtime)
    run = _start_run(runtime, conversation, "echo:终态回答", "sse-request-id")
    assert _wait_finished(runtime, run["run_id"])["status"] == "completed"
    response = request_main_app(
        "GET",
        f"/api/v1/runs/{run['run_id']}/events",
        headers={"X-Request-ID": "req_sse"},
    )

    assert response.status_code == 200
    assert response.headers["X-Request-ID"] == "req_sse"
    assert response.headers["content-type"].startswith("text/event-stream")
    assert response.text.startswith("data: ")
    assert "终态回答" in response.text
    assert response.text.strip().endswith("data: [DONE]")


def test_production_finished_run_events_replays_terminal_body(production_runtime):
    runtime = production_runtime
    conversation = _create_conversation(runtime)
    run = _start_run(runtime, conversation, "test9", "failed-sse-replay")
    assert _wait_finished(runtime, run["run_id"])["status"] == "failed"
    error = runtime.run_manager.read_records(run["run_id"])[-1]["error"]
    response = request_main_app(
        "GET",
        f"/api/v1/runs/{run['run_id']}/events",
        headers={"X-Request-ID": "req_finished_events"},
    )

    assert response.status_code == 200
    assert response.headers["X-Request-ID"] == "req_finished_events"
    assert response.headers["content-type"].startswith("text/event-stream")
    events = [json.loads(line[6:]) for line in response.text.splitlines()
              if line.startswith("data: ") and line != "data: [DONE]"]
    items = [operation["item"] for event in events for operation in event["operations"]
             if operation["op"] == "upsert"]
    assert any(item["type"] == "run_status" and item.get("message") == error for item in items)
    assert response.text.strip().endswith("data: [DONE]")


def test_request_boundary_forwards_first_stream_chunk_without_buffering():
    async def exercise() -> None:
        release = asyncio.Event()
        first_body_sent = asyncio.Event()

        async def generate():
            yield b"first"
            await release.wait()
            yield b"second"

        response = StreamingResponse(generate(), media_type="text/event-stream")

        async def downstream(scope, receive, send):
            await response(scope, receive, send)

        boundary = RequestBoundaryMiddleware(downstream)
        sent = []

        async def receive():
            return {"type": "http.request", "body": b"", "more_body": False}

        async def send(message):
            sent.append(message)
            if (
                message["type"] == "http.response.body"
                and message.get("body") == b"first"
            ):
                first_body_sent.set()

        scope = {
            "type": "http",
            "asgi": {"version": "3.0", "spec_version": "2.4"},
            "http_version": "1.1",
            "method": "GET",
            "scheme": "http",
            "path": "/stream",
            "raw_path": b"/stream",
            "query_string": b"",
            "headers": [(b"x-request-id", b"req_timing")],
            "client": ("test", 50000),
            "server": ("test", 80),
            "state": {},
        }
        task = asyncio.create_task(boundary(scope, receive, send))
        await asyncio.wait_for(first_body_sent.wait(), timeout=1)
        assert task.done() is False
        assert release.is_set() is False
        release.set()
        await task

        bodies = [
            message.get("body", b"")
            for message in sent
            if message["type"] == "http.response.body"
        ]
        assert bodies[:2] == [b"first", b"second"]

    asyncio.run(exercise())


def test_active_run_delete_uses_production_api_error_handler(production_runtime):
    runtime = production_runtime
    conversation = _create_conversation(runtime)
    run = runtime.client.portal.call(partial(
        runtime.run_manager.create_run,
        conversation_id=conversation["id"], kind="chat",
        anchor_node_id=conversation["current_node_id"], target_node_id=str(uuid4()),
        create_target_node=True,
        metadata={"provider_id": "mock", "model_id": "mock-model", "permission_mode": "default", "task_context_mode": "attached"},
    ))
    try:
        response = request_main_app(
            "DELETE",
            f"/api/v1/conversations/{conversation['id']}/nodes/{run.target_node_id}",
            headers={"X-Request-ID": "req_active_run"},
        )
    finally:
        runtime.client.portal.call(partial(runtime.run_manager.finish_run, run.run_id, RunStatus.CANCELLED))

    assert response.status_code == 409
    payload = response.json()["error"]
    assert payload["code"] == "active_runs_present"
    assert payload["message"]
    assert payload["retryable"] is True
    assert payload["request_id"] == "req_active_run"
    assert payload["details"]["active_run_ids"] == [run.run_id]


def test_production_validation_error_uses_error_envelope(production_runtime):
    conversation = _create_conversation(production_runtime)
    response = request_main_app(
        "POST",
        f"/api/v1/conversations/{conversation['id']}/task",
        json={"steps": []},
        headers={"X-Request-ID": "req_validation"},
    )

    assert response.status_code == 422
    payload = response.json()["error"]
    assert payload["code"] == "invalid_request"
    assert payload["request_id"] == "req_validation"
    assert payload["details"]["issues"]
    assert "detail" not in response.json()
