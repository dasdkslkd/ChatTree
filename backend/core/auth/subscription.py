# auth/subscription.py - 订阅式 provider 登录、模型发现、额度查询
#
# ChatGPT 使用独立应用授权；Copilot 使用设备码登录；Claude 复用本地凭据。
#
# 设计取舍：
# - 凭据直接存于 config.json 的 provider[id].auth 字段，不引入独立 auth.json
# - 单账号即可（ChatTree 不是切换器），多账号场景让用户复制 provider
# - 各订阅通过 subscription 字符串分支，不引入 plugin 体系
import asyncio
import base64
import json
import time
import urllib.error
import urllib.request
from typing import Any, Dict, Optional, Tuple

from ..utils.logger import setup_logger

logger = setup_logger('Subscription')


class SubscriptionError(RuntimeError):
    def __init__(self, message: str, *, status: int = 0, code: str = "") -> None:
        super().__init__(message)
        self.status = status
        self.code = code


# ─── GitHub Copilot ─────────────────────────────────────────────────────────
GITHUB_CLIENT_ID_GITHUB_COM = "Iv1.b507a08c87ecfe98"
GITHUB_CLIENT_ID_GHES = "Ov23li8tweQw6odWQebz"
COPILOT_API_VERSION = "2025-10-01"
COPILOT_API_BASE_GITHUB_COM = "https://api.githubcopilot.com"

_EAGER_REFRESH_MS = 5 * 60 * 1000  # 提前 5 分钟主动刷新
_HTTP_TIMEOUT = 15


# ═══════════════════════════════════════════════════════════════════════════
# 公共 API
# ═══════════════════════════════════════════════════════════════════════════
async def start_login(subscription: str, **kwargs) -> Dict[str, Any]:
    """启动 OAuth 登录流程，返回前端需要的 handle 信息。"""
    if subscription == "chatgpt":
        from . import chatgpt
        return chatgpt.start_login(
            kwargs["provider_id"], kwargs["auth"], kwargs["host_id"], kwargs["redirect_uri"],
        )
    if subscription == "copilot":
        return await _copilot_start_login(kwargs.get("enterprise_domain"))
    raise ValueError(f"Unknown subscription: {subscription}")


async def poll_login(subscription: str, handle: Dict[str, Any], *, provider_id: str = "") -> Optional[Dict[str, Any]]:
    """轮询登录结果；成功返回 AuthInfo，进行中返回 None，失败抛异常。"""
    if subscription == "chatgpt":
        from . import chatgpt
        return chatgpt.poll_login(provider_id, handle)
    if subscription == "copilot":
        return await _copilot_poll_login(handle)
    raise ValueError(f"Unknown subscription: {subscription}")


async def get_valid_token(auth: Dict[str, Any], *, provider_id: str = "") -> Tuple[str, Dict[str, str]]:
    """返回 (access_token, extra_headers)；必要时自动刷新。

    extra_headers 包含订阅专用头，如 Copilot 的 X-GitHub-Api-Version。
    """
    sub = auth.get("subscription")
    if sub == "chatgpt":
        from .chatgpt import get_valid_token as get_chatgpt_token
        return await get_chatgpt_token(auth, provider_id=provider_id)
    if sub == "copilot":
        return await _copilot_get_valid_token(auth)
    # Claude 走 CLI 凭据复用，token 由原 CLI 负责刷新
    token = auth.get("access", "")
    return token, {}


def get_valid_token_sync(auth: Dict[str, Any], *, provider_id: str = "") -> Tuple[str, Dict[str, str]]:
    """同步版 get_valid_token，供同步代码路径（如 _headers）使用。

    在已有 event loop 中调用时，会在独立线程中运行协程。
    """
    if not auth.get("subscription"):
        return "", {}
    try:
        asyncio.get_running_loop()
    except RuntimeError:
        return asyncio.run(get_valid_token(auth, provider_id=provider_id))
    import concurrent.futures
    with concurrent.futures.ThreadPoolExecutor(max_workers=1) as pool:
        return pool.submit(asyncio.run, get_valid_token(auth, provider_id=provider_id)).result()


async def fetch_models(auth: Dict[str, Any], *, provider_id: str = "") -> list:
    """动态发现订阅可用模型列表，返回 [{"id": ...}]。"""
    sub = auth.get("subscription")
    if sub == "chatgpt":
        from .chatgpt import fetch_models as fetch_chatgpt_models
        return await fetch_chatgpt_models(auth, provider_id=provider_id)
    if sub == "copilot":
        return await _copilot_fetch_models(auth)
    raise ValueError(f"Unknown subscription: {sub}")


