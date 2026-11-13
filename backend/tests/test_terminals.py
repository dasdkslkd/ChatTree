from __future__ import annotations

import asyncio
import os
import ctypes
from types import SimpleNamespace

import httpx
from fastapi import FastAPI

from backend.api.errors import install_error_handlers
from backend.api.routes.terminals import router
from backend.core.terminal import TerminalManager


async def wait_output(session, text):
    async def wait():
        while text not in "".join(data for _, data in session.output):
            assert session.status == "running", session.snapshot()
            await asyncio.sleep(0.02)
    await asyncio.wait_for(wait(), 15)


def test_real_terminals_input_resize_replay_interrupt_and_shutdown(tmp_path):
    async def scenario():
        manager = TerminalManager()
        try:
            first = await manager.create(str(tmp_path), 80, 24, os.environ.copy())
            second = await manager.create(str(tmp_path), 90, 30, os.environ.copy())
            assert first.pid != second.pid
            await first.resize(100, 32)
            assert (first.cols, first.rows) == (100, 32)
            command = "Write-Output ('中文' + '终端'); $x = '独立会话'\r" if os.name == "nt" else "printf '中文%s\\n' '终端'; x='独立会话'\r"
            await first.write(command)
            await wait_output(first, "中文终端")
            cursor = first.sequence
            stream = first.events(0)
            replay = await anext(stream)
            assert replay["type"] == "output"
            assert replay["replay"] is True
            await stream.aclose()
            # 没有浏览器订阅时，后端继续消费输出。
            await first.write("Write-Output ('开始' + '等待'); Start-Sleep 30\r" if os.name == "nt" else "printf '开始%s\n' '等待'; sleep 30\r")
            await wait_output(first, "开始等待")
            before_interrupt = first.sequence
            await first.write("\x03")
            async def wait_prompt():
                while not any(sequence > before_interrupt for sequence, _ in first.output):
                    await asyncio.sleep(0.02)
            await asyncio.wait_for(wait_prompt(), 5)
            await first.write("Write-Output ('中断' + '成功')\r" if os.name == "nt" else "printf '中断%s\\n' '成功'\r")
            await wait_output(first, "中断成功")
            resumed = first.events(cursor)
            assert (await anext(resumed))["sequence"] > cursor
            await resumed.aclose()
            await second.write("Write-Output ('第二' + '终端'); exit 7\r" if os.name == "nt" else "printf '第二%s\\n' '终端'; exit 7\r")
            await asyncio.wait_for(second.reader, 15)
            assert second.exit_code == 7
            assert second.error is None
            assert "第二终端" in "".join(data for _, data in second.output)
            assert "中文终端" not in "".join(data for _, data in second.output)
            assert first.status == "running"
            child_handle = None
            if os.name == "nt":
                # 子进程必须归同一个作业，关闭服务不能只结束命令解释器。
                pid_file = tmp_path / 'child.pid'
                escaped = str(pid_file).replace("'", "''")
                await first.write(
                    "$child = Start-Process -FilePath (Join-Path $PSHOME 'pwsh.exe') "
                    "-ArgumentList '-NoProfile','-Command','Start-Sleep 120' -WindowStyle Hidden -PassThru; "
                    f"Set-Content -LiteralPath '{escaped}' -Value $child.Id\r"
                )
                async def wait_pid():
                    while not pid_file.exists() or not pid_file.read_text(encoding='utf-8').strip():
                        await asyncio.sleep(0.02)
                await asyncio.wait_for(wait_pid(), 10)
                from backend.core.windows_job import _kernel32
                child_handle = _kernel32.OpenProcess(0x00100000, False, int(pid_file.read_text(encoding='utf-8')))
                assert child_handle
            await manager.close()
            if child_handle:
                try:
                    wait = _kernel32.WaitForSingleObject
                    wait.argtypes = [ctypes.c_void_p, ctypes.c_ulong]
                    wait.restype = ctypes.c_ulong
                    assert wait(child_handle, 5000) == 0
                finally:
                    _kernel32.CloseHandle(child_handle)
            assert first.status == "exited"
            assert first.process is None
            assert manager.sessions == {}
        finally:
            await manager.close()
    asyncio.run(scenario())


def test_terminal_routes_lifecycle_and_validation(tmp_path):
    async def scenario():
        app = FastAPI()
        install_error_handlers(app)
        manager = app.state.terminal_manager = TerminalManager()
        app.state.config_manager = SimpleNamespace(data={})
        app.include_router(router)
        try:
            async with httpx.AsyncClient(transport=httpx.ASGITransport(app=app), base_url="http://test") as client:
                assert (await client.post('/terminals', json={'cwd': str(tmp_path / 'missing')})).status_code == 400
                assert (await client.post('/terminals', json={'rows': 0})).status_code == 422
                response = await client.post('/terminals', json={'cwd': str(tmp_path)})
                assert response.status_code == 201
                session_id = response.json()['id']
                url = f'/terminals/{session_id}'
                assert (await client.patch(url, json={'name': '构建终端'})).json()['name'] == '构建终端'
                assert (await client.get('/terminals')).json()[0]['cwd'] == str(tmp_path)
                assert (await client.post(url + '/size', json={'cols': 110, 'rows': 35})).status_code == 204
                await client.post(url + '/input', json={'data': 'exit 0\r'})
                await asyncio.wait_for(manager.sessions[session_id].reader, 15)
                events = await client.get(url + '/events')
                assert '"type": "exit"' in events.text
                assert events.text.endswith('data: [DONE]\n\n')
                assert (await client.post(url + '/input', json={'data': 'x'})).status_code == 409
                assert (await client.delete(url)).status_code == 204
                assert (await client.get('/terminals')).json() == []
                assert (await client.get(url + '/events')).status_code == 404
        finally:
            await manager.close()
    asyncio.run(scenario())
