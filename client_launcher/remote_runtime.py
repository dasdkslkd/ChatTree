"""使用与桌面端同版本的 GitHub 发布文件部署远端服务。"""
from __future__ import annotations

import asyncio
import base64
import hashlib
import re
import shlex
import uuid
from pathlib import Path

import httpx

from backend.core.server import SERVER_VERSION
from client_launcher.models import LauncherError


_REPOSITORY = "dasdkslkd/ChatTree"
_TAG = f"v{SERVER_VERSION}"
_TARGETS = {
    "Linux x86_64": "linux-x64",
    "Darwin arm64": "macos-arm64",
    "Windows AMD64": "windows-x64.exe",
}
MISSING_RUNTIME = 44


def runtime_asset(platform: str) -> str:
    target = _TARGETS.get(platform)
    if not target:
        raise LauncherError(
            "remote_platform_unsupported",
            f"暂不支持远程平台 {platform}。支持 Linux x64、macOS arm64 和 Windows x64。",
            False, 422,
        )
    return f"ChatTree-Runtime-{SERVER_VERSION}-{target}"


def _file_digest(path: Path) -> str:
    with path.open("rb") as stream:
        return hashlib.file_digest(stream, "sha256").hexdigest()


async def cached_runtime(client: httpx.AsyncClient, client_home: Path, asset: str) -> tuple[Path, str]:
    path = client_home / "runtimes" / SERVER_VERSION / asset
    metadata_url = f"https://api.github.com/repos/{_REPOSITORY}/releases/tags/{_TAG}"
    download_url = f"https://github.com/{_REPOSITORY}/releases/download/{_TAG}/{asset}"
    try:
        response = await client.get(metadata_url, timeout=30)
        response.raise_for_status()
        release = response.json()
        if not isinstance(release, dict) or release.get("tag_name") != _TAG:
            raise ValueError("发布标签不匹配")
        digest = next(
            (item.get("digest") for item in release["assets"] if item["name"] == asset),
            None,
        )
        if not isinstance(digest, str) or not re.fullmatch(r"sha256:[0-9a-f]{64}", digest):
            raise LauncherError(
                "remote_asset_unavailable", f"GitHub 发布中缺少 {asset} 或有效的校验摘要。", False, 502,
            )
        expected = digest.removeprefix("sha256:")
        if path.is_file() and await asyncio.to_thread(_file_digest, path) == expected:
            return path, expected

        path.parent.mkdir(parents=True, exist_ok=True)
        staging = path.with_name(f"{asset}.{uuid.uuid4().hex}.part")
        try:
            actual = hashlib.sha256()
            async with client.stream("GET", download_url, follow_redirects=True, timeout=60) as stream:
                stream.raise_for_status()
                with staging.open("xb") as output:
                    async for chunk in stream.aiter_bytes(256 * 1024):
                        actual.update(chunk)
                        output.write(chunk)
            if actual.hexdigest() != expected:
                raise LauncherError(
                    "remote_asset_corrupt", f"{asset} 下载校验失败，已取消部署。", True, 502,
                )
            staging.replace(path)
        finally:
            staging.unlink(missing_ok=True)
        return path, expected
    except httpx.HTTPStatusError as exc:
        status = exc.response.status_code
        raise LauncherError(
            "remote_download_failed", f"GitHub 无法提供 {asset}（HTTP {status}）。", status != 404, 502,
        ) from exc
    except (httpx.HTTPError, OSError, ValueError, KeyError, TypeError) as exc:
        raise LauncherError(
            "remote_download_failed", f"从 GitHub 获取或缓存 {asset} 失败：{exc}", True, 502,
        ) from exc


def powershell(script: str) -> str:
    # 默认登录解释器可能是 cmd 或 PowerShell，避免它们提前展开变量。
    encoded = base64.b64encode(script.encode("utf-16le")).decode("ascii")
    return f"powershell.exe -NoLogo -NoProfile -NonInteractive -EncodedCommand {encoded}"


def server_command(asset: str, *args: str) -> str:
    path = f".chattree/bin/{SERVER_VERSION}/{asset}"
    if asset.endswith(".exe"):
        return powershell(
            f"$exe = [IO.Path]::Combine($env:USERPROFILE, '{path}'); "
            f"if (![IO.File]::Exists($exe)) {{ exit {MISSING_RUNTIME} }}; "
            f"& $exe server {' '.join(args)}; exit $LASTEXITCODE"
        )
    return "sh -c " + shlex.quote(
        f'exe="$HOME/{path}"; test -f "$exe" || exit {MISSING_RUNTIME}; '
        f'exec "$exe" server {shlex.join(args)}'
    )


def install_command(asset: str, digest: str) -> str:
    # 二进制经 SSH 标准输入传送；断线导致的短写不能成为可执行文件。
    directory = f".chattree/bin/{SERVER_VERSION}"
    staging = f"{asset}.{uuid.uuid4().hex}.part"
    if asset.endswith(".exe"):
        return powershell(f"""
$ErrorActionPreference = 'Stop'
$dir = [IO.Path]::Combine($env:USERPROFILE, '{directory}')
[void][IO.Directory]::CreateDirectory($dir)
$temp = [IO.Path]::Combine($dir, '{staging}')
$target = [IO.Path]::Combine($dir, '{asset}')
try {{
    $file = [IO.File]::Open($temp, [IO.FileMode]::CreateNew)
    $sha = [Security.Cryptography.SHA256]::Create()
    try {{
        [Console]::OpenStandardInput().CopyTo($file)
        $file.Position = 0
        $actual = [BitConverter]::ToString($sha.ComputeHash($file)).Replace('-', '')
    }} finally {{ $file.Dispose(); $sha.Dispose() }}
    if ($actual -ne '{digest}') {{ exit 45 }}
    if (![IO.File]::Exists($target)) {{ [IO.File]::Move($temp, $target) }}
}} finally {{
    [IO.File]::Delete($temp)
}}
""")
    checksum = "shasum -a 256" if asset.endswith("-macos-arm64") else "sha256sum"
    return "sh -c " + shlex.quote(f"""
set -eu
umask 077
dir="$HOME/{directory}"
mkdir -p "$dir"
cd "$dir"
trap 'rm -f {staging}' EXIT
cat > {staging}
sum=$({checksum} {staging})
test "${{sum%% *}}" = "{digest}" || exit 45
chmod 700 {staging}
mv -n {staging} {asset}
""")