def fetch_models_sync(auth: Dict[str, Any], *, provider_id: str = "") -> list:
    """同步版 fetch_models，供同步代码路径使用。"""
    if not auth.get("subscription"):
        return []
    try:
        asyncio.get_running_loop()
    except RuntimeError:
        return asyncio.run(fetch_models(auth, provider_id=provider_id))
    import concurrent.futures
    with concurrent.futures.ThreadPoolExecutor(max_workers=1) as pool:
        return pool.submit(asyncio.run, fetch_models(auth, provider_id=provider_id)).result()


async def query_quota(auth: Dict[str, Any]) -> Dict[str, Any]:
    """查询订阅额度。"""
    sub = auth.get("subscription")
    if sub == "chatgpt":
        from .chatgpt import USAGE_URL
        return {"subscription": "chatgpt", "usage_url": USAGE_URL}
    if sub == "copilot":
        return await _copilot_query_quota(auth)
    if sub == "claude":
        return await _claude_query_quota(auth)
    raise ValueError(f"Unknown subscription: {sub}")


async def read_cli_credentials(subscription: str) -> Optional[Dict[str, Any]]:
    """从 CLI 工具的本地凭据文件读取，免登录复用。"""
    if subscription == "claude":
        return _read_claude_cli_credentials()
    return None


# ═══════════════════════════════════════════════════════════════════════════
# GitHub Copilot
# ═══════════════════════════════════════════════════════════════════════════
async def _copilot_start_login(enterprise_domain: Optional[str] = None) -> Dict[str, Any]:
    """申请 GitHub device code；github.com 用 Iv1.b507a08c87ecfe98，GHES 用 Ov23li8tweQw6odWQebz。"""
    domain = _normalize_github_domain(enterprise_domain)
    client_id = GITHUB_CLIENT_ID_GITHUB_COM if not enterprise_domain else GITHUB_CLIENT_ID_GHES
    resp = await _http_post_json(
        f"https://{domain}/login/device/code",
        body={"client_id": client_id, "scope": "read:user"},
    )
    return {
        "subscription": "copilot",
        "enterprise_domain": enterprise_domain or "",
        "github_domain": domain,
        "client_id": client_id,
        "device_code": resp["device_code"],
        "user_code": resp["user_code"],
        "verification_uri": resp.get("verification_uri", f"https://{domain}/login/device"),
        "interval": resp.get("interval", 5),
        "expires_at": int(time.time() * 1000) + resp.get("expires_in", 900) * 1000,
    }


async def _copilot_poll_login(handle: Dict[str, Any]) -> Optional[Dict[str, Any]]:
    """轮询 GitHub device code → 拿 GitHub access_token → 换 Copilot token。"""
    now_ms = int(time.time() * 1000)
    if now_ms >= handle["expires_at"]:
        raise RuntimeError("Device code expired")

    domain = handle["github_domain"]
    client_id = handle["client_id"]
    resp = await _http_post_json(
        f"https://{domain}/login/oauth/access_token",
        body={
            "client_id": client_id,
            "device_code": handle["device_code"],
            "grant_type": "urn:ietf:params:oauth:grant-type:device_code",
        },
    )
    if resp.get("error") or not resp.get("access_token"):
        return None

    github_token = resp["access_token"]
    # 用 GitHub token 换 Copilot token（短期 JWT）
    copilot_token = await _copilot_exchange_token(github_token, handle.get("enterprise_domain"))
    user_info = await _http_get_json(
        f"https://api.github.com/user",
        token=github_token,
    )
    return {
        "type": "oauth",
        "subscription": "copilot",
        "access": copilot_token["token"],
        "refresh": github_token,  # GitHub token 作为长期凭证，Copilot token 用它刷新
        "expires": copilot_token["expires_at"],
        "account_id": str(user_info.get("id", "")),
        "account_name": str(user_info.get("login") or user_info.get("name") or ""),
        "account_email": str(user_info.get("email") or ""),
        "enterprise_domain": handle.get("enterprise_domain", ""),
    }


async def _copilot_get_valid_token(auth: Dict[str, Any]) -> Tuple[str, Dict[str, str]]:
    """Copilot token 短期有效，过期前用 GitHub token 重新换。"""
    if _should_refresh(auth):
        await _copilot_refresh_token(auth)
    base = _copilot_api_base(auth.get("enterprise_domain"))
    extra = {
        "X-GitHub-Api-Version": COPILOT_API_VERSION,
        "Editor-Version": "chattree/1.0.0",
    }
    return auth["access"], extra


