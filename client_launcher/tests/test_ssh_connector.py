from __future__ import annotations

import asyncio
import hashlib
import os
import subprocess
import sys
from pathlib import Path

import httpx
import pytest

from backend.core.server import SERVER_VERSION
from client_launcher.models import LauncherError, ServerProfile, SshTarget
from client_launcher.remote_runtime import install_command, runtime_asset, server_command
from client_launcher.settings import LauncherSettings
from client_launcher.ssh_connector import SshConnectionError, SshServerConnector, _Tunnel


SERVER_A = "11111111-1111-4111-8111-111111111111"


LINUX_ASSET = f"ChatTree-Runtime-{SERVER_VERSION}-linux-x64"
PROBE = ["ssh", "-T", "gpu-box", "uname -sm"]
VERSION = ["ssh", "-T", "gpu-box", server_command(LINUX_ASSET, "--version")]


class FakeProcess:
    def __init__(
        self,
        exit_code: int | None = None,
        *,
        output: str = "",
    ) -> None:
        self.exit_code = exit_code
        self.output = output
        self.terminated = False
        self.killed = False

    def poll(self):
        return self.exit_code

    def wait(self, timeout=None):
        if self.exit_code is None:
            if self.terminated or self.killed:
                self.exit_code = 0
            else:
                raise subprocess.TimeoutExpired("ssh", timeout)
        return self.exit_code

    def communicate(self, timeout=None):
        return self.output, None

    def terminate(self):
        self.terminated = True

    def kill(self):
        self.killed = True
        self.exit_code = -9


class FakeTimeoutProcess(FakeProcess):
    def __init__(self) -> None:
        super().__init__(None)

    def communicate(self, timeout=None):
        raise subprocess.TimeoutExpired("ssh", timeout)

    def wait(self, timeout=None):
        self.exit_code = 0
        return 0


def _settings(tmp_path: Path) -> LauncherSettings:
    return LauncherSettings(
        client_home=tmp_path / "client",
        project_root=tmp_path / "project",
        server_python="python",
        connect_timeout_seconds=0.01,
        start_timeout_seconds=0.1,
        poll_interval_seconds=0.001,
    )


def _profile(host: str = "gpu-box") -> ServerProfile:
    return ServerProfile(
        id="ssh:gpu",
        label="SSH: gpu-box",
        kind="ssh",
        auto_connect=False,
        bound_server_instance_id=None,
        ssh=SshTarget(config_host=host),
    )


@pytest.mark.parametrize(("platform", "suffix"), [
    ("Linux x86_64", "linux-x64"),
    ("Darwin arm64", "macos-arm64"),
    ("Windows AMD64", "windows-x64.exe"),
])
def test_deploy_checks_release_upload_and_version_then_reuses_cache(tmp_path, platform, suffix):
    payload = bytes(range(256))
    name = f"ChatTree-Runtime-{SERVER_VERSION}-{suffix}"
    digest = hashlib.sha256(payload).hexdigest()
    installed = set()
    downloads = []

    def github(request):
        if request.url.host == "api.github.com":
            assert request.url.path.endswith(f"/releases/tags/v{SERVER_VERSION}")
            return httpx.Response(200, json={
                "tag_name": f"v{SERVER_VERSION}",
                "assets": [{"name": name, "digest": f"sha256:{digest}"}],
            })
        assert str(request.url) == f"https://github.com/dasdkslkd/ChatTree/releases/download/v{SERVER_VERSION}/{name}"
        downloads.append(name)
        return httpx.Response(200, content=payload)

    def popen(argv, stdin, **kwargs):
        host, command = argv[-2:]
        assert argv[:2] == ["ssh", "-T"]
        if command == "uname -sm" and platform.startswith("Windows"):
            return FakeProcess(1)
        if stdin != subprocess.DEVNULL:
            assert stdin.read() == payload
            installed.add(host)
            return FakeProcess(0)
        if command == server_command(name, "--version"):
            if host not in installed:
                return FakeProcess(44)
            return FakeProcess(0, output=f"chattree-server {SERVER_VERSION}")
        return FakeProcess(0, output=platform)

    async def scenario():
        connector = SshServerConnector(
            _settings(tmp_path), popen_factory=popen, transport=httpx.MockTransport(github),
        )
        for host in ["one", "two", "one"]:
            phases = []
            assert await connector._ensure_runtime(host, tmp_path / "ssh.log", phases.append) == name
            assert phases == (["remote_platform", "remote_version"] if host == "one" and "two" in installed
                              else ["remote_platform", "remote_version", "remote_download", "remote_upload", "remote_version"])
        await connector.close()
        assert downloads == [name]
        assert installed == {"one", "two"}

    asyncio.run(scenario())


