"""独立订阅授权、凭据轮换和模型传输契约；不访问真实账号。"""
import asyncio
import base64
import hashlib
import io
import json
import time
from concurrent.futures import ThreadPoolExecutor
from copy import deepcopy
from types import SimpleNamespace
from urllib.parse import parse_qs, urlsplit

import httpx
import jwt
import pytest
from cryptography.hazmat.primitives.asymmetric import rsa
from fastapi import FastAPI

from backend.api.dependencies import get_config_manager
from backend.api.routes import config as config_routes
from backend.core.auth import chatgpt, subscription
from backend.core.config.config import Config, DEFAULT_MODEL_TRANSPORT, cfg
from backend.core.config.types import StreamController
from backend.core.model.model_manager import ModelManager
from backend.core.model.providers import openai_compatible
from backend.core.model.providers.retry import classify_retry_error
from client_launcher.models import EndpointLease
from client_launcher.proxy import CONNECTION_LEASE_HEADER, ProxyStaleConnectionEpoch, create_proxy_router


@pytest.fixture
def account(tmp_path, monkeypatch):
    manager = Config(str(tmp_path / "config.json"))
    manager.data["provider"]["plan"] = {
        "enabled": True, "base_url": "https://unused.invalid/v1", "models": [],
        "auth": {"subscription": "chatgpt"},
    }
    manager.save()
    monkeypatch.setattr(cfg, "data", manager.data)
    monkeypatch.setattr(cfg, "config_path", manager.config_path)
    monkeypatch.setattr(chatgpt, "_pending_logins", {})
    return manager


@pytest.fixture
def issuer(monkeypatch):
    private = rsa.generate_private_key(public_exponent=65537, key_size=2048)
    public = jwt.algorithms.RSAAlgorithm.to_jwk(private.public_key(), as_dict=True)
    public["kid"] = "test-key"
    grants, requests = {}, []

    def request(req):
        if req.full_url.endswith("openid-configuration"):
            return {"jwks_uri": "https://issuer.invalid/keys"}
        assert req.full_url == "https://auth.openai.com/api/accounts/oauth/token"
        assert req.get_header("Content-type") == "application/x-www-form-urlencoded"
        fields = {key: value[0] for key, value in parse_qs(req.data.decode("ascii")).items()}
        requests.append(fields)
        assert fields["resource"] == chatgpt.API_BASE
        if fields["grant_type"] == "refresh_token":
            return {"access_token": "renewed-access", "refresh_token": "renewed-refresh", "expires_in": 3600}
        grant = grants[fields["code"]]
        assert fields["client_id"] == grant["client_id"]
        assert fields["redirect_uri"] == grant["redirect_uri"]
        assert base64.urlsafe_b64encode(hashlib.sha256(fields["code_verifier"].encode()).digest()).decode().rstrip("=") == grant["code_challenge"]
        identity = jwt.encode({
            "iss": chatgpt.ISSUER, "aud": grant["client_id"], "sub": "user-1",
            "exp": int(time.time()) + 3600, "nonce": grant["nonce"],
            "name": "测试账号", "email": "user@example.invalid",
        }, private, algorithm="RS256", headers={"kid": "test-key"})
        return {
            "access_token": "initial-access", "refresh_token": "initial-refresh",
            "id_token": identity, "scope": grant.get("scope", chatgpt.SCOPES), "expires_in": 3600,
        }

    monkeypatch.setattr(chatgpt, "_http_request_with_error", request)
    monkeypatch.setattr(jwt.PyJWKClient, "fetch_data", lambda self: {"keys": [public]})
    return SimpleNamespace(grants=grants, requests=requests)


def _grant(issuer, handle, code="code-1", **changes):
    params = {key: value[0] for key, value in parse_qs(urlsplit(handle["verification_uri"]).query).items()}
    issuer.grants[code] = {**params, "client_id": "oaiapp_test", **changes}
    return {"state": params["state"], "client_id": "oaiapp_test", "code": code}, params


