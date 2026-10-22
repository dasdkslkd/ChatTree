from __future__ import annotations

import asyncio
import inspect
from collections.abc import AsyncGenerator, Awaitable, Callable, Iterable
from typing import TypeAlias
from urllib.parse import quote, urljoin, urlsplit
from uuid import UUID

import anyio
import httpx
from fastapi import APIRouter
from starlette.background import BackgroundTask
from starlette.requests import Request
from starlette.responses import StreamingResponse
from starlette.types import Receive, Scope, Send

from client_launcher.http_errors import REQUEST_ID_RE, canonical_request_id
from client_launcher.models import EndpointLease


DEFAULT_MAX_BODY_BYTES = 64 * 1024 * 1024
DEFAULT_CONNECT_TIMEOUT = 5.0
CONNECTION_LEASE_HEADER = "X-ChatTree-Connection-Lease-ID"
_CONNECTION_LEASE_HEADER_BYTES = CONNECTION_LEASE_HEADER.lower().encode("ascii")

_PROXY_METHODS = (
    "DELETE",
    "GET",
    "HEAD",
    "OPTIONS",
    "PATCH",
    "POST",
    "PUT",
    "TRACE",
)
_CONTENT_LENGTH_METHODS = frozenset({"PATCH", "POST", "PUT"})
_HOP_BY_HOP_HEADERS = frozenset(
    {
        b"connection",
        b"keep-alive",
        b"proxy-authenticate",
        b"proxy-authorization",
        b"proxy-connection",
        b"te",
        b"trailer",
        b"transfer-encoding",
        b"upgrade",
    }
)

Endpoint: TypeAlias = str | httpx.URL
ResolvedEndpoint: TypeAlias = Endpoint | EndpointLease | None
EndpointResolverResult: TypeAlias = ResolvedEndpoint | Awaitable[ResolvedEndpoint]
EndpointResolver: TypeAlias = Callable[[str], EndpointResolverResult]
RawHeader: TypeAlias = tuple[bytes, bytes]


class ProxyError(RuntimeError):
    code = "proxy_error"
    status_code = 502
    retryable = False

    def __init__(self, message: str) -> None:
        super().__init__(message)
        self.message = message
        self.connection_lease_id: str | None = None


class ProxyEndpointUnavailable(ProxyError):
    code = "profile_not_ready"
    status_code = 503
    retryable = True

    def __init__(self, profile_id: str) -> None:
        self.profile_id = profile_id
        super().__init__(f"Profile '{profile_id}' does not have a ready endpoint")


class ProxyRequestBodyTooLarge(ProxyError):
    code = "request_body_too_large"
    status_code = 413
    retryable = False

    def __init__(self, limit_bytes: int) -> None:
        self.limit_bytes = limit_bytes
        super().__init__(f"Request body exceeds the {limit_bytes}-byte limit")


class ProxyStaleConnectionEpoch(ProxyError):
    code = "stale_connection_epoch"
    status_code = 409
    retryable = False

    def __init__(
        self,
        profile_id: str,
        *,
        current_connection_epoch: int | None = None,
        expected_connection_epoch: int | None = None,
        connection_lease_id: str | None = None,
    ) -> None:
        self.profile_id = profile_id
        details: dict[str, int] = {}
        if expected_connection_epoch is not None:
            details["expected_connection_epoch"] = expected_connection_epoch
        if current_connection_epoch is not None:
            details["current_connection_epoch"] = current_connection_epoch
        self.details = details
        super().__init__(f"Connection lease for Profile '{profile_id}' is stale")
        self.connection_lease_id = connection_lease_id


class ProxyUpstreamTransportError(ProxyError):
    code = "proxy_upstream_unavailable"
    status_code = 502
    retryable = True

    def __init__(
        self,
        profile_id: str,
        connection_epoch: int | None = None,
    ) -> None:
        self.profile_id = profile_id
        self.connection_epoch = connection_epoch
        super().__init__(f"Unable to reach the Server for profile '{profile_id}'")