async def _copilot_refresh_token(auth: Dict[str, Any]) -> None:
    """用 GitHub refresh token 重新换 Copilot token。"""
    github_token = auth.get("refresh", "")
    copilot_token = await _copilot_exchange_token(github_token, auth.get("enterprise_domain"))
    auth["access"] = copilot_token["token"]
    auth["expires"] = copilot_token["expires_at"]


async def _copilot_exchange_token(github_token: str, enterprise_domain: Optional[str]) -> Dict[str, Any]:
    """GET https://api.github.com/copilot_internal/v2/token 换 Copilot token。"""
    resp = await _http_get_json(
        "https://api.github.com/copilot_internal/v2/token",
        token=github_token,
    )
    return {
        "token": resp["token"],
        "expires_at": int(resp.get("expires_at", int(time.time() + 1800)) * 1000),
    }


async def _copilot_fetch_models(auth: Dict[str, Any]) -> list:
    """GET https://api.githubcopilot.com/models 拉取模型列表。"""
    token, extra = await _copilot_get_valid_token(auth)
    base = _copilot_api_base(auth.get("enterprise_domain"))
    resp = await _http_get_json(f"{base}/models", token=token, extra_headers=extra)
    return _parse_copilot_models(resp)


async def _copilot_query_quota(auth: Dict[str, Any]) -> Dict[str, Any]:
    """GET https://api.github.com/copilot_internal/user 查询 Copilot 额度。"""
    github_token = auth.get("refresh", "")
    resp = await _http_get_json(
        "https://api.github.com/copilot_internal/user",
        token=github_token,
    )
    return _normalize_copilot_quota(resp)


# ═══════════════════════════════════════════════════════════════════════════
# Claude (CLI 凭据复用 + 额度查询)
# ═══════════════════════════════════════════════════════════════════════════
def _read_claude_cli_credentials() -> Optional[Dict[str, Any]]:
    """读取 ~/.claude/.credentials.json，支持 claudeAiOauth / claude.ai_oauth 两种 key。"""
    import os
    path = os.path.expanduser("~/.claude/.credentials.json")
    if not os.path.exists(path):
        return None
    try:
        with open(path, "r", encoding="utf-8") as f:
            data = json.load(f)
        oauth = data.get("claudeAiOauth") or data.get("claude.ai_oauth") or {}
        if not oauth.get("accessToken"):
            return None
        claims = _decode_jwt_claims(oauth["accessToken"])
        return {
            "type": "oauth",
            "subscription": "claude",
            "access": oauth["accessToken"],
            "refresh": oauth.get("refreshToken", ""),
            "expires": int(oauth.get("expiresAt", 0)),
            "account_id": str(claims.get("sub") or claims.get("organization_uuid") or ""),
            "account_name": str(claims.get("name") or ""),
            "account_email": str(claims.get("email") or ""),
        }
    except Exception as e:
        logger.warning(f"读取 Claude CLI 凭据失败: {e}")
        return None


async def _claude_query_quota(auth: Dict[str, Any]) -> Dict[str, Any]:
    """GET https://api.anthropic.com/api/oauth/usage 查询 Claude 订阅额度。"""
    resp = await _http_get_json(
        "https://api.anthropic.com/api/oauth/usage",
        token=auth.get("access", ""),
        extra_headers={"anthropic-beta": "oauth-2025-04-20"},
    )
    return _normalize_claude_quota(resp)


# ═══════════════════════════════════════════════════════════════════════════
# 共用工具
# ═══════════════════════════════════════════════════════════════════════════
def _should_refresh(auth: Dict[str, Any]) -> bool:
    expires = auth.get("expires", 0)
    if not expires:
        return True
    return int(time.time() * 1000) + _EAGER_REFRESH_MS >= expires


def _http_request_with_error(req: urllib.request.Request) -> dict:
    """执行 HTTP 请求，将网络/认证/限流错误转为 SubscriptionError。"""
    try:
        with urllib.request.urlopen(req, timeout=_HTTP_TIMEOUT) as resp:
            return json.loads(resp.read().decode("utf-8"))
    except urllib.error.HTTPError as e:
        status = e.code
        body = ""
        try:
            body = e.read().decode("utf-8", errors="replace")
        except Exception:
            pass
        try:
            payload = json.loads(body)
        except ValueError:
            payload = {}
        error = payload.get("error") or {}
        code = error.get("code", "") if isinstance(error, dict) else str(error)
        message = (
            error.get("message") if isinstance(error, dict) else payload.get("error_description")
        ) or payload.get("detail") or body or str(e.reason)
        raise SubscriptionError(f"订阅服务请求失败（{status}）：{str(message)[:500]}", status=status, code=code)
    except urllib.error.URLError as e:
        reason = str(e.reason) if e.reason else str(e)
        if "timed out" in reason.lower():
            raise SubscriptionError("订阅服务连接超时，请检查网络或代理", status=0)
        if "SSL" in reason or "ssl" in reason.lower() or "certificate" in reason.lower():
            raise SubscriptionError("订阅服务安全连接失败，请检查证书或代理", status=0)
        if "getaddrinfo" in reason.lower() or "name" in reason.lower():
            raise SubscriptionError("无法解析订阅服务域名，请检查 DNS（域名系统）设置", status=0)
        raise SubscriptionError(f"无法连接订阅服务：{reason}", status=0)