@pytest.mark.parametrize(("platform", "error"), [
    ("Linux aarch64", "remote_platform_unsupported"),
    ("Linux x86_64", "remote_asset_corrupt"),
])
def test_deployment_rejects_unsupported_or_corrupt_asset_before_upload(tmp_path, platform, error):
    def popen(argv, **kwargs):
        if argv == PROBE:
            return FakeProcess(0, output=platform)
        assert argv == VERSION
        return FakeProcess(44)

    def github(request):
        assert platform == "Linux x86_64"
        if request.url.host == "api.github.com":
            return httpx.Response(200, json={
                "tag_name": f"v{SERVER_VERSION}",
                "assets": [{"name": LINUX_ASSET, "digest": "sha256:" + "0" * 64}],
            })
        return httpx.Response(200, content=b"truncated")

    async def scenario():
        connector = SshServerConnector(
            _settings(tmp_path), popen_factory=popen, transport=httpx.MockTransport(github),
        )
        with pytest.raises(LauncherError) as exc:
            await connector.connect(_profile(), None)
        await connector.close()
        assert exc.value.code == error
        assert not any(path.is_file() for path in tmp_path.rglob("ChatTree-Runtime-*"))

    asyncio.run(scenario())


def test_native_shell_publishes_only_complete_runtime(tmp_path):
    platform = {"win32": "Windows AMD64", "linux": "Linux x86_64", "darwin": "Darwin arm64"}[sys.platform]
    name = runtime_asset(platform)
    home = tmp_path / "remote home"
    home.mkdir()
    env = dict(os.environ, HOME=str(home), USERPROFILE=str(home))
    payload = bytes(range(256)) * 1024
    digest = hashlib.sha256(payload).hexdigest()
    target = home / ".chattree" / "bin" / SERVER_VERSION / name
    for content, status in [(payload[:50], 45), (payload, 0)]:
        command = install_command(name, digest)
        argv = command.split() if os.name == "nt" else ["sh", "-c", command]
        result = subprocess.run(argv, env=env, input=content, timeout=20)
        assert result.returncode == status
        assert not list(target.parent.glob("*.part"))
        assert target.exists() == (status == 0)
    assert target.read_bytes() == payload
    assert os.access(target, os.X_OK)


def test_connect_starts_remote_server_then_tunnel_to_reported_port(
    tmp_path: Path,
):
    async def scenario() -> None:
        calls: list[list[str]] = []
        processes: list[FakeProcess] = []

        def popen(argv, **kwargs):
            calls.append(list(argv))
            assert kwargs["shell"] is False
            assert kwargs["stdin"] is subprocess.DEVNULL
            if "-N" in argv:
                process = FakeProcess(None)
            elif argv == PROBE:
                process = FakeProcess(0, output="Linux x86_64\n")
            elif argv == VERSION:
                process = FakeProcess(
                    0,
                    output=f"chattree-server {SERVER_VERSION}\n",
                )
            else:
                process = FakeProcess(
                    0,
                    output=(
                        '{"status":"started","host":"127.0.0.1",'
                        '"port":18082,"server_instance_id":null}\n'
                    ),
                )
            processes.append(process)
            return process

        async def upstream(_request: httpx.Request) -> httpx.Response:
            return httpx.Response(
                200,
                json={
                    "server_instance_id": SERVER_A,
                    "protocol_version": 1,
                    "server_version": SERVER_VERSION,
                    "platform": "linux",
                    "features": [],
                    "provider_configured": True,
                },
            )

        connector = SshServerConnector(
            _settings(tmp_path),
            transport=httpx.MockTransport(upstream),
            popen_factory=popen,
            platform_name="nt",
            allocate_port=lambda: 19081,
        )

        connected = await connector.connect(_profile(), lambda _phase: None)
        await connector.disconnect(_profile())
        await connector.close()

        assert connected.endpoint == "http://127.0.0.1:19081"
        assert connected.server_instance_id == SERVER_A
        assert calls[:2] == [PROBE, VERSION]
        assert calls[2][:3] == ["ssh", "-T", "gpu-box"]
        assert f".chattree/bin/{SERVER_VERSION}/{LINUX_ASSET}" in calls[2][-1]
        assert "server start --host 127.0.0.1 --port 0" in calls[2][-1]
        assert calls[3] == [
            "ssh",
            "-o",
            "ExitOnForwardFailure=yes",
            "-N",
            "-L",
            "127.0.0.1:19081:127.0.0.1:18082",
            "gpu-box",
        ]
        assert processes[3].terminated is True

    asyncio.run(scenario())