class _UpstreamCloser:
    def __init__(self, response: httpx.Response) -> None:
        self._response = response
        self._called = False

    async def __call__(self) -> None:
        if self._called:
            return
        self._called = True
        with anyio.CancelScope(shield=True):
            await self._response.aclose()


class _ClosingStreamingResponse(StreamingResponse):
    def __init__(
        self,
        content: AsyncGenerator[bytes, None],
        *,
        status_code: int,
        raw_headers: list[RawHeader],
        closer: _UpstreamCloser,
    ) -> None:
        self._closer = closer
        super().__init__(
            content,
            status_code=status_code,
            background=BackgroundTask(closer),
        )
        self.raw_headers = raw_headers

    async def __call__(self, scope: Scope, receive: Receive, send: Send) -> None:
        try:
            await super().__call__(scope, receive, send)
        finally:
            try:
                await self.body_iterator.aclose()
            finally:
                await self._closer()


class ProxyHandler:
    """Forward requests to endpoints returned for ready profile sessions.

    The resolver is the readiness boundary: it must return an endpoint only while
    the profile is ready and return ``None`` for every other session state. Both
    synchronous and asynchronous resolvers are accepted.
    """

    def __init__(
        self,
        resolve_endpoint: EndpointResolver,
        http_client: httpx.AsyncClient,
        *,
        max_body_bytes: int = DEFAULT_MAX_BODY_BYTES,
        connect_timeout: float = DEFAULT_CONNECT_TIMEOUT,
        require_connection_lease: bool = False,
    ) -> None:
        if max_body_bytes < 0:
            raise ValueError("max_body_bytes must be non-negative")
        if connect_timeout <= 0:
            raise ValueError("connect_timeout must be positive")
        if not isinstance(require_connection_lease, bool):
            raise ValueError("require_connection_lease must be a boolean")

        self._resolve_endpoint = resolve_endpoint
        self._http_client = http_client
        self._max_body_bytes = max_body_bytes
        self._require_connection_lease = require_connection_lease
        self._timeout = httpx.Timeout(
            connect=connect_timeout,
            read=None,
            write=connect_timeout,
            pool=connect_timeout,
        )

    async def __call__(
        self,
        request: Request,
        profile_id: str,
        path: str,
    ) -> StreamingResponse:
        resolved = await self._ready_endpoint(profile_id)
        if isinstance(resolved, EndpointLease):
            endpoint = resolved.endpoint
            connection_epoch = resolved.connection_epoch
            connection_lease_id = resolved.connection_lease_id
            invalidated = resolved.invalidated
            if resolved.profile_id != profile_id:
                raise ProxyStaleConnectionEpoch(
                    profile_id,
                    current_connection_epoch=connection_epoch,
                    connection_lease_id=connection_lease_id,
                )
        else:
            endpoint = resolved
            connection_epoch = None
            connection_lease_id = None
            invalidated = None
        try:
            return await self._forward_resolved(
                request,
                profile_id=profile_id,
                path=path,
                endpoint=endpoint,
                connection_epoch=connection_epoch,
                connection_lease_id=connection_lease_id,
                invalidated=invalidated,
            )
        except ProxyError as exc:
            if connection_lease_id is not None:
                exc.connection_lease_id = connection_lease_id
            raise

    async def _forward_resolved(
        self,
        request: Request,
        *,
        profile_id: str,
        path: str,
        endpoint: Endpoint,
        connection_epoch: int | None,
        connection_lease_id: str | None,
        invalidated: asyncio.Event | None,
    ) -> StreamingResponse:
        _validate_connection_lease(
            request,
            profile_id=profile_id,
            current_connection_epoch=connection_epoch,
            current_connection_lease_id=connection_lease_id,
            invalidated=invalidated,
            required=self._require_connection_lease,
        )
        target_url = _target_url(endpoint, request, profile_id, path)
        body = await _read_bounded_body(request, self._max_body_bytes)
        request_headers = _request_headers(request, target_url, body)
        upstream_request = httpx.Request(
            request.method,
            target_url,
            headers=request_headers,
            content=body,
            extensions={"timeout": self._timeout.as_dict()},
        )

        _raise_if_invalidated(
            profile_id,
            connection_epoch=connection_epoch,
            connection_lease_id=connection_lease_id,
            invalidated=invalidated,
        )
        try:
            upstream_response = await self._http_client.send(
                upstream_request,
                stream=True,
                follow_redirects=False,
            )
        except httpx.TransportError as exc:
            raise ProxyUpstreamTransportError(
                profile_id,
                connection_epoch,
            ) from exc

        upstream_request_id = _response_request_id(
            upstream_response.headers.raw
        )
        if upstream_request_id is not None:
            request.state.request_id = upstream_request_id

        closer = _UpstreamCloser(upstream_response)
        return _ClosingStreamingResponse(
            _response_body(upstream_response, closer, invalidated),
            status_code=upstream_response.status_code,
            raw_headers=_response_headers(
                upstream_response.headers.raw,
                target_url=target_url,
                profile_id=profile_id,
                connection_lease_id=connection_lease_id,
            ),
            closer=closer,
        )

    async def _ready_endpoint(
        self,
        profile_id: str,
    ) -> Endpoint | EndpointLease:
        resolved = self._resolve_endpoint(profile_id)
        if inspect.isawaitable(resolved):
            resolved = await resolved
        if isinstance(resolved, EndpointLease):
            return resolved
        if resolved is None or (isinstance(resolved, str) and not resolved.strip()):
            raise ProxyEndpointUnavailable(profile_id)
        return resolved