async def _http_post_json(url: str, body: Dict[str, Any], token: Optional[str] = None, extra_headers: Optional[Dict[str, str]] = None) -> Dict[str, Any]:
    """异步 POST JSON。"""
    loop = asyncio.get_event_loop()

    def _do() -> Dict[str, Any]:
        headers = {"Content-Type": "application/json", "Accept": "application/json"}
        if token:
            headers["Authorization"] = f"Bearer {token}"
        if extra_headers:
            headers.update(extra_headers)
        req = urllib.request.Request(
            url,
            data=json.dumps(body).encode("utf-8"),
            headers=headers,
            method="POST",
        )
        return _http_request_with_error(req)

    return await loop.run_in_executor(None, _do)


async def _http_get_json(url: str, token: Optional[str] = None, extra_headers: Optional[Dict[str, str]] = None) -> Dict[str, Any]:
    """异步 GET JSON。"""
    loop = asyncio.get_event_loop()

    def _do() -> Dict[str, Any]:
        headers = {"Accept": "application/json"}
        if token:
            headers["Authorization"] = f"Bearer {token}"
        if extra_headers:
            headers.update(extra_headers)
        req = urllib.request.Request(url, headers=headers, method="GET")
        return _http_request_with_error(req)

    return await loop.run_in_executor(None, _do)


def _decode_jwt_claims(token: str) -> Dict[str, Any]:
    """解码 JWT payload（不验签），返回 claims dict；失败返回空 dict。"""
    if not token:
        return {}
    try:
        parts = token.split(".")
        if len(parts) < 2:
            return {}
        payload = parts[1]
        padded = payload + "=" * (-len(payload) % 4)
        decoded = base64.urlsafe_b64decode(padded)
        return json.loads(decoded)
    except Exception as e:
        logger.warning(f"解析 JWT 失败: {e}")
        return {}


def _parse_copilot_models(resp: Any) -> list:
    """Copilot /models 响应：data[]，每条含 id/name/model_picker_enabled。"""
    entries = resp.get("data") if isinstance(resp, dict) else resp
    models = []
    for entry in entries or []:
        if not isinstance(entry, dict):
            continue
        if not entry.get("model_picker_enabled", True):
            continue
        model_id = entry.get("id") or entry.get("name")
        if model_id:
            models.append({
                "id": str(model_id),
                "owned_by": entry.get("vendor"),
            })
    models.sort(key=lambda m: m["id"])
    return models


def _normalize_github_domain(enterprise_domain: Optional[str]) -> str:
    """归一化 GitHub 域名：剥离协议、小写、拒绝 userinfo。"""
    if not enterprise_domain:
        return "github.com"
    domain = enterprise_domain.strip()
    if "://" in domain:
        domain = domain.split("://", 1)[1]
    if "@" in domain.split("/")[0]:
        raise ValueError("GitHub domain must not contain userinfo")
    return domain.lower().rstrip("/")


def _copilot_api_base(enterprise_domain: Optional[str]) -> str:
    """Copilot API base URL：github.com 用 api.githubcopilot.com，GHES 用 copilot-api.{domain}。"""
    if not enterprise_domain:
        return COPILOT_API_BASE_GITHUB_COM
    domain = _normalize_github_domain(enterprise_domain)
    return f"https://copilot-api.{domain}"


def _normalize_copilot_quota(resp: Dict[str, Any]) -> Dict[str, Any]:
    """归一化 Copilot copilot_internal/user 响应。"""
    return {
        "subscription": "copilot",
        "plan": resp.get("copilot_plan"),
        "quota_snapshots": resp.get("quota_snapshots") or {},
    }


def _normalize_claude_quota(resp: Dict[str, Any]) -> Dict[str, Any]:
    """归一化 Claude oauth/usage 响应。"""
    return {
        "subscription": "claude",
        "windows": resp,  # 直接返回 five_hour/seven_day/seven_day_opus/seven_day_sonnet 等
    }
