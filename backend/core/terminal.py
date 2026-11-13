"""服务端持有的交互式伪终端；浏览器连接只订阅输出，不拥有进程。"""

from __future__ import annotations

import asyncio
import os
import select
import signal
import subprocess
from collections import deque
from contextlib import suppress
from uuid import uuid4

from backend.core.shell_profile import ShellProfileResolver


class TerminalSession:
    def __init__(self, cwd: str, cols: int, rows: int, env: dict[str, str]):
        self.id = uuid4().hex
        profile = ShellProfileResolver().resolve()
        self.name = profile.display_name
        self.cwd = cwd
        self.cols, self.rows = cols, rows
        self.status = "running"
        self.exit_code: int | None = None
        self.error: str | None = None
        self.sequence = 0
        self.output: deque[tuple[int, str]] = deque()
        self.output_size = 0
        self.changed = asyncio.Event()
        self.lock = asyncio.Lock()
        self.job = None
        self.process = None
        self.pid: int | None = None
        self.reader: asyncio.Task | None = None
        self.argv = [profile.executable, "-NoLogo"] if os.name == "nt" else [profile.executable, "-i"]
        self.env = {**env, "TERM": "xterm-256color", "COLORTERM": "truecolor", "TERM_PROGRAM": "ChatTree"}

    def _spawn(self) -> None:
        if os.name == "nt":
            from winpty import PTY, Backend
            from backend.core.windows_job import WindowsJob

            self.job = WindowsJob()
            self.process = PTY(self.cols, self.rows, backend=Backend.ConPTY)
            try:
                spawned = self.process.spawn(
                    self.argv[0], cmdline=" " + subprocess.list2cmdline(self.argv[1:]),
                    cwd=self.cwd, env="\0".join(f"{key}={value}" for key, value in self.env.items()) + "\0",
                )
                if not spawned:
                    raise OSError("无法创建终端进程")
                self.job.assign(self.process.pid)
            except BaseException:
                if self.process.pid:
                    os.kill(self.process.pid, signal.SIGTERM)
                self.job.close()
                self.job = None
                self.process = None
                raise
        else:
            from ptyprocess import PtyProcessUnicode

            self.process = PtyProcessUnicode.spawn(
                self.argv, cwd=self.cwd, env=self.env, dimensions=(self.rows, self.cols),
            )
        self.pid = self.process.pid

    def snapshot(self) -> dict:
        return {
            "id": self.id, "name": self.name, "cwd": self.cwd,
            "pid": self.pid,
            "cols": self.cols, "rows": self.rows, "status": self.status,
            "exit_code": self.exit_code, "error": self.error,
        }

    def _read(self) -> str:
        if os.name == "nt":
            return self.process.read(blocking=False)
        if select.select([self.process.fd], [], [], 0)[0]:
            return self.process.read(65536)
        return ""

    async def _pump(self) -> None:
        try:
            while True:
                try:
                    data = await asyncio.to_thread(self._read)
                except EOFError:
                    break
                if data:
                    self.sequence += 1
                    self.output.append((self.sequence, data))
                    self.output_size += len(data)
                    while self.output_size > 1024 * 1024 and len(self.output) > 1:
                        self.output_size -= len(self.output.popleft()[1])
                    self.changed.set()
                elif not self.process.isalive():
                    break
                else:
                    await asyncio.sleep(0.01)
        except Exception as exc:
            # ConPTY 在输出管道结束时抛出异常，退出状态才是进程是否失败的依据。
            if self.process.isalive():
                self.error = str(exc) or "读取终端输出失败"
        finally:
            async with self.lock:
                self.exit_code = self.process.get_exitstatus() if os.name == "nt" else self.process.exitstatus
                self.status = "exited"
                await asyncio.to_thread(self._dispose)
                self.process = None
            self.changed.set()

    def _dispose(self) -> None:
        if self.job is not None:
            self.job.close()
            self.job = None
        if os.name != "nt" and self.process is not None:
            with suppress(ProcessLookupError):
                os.killpg(self.process.pid, signal.SIGKILL)
            self.process.close(force=True)

    async def write(self, data: str) -> None:
        async with self.lock:
            if self.status != "running":
                raise EOFError("终端已退出")
            await asyncio.to_thread(self.process.write, data)

    async def resize(self, cols: int, rows: int) -> None:
        async with self.lock:
            if self.status != "running":
                raise EOFError("终端已退出")
            if (self.cols, self.rows) == (cols, rows):
                return
            if os.name == "nt":
                await asyncio.to_thread(self.process.set_size, cols, rows)
            else:
                await asyncio.to_thread(self.process.setwinsize, rows, cols)
            self.cols, self.rows = cols, rows

    async def events(self, after: int):
        replay_until = self.sequence
        while True:
            self.changed.clear()
            # 以一帧为单位合并伪终端碎片，避免逐字符传输和重绘。
            await asyncio.sleep(0.016)
            first = self.output[0][0] if self.output else self.sequence + 1
            if after < first - 1 or after > self.sequence:
                yield {"type": "reset", "sequence": first - 1}
                after = first - 1
            pending = [(sequence, data) for sequence, data in self.output if sequence > after]
            for replay in (True, False):
                batch = [(sequence, data) for sequence, data in pending if (sequence <= replay_until) == replay]
                if batch:
                    after = batch[-1][0]
                    yield {"type": "output", "sequence": after, "data": "".join(data for _, data in batch), "replay": replay}
            if self.status == "exited":
                yield {"type": "exit", "exit_code": self.exit_code, "error": self.error}
                return
            try:
                await asyncio.wait_for(self.changed.wait(), 15)
            except TimeoutError:
                yield {"type": "heartbeat"}

    async def close(self) -> None:
        async with self.lock:
            if self.status == "running":
                if os.name == "nt":
                    self.job.terminate()
                else:
                    import psutil

                    # 交互式命令解释器为前台任务建立独立进程组，不能只终止根进程组。
                    with suppress(psutil.NoSuchProcess):
                        children = psutil.Process(self.pid).children(recursive=True)
                        for child in reversed(children):
                            with suppress(psutil.NoSuchProcess):
                                child.kill()
                    with suppress(ProcessLookupError):
                        os.killpg(self.process.pid, signal.SIGKILL)
        if self.reader:
            await self.reader


class TerminalManager:
    def __init__(self):
        self.sessions: dict[str, TerminalSession] = {}
        self.lock = asyncio.Lock()
        self.closed = False

    async def create(self, cwd: str, cols: int, rows: int, env: dict[str, str]) -> TerminalSession:
        async with self.lock:
            if self.closed:
                raise RuntimeError("终端服务已关闭")
            session = TerminalSession(cwd, cols, rows, env)
            # 启动和登记由同一所有者完成，连接断开不能遗留无人管理的进程。
            spawn = asyncio.create_task(asyncio.to_thread(session._spawn))
            try:
                await asyncio.shield(spawn)
            except asyncio.CancelledError:
                await spawn
                await asyncio.to_thread(session._dispose)
                raise
            self.sessions[session.id] = session
            session.reader = asyncio.create_task(session._pump())
            return session

    async def remove(self, terminal_id: str) -> None:
        session = self.sessions[terminal_id]
        await session.close()
        self.sessions.pop(terminal_id, None)

    async def close(self) -> None:
        async with self.lock:
            self.closed = True
            for terminal_id in list(self.sessions):
                await self.remove(terminal_id)