def _saved_auth(account):
    auth = {
        "type": "oauth", "subscription": "chatgpt", "client_id": "oaiapp_test", "account_id": "user-1",
        "access": "initial-access", "refresh": "initial-refresh", "scopes": chatgpt.SCOPES.split(),
        "expires": int(time.time() * 1000) + 3600_000,
    }
    account.data["provider"]["plan"]["auth"] = auth
    account.save()
    return auth


def test_registration_callback_and_returning_sign_in_through_launcher(account, issuer):
    async def scenario():
        backend = FastAPI()
        backend.include_router(config_routes.router, prefix="/api/v1")
        backend.dependency_overrides[get_config_manager] = lambda: account
        async with httpx.AsyncClient(transport=httpx.ASGITransport(app=backend)) as upstream:
            lease_id = "aaaaaaaa-aaaa-4aaa-8aaa-aaaaaaaaaaaa"
            lease = EndpointLease(
                endpoint="http://remote-server", profile_id="ssh-test",
                server_instance_id="11111111-1111-4111-8111-111111111111",
                connection_epoch=1, connection_lease_id=lease_id, invalidated=asyncio.Event(),
            )
            launcher = FastAPI()
            launcher.include_router(create_proxy_router(lambda _: lease, upstream))
            async with httpx.AsyncClient(transport=httpx.ASGITransport(app=launcher), base_url="http://127.0.0.1:8012") as browser:
                prefix = "/p/ssh-test/api/v1/config/providers/plan/auth"
                redirect = "http://127.0.0.1:8012/p/ssh-test/auth/chatgpt/plan/callback"
                headers = {CONNECTION_LEASE_HEADER: lease_id}
                started = await browser.post(prefix + "/login", headers=headers, json={"subscription": "chatgpt", "redirect_uri": redirect})
                assert started.status_code == 200
                handle = started.json()
                callback, params = _grant(issuer, handle)
                assert params["client_id"] == "dynamic_agent_client"
                assert params["agent_name_hint"] == "ChatTree"
                host_id = Config(account.config_path).data["chatgpt_host_id"]
                assert params["ext_agent_host_id"] == host_id
                assert not {"nonce", "verifier", "access", "refresh"}.intersection(handle)
                # 浏览器回调不携带应用连接头；普通接口仍要求连接头。
                with pytest.raises(ProxyStaleConnectionEpoch):
                    await browser.post(prefix + "/poll", json={"subscription": "chatgpt", "handle": handle})
                finished = await browser.get(redirect, params=callback)
                assert finished.status_code == 200
                assert "授权完成" in finished.text
                assert finished.headers["cache-control"] == "no-store"
                auth = Config(account.config_path).data["provider"]["plan"]["auth"]
                assert auth["client_id"] == "oaiapp_test"
                assert auth["account_id"] == "user-1"
                polled = await browser.post(prefix + "/poll", headers=headers, json={"subscription": "chatgpt", "handle": handle})
                assert polled.json()["status"] == "ok"
                restarted = await browser.post(prefix + "/login", headers=headers, json={"subscription": "chatgpt", "redirect_uri": redirect})
                _, returning = _grant(issuer, restarted.json())
                assert returning["client_id"] == "oaiapp_test"
                assert returning["ext_agent_host_id"] == host_id
                assert returning["id_token_hint"] == auth["id_token"]
                assert "agent_name_hint" not in returning

    asyncio.run(scenario())