def test_already_running_remote_start_output_is_accepted(tmp_path: Path):
    async def scenario() -> None:
        calls: list[list[str]] = []

        def popen(argv, **_kwargs):
            calls.append(list(argv))
            if "-N" in argv:
                return FakeProcess(None)
            if argv == PROBE:
                return FakeProcess(0, output="Linux x86_64\n")
            if argv == VERSION:
                return FakeProcess(
                    0,
                    output=f"chattree-server {SERVER_VERSION}\n",
                )
            return FakeProcess(
                0,
                output=(
                    '{"status":"already_running","host":"127.0.0.1",'
                    f'"port":18083,"server_instance_id":"{SERVER_A}"}}\n'
                ),
            )

        async def upstream(_request: httpx.Request) -> httpx.Response:
            return httpx.Response(
                200,
                json={
                    "server_instance_id": SERVER_A,
                    "protocol_version": 1,
                    "server_version": SERVER_VERSION,
                    "platform": "linux",
                    "features": [],
                    "provider_configured": True,
                },
            )

        connector = SshServerConnector(
            _settings(tmp_path),
            transport=httpx.MockTransport(upstream),
            popen_factory=popen,
            allocate_port=lambda: 19082,
        )

        await connector.connect(_profile(), None)
        await connector.close()

        assert len(calls) == 4
        assert "--port 0" in calls[2][-1]
        assert calls[3][5] == "127.0.0.1:19082:127.0.0.1:18083"

    asyncio.run(scenario())


def test_remote_start_rejects_non_ipv4_loopback_host(tmp_path: Path):
    async def scenario() -> None:
        calls: list[list[str]] = []

        def popen(argv, **_kwargs):
            calls.append(list(argv))
            if argv == PROBE:
                return FakeProcess(0, output="Linux x86_64\n")
            if argv == VERSION:
                return FakeProcess(
                    0,
                    output=f"chattree-server {SERVER_VERSION}\n",
                )
            return FakeProcess(
                0,
                output='{"status":"already_running","host":"::1","port":18083}\n',
            )

        connector = SshServerConnector(
            _settings(tmp_path),
            popen_factory=popen,
            allocate_port=lambda: 19082,
        )

        with pytest.raises(LauncherError) as exc_info:
            await connector.connect(_profile(), None)
        await connector.close()

        assert exc_info.value.code == "remote_start_unsupported_host"
        assert exc_info.value.status_code == 502
        assert len(calls) == 3

    asyncio.run(scenario())


def test_tunnel_exit_maps_to_typed_launcher_error(tmp_path: Path):
    async def scenario() -> None:
        def popen(argv, **_kwargs):
            if "-N" in argv:
                return FakeProcess(255, output="channel 1: open failed")
            if argv == PROBE:
                return FakeProcess(0, output="Linux x86_64\n")
            if argv == VERSION:
                return FakeProcess(
                    0,
                    output=f"chattree-server {SERVER_VERSION}\n",
                )
            return FakeProcess(
                0,
                output='{"status":"started","host":"127.0.0.1","port":18084}\n',
            )

        async def upstream(request: httpx.Request) -> httpx.Response:
            raise httpx.ConnectError("forward failed", request=request)

        connector = SshServerConnector(
            _settings(tmp_path),
            transport=httpx.MockTransport(upstream),
            popen_factory=popen,
            allocate_port=lambda: 19083,
        )

        with pytest.raises(LauncherError) as exc_info:
            await connector.connect(_profile(), None)
        await connector.close()

        assert exc_info.value.code == "ssh_tunnel_not_ready"
        assert exc_info.value.status_code == 502

    asyncio.run(scenario())


