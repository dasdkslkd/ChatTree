"""ChatGPT 订阅的独立应用授权与公开响应接口。"""
import asyncio
import base64
import hashlib
import secrets
import threading
import time
import urllib.parse
import urllib.request
from typing import Any

import jwt

from ..config.config import cfg
from .subscription import SubscriptionError, _http_get_json, _http_request_with_error


ISSUER = "https://auth.openai.com"
API_BASE = "https://api.openai.com/v1"
USAGE_URL = "https://chatgpt.com/settings/usage"
PLAN_SCOPE = "chatgpt.tokens.use.direct"
SCOPES = f"openid profile email offline_access resource.invoke {PLAN_SCOPE}"
_TOKEN_URL = f"{ISSUER}/api/accounts/oauth/token"
_pending_logins: dict[str, dict[str, Any]] = {}
_token_lock = threading.Lock()


def start_login(provider_id: str, auth: dict, host_id: str, redirect_uri: str) -> dict:
    """仅向浏览器返回授权地址；校验材料留在服务器。"""
    callback = urllib.parse.urlsplit(redirect_uri)
    if (callback.scheme != "http" or callback.hostname != "127.0.0.1"
            or callback.username or callback.password or callback.query or callback.fragment):
        raise ValueError("ChatGPT 授权回调必须使用本机 127.0.0.1 的 HTTP 地址")
    now = int(time.time() * 1000)
    for state, pending in list(_pending_logins.items()):
        if pending["expires_at"] <= now or pending["provider_id"] == provider_id:
            del _pending_logins[state]
    state, nonce, verifier = (secrets.token_urlsafe(32) for _ in range(3))
    client_id = auth.get("client_id") or "dynamic_agent_client"
    params = {
        "client_id": client_id,
        "ext_agent_host_id": host_id,
        "response_type": "code",
        "redirect_uri": redirect_uri,
        "scope": SCOPES,
        "resource": API_BASE,
        "state": state,
        "nonce": nonce,
        "code_challenge_method": "S256",
        "code_challenge": base64.urlsafe_b64encode(
            hashlib.sha256(verifier.encode("ascii")).digest(),
        ).decode("ascii").rstrip("="),
    }
    if client_id == "dynamic_agent_client":
        params["agent_name_hint"] = "ChatTree"
    elif auth.get("id_token"):
        params["id_token_hint"] = auth["id_token"]
    if auth.get("client_id") and PLAN_SCOPE not in auth.get("scopes", []):
        params["prompt"] = "consent"
    _pending_logins[state] = {
        "provider_id": provider_id, "client_id": client_id,
        "subject": auth.get("account_id"), "nonce": nonce,
        "verifier": verifier, "redirect_uri": redirect_uri,
        "expires_at": now + 10 * 60 * 1000,
    }
    return {
        "subscription": "chatgpt", "state": state,
        "verification_uri": f"{ISSUER}/api/accounts/authorize?{urllib.parse.urlencode(params)}",
        "interval": 1, "expires_at": _pending_logins[state]["expires_at"],
    }


def _pending_login(provider_id: str, state: str) -> dict:
    pending = _pending_logins.get(state)
    if not pending or pending["provider_id"] != provider_id:
        raise ValueError("未找到本次 ChatGPT 授权，请重新登录")
    if pending["expires_at"] <= int(time.time() * 1000):
        del _pending_logins[state]
        raise ValueError("ChatGPT 授权已超时，请重新登录")
    return pending


async def complete_login(provider_id: str, params: dict[str, str]) -> dict:
    pending = _pending_login(provider_id, params.get("state", ""))
    if pending.get("received"):
        raise ValueError("该授权回调已处理，请返回 ChatTree 查看结果")
    pending["received"] = True
    try:
        if params.get("error"):
            raise ValueError("ChatGPT 授权未完成，请重新登录并确认授权")
        client_id = params.get("client_id") or pending["client_id"]
        if client_id == "dynamic_agent_client" or (
            pending["client_id"] != "dynamic_agent_client" and client_id != pending["client_id"]
        ):
            raise ValueError("ChatGPT 返回的客户端标识与本次授权不一致")
        if not params.get("code"):
            raise ValueError("ChatGPT 授权回调缺少授权码")
        tokens = await asyncio.to_thread(_post_token, {
            "grant_type": "authorization_code", "client_id": client_id,
            "code": params["code"], "code_verifier": pending["verifier"],
            "redirect_uri": pending["redirect_uri"], "resource": API_BASE,
        })
        claims = await asyncio.to_thread(
            _validate_identity, tokens["id_token"], client_id, pending["nonce"],
        )
        if pending["subject"] and claims["sub"] != pending["subject"]:
            raise ValueError("本次登录账号与已保存的 ChatGPT 账号不一致")
        auth = {
            "type": "oauth", "subscription": "chatgpt", "client_id": client_id,
            "access": tokens["access_token"], "refresh": tokens["refresh_token"],
            "id_token": tokens["id_token"], "scopes": tokens["scope"].split(),
            "expires": int(time.time() * 1000) + int(tokens["expires_in"]) * 1000,
            "account_id": claims["sub"], "account_name": claims.get("name", ""),
            "account_email": claims.get("email", ""),
        }
        _pending_login(provider_id, params["state"])
        pending["auth"] = auth
        return auth
    except Exception as exc:
        pending["error"] = str(exc)
        raise
    finally:
        pending.pop("verifier", None)
        pending.pop("nonce", None)