def create_proxy_router(
    resolve_endpoint: EndpointResolver,
    http_client: httpx.AsyncClient,
    max_body_bytes: int = DEFAULT_MAX_BODY_BYTES,
    *,
    connect_timeout: float = DEFAULT_CONNECT_TIMEOUT,
) -> APIRouter:
    handler = ProxyHandler(
        resolve_endpoint,
        http_client,
        max_body_bytes=max_body_bytes,
        connect_timeout=connect_timeout,
        require_connection_lease=True,
    )
    router = APIRouter()

    async def proxy_request(
        request: Request,
        profile_id: str,
        path: str,
    ) -> StreamingResponse:
        return await handler(request, profile_id, path)

    router.add_api_route(
        "/p/{profile_id}/api/v1/{path:path}",
        proxy_request,
        methods=list(_PROXY_METHODS),
        name="proxy_server_api",
    )
    # OAuth 浏览器导航没有应用连接头；仅此固定回调由服务器校验随机状态和授权码。
    callback_handler = ProxyHandler(
        resolve_endpoint, http_client, max_body_bytes=max_body_bytes,
        connect_timeout=connect_timeout,
    )

    @router.get("/p/{profile_id}/auth/chatgpt/{provider_id}/callback")
    async def chatgpt_callback(request: Request, profile_id: str, provider_id: str):
        return await callback_handler(
            request, profile_id, f"config/providers/{quote(provider_id, safe='')}/auth/callback",
        )

    return router


def _validate_connection_lease(
    request: Request,
    *,
    profile_id: str,
    current_connection_epoch: int | None,
    current_connection_lease_id: str | None,
    invalidated: asyncio.Event | None,
    required: bool,
) -> None:
    _raise_if_invalidated(
        profile_id,
        connection_epoch=current_connection_epoch,
        connection_lease_id=current_connection_lease_id,
        invalidated=invalidated,
    )
    values = [
        value
        for name, value in request.scope.get("headers", ())
        if name.lower() == _CONNECTION_LEASE_HEADER_BYTES
    ]
    if not values and not required:
        return
    supplied = _canonical_lease_header(values)
    if (
        supplied is None
        or current_connection_lease_id is None
        or supplied != current_connection_lease_id
    ):
        raise ProxyStaleConnectionEpoch(
            profile_id,
            current_connection_epoch=current_connection_epoch,
            connection_lease_id=current_connection_lease_id,
        )