def test_transient_channel_open_failure_waits_for_remote_server(
    tmp_path: Path,
):
    async def scenario() -> None:
        calls: list[list[str]] = []
        attempts = 0

        def popen(argv, **_kwargs):
            calls.append(list(argv))
            if "-N" in argv:
                return FakeProcess(None)
            if argv == PROBE:
                return FakeProcess(0, output="Linux x86_64\n")
            if argv == VERSION:
                return FakeProcess(
                    0,
                    output=f"chattree-server {SERVER_VERSION}\n",
                )
            return FakeProcess(
                0,
                output='{"status":"started","host":"127.0.0.1","port":18085}\n',
            )

        async def upstream(request: httpx.Request) -> httpx.Response:
            nonlocal attempts
            attempts += 1
            if attempts == 1:
                raise httpx.ReadError(
                    "channel 1: open failed: connect failed",
                    request=request,
                )
            return httpx.Response(
                200,
                json={
                    "server_instance_id": SERVER_A,
                    "protocol_version": 1,
                    "server_version": SERVER_VERSION,
                    "platform": "linux",
                    "features": [],
                    "provider_configured": True,
                },
            )

        connector = SshServerConnector(
            _settings(tmp_path),
            transport=httpx.MockTransport(upstream),
            popen_factory=popen,
            allocate_port=lambda: 19085,
        )

        connected = await connector.connect(_profile(), None)
        await connector.close()

        assert connected.server_instance_id == SERVER_A
        assert attempts == 2
        assert calls[3][5] == "127.0.0.1:19085:127.0.0.1:18085"

    asyncio.run(scenario())


def test_remote_start_invalid_json_is_typed_error(tmp_path: Path):
    async def scenario() -> None:
        def popen(argv, **_kwargs):
            if argv == PROBE:
                return FakeProcess(0, output="Linux x86_64\n")
            if argv == VERSION:
                return FakeProcess(
                    0,
                    output=f"chattree-server {SERVER_VERSION}\n",
                )
            return FakeProcess(0, output="not json\n")

        connector = SshServerConnector(
            _settings(tmp_path),
            popen_factory=popen,
            allocate_port=lambda: 19084,
        )

        with pytest.raises(LauncherError) as exc_info:
            await connector.connect(_profile(), None)
        await connector.close()

        assert exc_info.value.code == "remote_start_invalid_json"
        assert exc_info.value.status_code == 502

    asyncio.run(scenario())


def test_remote_version_mismatch_stops_before_remote_start(tmp_path: Path):
    async def scenario() -> None:
        calls: list[list[str]] = []

        def popen(argv, **_kwargs):
            calls.append(list(argv))
            if argv == PROBE:
                return FakeProcess(0, output="Linux x86_64\n")
            return FakeProcess(0, output="chattree-server 0.0.1\n")

        connector = SshServerConnector(
            _settings(tmp_path),
            popen_factory=popen,
            allocate_port=lambda: 19084,
        )

        with pytest.raises(LauncherError) as exc_info:
            await connector.connect(_profile(), None)
        await connector.close()

        assert exc_info.value.code == "remote_server_version_incompatible"
        assert exc_info.value.status_code == 409
        assert exc_info.value.details == {
            "required_server_version": SERVER_VERSION,
            "observed_server_version": "0.0.1",
        }
        assert calls == [PROBE, VERSION]

    asyncio.run(scenario())