def poll_login(provider_id: str, handle: dict) -> dict | None:
    pending = _pending_login(provider_id, handle.get("state", ""))
    if pending.get("error"):
        del _pending_logins[handle["state"]]
        raise ValueError(pending["error"])
    if "auth" in pending:
        del _pending_logins[handle["state"]]
        return pending["auth"]
    return None


def cancel_login(provider_id: str, handle: dict) -> None:
    pending = _pending_logins.get(handle.get("state", ""))
    if pending and pending["provider_id"] == provider_id:
        del _pending_logins[handle["state"]]
        pending["error"] = "ChatGPT 授权已取消"


def _post_token(body: dict) -> dict:
    return _http_request_with_error(urllib.request.Request(
        _TOKEN_URL, data=urllib.parse.urlencode(body).encode("ascii"),
        headers={"Content-Type": "application/x-www-form-urlencoded", "Accept": "application/json"},
        method="POST",
    ))


def _validate_identity(token: str, client_id: str, nonce: str) -> dict:
    discovery = _http_request_with_error(urllib.request.Request(
        f"{ISSUER}/.well-known/openid-configuration", headers={"Accept": "application/json"},
    ))
    key = jwt.PyJWKClient(discovery["jwks_uri"], timeout=15).get_signing_key_from_jwt(token)
    claims = jwt.decode(
        token, key.key, algorithms=["RS256"], issuer=ISSUER, audience=client_id,
        options={"require": ["exp", "sub", "nonce"]},
    )
    if not secrets.compare_digest(claims["nonce"], nonce):
        raise ValueError("ChatGPT 身份令牌的随机校验值不匹配")
    return claims


async def get_valid_token(auth: dict, *, provider_id: str = "") -> tuple[str, dict[str, str]]:
    return await asyncio.to_thread(_valid_token, auth, provider_id)


def _valid_token(auth: dict, provider_id: str) -> tuple[str, dict[str, str]]:
    # 所有模型实例共享服务器内的注册记录，避免并发使用已轮换的刷新令牌。
    with _token_lock:
        current = auth
        if provider_id:
            current = (cfg.get_provider_config(provider_id) or {}).get("auth") or {}
        if current.get("client_id") != auth.get("client_id") or current.get("account_id") != auth.get("account_id"):
            raise SubscriptionError("ChatGPT 账号配置已更改，请重新发起请求")
        if PLAN_SCOPE not in current.get("scopes", []):
            raise SubscriptionError("尚未授权 ChatGPT 订阅使用，请在供应商设置中授权")
        if not current.get("access"):
            raise SubscriptionError("请先使用 ChatGPT 登录")
        if int(time.time() * 1000) >= current["expires"]:
            try:
                tokens = _post_token({
                    "grant_type": "refresh_token", "client_id": current["client_id"],
                    "refresh_token": current["refresh"], "resource": API_BASE,
                })
            except SubscriptionError as exc:
                if exc.code in {
                    "invalid_grant", "invalid_refresh_token", "token_expired",
                    "refresh_token_expired", "refresh_token_invalidated", "refresh_token_reused",
                }:
                    for field in ("access", "refresh", "id_token", "expires"):
                        current.pop(field, None)
                    if provider_id:
                        cfg.save()
                raise
            current.update({
                "access": tokens["access_token"], "refresh": tokens["refresh_token"],
                "expires": int(time.time() * 1000) + int(tokens["expires_in"]) * 1000,
            })
            if "scope" in tokens:
                current["scopes"] = tokens["scope"].split()
            if "id_token" in tokens:
                current["id_token"] = tokens["id_token"]
            if provider_id:
                cfg.save()
        if current is not auth:
            auth.clear()
            auth.update(current)
        if PLAN_SCOPE not in current.get("scopes", []):
            raise SubscriptionError("ChatGPT 订阅使用授权已失效，请重新授权")
        return current["access"], {}


async def fetch_models(auth: dict, *, provider_id: str = "") -> list:
    token, _ = await get_valid_token(auth, provider_id=provider_id)
    response = await _http_get_json(f"{API_BASE}/models", token=token)
    return [
        {"id": entry["slug"], "display_name": entry["display_name"]}
        for entry in response["models"] if entry.get("visibility") == "list"
    ]