def _canonical_lease_header(values: list[bytes]) -> str | None:
    if len(values) != 1:
        return None
    try:
        value = values[0].decode("ascii")
        canonical = str(UUID(value))
    except (UnicodeDecodeError, ValueError):
        return None
    return value if value == canonical else None


def _raise_if_invalidated(
    profile_id: str,
    *,
    connection_epoch: int | None,
    connection_lease_id: str | None,
    invalidated: asyncio.Event | None,
) -> None:
    if invalidated is not None and invalidated.is_set():
        raise ProxyStaleConnectionEpoch(
            profile_id,
            expected_connection_epoch=connection_epoch,
            connection_lease_id=connection_lease_id,
        )


async def _read_bounded_body(request: Request, limit_bytes: int) -> bytes:
    content_length = request.headers.get("content-length")
    if content_length is not None:
        try:
            declared_length = int(content_length)
        except ValueError:
            declared_length = None
        if declared_length is not None and declared_length > limit_bytes:
            raise ProxyRequestBodyTooLarge(limit_bytes)

    body = bytearray()
    async for chunk in request.stream():
        if len(body) + len(chunk) > limit_bytes:
            raise ProxyRequestBodyTooLarge(limit_bytes)
        body.extend(chunk)
    return bytes(body)


def _target_url(
    endpoint: Endpoint,
    request: Request,
    profile_id: str,
    path: str,
) -> httpx.URL:
    try:
        base_url = httpx.URL(endpoint)
    except (TypeError, httpx.InvalidURL) as exc:
        raise ProxyEndpointUnavailable(profile_id) from exc

    if base_url.scheme not in {"http", "https"} or not base_url.host:
        raise ProxyEndpointUnavailable(profile_id)

    marker = b"/api/v1/"
    incoming_raw_path = request.scope.get("raw_path")
    marker_index = (
        incoming_raw_path.find(marker)
        if isinstance(incoming_raw_path, bytes)
        else -1
    )
    if marker_index >= 0:
        target_raw_path = incoming_raw_path[marker_index:]
    else:
        target_raw_path = httpx.URL(f"/api/v1/{path}").raw_path

    query = request.scope.get("query_string", b"")
    if query:
        target_raw_path += b"?" + query
    return base_url.copy_with(raw_path=target_raw_path)


def _request_headers(
    request: Request,
    target_url: httpx.URL,
    body: bytes,
) -> list[RawHeader]:
    request_id = getattr(request.state, "request_id", None)
    canonical_id = canonical_request_id(
        request_id if isinstance(request_id, str) else None
    )
    request.state.request_id = canonical_id
    excluded = {
        b"content-length",
        b"host",
        b"x-request-id",
        _CONNECTION_LEASE_HEADER_BYTES,
    }
    headers = _filtered_headers(
        request.scope.get("headers", ()),
        extra_excluded=excluded,
    )
    headers.append((b"host", target_url.netloc))
    if body or request.method.upper() in _CONTENT_LENGTH_METHODS:
        headers.append((b"content-length", str(len(body)).encode("ascii")))
    headers.append((b"x-request-id", canonical_id.encode("ascii")))
    return headers


def _filtered_headers(
    raw_headers: Iterable[RawHeader],
    *,
    extra_excluded: set[bytes] | None = None,
) -> list[RawHeader]:
    headers = list(raw_headers)
    excluded = set(_HOP_BY_HOP_HEADERS)
    if extra_excluded:
        excluded.update(extra_excluded)

    for name, value in headers:
        if name.lower() != b"connection":
            continue
        excluded.update(
            token.strip().lower()
            for token in value.split(b",")
            if token.strip()
        )

    return [
        (name, value)
        for name, value in headers
        if name.lower() not in excluded
    ]