def test_callback_validation_permission_and_cancellation(account, issuer):
    async def scenario():
        start = lambda: chatgpt.start_login("plan", {}, "urn:uuid:test", "http://127.0.0.1:8012/p/local/auth/chatgpt/plan/callback")
        handle = start()
        callback, _ = _grant(issuer, handle, nonce="wrong-nonce")
        with pytest.raises(ValueError, match="随机校验"):
            await chatgpt.complete_login("plan", callback)
        assert account.data["provider"]["plan"]["auth"] == {"subscription": "chatgpt"}
        handle = start()
        callback, _ = _grant(issuer, handle)
        with pytest.raises(ValueError, match="未找到"):
            await chatgpt.complete_login("other-provider", callback)
        chatgpt.cancel_login("plan", handle)
        with pytest.raises(ValueError, match="未找到"):
            await chatgpt.complete_login("plan", callback)
        handle = start()
        callback, _ = _grant(issuer, handle, scope="openid profile email offline_access")
        identity_only = await chatgpt.complete_login("plan", callback)
        assert identity_only["client_id"] == "oaiapp_test"
        with pytest.raises(subscription.SubscriptionError, match="尚未授权"):
            await chatgpt.get_valid_token(identity_only)
        again = chatgpt.start_login("plan", identity_only, "urn:uuid:test", "http://127.0.0.1:8012/p/local/auth/chatgpt/plan/callback")
        _, params = _grant(issuer, again)
        assert params["client_id"] == "oaiapp_test" and params["prompt"] == "consent"

    asyncio.run(scenario())


def test_rotating_token_refresh_is_shared_and_persisted(account, issuer):
    auth = _saved_auth(account)
    auth["expires"] = 1
    copies = [deepcopy(auth) for _ in range(4)]
    with ThreadPoolExecutor(max_workers=4) as pool:
        results = list(pool.map(lambda auth: subscription.get_valid_token_sync(auth, provider_id="plan"), copies))
    assert results == [("renewed-access", {})] * 4
    assert len(issuer.requests) == 1
    assert issuer.requests[0]["client_id"] == "oaiapp_test"
    persisted = Config(account.config_path).data["provider"]["plan"]["auth"]
    assert persisted["refresh"] == "renewed-refresh"
    assert persisted["scopes"] == chatgpt.SCOPES.split()


@pytest.mark.parametrize("code,cleared", [("refresh_token_reused", True), ("temporarily_unavailable", False)])
def test_refresh_failure_does_not_reuse_invalid_credentials(account, monkeypatch, code, cleared):
    auth = _saved_auth(account)
    auth["expires"] = 1
    def failed(_):
        raise subscription.SubscriptionError("刷新失败", status=400 if cleared else 503, code=code)
    monkeypatch.setattr(chatgpt, "_post_token", failed)
    with pytest.raises(subscription.SubscriptionError):
        subscription.get_valid_token_sync(auth, provider_id="plan")
    assert ("access" not in auth) == cleared
    if cleared:
        assert "refresh" not in Config(account.config_path).data["provider"]["plan"]["auth"]


def test_plan_route_request_and_function_history(account, monkeypatch):
    _saved_auth(account)
    pc = account.data["provider"]["plan"]
    pc["api_format"] = "openai_chat_completions"
    pc["model_transport"] = dict(DEFAULT_MODEL_TRANSPORT)
    manager = ModelManager()
    provider = manager.get_model("plan", "future-model")
    provider.config["model_transport"].update(max_stream_retries=1, retry_base_delay_seconds=0)
    seen = []
    async def stream(url, body, headers, *_):
        seen.append((headers.get("session-id"), deepcopy(body)))
        assert url == chatgpt.API_BASE + "/responses"
        assert headers["Authorization"] == "Bearer initial-access"
        assert not {"originator", "client_version", "ChatGPT-Account-Id"}.intersection(headers)
        if len(seen) == 1:
            raise httpx.ConnectError("连接中断")
        output = [{"type": "message", "role": "assistant", "content": [{"type": "output_text", "text": "完成"}]}]
        yield 'data: ' + json.dumps({"type": "response.completed", "response": {"output": output}})
    monkeypatch.setattr(openai_compatible, "iter_sse_lines", stream)
    messages = [
        {"role": "system", "content": "系统指令"},
        {"role": "assistant", "content": "", "tool_calls": [{"id": "call-1", "function": {"name": "read_file", "arguments": "{}"}}]},
        {"role": "tool", "tool_call_id": "call-1", "content": "文件内容"},
    ]
    async def run():
        for controller in (StreamController("n1", "a"), StreamController("n2", "b"), StreamController("n3", "a"), None):
            chunks = [chunk async for chunk in provider.generate_response_stream(
                "future-model", messages, stream_controller=controller, max_tokens=10, temperature=0.3,
                tools=[{"type": "function", "function": {"name": "read_file", "parameters": {"type": "object", "properties": {}}}}],
                top_p=0.9, metadata={"ignored": True}, previous_response_id="old-response", prompt_cache_retention="24h",
                extra_body={"store": True, "temperature": 0.8, "top_p": 0.9},
            )]
            assert chunks[-1]["status"] == "complete"
    asyncio.run(run())
    assert [session for session, _ in seen] == ["a", "a", "b", "a", None]
    body = seen[0][1]
    assert body["store"] is False and body["stream"] is True
    assert not {"max_output_tokens", "temperature", "top_p", "metadata", "previous_response_id", "prompt_cache_retention"}.intersection(body)
    assert body["input"][0]["role"] == "developer"
    assert body["input"][1]["namespace"] == "chattree"
    assert body["input"][2]["call_id"] == "call-1"
    assert body["tools"][0]["type"] == "namespace"
    assert body["tools"][0]["tools"][0]["name"] == "read_file"


