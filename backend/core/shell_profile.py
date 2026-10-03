from __future__ import annotations

import base64
import os
import platform as platform_module
import shutil
from dataclasses import asdict, dataclass
from typing import Any, Literal, Optional


ShellId = Literal["pwsh", "bash", "zsh", "sh"]
PlatformId = Literal["windows", "linux", "darwin"]


@dataclass(frozen=True)
class ShellProfile:
    id: ShellId
    platform: PlatformId
    display_name: str
    executable: str
    args_template: list[str]
    path_separator: str
    line_ending: str
    highlighter_language: Literal["powershell", "bash"]

    def command_argv(self, command: str) -> list[str]:
        if self.id == "pwsh":
            command = base64.b64encode(f"{command}\nif (-not $?) {{ exit 1 }}".encode("utf-8")).decode("ascii")
        return [self.executable, *[part.replace("{command}", command) for part in self.args_template]]

    def snapshot(self) -> dict[str, Any]:
        return asdict(self)


class ShellProfileResolver:
    def __init__(
        self,
        *,
        platform: Optional[str] = None,
        shell: Optional[str] = None,
        executable: Optional[str] = None,
        allowed_shells: Optional[list[str]] = None,
    ) -> None:
        self._platform = platform
        self._shell = shell
        self._executable = executable
        self._allowed_shells = {str(item).lower() for item in allowed_shells or []}

    def resolve(self) -> ShellProfile:
        platform_id = self._resolve_platform()
        shell_id = self._resolve_shell(platform_id)
        if self._allowed_shells and shell_id not in self._allowed_shells and "auto" not in self._allowed_shells:
            raise ValueError(f"shell '{shell_id}' is not allowed")
        executable = self._executable
        if platform_id == "windows":
            executable = shutil.which(executable or "pwsh")
            if executable is None:
                raise FileNotFoundError("Windows 命令执行需要 PowerShell 7.6 或更新版本，请安装并将其加入环境变量搜索路径。")
            executable = os.path.abspath(executable)
        return _profile_for(platform_id, shell_id, executable=executable)

    def _resolve_platform(self) -> PlatformId:
        raw = (self._platform or "").lower()
        if raw in {"windows", "win32", "cygwin", "msys"}:
            return "windows"
        if raw in {"darwin", "mac", "macos"}:
            return "darwin"
        if raw in {"linux", "posix"}:
            return "linux"
        system = platform_module.system().lower()
        if system == "windows" or os.name == "nt":
            return "windows"
        if system == "darwin":
            return "darwin"
        return "linux"

    def _resolve_shell(self, platform_id: PlatformId) -> ShellId:
        if platform_id == "windows":
            if self._shell and self._shell.lower() != "auto" and _normalize_shell(self._shell) != "pwsh":
                raise ValueError("Windows 命令执行只支持 PowerShell 7。")
            return "pwsh"
        requested = _normalize_shell(self._shell)
        if requested == "pwsh":
            raise ValueError("Linux 和 macOS 命令执行只支持 Bash、Zsh 或 POSIX sh。")
        if requested:
            return requested
        env_shell = os.environ.get("SHELL", "")
        normalized = _normalize_shell(env_shell)
        if normalized in {"bash", "zsh", "sh"}:
            return normalized
        if shutil.which("bash"):
            return "bash"
        if shutil.which("zsh"):
            return "zsh"
        return "sh"


def _normalize_shell(value: Optional[str]) -> Optional[ShellId]:
    if not value:
        return None
    name = str(value).replace("\\", "/").rsplit("/", 1)[-1].lower()
    if name.endswith(".exe"):
        name = name[:-4]
    if name == "pwsh":
        return "pwsh"
    if name == "bash":
        return "bash"
    if name == "zsh":
        return "zsh"
    if name == "sh":
        return "sh"
    return None


def _profile_for(platform_id: PlatformId, shell_id: ShellId, *, executable: Optional[str]) -> ShellProfile:
    if platform_id == "windows":
        return ShellProfile(
            id=shell_id,
            platform=platform_id,
            display_name="PowerShell 7.6",
            executable=executable or shell_id,
            args_template=["-NoLogo", "-NoProfile", "-NonInteractive", "-ExecutionPolicy", "Bypass", "-Command", "$OutputEncoding = [System.Text.UTF8Encoding]::new($false); [Console]::OutputEncoding = [System.Text.UTF8Encoding]::new($false); . ([scriptblock]::Create([System.Text.Encoding]::UTF8.GetString([System.Convert]::FromBase64String('{command}'))))"],
            path_separator="\\",
            line_ending="\r\n",
            highlighter_language="powershell",
        )
    display = {"bash": "Bash", "zsh": "Zsh", "sh": "POSIX sh"}[shell_id]
    return ShellProfile(
        id=shell_id,
        platform=platform_id,
        display_name=display,
        executable=executable or shell_id,
        args_template=["-lc", "{command}"] if shell_id in {"bash", "zsh"} else ["-c", "{command}"],
        path_separator="/",
        line_ending="\n",
        highlighter_language="bash",
    )


def render_command_tool_guidance(profile: ShellProfile) -> str:
    platform = "macOS" if profile.platform == "darwin" else profile.platform
    return f"Commands use {profile.display_name} syntax on {platform}."