def test_remote_handshake_version_mismatch_is_typed_error(tmp_path: Path):
    async def scenario() -> None:
        def popen(argv, **_kwargs):
            if "-N" in argv:
                return FakeProcess(None)
            if argv == PROBE:
                return FakeProcess(0, output="Linux x86_64\n")
            if argv == VERSION:
                return FakeProcess(
                    0,
                    output=f"chattree-server {SERVER_VERSION}\n",
                )
            return FakeProcess(
                0,
                output='{"status":"started","host":"127.0.0.1","port":18086}\n',
            )

        async def upstream(_request: httpx.Request) -> httpx.Response:
            return httpx.Response(
                200,
                json={
                    "server_instance_id": SERVER_A,
                    "protocol_version": 1,
                    "server_version": "0.0.1",
                    "platform": "linux",
                    "features": [],
                    "provider_configured": True,
                },
            )

        connector = SshServerConnector(
            _settings(tmp_path),
            transport=httpx.MockTransport(upstream),
            popen_factory=popen,
            allocate_port=lambda: 19086,
        )

        with pytest.raises(LauncherError) as exc_info:
            await connector.connect(_profile(), None)
        await connector.close()

        assert exc_info.value.code == "ssh_server_version_mismatch"
        assert exc_info.value.status_code == 409
        assert exc_info.value.details == {
            "minimum_server_version": SERVER_VERSION,
            "observed_server_version": "0.0.1",
        }

    asyncio.run(scenario())


@pytest.mark.parametrize(
    ("version_output", "exit_code", "expected_code"),
    [
        ("not a version\n", 0, "remote_server_version_invalid"),
        ("fatal\n", 17, "remote_server_version_failed"),
    ],
)
def test_remote_version_probe_failures_stop_before_remote_start(
    tmp_path: Path,
    version_output: str,
    exit_code: int,
    expected_code: str,
):
    async def scenario() -> None:
        calls: list[list[str]] = []

        def popen(argv, **_kwargs):
            calls.append(list(argv))
            if argv == PROBE:
                return FakeProcess(0, output="Linux x86_64\n")
            return FakeProcess(exit_code, output=version_output)

        connector = SshServerConnector(
            _settings(tmp_path),
            popen_factory=popen,
            allocate_port=lambda: 19087,
        )

        with pytest.raises(LauncherError) as exc_info:
            await connector.connect(_profile(), None)
        await connector.close()

        assert exc_info.value.code == expected_code
        assert calls == [PROBE, VERSION]

    asyncio.run(scenario())


def test_remote_version_timeout_is_typed_error(tmp_path: Path):
    async def scenario() -> None:
        def popen(argv, **_kwargs):
            if argv == PROBE:
                return FakeProcess(0, output="Linux x86_64\n")
            if argv == VERSION:
                return FakeTimeoutProcess()
            raise AssertionError("timed out remote version probe must not start")

        connector = SshServerConnector(
            _settings(tmp_path),
            popen_factory=popen,
            allocate_port=lambda: 19088,
        )

        with pytest.raises(LauncherError) as exc_info:
            await connector.connect(_profile(), None)
        await connector.close()

        assert exc_info.value.code == "remote_server_version_timeout"
        assert exc_info.value.status_code == 504

    asyncio.run(scenario())


def test_invalid_profile_kind_is_rejected(tmp_path: Path):
    connector = SshServerConnector(_settings(tmp_path))

    class BadProfile:
        id = "local"
        kind = "local"
        ssh = None

    async def scenario() -> None:
        with pytest.raises(LauncherError) as exc_info:
            await connector.connect(BadProfile(), None)  # type: ignore[arg-type]
        await connector.close()
        assert exc_info.value.code == "invalid_ssh_profile"

    asyncio.run(scenario())


def _connector_with_tunnel(
    tmp_path: Path,
    *,
    transport: httpx.MockTransport,
    endpoint: str = "http://127.0.0.1:19090",
) -> SshServerConnector:
    connector = SshServerConnector(
        _settings(tmp_path),
        transport=transport,
        popen_factory=lambda *a, **k: FakeProcess(None),
        allocate_port=lambda: 19090,
    )
    connector._tunnels["ssh:gpu"] = _Tunnel(
        process=FakeProcess(None),
        local_port=19090,
        endpoint=endpoint,
        log_path=tmp_path / "ssh.log",
    )
    return connector