def test_plan_sync_and_stream_errors(account, monkeypatch):
    _saved_auth(account)
    provider = ModelManager().get_model("plan", "gpt-6.1-sol")
    provider.config["model_transport"].update(max_request_retries=0, max_stream_retries=0)
    output = {"output": [{"type": "message", "content": [{"type": "output_text", "text": "完成"}]}]}
    def response(req, **_):
        assert json.loads(req.data)["stream"] is True
        return io.BytesIO(('data: ' + json.dumps({"type": "response.completed", "response": output}) + '\n\n').encode())
    monkeypatch.setattr(openai_compatible.urllib.request, "urlopen", response)
    assert provider.generate_response("gpt-6.1-sol", [{"role": "user", "content": "你好"}])[0] == "完成"
    count = 0
    async def failed(*_):
        nonlocal count
        count += 1
        yield 'data: ' + json.dumps({"type": "response.failed", "response": {"error": {"code": "subscription_sharing_usage_limit_exceeded", "message": "limit"}}})
    monkeypatch.setattr(openai_compatible, "iter_sse_lines", failed)
    async def run():
        return [chunk async for chunk in provider.generate_response_stream("gpt-6.1-sol", [{"role": "user", "content": "你好"}])]
    chunks = asyncio.run(run())
    assert chunks[-1]["status"] == "error" and count == 1
    assert "settings/usage" in chunks[-1]["error"]
    error = openai_compatible.ProviderHTTPError.from_response({"error": {"code": "subscription_sharing_usage_limit_exceeded"}})
    assert not classify_retry_error(error).retryable
    temporary = openai_compatible.ProviderHTTPError.from_response({"error": {"code": "subscription_sharing_usage_unavailable"}})
    assert classify_retry_error(temporary).retryable


def test_model_catalog_uses_account_visibility_and_server_order(account, monkeypatch):
    auth = _saved_auth(account)
    async def models(url, token):
        assert url == chatgpt.API_BASE + "/models" and token == "initial-access"
        return {"models": [
            {"slug": "z-model", "display_name": "Z 模型", "visibility": "list"},
            {"slug": "hidden", "display_name": "隐藏", "visibility": "hide"},
            {"slug": "a-model", "display_name": "A 模型", "visibility": "list"},
        ]}
    monkeypatch.setattr(chatgpt, "_http_get_json", models)
    assert [entry["id"] for entry in asyncio.run(subscription.fetch_models(auth))] == ["z-model", "a-model"]
    assert asyncio.run(subscription.query_quota(auth))["usage_url"] == chatgpt.USAGE_URL