def _response_headers(
    raw_headers: Iterable[RawHeader],
    *,
    target_url: httpx.URL,
    profile_id: str,
    connection_lease_id: str | None,
) -> list[RawHeader]:
    headers = _filtered_headers(
        raw_headers,
        extra_excluded={_CONNECTION_LEASE_HEADER_BYTES},
    )
    response_headers = [
        (
            name,
            _rewrite_location(value, target_url, profile_id)
            if name.lower() == b"location"
            else value,
        )
        for name, value in headers
    ]
    if connection_lease_id is not None:
        response_headers.append(
            (
                _CONNECTION_LEASE_HEADER_BYTES,
                connection_lease_id.encode("ascii"),
            )
        )
    return response_headers


def _response_request_id(raw_headers: Iterable[RawHeader]) -> str | None:
    values = [
        value
        for name, value in raw_headers
        if name.lower() == b"x-request-id"
    ]
    if len(values) != 1:
        return None
    try:
        request_id = values[0].decode("ascii")
    except UnicodeDecodeError:
        return None
    return request_id if REQUEST_ID_RE.fullmatch(request_id) else None


def _rewrite_location(
    value: bytes,
    target_url: httpx.URL,
    profile_id: str,
) -> bytes:
    try:
        location = value.decode("latin-1")
        target = urlsplit(str(target_url))
        resolved = urlsplit(urljoin(str(target_url), location))
        target_port = target.port or (443 if target.scheme == "https" else 80)
        resolved_port = resolved.port or (
            443 if resolved.scheme == "https" else 80
        )
    except (UnicodeError, ValueError):
        return value

    same_origin = (
        resolved.scheme.lower() == target.scheme.lower()
        and (resolved.hostname or "").lower() == (target.hostname or "").lower()
        and resolved_port == target_port
    )
    if not same_origin or not (
        resolved.path == "/api/v1" or resolved.path.startswith("/api/v1/")
    ):
        return value

    rewritten = f"/p/{quote(profile_id, safe='')}{resolved.path}"
    if resolved.query:
        rewritten += f"?{resolved.query}"
    if resolved.fragment:
        rewritten += f"#{resolved.fragment}"
    try:
        return rewritten.encode("latin-1")
    except UnicodeEncodeError:
        return value


async def _response_body(
    response: httpx.Response,
    closer: _UpstreamCloser,
    invalidated: asyncio.Event | None = None,
) -> AsyncGenerator[bytes, None]:
    try:
        if invalidated is not None and invalidated.is_set():
            return
        if response.is_stream_consumed:
            if response.content:
                yield response.content
            return
        if invalidated is None:
            async for chunk in response.aiter_raw():
                yield chunk
            return

        iterator = response.aiter_raw().__aiter__()

        async def read_next(scope: anyio.CancelScope) -> bytes:
            # 通过取消作用域结束读取，保留 HTTPcore 的连接关闭屏蔽。
            with scope:
                return await anext(iterator)
            raise asyncio.CancelledError

        invalidated_task = asyncio.create_task(invalidated.wait())
        next_chunk_task: asyncio.Task[bytes] | None = None
        try:
            while True:
                read_scope = anyio.CancelScope()
                next_chunk_task = asyncio.create_task(read_next(read_scope))
                done, _ = await asyncio.wait(
                    (next_chunk_task, invalidated_task),
                    return_when=asyncio.FIRST_COMPLETED,
                )
                if invalidated_task in done:
                    return
                try:
                    chunk = next_chunk_task.result()
                except StopAsyncIteration:
                    return
                next_chunk_task = None
                yield chunk
        finally:
            with anyio.CancelScope(shield=True):
                if next_chunk_task is not None and not next_chunk_task.done():
                    read_scope.cancel()
                invalidated_task.cancel()
                await asyncio.gather(
                    *[task for task in (next_chunk_task, invalidated_task) if task is not None],
                    return_exceptions=True,
                )
    finally:
        await closer()