def test_shutdown_target_returns_tunnel_endpoint(tmp_path: Path):
    connector = _connector_with_tunnel(
        tmp_path,
        transport=httpx.MockTransport(lambda _: httpx.Response(200, json={})),
    )

    endpoint, server_home = connector.shutdown_target(_profile())

    assert endpoint == "http://127.0.0.1:19090"
    assert server_home == Path()


def test_shutdown_target_fails_without_tunnel(tmp_path: Path):
    connector = SshServerConnector(
        _settings(tmp_path),
        transport=httpx.MockTransport(lambda _: httpx.Response(200, json={})),
    )

    with pytest.raises(SshConnectionError) as exc_info:
        connector.shutdown_target(_profile())
    assert exc_info.value.code == "ssh_tunnel_not_ready"


def test_request_shutdown_posts_shutdown_payload(tmp_path: Path):
    received: list[dict] = []

    async def upstream(request: httpx.Request) -> httpx.Response:
        if request.method == "POST":
            received.append(request.read().decode("utf-8"))
            return httpx.Response(202, json={"status": "stopping"})
        return httpx.Response(200, json={"server_instance_id": SERVER_A})

    connector = _connector_with_tunnel(
        tmp_path, transport=httpx.MockTransport(upstream)
    )

    endpoint, server_home = asyncio.run(
        connector.request_shutdown(_profile(), SERVER_A, request_id="req-1")
    )

    assert endpoint == "http://127.0.0.1:19090"
    assert server_home == Path()
    assert received == [
        f'{{"expected_server_instance_id":"{SERVER_A}"}}'
    ]


def test_request_shutdown_fails_without_tunnel(tmp_path: Path):
    connector = SshServerConnector(
        _settings(tmp_path),
        transport=httpx.MockTransport(lambda _: httpx.Response(202)),
    )

    with pytest.raises(SshConnectionError) as exc_info:
        asyncio.run(connector.request_shutdown(_profile(), SERVER_A))
    assert exc_info.value.code == "ssh_tunnel_not_ready"


def test_request_shutdown_fails_on_http_error(tmp_path: Path):
    async def upstream(request: httpx.Request) -> httpx.Response:
        if request.method == "POST":
            return httpx.Response(500, text="internal")
        return httpx.Response(200, json={"server_instance_id": SERVER_A})

    connector = _connector_with_tunnel(
        tmp_path, transport=httpx.MockTransport(upstream)
    )

    with pytest.raises(SshConnectionError) as exc_info:
        asyncio.run(connector.request_shutdown(_profile(), SERVER_A))
    assert exc_info.value.code == "ssh_shutdown_failed"
    assert exc_info.value.status_code == 500


def test_request_shutdown_fails_on_transport_error(tmp_path: Path):
    async def upstream(request: httpx.Request) -> httpx.Response:
        if request.method == "POST":
            raise httpx.ConnectError("tunnel down", request=request)
        return httpx.Response(200, json={"server_instance_id": SERVER_A})

    connector = _connector_with_tunnel(
        tmp_path, transport=httpx.MockTransport(upstream)
    )

    with pytest.raises(SshConnectionError) as exc_info:
        asyncio.run(connector.request_shutdown(_profile(), SERVER_A))
    assert exc_info.value.code == "ssh_shutdown_failed"


def test_wait_stopped_returns_when_endpoint_down(tmp_path: Path):
    async def upstream(request: httpx.Request) -> httpx.Response:
        raise httpx.ConnectError("refused", request=request)

    connector = _connector_with_tunnel(
        tmp_path, transport=httpx.MockTransport(upstream)
    )

    asyncio.run(
        connector.wait_stopped(
            "http://127.0.0.1:19090", Path(), timeout=1.0
        )
    )


def test_wait_stopped_times_out_when_endpoint_still_up(tmp_path: Path):
    async def upstream(request: httpx.Request) -> httpx.Response:
        return httpx.Response(200, json={"server_instance_id": SERVER_A})

    connector = _connector_with_tunnel(
        tmp_path, transport=httpx.MockTransport(upstream)
    )

    with pytest.raises(SshConnectionError) as exc_info:
        asyncio.run(
            connector.wait_stopped(
                "http://127.0.0.1:19090", Path(), timeout=0.05
            )
        )
    assert exc_info.value.code == "ssh_server_stop_timeout"
